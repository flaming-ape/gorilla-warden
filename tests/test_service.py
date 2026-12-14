# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Native service install/uninstall (gw/service.py). System commands are recorded, not run, and every file
goes to a temporary home: these tests never touch the real systemd, launchd or Windows services."""
import os
import re
import plistlib
import shutil
import socket
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

from gw import service


def setUpModule():
    # uninstall now undoes agent connections (gw/connect.py, tested in tests/test_connect.py); here that would
    # read the real user's data folder
    from unittest import mock
    from gw import connect
    p = mock.patch.object(connect, "disconnect_everywhere", return_value=[])
    p.start()
    unittest.addModuleCleanup(p.stop)
    # the folder-swap check reads real rights on Windows: these tests install from temp folders under the user's
    # profile, which it rightly refuses. SwapCheckTest gives it rights to read, or the real reader.
    p = mock.patch.object(service, "windows_security", return_value=False)
    p.start()
    unittest.addModuleCleanup(p.stop)


REAL_SECURITY = service.windows_security


class FakeRunner(service.Runner):
    def __init__(self, fail=(), codes=None, out="", image=None):
        self.calls, self.fail, self.codes, self.out, self.image = [], fail, codes or {}, out, image

    def image_path(self, name):      # never the real registry: a service installed on the CI machine would leak in
        self.calls.append(["image_path", name])
        return self.image

    def run(self, args, check=True):
        self.calls.append(args)
        rc = self.codes.get(tuple(args[:3]), 1 if any(f in args for f in self.fail) else 0)
        if check and rc:
            raise service.ServiceError("failed")
        return subprocess.CompletedProcess(args, rc, self.out, "")

    def sleep(self, secs):
        self.calls.append(["sleep", secs])


CMD = ["/opt/Gorilla Warden/gorilla-warden"]


class DefinitionsTest(unittest.TestCase):
    def test_systemd_unit_restarts_and_quotes(self):
        u = service.systemd_unit(CMD, "/home/a/data 100%")
        self.assertIn("Restart=always", u); self.assertIn("StartLimitIntervalSec=0", u)
        self.assertIn('ExecStart="/opt/Gorilla Warden/gorilla-warden" --no-browser --data-dir "/home/a/data 100%%"', u)
        self.assertIn("WantedBy=default.target", u)

    def test_launchd_plist_is_valid_and_keeps_alive_on_failure(self):
        p = plistlib.loads(service.launchd_plist(CMD + ["<x>"], "/Users/a/d", "/Users/a/l.log").encode())
        self.assertEqual(p["ProgramArguments"], CMD + ["<x>", "--no-browser", "--data-dir", "/Users/a/d"])
        self.assertTrue(p["RunAtLoad"])
        self.assertEqual(p["KeepAlive"], {"SuccessfulExit": False})

    def test_windows_service_is_automatic_with_restart_actions(self):
        cmds = service.windows_commands([r"C:\Program Files\Gorilla Warden\gorilla-warden.exe"], r"C:\ProgramData\GorillaWarden")
        create = cmds[0]
        self.assertEqual(create[:3], ["sc.exe", "create", "GorillaWarden"])
        self.assertEqual(create[create.index("start=") + 1], "auto")
        self.assertEqual(create[create.index("binPath=") + 1],
                         r'"C:\Program Files\Gorilla Warden\gorilla-warden.exe" --windows-service --data-dir C:\ProgramData\GorillaWarden')
        self.assertIn("restart/5000/restart/5000/restart/30000", cmds[2])
        self.assertEqual(cmds[-1], ["sc.exe", "start", "GorillaWarden"])

    def test_self_cmd(self):
        self.assertEqual(service.self_cmd()[1:], ["-m", "gw.app"])
        self.assertTrue(os.path.isfile(os.path.join(service.app_root(), "gw", "app.py")))

    def test_from_source_the_service_runs_in_the_app_folder(self):
        # unquoted: systemd takes quotes in WorkingDirectory= literally and refuses the unit (systemd-analyze verify)
        self.assertIn('WorkingDirectory=/src/Gorilla Warden (1) 100%%\n',
                      service.systemd_unit(CMD, "/d", "/src/Gorilla Warden (1) 100%"))
        self.assertIn('"/home/$$USER/data"', service.systemd_unit(CMD, "/home/$USER/data"))   # no $ expansion
        p = plistlib.loads(service.launchd_plist(CMD, "/d", "/l", "/src/gw").encode())
        self.assertEqual(p["WorkingDirectory"], "/src/gw")
        create = service.windows_commands([r"C:\py\python.exe", "-m", "gw.app"], r"C:\d", r"C:\src\gw")[0]
        bin_path = create[create.index("binPath=") + 1]
        self.assertIn("sys.path.insert(0, 'C:\\\\src\\\\gw')", bin_path)
        self.assertIn("--windows-service", bin_path)


def desktop_exec(value: str) -> list[str]:
    """A desktop's reading of an Exec= value (Desktop Entry spec 1.5): the string escapes first, then the quoting
    (\\", \\`, \\$, \\\\ inside double quotes), then %% for %."""
    s, i, out = "", 0, value
    while i < len(out):
        if out[i] == "\\" and i + 1 < len(out):
            if out[i + 1] not in "sntr\\":      # GLib's key-file reader refuses the entry then
                raise ValueError(f"invalid escape \\{out[i + 1]} in {value!r}")
            s += {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}[out[i + 1]]
            i += 2
        else:
            s += out[i]
            i += 1
    args, cur, quoted, i, started = [], "", False, 0, False
    while i < len(s):
        c = s[i]
        if quoted:
            if c == "\\" and i + 1 < len(s) and s[i + 1] in '"`$\\':
                cur, i = cur + s[i + 1], i + 2
                continue
            if c == '"':
                quoted = False
            else:
                cur += c
        elif c == '"':
            quoted, started = True, True
        elif c == " ":
            if cur or started:
                args.append(cur)
            cur, started = "", False
        else:
            cur += c
        i += 1
    if cur or started:
        args.append(cur)
    return [a.replace("%%", "%") for a in args]


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.ddir = os.path.join(self.home, "data")

    def test_linux_install_uninstall(self):
        r = FakeRunner()
        msg = service.install(self.ddir, "linux", r, self.home, CMD)
        unit = os.path.join(self.home, ".config", "systemd", "user", "gorilla-warden.service")
        self.assertTrue(os.path.exists(unit))
        i = r.calls.index(["systemctl", "--user", "enable", "gorilla-warden.service"])
        self.assertEqual(r.calls[i + 1], ["systemctl", "--user", "restart", "gorilla-warden.service"])  # upgrade
        self.assertIn("when this computer starts", msg)
        self.assertTrue(os.path.isdir(self.ddir))
        service.uninstall("linux", r, self.home)
        self.assertFalse(os.path.exists(unit))
        self.assertIn(["systemctl", "--user", "disable", "--now", "gorilla-warden.service"], r.calls)
        self.assertTrue(os.path.isdir(self.ddir))        # data is kept unless --purge

    def test_linux_tray_starts_at_login_and_goes_with_the_service(self):
        service.install(self.ddir, "linux", FakeRunner(), self.home, CMD, cwd="/src/gw engine")
        entry = os.path.join(self.home, ".config", "autostart", "gorilla-warden-tray.desktop")
        with open(entry) as f:
            text = f.read()
        keys = dict(line.split("=", 1) for line in text.splitlines()[1:] if "=" in line)
        self.assertEqual(text.splitlines()[0], "[Desktop Entry]")
        self.assertEqual(desktop_exec(keys["Exec"]), CMD + ["tray", os.path.abspath(self.ddir)])
        self.assertEqual((keys["Path"], keys["Type"], keys["Terminal"]), ("/src/gw engine", "Application", "false"))
        service.uninstall("linux", FakeRunner(), self.home)
        self.assertFalse(os.path.exists(entry))

    def test_linux_tray_entry_quotes_every_odd_path(self):
        for ddir in ("/home/a b/data", '/home/q"uote/d', "/home/$HOME/`x`", "/home/50%/d", "/home/back\\slash",
                     "/home/it's"):
            cmd = ["/opt/my apps/gorilla-warden"]
            text = service.tray_autostart(cmd, ddir)
            exe = next(line for line in text.splitlines() if line.startswith("Exec="))[5:]
            self.assertEqual(desktop_exec(exe), cmd + ["tray", ddir], (ddir, exe))
            self.assertNotIn("Path=", text)
        # a % in the program's own folder: GLib looks the program up with %% still doubled and skips the entry
        # (checked with Gio.DesktopAppInfo on GLib 2.88), so it's started through sh, $0 and "$@" quoted
        for prog in ("/opt/50%/gorilla-warden", "/opt/%f a=b/gorilla-warden"):
            text = service.tray_autostart([prog, "--x"], "/d%u")
            exe = next(line for line in text.splitlines() if line.startswith("Exec="))[5:]
            self.assertEqual(desktop_exec(exe), ["sh", "-c", 'exec "$0" "$@"', prog, "--x", "tray", "/d%u"], exe)
        exe = next(line for line in service.tray_autostart(["/opt/gw"], "/50%").splitlines() if line.startswith("Exec="))
        self.assertTrue(exe.startswith("Exec=/opt/gw "), exe)     # only then: the data folder's % is fine for GLib
        with self.assertRaisesRegex(service.ServiceError, "line break"):
            service.tray_autostart(["/opt/gw"], "/home/x\nExec=evil")
        text = service.tray_autostart(["/opt/gw"], "/d", cwd=" /src/a\\b c")
        self.assertIn("Path=\\s/src/a\\\\b c\n", text)      # a key's string escapes

    def test_linux_linger_already_on_says_boot(self):
        r = FakeRunner(fail=("enable-linger",), out="Linger=yes\n")
        msg = service.install(self.ddir, "linux", r, self.home, CMD)
        self.assertIn("It starts when this computer starts", msg)

    def test_linux_without_linger_says_login(self):
        msg = service.install(self.ddir, "linux", FakeRunner(fail=("enable-linger",)), self.home, CMD)
        self.assertIn("when you log in", msg)
        self.assertIn("loginctl enable-linger", msg)

    def test_macos_install_uninstall(self):
        r = FakeRunner()
        service.install(self.ddir, "macos", r, self.home, CMD)
        plist = os.path.join(self.home, "Library", "LaunchAgents", "com.flamingape.gorilla-warden.plist")
        self.assertTrue(os.path.exists(plist))
        self.assertEqual(r.calls[-1][:2], ["launchctl", "bootstrap"])
        r.codes[("launchctl", "print", f"gui/{service._uid()}/com.flamingape.gorilla-warden")] = 113  # gone
        service.uninstall("macos", r, self.home)
        self.assertFalse(os.path.exists(plist))

    def test_macos_tray_agent_installed_started_and_removed(self):
        import plistlib
        r = FakeRunner()
        msg = service.install(self.ddir, "macos", r, self.home, CMD)
        self.assertNotIn("next login", msg)
        tray_plist = os.path.join(self.home, "Library", "LaunchAgents", "com.flamingape.gorilla-warden.tray.plist")
        with open(tray_plist, "rb") as f:
            d = plistlib.load(f)
        self.assertEqual(d["Label"], "com.flamingape.gorilla-warden.tray")
        self.assertEqual(d["ProgramArguments"], CMD + ["tray", os.path.abspath(self.ddir)])
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})     # Quit stays quit until the next login
        self.assertEqual(d["LimitLoadToSessionType"], "Aqua")
        self.assertTrue(d["RunAtLoad"])
        self.assertEqual(r.calls[-1], ["launchctl", "bootstrap", f"gui/{service._uid()}", tray_plist])
        r = FakeRunner()
        r.codes[("launchctl", "print", f"gui/{service._uid()}/com.flamingape.gorilla-warden")] = 113
        service.uninstall("macos", r, self.home)
        self.assertFalse(os.path.exists(tray_plist))
        self.assertIn(["launchctl", "bootout", f"gui/{service._uid()}/com.flamingape.gorilla-warden.tray"], r.calls)

    def test_macos_tray_refused_never_fails_the_install(self):
        class NoGui(FakeRunner):        # e.g. over SSH: the service loads, the tray's bootstrap is refused
            def run(self, args, check=True):
                if args[:2] == ["launchctl", "bootstrap"] and args[-1].endswith(".tray.plist"):
                    self.calls.append(args)
                    return subprocess.CompletedProcess(args, 5, "", "")
                return super().run(args, check)
        msg = service.install(self.ddir, "macos", NoGui(), self.home, CMD)
        self.assertIn("The menu-bar icon starts at your next login.", msg)

    def test_macos_uninstall_waits_for_the_job_to_go(self):
        # release run Oct 17: the check right after uninstall still found the job; bootout returns before it's gone
        service.install(self.ddir, "macos", FakeRunner(), self.home, CMD)
        plist = os.path.join(self.home, "Library", "LaunchAgents", "com.flamingape.gorilla-warden.plist")

        class Lingers(FakeRunner):
            prints = 2

            def run(self, args, check=True):
                if args[:2] == ["launchctl", "print"]:
                    self.calls.append(args)
                    rc, Lingers.prints = (0, Lingers.prints - 1) if Lingers.prints else (113, 0)
                    return subprocess.CompletedProcess(args, rc, "", "")
                return super().run(args, check)
        r = Lingers()
        service.uninstall("macos", r, self.home)
        names = [c[1] if c[0] == "launchctl" else c[0] for c in r.calls]
        self.assertEqual(names, ["bootout", "print", "sleep", "print", "sleep", "print", "bootout"])  # then the tray
        self.assertFalse(os.path.exists(plist))

    def test_macos_uninstall_keeps_the_file_when_the_job_wont_stop(self):
        service.install(self.ddir, "macos", FakeRunner(), self.home, CMD)
        plist = os.path.join(self.home, "Library", "LaunchAgents", "com.flamingape.gorilla-warden.plist")
        r = FakeRunner()               # launchctl print always finds it
        with self.assertRaisesRegex(service.ServiceError, "Couldn't stop the service, so nothing was removed"):
            service.uninstall("macos", r, self.home)
        self.assertTrue(os.path.exists(plist))      # kept: the uninstaller says so and removes nothing else
        self.assertEqual(sum(c[:2] == ["launchctl", "print"] for c in r.calls), 50)

    def test_macos_upgrade_waits_for_the_old_job_to_go(self):
        class Slow(FakeRunner):        # bootout returns at once; the job lingers, and a too-early bootstrap fails
            prints, boots = 2, 1

            def run(self, args, check=True):
                self.calls.append(args)
                rc = 0
                if args[:2] == ["launchctl", "print"]:
                    rc, Slow.prints = (0, Slow.prints - 1) if Slow.prints else (113, 0)
                elif args[:2] == ["launchctl", "bootstrap"]:
                    rc, Slow.boots = (5, Slow.boots - 1) if Slow.boots else (0, 0)
                if check and rc:
                    raise service.ServiceError("failed")
                return subprocess.CompletedProcess(args, rc, "", "")
        r = Slow()
        service.install(self.ddir, "macos", r, self.home, CMD)
        names = [c[1] if c[0] == "launchctl" else c[0] for c in r.calls]
        self.assertEqual(names, ["bootout", "print", "sleep", "print", "sleep", "print",
                                 "bootstrap", "sleep", "bootstrap",
                                 "bootout", "print", "bootstrap"])      # the menu-bar item's, replaced

    def test_windows_install_refuses_twice_and_uninstall_tolerates_missing(self):
        r = FakeRunner()          # sc.exe query succeeds: already installed
        with self.assertRaises(service.ServiceError):
            service.install(self.ddir, "windows", r, None, CMD)
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        service.install(self.ddir, "windows", r, None, CMD)
        acl = r.calls.index(service.windows_acl(self.ddir))     # data folder closed before it's used
        self.assertEqual(r.calls[acl + 1][:2], ["sc.exe", "create"])
        r = FakeRunner(codes={("sc.exe", "delete", "GorillaWarden"): 1060})
        self.assertIn("no Gorilla Warden service to remove", service.uninstall("windows", r))   # no error

    def test_windows_install_never_locks_a_folder_holding_other_files(self):
        # --data-dir Documents would have put the user's own files under a SYSTEM/Administrators-only ACL
        os.makedirs(self.ddir, exist_ok=True)
        with open(os.path.join(self.ddir, "thesis.docx"), "w") as f:
            f.write("x")
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        with self.assertRaisesRegex(service.ServiceError, "already holds other files"):
            service.install(self.ddir, "windows", r, None, CMD)
        self.assertNotIn(service.windows_acl(self.ddir), r.calls)
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w") as f:   # an earlier Warden data folder
            f.write("")
        service.install(self.ddir, "windows", r, None, CMD)
        self.assertIn(service.windows_acl(self.ddir), r.calls)

    def test_windows_data_folder_only_system_and_admins(self):
        acl = service.windows_acl(r"C:\ProgramData\GorillaWarden")
        self.assertIn("/inheritance:r", acl)                 # drops the inherited "Users: read"
        self.assertEqual([a.split(":")[0] for a in acl if a.startswith("*S-")], ["*S-1-5-18", "*S-1-5-32-544",
                                                                                 "*S-1-3-4"])
        self.assertIn("*S-1-3-4:(OI)(CI)RX", acl)    # OWNER RIGHTS: an owner can't take the lock off again

    def test_windows_install_refuses_a_data_folder_another_account_made(self):
        # any user may make C:\ProgramData\GorillaWarden before the install: its owner could rewrite the lock, and
        # files put there first keep their rights, so the SYSTEM service would read a config or mark they control
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        with mock.patch.object(service, "windows_owner", return_value="S-1-5-21-1-2-3-1001"), \
                mock.patch.object(service, "windows_own_sids", return_value={"S-1-5-21-1-2-3-500"}):
            with self.assertRaisesRegex(service.ServiceError, "made by another account"):
                service.install(self.ddir, "windows", r, None, CMD)
        self.assertNotIn(service.windows_acl(self.ddir), r.calls)
        self.assertFalse([c for c in r.calls if c[:2] == ["sc.exe", "create"]])
        for owner in ("S-1-5-32-544", "S-1-5-18", "S-1-5-21-1-2-3-500"):    # admins, SYSTEM, the installer itself
            with mock.patch.object(service, "windows_owner", return_value=owner), \
                    mock.patch.object(service, "windows_own_sids", return_value={"S-1-5-21-1-2-3-500"}):
                self.assertIsNone(service.windows_foreign_owner(self.ddir))

    def test_windows_install_refuses_a_data_folder_that_is_a_link(self):
        # any user may make C:\ProgramData\GorillaWarden as a junction to another folder while it's missing: the
        # SYSTEM service would keep its data wherever it points, and icacls locks only the link (test PC, Nov 1)
        target = os.path.join(self.ddir, "elsewhere")
        os.makedirs(target)
        link = os.path.join(self.ddir, "GorillaWarden")
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        with mock.patch.object(service, "_is_junction", side_effect=lambda p: p == link):
            os.mkdir(link)                                   # stands in for the junction
            with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
                service.install(link, "windows", r, None, CMD)
        self.assertEqual(r.calls, [])                       # nothing locked, nothing registered
        os.rmdir(link)
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:                                      # Windows without the right to make symbolic links
            return
        self.addCleanup(os.remove if os.name != "nt" else os.rmdir, link)
        with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
            service.install(link, "windows", r, None, CMD)
        self.assertEqual(r.calls, [])
        self.assertEqual(os.listdir(target), [])
        dangling = os.path.join(self.ddir, "dangling")       # a link to nothing: refused in plain words too
        os.symlink(os.path.join(self.ddir, "nowhere"), dangling, target_is_directory=True)
        self.addCleanup(os.remove if os.name != "nt" else os.rmdir, dangling)
        with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
            service.install(dangling, "windows", r, None, CMD)
        self.assertEqual(r.calls, [])
        # missing at the start, made a link by someone else just before the folder would have been made
        late = os.path.join(self.ddir, "late")
        with mock.patch.object(service, "make_locked_dir",
                               side_effect=lambda d: os.symlink(target, d, target_is_directory=True)):
            self.addCleanup(lambda: os.path.lexists(late) and (os.remove if os.name != "nt" else os.rmdir)(late))
            with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
                service.install(late, "windows", r, None, CMD)
        self.assertEqual(r.calls, [])
        service.install(target, "windows", r, None, CMD)    # the real folder itself is fine
        self.assertIn(service.windows_acl(target), r.calls)

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    def test_windows_is_link_sees_a_real_junction(self):
        d = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, d)
        target, link = os.path.join(d, "t"), os.path.join(d, "j")
        os.mkdir(target)
        self.addCleanup(os.rmdir, target)
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", link, target], check=True, capture_output=True)
        self.addCleanup(os.rmdir, link)                      # removes the junction only
        self.assertTrue(service.is_link(link))
        self.assertTrue(service._is_junction(link))         # its own test, also on Python 3.11 (no isjunction)
        self.assertFalse(service.is_link(target))

    def test_windows_install_makes_the_data_folder_locked(self):
        # made plainly, then locked a few process starts later, the folder let every user add files in between
        new = os.path.join(self.ddir, "fresh")
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        with mock.patch.object(service, "make_locked_dir", wraps=service.make_locked_dir) as mk:
            service.install(new, "windows", r, None, CMD)
        mk.assert_called_once_with(new)
        self.assertTrue(os.path.isdir(new))
        for sid in ("SY", "BA", "OW"):          # the same entries as the icacls lock, nothing inherited
            self.assertIn(f";;;{sid})", service.DATA_SDDL)
        self.assertTrue(service.DATA_SDDL.startswith("D:P("))

    @unittest.skipUnless(os.name == "nt", "Windows security calls")
    def test_windows_locked_dir_is_made_protected(self):
        d = os.path.join(tempfile.mkdtemp(), "GorillaWarden")
        self.addCleanup(os.rmdir, os.path.dirname(d))
        service.make_locked_dir(d)
        self.addCleanup(os.rmdir, d)
        out = subprocess.run(["icacls", d], capture_output=True, text=True).stdout
        self.assertNotIn("(I)", out)                         # nothing inherited from the parent
        self.assertIn("S-1-5-18", " ".join(service.windows_acl(d)))
        self.assertEqual(out.count(":("), 3, out)           # exactly SYSTEM, Administrators, OWNER RIGHTS
        service.make_locked_dir(d)                           # there already: left as it is
        self.assertIsNone(service.windows_foreign_owner(d))

    @unittest.skipUnless(os.name == "nt", "Windows security calls")
    def test_windows_owner_reads_real_folders(self):
        own = service.windows_own_sids()
        self.assertTrue(own and all(x.startswith("S-1-") for x in own))
        d = tempfile.mkdtemp()                       # made by this account: not foreign
        self.addCleanup(os.rmdir, d)
        self.assertIn(service.windows_owner(d), own | set(service._TRUSTED_OWNERS))
        self.assertIsNone(service.windows_foreign_owner(d))
        self.assertTrue(service.windows_owner(os.environ.get("SystemRoot", r"C:\Windows")).startswith("S-1-5-"))

    def test_status(self):
        self.assertEqual(service.status("linux", FakeRunner(out="inactive\n"), self.home), "not installed")
        service.install(self.ddir, "linux", FakeRunner(), self.home, CMD)
        self.assertEqual(service.status("linux", FakeRunner(out="active\n"), self.home), "running")
        self.assertEqual(service.status("linux", FakeRunner(out="inactive\n"), self.home), "installed, not running")
        self.assertTrue(service.status("linux", FakeRunner(out="activating\n"), self.home).startswith("starting"))
        self.assertEqual(service.status("windows", FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})),
                         "not installed")
        self.assertIn("no Gorilla Warden service", service.uninstall(        # was: "stopped and removed"
            "windows", FakeRunner(codes={("sc.exe", "delete", "GorillaWarden"): 1060})))
        self.assertIn("no Gorilla Warden service", service.uninstall("linux", FakeRunner(), tempfile.mkdtemp()))
        sc = "SERVICE_NAME: GorillaWarden\n        TYPE               : 10  WIN32_OWN_PROCESS\n        STATE              : %s\n"
        for state, said in (("4  RUNNING", "running"), ("2  START_PENDING", "starting"),
                            ("3  STOP_PENDING", "stopping"), ("1  STOPPED", "installed, not running")):
            self.assertEqual(service.status("windows", FakeRunner(out=sc % state)), said)   # pending: "not running"

    def test_purge_removes_data_and_key(self):
        os.makedirs(self.ddir)
        open(os.path.join(self.ddir, "gw.db"), "w").close()
        key = os.path.join(self.home, "keys", "master.key")
        os.makedirs(os.path.dirname(key))
        open(key, "w").close()
        gone = service.purge(self.ddir, key)
        self.assertFalse(os.path.exists(self.ddir))
        self.assertFalse(os.path.exists(key))
        self.assertIn(self.ddir, gone)

    def test_purge_leaves_no_key_lock_key_folder_update_result_or_setup_page(self):
        # the key's lock file (made at each first start) and an unread update outcome outlived every purge, so
        # ~/.config/gorilla-warden stayed and the data folder was "kept: it holds files that aren't Warden's"
        from unittest import mock
        from gw import vault
        kdir = os.path.join(self.home, "cfg", "gorilla-warden")
        key = os.path.join(kdir, "master.key")
        os.makedirs(kdir)
        for p in (key, key + ".lock"):
            open(p, "w").close()
        os.makedirs(self.ddir)
        for n in ("gw.db", "update-result.json", "open-setup.html"):
            open(os.path.join(self.ddir, n), "w").close()
        with mock.patch.object(vault, "key_dir", return_value=kdir), \
                mock.patch.object(vault, "delete_os_key", return_value=False):
            service.purge(self.ddir, key)
        self.assertFalse(os.path.exists(kdir))
        self.assertFalse(os.path.exists(self.ddir))
        # a key folder that isn't the default one, or holds anything else, stays
        other = os.path.join(self.home, "elsewhere")
        os.makedirs(other)
        open(os.path.join(other, "master.key.lock"), "w").close()
        open(os.path.join(other, "notes.txt"), "w").close()
        with mock.patch.object(vault, "key_dir", return_value=other), \
                mock.patch.object(vault, "delete_os_key", return_value=False):
            service.purge(None, os.path.join(other, "master.key"))
        self.assertEqual(os.listdir(other), ["notes.txt"])


    def test_purge_key_only_when_the_uninstaller_asks(self):
        from gw import app
        os.makedirs(self.ddir)
        cfg = app.ensure_config(self.ddir)
        key = os.path.join(self.home, "keys", "master.key")
        os.makedirs(os.path.dirname(key))
        open(key, "w").close()
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(re.sub(r"(?m)^key_path\s*=.*$", f'key_path = "{key.replace(os.sep, "/")}"', text))
        self.assertIsNone(service.purge_key_if_requested(self.ddir))
        self.assertTrue(os.path.exists(key))
        open(os.path.join(self.ddir, service.PURGE_REQUEST), "w").close()
        msg = service.purge_key_if_requested(self.ddir)
        self.assertIn("deleted its master key", msg)
        self.assertFalse(os.path.exists(key))
        self.assertFalse(os.path.exists(os.path.join(self.ddir, service.PURGE_REQUEST)))
        self.assertTrue(os.path.exists(cfg))                        # the data folder is the uninstaller's job

    def _asked(self):
        """A data folder whose key is a file here (the test's stand-in for LocalSystem's Credential Manager), with
        the uninstaller's request in it."""
        from gw import app
        os.makedirs(self.ddir)
        cfg = app.ensure_config(self.ddir)
        key = os.path.join(self.home, "keys", "master.key")
        os.makedirs(os.path.dirname(key))
        open(key, "w").close()
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(re.sub(r"(?m)^key_path\s*=.*$", f'key_path = "{key.replace(os.sep, "/")}"', text))
        open(os.path.join(self.ddir, service.PURGE_REQUEST), "w").close()
        return key

    def test_purge_key_as_system_when_the_service_didnt(self):
        """Audit 2 F-004: a service slow to stop (or not running) left its key; a one-time task as SYSTEM deletes
        it, its answer is shown, and nothing of the task stays."""
        import xml.etree.ElementTree as ET
        key, ddir, seen = self._asked(), self.ddir, {}

        class Task(FakeRunner):
            def run(self, args, check=True):
                if args[:2] == ["schtasks.exe", "/Create"]:
                    with open(args[args.index("/XML") + 1], encoding="utf-16") as f:
                        seen["xml"] = f.read()
                if args[:2] == ["schtasks.exe", "/Run"]:     # Task Scheduler runs it as SYSTEM
                    seen["code"] = service.purge_key_task_run(ddir)
                return super().run(args, check)

        r = Task()
        msg = service.purge_key_as_system(ddir, r, CMD, sleep=lambda s: None)
        self.assertIn("deleted its master key", msg)
        self.assertEqual(seen["code"], 0)
        self.assertFalse(os.path.exists(key))
        self.assertEqual(sorted(os.listdir(ddir)), ["gorilla-warden.toml"])  # no request, answer or task file left
        self.assertEqual([c[:2] for c in r.calls], [["schtasks.exe", "/Create"], ["schtasks.exe", "/Run"],
                                                    ["schtasks.exe", "/Delete"]])
        self.assertTrue(all(c[3] == service.PURGE_TASK for c in r.calls))
        t = ET.fromstring(seen["xml"].encode("utf-16"))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(t.find("t:Principals/t:Principal/t:UserId", ns).text, "S-1-5-18")
        self.assertIsNone(t.find("t:Triggers", ns))         # runs once, by /Run; never at boot or later
        self.assertEqual(t.find("t:Actions/t:Exec/t:Command", ns).text, CMD[0])
        self.assertEqual(t.find("t:Actions/t:Exec/t:Arguments", ns).text,
                         subprocess.list2cmdline(["service", "purge-key", "--as-system", "--data-dir", ddir]))

    def test_purge_key_task_xml_odd_folder_and_source_run(self):
        import xml.etree.ElementTree as ET
        ddir = r'C:\Data & "keys" <x>\GW'
        t = ET.fromstring(service.purge_task_xml(["C:\\py\\python.exe", "-m", "gw.app"], ddir,
                                                 cwd="C:\\src & co").encode("utf-16"))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(t.find("t:Actions/t:Exec/t:Arguments", ns).text, subprocess.list2cmdline(
            ["-m", "gw.app", "service", "purge-key", "--as-system", "--data-dir", ddir]))
        self.assertEqual(t.find("t:Actions/t:Exec/t:WorkingDirectory", ns).text, "C:\\src & co")

    def test_purge_key_as_system_says_so_when_it_cant(self):
        key = self._asked()
        silent = FakeRunner()            # the task never answers
        self.assertIsNone(service.purge_key_as_system(self.ddir, silent, CMD, wait=2, sleep=lambda s: None))
        self.assertEqual(silent.calls[-1][:2], ["schtasks.exe", "/Delete"])
        refused = FakeRunner(codes={("schtasks.exe", "/Create", "/TN"): 1})
        self.assertIsNone(service.purge_key_as_system(self.ddir, refused, CMD, sleep=lambda s: None))
        self.assertNotIn("/Run", [c[1] for c in refused.calls])
        self.assertTrue(os.path.exists(key))
        self.assertEqual(sorted(os.listdir(self.ddir)), ["gorilla-warden.toml", service.PURGE_REQUEST])
        # the task itself failing: no answer, so the uninstaller says the key may stay
        with mock.patch.object(service, "purge", side_effect=OSError("store refused")), \
                mock.patch("sys.stderr"):
            self.assertEqual(service.purge_key_task_run(self.ddir), 1)
        self.assertFalse(os.path.exists(os.path.join(self.ddir, service.PURGE_RESULT)))
        # nothing asked: nothing run
        none = FakeRunner()
        self.assertIn("already deleted", service.purge_key_as_system(self.ddir, none, CMD))
        self.assertEqual(none.calls, [])

    def test_purge_key_command(self):
        os.makedirs(self.ddir)
        for answer, code in (("Gorilla Warden deleted its master key as asked by the uninstaller: x", 0),
                             (None, 1)):
            with mock.patch.object(service, "purge_key_as_system", return_value=answer) as p, \
                    mock.patch("builtins.print") as out:
                self.assertEqual(service.main(["purge-key", "--data-dir", self.ddir]), code)
            p.assert_called_once()
            self.assertEqual(p.call_args[0][0], os.path.abspath(self.ddir))
            out.assert_called_once_with(answer or service.KEY_STAYS)
        with mock.patch.object(service, "purge_key_task_run", return_value=0) as run:
            self.assertEqual(service.main(["purge-key", "--as-system", "--data-dir", self.ddir]), 0)
        run.assert_called_once_with(os.path.abspath(self.ddir))


class StopEventTest(unittest.TestCase):
    def test_supervisor_stops_through_event(self):
        """A Windows service stops the supervisor from another thread (no signal handlers there)."""
        from gw import app, config as config_mod

        def port():
            s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
        d = tempfile.mkdtemp().replace("\\", "/")         # TOML strings: forward slashes on Windows too
        pp, up = port(), port()
        path = os.path.join(d, "gw.toml")
        with open(path, "w") as f:
            f.write(f'[server]\nport = {pp}\ndb = "{d}/gw.db"\nkey_path = "{d}/k.key"\nkey_store = "file"\n[ui]\nport = {up}\n')
        cfg = config_mod.load(path)
        stop = threading.Event()
        t = threading.Thread(target=app.supervise, args=(path, cfg, 1, False, stop))
        t.start()
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{pp}/healthz", timeout=1).read()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("proxy didn't start")
        finally:
            t0 = time.time()
            stop.set()
            t.join(15)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - t0, 5)
        with self.assertRaises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{pp}/healthz", timeout=1)


class WindowsStopTest(unittest.TestCase):
    def test_uninstall_waits_for_the_service_to_stop(self):
        """sc.exe stop returns at once; uninstall.bat then killed every gorilla-warden.exe mid-shutdown."""
        class Stopping(FakeRunner):
            pending = 2

            def run(self, args, check=True):
                r = super().run(args, check)
                if args[:2] == ["sc.exe", "query"] and self.pending:
                    self.pending -= 1
                    r.stdout = "STATE : 3 STOP_PENDING"
                return r
        r = Stopping()
        service.uninstall("windows", r)
        cmds = [c[:2] if c[0] == "sc.exe" else c[:1] for c in r.calls]
        self.assertEqual(cmds, [["sc.exe", "stop"], ["sc.exe", "query"], ["sleep"], ["sc.exe", "query"], ["sleep"],
                                ["sc.exe", "query"], ["sc.exe", "delete"], ["schtasks.exe"], ["sc.exe", "delete"],
                                ["reg.exe"]])
        self.assertEqual(r.calls[-4], ["sc.exe", "delete", "GorillaWardenSwitch"])     # an update's, if left
        # and the addresses it published for the trays
        self.assertEqual(r.calls[-1], ["reg.exe", "delete", "HKLM\\" + service.ADDR_KEY, "/f", "/reg:64"])

    def test_tray_reads_the_published_ports_when_the_folder_is_closed(self):
        """Probe round 19: the Windows service's folder is closed to standard users and to an administrator's
        unelevated tray, so the tray read the defaults and showed "NOT running" for any other port. It reads what
        the service published then; a readable config still wins."""
        from gw import tray
        d = tempfile.mkdtemp()
        published = lambda: ("http://127.0.0.1:9200", "http://127.0.0.1:9201")     # noqa: E731
        with mock.patch("gw.config.load", side_effect=PermissionError("Access is denied")):
            self.assertEqual(tray.urls(d, published=published), published())
            self.assertEqual(tray.urls(d, published=lambda: None), ("http://127.0.0.1:8790", "http://127.0.0.1:8780"))
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("[server]\nport = 9100\n")
        self.assertEqual(tray.urls(d, published=published)[0], "http://127.0.0.1:9100")

    def test_tray_reads_the_service_ports(self):
        from gw import tray
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("[server]\nport = 9100\n\n[ui]\nport = 9101\n")
        self.assertEqual(tray.urls(d), ("http://127.0.0.1:9100", "http://127.0.0.1:9101"))
        # published=None: on a Windows CI runner an earlier test's real service left its addresses in HKLM
        self.assertEqual(tray.urls(os.path.join(d, "missing"), published=lambda: None),
                         ("http://127.0.0.1:8790", "http://127.0.0.1:8780"))

    def test_children_shut_down_cleanly_when_terminate_is_a_kill(self):
        """On Windows terminate() is TerminateProcess: the proxy lost its in-flight requests and the usage rows
        not yet written whenever the service stopped. The stop pipe lets each child shut down by itself first.
        Emulated here by making terminate() a kill."""
        from gw import app, config as config_mod

        def port():
            s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
        d = tempfile.mkdtemp().replace("\\", "/")
        pp, up = port(), port()
        path = os.path.join(d, "gw.toml")
        with open(path, "w") as f:
            f.write(f'[server]\nport = {pp}\ndb = "{d}/gw.db"\nkey_path = "{d}/k.key"\nkey_store = "file"\n[ui]\nport = {up}\n')
        cfg = config_mod.load(path)
        started = []

        class WindowsLikePopen(subprocess.Popen):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                started.append(self)

            def terminate(self):
                self.kill()
        stop = threading.Event()
        log = open(os.path.join(d, "out.log"), "a")
        orig = subprocess.Popen
        subprocess.Popen = WindowsLikePopen
        try:
            t = threading.Thread(target=app.supervise, args=(path, cfg, 1, False, stop),
                                 kwargs={"log": log, "stop_pipe": True})
            t.start()
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{pp}/healthz", timeout=1).read()
                    urllib.request.urlopen(f"http://127.0.0.1:{up}/", timeout=1).read()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("didn't start")
        finally:
            subprocess.Popen = orig
            stop.set()
            t.join(30)
            log.close()
        self.assertFalse(t.is_alive())
        self.assertEqual(len(started), 2)
        self.assertEqual([p.returncode for p in started], [0, 0])     # clean exits, not killed (-9)

    def test_service_log_is_kept_small(self):
        from gw import app
        d = tempfile.mkdtemp()
        path = os.path.join(d, app.SERVICE_LOG)
        with open(path, "w") as f:
            f.write("x" * (app.SERVICE_LOG_MAX + 1))
        with app.open_service_log(d) as log:
            print("Stopped.", file=log)
        with open(path) as f:
            self.assertEqual(f.read(), "Stopped.\n")
        self.assertTrue(os.path.exists(path + ".1"))


@unittest.skipIf(os.name == "nt", "Windows uses a job object (kill-on-close) instead")
class OrphanTest(unittest.TestCase):
    def test_children_stop_when_the_supervisor_is_killed(self):
        """kill -9 on the supervisor outside systemd left its proxies serving on the port with nothing to restart
        them, and the next start refused with "already running"."""
        import signal
        import subprocess
        import sys

        def port():
            s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
        d = tempfile.mkdtemp()
        pp, up = port(), port()
        path = os.path.join(d, "gw.toml")
        with open(path, "w") as f:
            f.write(f'[server]\nport = {pp}\ndb = "{d}/gw.db"\nkey_path = "{d}/k.key"\n'
                    f'[ui]\nport = {up}\n[admission]\nport = {port()}\n')
        sup = subprocess.Popen([sys.executable, "-m", "gw.app", "--config", path, "--no-browser", "--workers", "2"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(150):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{pp}/healthz", timeout=1).read()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("proxy didn't start")
            sup.send_signal(signal.SIGKILL)
            sup.wait(5)
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{pp}/healthz", timeout=1).read()
                    time.sleep(0.1)
                except OSError:
                    break
            else:
                self.fail("the proxies kept serving after their supervisor was killed")
        finally:
            if sup.poll() is None:
                sup.kill()
            subprocess.run(["pkill", "-f", path])   # if it failed: don't leave this test's children behind


class CheckTest(unittest.TestCase):
    """service check (run by the installers): waits for Gorilla Warden to answer, else says why."""

    def run_check(self, fetch, connectable=lambda port: False, wait=3.0, ddir=None):
        t = [0.0]

        def sleep(d):
            t[0] += d
        return service.check(ddir or tempfile.mkdtemp(), wait=wait, fetch=fetch, connectable=connectable,
                             sleep=sleep, clock=lambda: t[0], plat="windows")

    def test_running(self):
        ok, msg = self.run_check(lambda port, path: (200, b'{"ok": true}') if path == "/healthz" else (200, b"<title>Gorilla Warden</title>"))
        self.assertTrue(ok)
        self.assertIn("http://127.0.0.1:8780/", msg)
        # also printed after an update, long after the password was set: name the dashboard, not "Setup page"
        self.assertIn("dashboard", msg)
        self.assertNotIn("Setup page", msg)

    def test_waits_for_a_slow_start(self):
        calls = []

        def fetch(port, path):
            calls.append(path)
            if len(calls) < 5:
                return None
            return (200, b'{"ok":true}') if path == "/healthz" else (200, b"<title>Gorilla Warden</title>")
        ok, _ = self.run_check(fetch, wait=10)
        self.assertTrue(ok)

    def test_port_taken_by_another_program(self):
        # something answers on 8790, but not as Gorilla Warden; the dashboard never comes up
        ok, msg = self.run_check(lambda port, path: (404, b"") if port == 8790 else None, connectable=lambda p: p == 8790)
        self.assertFalse(ok)
        main, advanced = msg.split("Advanced:")
        # plain steps first (initech, Nov 18): what happened, what to do, no port number or file name on the main lines
        self.assertIn("another program on this computer is already using a connection point (port)", main)
        self.assertIn("1. Close the other program, or restart your computer.", main)
        self.assertIn("2. Gorilla Warden then starts by itself.", main)
        self.assertNotIn("8790", main)
        self.assertNotIn("gorilla-warden.toml", main)
        self.assertIn("port 8790 is used by another program", advanced)
        self.assertNotIn("8780", advanced)
        self.assertIn("gorilla-warden.toml", advanced)

    def test_both_ports_taken(self):
        ok, msg = self.run_check(lambda port, path: (200, b"not json"), connectable=lambda p: True)
        self.assertFalse(ok)
        self.assertIn("ports 8790 and 8780 are used by another program", msg)

    def test_not_started_points_to_the_log(self):
        ok, msg = self.run_check(lambda port, path: None)
        self.assertFalse(ok)
        main, advanced = msg.split("Advanced:")
        self.assertIn("taking longer than usual to start", main)
        self.assertIn("1. Wait a minute, then click Gorilla Warden's icon next to the clock and choose Open dashboard.",
                      main)
        self.assertIn("2. If it still doesn't open, restart your computer.", main)
        self.assertNotIn("gorilla-warden.log", main)
        self.assertIn("didn't answer within 3 seconds", advanced)
        self.assertIn("Event Viewer", advanced)
        self.assertIn("gorilla-warden.log", advanced)     # the service's own log: crashes and restarts are there

    def test_reads_the_ports_from_the_config(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("[server]\nport = 9100\n\n[ui]\nport = 9101\n")
        seen = []
        self.run_check(lambda port, path: seen.append((port, path)), wait=0, ddir=d)
        self.assertEqual(sorted(seen), [(9100, "/healthz"), (9101, "/")])


class InstalledDataDirTest(unittest.TestCase):
    """uninstall --purge, check and a reinstall use the folder the installed service runs with (review, Oct 6)."""
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_read_back_from_each_platform(self):
        # Windows forbids " and \ in names; the other awkward characters are kept there
        for name in ["gw", 'my data 100% $USER (q)' if os.name == "nt" else 'my data 100% $USER "q" \\x']:
            d = os.path.join(self.home, name)
            service.install(d, "linux", FakeRunner(), self.home, CMD)
            self.assertEqual(service.installed_data_dir("linux", home=self.home), d)
            service.install(d, "macos", FakeRunner(), self.home, CMD)
            self.assertEqual(service.installed_data_dir("macos", home=self.home), d)
        for d in [r"C:\ProgramData\GorillaWarden", "D:\\Gorilla data\\"]:
            bin_path = service.windows_commands([r"C:\Program Files\GW\gorilla-warden.exe"], d)[0][4]
            out = f"[SC] QueryServiceConfig SUCCESS\n        BINARY_PATH_NAME   : {bin_path}\n        LOAD_ORDER_GROUP   :\n"
            self.assertEqual(service.installed_data_dir("windows", FakeRunner(out=out)), d)

    def test_windows_data_dir_read_from_the_registry_not_sc_output(self):
        """Probe round 31: sc.exe's piped output is in the console code page and was decoded as ANSI, so
        "Ana María" came back as "Ana Mar¡a" (cp850 0xA1 read as cp1252). The registry's ImagePath is Unicode."""
        d = "C:\\Users\\Ana María O'Brien\\Gorilla data"
        bin_path = service.windows_commands([r"C:\Program Files\GW\gorilla-warden.exe"], d)[0][4]
        garbled = bin_path.encode("cp850").decode("cp1252")
        self.assertNotEqual(garbled, bin_path)
        sc = f"[SC] QueryServiceConfig SUCCESS\n        BINARY_PATH_NAME   : {garbled}\n"
        self.assertEqual(service.installed_data_dir("windows", FakeRunner(out=sc, image=bin_path)), d)
        r = FakeRunner(out=sc)                      # registry unreadable: sc.exe as before
        self.assertEqual(service.installed_data_dir("windows", r), garbled.split("--data-dir ")[1].strip('"'))
        self.assertIn(["sc.exe", "qc", service.WIN_NAME, "4096"], r.calls)

    def test_fake_runner_only_overrides_real_methods(self):
        """verify/20261014-0706: a function added in the middle of Runner pushed sleep() out of the class. The
        fake defines its own sleep, so only the Windows service smoke saw it (uninstall: no attribute 'sleep')."""
        for name in [n for n, v in vars(FakeRunner).items() if callable(v) and not n.startswith("__")]:
            self.assertTrue(callable(getattr(service.Runner, name, None)), name)

    @unittest.skipIf(os.name == "nt", "reads the real registry on Windows")
    def test_registry_read_is_none_off_windows(self):
        self.assertIsNone(service.Runner().image_path(service.WIN_NAME))

    def test_not_installed(self):
        self.assertIsNone(service.installed_data_dir("linux", home=self.home))
        self.assertIsNone(service.installed_data_dir("macos", home=self.home))
        self.assertIsNone(service.installed_data_dir("windows", FakeRunner(out="[SC] OpenService FAILED 1060")))

    @unittest.skipIf(os.name == "nt", "Linux unit paths are only ever worked out on Linux")
    def test_linux_unit_ignores_the_shells_xdg_config_home(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/elsewhere"}):
            self.assertTrue(service.paths("linux")["unit"].startswith(os.path.expanduser("~/.config/systemd/user/")))

    def test_purge_uses_the_installed_folder_and_declining_returns_2(self):
        from unittest import mock
        custom = os.path.join(self.home, "custom")
        os.makedirs(custom)
        with mock.patch.object(service, "installed_data_dir", return_value=custom), \
                mock.patch.object(service, "uninstall", return_value="removed") as un, \
                mock.patch.object(service, "platform", return_value="linux"), \
                mock.patch("builtins.input", return_value="no"):
            self.assertEqual(service.main(["uninstall", "--purge"]), 2)
            un.assert_not_called()
            self.assertTrue(os.path.isdir(custom))
            with mock.patch("builtins.input", return_value="DELETE"):
                self.assertEqual(service.main(["uninstall", "--purge"]), 0)
            un.assert_called_once()
            self.assertFalse(os.path.exists(custom))

    def test_install_and_uninstall_forget_an_unfinished_update_switch(self):
        from unittest import mock
        from gw import updater
        d = os.path.join(self.home, "data")
        os.makedirs(d)
        for action, fn in (("install", "install"), ("uninstall", "uninstall")):
            updater.write_mark(d, "/old/gorilla-warden", {"to": "0.6.0"})
            with mock.patch.object(service, fn, return_value="done"), \
                    mock.patch.object(service, "check", return_value=(True, "ok")), \
                    mock.patch("gw.connect.disconnect_everywhere", return_value=[]), \
                    mock.patch.object(service, "platform", return_value="linux"), \
                    mock.patch("sys.stdout"):     # Windows: install() itself forgets it (ProbeRound14Test)
                self.assertEqual(service.main([action, "--data-dir", d]), 0)
            self.assertIsNone(updater.read_mark(d), action)

    def test_uninstall_scripts_stop_when_purge_is_declined(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "packaging"))
        import make_macos_pkg
        self.assertNotIn("service uninstall $PURGE || true", make_macos_pkg.UNINSTALL)
        # the system install's uninstall (the .pkg's default since Nov 18): stop before anything is removed
        self.assertRegex(make_macos_pkg.UNINSTALL,
                         r'(?s)service uninstall --system \$PURGE \$CONFIRMED \|\| RC=\$\?\n.*\[ "\$RC" = 2 \] && \{ .*exit 1; \}\n'
                         r'.*\nelse\n.*\nfi\n.*rm -f')
        bat = open(os.path.join(os.path.dirname(__file__), "..", "packaging", "windows", "uninstall.bat")).read()
        self.assertLess(bat.index('if "%errorlevel%"=="2"'), bat.index("taskkill"))


class ProbeRound7Test(unittest.TestCase):
    """service install / uninstall probe (Oct 11, builder): each case reproduced before the fix."""
    def setUp(self):
        self.home, self.ddir = tempfile.mkdtemp(), tempfile.mkdtemp()

    def test_unit_refuses_line_breaks_and_paths_systemd_cant_run(self):
        with self.assertRaisesRegex(service.ServiceError, "line break"):
            service.systemd_unit(CMD, "/tmp/x\nExecStartPost=/bin/touch /tmp/pwned")
        for bad in ('/opt/a"b/gw', "/opt/a\\b/gw", "/opt/a'b/gw"):
            with self.assertRaises(service.ServiceError):
                service.systemd_unit([bad], "/d")

    def test_dollar_stays_single_in_the_program_path_only(self):
        u = service.systemd_unit(["/opt/dol$HOME/gw", "x$y"], "/d$z")
        self.assertIn('ExecStart="/opt/dol$HOME/gw" "x$$y" --no-browser --data-dir "/d$$z"', u)

    def test_linux_uninstall_keeps_the_unit_when_systemctl_fails(self):
        service.install(self.ddir, "linux", FakeRunner(), self.home, CMD)
        unit = service.paths("linux", self.home)["unit"]
        r = FakeRunner(codes={("systemctl", "--user", "disable"): 1}, out="Failed to connect to bus")
        with self.assertRaisesRegex(service.ServiceError, "nothing was removed"):
            service.uninstall("linux", r, self.home)
        self.assertTrue(os.path.exists(unit))
        r = FakeRunner(codes={("systemctl", "--user", "disable"): 1}, out="Unit gorilla-warden.service not loaded.")
        service.uninstall("linux", r, self.home)
        self.assertFalse(os.path.exists(unit))

    def test_windows_marked_for_deletion_counts_as_removed(self):
        r = FakeRunner(codes={("sc.exe", "delete", "GorillaWarden"): 1072})
        self.assertIn("removed", service.uninstall("windows", r))

    def test_windows_program_folder_locked_or_refused(self):
        prog = tempfile.mkdtemp()
        for n in ("gorilla-warden.exe", "gorilla-warden-tray.exe", "_internal", "install.bat", ".dl-1.zip"):
            open(os.path.join(prog, n), "w").close()
        exe = os.path.join(prog, "gorilla-warden.exe")
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        service.install(self.ddir, "windows", r, None, [exe])
        acl = service.windows_program_acl(prog)
        self.assertLess(r.calls.index(acl), next(i for i, c in enumerate(r.calls) if c[:2] == ["sc.exe", "create"]))
        self.assertEqual([a.split(":")[0] for a in acl if a.startswith("*S-")],
                         ["*S-1-5-18", "*S-1-5-32-544", "*S-1-5-32-545", "*S-1-3-4"])
        self.assertTrue(all(a.endswith(":(OI)(CI)RX") for a in acl[-2:]))   # Users, the owner: never change
        open(os.path.join(prog, "thesis.docx"), "w").close()             # unzipped straight into Downloads
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        with self.assertRaisesRegex(service.ServiceError, "folder of its own"):
            service.install(self.ddir, "windows", r, None, [exe])
        self.assertFalse(any(c[:2] == ["sc.exe", "create"] for c in r.calls))

    def test_uninstall_bat_stops_on_any_failure(self):
        bat = open(os.path.join(os.path.dirname(__file__), "..", "packaging", "windows", "uninstall.bat")).read()
        after = bat[bat.index("service uninstall"):]
        self.assertLess(after.index("if errorlevel 1 ("), after.index("taskkill"))


class ReviewOct7Test(unittest.TestCase):
    """service install / uninstall --purge review (Oct 7). Scratch HOME and data folders; no system command runs."""
    def setUp(self):
        from unittest import mock
        self.home = tempfile.mkdtemp()
        # Windows takes ~ from USERPROFILE and the app's folders from LOCALAPPDATA/APPDATA/ProgramData: without
        # these, the tests touched the machine's real Gorilla Warden folders on Windows (CI, 2026-10-07)
        env = {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
               "XDG_DATA_HOME": os.path.join(self.home, ".local", "share"), "USERPROFILE": self.home, "LOCALAPPDATA": os.path.join(self.home, "AppData", "Local"), "APPDATA": os.path.join(self.home, "AppData", "Roaming"), "ProgramData": os.path.join(self.home, "ProgramData")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(service, "platform", return_value="linux")
        p.start()
        self.addCleanup(p.stop)

    def main(self, argv, answer="DELETE"):
        import contextlib
        import io
        from unittest import mock
        out, err = io.StringIO(), io.StringIO()
        inp = mock.patch("builtins.input", side_effect=answer) if isinstance(answer, type) else \
            mock.patch("builtins.input", return_value=answer)
        with inp, mock.patch.object(service, "uninstall", return_value="removed") as un, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = service.main(argv)
        return rc, out.getvalue() + err.getvalue(), un

    def test_relative_data_dir_is_stored_absolute(self):
        # the service starts in another folder (systemd: home or the app folder; Windows: System32)
        cwd = os.getcwd()
        os.chdir(self.home)
        try:
            service.install("rel data", "linux", FakeRunner(), self.home, CMD)
        finally:
            os.chdir(cwd)
        # resolved: on macOS the temp folder is /var/... and /private/var/... at once
        self.assertEqual(os.path.realpath(service.installed_data_dir("linux", home=self.home)),
                         os.path.realpath(os.path.join(self.home, "rel data")))

    def test_purge_deletes_only_warden_files(self):
        docs = os.path.join(self.home, "Documents")      # service install --data-dir ~/Documents
        os.makedirs(docs)
        from gw import app
        app.ensure_config(docs)
        os.makedirs(os.path.join(docs, "backups", "updates"))
        for n in ("gorilla-warden.db", "gorilla-warden.db-wal", "gorilla-warden.log", "crashes.json",
                  "gorilla-warden.db.damaged-20261011-035921", "gorilla-warden.db.damaged-20261011-035921-wal",
                  "gorilla-warden.db.unwritten-1-2-ab.jsonl", "backups/gorilla-warden.db.settings.db",
                  "backups/gorilla-warden.db.settings.prev.db", "backups/updates/before-0.5.1.db"):
            open(os.path.join(docs, n), "w").close()
        with open(os.path.join(docs, "thesis.docx"), "w") as f:
            f.write("not Warden's")
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", docs])
        self.assertEqual(rc, 0)
        self.assertEqual(os.listdir(docs), ["thesis.docx"])     # backups/ went too: nothing else was in it
        self.assertIn("Kept the folder", out)

    @unittest.skipIf(sys.platform == "win32", "the macOS menu-bar item's lock uses fcntl")
    def test_purge_removes_the_tray_lock_and_log(self):
        # release run 42890624902 (Nov 10): the .pkg's "uninstall --purge" kept the data folder, "it holds files
        # that aren't Gorilla Warden's": the menu-bar item's tray.lock. Any tray's tray.log would have done the same
        from gw import app, tray_mac
        d = os.path.join(self.home, "data")
        app.ensure_config(d)
        lock = tray_mac.single(d)
        self.assertIsNotNone(lock)
        lock.close()
        from gw.tray import TrayLog
        log = TrayLog(d)
        log.MAX = 10
        log.write("tray started")
        log.write("tray started again")     # over MAX: the first copy becomes tray.log.1
        self.assertEqual(sorted(os.listdir(d))[-3:], ["tray.lock", "tray.log", "tray.log.1"])
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", d])
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(d))
        self.assertNotIn("aren't Gorilla Warden's", out)

    def connection_files(self, d, listed: str):
        stamp = os.path.join(d, "backups", "20261012-083000-123456")
        os.makedirs(stamp)
        for n, text in (("connected.json", listed), ("connected.lock", ""),
                        ("backups/20261012-083000-123456/manifest.json", "{}"),
                        ("backups/20261012-083000-123456/0-settings.json", "{}")):
            with open(os.path.join(d, n), "w") as f:
                f.write(text)

    def test_purge_removes_the_connection_list_and_backups_once_all_are_undone(self):
        from gw import app
        d = os.path.join(self.home, "data")
        app.ensure_config(d)
        self.connection_files(d, '{"agents": {}}')
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", d])
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(d))     # was: kept, "it holds files that aren't Gorilla Warden's"
        self.assertNotIn("aren't Gorilla Warden's", out)

    def test_purge_keeps_them_when_a_connection_couldnt_be_undone(self):
        from gw import app
        d = os.path.join(self.home, "data")
        app.ensure_config(d)
        self.connection_files(d, "not json")    # the list can't be read: nothing is known to be undone
        with open(os.path.join(d, "backups", "mine.txt"), "w") as f:
            f.write("the user's")
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", d])
        self.assertEqual(rc, 0)
        for n in ("connected.json", "backups/20261012-083000-123456/0-settings.json", "backups/mine.txt"):
            self.assertTrue(os.path.exists(os.path.join(d, n)), n)
        self.assertIn("a connection couldn't be undone", out)
        self.assertFalse(os.path.exists(os.path.join(d, "gorilla-warden.toml")))   # Warden's own files still go

    def test_new_data_folders_get_their_own_master_key(self):
        from gw import app, config
        a, b = os.path.join(self.home, "a"), os.path.join(self.home, "b")
        ka, kb = (config.load(app.ensure_config(d)).key_path for d in (a, b))
        self.assertNotEqual(ka, kb)
        self.assertEqual(os.path.basename(config.load(app.ensure_config(app.data_dir())).key_path), "master.key")

    def test_purge_keeps_a_master_key_another_install_uses(self):
        # folders made before each got its own key all name the shared master.key
        from gw import app
        shared = os.path.join(app.key_dir(), "master.key")
        os.makedirs(os.path.dirname(shared))
        with open(shared, "w") as f:
            f.write("k")
        custom = os.path.join(self.home, "custom")
        for d in (app.data_dir(), custom):
            os.makedirs(d)
            with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
                q = lambda p: p.replace("\\", "/")              # TOML-safe on Windows
                f.write(f'[server]\ndb = "{q(d)}/gorilla-warden.db"\nkey_path = "{q(shared)}"\n')
        rc, out, _ = self.main(["uninstall", "--purge", "--data-dir", custom])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(shared))
        self.assertIn("Kept the master key", out)
        self.assertFalse(os.path.exists(custom))
        rc, out, _ = self.main(["uninstall", "--purge", "--data-dir", app.data_dir()])   # the last user: deleted
        self.assertFalse(os.path.exists(shared))

    def test_errors_are_one_line_not_tracebacks(self):
        from unittest import mock
        d = os.path.join(self.home, "d")
        # a Linux program path: on a Windows runner sys.executable has backslashes, which the unit check refuses first
        with mock.patch.object(service.subprocess, "run", side_effect=FileNotFoundError(2, "No such file")), \
                mock.patch.object(service, "self_cmd", return_value=["/opt/gw/bin/python", "-m", "gw.app"]):
            rc, out, _ = self.main(["install", "--no-check", "--data-dir", d])     # Linux without systemd
        self.assertEqual(rc, 1)
        self.assertIn("systemctl isn't available", out)
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("[server]\nport = 'x'\n")
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", d])
        self.assertEqual(rc, 2)             # as declining: uninstall.sh / uninstall.bat keep the app in place
        self.assertIn("port must be a whole number", out)
        un.assert_not_called()                                     # nothing changed
        rc, out, _ = self.main(["check", "--wait", "0", "--data-dir", d])
        self.assertEqual(rc, 1)
        os.remove(os.path.join(d, "gorilla-warden.toml"))
        rc, out, un = self.main(["uninstall", "--purge", "--data-dir", d], answer=EOFError)   # no stdin
        self.assertEqual(rc, 2)
        un.assert_not_called()
        self.assertTrue(os.path.isdir(d))


if __name__ == "__main__":
    unittest.main()


class DeepCheckTest(unittest.TestCase):
    """The updater's check asks the proxy for /healthz?deep=1 and names what's failing."""

    def run_check(self, fetch, deep=True):
        t = [0.0]

        def sleep(d):
            t[0] += d
        return service.check(tempfile.mkdtemp(), wait=3, fetch=fetch, connectable=lambda p: True, sleep=sleep,
                             clock=lambda: t[0], plat="linux", deep=deep)

    def test_asks_for_the_deep_check(self):
        seen = []

        def fetch(port, path):
            seen.append(path)
            return (200, b'{"ok": true}') if path.startswith("/healthz") else (200, b"<title>Gorilla Warden</title>")
        self.assertTrue(self.run_check(fetch)[0])
        self.assertIn("/healthz?deep=1", seen)
        seen.clear()
        self.run_check(fetch, deep=False)
        self.assertIn("/healthz", seen)
        self.assertNotIn("/healthz?deep=1", seen)

    def test_names_the_failing_check(self):
        def fetch(port, path):
            if path.startswith("/healthz"):
                return 503, b'{"ok": false, "checks": {"usage_log": true, "agents": true, ' \
                            b'"keys": "2 stored key(s) can\'t be decrypted"}}'
            return 200, b"<title>Gorilla Warden</title>"
        ok, msg = self.run_check(fetch)
        self.assertFalse(ok)
        main, advanced = msg.split("Advanced:")
        self.assertIn("it can't pass your agents' requests on yet", main)
        self.assertIn("1. Restart your computer.", main)
        self.assertIn("Report a bug", main)
        self.assertIn("support@flamingape.ai", main)
        self.assertNotIn("decrypted", main)
        self.assertIn("can't serve requests: 2 stored key(s) can't be decrypted", advanced)
        self.assertNotIn("another program", msg)


class DeepToleranceTest(unittest.TestCase):
    """Review fix: a check that already failed before the update (a key lost earlier) doesn't fail the new version."""
    BAD_KEY = (503, b'{"ok": false, "checks": {"usage_log": true, "agents": true, "keys": "1 stored key(s) can\'t be decrypted"}}')

    def run_check(self, fetch, tolerate=frozenset()):
        t = [0.0]

        def sleep(d):
            t[0] += d
        return service.check(tempfile.mkdtemp(), wait=3, fetch=fetch, connectable=lambda p: True, sleep=sleep,
                             clock=lambda: t[0], plat="linux", deep=True, tolerate=tolerate)

    def fetch(self, port, path):
        return self.BAD_KEY if path.startswith("/healthz") else (200, b"<title>Gorilla Warden</title>")

    def test_failure_from_before_is_tolerated(self):
        self.assertFalse(self.run_check(self.fetch)[0])
        self.assertTrue(self.run_check(self.fetch, tolerate={"keys"})[0])

    def test_deep_failures_reads_the_running_version(self):
        self.assertEqual(service.deep_failures(tempfile.mkdtemp(), fetch=self.fetch), {"keys"})
        self.assertEqual(service.deep_failures(tempfile.mkdtemp(), fetch=lambda p, q: (200, b'{"ok": true}')), set())
        self.assertIsNone(service.deep_failures(tempfile.mkdtemp(), fetch=lambda p, q: None))

    def test_stale_reason_not_reported(self):
        calls = [0]

        def fetch(port, path):                # one 503, then the proxy stops answering
            if path.startswith("/healthz"):
                calls[0] += 1
                return self.BAD_KEY if calls[0] == 1 else None
            return (200, b"<title>Gorilla Warden</title>")
        ok, msg = self.run_check(fetch)
        self.assertFalse(ok)
        self.assertNotIn("can't serve requests", msg)


class ProbeRound14Test(unittest.TestCase):
    """Windows service lifecycle probe (Oct 12): each case reproduced before the fix."""
    def setUp(self):
        self.ddir = tempfile.mkdtemp()

    def test_windows_install_drops_a_cut_off_update_switch_task(self):
        # an update switch that couldn't finish keeps its task (boot trigger) for the next start of Windows; the
        # installer's reinstall cleared only the switch's file, so at the next boot the task switched the fresh
        # install over to the old unpacked version (no file: a new switch, from the base)
        from gw import updater, updater_win
        updater.write_mark(self.ddir, r"C:\GW\gorilla-warden.exe", {"to": "0.6.0"})
        open(os.path.join(self.ddir, "gorilla-warden.toml"), "w").close()
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        service.install(self.ddir, "windows", r, None, CMD)
        create = next(i for i, c in enumerate(r.calls) if c[:2] == ["sc.exe", "create"])
        self.assertLess(r.calls.index(["schtasks.exe", "/Delete", "/TN", updater_win.TASK, "/F"]), create)
        self.assertLess(r.calls.index(["sc.exe", "delete", service.WIN_RESUME_NAME]), create)
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_windows_install_refused_keeps_the_update_switch(self):
        # `service install` while the service is installed is refused, but the switch's file was already gone:
        # the cut-off switch's next run then took a broken new version as finished instead of going back
        from unittest import mock
        from gw import updater
        updater.write_mark(self.ddir, r"C:\GW\gorilla-warden.exe", {"to": "0.6.0"})
        with mock.patch.object(service, "platform", return_value="windows"), \
                mock.patch.object(service, "installed_data_dir", return_value=None), \
                mock.patch.object(service, "Runner", FakeRunner), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(service.main(["install", "--data-dir", self.ddir, "--no-check"]), 1)
        self.assertIsNotNone(updater.read_mark(self.ddir))

    def test_windows_uninstall_drops_a_cut_off_update_switch_task(self):
        # `service uninstall --purge` by hand (the installer's uninstaller does it itself) left the task: at every
        # start of Windows it found no service, failed writing its result into the deleted data folder, and so
        # never removed itself
        from gw import updater_win
        gone = os.path.join(self.ddir, "purged")
        no_service = FakeRunner(codes={("sc.exe", "qc", service.WIN_NAME): 1060})
        with self.assertRaises(OSError):
            updater_win.apply(tempfile.mkdtemp(), "0.9.0", gone, runner=no_service, check=lambda d, w: (True, ""))
        self.assertNotIn(["schtasks.exe", "/Delete", "/TN", updater_win.TASK, "/F"], no_service.calls)
        r = FakeRunner()
        service.uninstall("windows", r)
        self.assertIn(["schtasks.exe", "/Delete", "/TN", updater_win.TASK, "/F"], r.calls)


# the rights Windows 11 gives these folders (icacls, test PC); flags: 0x01 OI, 0x02 CI, 0x08 IO, 0x10 inherited
TI = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
INITECH = "S-1-5-21-1-2-3-1001"
FOLDERS = {
    "C:\\": ("S-1-5-32-544", [(0, 3, 0x1F01FF, "S-1-5-32-544"), (0, 3, 0x1F01FF, "S-1-5-18"),
                              (0, 3, 0x1200A9, "S-1-5-32-545"), (0, 0x0B, 0x1301BF, "S-1-5-11"),
                              (0, 0, 0x4, "S-1-5-11")]),
    "C:\\Program Files": (TI, [(0, 0, 0x1F01FF, TI), (0, 0x0B, 0x10000000, TI), (0, 0, 0x1301BF, "S-1-5-18"),
                               (0, 0, 0x1301BF, "S-1-5-32-544"), (0, 0, 0x1200A9, "S-1-5-32-545"),
                               (0, 0x0B, 0x10000000, "S-1-3-0"), (0, 0, 0x1200A9, "S-1-15-2-1")]),
    "C:\\ProgramData": ("S-1-5-18", [(0, 3, 0x1F01FF, "S-1-5-18"), (0, 3, 0x1F01FF, "S-1-5-32-544"),
                                     (0, 0x0B, 0x1F01FF, "S-1-3-0"), (0, 3, 0x1200A9, "S-1-5-32-545"),
                                     (0, 2, 0x116, "S-1-5-32-545")]),
    "C:\\Users": ("S-1-5-18", [(0, 3, 0x1F01FF, "S-1-5-18"), (0, 3, 0x1F01FF, "S-1-5-32-544"),
                               (0, 3, 0x1200A9, "S-1-5-32-545"), (0, 3, 0x1200A9, "S-1-1-0")]),
    "C:\\Users\\you": (INITECH, [(0, 3, 0x1F01FF, "S-1-5-18"), (0, 3, 0x1F01FF, "S-1-5-32-544"),
                             (0, 3, 0x1F01FF, INITECH)]),
    "C:\\Users\\you\\Downloads": (INITECH, [(0, 0x13, 0x1F01FF, "S-1-5-18"), (0, 0x13, 0x1F01FF, "S-1-5-32-544"),
                                        (0, 0x13, 0x1F01FF, INITECH)]),
    # made by an administrator straight under C:\ : inherits "Authenticated Users: modify", so anyone may rename it
    "C:\\Tools": ("S-1-5-32-544", [(0, 0x13, 0x1F01FF, "S-1-5-32-544"), (0, 0x13, 0x1F01FF, "S-1-5-18"),
                                   (0, 0x13, 0x1200A9, "S-1-5-32-545"), (0, 0x13, 0x1301BF, "S-1-5-11")]),
}


@unittest.skipIf(os.name == "nt", "Windows paths given as text, read with posix rules here")
class SwapCheckTest(unittest.TestCase):
    """A zip install unzipped under a user's Downloads: its program folder is locked, but that user may rename it
    away through its parent and put one with their own gorilla-warden.exe at the same path, which the SYSTEM
    service then runs (review, Nov 1)."""
    def setUp(self):
        import ntpath
        for name in ("dirname", "abspath", "realpath", "normcase"):
            p = mock.patch.object(service.os.path, name, getattr(ntpath, name))
            p.start()
            self.addCleanup(p.stop)

    def swap(self, path, folders=FOLDERS):
        return service.windows_swappable(path, read=lambda f: folders[f])

    def test_admin_only_folders_pass(self):
        for path in ("C:\\Program Files\\Gorilla Warden", "C:\\ProgramData\\GorillaWarden", "C:\\GorillaWarden"):
            self.assertIsNone(self.swap(path), path)

    def test_user_folders_and_inherited_modify_are_refused(self):
        self.assertEqual(self.swap("C:\\Users\\you\\Downloads\\gorilla-warden"), ("C:\\Users\\you\\Downloads", INITECH))
        self.assertEqual(self.swap("C:\\Users\\you\\gw-data"), ("C:\\Users\\you", INITECH))
        self.assertEqual(self.swap("C:\\Tools\\GorillaWarden"), ("C:\\Tools", "S-1-5-11"))

    def test_owner_rights_and_placeholders(self):
        mine = {"C:\\": FOLDERS["C:\\"], "C:\\GW": (INITECH, [(0, 0, 0x1F01FF, "S-1-5-32-544")])}
        self.assertEqual(self.swap("C:\\GW\\x", mine), ("C:\\GW", INITECH))     # an owner may rewrite the rights
        mine["C:\\GW"][1].append((0, 0, 0x1200A9, "S-1-3-4"))              # unless OWNER RIGHTS limits it
        self.assertIsNone(self.swap("C:\\GW\\x", mine))
        mine["C:\\GW"][1].append((0, 0, 0x1301BF, "S-1-3-4"))
        self.assertEqual(self.swap("C:\\GW\\x", mine), ("C:\\GW", INITECH))
        adm = {"C:\\": FOLDERS["C:\\"], "C:\\GW": ("S-1-5-32-544", [(0, 0, 0x1F01FF, "S-1-3-4"),
                                                                    (0, 0, 0x10000000, "S-1-3-0")])}
        self.assertIsNone(self.swap("C:\\GW\\x", adm))   # the owner is an administrator; CREATOR OWNER = new items

    def test_each_right_and_no_dacl(self):
        for mask in (0x40, 0x10000, 0x40000, 0x80000, 0x10000000):
            f = {"C:\\": FOLDERS["C:\\"], "C:\\GW": ("S-1-5-18", [(0, 0, mask, "S-1-5-32-545")])}
            self.assertEqual(self.swap("C:\\GW\\x", f), ("C:\\GW", "S-1-5-32-545"), hex(mask))
            f["C:\\GW"] = ("S-1-5-18", [(1, 0, mask, "S-1-5-32-545"), (0, 0x08, mask, "S-1-5-32-545")])
            self.assertIsNone(self.swap("C:\\GW\\x", f), hex(mask))        # deny / inherit-only: not granted
        self.assertEqual(self.swap("C:\\GW\\x", {"C:\\": FOLDERS["C:\\"], "C:\\GW": ("S-1-5-18", None)}),
                         ("C:\\GW", "S-1-1-0"))
        root = {"C:\\": ("S-1-5-32-544", [(0, 0, 0x10000, "S-1-5-11")])}   # a drive's root can't be renamed
        self.assertIsNone(self.swap("C:\\GW", root))
        root["C:\\"][1].append((0, 0, 0x40, "S-1-5-11"))
        self.assertEqual(self.swap("C:\\GW", root), ("C:\\", "S-1-5-11"))

    def test_link_or_unreadable_folder_above(self):
        f = {"C:\\": FOLDERS["C:\\"], "C:\\GW": ("S-1-5-32-544", [(0, 0, 0x1F01FF, "S-1-5-32-544")])}
        self.assertIsNone(self.swap("C:\\GW\\x", f))
        with mock.patch.object(service, "is_link", lambda p: p == "C:\\GW"):     # its own rights are never read
            self.assertEqual(self.swap("C:\\GW\\x", f), ("C:\\GW", "link"))
            with mock.patch.object(service, "windows_security", lambda p: f[p]), \
                    self.assertRaisesRegex(service.ServiceError, "is a link .* without links in its path"):
                service._refuse_swappable("C:\\GW\\x", "program")

        def bad(p):
            raise OSError(50, "The request is not supported")
        self.assertEqual(service.windows_swappable("C:\\GW\\x", read=bad), ("C:\\GW", "unreadable"))
        with mock.patch.object(service, "windows_security", bad), \
                self.assertRaisesRegex(service.ServiceError, "rights of C:\\\\GW can't be read"):
            service._refuse_swappable("C:\\GW\\x", "data")

    def test_install_refuses_before_locking_or_registering(self):
        prog = "C:\\Users\\you\\Downloads\\gorilla-warden"
        r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
        read = lambda f: FOLDERS[f]
        with mock.patch.object(service, "windows_security", read), \
                mock.patch.object(service, "make_locked_dir"), mock.patch.object(service, "is_link", lambda p: False), \
                mock.patch.object(service, "windows_foreign_owner", lambda p: None), \
                mock.patch.object(service.os, "listdir", lambda p: ["gorilla-warden.exe", "_internal"]
                                  if p.endswith(("gorilla-warden", "Gorilla Warden")) else []), \
                mock.patch.object(service.os.path, "isdir", lambda p: True):
            with self.assertRaisesRegex(service.ServiceError, "could be swapped .* lets S-1-5-21-1-2-3-1001 .*"
                                                              "C:\\\\Program Files"):
                service.install("C:\\ProgramData\\GorillaWarden", "windows", r, None, [prog + "\\gorilla-warden.exe"])
            self.assertFalse([c for c in r.calls if c[0] == "icacls" or c[:2] == ["sc.exe", "create"]])
            with self.assertRaisesRegex(service.ServiceError, "could be swapped .* leave out --data-dir"):
                service.install("C:\\Users\\you\\gw-data", "windows", r, None, CMD)
            self.assertFalse([c for c in r.calls if c[0] == "icacls" or c[:2] == ["sc.exe", "create"]])
            r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
            prog = "C:\\Program Files\\Gorilla Warden"
            service.install("C:\\ProgramData\\GorillaWarden", "windows", r, None, [prog + "\\gorilla-warden.exe"])
            self.assertIn(service.windows_program_acl(prog), r.calls)


@unittest.skipUnless(os.name == "nt", "Windows security calls")
class SwapCheckRealTest(unittest.TestCase):
    def test_real_folders(self):
        read = REAL_SECURITY
        pf, pd = os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramData", r"C:\ProgramData")
        drive = os.environ.get("SystemDrive", "C:") + "\\"
        for path in (os.path.join(pf, "Gorilla Warden"), os.path.join(pd, "GorillaWarden"),
                     os.path.join(drive, "GorillaWarden")):
            self.assertIsNone(service.windows_swappable(path, read=read), path)
        d = tempfile.mkdtemp()                          # under this account's own profile
        self.addCleanup(os.rmdir, d)
        hit = service.windows_swappable(os.path.join(d, "gorilla-warden"), read=read)
        self.assertIsNotNone(hit)
        self.assertTrue(service.windows_account_name(hit[1]))


@unittest.skipIf(os.name == "nt", "Windows paths given as text, read with posix rules here")
class CheckFoldersTest(unittest.TestCase):
    """The Windows installer stopped and removed the old service, copied the files, and only then did install()
    refuse the folder: an upgrade in C:\\Tools\\Gorilla Warden was left with no service at all (Nov 1). It now asks
    `service check-folders` first, which must refuse the same folders and change nothing."""
    def setUp(self):
        import ntpath
        for name in ("dirname", "abspath", "realpath", "normcase"):
            p = mock.patch.object(service.os.path, name, getattr(ntpath, name))
            p.start()
            self.addCleanup(p.stop)

    def test_the_folders_install_refuses_are_refused_and_nothing_is_changed(self):
        with mock.patch.object(service, "windows_security", lambda f: FOLDERS[f]), \
                mock.patch.object(service, "is_link", lambda p: False), \
                mock.patch.object(service.os, "makedirs") as makedirs, mock.patch.object(service.os, "mkdir") as mkdir, \
                mock.patch.object(service, "Runner") as runner, mock.patch.object(service, "make_locked_dir") as made:
            for prog in ("C:\\Tools\\Gorilla Warden", "C:\\Users\\you\\Downloads\\gorilla-warden"):
                with self.assertRaisesRegex(service.ServiceError, "could be swapped .*C:\\\\Program Files"):
                    service.check_folders("C:\\ProgramData\\GorillaWarden", prog, "windows")
            with self.assertRaisesRegex(service.ServiceError, "could be swapped .* leave out --data-dir"):
                service.check_folders("C:\\Users\\you\\gw-data", "C:\\Program Files\\Gorilla Warden", "windows")
            self.assertEqual(service.check_folders("C:\\ProgramData\\GorillaWarden",
                                                   "C:\\Program Files\\Gorilla Warden", "windows"),
                             "The folders can be used.")
            for m in (makedirs, mkdir, runner, made):
                m.assert_not_called()


class CheckFoldersFilesTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.prog = os.path.join(self.d, "Tools")
        os.makedirs(os.path.join(self.prog, "_internal"))
        for name in ("gorilla-warden.exe", "notes.txt"):
            with open(os.path.join(self.prog, name), "w") as f:
                f.write("x")
        self.ddir = os.path.join(self.d, "data")
        for name, value in (("windows_swappable", lambda p: None), ("windows_foreign_owner", lambda p: None)):
            p = mock.patch.object(service, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_other_files_and_links_are_refused_and_a_missing_data_folder_isnt_made(self):
        with self.assertRaisesRegex(service.ServiceError, r"holds other files \(notes.txt\)"):
            service.check_folders(self.ddir, self.prog, "windows")
        with mock.patch.object(service, "is_link", lambda p: p == self.prog):
            with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
                service.check_folders(self.ddir, self.prog, "windows")
        with mock.patch.object(service, "is_link", lambda p: p == self.ddir):
            with self.assertRaisesRegex(service.ServiceError, "shortcut-style link to another folder"):
                service.check_folders(self.ddir, self.prog, "windows")
        os.remove(os.path.join(self.prog, "notes.txt"))
        self.assertEqual(service.check_folders(self.ddir, self.prog, "windows"), "The folders can be used.")
        self.assertFalse(os.path.exists(self.ddir))
        self.assertTrue(service.check_folders(self.ddir, self.prog, "linux").startswith("Nothing to check"))

    def test_cli_says_why_with_exit_3_for_the_default_data_folder(self):
        # 3, not 1: the installer goes on if the check couldn't run at all; install() still checks then
        import contextlib
        import io
        err = io.StringIO()
        with mock.patch.object(service, "platform", lambda: "windows"), \
                mock.patch.object(service, "default_data_dir", lambda plat=None: self.ddir), \
                mock.patch.object(service, "installed_data_dir", lambda: None), \
                contextlib.redirect_stderr(err):
            self.assertEqual(service.main(["check-folders", "--program-dir", self.prog]), 3)
        self.assertIn("holds other files (notes.txt)", err.getvalue())
        os.remove(os.path.join(self.prog, "notes.txt"))
        out = io.StringIO()
        with mock.patch.object(service, "platform", lambda: "windows"), \
                mock.patch.object(service, "default_data_dir", lambda plat=None: self.ddir), \
                mock.patch.object(service, "installed_data_dir", lambda: None), \
                contextlib.redirect_stdout(out):
            self.assertEqual(service.main(["check-folders", "--program-dir", self.prog]), 0)
        self.assertIn("can be used", out.getvalue())

    def test_an_upgrade_keeps_the_data_folder_the_installed_service_uses(self):
        """The installer removes the old service before `service install` runs, which then took the default data
        folder: a service installed with --data-dir came back with no settings (Nov 1). check-folders checks the
        installed service's folder and hands it on in a file (UTF-16LE, for NSIS); none for the default folder."""
        import contextlib
        import io
        os.remove(os.path.join(self.prog, "notes.txt"))
        custom = os.path.join(self.d, "My Wärden data")
        out_file = os.path.join(self.d, "gwdatadir.txt")
        checked = []

        def run(installed, *extra):
            if os.path.exists(out_file):
                os.remove(out_file)
            with mock.patch.object(service, "platform", lambda: "windows"), \
                    mock.patch.object(service, "default_data_dir", lambda plat=None: self.ddir), \
                    mock.patch.object(service, "installed_data_dir", lambda: installed), \
                    mock.patch.object(service, "check_folders",
                                      wraps=lambda d, p=None: checked.append(d) or "ok"), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = service.main(["check-folders", "--program-dir", self.prog, *extra])
            if not os.path.exists(out_file):
                return code, None
            with open(out_file, "rb") as f:
                raw = f.read()
            self.assertFalse(raw.startswith(b"\xff\xfe") or raw.endswith(b"\n\x00"), raw)   # no BOM, no newline
            return code, raw.decode("utf-16-le")

        self.assertEqual(run(custom, "--data-dir-out", out_file), (0, os.path.abspath(custom)))
        self.assertEqual(checked[-1], custom)
        self.assertEqual(run(None, "--data-dir-out", out_file), (0, None))        # default folder: no file
        self.assertEqual(checked[-1], self.ddir)
        self.assertEqual(run(self.ddir, "--data-dir-out", out_file), (0, None))   # installed in the default one
        self.assertEqual(run(custom), (0, None))                                   # no --data-dir-out: no file
        self.assertEqual(run(custom, "--data-dir", self.ddir, "--data-dir-out", out_file), (0, None))
        self.assertEqual(checked[-1], self.ddir)                                   # --data-dir given wins

    def test_a_refused_data_folder_writes_no_file(self):
        import contextlib
        import io
        out_file = os.path.join(self.d, "gwdatadir.txt")
        with mock.patch.object(service, "platform", lambda: "windows"), \
                mock.patch.object(service, "installed_data_dir", lambda: os.path.join(self.d, "custom")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(service.main(["check-folders", "--program-dir", self.prog,
                                           "--data-dir-out", out_file]), 3)     # notes.txt: refused
        self.assertFalse(os.path.exists(out_file))


# the lock's own entries as every file under a locked folder inherits them (flags 0x10: inherited)
LOCKED = [(0, 0x10, 0x1F01FF, "S-1-5-18"), (0, 0x10, 0x1F01FF, "S-1-5-32-544"), (0, 0x10, 0x1200A9, "S-1-5-32-545"),
          (0, 0x10, 0x1200A9, "S-1-3-4")]


@unittest.skipIf(os.name == "nt", "symbolic links and made-up rights on this system's temp folders")
class OpenInsideTest(unittest.TestCase):
    """icacls /inheritance:r /grant:r keeps any entry for a SID it doesn't name: the unzipping user's own "full
    control" on the program folder (inherited by every file then) or on one file survives the lock (test PC, Nov 1)."""
    def setUp(self):
        self.top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.top)
        os.makedirs(os.path.join(self.top, "_internal", "lib"))
        for f in ("gorilla-warden.exe", os.path.join("_internal", "python3.dll"),
                  os.path.join("_internal", "lib", "x.pyd")):
            open(os.path.join(self.top, f), "w").close()
        self.sd = {}

    def read(self, p):
        return self.sd.get(os.path.relpath(p, self.top), ("S-1-5-21-1-2-3-1001", list(LOCKED)))

    def inside(self, **kw):
        return service.windows_open_inside(self.top, read=self.read, **kw)

    def test_locked_tree_passes_even_owned_by_the_unzipping_user(self):
        self.assertIsNone(self.inside())                # OWNER RIGHTS read-only limits the owner

    def test_an_entry_kept_by_the_lock_is_refused(self):
        for rel in (".", os.path.join("_internal", "lib", "x.pyd")):
            for mask in (0x1301BF, 0x2, 0x10, 0x100, 0x10000, 0x40000, 0x10000000, 0x40000000):
                self.sd = {rel: ("S-1-5-32-544", LOCKED + [(0, 0, mask, "S-1-5-11")])}
                hit = self.inside()
                self.assertEqual(hit, (os.path.normpath(os.path.join(self.top, rel)), "S-1-5-11", "rights"),
                                 (rel, hex(mask)))
        self.sd = {"_internal": ("S-1-5-21-1-2-3-1001", [(0, 0, 0x1F01FF, "S-1-5-32-544")])}   # protected, no OW
        self.assertEqual(self.inside()[1:], ("S-1-5-21-1-2-3-1001", "rights"))

    def test_link_unreadable_and_not_windows(self):
        os.symlink(self.top, os.path.join(self.top, "_internal", "lib", "loop"))
        self.assertEqual(self.inside()[2], "link")
        os.remove(os.path.join(self.top, "_internal", "lib", "loop"))

        def bad(p):
            if p.endswith("python3.dll"):
                raise PermissionError(5, "Access is denied")
            return self.read(p)
        self.assertEqual(service.windows_open_inside(self.top, read=bad)[2], "unreadable")
        self.assertIsNone(service.windows_open_inside(self.top, read=lambda p: False))

    def test_data_folder_files_put_there_by_another_account(self):
        self.sd = {"gorilla-warden.exe": ("S-1-5-21-9-9-9-1002", list(LOCKED))}
        with mock.patch.object(service, "windows_own_sids", return_value={"S-1-5-21-1-2-3-1001"}):
            self.assertIsNone(self.inside())                                    # the program folder: rights only
            self.assertEqual(self.inside(owners=True)[1:], ("S-1-5-21-9-9-9-1002", "owner"))
            self.sd = {"gorilla-warden.exe": ("S-1-5-21-1-2-3-1001", list(LOCKED))}
            self.assertIsNone(self.inside(owners=True))                         # the installing account's own
            self.sd = {"_internal": ("S-1-5-21-9-9-9-1002", list(LOCKED))}      # a user's unzip, an admin's install
            with self.assertRaisesRegex(service.ServiceError, "_internal was put there by S-1-5-21-9-9-9-1002, not "
                                                              "by an administrator or by you.*fresh copy"):
                service._refuse_open_inside(self.top, "program", read=self.read)

    def test_install_refuses_after_the_lock_and_before_registering(self):
        import ntpath
        for name in ("dirname", "abspath", "realpath", "normcase"):
            p = mock.patch.object(service.os.path, name, getattr(ntpath, name))
            p.start()
            self.addCleanup(p.stop)
        prog = "C:\\Program Files\\Gorilla Warden"
        for where, what in ((prog, "program"), ("C:\\ProgramData\\GorillaWarden", "data")):
            r = FakeRunner(codes={("sc.exe", "query", "GorillaWarden"): 1060})
            hit = lambda top, read=None, owners=False: (top + "\\x", "S-1-5-11", "rights") if top == where else None
            with mock.patch.object(service, "windows_open_inside", hit), \
                    mock.patch.object(service, "make_locked_dir"), \
                    mock.patch.object(service, "is_link", lambda p: False), \
                    mock.patch.object(service, "windows_foreign_owner", lambda p: None), \
                    mock.patch.object(service, "windows_swappable", lambda p: None), \
                    mock.patch.object(service.os, "listdir", lambda p: ["gorilla-warden.exe", "_internal"]
                                      if p == prog else []), \
                    mock.patch.object(service.os.path, "isdir", lambda p: True):
                with self.assertRaisesRegex(service.ServiceError, r"x still lets S-1-5-11 change it.*as SYSTEM"):
                    service.install("C:\\ProgramData\\GorillaWarden", "windows", r, None,
                                    [prog + "\\gorilla-warden.exe"])
            self.assertEqual(service.windows_program_acl(prog) in r.calls, what == "program", what)
            self.assertFalse([c for c in r.calls if c[:2] == ["sc.exe", "create"]], what)


@unittest.skipUnless(os.name == "nt", "Windows security calls")
class OpenInsideRealTest(unittest.TestCase):
    def test_real_lock(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: (subprocess.run(["icacls", d, "/reset", "/T", "/Q"], capture_output=True),
                                 shutil.rmtree(d, ignore_errors=True)))
        os.makedirs(os.path.join(d, "_internal"))
        open(os.path.join(d, "_internal", "a.dll"), "w").close()
        subprocess.run(["icacls", d, "/grant", "*S-1-5-11:(OI)(CI)F"], check=True, capture_output=True)
        subprocess.run(service.windows_program_acl(d), check=True, capture_output=True)
        hit = service.windows_open_inside(d, read=REAL_SECURITY)
        self.assertEqual((hit[0], hit[1], hit[2]), (d, "S-1-5-11", "rights"))     # kept by the lock
        subprocess.run(["icacls", d, "/remove:g", "*S-1-5-11"], check=True, capture_output=True)
        self.assertIsNone(service.windows_open_inside(d, read=REAL_SECURITY))
        subprocess.run(["icacls", os.path.join(d, "_internal", "a.dll"), "/grant", "*S-1-5-11:M"], check=True,
                       capture_output=True)
        self.assertEqual(service.windows_open_inside(d, read=REAL_SECURITY)[:2],
                         (os.path.join(d, "_internal", "a.dll"), "S-1-5-11"))
