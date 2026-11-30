# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-006 (the initech's decision, Nov 2): the dashboard has no HTTPS of its own, so one set to listen where other
computers can reach it sent its password, setup link and sign-ins as plain text, with no warning. Now it's refused
at start unless [ui] tls_handled = true says HTTPS is handled in front of it (or only this computer can reach the
port, as in the Docker image); while it runs that way it says so at start, on every dashboard page and as an alert."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import app, config
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def toml(d: str, ui_host: str, tls: bool | None = None) -> str:
    path = os.path.join(d, "gorilla-warden.toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"[server]\nport = 1\ndb = {json.dumps(os.path.join(d, 'g.db').replace(os.sep, '/'))}\n"
                f"key_store = \"file\"\n\n[ui]\nhost = {json.dumps(ui_host)}\nport = 2\n"
                + ("" if tls is None else f"tls_handled = {'true' if tls else 'false'}\n"))
    return path


class ExposureRuleTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def test_only_this_computers_own_addresses_are_local(self):
        for h in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost"):
            self.assertTrue(config.loopback(h), h)
        for h in ("0.0.0.0", "::", "", "192.168.1.20", "10.0.0.5", "warden.lan"):
            self.assertFalse(config.loopback(h), h)

    def test_reachable_without_tls_handled_is_refused_in_words(self):
        for host in ("0.0.0.0", "::", "192.168.122.1"):
            path = toml(self.d, host)
            cfg = config.load(path)
            self.assertFalse(cfg.ui_tls_handled)
            msg = app.exposure_problem(cfg, path)
            self.assertIn("can't start", msg)
            self.assertIn(host, msg)
            self.assertIn("tls_handled = true", msg)
            self.assertIn('host = "127.0.0.1"', msg)
            self.assertIsNotNone(config.exposure_warning(cfg))
        self.assertIsNotNone(app.exposure_problem(config.load(toml(self.d, "0.0.0.0", False)), "x"))

    def test_tls_handled_lets_it_start_with_a_warning(self):
        cfg = config.load(toml(self.d, "0.0.0.0", True))
        self.assertTrue(cfg.ui_tls_handled)
        self.assertIsNone(app.exposure_problem(cfg, "x"))
        self.assertIn("can be read on the network", config.exposure_warning(cfg))

    def test_the_default_and_local_hosts_are_unchanged(self):
        self.assertIsNone(app.exposure_problem(config.Config(), "x"))
        self.assertIsNone(config.exposure_warning(config.Config()))
        for host in ("127.0.0.1", "::1", "localhost"):
            cfg = config.load(toml(self.d, host))
            self.assertIsNone(app.exposure_problem(cfg, "x"))
            self.assertIsNone(config.exposure_warning(cfg))

    def test_tls_handled_must_be_true_or_false(self):
        path = os.path.join(self.d, "bad.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write('[ui]\nhost = "0.0.0.0"\ntls_handled = "yes"\n')
        with self.assertRaises(config.ConfigError):
            config.load(path)

    def test_the_docker_image_sets_it(self):
        cfg = config.load(os.path.join(ROOT, "packaging", "docker", "gorilla-warden.toml"))
        self.assertTrue(config.ui_exposed(cfg))
        self.assertTrue(cfg.ui_tls_handled)
        self.assertIsNone(app.exposure_problem(cfg, "x"))

    def test_the_app_refuses_to_start(self):
        path = toml(self.d, "0.0.0.0")
        env = {**os.environ, "GW_NO_DESKTOP_ALERTS": "1", "GW_TEST_KEY_DIR": os.path.join(self.d, "keys")}
        r = subprocess.run([sys.executable, "-m", "gw.app", "--config", path, "--no-browser"], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("the dashboard is set to listen on 0.0.0.0", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "g.db")))     # refused before anything started

    def test_the_windows_service_body_refuses_too(self):
        toml(self.d, "0.0.0.0")
        with self.assertRaises(RuntimeError) as e:
            app.run_service(self.d, None)
        self.assertIn("tls_handled = true", str(e.exception))


class ExposureDashboardTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, ui_host: str):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"), ui_host=ui_host, ui_tls_handled=True)
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.ui = make_ui_app(self.cfg, self.reg)
        self.c = TestClient(TestServer(self.ui))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)
        self.assertEqual((await uiauth.sign_up(self.c, self.cfg.db)).status, 200)

    async def state(self):
        st, s = await uiauth.call(self.c, self.cfg.db, "GET", "/api/state", None, {"X-GW-UI": "1"})
        self.assertEqual(st, 200)
        return s

    async def test_a_reachable_dashboard_says_so_on_every_page_and_as_an_alert(self):
        await self.start("0.0.0.0")
        self.assertIn("no HTTPS of its own", (await self.state())["exposure"])
        book = self.ui["ui"].alerts
        self.ui["ui"].check_health()
        self.ui["ui"].check_health()
        warned = [a for a in book.recent() if a["kind"] == "warden"]
        self.assertEqual(len(warned), 1)                    # once per start, not every check
        self.assertIn("other computers can reach", warned[0]["text"])

    async def test_a_local_dashboard_shows_nothing(self):
        await self.start("127.0.0.1")
        self.assertIsNone((await self.state())["exposure"])
        self.ui["ui"].check_health()
        self.assertEqual([a for a in self.ui["ui"].alerts.recent() if a["kind"] == "warden"], [])
