# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""1.1 item #1, Linux part (initech, Nov 29 18:32, point 5): "Uninstall Gorilla Warden..." in the tray of the system
install: the initech's warning window (zenity / kdialog), then the desktop's password prompt (pkexec) and the installed
program's `service uninstall --system --purge --confirmed --remove-app`, which also stops every user's tray, deletes
each user's own small folder and removes the program."""
import os
import shutil
import subprocess
import tempfile
import types
import unittest

from gw import service, tray, tray_linux
from tests.test_system_service import Rec


class CommandTest(unittest.TestCase):
    def test_installed_program_through_pkexec(self):
        ok = lambda cmd, cwd: None      # noqa: E731
        cmd, by_hand = tray.uninstall_command_linux(problem=ok, isfile=lambda p: True)
        self.assertEqual(cmd, ["/usr/bin/pkexec", "/opt/gorilla-warden/current/gorilla-warden", "service", "uninstall",
                               "--system", "--purge", "--confirmed", "--remove-app"])
        self.assertEqual(by_hand, "sudo gorilla-warden service uninstall --system --purge --confirmed --remove-app")

    def test_the_deb_program_when_there_is_no_one_line_install(self):
        cmd, _ = tray.uninstall_command_linux(problem=lambda c, d: None,
                                              isfile=lambda p: p != "/opt/gorilla-warden/current/gorilla-warden")
        self.assertEqual(cmd[1], "/opt/gorilla-warden/gorilla-warden")

    def test_refused_when_the_program_or_pkexec_could_be_changed(self):
        bad = lambda which: (lambda cmd, cwd: "changeable" if cmd[0] in which else None)    # noqa: E731
        self.assertIsNone(tray.uninstall_command_linux(problem=bad(tray.LINUX_UNINSTALL_APPS),
                                                       isfile=lambda p: True)[0])
        self.assertIsNone(tray.uninstall_command_linux(problem=bad(tray.PKEXEC), isfile=lambda p: True)[0])
        self.assertIsNone(tray.uninstall_command_linux(problem=lambda c, d: None, isfile=lambda p: False)[0])
        cmd, _ = tray.uninstall_command_linux(problem=bad(("/usr/bin/pkexec",)), isfile=lambda p: True)
        self.assertEqual(cmd[0], "/bin/pkexec")

    def test_click_goes_to_pkexec_only_after_delete(self):
        told, started = [], []
        cmd = (["/usr/bin/pkexec", "/x"], "line")
        for typed, want in (("DELETE", 1), ("delete", 0), (None, 0), ("", 0)):
            started.clear()
            tray.start_uninstall(lambda t, x: typed, lambda *a: told.append(a), popen=lambda c, **k: started.append(c),
                                 command=lambda: cmd, where="in a terminal")
            self.assertEqual(len(started), want, typed)
        told.clear()
        tray.start_uninstall(lambda t, x: "DELETE", lambda *a: told.append(a), popen=lambda c, **k: None,
                             command=lambda: (None, "sudo x"), where="in a terminal")
        self.assertIn("Advanced, in a terminal: sudo x", told[0][1])


class DialogTest(unittest.TestCase):
    def run_with(self, have, rc, out):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, rc, out, "")
        ask = tray_linux.ask_delete_dialog(which=lambda n: f"/usr/bin/{n}" if n == have else None, run=run)
        return ask, calls

    def test_zenity(self):
        ask, calls = self.run_with("zenity", 0, "DELETE\n")
        self.assertEqual(ask(tray.UNINSTALL_TITLE, tray.UNINSTALL_TEXT), "DELETE")
        c = calls[0]
        self.assertEqual(c[:2], ["/usr/bin/zenity", "--entry"])
        self.assertEqual(c[c.index("--title") + 1], tray.UNINSTALL_TITLE)
        self.assertEqual(c[c.index("--text") + 1], tray.UNINSTALL_TEXT)
        self.assertEqual(c[c.index("--ok-label") + 1], "Uninstall")
        ask, _ = self.run_with("zenity", 1, "")
        self.assertIsNone(ask("t", "x"))       # Cancel or the window's X

    def test_kdialog(self):
        ask, calls = self.run_with("kdialog", 0, "DELETE\n")
        self.assertEqual(ask(tray.UNINSTALL_TITLE, tray.UNINSTALL_TEXT), "DELETE")
        self.assertEqual(calls[0][:4], ["/usr/bin/kdialog", "--title", tray.UNINSTALL_TITLE, "--inputbox"])
        ask, _ = self.run_with("kdialog", 1, "")
        self.assertIsNone(ask("t", "x"))

    def test_no_dialog_program_no_row(self):
        self.assertIsNone(tray_linux.ask_delete_dialog(which=lambda n: None))

    @unittest.skipUnless(shutil.which("zenity"), "needs zenity")
    def test_zenity_knows_every_option(self):
        # an option this zenity doesn't know ends it at once with an error, before any window (no display needed)
        r = subprocess.run(["zenity", "--entry", "--title", "t", "--text", "x", "--ok-label", "Uninstall",
                            "--cancel-label", "Cancel", "--width", "460", "--help-all"],
                           capture_output=True, text=True, timeout=30)
        for opt in ("--entry", "--title", "--text", "--ok-label", "--cancel-label", "--width"):
            self.assertIn(opt, r.stdout)


@unittest.skipIf(os.name == "nt", "Linux system service")
class StopTraysTest(unittest.TestCase):
    def test_only_this_installs_trays(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        lib = os.path.join(root, "opt", "gorilla-warden")
        os.makedirs(os.path.join(lib, "versions", "1"))
        other = os.path.join(root, "home", "gorilla-warden")
        os.makedirs(other)
        proc = os.path.join(root, "proc")
        for pid, exe, args in (("10", f"{lib}/versions/1/gorilla-warden", [b"x", b"tray"]),
                               ("11", f"{lib}/versions/1/gorilla-warden", [b"x", b"service", b"uninstall"]),
                               ("12", f"{other}/gorilla-warden", [b"x", b"tray"]),        # a user's own install
                               ("13", "/usr/bin/python3", [b"python3", b"tray"])):
            os.makedirs(os.path.join(proc, pid))
            os.symlink(exe, os.path.join(proc, pid, "exe"))
            with open(os.path.join(proc, pid, "cmdline"), "wb") as f:
                f.write(b"\0".join(args) + b"\0")
        os.makedirs(os.path.join(proc, "self"))
        killed = []
        n = service.linux_stop_trays(lib, proc=proc, kill=lambda pid, sig: killed.append(pid))
        self.assertEqual((n, killed), (1, [10]))


@unittest.skipIf(os.name == "nt", "Linux system service")
class PurgeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        service.install_system_linux(["/opt/gorilla-warden/current/gorilla-warden"], runner=Rec(), root=self.root,
                                     chown=lambda *a: None, euid=lambda: 0,
                                     account=lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1))
        self.homes = {u: os.path.join(self.root, "home", u) for u in ("initech", "casey", "amy", "bob")}
        for u in ("initech", "casey", "amy"):
            d = os.path.join(self.homes[u], ".local", "share", "gorilla-warden")
            os.makedirs(d)
            with open(os.path.join(d, "connected.json"), "w") as f:
                f.write('{"agents": {}}')
        with open(os.path.join(self.homes["amy"], ".local", "share", "gorilla-warden", "gorilla-warden.toml"), "w"):
            pass        # amy's own per-user install
        os.makedirs(self.homes["bob"])
        self.users = [(u, h) for u, h in self.homes.items()] + [("gorilla-warden", self.root)]
        lib = self.root + service.SYS_LIB
        os.makedirs(os.path.join(lib, "versions", "0.7.0"))
        os.symlink(os.path.join(lib, "versions", "0.7.0"), os.path.join(lib, "current"))
        open(os.path.join(lib, ".current.tmp1"), "w").close()
        os.makedirs(self.root + service.SYS_UPDATE_STATE)

    class Fails(Rec):       # casey's undo fails
        def run(self, args, check=True):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[:3] == ["runuser", "-u", "casey"] else 0, "", "")

    def uninstall(self, r, **kw):
        order = []
        msg = service.uninstall_system_linux(r, root=self.root, euid=lambda: 0, cmd=["/p"], cwd=None,
                                             users=self.users, stop_trays=lambda: order.append(len(r.calls)), **kw)
        return msg, order

    def test_everything_from_the_tray(self):
        r = self.Fails()
        msg, order = self.uninstall(r, purge=True, remove_app=True)
        self.assertEqual(order, [1])        # trays stopped after the service, before any connection is undone
        rm = [c for c in r.calls if "/bin/rm" in c]
        self.assertEqual(rm, [["runuser", "-u", "initech", "--", "/bin/rm", "-rf", "--",
                               os.path.join(self.homes["initech"], ".local", "share", "gorilla-warden")]])
        self.assertIn("casey: kept", msg)     # the backups are the way back
        self.assertIn("amy: kept", msg)     # her own install
        self.assertIn("own install", msg)
        self.assertLess(r.calls.index(rm[0]), r.calls.index(["userdel", "gorilla-warden"]))
        self.assertFalse(os.path.exists(self.root + service.SYS_STATE))
        self.assertFalse(os.path.lexists(self.root + service.SYS_LIB))
        self.assertFalse(os.path.exists(self.root + service.SYS_UPDATE_STATE))
        self.assertTrue(msg.endswith("Deleted the program (/opt/gorilla-warden)."), msg)

    def test_plain_purge_keeps_the_program(self):
        msg, order = self.uninstall(Rec(), purge=True)
        self.assertEqual(order, [1])
        self.assertTrue(os.path.isdir(self.root + service.SYS_LIB + "/versions"))
        self.assertNotIn("program", msg.split("\n")[-1])

    def test_plain_uninstall_stops_no_tray_and_deletes_no_folder(self):
        r = Rec()
        msg, order = self.uninstall(r)
        self.assertEqual(order, [])
        self.assertFalse([c for c in r.calls if "/bin/rm" in c])
        self.assertTrue(os.path.isdir(self.root + service.SYS_LIB + "/versions"))

    def test_other_files_in_the_program_folder_stay(self):
        open(self.root + service.SYS_LIB + "/notes.txt", "w").close()
        msg, _ = self.uninstall(Rec(), purge=True, remove_app=True)
        self.assertEqual(os.listdir(self.root + service.SYS_LIB), ["notes.txt"])
        self.assertIn("is kept", msg)

    def test_the_deb_goes_through_dpkg(self):
        open(self.root + service.DEB_APP, "w").close()

        class Deb(Rec):
            def run(self, args, check=True):
                self.calls.append(args)
                return subprocess.CompletedProcess(args, 0, "install ok installed" if args[0] == "dpkg-query" else "",
                                                   "")
        r = Deb()
        msg = service.remove_system_app_linux(r, self.root, which=lambda n: "/usr/bin/" + n)
        self.assertEqual(r.calls[-1], ["dpkg", "--purge", "gorilla-warden"])
        self.assertIn("package is removed", msg)

    def test_a_deb_dpkg_left_unconfigured_goes_too(self):
        # seen in the VM: a dependency problem leaves it "install ok unpacked", its program in place
        open(self.root + service.DEB_APP, "w").close()
        for status, purged in (("install ok unpacked", True), ("install ok half-configured", True),
                               ("deinstall ok config-files", False), ("unknown ok not-installed", False)):
            class Deb(Rec):
                def run(self, args, check=True):
                    self.calls.append(args)
                    return subprocess.CompletedProcess(args, 0, status if args[0] == "dpkg-query" else "", "")
            r = Deb()
            service.remove_system_app_linux(r, self.root, which=lambda n: "/usr/bin/" + n)
            self.assertEqual(["dpkg", "--purge", "gorilla-warden"] in r.calls, purged, status)

    def test_after_an_earlier_uninstall(self):
        service.uninstall_system_linux(Rec(), root=self.root, euid=lambda: 0, users=self.users,
                                       stop_trays=lambda: None)
        r, order = Rec(), []
        msg = service.uninstall_system_linux(r, root=self.root, euid=lambda: 0, purge=True, remove_app=True,
                                             users=self.users, stop_trays=lambda: order.append(1))
        self.assertEqual(order, [1])
        self.assertEqual(len([c for c in r.calls if "/bin/rm" in c]), 2)       # initech and val: none failed here
        self.assertFalse(os.path.exists(self.root + service.SYS_STATE))
        self.assertFalse(os.path.lexists(self.root + service.SYS_LIB))
        self.assertIn("Deleted the program", msg)


class RowTest(unittest.TestCase):
    def test_row_under_quit(self):
        st = tray.TrayState("http://127.0.0.1:1", "http://127.0.0.1:2")
        st.uninstall = lambda: None
        self.assertEqual(st.menu()[-1], (tray.UNINSTALL, "uninstall"))


if __name__ == "__main__":
    unittest.main()
