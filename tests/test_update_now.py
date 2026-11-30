# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Update now on a Linux/macOS system install (initech, Nov 17, answer (c)): the dashboard's request goes to the clicking
user's tray with its next programs report (gw/ui.py update_now, local_programs); the tray asks for the
administrator's password with pkexec and runs the root step (gw/tray.py update_now_command, start_update_now)."""
import os
import tempfile
import unittest
from unittest import mock

import gw.ui as gw_ui
from gw import tray
from tests.test_system_programs import TRAY, UIBase, report

OFFER = {"available": True, "choice": "notify", "offer": {"version": "9.9.9"}}


@unittest.skipIf(os.name == "nt", "these routes are 404 on Windows by design")
class DashboardTest(UIBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.user = "alice"
        for p in (mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: True)),
                  mock.patch.object(gw_ui, "peer_user", lambda port, ip: self.user),
                  mock.patch.object(gw_ui.UI, "_updates", lambda s: dict(OFFER))):
            p.start()
            self.addCleanup(p.stop)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)

    async def tray_post(self, user):
        self.user = user
        st, got = await self.j("POST", "/local/programs", report(), headers=TRAY)
        self.assertEqual(st, 200)
        return got.get("update_now")

    async def test_only_the_clicking_users_tray_gets_it_and_only_once(self):
        st, got = await self.j("POST", "/api/update-now", {})
        self.assertEqual((st, got.get("version")), (200, "9.9.9"))
        self.assertIsNone(await self.tray_post("bob"), "never a password prompt on someone else's screen")
        self.assertEqual(await self.tray_post("alice"), "9.9.9")
        self.assertIsNone(await self.tray_post("alice"), "handed out once")

    async def test_a_dashboard_opened_from_another_computer_is_told_to_use_this_one(self):
        self.user = ""
        st, got = await self.j("POST", "/api/update-now", {})
        self.assertEqual(st, 409)
        self.assertIn("on the computer Gorilla Warden runs on", got["error"])
        self.assertIsNone(await self.tray_post("alice"))

    async def test_macos_goes_to_the_user_at_the_screen(self):
        self.user = None            # no /proc (macOS): the tray names itself; the click goes to the console user
        with mock.patch.object(gw_ui, "console_user", lambda: "alice"):
            st, got = await self.j("POST", "/api/update-now", {})
        self.assertEqual((st, got.get("version")), (200, "9.9.9"))
        self.assertIsNone(await self.tray_post_named("bob"))
        self.assertEqual(await self.tray_post_named("alice"), "9.9.9")

    async def tray_post_named(self, name):
        self.user = None
        st, got = await self.j("POST", "/local/programs", dict(report(), user=name), headers=TRAY)
        self.assertEqual(st, 200)
        return got.get("update_now")

    async def test_macos_nobody_at_the_screen_or_another_computer_is_refused(self):
        self.user = None
        with mock.patch.object(gw_ui, "console_user", lambda: ""):
            self.assertEqual((await self.j("POST", "/api/update-now", {}))[0], 409)
        with mock.patch.object(gw_ui, "console_user", lambda: "alice"), \
                mock.patch.object(gw_ui.UI, "_this_computer", lambda s, r: False):
            self.assertEqual((await self.j("POST", "/api/update-now", {}))[0], 409)
        self.assertIsNone(await self.tray_post_named("alice"))

    async def test_a_request_without_a_user_goes_to_no_tray(self):
        import time
        self.c.server.app["ui"]._update_now = {"version": "9.9.9", "user": None, "ts": time.time()}
        self.assertIsNone(await self.tray_post("alice"))

    async def test_nothing_on_offer_or_a_failed_version_is_refused(self):
        for u in ({"available": True}, {"available": True, "offer": {"version": "9.9.9", "failed": True}},
                  {"available": False, "offer": {"version": "9.9.9"}}):
            with mock.patch.object(gw_ui.UI, "_updates", lambda s, u=u: u):
                self.assertEqual((await self.j("POST", "/api/update-now", {}))[0], 409, u)
        self.assertIsNone(await self.tray_post("alice"))

    async def test_refused_while_a_switch_is_still_to_be_finished(self):
        from gw import sysupdate
        with mock.patch.object(gw_ui.sys, "platform", "linux"), \
                mock.patch.object(sysupdate, "unfinished", lambda: ("9.9.8", False)):
            st, got = await self.j("POST", "/api/update-now", {})
        self.assertEqual(st, 409)
        self.assertIn("update to 9.9.8 was cut off", got["error"])
        self.assertIn("systemctl restart", got["error"])
        self.assertIsNone(await self.tray_post("alice"), "no password prompt for it")
        with mock.patch.object(gw_ui.sys, "platform", "linux"), mock.patch.object(sysupdate, "unfinished", lambda: None):
            self.assertEqual((await self.j("POST", "/api/update-now", {}))[0], 200)

    async def test_a_click_no_tray_picked_up_is_dropped(self):
        with mock.patch.object(gw_ui.UI, "UPDATE_NOW_TTL_S", 0.0):
            self.assertEqual((await self.j("POST", "/api/update-now", {}))[0], 200)
            self.assertIsNone(await self.tray_post("alice"))

    async def test_signed_in_dashboard_only_and_not_on_a_per_user_install(self):
        self.assertEqual((await self.j("POST", "/api/update-now", {}, headers={}))[0], 403)
        with mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: False)):
            # a per-user install that can't replace its own program (here: not running as the service)
            st, got = await self.j("POST", "/api/update-now", {})
            self.assertEqual((st, got["error"].split(".")[0]), (409, "This copy of Gorilla Warden can't update itself"))


class TrayTest(unittest.TestCase):
    def test_the_sender_passes_on_only_a_version_number(self):
        from tests.test_system_programs import SenderTest
        state = SenderTest.state(self)
        asked = []
        for got in ({"ok": True, "update_now": "0.6.5"}, {"ok": True, "update_now": "../../x; rm"}, {"ok": True},
                    {"ok": True, "update_now": 5}):
            s = tray.ProgramsSender(state, "http://127.0.0.1:8780", user="alice",
                                    post=lambda url, post=None, got=got: got, on_update=asked.append)
            self.assertTrue(s.tick())
        self.assertEqual(asked, ["0.6.5"])

    def test_the_command_asks_for_the_password_and_runs_roots_program(self):
        ok = lambda c, cwd: None        # noqa: E731
        with tempfile.NamedTemporaryFile() as f, tempfile.NamedTemporaryFile() as pk:
            kw = dict(problem=ok, app=f.name, pkexec=("/nonexistent/pkexec", pk.name), newer=lambda v: True)
            cmd, by_hand = tray.update_now_command("0.6.5", **kw)
            self.assertEqual(cmd, [pk.name, f.name, "update", "system", "--to", "0.6.5"])
            self.assertEqual(by_hand, "sudo gorilla-warden update system --to 0.6.5")
            # a program (or a pkexec) someone else could change is never run with the administrator's password
            self.assertIsNone(tray.update_now_command("0.6.5", **dict(kw, problem=lambda c, cwd: "writable"))[0])
            self.assertIsNone(tray.update_now_command(
                "0.6.5", **dict(kw, problem=lambda c, cwd: "writable" if c == [pk.name] else None))[0])
            self.assertIsNone(tray.update_now_command("0.6.5", **dict(kw, pkexec=("/nonexistent/pkexec",)))[0])
            self.assertEqual(tray.update_now_command("0.6.5;x", **kw), (None, ""))
            # not newer than the installed one: no prompt and no notice at all
            self.assertEqual(tray.update_now_command("0.6.5", **dict(kw, newer=lambda v: False)), (None, ""))

    def test_macos_asks_with_the_system_dialog_and_roots_full_path(self):
        ok = lambda c, cwd: None        # noqa: E731
        with tempfile.NamedTemporaryFile() as f, tempfile.NamedTemporaryFile() as osa:
            kw = dict(problem=ok, app=f.name, osascript=osa.name, newer=lambda v: True)
            cmd, by_hand = tray.update_now_command_mac("0.6.5", **kw)
            self.assertEqual(cmd[0], osa.name)
            self.assertEqual(cmd[-2:], [f.name, "0.6.5"])       # arguments, never part of the script
            script = " ".join(cmd[1:-2])
            self.assertIn("with administrator privileges", script)
            self.assertIn("quoted form of item 1 of argv", script)
            self.assertNotIn(f.name, script)
            self.assertEqual(by_hand, f"sudo {f.name} update system --to 0.6.5")
            self.assertIsNone(tray.update_now_command_mac("0.6.5", **dict(kw, problem=lambda c, cwd: "writable"))[0])
            self.assertIsNone(tray.update_now_command_mac(
                "0.6.5", **dict(kw, problem=lambda c, cwd: "writable" if c == [osa.name] else None))[0])
            self.assertIsNone(tray.update_now_command_mac("0.6.5", **dict(kw, osascript="/nonexistent/osascript"))[0])
            self.assertEqual(tray.update_now_command_mac("0.6.5;x", **kw), (None, ""))
            self.assertEqual(tray.update_now_command_mac("0.6.5", **dict(kw, newer=lambda v: False)), (None, ""))
        self.assertEqual(tray.MAC_APP, "/Library/GorillaWarden/app/gorilla-warden")
        self.assertEqual(tray.OSASCRIPT, "/usr/bin/osascript")

    def test_macos_newer_is_checked_against_the_installed_app(self):
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        os.makedirs(os.path.join(d, "_internal"))
        with open(os.path.join(d, "_internal", "VERSION"), "w") as fh:
            fh.write("0.6.4 (abc1234)\n")     # as every build writes it (Mac mini, Nov 23)
        prog = os.path.join(d, "gorilla-warden")
        open(prog, "w").close()
        kw = dict(problem=lambda c, cwd: None, app=prog, osascript=prog)
        self.assertEqual(tray.update_now_command_mac("0.6.4", **kw), (None, ""))
        self.assertIsNotNone(tray.update_now_command_mac("0.6.5", **kw)[0])

    @unittest.skipIf(os.name == "nt", "macOS (pwd)")
    def test_console_user(self):
        import types
        with tempfile.NamedTemporaryFile() as f:
            self.assertEqual(gw_ui.console_user(f.name, getpw=lambda uid: types.SimpleNamespace(pw_name="alice")),
                             "" if os.stat(f.name).st_uid == 0 else "alice")
        self.assertEqual(gw_ui.console_user("/nonexistent/console"), "")
        # the login window (nobody signed in): /dev/console is root's, and root's screen gets no prompt
        with mock.patch("os.stat", return_value=types.SimpleNamespace(st_uid=0)):
            self.assertEqual(gw_ui.console_user("/dev/console", getpw=lambda uid: types.SimpleNamespace(pw_name="root")), "")

    def test_pkexec_is_never_taken_from_path(self):
        self.assertEqual(tray.PKEXEC, ("/usr/bin/pkexec", "/bin/pkexec"))
        with tempfile.NamedTemporaryFile() as f, mock.patch("shutil.which", side_effect=AssertionError("PATH")):
            tray.update_now_command("0.6.5", problem=lambda c, cwd: None, app=f.name, newer=lambda v: True)

    def test_newer_is_checked_against_the_installed_version(self):
        lib = tempfile.mkdtemp()
        os.makedirs(os.path.join(lib, "versions", "0.6.4"))
        os.symlink("versions/0.6.4", os.path.join(lib, "current"))
        from gw import sysupdate
        with mock.patch.object(sysupdate, "SYS_LIB", lib), tempfile.NamedTemporaryFile() as f:
            run = lambda v: tray.update_now_command(v, problem=lambda c, cwd: None, app=f.name,   # noqa: E731
                                                    pkexec=(f.name,))[0]
            self.assertIsNone(run("0.6.4"))
            self.assertIsNone(run("0.6.3"))
            self.assertIsNotNone(run("0.6.5"))

    @unittest.skipIf(os.name == "nt", "Linux/macOS system install")
    def test_the_real_check_refuses_a_program_outside_roots_folders(self):
        with tempfile.NamedTemporaryFile() as f:          # the user's own temp file
            self.assertIsNone(tray.update_now_command("0.6.5", app=f.name, newer=lambda v: True)[0])

    def test_not_asking_is_written_in_the_tray_log(self):
        """Mac mini, Nov 23: a refused request left no trace anywhere."""
        lines = []
        log = type("L", (), {"write": lambda self, t, once=False: lines.append(t)})()
        self.assertFalse(tray.start_update_now("0.6.5", lambda t, x: None, log, popen=lambda c, **kw: None,
                                               asked=[None], command=lambda v: (None, "")))
        self.assertEqual(len(lines), 1)
        self.assertIn("not asking for 0.6.5", lines[0])

    def test_start_runs_it_in_the_background_or_says_the_line(self):
        ran, told = [], []
        cmd = ["/usr/bin/pkexec", "/opt/gorilla-warden/current/gorilla-warden", "update", "system", "--to", "0.6.5"]
        self.assertTrue(tray.start_update_now("0.6.5", lambda t, x: told.append(x), asked=[None],
                                              popen=lambda c, **kw: ran.append((c, kw["start_new_session"])),
                                              command=lambda v: (cmd, "sudo ...")))
        self.assertEqual((ran, told), ([(cmd, True)], []))
        self.assertFalse(tray.start_update_now("0.6.5", lambda t, x: told.append(x), popen=ran.append, asked=[None],
                                               command=lambda v: (None, "sudo gorilla-warden update system --to 0.6.5")))
        self.assertEqual(told, ["Version 0.6.5 couldn't be installed from here: this computer has no window for asking "
                                "the administrator's password. Ask an administrator of this computer to install it.\n"
                                "Advanced, in a terminal: sudo gorilla-warden update system --to 0.6.5"])

    def test_at_most_one_prompt_every_ten_minutes(self):
        ran, now, asked = [], [1000.0], [None]
        go = lambda: tray.start_update_now("0.6.5", lambda t, x: None, popen=lambda c, **kw: ran.append(c),  # noqa: E731
                                           command=lambda v: (["pk"], ""), clock=lambda: now[0], asked=asked)
        self.assertTrue(go())
        now[0] += tray.ASK_EVERY_S - 1
        self.assertFalse(go())
        now[0] += 1
        self.assertTrue(go())
        self.assertEqual(len(ran), 2)


class ButtonShownTest(UIBase):
    """The page shows Update now only on a Linux system install (u.system); per-user installs update themselves."""
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)

    async def system(self, account, plat):
        with mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: account)), \
                mock.patch.object(gw_ui.sys, "platform", plat):
            st, got = await self.j("GET", "/api/state")
        self.assertEqual(st, 200)
        return got["updates"]["system"]

    @unittest.skipIf(os.name == "nt", "os.name is nt: never a system install")
    async def test_linux_system_install_only(self):
        self.assertTrue(await self.system(True, "linux"))
        self.assertFalse(await self.system(False, "linux"))
        self.assertTrue(await self.system(True, "darwin"))        # the menu-bar item takes it (Nov 18)
        self.assertFalse(await self.system(False, "darwin"))
        self.assertFalse(await self.system(True, "win32"))

    def test_the_page_shows_it_from_u_system_and_posts_to_update_now(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn('$("#update-now-row").classList.toggle("hidden", !(u.system && u.available', js)
        self.assertIn('api("POST", "/api/update-now"', js)

    def test_kens_wording_nov_18(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(root, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn('"Prices: the list that came with this version."', js)
        self.assertNotIn("table built into", js)
        i = html.index('id="update-now-row"')
        block = html[i:html.index("</ol>", i)]
        self.assertLess(block.index('id="update-now"'), block.index('<ol class="mac-steps" id="update-now-steps">'))
        self.assertIn("<li>Click <b>Update now</b>.</li><li>When the ape icon (near the clock, or in the Mac menu bar) "
                      "asks, type this computer's administrator password. Agents may wait a few seconds while it "
                      "switches over.</li>", block)
        self.assertNotIn("click Update now", js)        # the steps say it once, not the offer line too
