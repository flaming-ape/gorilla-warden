# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""1.1 item #1 (initech, Nov 29 18:32, wording as sent 18:20), Windows part: "Uninstall Gorilla Warden..." in the tray
menu runs the installed uninstall.exe /S /PURGE through Windows' administrator box after DELETE was typed, and a
removal that deletes everything also deletes each user's own folder (AppData\\Roaming\\GorillaWarden), except where
a connection couldn't be undone, and never through a link."""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from gw import connect as c
from gw import tray

HERE = os.path.dirname(os.path.abspath(__file__))


class WinCommandTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-umw-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.app = os.path.join(self.d, "Gorilla Warden")
        os.makedirs(self.app)
        self.tray_exe = os.path.join(self.app, "gorilla-warden-tray.exe")
        self.uninst = os.path.join(self.app, "uninstall.exe")
        open(self.uninst, "wb").close()

    def test_installed_tray_runs_the_silent_uninstaller_deleting_everything(self):
        cmd, by_hand = tray.uninstall_command_win(self.tray_exe, location=lambda: self.app + "\\")
        self.assertEqual(cmd, [self.uninst, "/S", "/PURGE"])
        self.assertEqual(by_hand, f'"{self.uninst}" /PURGE')

    def test_refused_unless_the_tray_is_the_installed_one(self):
        other = os.path.join(self.d, "Downloads", "gorilla-warden")
        os.makedirs(other)
        open(os.path.join(other, "uninstall.exe"), "wb").close()
        for loc in (None, "", other):       # not installed; another folder than the installer recorded
            self.assertIsNone(tray.uninstall_command_win(self.tray_exe, location=lambda: loc)[0])
        os.remove(self.uninst)
        self.assertIsNone(tray.uninstall_command_win(self.tray_exe, location=lambda: self.app)[0])

    def test_start_says_where_to_run_it_by_hand(self):
        told, ran = [], []
        ok = tray.start_uninstall(lambda t, x: "DELETE", lambda t, x: told.append(x),
                                  popen=lambda cmd, **kw: ran.append(cmd),
                                  command=lambda: (None, '"C:\\GW\\uninstall.exe" /PURGE'),
                                  where="in a Command Prompt opened as administrator")
        self.assertFalse(ok)
        self.assertEqual(ran, [])
        self.assertIn('Advanced, in a Command Prompt opened as administrator: "C:\\GW\\uninstall.exe" /PURGE',
                      told[0])
        ok = tray.start_uninstall(lambda t, x: "DELETE", told.append, popen=lambda cmd, **kw: ran.append(cmd),
                                  command=lambda: (["u.exe", "/S", "/PURGE"], "x"))
        self.assertTrue(ok)
        self.assertEqual(ran, [["u.exe", "/S", "/PURGE"]])

    @unittest.skipUnless(os.name == "nt", "pywin32's constants: Windows only")
    def test_window_has_kens_text_a_box_and_cancel_as_default(self):
        import win32con
        t = tray._win_delete_template(tray.UNINSTALL_TITLE, tray.UNINSTALL_TEXT)
        self.assertEqual(t[0][0], tray.UNINSTALL_TITLE)
        texts = {item[1]: item for item in t[1:]}
        self.assertIn(tray.UNINSTALL_TEXT, texts)
        self.assertTrue(texts["Cancel"][4] & win32con.BS_DEFPUSHBUTTON)
        self.assertFalse(texts["Uninstall"][4] & win32con.BS_DEFPUSHBUTTON)
        self.assertEqual(texts["Cancel"][2], win32con.IDCANCEL)
        self.assertEqual([i[2] for i in t[1:] if i[0] == 0x81], [tray.UNINSTALL_EDIT])

    def test_windows_tray_offers_it_only_when_installed(self):
        with open(os.path.join(HERE, "..", "gw", "tray.py"), encoding="utf-8") as f:
            src = f.read()
        run = src[src.index("\ndef run(proxy_url"):]
        self.assertIn("if uninstall_command_win()[0] is not None:", run)
        self.assertIn("start_uninstall(_win_ask_delete, tell, tlog, popen=_win_runas(tlog)", run)


class UserFoldersTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-umf-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.gone = []

    def user(self, name, agents=None, extra=True):
        profile = os.path.join(self.d, "Users", name)
        sd = os.path.join(profile, "AppData", "Roaming", "GorillaWarden")
        os.makedirs(os.path.join(sd, "backups"))
        if agents is not None:
            c._save_state(sd, {"agents": agents})
        if extra:
            with open(os.path.join(sd, "tray.log"), "w") as f:
                f.write("x\n")
        return ("S-1-5-21-9-" + name, profile), sd

    def run_it(self, users, own=None):
        return c.remove_user_folders(users, own=own)

    def test_each_users_folder_deleted_rest_of_appdata_kept(self):
        (u1, sd1), (u2, sd2) = self.user("al", agents={}), self.user("bo")
        keep = os.path.join(os.path.dirname(sd1), "Other app")
        os.makedirs(keep)
        lines = self.run_it([u1, u2])
        self.assertFalse(os.path.exists(sd1))
        self.assertFalse(os.path.exists(sd2))
        self.assertTrue(os.path.isdir(keep))
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("al: deleted "))

    def test_kept_where_a_connection_couldnt_be_undone(self):
        (u, sd) = self.user("cy", agents={"claude-code": {"changes": [], "time": "t"}})
        lines = self.run_it([u])
        self.assertTrue(os.path.isdir(sd))
        self.assertIn("kept", lines[0])
        with open(os.path.join(sd, "connected.json"), "w") as f:
            f.write("{not json")         # an unreadable list: kept as well
        self.run_it([u])
        self.assertTrue(os.path.isdir(sd))

    def test_own_folder_where_appdata_points_elsewhere(self):
        own = os.path.join(self.d, "redirected", "GorillaWarden")
        os.makedirs(own)
        (u, sd) = self.user("dee", agents={})
        lines = self.run_it([u], own=own)
        self.assertFalse(os.path.exists(own))
        self.assertFalse(os.path.exists(sd))
        self.assertEqual(len(lines), 2)
        self.assertEqual(self.run_it([u], own=own), [])      # nothing left: nothing said

    @staticmethod
    def link(target, at):
        """A folder that points somewhere else: on Windows a real NTFS junction made by mklink /J, as anyone can
        (no Developer Mode; initech, Dec 8 after the fixer's audit: the check used to be skipped on Windows); a symlink
        elsewhere."""
        if os.name == "nt":
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", at, target], capture_output=True, text=True)
            assert r.returncode == 0 and c._reparse(at), (r.stdout, r.stderr)
        else:
            os.symlink(target, at)

    def test_never_through_a_link(self):
        target = os.path.join(self.d, "Program Files", "Precious")
        os.makedirs(target)
        open(os.path.join(target, "keep.txt"), "w").close()
        for i, link_at in enumerate(("GorillaWarden", "Roaming")):
            profile = os.path.join(self.d, "Users", f"eve{i}")
            roaming = os.path.join(profile, "AppData", "Roaming")
            if link_at == "Roaming":
                os.makedirs(os.path.join(profile, "AppData"))
                self.link(os.path.join(self.d, "Program Files"), roaming)
                os.rename(target, os.path.join(self.d, "Program Files", "GorillaWarden"))
                target = os.path.join(self.d, "Program Files", "GorillaWarden")
            else:
                os.makedirs(roaming)
                self.link(target, os.path.join(roaming, "GorillaWarden"))
            lines = self.run_it([("S-1-5-21-9-e", profile)])
            self.assertTrue(os.path.isfile(os.path.join(target, "keep.txt")), link_at)
            self.assertIn("isn't a plain folder", lines[0])

    def test_a_link_inside_the_folder_is_removed_not_followed(self):
        """A junction (Windows) or link inside a user's own AppData\\Roaming\\GorillaWarden, pointing at files
        that aren't Gorilla Warden's: the folder goes, the link with it, and nothing it points to."""
        other = os.path.join(self.d, "Program Files", "Precious")
        os.makedirs(os.path.join(other, "deeper"))
        for rel in ("keep.txt", os.path.join("deeper", "keep2.txt")):
            open(os.path.join(other, rel), "w").close()
        (u, sd) = self.user("fred", agents={})
        self.link(other, os.path.join(sd, "backups", "elsewhere"))
        self.link(other, os.path.join(sd, "elsewhere-too"))
        lines = self.run_it([u])
        self.assertTrue(lines and lines[0].startswith("fred: deleted "), lines)
        self.assertFalse(os.path.lexists(sd))
        self.assertTrue(os.path.isfile(os.path.join(other, "keep.txt")))
        self.assertTrue(os.path.isfile(os.path.join(other, "deeper", "keep2.txt")))

    def test_a_folder_that_wont_delete_is_said_and_the_rest_go_on(self):
        (u1, sd1), (u2, sd2) = self.user("fay", agents={}), self.user("gus", agents={})

        def rmtree(p):
            if "fay" in p:
                raise PermissionError(13, "in use")
            shutil.rmtree(p)
        lines = c.remove_user_folders([u1, u2], rmtree=rmtree)
        self.assertIn("couldn't delete", lines[0])
        self.assertFalse(os.path.exists(sd2))

    def test_cli_only_with_the_flag_on_windows(self):
        from gw import service
        calls = []
        with mock.patch.object(c, "disconnect_everywhere", return_value=[]), \
                mock.patch.object(c, "disconnect_every_user", return_value=[]), \
                mock.patch.object(c, "remove_user_folders", side_effect=lambda **k: calls.append(k) or ["x"]), \
                mock.patch.object(service, "installed_data_dir", return_value=None), \
                mock.patch("gw.app.data_dir", return_value=os.path.join(self.d, "mine")), \
                mock.patch("sys.stdout"):
            self.assertEqual(c.main(["disconnect", "--all", "--every-user"]), 0)
            self.assertEqual(calls, [])
            self.assertEqual(c.main(["disconnect", "--all", "--every-user", "--remove-folders"]), 0)
            self.assertEqual(calls, [{"own": os.path.join(self.d, "mine")}] if os.name == "nt" else [])

    def test_uninstaller_deletes_them_only_when_deleting_everything_after_the_trays_stop(self):
        with open(os.path.join(HERE, "..", "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        sec = nsi[nsi.index('Section "un.'):nsi.index("SectionEnd", nsi.index('Section "un.'))]
        self.assertLess(sec.index("Call un.RemoveService"), sec.index("Call un.RemoveUserFolders"))
        self.assertLess(sec.index("Call un.RemoveUserFolders"), sec.index('Delete "$INSTDIR\\gorilla-warden.exe"'))
        fn = nsi[nsi.index("Function un.RemoveUserFolders"):]
        fn = fn[:fn.index("FunctionEnd")]
        self.assertIn("${If} ${SectionIsSelected} ${SecUnData}", fn)
        self.assertIn("connect disconnect --all --every-user --remove-folders", fn)


if __name__ == "__main__":
    unittest.main()
