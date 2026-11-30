# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 18 (answer 3a): on the macOS system install the menu bar's "Set dashboard password..." asks for the Mac's
administrator password (osascript "with administrator privileges"), then root's own dialog asks the user for the new
dashboard password (gw/admin.py password_dialog). The page before setup says so."""
import os
import unittest
from unittest import mock

from gw import tray, ui as gw_ui


class MenuItemTest(unittest.TestCase):
    def state(self):
        return tray.TrayState("http://p", "http://u", prober=lambda u: True)

    def test_only_where_the_mac_tray_gives_it(self):
        st = self.state()
        self.assertNotIn(tray.SET_PASSWORD, [l for l, _ in st.menu()])
        clicks = []
        st.set_password = lambda: clicks.append(1)
        rows = st.menu()
        labels = [l for l, _ in rows]
        i = labels.index(tray.SET_PASSWORD)
        self.assertEqual(rows[i + 1], (None, None))             # just above the separator and Quit
        self.assertTrue(labels[i + 2].startswith("Quit"))
        st.act("set-password")
        self.assertEqual(clicks, [1])

    def test_command_is_the_admin_dialog_running_the_root_program(self):
        app, osa = "/Library/GorillaWarden/app/gorilla-warden", "/usr/bin/osascript"
        with mock.patch("os.path.isfile", lambda p: p in (app, osa)):
            cmd, by_hand = tray.set_password_command_mac("alice", problem=lambda paths, owner: None)
        self.assertEqual(cmd[0], osa)
        self.assertEqual(cmd[-2:], [app, "alice"])                  # arguments, never part of the script
        script = " ".join(cmd[1:-2])
        self.assertIn("with administrator privileges", script)
        self.assertIn('" admin password-dialog --for "', script)
        self.assertIn("quoted form of item 1 of argv", script)
        self.assertNotIn("alice", script)
        self.assertEqual(by_hand, f"sudo {app} admin reset-password --type-password")

    @unittest.skipIf(os.name == "nt", "the Mac menu bar (pwd)")
    def test_refused_program_or_odd_user_gives_the_terminal_line(self):
        app = "/Library/GorillaWarden/app/gorilla-warden"
        with mock.patch("os.path.isfile", lambda p: True):
            self.assertIsNone(tray.set_password_command_mac("alice", problem=lambda paths, o: "not root's")[0])
            self.assertIsNone(tray.set_password_command_mac("-x", problem=lambda paths, o: None)[0])
        told, ran = [], []
        ok = tray.start_set_password(lambda t, x: told.append(x), user="alice", popen=lambda *a, **k: ran.append(a),
                                     command=lambda u: (None, f"sudo {app} admin reset-password --type-password"))
        self.assertFalse(ok)
        self.assertEqual(ran, [])
        self.assertIn("\n\nAdvanced, in Terminal: sudo ", told[0])       # the command only on the Advanced line
        self.assertNotIn("sudo", told[0].split("Advanced")[0])
        ok = tray.start_set_password(lambda t, x: told.append(x), user="alice", popen=lambda *a, **k: ran.append(a),
                                     command=lambda u: (["/usr/bin/osascript", u], ""))
        self.assertTrue(ok)
        self.assertEqual(ran, [(["/usr/bin/osascript", "alice"],)])

    @unittest.skipIf(os.name == "nt", "POSIX accounts")
    def test_the_user_is_this_process_account_not_the_environment(self):
        import pwd
        got = []
        with mock.patch.dict(os.environ, {"USER": "someone-else", "LOGNAME": "someone-else"}):
            tray.start_set_password(lambda *a: None, popen=lambda *a, **k: None,
                                    command=lambda u: (got.append(u), (["x"], ""))[1])
        self.assertEqual(got, [pwd.getpwuid(os.getuid()).pw_name])

    def test_mac_tray_wires_it_for_the_system_install(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "tray_mac.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("if for_system_service(folder):")
        self.assertIn("state.set_password = lambda: start_set_password(tell, tlog)", src[i:i + 400])


class HintTest(unittest.TestCase):
    def test_mac_system_install_hint(self):
        with mock.patch("sys.platform", "darwin"), mock.patch.dict(os.environ, {"GW_CONTAINER": ""}), \
                mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: True)):
            hint = gw_ui.UI.setup_hint()
        self.assertEqual(hint, gw_ui.MAC_SETUP_HINT)
        self.assertIn("Set dashboard password", hint)
        self.assertNotIn("setup-link", hint)
        self.assertIn("sudo /Library/GorillaWarden/app/gorilla-warden admin reset-password --type-password", hint)

    def test_page_has_no_form_there_and_moves_on_once_set(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(root, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("showAuth(s.setup_needed, s.setup_hint, s.setup_by_dialog)", js)
        self.assertIn('$("#auth-form").classList.toggle("by-dialog", dialog);', js)
        self.assertIn("if (!s.setup_needed) { clearInterval(dialogWait); showAuth(false); }", js)
        self.assertIn("#auth-form.by-dialog > :not(#auth-hint) { display: none; }", html)
        # The initech's wording (Nov 18)
        for text in ('"Set your dashboard password"',
                     '"On a Mac, the password is set outside the browser, so no other program can set it before you."',
                     "<li>Click the ape icon in the menu bar.</li>", "<li>Choose <b>Set dashboard password</b>.</li>",
                     "<li>Enter your Mac's password when asked, then choose your dashboard password.</li></ol>",
                     "This page turns into Sign in by itself once it's set.", "Advanced, in Terminal:",
                     'const MAC_SETUP_CMD = "sudo /Library/GorillaWarden/app/gorilla-warden admin reset-password '
                     '--type-password";'):
            self.assertIn(text, js)
        # the command breaks only between words: each word in a no-wrap span
        self.assertIn('MAC_SETUP_CMD.split(" ").map(w => `<span>${esc(w)}</span>`).join(" ")', js)
        self.assertIn(".mac-cmd span { white-space: nowrap; }", html)
        with mock.patch("sys.platform", "darwin"), mock.patch.dict(os.environ, {"GW_CONTAINER": ""}), \
                mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: True)):
            self.assertTrue(gw_ui.UI.setup_by_dialog())
        with mock.patch("sys.platform", "linux"), \
                mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: True)):
            self.assertFalse(gw_ui.UI.setup_by_dialog())        # Linux keeps the setup link

    def test_others_unchanged(self):
        with mock.patch("sys.platform", "darwin"), mock.patch.dict(os.environ, {"GW_CONTAINER": ""}), \
                mock.patch("os.name", "posix"), \
                mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: False)):
            self.assertIn("setup-link --open", gw_ui.UI.setup_hint())


if __name__ == "__main__":
    unittest.main()
