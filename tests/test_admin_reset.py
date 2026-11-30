# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Admin-only password reset (initech, Nov 13): a forgotten dashboard password is reset only with the computer's
administrator approval (sudo on macOS/Linux, the UAC "Yes" on Windows), so a program running as the normal user,
such as a stopped agent, can't reset it, sign in and disarm. The reset clears the password, signs every browser
out, hands back a new one-time setup link and shows in the Events list."""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import admin, config, setup
from gw.registry import Registry
from gw.store import Store
from gw.ui import UI, make_ui_app
from gw.vault import Vault, check_password, hash_password, token_hash

H = {"X-GW-UI": "1"}


class AdminResetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        q = lambda p: p.replace("\\", "/")
        self.cfg_path = os.path.join(self.d, "gorilla-warden.toml")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(f'[server]\ndb = "{q(os.path.join(self.d, "gorilla-warden.db"))}"\n'
                    f'key_path = "{q(os.path.join(self.d, "master.key"))}"\n')
        self.cfg = config.load(self.cfg_path)
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(self.d, "k")))
        self.addCleanup(self.reg.close)
        self.reg.set_setting("admin_password", hash_password("old-password-1"))
        self.reg.db.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
        self.reg.db.execute("INSERT INTO ui_sessions VALUES('signed-in', ?)", (time.time() + 3600,))

    def run_admin(self, *argv, as_admin: bool, secrets=()):
        out, err, prompts, code = io.StringIO(), io.StringIO(), iter(secrets), 0
        with mock.patch.object(sys, "argv", ["gw.admin", *argv]), \
                mock.patch("getpass.getpass", lambda *_: next(prompts)), \
                mock.patch.object(admin, "is_admin", lambda: as_admin), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                admin.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                err.write(str(e.code))
        return code, out.getvalue(), err.getvalue()

    def state(self):
        db = self.reg.db
        return (self.reg.get_setting("admin_password"), self.reg.get_setting(setup.KEY),
                db.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM user_actions").fetchone()[0])

    def test_refused_without_administrator_approval(self):
        before = self.state()
        for extra in ((), ("--type-password",)):
            code, out, err = self.run_admin("--config", self.cfg_path, "reset-password", *extra, as_admin=False,
                                            secrets=["new-password-1", "new-password-1"])
            self.assertNotEqual(code, 0)
            self.assertIn("administrator approval", err)
            self.assertIn("Nothing was changed", err)
            self.assertNotIn("#setup=", out + err)
        self.assertEqual(self.state(), before)          # same password, still signed in, no link, no Events row
        self.assertTrue(check_password("old-password-1", self.reg.get_setting("admin_password")))
        # refused before anything is looked at: a wrong folder says nothing about what exists
        code, out, err = self.run_admin("--data-dir", os.path.join(self.d, "nope"), "reset-password",
                                        as_admin=False)
        self.assertIn("administrator approval", err)
        self.assertNotIn("no Gorilla Warden settings", err)

    @unittest.skipIf(os.name == "nt", "Windows CI runners are elevated")
    def test_a_normal_user_is_not_an_administrator(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        self.assertFalse(admin.is_admin())
        # and the real check is what main() uses: no patch here
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["gw.admin", "--config", self.cfg_path, "reset-password"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as e:
            admin.main()
        self.assertIn("sudo", str(e.exception.code))
        self.assertTrue(check_password("old-password-1", self.reg.get_setting("admin_password")))

    def test_windows_wording_points_to_the_start_menu_item(self):
        with mock.patch.object(admin.os, "name", "nt"):
            self.assertIn("Gorilla Warden – Reset password", admin.admin_needed())
            self.assertIn("click Yes", admin.admin_needed())

    async def test_reset_gives_a_setup_link_that_sets_a_new_password(self):
        code, out, err = self.run_admin("--config", self.cfg_path, "reset-password", as_admin=True)
        self.assertEqual(code, 0, err)
        link = out.strip().splitlines()[-1]
        self.assertRegex(link, r"^http://127\.0\.0\.1:8780/#setup=[A-Za-z0-9_-]{20,}$")
        pw, tok, sessions, actions = self.state()
        self.assertIsNone(pw)                            # cleared: the setup page asks for a new one
        self.assertEqual(tok, token_hash(link.split("#setup=")[1]))
        self.assertEqual(sessions, 0)                    # every browser signed out
        row = self.reg.db.execute("SELECT tenant, agent, action, text FROM user_actions").fetchone()
        self.assertEqual(row[:3], ("", "", "password_reset"))
        self.assertIn("administrator", row[3])
        # the link works once, on the dashboard's normal setup page; the old password doesn't
        c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await c.start_server()
        try:
            r = await c.get("/api/session", headers=H)
            self.assertTrue((await r.json())["setup_needed"])
            r = await c.post("/api/login", json={"password": "old-password-1"}, headers=H)
            self.assertNotEqual(r.status, 200)
            r = await c.post("/api/setup", json={"password": "new-password-1",
                                                 "setup_token": link.split("#setup=")[1]}, headers=H)
            self.assertEqual(r.status, 200)
            self.assertTrue(check_password("new-password-1", self.reg.get_setting("admin_password")))
            self.assertIsNone(self.reg.get_setting(setup.KEY))
        finally:
            await c.close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux system service")
    def test_finds_the_system_service_first(self):
        with mock.patch("gw.service.SYS_DATA", self.d), mock.patch("gw.setup.system_link_refused", lambda *a: None):
            code, out, err = self.run_admin("reset-password", as_admin=True)
        self.assertEqual(code, 0, err)
        self.assertIn(f"Install: {self.d}", out)
        self.assertIsNone(self.reg.get_setting("admin_password"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux system service")
    def test_setup_link_finds_the_system_service_after_a_reset(self):
        self.run_admin("--config", self.cfg_path, "reset-password", as_admin=True)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("gw.service.SYS_DATA", self.d), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), mock.patch("gw.setup.system_link_refused", lambda *a: None):
            code = setup.main([])
        self.assertEqual(code, 0, err.getvalue())
        self.assertRegex(out.getvalue().strip(), r"#setup=[A-Za-z0-9_-]{20,}$")
        self.assertEqual(self.reg.get_setting(setup.KEY), token_hash(out.getvalue().strip().split("#setup=")[1]))

    def test_typed_password_is_recorded_too(self):
        code, out, err = self.run_admin("--config", self.cfg_path, "reset-password", "--type-password",
                                        as_admin=True, secrets=["new-password-1", "new-password-1"])
        self.assertEqual(code, 0, err)
        self.assertTrue(check_password("new-password-1", self.reg.get_setting("admin_password")))
        self.assertIsNone(self.reg.get_setting(setup.KEY))
        self.assertEqual(self.state()[2:], (0, 1))

    def test_reset_shows_in_my_actions(self):
        self.run_admin("--config", self.cfg_path, "reset-password", as_admin=True)
        ui = types.SimpleNamespace(db=self.reg.db)
        rows = UI._action_events(ui, None, time.time())
        self.assertEqual([(r["kind"], r["agent"]) for r in rows], [("password_reset", "")])
        with open(os.path.join(os.path.dirname(__file__), "..", "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn('password_reset: ["🔑 Password reset (administrator)", "user"]', js)    # a word, not "password"


class SudoTest(unittest.TestCase):
    """Under sudo (root) on macOS/Linux: the caller's own install, and SQLite's files stay the folder owner's."""

    @unittest.skipIf(os.name == "nt", "macOS/Linux only")
    def test_sudo_home_is_the_callers(self):
        import pwd
        me = pwd.getpwuid(os.getuid())
        with mock.patch.object(admin.os, "geteuid", lambda: 0), mock.patch.dict(os.environ, {"SUDO_USER": me.pw_name}):
            self.assertEqual(admin.sudo_home(), me.pw_dir)
        with mock.patch.dict(os.environ, {"SUDO_USER": me.pw_name}):
            if os.geteuid() != 0:
                self.assertIsNone(admin.sudo_home())             # not root: sudo isn't in play
        with mock.patch.object(admin.os, "geteuid", lambda: 0), mock.patch.dict(os.environ, {"SUDO_USER": "root"}):
            self.assertIsNone(admin.sudo_home())
        with mock.patch.object(admin.sys, "platform", "linux"):
            self.assertEqual(admin.default_data_dir("/home/x"), os.path.join("/home/x", ".local", "share",
                                                                             "gorilla-warden"))
        with mock.patch.object(admin.sys, "platform", "darwin"):
            self.assertEqual(admin.default_data_dir("/Users/x"), os.path.join("/Users/x", "Library",
                                                                              "Application Support", "GorillaWarden"))

    @unittest.skipIf(os.name == "nt", "macOS/Linux only")
    def test_writes_as_the_folder_owner_when_root(self):
        calls = []
        st = types.SimpleNamespace(st_uid=1234, st_gid=4321)
        with mock.patch.object(admin.os, "geteuid", lambda: 0), mock.patch.object(admin.os, "stat", lambda p: st), \
                mock.patch.object(admin.os, "setegid", lambda g: calls.append(("gid", g)), create=True), \
                mock.patch.object(admin.os, "seteuid", lambda u: calls.append(("uid", u)), create=True), \
                mock.patch.object(admin.os, "getgroups", lambda: [0, 27], create=True), \
                mock.patch.object(admin.os, "setgroups", lambda g: calls.append(("groups", g)), create=True), \
                mock.patch.dict(os.environ, {"SUDO_USER": ""}):
            with admin.as_owner("/x"):
                calls.append("write")
        self.assertEqual(calls, [("groups", []), ("gid", 4321), ("uid", 1234), "write", ("uid", 0), ("gid", 0),
                                 ("groups", [0, 27])])
        calls.clear()
        with mock.patch.object(admin.os, "seteuid", lambda u: calls.append(u), create=True):
            with admin.as_owner(tempfile.gettempdir() if os.geteuid() != 0 else "/"):
                pass
        self.assertEqual(calls, [])                  # not root (or a root-owned folder): nothing to switch


    @unittest.skipIf(os.name == "nt", "macOS/Linux only")
    def test_under_sudo_only_the_callers_or_the_services_folder(self):
        # the database path comes from settings the user's programs can write: root must not write a SQLite file
        # in a folder of root's (or another account's) because the settings named it (the Nov 14 review)
        import pwd
        me = pwd.getpwuid(os.getuid())
        for uid, ok in ((0, False), (me.pw_uid + 4242, False), (me.pw_uid, True)):
            st = types.SimpleNamespace(st_uid=uid, st_gid=uid)
            with mock.patch.object(admin.os, "geteuid", lambda: 0), mock.patch.object(admin.os, "stat", lambda p: st), \
                    mock.patch.dict(os.environ, {"SUDO_USER": me.pw_name}):
                if ok:
                    admin.as_owner("/x")
                else:
                    with self.assertRaises(PermissionError) as e:
                        admin.as_owner("/x")
                    self.assertIn("nothing was changed", str(e.exception))


if __name__ == "__main__":
    unittest.main()
