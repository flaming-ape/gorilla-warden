# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""First tracked agent, scripted (Definition of Done 3): the setup guide's steps through the dashboard's own API
against an installed, freshly set-up Gorilla Warden. Set the admin password, add a connection and test it, add
the first agent, send one request with its token, then wait until *Is it connected?* says connected. Also checks
that the installed service keeps the master key where the OS default says (DoD 4): the OS secure store on Windows
(the service account's Credential Manager) and macOS (Keychain), the protected file on Linux.

A small OpenAI-compatible stub on 127.0.0.1 stands in for the provider (model list + one answer), so nothing
leaves the machine and the frozen fake provider is untouched. Used by harness/installer_smoke.py on Windows CI;
it measures the machine's part of "download to first tracked agent", not a person's (the initech's Sandbox test).

    python -m harness.first_agent [--proxy 8790] [--ui 8780] [--data-dir DIR | --exe gorilla-warden]
        # against a running, not yet set up install; the setup token comes from `setup-link` for that install
        # (default: the installed service's data folder)
"""
import argparse
import http.server
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

KEY = "fake-first-agent-0001"


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return self.headers.get("Authorization") == f"Bearer {KEY}"

    def do_GET(self):
        if self.path.rstrip("/").endswith("/v1/models") and self._authed():
            return self._send(200, {"object": "list", "data": [{"id": "stub-model", "object": "model"}]})
        self._send(401, {"error": {"message": "invalid api key"}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self._authed():
            return self._send(401, {"error": {"message": "invalid api key"}})
        self._send(200, {"id": "c1", "object": "chat.completion", "model": "stub-model",
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": "hello"}}],
                         "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13}})


def start_stub() -> tuple[http.server.ThreadingHTTPServer, int]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def expected_store() -> str:
    return "os" if sys.platform in ("win32", "darwin") else "file"


def run(proxy: int = 8790, ui: int = 8780, password: str = "first-agent-ci-pw", step=None,
        data_dir: str | None = None, exe: str | None = None, session_out: dict | None = None) -> bool:
    """Returns True when the first agent shows as connected. step(name, passed, detail) reports each stage.
    The setup token comes from `setup-link` (harness/uisignin.py) for data_dir (default: the installed service's)."""
    from harness import uisignin
    step = step or (lambda n, p, d="": print(f"{'PASS' if p else 'FAIL'}  {n} {d}", flush=True))
    srv, stub_port = start_stub()
    session = {}       # the dashboard's session token, sent as a bearer header (no cookies)

    def api(method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{ui}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-GW-UI": "1",
                                              **({"Authorization": f"Bearer {session['token']}"} if session else {})})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    t0 = time.time()
    try:
        try:
            setup_token = uisignin.setup_token(data_dir, exe=exe)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
            step("setup link made", False, str(e)[:160])
            return False
        code, _ = api("POST", "/api/setup", {"password": password})
        step("setup without the setup link's token refused", code == 403, f"(HTTP {code})")
        code, body = api("POST", "/api/setup", {"password": password, "setup_token": setup_token})
        if code == 200 and body.get("token"):
            session["token"] = body["token"]
            if session_out is not None:     # the caller's later dashboard checks (harness/signin_windows.py)
                session_out.update(session)
        step("admin password set", code == 200 and bool(session), f"(HTTP {code})")
        code, c = api("POST", "/api/connections", {"kind": "api", "name": "Stub provider",
                                                   "provider": "openai_compatible",
                                                   "base_url": f"http://127.0.0.1:{stub_port}", "api_key": KEY,
                                                   "confirm_password": password})   # a new key: the password again
        step("connection saved", code == 200 and "id" in c, str(c)[:120])
        code, state = api("GET", "/api/state")
        ks = state.get("key_store", {})
        store_ok = ks.get("kind") == expected_store()
        step(f"master key kept in the {'OS secure store' if expected_store() == 'os' else 'protected file'}",
             store_ok, f"({ks.get('where', ks)})"[:160])
        code, t = api("POST", f"/api/connections/{c.get('id')}/test")
        step("Test connection: ok", code == 200 and t.get("ok") is True, str(t.get("message", t))[:120])
        code, a = api("POST", "/api/agents", {"tenant": "default", "team": "default", "name": "first-agent",
                                              "connection_id": c.get("id"),
                                              "settings": {"max_usd_per_day": 20, "on_limit": "warn"},
                                              # a warn-only limit asks for the password again (item 26)
                                              "confirm_password": password})
        step("first agent added", code == 200 and a.get("token"), f"(HTTP {code})")
        since = time.time() - 1
        req = urllib.request.Request(f"http://127.0.0.1:{proxy}/v1/chat/completions", method="POST",
                                     data=json.dumps({"model": "stub-model", "max_tokens": 16,
                                                      "messages": [{"role": "user", "content": "hi"}]}).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {a.get('token')}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                answered = r.status == 200 and "hello" in r.read().decode()
        except (urllib.error.URLError, socket.timeout) as e:
            answered = False
            print("request failed:", e)
        step("agent's request answered through Gorilla Warden", answered)
        seen = {}
        for _ in range(40):
            code, seen = api("GET", f"/api/agents/{a.get('id')}/check?since={since}")
            if seen.get("seen"):
                break
            time.sleep(0.25)
        ok = bool(seen.get("seen") and seen.get("ok"))
        step("Is it connected? says connected", ok, f"{seen.get('message', '')[:100]} ({time.time() - t0:.1f} s of setup)")
        return ok and store_ok
    finally:
        srv.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--proxy", type=int, default=8790)
    ap.add_argument("--ui", type=int, default=8780)
    ap.add_argument("--data-dir", help="the install's data folder (default: the installed service's)")
    ap.add_argument("--exe", help="make the setup link with this gorilla-warden program (default: this checkout)")
    a = ap.parse_args()
    return 0 if run(a.proxy, a.ui, data_dir=a.data_dir, exe=a.exe) else 1


if __name__ == "__main__":
    sys.exit(main())
