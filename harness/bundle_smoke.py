# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Smoke test of the standalone app (packaging/build_bundle.py), run without any Python on the path for it:
starts dist/bundle/gorilla-warden/gorilla-warden, checks the proxy and the dashboard answer and that a
first-run config was written, checks `service status` works, then stops it and checks it stopped cleanly.
Then a second copy, pointed at the real api.anthropic.com, sends one request with a fake key: Anthropic's 401 shows
the built app checks a real certificate through the OS verifier (gw/tls.py). Anything else fails: a certificate
refusal, no answer, or any other response (reviewer, Oct 18); GW_SMOKE_OFFLINE=1 skips the check on purpose. Nothing is
billed: the key is refused.

    python -m harness.bundle_smoke       # exit 0 = pass
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
os.environ["GW_NO_DESKTOP_ALERTS"] = "1"     # the test Warden it starts never shows a notice on this desktop
os.environ.setdefault("GW_TEST_KEY_DIR", os.path.join(tempfile.gettempdir(), "gw-test-keys"))   # nor keeps a key in ~/.config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "bundle", "gorilla-warden", "gorilla-warden" + (".exe" if os.name == "nt" else ""))


def get(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read()


def wait_up(url: str, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        try:
            get(url)
            return True
        except OSError:
            time.sleep(0.3)
    return False


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            if os.name != "nt":     # like the app: a previous run's TIME_WAIT leftovers don't count as busy
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def provider_verdict(code: int, body: str) -> tuple[str, str]:
    """Pass only on Anthropic's own refusal of the fake key, over real HTTPS: a 401 whose body is Anthropic's error
    JSON with its request id. A 401 made anywhere else, a 502, or any other answer fails (reviewer, Oct 18: no "info")."""
    try:
        j = json.loads(body)
    except ValueError:
        j = {}
    j = j if isinstance(j, dict) else {}
    if (code == 401 and j.get("type") == "error" and (j.get("error") or {}).get("type") == "authentication_error"
            and str(j.get("request_id", "")).startswith("req_")):
        return "pass", f"(Anthropic refused the fake key: 401, {j['request_id']})"
    if "isn't trusted" in body or "certificate" in body.lower():
        return "fail", f"(certificate: {code} {body[:200]})"
    return "fail", f"(not Anthropic's answer: {code} {body[:160]})"


def provider_tls(env: dict, ddir: str) -> tuple[str, str]:
    """("pass" | "fail", detail): the built app forwards one request with a fake key to the real
    api.anthropic.com. A 401 from Anthropic means TLS went through the OS verifier; Warden's 502 "isn't trusted"
    means the built app can't check a real provider's certificate (a fresh Windows without truststore, Oct 18)."""
    tdir = os.path.join(ddir, "tls")
    os.makedirs(tdir)
    port, ui_port, adm_port = free_port(), free_port(), free_port()
    q = lambda p: p.replace("\\", "/")
    cfg = os.path.join(tdir, "gorilla-warden.toml")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(f'[server]\nport = {port}\ndb = "{q(os.path.join(tdir, "gw.db"))}"\n'
                f'key_path = "{q(os.path.join(tdir, "master.key"))}"\nkey_store = "file"\n'
                f'[ui]\nport = {ui_port}\n[admission]\nport = {adm_port}\n[updates]\ncheck = "off"\n'
                f'[upstreams]\nanthropic = "https://api.anthropic.com"\nopenai = "https://api.openai.com"\n'
                f'allow_nonlocal = true\n')
    p = subprocess.Popen([EXE, "--no-browser", "--workers", "0", "--config", cfg, "--data-dir", tdir], env=env,
                         cwd=tempfile.gettempdir(), stdout=open(os.path.join(tdir, "out.log"), "w"),
                         stderr=subprocess.STDOUT)
    try:
        if not wait_up(f"http://127.0.0.1:{port}/healthz", 60):
            return "fail", "(the second copy didn't start)"
        req = urllib.request.Request(f"http://127.0.0.1:{port}/a/smoke/tls/v1/models",
                                     headers={"x-api-key": "fake-bundle-smoke", "anthropic-version": "2023-06-01"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                code, body = r.status, r.read(400).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read(400).decode("utf-8", "replace")
        except OSError as e:
            return "fail", f"(no answer: {e})"
        return provider_verdict(code, body)
    finally:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            p.terminate()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()


def main() -> int:
    global EXE
    if sys.argv[1:2] == ["--exe"]:      # an installed app, e.g. /usr/bin/gorilla-warden from the .deb
        EXE = os.path.abspath(sys.argv[2])
    if not os.path.exists(EXE):
        print("bundle smoke: no bundle at", EXE)
        return 1
    ddir = tempfile.mkdtemp(prefix="gw-bundle-")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "VIRTUAL_ENV"))}
    # a master key file goes to this run's folder, not the user's, on every OS (reviewer, Oct 15: macOS and Windows
    # too); on Linux the same folder the bundle's own default would pick under this XDG_CONFIG_HOME
    env["GW_TEST_KEY_DIR"] = os.path.join(ddir, "cfg", "gorilla-warden")
    if sys.platform.startswith("linux"):
        env["XDG_CONFIG_HOME"] = os.path.join(ddir, "cfg")
    port, ui_port, prewritten = 8790, 8780, False
    if not all(map(port_free, (8790, 8780, 8781))):
        # a developer machine already running Gorilla Warden: the app would rightly refuse to start, so give
        # this run its own ports (CI runners are clean and test the first-run config as shipped)
        from gw.app import DEFAULT_CONFIG
        port, ui_port = free_port(), free_port()
        text = DEFAULT_CONFIG.replace("port = 8790", f"port = {port}").replace("port = 8780", f"port = {ui_port}")
        text = text.replace("[ui]", f"[admission]\nport = {free_port()}\n\n[ui]")
        q = lambda p: p.replace("\\", "/")
        with open(os.path.join(ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(text.format(db=q(os.path.join(ddir, "gorilla-warden.db")),
                                key=q(os.path.join(ddir, "cfg", "gorilla-warden", "master.key"))))
        prewritten = True
        print(f"default ports busy: using {port}/{ui_port}, config pre-written")
    ok, t0 = True, time.time()
    p = subprocess.Popen([EXE, "--no-browser", "--data-dir", ddir], env=env, cwd=tempfile.gettempdir(),
                         stdout=open(os.path.join(ddir, "out.log"), "w"), stderr=subprocess.STDOUT)
    try:
        def step(name, passed, detail=""):
            nonlocal ok
            ok &= bool(passed)
            print(f"{'PASS' if passed else 'FAIL'}  {name} {detail}", flush=True)

        step("proxy answers", wait_up(f"http://127.0.0.1:{port}/healthz", 60), f"({time.time() - t0:.1f} s after start)")
        step("dashboard answers", wait_up(f"http://127.0.0.1:{ui_port}/", 30))
        # truststore is imported inside a try (gw/tls.py), so a bundle without it would start and quietly use
        # Python's own certificate list, which on a fresh Windows fails at the provider (test PC, Oct 18)
        with open(os.path.join(ddir, "out.log"), errors="replace") as f:
            cert_line = next((ln.strip() for ln in f if ln.strip().startswith("Certificates:")), "")
        step("certificates checked by the OS", cert_line == "Certificates: checked by the operating system",
             repr(cert_line))
        try:
            st, body = get(f"http://127.0.0.1:{ui_port}/api/session")
            step("first-run setup offered", json.loads(body).get("setup_needed") is True)
        except OSError as e:
            step("first-run setup offered", False, str(e))
        step("config written", os.path.exists(os.path.join(ddir, "gorilla-warden.toml")),
             "(pre-written, not tested)" if prewritten else "")
        # informational: master key in the OS store (macOS/Windows default) or a file (Linux default)
        import tomllib
        with open(os.path.join(ddir, "gorilla-warden.toml"), "rb") as f:
            kp = tomllib.load(f).get("server", {}).get("key_path", "")
        print(f"INFO  master key: {'file ' + kp if os.path.exists(kp) else 'OS secure store (no key file)'}")
        r = subprocess.run([EXE, "service", "status"], env=env, capture_output=True, text=True, timeout=60)
        step("service command works", r.returncode == 0 and r.stdout.strip() != "", repr(r.stdout.strip()))
        r = subprocess.run([EXE, "service", "check", "--data-dir", ddir, "--wait", "10"], env=env,
                           capture_output=True, text=True, timeout=60)
        step("service check sees it running", r.returncode == 0, repr(r.stdout.strip()[:120]))
    finally:
        t1 = time.time()
        if os.name == "nt":
            # terminate() is a hard kill on Windows and would leave the child processes running; stop the tree.
            # A clean stop on Windows goes through the service's stop event (harness/service_smoke.py).
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            p.terminate()
        try:
            p.wait(20)
            stopped = True
        except subprocess.TimeoutExpired:
            p.kill()
            stopped = False
    print(f"{'PASS' if stopped else 'FAIL'}  stops {'(process tree)' if os.name == 'nt' else 'cleanly'} "
          f"({time.time() - t1:.1f} s)")
    ok &= stopped
    if os.environ.get("GW_SMOKE_OFFLINE") == "1":
        print("INFO  provider certificate check skipped (GW_SMOKE_OFFLINE=1)")
    else:
        verdict, detail = provider_tls(env, ddir)
        print(f"{verdict.upper()}  provider certificate checked by the OS {detail}",
              flush=True)
        ok &= verdict == "pass"
    if not ok:
        print(open(os.path.join(ddir, "out.log"), errors="replace").read()[-2000:])
    shutil.rmtree(ddir, ignore_errors=True)
    print("bundle smoke:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
