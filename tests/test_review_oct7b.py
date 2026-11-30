# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Second review of the Oct 7 changes: the dashboard shows the limits the proxy enforces (config file's
included); uninstall --purge never deletes a database outside the data folder or a key named relative to the
shell's folder; the key move of an older non-default folder takes that folder's own key name."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import app, config, service
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

H = {"X-GW-UI": "1"}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DashboardShowsEnforcedLimitsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"),
                                 agents={"initech/*": config.AgentCfg(on_limit="block", max_tokens_per_hour=100)})
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        await uiauth.sign_up(self.c, self.cfg.db)

    async def asyncTearDown(self):
        await self.c.close()

    async def test_agent_card_reads_the_enforced_settings(self):
        self.reg.add_agent("initech", "default", "x", None, {"on_limit": "warn", "max_usd_per_day": 2.0})
        r = await self.c.get("/api/state", headers=H)
        a = json.loads(await r.read())["agents"][0]
        self.assertEqual(a["settings"], {"on_limit": "warn", "max_usd_per_day": 2.0})   # the dashboard's own
        eff = a["effective"]                                                             # what the proxy applies
        self.assertEqual((eff["on_limit"], eff["max_tokens_per_hour"], eff["max_usd_per_day"]), ("block", 100, 2.0))
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertNotIn("a.settings.on_limit", js)       # the card's "warns at limit" came from the dashboard alone
        self.assertNotIn("limitText(a.settings)", js)


class PurgeKeepsOthersFilesTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        # Windows takes ~ from USERPROFILE and the app's folders from LOCALAPPDATA/APPDATA/ProgramData: without
        # these, the tests touched the machine's real Gorilla Warden folders on Windows (CI, 2026-10-07)
        env = {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
               "XDG_DATA_HOME": os.path.join(self.home, ".local", "share"), "USERPROFILE": self.home, "LOCALAPPDATA": os.path.join(self.home, "AppData", "Local"), "APPDATA": os.path.join(self.home, "AppData", "Roaming"), "ProgramData": os.path.join(self.home, "ProgramData")}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(service, "platform", return_value="linux")):
            p.start()
            self.addCleanup(p.stop)

    def main(self, argv):
        out = io.StringIO()
        with mock.patch("builtins.input", return_value="DELETE"), \
                mock.patch.object(service, "uninstall", return_value="removed"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = service.main(argv)
        return rc, out.getvalue()

    def folder(self, name, server):
        d = os.path.join(self.home, name)
        os.makedirs(d)
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("[server]\n" + server.replace("\\", "/"))   # TOML-safe on Windows
        return d

    def test_database_outside_the_folder_is_kept(self):
        other = os.path.join(self.home, "elsewhere", "shared.db")
        os.makedirs(os.path.dirname(other))
        for s in ("", "-wal"):
            open(other + s, "w").close()
        key = os.path.join(self.home, "k.key")
        open(key, "w").close()
        d = self.folder("d", f'db = "{other}"\nkey_path = "{key}"\n')
        rc, out = self.main(["uninstall", "--purge", "--data-dir", d])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(other) and os.path.exists(other + "-wal"))
        self.assertIn(f"Kept {other}".replace("\\", "/"), out.replace("\\", "/"))   # path as the config spells it
        self.assertFalse(os.path.exists(key))             # the folder's own key still goes
        self.assertFalse(os.path.exists(d))

    def test_relative_key_path_is_not_resolved_against_this_shell(self):
        cwd = os.path.join(self.home, "cwd")
        os.makedirs(cwd)
        open(os.path.join(cwd, "gw.db.key"), "w").close()    # another install's key, where the shell happens to be
        d = self.folder("d", 'db = "gw.db"\n')
        here = os.getcwd()
        os.chdir(cwd)
        try:
            rc, out = self.main(["uninstall", "--purge", "--data-dir", d])
        finally:
            os.chdir(here)
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(cwd, "gw.db.key")))
        self.assertIn("Kept gw.db.key", out)

    # where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
    # since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_key_move_of_an_older_custom_folder_takes_its_own_name(self):
        from cryptography.fernet import Fernet
        d = os.path.join(self.home, "custom")
        os.makedirs(d)
        old = os.path.join(d, "master.key")
        with open(old, "wb") as f:
            f.write(Fernet.generate_key())
        cp = os.path.join(d, "gorilla-warden.toml")
        with open(cp, "w") as f:
            q = lambda p: p.replace("\\", "/")              # TOML-safe on Windows, as the app writes paths
            f.write(f'[server]\ndb = "{q(d)}/gorilla-warden.db"\nkey_path = "{q(old)}"\n')
        with contextlib.redirect_stdout(io.StringIO()):
            app.migrate_key(cp, config.load(cp))
        moved = config.load(cp).key_path
        self.assertEqual(os.path.basename(moved), f"master-{app.key_tag(d)}.key")
        # so the default folder made later doesn't share it, and its purge can't delete this folder's key
        self.assertNotEqual(config.load(app.ensure_config(app.data_dir())).key_path, moved)


if __name__ == "__main__":
    unittest.main()
