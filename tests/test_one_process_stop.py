# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""`gw.app --workers 0` (everything in one process) stopped by SIGTERM (systemd, launchd, docker stop, kill) died at
once: the log rows of requests answered in its last moments were lost, and no kept-rows file was written (seen
Nov 2 while hardening the Gemini harness; 6 of 6 lost when stopped right after the answer). It now stops the way
Ctrl+C does: requests in flight finish and the queued rows are written."""
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    try:
        return s.getsockname()[1]
    finally:
        s.close()


def wait_port(port: int, proc) -> None:
    for _ in range(300):
        if proc.poll() is not None:
            raise AssertionError(f"exited early: {proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"port {port} never opened")


@unittest.skipIf(os.name == "nt", "no SIGTERM from outside on Windows (the service stops through its own event)")
class OneProcessStopTest(unittest.TestCase):
    def test_sigterm_right_after_an_answer_keeps_its_row(self):
        d = tempfile.mkdtemp()
        fp, gp, up = free_port(), free_port(), free_port()
        db = os.path.join(d, "g.db")
        with open(os.path.join(d, "gw.toml"), "w", encoding="utf-8") as f:
            f.write(f"[server]\nport = {gp}\ndb = {json.dumps(db)}\nkey_store = \"file\"\n[ui]\nport = {up}\n"
                    f"[upstreams]\nopenai = \"http://127.0.0.1:{fp}\"\nanthropic = \"http://127.0.0.1:{fp}\"\n")
        env = {**os.environ, "GW_NO_DESKTOP_ALERTS": "1", "GW_TEST_KEY_DIR": os.path.join(d, "keys")}
        fake = subprocess.Popen([sys.executable, "-m", "fakeprovider.server", "--port", str(fp)], cwd=ROOT, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (fake.kill(), fake.wait()))
        log = open(os.path.join(d, "app.log"), "w")
        self.addCleanup(log.close)
        app = subprocess.Popen([sys.executable, "-m", "gw.app", "--config", os.path.join(d, "gw.toml"), "--no-browser",
                                "--workers", "0"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: app.poll() is None and (app.kill(), app.wait()))
        wait_port(fp, fake)
        wait_port(gp, app)
        body = json.dumps({"model": "claude-haiku-4-5", "max_tokens": 20,
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{gp}/t/initech/team/a/v1/messages", body,
                                     {"x-api-key": "fake-stop", "anthropic-version": "2023-06-01",
                                      "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            self.assertEqual(r.status, 200)
            r.read()
        app.send_signal(signal.SIGTERM)          # at once: the row is still queued for the database
        self.assertEqual(app.wait(20), 0)        # a clean stop, not killed by the signal (-15)
        con = sqlite3.connect(db)
        try:
            self.assertEqual(con.execute("SELECT tenant, agent, status FROM requests").fetchall(), [("initech", "a", 200)])
        finally:
            con.close()
