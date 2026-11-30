# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Tray icon logic (the Windows drawing part needs a desktop and is checked by hand in Windows Sandbox)."""
import os
import unittest

from gw import tray


class TrayStateTest(unittest.TestCase):
    def test_status_and_actions(self):
        up = {"v": False}
        opened = []
        s = tray.TrayState("http://127.0.0.1:8790", "http://127.0.0.1:8780", opener=opened.append,
                           prober=lambda url: up["v"])
        self.assertTrue(s.refresh())                 # first look counts as a change
        self.assertIn("isn't running", tray.tooltip(s.running))
        self.assertFalse(s.refresh())
        up["v"] = True
        s.act("check")
        self.assertTrue(s.running)
        self.assertEqual(tray.tooltip(s.running), "Gorilla Warden: running")
        self.assertEqual(tray.status_line(s.running), "Gorilla Warden: running")      # first menu line (#9)
        self.assertIn("NOT running", tray.status_line(False))
        s.act("open")
        self.assertEqual(opened, ["http://127.0.0.1:8780"])
        s.act("quit")
        self.assertTrue(s.quit)

    def test_report_a_problem_opens_the_dashboard_form(self):
        opened = []
        s = tray.TrayState("http://127.0.0.1:8790", "http://127.0.0.1:8780", opener=opened.append, prober=lambda u: True)
        self.assertIn(("Report a bug", "report"), s.menu())
        s.act("report")
        self.assertEqual(opened, ["http://127.0.0.1:8780/#report"])

    def test_no_private_inbox_address_anywhere(self):
        """Only support@flamingape.ai may appear (initech, Oct 8): the repo is open source."""
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bad = "agentmail" + ".to"
        r = subprocess.run(["git", "grep", "-l", "-i", bad], cwd=root, capture_output=True, text=True)
        if r.returncode == 128:
            self.skipTest("not a git checkout")
        self.assertEqual(r.stdout.strip(), "", f"{bad} found in: {r.stdout}")

    def test_probe(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertTrue(tray.probe(f"http://127.0.0.1:{port}"))
        finally:
            srv.close()
        self.assertFalse(tray.probe(f"http://127.0.0.1:{port}", timeout=0.5))


    def test_probe_and_dashboard_on_ipv6_only(self):
        """A proxy or dashboard set to listen on "::" or "::1" takes IPv6 only (asyncio sets IPV6_V6ONLY): the tray
        showed "NOT running" and opened a dashboard address nothing answered on."""
        import socket
        import tempfile
        if not socket.has_ipv6:
            self.skipTest("no IPv6")
        srv = socket.socket(socket.AF_INET6)
        srv.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        try:
            srv.bind(("::1", 0))
        except OSError:
            srv.close()
            self.skipTest("no ::1")
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertTrue(tray.probe(f"http://[::1]:{port}"))
        finally:
            srv.close()
        with tempfile.TemporaryDirectory() as d:
            for host, want in (("::", "[::1]"), ("::1", "[::1]"), ("0.0.0.0", "127.0.0.1"), ("localhost", "127.0.0.1")):
                with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
                    f.write(f'[server]\nhost = "{host}"\nport = 9100\n\n[ui]\nhost = "{host}"\nport = 9101\n')
                self.assertEqual(tray.urls(d), (f"http://{want}:9100", f"http://{want}:9101"), host)

class IconTest(unittest.TestCase):
    def test_icons_exist_with_a_tray_size(self):
        import struct
        # the tray icons (the initech's review 8, note 8, style A; the faded red of the slow blink, 0.6.2 test note 3) at
        # every tray size, and the app icon
        paths = [tray.tray_icon_path(n) for n in tray.TRAY_ICONS] + [tray.icon_path()]
        self.assertEqual(len(set(paths)), 6)
        for p in paths:
            with open(p, "rb") as f:
                data = f.read()
            reserved, kind, n = struct.unpack("<HHH", data[:6])
            sizes = [data[6 + 16 * i] for i in range(n)]
            self.assertEqual((reserved, kind), (0, 1))
            self.assertEqual(sizes[:7], [16, 20, 24, 32, 40, 48, 64], p)
        self.assertEqual(tray.tray_icon_path("something else"), tray.tray_icon_path("armed"))


class TrayLogTest(unittest.TestCase):
    def test_writes_once_per_repeated_line_and_rotates(self):
        import tempfile
        from gw.tray import TrayLog
        with tempfile.TemporaryDirectory() as d:
            t = TrayLog(os.path.join(d, "GorillaWarden"), clock=lambda: 0)
            for _ in range(3):
                t.write("can't read notices: ConnectionRefusedError", once=True)
            t.write("1 new notice(s)")
            t.write("can't read notices: ConnectionRefusedError", once=True)    # again after a change
            with open(t.path) as f:
                lines = [l.split("  ", 1)[1] for l in f.read().splitlines()]
            self.assertEqual(lines, ["can't read notices: ConnectionRefusedError", "1 new notice(s)",
                                     "can't read notices: ConnectionRefusedError"])
            t.MAX = 10
            t.write("x")
            self.assertTrue(os.path.exists(t.path + ".1"))

    def test_reader_keeps_the_error(self):
        from gw.tray import NoticeReader

        def boom(url):
            raise OSError("dashboard answered HTTP/1.1 403")
        r = NoticeReader("http://127.0.0.1:8780", fetch=boom)
        self.assertEqual(r.poll(), [])
        self.assertIn("403", r.error)
        r.fetch = lambda url: {"last": 0, "boot": "b", "notices": []}
        r.poll()
        self.assertIsNone(r.error)


class ToastTest(unittest.TestCase):
    def test_words_travel_in_the_environment_not_the_command(self):
        from gw.tray import APP_ID, toast_command
        title, text = "Request blocked", "a/b: model </text><x/>'$(calc)' not allowed"
        cmd, env = toast_command(title, text)
        self.assertTrue(cmd[0].endswith("powershell.exe") and "WindowsPowerShell" in cmd[0])
        self.assertNotIn(text, " ".join(cmd))
        icon = env.pop("GW_TOAST_ICON")
        self.assertTrue(icon.startswith("file:///") and icon.endswith("/static/toast-icon.png"), icon)
        self.assertEqual(env, {"GW_TOAST_TITLE": title, "GW_TOAST_TEXT": text, "GW_TOAST_APP": APP_ID,
                               "GW_TOAST_URL": "", "GW_TOAST_URGENT": "", "GW_TOAST_PRINT": ""})   # always set: none from the tray's own
        self.assertIn("CreateTextNode($env:GW_TOAST_TEXT)", cmd[-1])

    def test_control_characters_dropped(self):
        from gw.tray import toast_command
        _, env = toast_command("t", "a\x00b\x07c\td")
        self.assertEqual(env["GW_TOAST_TEXT"], "abc\td")

    def test_falls_back_to_the_balloon(self):
        from gw.tray import notify_user
        shown = []
        self.assertEqual(notify_user("t", "x", run=lambda c, e: 0, environ={}, fallback=lambda *a: shown.append(a)),
                         "toast")
        self.assertEqual(shown, [])
        self.assertEqual(notify_user("t", "x", run=lambda c, e: 1, environ={}, fallback=lambda *a: shown.append(a)),
                         "balloon (toast failed: exit 1)")

        def missing(c, e):
            raise FileNotFoundError("powershell.exe")
        self.assertIn("FileNotFoundError", notify_user("t", "x", run=missing, environ={}, fallback=lambda *a: shown.append(a)))
        self.assertEqual(len(shown), 2)

    def test_app_id_values(self):
        from gw.tray import app_id_values
        self.assertEqual(app_id_values("C:\\x.ico"), {"DisplayName": "Gorilla Warden", "IconUri": "C:\\x.ico"})


class UninstallAppIdTest(unittest.TestCase):
    def test_the_uninstaller_removes_the_trays_notification_id(self):
        """Beta UI list item 5 #10: the uninstaller removes the key register_app_id writes, by the same app ID,
        for this user and every signed-in user (HKU)."""
        import os
        from gw.tray import APP_ID
        nsi = open(os.path.join(os.path.dirname(__file__), "..", "packaging", "windows", "installer.nsi"),
                   encoding="utf-8").read()
        self.assertIn(f'!define AUMID_KEY "Software\\Classes\\AppUserModelId\\{APP_ID}"', nsi)
        un = nsi[nsi.index('Section "un.${APP}"'):]
        self.assertIn('DeleteRegKey HKCU "${AUMID_KEY}"', un)
        self.assertIn('DeleteRegKey HKU "$2\\${AUMID_KEY}"', un)
        # and the ID to 0.6.3 (the initech's 0.6.3 install check, note b: a new ID for the ape in the header)
        from gw.tray import OLD_APP_IDS
        self.assertIn(f'!define AUMID_OLD_KEY "Software\\Classes\\AppUserModelId\\{OLD_APP_IDS[0]}"', nsi)
        self.assertIn('DeleteRegKey HKCU "${AUMID_OLD_KEY}"', un)
        self.assertIn('DeleteRegKey HKU "$2\\${AUMID_OLD_KEY}"', un)


if __name__ == "__main__":
    unittest.main()
