# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""1.1 item #1 (initech, Nov 29 18:32, wording as sent 18:20): "Uninstall Gorilla Warden..." at the bottom of the ape icon
menu, a warning window where DELETE must be typed (Cancel the default), then the system's administrator dialog and
a removal that leaves nothing behind: macOS part (the .pkg's uninstall.sh --purge --confirmed, and each user's own
folder deleted as that user)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from gw import service, tray, tray_mac
import types

from tests.test_system_service import MacRec


class MenuRowTest(unittest.TestCase):
    def state(self):
        return tray.TrayState("http://p", "http://u", prober=lambda u: True)

    def test_last_row_only_where_given(self):
        st = self.state()
        self.assertNotIn(tray.UNINSTALL, [l for l, _ in st.menu()])
        clicks = []
        st.uninstall = lambda: clicks.append(1)
        st.set_password = lambda: None
        rows = st.menu()
        self.assertEqual(rows[-2:], [(None, None), (tray.UNINSTALL, "uninstall")])   # under Quit, separated
        self.assertTrue(rows[-3][0].startswith("Quit"))
        st.act("uninstall")
        self.assertEqual(clicks, [1])

    def test_kens_wording(self):
        self.assertEqual(tray.UNINSTALL, "Uninstall Gorilla Warden...")
        self.assertEqual(tray.UNINSTALL_TITLE, "Uninstall Gorilla Warden and delete everything?")
        self.assertEqual(tray.UNINSTALL_TEXT,
                         "This removes Gorilla Warden from this computer for every user: the program, the background "
                         "service, your agents' limits, saved provider keys, usage history and logs. Your agents will "
                         "go straight to their providers again, with no limits. This can't be undone.\n\n"
                         "Type DELETE to confirm.")


class StartTest(unittest.TestCase):
    def run_it(self, typed, cmd=(["/usr/bin/osascript", "x"], "sudo y --purge")):
        told, ran, asked = [], [], []

        def ask(title, text):
            asked.append((title, text))
            return typed
        ok = tray.start_uninstall(ask, lambda t, x: told.append(x), popen=lambda c, **kw: ran.append(c),
                                  command=lambda: cmd)
        return ok, told, ran, asked

    def test_only_delete_goes_on(self):
        ok, told, ran, asked = self.run_it("DELETE")
        self.assertTrue(ok)
        self.assertEqual(ran, [["/usr/bin/osascript", "x"]])
        self.assertEqual(asked, [(tray.UNINSTALL_TITLE, tray.UNINSTALL_TEXT)])
        self.assertEqual(told, [])
        for typed in (None, "", "delete", "DELET", "yes"):
            ok, told, ran, _ = self.run_it(typed)
            self.assertFalse(ok)
            self.assertEqual(ran, [])
            self.assertEqual(len(told), 0 if typed is None else 1)    # Cancel says nothing
        self.assertTrue(self.run_it(" DELETE ")[0])

    def test_program_not_as_installed_gives_the_terminal_line(self):
        ok, told, ran, _ = self.run_it("DELETE", cmd=(None, "sudo /x/uninstall.sh --purge"))
        self.assertFalse(ok)
        self.assertEqual(ran, [])
        self.assertIn("Advanced, in Terminal: sudo /x/uninstall.sh --purge", told[0])


class MacCommandTest(unittest.TestCase):
    def test_admin_dialog_runs_the_root_script(self):
        sh, osa = tray.MAC_UNINSTALL_SH, "/usr/bin/osascript"
        with mock.patch("os.path.isfile", lambda p: p in (sh, osa)):
            cmd, by_hand = tray.uninstall_command_mac(problem=lambda paths, owner: None)
        self.assertEqual(cmd[0], osa)
        self.assertEqual(cmd[-1], sh)                       # an argument, never part of the script
        script = " ".join(cmd[1:-1])
        self.assertIn("with administrator privileges", script)
        self.assertIn('(quoted form of item 1 of argv) & " --purge --confirmed"', script)
        self.assertEqual(by_hand, f"sudo {sh} --purge")

    def test_refused_when_the_script_or_osascript_isnt_roots(self):
        sh, osa = tray.MAC_UNINSTALL_SH, "/usr/bin/osascript"
        with mock.patch("os.path.isfile", lambda p: p in (sh, osa)):
            self.assertIsNone(tray.uninstall_command_mac(problem=lambda paths, o: paths == [sh] and "x")[0])
            self.assertIsNone(tray.uninstall_command_mac(problem=lambda paths, o: paths == [osa] and "x")[0])
        with mock.patch("os.path.isfile", lambda p: p == osa):
            self.assertIsNone(tray.uninstall_command_mac(problem=lambda paths, o: None)[0])

    def test_warning_window(self):
        calls = []

        def run(args, **kw):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, out, "")
        out = "typed:DELETE\n"
        self.assertEqual(tray_mac.ask_delete("T", "X", run=run), "DELETE")
        script = " ".join(calls[0][1:-2])
        self.assertIn('default button "Cancel" cancel button "Cancel"', script)
        self.assertIn('default answer ""', script)
        self.assertEqual(calls[0][-2:], ["T", "X"])          # arguments, never in the script
        out = "typed:\n"
        self.assertEqual(tray_mac.ask_delete("T", "X", run=run), "")
        out = ""
        self.assertIsNone(tray_mac.ask_delete("T", "X", run=run))

        def cancel(args, **kw):        # Cancel: osascript exits 1 ("User canceled")
            return subprocess.CompletedProcess(args, 1, "", "execution error: User canceled. (-128)")
        self.assertIsNone(tray_mac.ask_delete("T", "X", run=cancel))

    def test_mac_tray_wires_it_for_the_system_install(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "tray_mac.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("if for_system_service(folder):")
        block = src[i:src.index("stop = threading.Event()", i)]       # the system install's block only
        self.assertIn("state.uninstall = lambda: start_uninstall(ask_delete, tell, tlog)", block)


@unittest.skipIf(os.name == "nt", "macOS system service (pure parts, run on every POSIX)")
class MacPurgeTest(unittest.TestCase):
    """uninstall_system_mac with purge: each user's own folder deleted as that user, except where a connection
    couldn't be undone (its backups are the way back)."""
    PROG = "/Applications/Gorilla Warden.app/Contents/MacOS/gorilla-warden"

    def setUp(self):        # as tests.test_system_service.MacInstallTest
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)

    def install(self, r):
        return service.install_system_mac([self.PROG], runner=r, root=self.root, euid=lambda: 0,
                                          chown=lambda p, u, g: None,
                                          account=lambda n: types.SimpleNamespace(pw_uid=399, pw_gid=399))

    def users(self):
        homes = {n: tempfile.mkdtemp() for n in ("initech", "amy", "bob")}
        for h in homes.values():
            self.addCleanup(shutil.rmtree, h, True)
        for n in ("initech", "amy"):
            d = os.path.join(homes[n], *service.MAC_USER_FOLDER)
            os.makedirs(d)
            if n == "initech":
                with open(os.path.join(d, "connected.json"), "w", encoding="utf-8") as f:
                    f.write('{"agents": {}}')
        return homes, [("initech", homes["initech"], 501), ("amy", homes["amy"], 502), ("bob", homes["bob"], 503)]

    def test_purge_deletes_each_users_folder_as_that_user(self):
        homes, users = self.users()
        self.install(MacRec())
        r = MacRec()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=users, purge=True,
                                           cmd=["/Applications/gw/gorilla-warden"], cwd=None)
        rms = [c for c in r.calls if c[:1] == ["/usr/bin/sudo"] and "/bin/rm" in c]
        self.assertEqual(rms, [["/usr/bin/sudo", "-u", n, "/bin/rm", "-rf", "--",
                                os.path.join(homes[n], *service.MAC_USER_FOLDER)] for n in ("initech", "amy")])
        undo = next(i for i, c in enumerate(r.calls) if c[-3:] == ["connect", "disconnect", "--all"])
        self.assertLess(undo, r.calls.index(rms[0]))         # connections undone first, from that folder
        self.assertIn("initech: deleted", msg)
        self.assertNotIn("bob", msg)                          # nothing there

    def test_kept_where_a_connection_couldnt_be_undone(self):
        homes, users = self.users()

        class Fails(MacRec):
            def run(self, args, check=True):
                cp = super().run(args, check)
                return (subprocess.CompletedProcess(args, 1, "", "") if args[-1:] == ["--all"] else cp)
        self.install(MacRec())
        r = Fails()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=users, purge=True,
                                           cmd=["/x"], cwd=None)
        rms = [c for c in r.calls if "/bin/rm" in c]
        self.assertEqual([c[2] for c in rms], ["amy"])
        self.assertIn("initech: kept", msg)

    def test_without_purge_nothing_of_theirs_is_deleted(self):
        _homes, users = self.users()
        self.install(MacRec())
        r = MacRec()
        service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=users, cmd=["/x"], cwd=None)
        self.assertFalse([c for c in r.calls if "/bin/rm" in c])

    def test_purge_after_the_service_is_already_gone(self):
        _homes, users = self.users()
        r = MacRec()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=users, purge=True,
                                           cmd=["/x"], cwd=None)
        self.assertEqual([c[2] for c in r.calls if "/bin/rm" in c], ["initech", "amy"])
        self.assertIn("Deleted", msg)


class CliConfirmedTest(unittest.TestCase):
    def cli(self, plat, extra, typed="no"):
        out = []
        with mock.patch.object(service, "platform", lambda: plat), \
                mock.patch.object(service.os, "geteuid", lambda: 0, create=True), \
                mock.patch.object(service, "uninstall_system_mac", return_value="mac gone") as mac, \
                mock.patch.object(service, "uninstall_system_linux", return_value="linux gone") as lin, \
                mock.patch("builtins.input", lambda prompt: typed), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = service.main(["uninstall", "--system", "--purge"] + extra)
        self.lin_kw = lin.call_args.kwargs if lin.called else None
        return rc, mac.called or lin.called

    def test_confirmed_skips_the_question(self):
        self.assertEqual(self.cli("macos", ["--confirmed"]), (0, True))
        self.assertEqual(self.cli("macos", []), (2, False))
        self.assertEqual(self.cli("linux", []), (2, False))
        self.assertEqual(self.cli("linux", [], typed="DELETE"), (0, True))
        self.assertFalse(self.lin_kw["remove_app"])
        # Linux's tray (1.1): DELETE typed in its window, pkexec runs this with no one to ask
        self.assertEqual(self.cli("linux", ["--confirmed", "--remove-app"]), (0, True))
        self.assertTrue(self.lin_kw["remove_app"] and self.lin_kw["purge"])
        self.assertEqual(self.cli("linux", ["--remove-app"], typed="DELETE"), (0, True))
        self.assertFalse(self.lin_kw["remove_app"])     # only with --confirmed, from the tray


def pkg_script():
    """packaging/make_macos_pkg.py by its folder, as tests.test_service does: a pip-installed `packaging` library
    (the Mac mini's venv has one) would be found first under the package name."""
    import sys
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "packaging")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import make_macos_pkg
    return make_macos_pkg


class ScriptTest(unittest.TestCase):
    def test_uninstall_sh_passes_confirmed_only_with_purge(self):
        make_macos_pkg = pkg_script()
        s = make_macos_pkg.UNINSTALL
        self.assertIn('[ "$1" = --purge ] && PURGE=--purge && [ "$2" = --confirmed ] && CONFIRMED=--confirmed', s)
        self.assertIn("service uninstall --system $PURGE $CONFIRMED || RC=$?", s)

    @unittest.skipUnless(shutil.which("sh"), "needs sh")
    def test_argument_handling_in_sh(self):
        make_macos_pkg = pkg_script()
        line = next(l for l in make_macos_pkg.UNINSTALL.splitlines() if l.startswith('[ "$1" = --purge ]'))
        for args, want in ((["--purge", "--confirmed"], "--purge --confirmed"), (["--purge"], "--purge "),
                           (["--confirmed"], " "), (["--confirmed", "--purge"], " "), ([], " ")):
            r = subprocess.run(["sh", "-c", f'PURGE=\nCONFIRMED=\n{line}\necho "$PURGE $CONFIRMED"', "sh"] + args,
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.rstrip("\n"), want, args)


if __name__ == "__main__":
    unittest.main()
