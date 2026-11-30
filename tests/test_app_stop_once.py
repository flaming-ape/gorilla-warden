# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A role process stopped twice (Ctrl+C or systemd signal the whole group, then the supervisor's terminate()) still
finishes the request it is serving: the second signal used to abort aiohttp's graceful shutdown mid-way."""
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.request

from tests.waits import until

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r"""
import asyncio, sys
from aiohttp import web
from gw.app import stop_once

async def slow(request):
    print("serving", flush=True)
    await asyncio.sleep(2)
    return web.Response(text="done")

app = web.Application()
app.router.add_get("/slow", slow)
async def ready(app):
    print("ready", flush=True)
app.on_startup.append(ready)
web.run_app(stop_once(app), host="127.0.0.1", port=int(sys.argv[1]), print=None, access_log=None)
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipIf(os.name == "nt", "POSIX signals")
class StopOnce(unittest.TestCase):
    def test_second_signal_does_not_cut_in_flight_request(self):
        port = free_port()
        p = subprocess.Popen([sys.executable, "-c", CHILD, str(port)], cwd=ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
        lines = []
        reader = threading.Thread(target=lambda: [lines.append(x.strip()) for x in p.stdout], daemon=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "ready")
            out = {}
            reader.start()

            def get():
                deadline = time.monotonic() + 5
                while True:     # the site may start listening just after on_startup
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=10) as r:
                            out["body"] = r.read().decode()
                        return
                    except ConnectionRefusedError:
                        if time.monotonic() > deadline:
                            raise
                        time.sleep(0.05)
                    except Exception as e:
                        out["error"] = repr(e)
                        return
            t = threading.Thread(target=get)
            t.start()
            self.assertTrue(until(lambda: "serving" in lines))     # the request is in flight
            p.send_signal(signal.SIGINT)        # the terminal's Ctrl+C / systemd's group stop
            time.sleep(0.2)
            p.send_signal(signal.SIGTERM)       # then the supervisor's terminate()
            t.join(15)
            self.assertEqual(out, {"body": "done"})
            self.assertEqual(p.wait(10), 0)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            if reader.is_alive():
                reader.join(5)
            p.stdout.close()


if __name__ == "__main__":
    unittest.main()
