# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Smoke scenario for CI on Linux, Windows and macOS: the app as installed (supervisor, proxy processes,
admission process where used, dashboard) in front of the fake provider, a few requests through it, and the
dashboard counting them. Exits non-zero on any failure.

    python -m harness.smoke
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
os.environ["GW_NO_DESKTOP_ALERTS"] = "1"     # the test Warden it starts never shows a notice on this desktop
os.environ.setdefault("GW_TEST_KEY_DIR", os.path.join(tempfile.gettempdir(), "gw-test-keys"))   # nor keeps a key in ~/.config

from harness import uisignin

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE, GW, UI = 23791, 23790, 23780
WIN = os.name == "nt"


def up(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait(port: int, what: str, timeout: float = 60) -> None:
    t = time.time()
    while not up(port):
        if time.time() - t > timeout:
            raise SystemExit(f"FAIL: {what} (port {port}) did not start within {timeout:.0f} s")
        time.sleep(0.2)


def start(args, log):
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WIN else {"start_new_session": True}
    return subprocess.Popen([sys.executable, *args], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, **kw)


def stop(p):
    if p.poll() is not None:
        return
    if WIN:
        p.send_signal(signal.CTRL_BREAK_EVENT)     # reaches the whole process group (supervisor + children)
    else:
        os.killpg(p.pid, signal.SIGTERM)
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()


def post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json",
                                                                              **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main() -> int:
    d = tempfile.mkdtemp(prefix="gw-smoke-")
    cfg = os.path.join(d, "gw.toml")
    q = lambda p: p.replace("\\", "/")
    with open(cfg, "w") as f:
        f.write(f'[server]\nport = {GW}\ndb = "{q(os.path.join(d, "gw.db"))}"\nkey_path = "{q(os.path.join(d, "master.key"))}"\n'
                f'key_store = "file"\n[ui]\nport = {UI}\n'
                f'[upstreams]\nanthropic = "http://127.0.0.1:{FAKE}"\nopenai = "http://127.0.0.1:{FAKE}"\n')
    log = open(os.path.join(d, "smoke.log"), "w")
    fake = start(["-m", "fakeprovider.server", "--port", str(FAKE)], log)
    app = start(["-m", "gw.app", "--config", cfg, "--no-browser"], log)
    ok = True
    try:
        wait(FAKE, "fake provider")
        wait(GW, "proxy")
        wait(UI, "dashboard")
        time.sleep(1.0)
        body = {"model": "claude-sonnet-5-5", "max_tokens": 50, "messages": [{"role": "user", "content": "hello " * 50}]}
        for i in range(3):
            st, data = post(f"http://127.0.0.1:{GW}/t/smoke/team/agent1/v1/messages", body,
                            {"x-api-key": "fake-smoke", "anthropic-version": "2023-06-01"})
            print(f"request {i + 1}: {st}")
            ok &= st == 200 and data.get("type") == "message"
        st, data = post(f"http://127.0.0.1:{GW}/t/smoke/team/agent1/v1/messages", body,
                        {"x-api-key": "fake-smoke", "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20"})
        print(f"subscription request (off by default): {st}")
        ok &= st == 403
        st, _ = post(f"http://127.0.0.1:{UI}/api/setup", {"password": "smoke-test-pass"}, {"X-GW-UI": "1"})
        print(f"setup without the setup link's token: {st}")
        ok &= st == 403
        st, data = post(f"http://127.0.0.1:{UI}/api/setup", {"password": "smoke-test-pass",
                                                             "setup_token": uisignin.setup_token(config=cfg)},
                        {"X-GW-UI": "1"})
        ok &= st == 200 and bool(data.get("token"))
        time.sleep(1.5)                                # let the request log flush
        live = urllib.request.Request(f"http://127.0.0.1:{UI}/api/live",
                                      headers={"Authorization": f"Bearer {data.get('token')}"})
        with urllib.request.urlopen(live, timeout=30) as r:
            tiles = json.loads(r.read())["tiles"]
        print(f"dashboard: {tiles.get('requests')} requests, {tiles.get('active_agents')} active agent(s)")
        ok &= tiles.get("requests", 0) >= 3 and tiles.get("active_agents") == 1
    except SystemExit as e:
        print(e)
        ok = False
    finally:
        stop(app)
        stop(fake)
        log.close()
    if not ok:
        print(open(os.path.join(d, "smoke.log")).read()[-4000:])
    print("SMOKE:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
