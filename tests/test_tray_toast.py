# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows toasts for the caution light (docs/beta-ui-list.md item 4): a click opens that alert on this computer's
dashboard, and a stop stays on screen until dismissed. Runs anywhere: only the command and its inputs are checked
here; the toast itself is checked on Windows (harness/vm_boot_windows.py --desktop)."""
import unittest

from gw import tray

UI = "http://127.0.0.1:8780"


class ToastUrlTest(unittest.TestCase):
    def test_alert_and_dashboard(self):
        self.assertEqual(tray.toast_url(UI, 12), "http://127.0.0.1:8780/#alert/12")
        self.assertEqual(tray.toast_url(UI + "/", 12), "http://127.0.0.1:8780/#alert/12")
        self.assertEqual(tray.toast_url(UI, None), "http://127.0.0.1:8780/")

    def test_only_this_computers_dashboard_and_a_number(self):
        for ui, aid in (("http://example.com:8780", 1), ("http://localhost:8780", 1), ("https://127.0.0.1:8780", 1),
                        ("http://127.0.0.1:8780/x", 1), (UI, "1&calc"), (UI, "abc"), (UI, [1])):
            self.assertIsNone(tray.toast_url(ui, aid), (ui, aid))


class ToastCommandTest(unittest.TestCase):
    def test_url_and_urgent_go_in_through_the_environment(self):
        cmd, env = tray.toast_command("Loop stopped at 20:43", "t/a", url=UI + "/#alert/3", urgent=True)
        self.assertEqual((env["GW_TOAST_URL"], env["GW_TOAST_URGENT"]), ("http://127.0.0.1:8780/#alert/3", "1"))
        self.assertNotIn("8780", " ".join(cmd))
        _, env = tray.toast_command("t", "x")
        self.assertEqual((env["GW_TOAST_URL"], env["GW_TOAST_URGENT"]), ("", ""))

    def test_a_url_of_another_shape_is_dropped(self):
        _, env = tray.toast_command("t", "x", url="http://127.0.0.1:8780/#alert/3' onload='x")
        self.assertEqual(env["GW_TOAST_URL"], "")

    def test_script_sets_attributes_through_the_dom(self):
        ps = tray.TOAST_PS
        self.assertIn("SetAttribute('scenario', 'reminder')", ps)
        self.assertIn("SetAttribute('activationType', 'system'); $d.SetAttribute('arguments', 'dismiss')", ps)
        self.assertIn("SetAttribute('launch', $env:GW_TOAST_URL)", ps)
        load = ps.split("LoadXml(", 1)[1].split(")", 1)[0]
        self.assertNotIn("$env", load)             # nothing from outside is parsed as XML

    def test_notify_user_passes_them_on(self):
        seen = []
        tray.notify_user("t", "x", run=lambda c, e: seen.append(e) or 0, environ={}, url=UI + "/#alert/9",
                         urgent=True)
        self.assertEqual((seen[0]["GW_TOAST_URL"], seen[0]["GW_TOAST_URGENT"]), (UI + "/#alert/9", "1"))


class ToastIconTest(unittest.TestCase):
    """The initech's 0.6.2 install test, note 4: Windows showed its generic icon on our notifications (IconUri was the .ico).
    Now a PNG, registered for the app ID and attached to each toast."""
    def test_png_registered_and_attached(self):
        import os
        import struct
        p = tray.toast_icon_path()
        with open(p, "rb") as f:
            head = f.read(24)
        self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", head[16:24]), (128, 128))
        self.assertTrue(tray.app_id_values(p)["IconUri"].endswith("toast-icon.png"))
        self.assertIn("SetAttribute('placement', 'appLogoOverride'); $i.SetAttribute('src', $env:GW_TOAST_ICON)",
                      tray.TOAST_PS)
        self.assertTrue(os.path.exists(p))

    @unittest.skipUnless(__import__("os").name == "nt", "Windows PowerShell")
    def test_windows_builds_the_toast_with_the_icon(self):
        # on a Windows runner: the real PowerShell builds the toast's XML (GW_TOAST_PRINT prints it, shows nothing)
        import os
        import subprocess
        cmd, env = tray.toast_command("Loop stopped", "t/a", url=UI + "/#alert/3", urgent=True)
        out = subprocess.run(cmd, env={**os.environ, **env, "GW_TOAST_PRINT": "1"}, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-500:])
        self.assertIn('placement="appLogoOverride"', out.stdout)
        self.assertIn("toast-icon.png", out.stdout)


class NoticeTest(unittest.TestCase):
    def reader(self, notices):
        answers = [{"last": 0, "boot": "b", "notices": []},
                   {"last": 9, "boot": "b", "notices": notices}]
        r = tray.NoticeReader(UI, fetch=lambda url: answers.pop(0))
        r.poll()                     # the first answer only sets the starting point
        return r.poll()

    def test_id_and_kind_carried_and_still_a_pair(self):
        got = self.reader([{"id": 7, "kind": "loop", "title": "Loop stopped at 20:43", "text": "t/a"},
                           {"id": 8, "kind": "nearing", "title": "Nearing a limit at 20:44", "text": "t/b"},
                           {"id": "8; x", "kind": "blocked", "title": "Request blocked", "text": "t/c"}])
        self.assertEqual(got, [("Loop stopped at 20:43", "t/a"), ("Nearing a limit at 20:44", "t/b"),
                               ("Request blocked", "t/c")])
        self.assertEqual([(n.alert_id, n.urgent) for n in got], [(7, True), (8, False), (None, True)])
        self.assertEqual(tray.toast_url(UI, got[2].alert_id), UI + "/")      # a bad id: just the dashboard

    def test_an_odd_kind_is_not_urgent(self):
        self.assertFalse(tray.Notice("t", "x", 1, ["loop"]).urgent)

    def test_the_more_line_opens_the_dashboard(self):
        n = tray.Notice("Gorilla Warden", "3 more alerts: see the dashboard.")
        self.assertEqual((n.alert_id, n.urgent, tray.toast_url(UI, n.alert_id)), (None, False, UI + "/"))


if __name__ == "__main__":
    unittest.main()
