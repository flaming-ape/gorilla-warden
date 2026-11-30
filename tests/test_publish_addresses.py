# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's MacBook, Nov 18 (Mac round): no "Set dashboard password...", Python apps' Connect not seen by the Programs
page, Codex listed although not installed. One cause: only the Windows service body (gw/app.py run_service)
published the service's addresses, so the Linux/macOS system service's trays never knew they serve it
(tray_linux.for_system_service) and left out everything that depends on it. This starts the real app the way
the Linux/macOS service does (`gw.app --no-browser`, its own settings) with the published folder pointed at a
scratch one, and checks the tray then decides it serves the system service."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from tests.test_one_process_stop import free_port

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START = """
import sys
from gw import service
RUN_DIR = sys.argv[1]
service._addr_dir = lambda: RUN_DIR      # the system service's /run/gorilla-warden (Linux) or Public folder
sys.argv = ["gw.app", "--config", sys.argv[2], "--no-browser", "--workers", "0"]
from gw import app
app.main()
"""


class PublishedByTheServiceTest(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows: only the service body publishes (to HKLM), never a plain start; "
                                      "WindowsPublishesOnlyFromTheServiceTest")
    def test_the_real_start_publishes_and_the_tray_sees_the_system_service(self):
        d = tempfile.mkdtemp(prefix="gw-publish-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        run_dir, user_dir = os.path.join(d, "run"), os.path.join(d, "user")
        os.mkdir(run_dir)
        os.mkdir(user_dir)
        gp, up = free_port(), free_port()
        with open(os.path.join(d, "gw.toml"), "w", encoding="utf-8") as f:
            f.write(f"[server]\nport = {gp}\ndb = {json.dumps(os.path.join(d, 'gw.db'))}\nkey_store = \"file\"\n"
                    f"[ui]\nport = {up}\n")
        env = {**os.environ, "GW_NO_DESKTOP_ALERTS": "1", "GW_TEST_KEY_DIR": os.path.join(d, "keys")}
        with open(os.path.join(d, "app.log"), "wb") as log:
            app = subprocess.Popen([sys.executable, "-c", START, run_dir, os.path.join(d, "gw.toml")], cwd=ROOT,
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: (app.terminate(), app.wait(20)))
        from gw import service, tray_linux
        got, end = None, time.monotonic() + 60
        while got is None and time.monotonic() < end and app.poll() is None:
            got = service.published_addresses(run_dir)
            time.sleep(0.2)
        with open(os.path.join(d, "app.log"), encoding="utf-8", errors="replace") as f:
            self.assertEqual(got, (f"http://127.0.0.1:{gp}", f"http://127.0.0.1:{up}"), f.read()[-2000:])
        self.assertTrue(tray_linux.for_system_service(user_dir, published=lambda: service.published_addresses(run_dir)))

    def test_a_per_user_install_publishes_nothing(self):
        from gw import app, config as config_mod
        missing = os.path.join(tempfile.gettempdir(), "gw-no-such-run-dir")
        with unittest.mock.patch("gw.service._addr_dir", lambda: missing):
            app.publish(config_mod.Config())
        self.assertFalse(os.path.exists(missing))


class WindowsPublishesOnlyFromTheServiceTest(unittest.TestCase):
    """Windows test PC, Nov 19: the plain start (zip, scratch copy, dev) published too, and on Windows that is
    HKLM: run as an administrator it would point the installed service's tray at its own ports. Only the service
    body (run_service) may publish there; Linux/macOS publish from the plain start (the system service's start)."""

    def calls(self, windows: bool, **kw) -> list:
        from gw import app, config as config_mod
        seen = []
        with unittest.mock.patch("gw.app._windows", lambda: windows), \
             unittest.mock.patch("gw.service.publish_addresses", lambda *a, **k: seen.append(a)):
            app.publish(config_mod.Config(), **kw)
        return seen

    def test_a_plain_start_on_windows_publishes_nothing(self):
        self.assertEqual(self.calls(True), [])

    def test_the_windows_service_body_publishes(self):
        self.assertEqual(len(self.calls(True, service_body=True)), 1)

    def test_a_plain_start_on_linux_and_macos_publishes(self):
        self.assertEqual(len(self.calls(False)), 1)

    def test_run_service_says_it_is_the_service_body(self):
        import inspect
        from gw import app
        self.assertIn("publish(cfg, service_body=True)", inspect.getsource(app.run_service))
        self.assertNotIn("service_body", inspect.getsource(app.main))


if __name__ == "__main__":
    unittest.main()
