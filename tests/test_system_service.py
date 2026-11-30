# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Linux system service (docs/system-account-design.md section 2, initech, Nov 13): Warden as its own system account,
data in /var/lib, homes hidden from it, never started from a folder the user can change."""
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from gw import service


class SystemUnitTest(unittest.TestCase):
    PROG = "/opt/gorilla-warden/current/gorilla-warden"

    def unit(self, *a, **k) -> dict:
        text = service.systemd_system_unit(*a, **k)
        lines = [l for l in text.splitlines() if l and not l.startswith(("#", "["))]
        out = {}
        for l in lines:
            k, _, v = l.partition("=")
            out.setdefault(k, v)
        return out

    def test_runs_as_its_own_account_with_private_data(self):
        u = self.unit([self.PROG])
        self.assertEqual((u["User"], u["Group"]), ("gorilla-warden", "gorilla-warden"))
        self.assertEqual(u["UMask"], "0077")
        self.assertEqual(u["StateDirectoryMode"], "0700")
        self.assertEqual(u["StateDirectory"].split(), ["gorilla-warden", "gorilla-warden/data", "gorilla-warden/keys"])
        self.assertEqual(u["ExecStart"], f"{self.PROG} --no-browser --data-dir /var/lib/gorilla-warden/data")
        self.assertEqual(u["WantedBy"], "multi-user.target")      # at boot, nobody logged in
        self.assertEqual((u["Restart"], u["StartLimitIntervalSec"]), ("always", "0"))

    def test_hardening(self):
        u = self.unit([self.PROG])
        for k, v in {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
                     "PrivateTmp": "yes", "CapabilityBoundingSet": "", "RestrictSUIDSGID": "yes"}.items():
            self.assertEqual(u[k], v, k)
        self.assertNotIn("MemoryDenyWriteExecute", u)
        self.assertIn("AF_INET6", u["RestrictAddressFamilies"])
        # not the per-user update guard: root's (Update now cut off), run as root, never failing the start
        self.assertEqual(u["ExecStartPre"], f"-+/bin/sh -c '{service.SYS_GUARD}' /var/lib/gorilla-warden-update "
                                            "/opt/gorilla-warden")
        self.assertNotIn("update resume", u["ExecStartPre"])

    def test_never_from_a_folder_the_user_can_change(self):
        for prog, cwd in (("/home/user/.local/lib/gorilla-warden/gorilla-warden", None),
                          ("/root/gw/gorilla-warden", None), ("/tmp/x/gorilla-warden", None),
                          ("/usr/bin/python3", "/home/user/gorilla-warden-engine")):
            with self.assertRaises(service.ServiceError) as e:
                service.systemd_system_unit([prog, "-m", "gw.app"], cwd=cwd)
            self.assertIn("/opt/gorilla-warden", str(e.exception))
        service.systemd_system_unit(["/usr/bin/python3", "-m", "gw.app"], cwd="/opt/gorilla-warden/src")

    def test_unit_injection_refused(self):
        with self.assertRaises(service.ServiceError):
            service.systemd_system_unit([self.PROG, "x\nExecStartPost=/bin/sh"])
        with self.assertRaises(service.ServiceError):
            service.systemd_system_unit(['/opt/a"b/gorilla-warden'])
        u = service.systemd_system_unit([self.PROG], cwd="/opt/50%")
        self.assertIn("WorkingDirectory=/opt/50%%\n", u)


class Rec(service.Runner):
    def __init__(self, has_user=False):
        self.calls, self.has_user = [], has_user

    def run(self, args, check=True):
        self.calls.append(args)
        rc = 0 if (args[0] != "getent" or self.has_user) else 2
        return subprocess.CompletedProcess(args, rc, "", "")


@unittest.skipIf(os.name == "nt", "Linux system service")
class InstallSystemTest(unittest.TestCase):
    PROG = "/opt/gorilla-warden/current/gorilla-warden"

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.owned = []
        self.acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)

    def install(self, runner, euid=0):
        return service.install_system_linux([self.PROG], runner=runner, root=self.root,
                                            chown=lambda p, u, g: self.owned.append((p[len(self.root):], u, g)),
                                            account=lambda n: self.acct, euid=lambda: euid)

    def test_needs_administrator_approval(self):
        r = Rec()
        with self.assertRaises(service.ServiceError) as e:
            self.install(r, euid=1000)
        self.assertIn("sudo gorilla-warden service install --system", str(e.exception))
        self.assertEqual(r.calls, [])
        self.assertEqual(os.listdir(self.root), [])       # nothing made

    def test_fresh_install(self):
        r = Rec()
        msg = self.install(r)
        self.assertEqual(r.calls[0], ["getent", "passwd", "gorilla-warden"])
        self.assertEqual(r.calls[1][:2], ["useradd", "--system"])
        self.assertIn("/var/lib/gorilla-warden", r.calls[1])
        self.assertEqual(r.calls[2:], [["systemctl", "daemon-reload"], ["systemctl", "enable", "gorilla-warden.service"],
                                       ["systemctl", "restart", "gorilla-warden.service"]])
        for d in ("/var/lib/gorilla-warden", "/var/lib/gorilla-warden/data", "/var/lib/gorilla-warden/keys"):
            self.assertEqual(os.stat(self.root + d).st_mode & 0o777, 0o700, d)
            self.assertIn((d, 990, 991), self.owned)
        toml = "/var/lib/gorilla-warden/data/gorilla-warden.toml"
        self.assertIn((toml, 990, 991), self.owned)
        self.assertEqual(os.stat(self.root + toml).st_mode & 0o777, 0o600)
        with open(self.root + toml, encoding="utf-8") as f:
            text = f.read()
        self.assertIn('key_path = "/var/lib/gorilla-warden/keys/master.key"', text)
        self.assertIn('db = "/var/lib/gorilla-warden/data/gorilla-warden.db"', text)
        unit = self.root + "/etc/systemd/system/gorilla-warden.service"
        self.assertEqual(os.stat(unit).st_mode & 0o777, 0o644)
        with open(unit, encoding="utf-8") as f:
            self.assertIn("User=gorilla-warden\n", f.read())
        self.assertIn("own account (gorilla-warden)", msg)
        # every user's tray icon at login: `<program> tray`, no data folder (it can't open the service's)
        tray = self.root + "/etc/xdg/autostart/gorilla-warden-tray.desktop"
        self.assertEqual(os.stat(tray).st_mode & 0o777, 0o644)
        with open(tray, encoding="utf-8") as f:
            self.assertIn(f"\nExec={self.PROG} tray\n", f.read())

    def test_reinstall_keeps_account_and_settings(self):
        self.install(Rec())
        toml = self.root + "/var/lib/gorilla-warden/data/gorilla-warden.toml"
        with open(toml, "a", encoding="utf-8") as f:
            f.write("# mine\n")
        r = Rec(has_user=True)
        self.install(r)
        self.assertFalse(any(c[0] == "useradd" for c in r.calls))
        with open(toml, encoding="utf-8") as f:
            self.assertTrue(f.read().endswith("# mine\n"))

    def test_program_in_a_home_refused_before_anything(self):
        r = Rec()
        with self.assertRaises(service.ServiceError):
            service.install_system_linux(["/home/user/.local/lib/gorilla-warden/gorilla-warden"], runner=r,
                                         root=self.root, chown=lambda *a: None, account=lambda n: self.acct,
                                         euid=lambda: 0)
        self.assertEqual(r.calls, [])
        self.assertEqual(os.listdir(self.root), [])


@unittest.skipIf(os.name == "nt", "Linux system service")
class CommandTest(unittest.TestCase):
    def test_link_to_the_program_and_removed_on_uninstall(self):
        root = tempfile.mkdtemp()
        acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)
        msg = service.install_system_linux(["/opt/gorilla-warden/current/gorilla-warden"], runner=Rec(), root=root,
                                           chown=lambda *a: None, account=lambda n: acct, euid=lambda: 0)
        self.assertIn("Command: /usr/local/bin/gorilla-warden.", msg)
        self.assertEqual(os.readlink(root + service.SYS_COMMAND), "/opt/gorilla-warden/current/gorilla-warden")
        service.uninstall_system_linux(Rec(), root=root, euid=lambda: 0)
        self.assertFalse(os.path.lexists(root + service.SYS_COMMAND))

    def test_an_install_or_uninstall_by_hand_forgets_an_unfinished_update_now(self):
        # root's guard must not redo or undo that switch over this install, maybe months later (review Nov 18)
        root = tempfile.mkdtemp()
        acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)
        mark = root + service.SYS_UPDATE_STATE + "/update-switch"
        for step in ("install", "uninstall"):
            os.makedirs(os.path.dirname(mark), exist_ok=True)
            with open(mark, "w", encoding="utf-8") as f:
                f.write('/opt/gorilla-warden/versions/0.6.4/gorilla-warden\n{"to": "0.6.5"}\n')
            if step == "install":
                service.install_system_linux(["/opt/gorilla-warden/current/gorilla-warden"], runner=Rec(),
                                             root=root, chown=lambda *a: None, account=lambda n: acct,
                                             euid=lambda: 0)
            else:
                service.uninstall_system_linux(Rec(), root=root, euid=lambda: 0)
            self.assertFalse(os.path.exists(mark), step)

    def test_script_when_run_from_source(self):
        root = tempfile.mkdtemp()
        service.system_command(["/opt/gw/.venv/bin/python", "-m", "gw.app"], "/opt/gw", root)
        with open(root + service.SYS_COMMAND, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("cd /opt/gw && exec /opt/gw/.venv/bin/python -m gw.app \"$@\"", text)
        self.assertTrue(os.access(root + service.SYS_COMMAND, os.X_OK))
        service.system_command(["/opt/gw2/gorilla-warden"], None, root)       # ours: replaced
        self.assertEqual(os.readlink(root + service.SYS_COMMAND), "/opt/gw2/gorilla-warden")

    def test_someone_elses_command_is_left_alone(self):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.dirname(root + service.SYS_COMMAND))
        with open(root + service.SYS_COMMAND, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho mine\n")
        note = service.system_command(["/opt/gorilla-warden/current/gorilla-warden"], None, root)
        self.assertIn("isn't Gorilla Warden's", note)
        with open(root + service.SYS_COMMAND, encoding="utf-8") as f:
            self.assertIn("echo mine", f.read())
        os.remove(root + service.SYS_COMMAND)
        os.symlink("/usr/bin/other-tool", root + service.SYS_COMMAND)
        self.assertIn("isn't Gorilla Warden's", service.system_command(["/opt/x/gorilla-warden"], None, root))


@unittest.skipIf(os.name == "nt", "Linux system service")
class UninstallSystemTest(unittest.TestCase):
    def test_uninstall(self):
        root = tempfile.mkdtemp()
        acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)
        service.install_system_linux(["/opt/gorilla-warden/current/gorilla-warden"], runner=Rec(), root=root,
                                     chown=lambda *a: None, account=lambda n: acct, euid=lambda: 0)
        with self.assertRaises(service.ServiceError) as e:
            service.uninstall_system_linux(Rec(), root=root, euid=lambda: 1000)
        self.assertIn("sudo", str(e.exception))
        self.assertTrue(os.path.exists(root + service.SYS_UNIT))
        r = Rec()
        msg = service.uninstall_system_linux(r, root=root, euid=lambda: 0)
        self.assertEqual(r.calls, [["systemctl", "disable", "--now", "gorilla-warden.service"],
                                   ["systemctl", "daemon-reload"]])
        self.assertFalse(os.path.exists(root + service.SYS_UNIT))
        self.assertFalse(os.path.exists(root + service.SYS_TRAY))
        self.assertTrue(os.path.exists(root + service.SYS_DATA + "/gorilla-warden.toml"))     # data kept
        self.assertIn("Its data stays", msg)
        self.assertIn("no Gorilla Warden system service", service.uninstall_system_linux(Rec(), root=root,
                                                                                         euid=lambda: 0))

    def test_uninstall_disconnects_each_users_tray_connections(self):
        # left as they were, those programs kept sending to the stopped service: every agent broken
        root = tempfile.mkdtemp()
        acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)
        prog = "/opt/gorilla-warden/gorilla-warden"
        service.install_system_linux([prog], runner=Rec(), root=root, chown=lambda *a: None,
                                     account=lambda n: acct, euid=lambda: 0)
        homes = {u: os.path.join(root, "home", u) for u in ("initech", "casey", "nobody")}
        for u in ("initech", "casey"):
            os.makedirs(os.path.join(homes[u], ".local", "share", "gorilla-warden"))
            with open(os.path.join(homes[u], ".local", "share", "gorilla-warden", "connected.json"), "w") as f:
                f.write('{"agents": {}}')
        os.makedirs(homes["nobody"])

        class Fails(Rec):       # casey's undo fails: said, and the uninstall still finishes
            def run(self, args, check=True):
                self.calls.append(args)
                return subprocess.CompletedProcess(args, 1 if args[:3] == ["runuser", "-u", "casey"] else 0, "", "")
        r = Fails()
        msg = service.uninstall_system_linux(r, root=root, euid=lambda: 0, cmd=[prog], cwd=None,
                                             users=[(u, h) for u, h in homes.items()] + [("gorilla-warden", root)])
        self.assertEqual(r.calls[0], ["systemctl", "disable", "--now", "gorilla-warden.service"])   # stopped first
        self.assertEqual([c for c in r.calls if c[0] == "runuser"],
                         [["runuser", "-u", u, "--", "env", "-i", f"HOME={homes[u]}", f"USER={u}", f"LOGNAME={u}",
                           "PATH=/usr/bin:/bin", prog, "connect", "disconnect", "--all"] for u in ("initech", "casey")])
        self.assertIn("initech: programs sent straight to their providers again.", msg)
        self.assertIn("casey: couldn't undo every connection", msg)
        self.assertFalse(os.path.exists(root + service.SYS_UNIT))

    def test_a_failed_stop_disconnects_nothing(self):
        class NoStop(Rec):
            def run(self, args, check=True):
                self.calls.append(args)
                return subprocess.CompletedProcess(args, 1 if args[0] == "systemctl" else 0, "", "busy")
        root = tempfile.mkdtemp()
        service.install_system_linux(["/opt/gorilla-warden/gorilla-warden"], runner=Rec(), root=root,
                                     chown=lambda *a: None, account=lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1),
                                     euid=lambda: 0)
        home = os.path.join(root, "home", "initech")
        os.makedirs(os.path.join(home, ".local", "share", "gorilla-warden"))
        open(os.path.join(home, ".local", "share", "gorilla-warden", "connected.json"), "w").close()
        r = NoStop()
        with self.assertRaises(service.ServiceError):
            service.uninstall_system_linux(r, root=root, euid=lambda: 0, cmd=["/x"], users=[("initech", home)])
        self.assertFalse(any(c[0] == "runuser" for c in r.calls))

    def installed(self):
        root = tempfile.mkdtemp()
        service.install_system_linux(["/opt/gorilla-warden/gorilla-warden"], runner=Rec(), root=root,
                                     chown=lambda *a: None, account=lambda n: types.SimpleNamespace(pw_uid=1, pw_gid=1),
                                     euid=lambda: 0)
        with open(root + service.SYS_KEYS + "/master.key", "w") as f:
            f.write("k")
        return root

    def test_purge_deletes_its_folder_and_account(self):
        root = self.installed()
        outside = os.path.join(root, "elsewhere")
        os.makedirs(outside)
        open(os.path.join(outside, "keep"), "w").close()
        os.symlink(outside, root + service.SYS_DATA + "/a-link")      # removed as a link, never followed
        r = Rec()
        msg = service.uninstall_system_linux(r, root=root, euid=lambda: 0, purge=True)
        self.assertFalse(os.path.exists(root + service.SYS_STATE))
        self.assertTrue(os.path.exists(os.path.join(outside, "keep")))
        self.assertFalse(os.path.exists(root + service.SYS_UNIT))
        self.assertEqual(r.calls[-1], ["userdel", "gorilla-warden"])
        self.assertIn("Deleted /var/lib/gorilla-warden", msg)
        self.assertIn("and the gorilla-warden account.", msg)

    def test_purge_after_a_plain_uninstall_and_refusals(self):
        root = self.installed()
        service.uninstall_system_linux(Rec(), root=root, euid=lambda: 0)
        self.assertTrue(os.path.exists(root + service.SYS_KEYS + "/master.key"))     # kept without --purge
        with self.assertRaises(service.ServiceError):
            service.uninstall_system_linux(Rec(), root=root, euid=lambda: 1000, purge=True)
        self.assertTrue(os.path.exists(root + service.SYS_KEYS + "/master.key"))
        msg = service.uninstall_system_linux(Rec(), root=root, euid=lambda: 0, purge=True)
        self.assertFalse(os.path.exists(root + service.SYS_STATE))
        self.assertIn("Deleted", msg)
        # the folder a link: nothing removed
        root2 = tempfile.mkdtemp()
        os.makedirs(root2 + "/var/lib")
        target = os.path.join(root2, "real")
        os.makedirs(target)
        os.symlink(target, root2 + service.SYS_STATE)
        with self.assertRaises(service.ServiceError):
            service.uninstall_system_linux(Rec(), root=root2, euid=lambda: 0, purge=True)
        self.assertTrue(os.path.isdir(target))

    def test_cli_purge_asks_first(self):
        from unittest import mock
        with mock.patch.object(service, "platform", lambda: "linux"), \
                mock.patch.object(service.os, "geteuid", lambda: 0), \
                mock.patch.object(service, "uninstall_system_linux") as un, \
                mock.patch("builtins.input", lambda prompt: "no"), mock.patch("sys.stdout"):
            self.assertEqual(service.main(["uninstall", "--system", "--purge"]), 2)
            un.assert_not_called()
        with mock.patch.object(service, "platform", lambda: "linux"), \
                mock.patch.object(service.os, "geteuid", lambda: 0), \
                mock.patch.object(service, "uninstall_system_linux", return_value="done") as un, \
                mock.patch("builtins.input", lambda prompt: "DELETE"), mock.patch("sys.stdout"):
            self.assertEqual(service.main(["uninstall", "--system", "--purge"]), 0)
            self.assertTrue(un.call_args.kwargs["purge"])
        with mock.patch.object(service, "platform", lambda: "linux"), mock.patch("sys.stderr"):
            self.assertEqual(service.main(["install", "--system", "--purge"]), 1)


@unittest.skipIf(os.name == "nt", "Windows publishes to HKLM")
class AddressesTest(unittest.TestCase):
    """The system service's addresses for every user's tray (its data folder is closed to them)."""

    def test_publish_and_read(self):
        d = tempfile.mkdtemp()
        self.assertIsNone(service.published_addresses(d))
        old = os.umask(0o077)               # the service's
        try:
            service.publish_addresses("http://127.0.0.1:8790", "http://127.0.0.1:8780", run_dir=d)
        finally:
            os.umask(old)
        self.assertEqual(service.published_addresses(d), ("http://127.0.0.1:8790", "http://127.0.0.1:8780"))
        self.assertEqual(os.stat(os.path.join(d, "addresses.json")).st_mode & 0o777, 0o644)
        self.assertEqual(os.listdir(d), ["addresses.json"])                 # no temp file left

    def test_no_run_folder_is_a_per_user_install(self):
        d = os.path.join(tempfile.mkdtemp(), "missing")
        service.publish_addresses("http://127.0.0.1:1", "http://127.0.0.1:2", run_dir=d)
        self.assertFalse(os.path.exists(d))

    def test_bad_file_is_ignored(self):
        d = tempfile.mkdtemp()
        for text in ("not json", "[1]", '{"proxy": "file:///etc/passwd", "dashboard": "http://x"}'):
            with open(os.path.join(d, "addresses.json"), "w", encoding="utf-8") as f:
                f.write(text)
            self.assertIsNone(service.published_addresses(d), text)

    def test_tray_reads_them_when_the_folder_is_closed(self):
        from gw import tray
        d = tempfile.mkdtemp()
        os.chmod(d, 0)
        self.addCleanup(os.chmod, d, 0o700)
        if os.access(d, os.R_OK):
            self.skipTest("root reads any folder")
        got = tray.urls(os.path.join(d, "data"), published=lambda: ("http://127.0.0.1:18790", "http://127.0.0.1:18780"))
        self.assertEqual(got, ("http://127.0.0.1:18790", "http://127.0.0.1:18780"))


class MacDaemonTest(unittest.TestCase):
    PROG = "/usr/local/lib/gorilla-warden/gorilla-warden"

    def test_daemon_plist(self):
        import plistlib
        d = plistlib.loads(service.launchd_daemon_plist([self.PROG]).encode())
        self.assertEqual((d["UserName"], d["GroupName"]), ("_gorillawarden", "_gorillawarden"))
        self.assertEqual(d["Umask"], 0o077)
        self.assertIs(d["KeepAlive"], True)
        self.assertIs(d["RunAtLoad"], True)
        self.assertEqual(d["ProgramArguments"], [self.PROG, "--no-browser", "--data-dir",
                                                 "/Library/Application Support/GorillaWarden System/data"])
        self.assertTrue(d["StandardOutPath"].startswith("/Library/Application Support/GorillaWarden System/"))
        self.assertEqual(d["Label"], service.MAC_LABEL)

    def test_never_from_a_folder_the_user_can_change(self):
        for prog in ("/Users/you/gw/gorilla-warden", "/tmp/gorilla-warden", "/private/tmp/x/gorilla-warden",
                     "/var/folders/xy/gorilla-warden"):
            with self.assertRaises(service.ServiceError):
                service.launchd_daemon_plist([prog])
        with self.assertRaises(service.ServiceError):
            service.launchd_daemon_plist(["/usr/bin/python3", "-m", "gw.app"], cwd="/Users/you/src")

    def test_account_commands(self):
        cmds = service.mac_account_commands({0, 1, 400, 399}, {398})
        ids = {c[-1] for c in cmds if len(c) == 6 and c[4] in ("UniqueID", "PrimaryGroupID")}
        self.assertEqual(ids, {"397"})                      # free as both a user and a group id
        self.assertIn(["dscl", ".", "-create", "/Users/_gorillawarden", "IsHidden", "1"], cmds)
        self.assertIn(["dscl", ".", "-create", "/Users/_gorillawarden", "UserShell", "/usr/bin/false"], cmds)
        with self.assertRaises(service.ServiceError):
            service.mac_account_commands(set(range(200, 401)), set())



class MacRec(service.Runner):
    """dscl/launchctl stand-ins: the account exists or not; ids in use; launchctl answers rc."""
    def __init__(self, has_user=False, bootout_rc=0, lingers=0):
        self.calls, self.has_user, self.bootout_rc = [], has_user, bootout_rc
        self.lingers, self.loaded, self.slept = lingers, True, 0     # lingers: prints that still find it after bootout

    def sleep(self, secs):
        self.slept += 1

    def run(self, args, check=True):
        self.calls.append(args)
        rc, out = 0, ""
        if args[:3] == ["dscl", ".", "-read"]:
            rc = 0 if self.has_user else 56
        elif args[:3] == ["dscl", ".", "-list"]:
            out = "root 0\ninitech 501\n_www 70\n_x 400\n"
        elif args[:2] == ["launchctl", "bootout"]:
            rc = self.bootout_rc
            self.loaded = rc != 0 and rc not in (3, 113)
        elif args[:2] == ["launchctl", "print"]:
            if self.lingers > 0:            # still being torn down
                self.lingers -= 1
            else:
                rc = 0 if self.loaded else 113
        elif args[:2] == ["launchctl", "bootstrap"]:
            self.loaded = True
        return subprocess.CompletedProcess(args, rc, out, "")


@unittest.skipIf(os.name == "nt", "macOS system service (pure parts, run on every POSIX)")
class MacInstallTest(unittest.TestCase):
    PROG = "/Applications/Gorilla Warden.app/Contents/MacOS/gorilla-warden"

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.owned = []
        self.acct = types.SimpleNamespace(pw_uid=399, pw_gid=399)

    def install(self, r, euid=0):
        return service.install_system_mac([self.PROG], runner=r, root=self.root, euid=lambda: euid,
                                          chown=lambda p, u, g: self.owned.append((p[len(self.root):], u, g)),
                                          account=lambda n: self.acct)

    def test_needs_administrator_approval(self):
        r = MacRec()
        with self.assertRaises(service.ServiceError):
            self.install(r, euid=501)
        self.assertEqual((r.calls, os.listdir(self.root)), ([], []))

    def test_fresh_install(self):
        import plistlib
        r = MacRec(bootout_rc=113)      # nothing loaded yet: no wait for it to go
        msg = self.install(r)
        made = [c for c in r.calls if c[:3] == ["dscl", ".", "-create"]]
        self.assertIn(["dscl", ".", "-create", "/Users/_gorillawarden", "UniqueID", "399"], made)  # 400 taken
        self.assertEqual(r.calls[-3:], [["launchctl", "bootout", f"system/{service.MAC_LABEL}"],
                                        ["launchctl", "enable", f"system/{service.MAC_LABEL}"],
                                        ["launchctl", "bootstrap", "system", service.MAC_SYS_PLIST]])
        for d in (service.MAC_SYS_STATE, service.MAC_SYS_DATA, service.MAC_SYS_KEYS):
            self.assertEqual(os.stat(self.root + d).st_mode & 0o777, 0o700, d)
            self.assertIn((d, 399, 399), self.owned)
        self.assertEqual(os.stat(self.root + service.MAC_SYS_PUBLIC).st_mode & 0o777, 0o755)
        with open(self.root + service.MAC_SYS_DATA + "/gorilla-warden.toml", encoding="utf-8") as f:
            text = f.read()
        self.assertIn('key_path = "/Library/Application Support/GorillaWarden System/keys/master.key"', text)
        self.assertEqual(os.stat(self.root + service.MAC_SYS_DATA + "/gorilla-warden.toml").st_mode & 0o777, 0o600)
        with open(self.root + service.MAC_SYS_PLIST, "rb") as f:
            self.assertEqual(plistlib.load(f)["UserName"], "_gorillawarden")
        self.assertIn((service.MAC_SYS_PLIST, 0, 0), self.owned)                   # launchd wants root's
        with open(self.root + service.MAC_SYS_TRAY, "rb") as f:
            t = plistlib.load(f)
        self.assertEqual(t["ProgramArguments"], [self.PROG, "tray"])               # every user, own folder
        self.assertNotIn("StandardOutPath", t)
        self.assertIn("_gorillawarden", msg)
        r2 = MacRec(has_user=True)                     # again: the account stays, the settings too
        self.install(r2)
        self.assertFalse(any(c[:3] == ["dscl", ".", "-create"] for c in r2.calls))

    def test_uninstall_and_purge(self):
        self.install(MacRec())
        with self.assertRaises(service.ServiceError):
            service.uninstall_system_mac(MacRec(), root=self.root, euid=lambda: 501)
        with self.assertRaises(service.ServiceError):           # couldn't stop: nothing removed
            service.uninstall_system_mac(MacRec(bootout_rc=5), root=self.root, euid=lambda: 0, users=[])
        self.assertTrue(os.path.exists(self.root + service.MAC_SYS_PLIST))
        msg = service.uninstall_system_mac(MacRec(bootout_rc=3), root=self.root, euid=lambda: 0, users=[])   # 3: not loaded
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_PLIST))
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_TRAY))
        self.assertTrue(os.path.exists(self.root + service.MAC_SYS_DATA + "/gorilla-warden.toml"))
        self.assertIn("Its data stays", msg)
        r = MacRec()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=[], purge=True)
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_STATE))
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_PUBLIC))
        self.assertEqual(r.calls[-2:], [["dscl", ".", "-delete", "/Users/_gorillawarden"],
                                        ["dscl", ".", "-delete", "/Groups/_gorillawarden"]])
        self.assertIn("and the _gorillawarden account.", msg)

    def test_uninstall_waits_until_launchd_has_let_go(self):
        """Release run #12 (Nov 18): "FAIL daemon removed": bootout returned while the daemon was still loaded."""
        self.install(MacRec())
        r = MacRec(lingers=4)
        service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=[])
        prints = [c for c in r.calls if c[:2] == ["launchctl", "print"]]
        self.assertEqual(len(prints), 5)                     # asked until it was gone
        self.assertEqual(r.slept, 4)
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_PLIST))
        self.install(MacRec())
        stuck = MacRec(lingers=10 ** 6)
        with self.assertRaisesRegex(service.ServiceError, "Couldn't stop the service, so nothing was removed"):
            service.uninstall_system_mac(stuck, root=self.root, euid=lambda: 0, users=[])
        self.assertTrue(os.path.exists(self.root + service.MAC_SYS_PLIST))      # never removed under a live daemon

    def test_reinstall_starts_the_new_daemon_only_once_the_old_is_gone(self):
        self.install(MacRec())
        r = MacRec(lingers=3)
        self.install(r)
        names = [c[:2] for c in r.calls if c[0] == "launchctl"]
        self.assertEqual(names, [["launchctl", "bootout"]] + [["launchctl", "print"]] * 4 +
                         [["launchctl", "enable"], ["launchctl", "bootstrap"]])

    def test_uninstall_unloads_each_users_menu_bar_item_and_undoes_their_connections(self):
        """Pre-review of Mac round 2 (Nov 19): removing the tray's plist left it running in the signed-in user's
        session until logout, and the Mac uninstall never sent connected programs straight to their providers
        again (Linux's does): ~/.zshenv kept pointing at the removed proxy."""
        homes = {n: tempfile.mkdtemp() for n in ("initech", "amy")}
        for h in homes.values():
            self.addCleanup(shutil.rmtree, h, True)
        state = os.path.join(homes["initech"], "Library", "Application Support", "GorillaWarden")
        os.makedirs(state)
        with open(os.path.join(state, "connected.json"), "w", encoding="utf-8") as f:
            f.write('{"agents": {}}')
        users = [("initech", homes["initech"], 501), ("amy", homes["amy"], 502)]
        self.install(MacRec())
        r = MacRec()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=users,
                                           cmd=["/Applications/gw/gorilla-warden"], cwd=None)
        boots = [c for c in r.calls if c[:2] == ["launchctl", "bootout"]]
        self.assertEqual(boots, [["launchctl", "bootout", f"system/{service.MAC_LABEL}"],
                                 ["launchctl", "bootout", f"gui/501/{service.MAC_TRAY_LABEL}"],
                                 ["launchctl", "bootout", f"gui/502/{service.MAC_TRAY_LABEL}"]])
        runs = [c for c in r.calls if c[0] == "/usr/bin/sudo"]
        self.assertEqual(runs, [["/usr/bin/sudo", "-u", "initech", "/usr/bin/env", "-i", f"HOME={homes['initech']}",
                                 "USER=initech", "LOGNAME=initech", "PATH=/usr/bin:/bin", "/Applications/gw/gorilla-warden",
                                 "connect", "disconnect", "--all"]])         # amy connected nothing
        # the tray stopped before its list is undone
        self.assertLess(r.calls.index(boots[-1]), r.calls.index(runs[0]))
        self.assertIn("initech: programs sent straight to their providers again.", msg)
        self.assertIn("Its data stays", msg)

    def test_uninstall_says_when_a_users_connections_couldnt_be_undone(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        state = os.path.join(home, "Library", "Application Support", "GorillaWarden")
        os.makedirs(state)
        open(os.path.join(state, "connected.json"), "w").close()

        class Fails(MacRec):
            def run(self, args, check=True):
                cp = super().run(args, check)
                return subprocess.CompletedProcess(args, 1, "", "") if args[0] == "/usr/bin/sudo" else cp
        self.install(MacRec())
        r = Fails()
        msg = service.uninstall_system_mac(r, root=self.root, euid=lambda: 0, users=[("initech", home, 501)],
                                           cmd=["python3", "-m", "gw"], cwd="/src", purge=True)
        run = next(c for c in r.calls if c[0] == "/usr/bin/sudo")
        self.assertEqual(run[9:], ["/bin/sh", "-c", 'cd "$0" && exec "$@"', "/src", "python3", "-m", "gw",
                                   "connect", "disconnect", "--all"])     # a source run's folder: macOS env has no -C
        self.assertIn("initech: couldn't undo every connection; as initech, run: gorilla-warden connect disconnect --all", msg)
        self.assertIn("Deleted", msg)

    def test_cli_moves_a_per_user_install_into_the_mac_daemon(self):
        from unittest import mock
        home = tempfile.mkdtemp()
        with mock.patch.object(service, "platform", lambda: "macos"), \
                mock.patch.object(service.os, "geteuid", lambda: 0), \
                mock.patch("gw.admin.sudo_home", lambda: home), mock.patch.dict(os.environ, {"SUDO_USER": "initech"}), \
                mock.patch.object(service, "install_system_mac", return_value="ok") as inst, \
                mock.patch("gw.sysmove.move_user_install", return_value="moved") as mv, mock.patch("sys.stdout"):
            self.assertEqual(service.main(["install", "--system", "--no-check"]), 0)
            before = inst.call_args.kwargs["before_start"]
            self.assertEqual(before(self.acct), "moved")          # the move runs inside the install, for initech
        self.assertEqual(mv.call_args.args, ("initech", home))
        self.assertEqual(mv.call_args.kwargs["plat"], "macos")
        self.assertIs(mv.call_args.kwargs["account"]("_gorillawarden"), self.acct)

    def test_system_settings_keep_the_key_in_a_file(self):
        # a Mac's "auto" is the keychain, which the hidden account doesn't have
        from gw import config
        p = os.path.join(self.root, "s.toml")
        with open(p, "w", encoding="utf-8") as f:
            f.write(service.system_config(service.MAC_SYS_DATA, service.MAC_SYS_KEYS))
        cfg = config.load(p)
        self.assertEqual((cfg.key_store, cfg.key_path), ("file", service.MAC_SYS_KEYS + "/master.key"))


@unittest.skipIf(os.name == "nt", "POSIX paths and owners (Linux and macOS system services)")
class ProgramOwnerTest(unittest.TestCase):
    """The system service runs as its own account; a program (or a folder on the way to it) the user can change
    would let an agent running as the user run its own code as that account (Homebrew's /usr/local/lib on a Mac)."""

    def fs(self, entries):
        """lstat/walk stand-ins over {path: (uid, gid, mode)}; anything else: not there."""
        import stat as st_mod

        def lstat(p):
            if p not in entries:
                raise FileNotFoundError(p)
            uid, gid, mode = entries[p]
            return types.SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)

        def walk(top):
            kids = sorted(p for p in entries if os.path.dirname(p) == top)
            yield top, [os.path.basename(k) for k in kids if st_mod.S_ISDIR(entries[k][2])], \
                [os.path.basename(k) for k in kids if not st_mod.S_ISDIR(entries[k][2])]
            for k in kids:
                if st_mod.S_ISDIR(entries[k][2]):
                    yield from walk(k)
        return lstat, walk

    D, F = 0o040755, 0o100755

    def tree(self, **over):
        e = {"/": (0, 0, self.D), "/usr": (0, 0, self.D), "/usr/local": (0, 0, self.D),
             "/usr/local/lib": (0, 0, self.D), "/usr/local/lib/gorilla-warden": (0, 0, self.D),
             "/usr/local/lib/gorilla-warden/gorilla-warden": (0, 0, self.F),
             "/usr/local/lib/gorilla-warden/_internal": (0, 0, self.D),
             "/usr/local/lib/gorilla-warden/_internal/base_library.zip": (0, 0, 0o100644)}
        e.update(over)
        return e

    def problem(self, entries, cmd=("/usr/local/lib/gorilla-warden/gorilla-warden",), cwd=None):
        lstat, walk = self.fs(entries)
        with mock.patch.object(service.os.path, "realpath", lambda p: p):
            return service.program_problem(list(cmd), cwd, lstat=lstat, walk=walk)

    def test_roots_own_program_passes(self):
        self.assertIsNone(self.problem(self.tree()))
        self.assertIsNone(self.problem(self.tree(**{"/usr/local": (0, 0, 0o041775)})))  # wheel-writable: root's

    def test_homebrews_folder_is_refused(self):
        p = self.problem(self.tree(**{"/usr/local/lib": (501, 80, self.D)}))
        self.assertIn("/usr/local/lib can be changed", p)

    def test_admin_writable_folder_is_refused(self):
        # /Applications: root:admin 775, so any administrator account (most Mac users) can rename what's in it
        e = self.tree(**{"/Applications": (0, 80, 0o040775), "/Applications/GW.app": (0, 0, self.D)})
        self.assertIn("/Applications can be changed", self.problem(e, cmd=("/Applications/GW.app",)))

    def test_a_file_inside_the_app_folder_is_refused(self):
        p = self.problem(self.tree(**{"/usr/local/lib/gorilla-warden/_internal/base_library.zip": (0, 0, 0o100666)}))
        self.assertIn("base_library.zip can be changed", p)
        p = self.problem(self.tree(**{"/usr/local/lib/gorilla-warden/_internal/x.so": (1000, 1000, 0o100644)}))
        self.assertIn("x.so can be changed", p)

    def test_source_run_checks_its_app_folder(self):
        e = {"/": (0, 0, self.D), "/usr": (0, 0, self.D), "/usr/bin": (0, 0, self.D),
             "/usr/bin/python3": (0, 0, self.F), "/opt": (0, 0, self.D), "/opt/gw": (0, 0, self.D),
             "/opt/gw/gw": (0, 0, self.D), "/opt/gw/gw/app.py": (1000, 1000, 0o100644)}
        self.assertIn("app.py can be changed", self.problem(e, cmd=("/usr/bin/python3", "-m", "gw.app"), cwd="/opt/gw"))
        e["/opt/gw/gw/app.py"] = (0, 0, 0o100644)
        self.assertIsNone(self.problem(e, cmd=("/usr/bin/python3", "-m", "gw.app"), cwd="/opt/gw"))

    def test_missing_parts_rely_on_the_folder_above(self):
        e = self.tree()
        del e["/usr/local/lib/gorilla-warden/_internal/base_library.zip"]
        self.assertIsNone(self.problem(e, cmd=("/usr/local/lib/gorilla-warden/new/gw",)))
        e["/usr/local/lib/gorilla-warden"] = (0, 0, 0o040777)
        self.assertIsNotNone(self.problem(e, cmd=("/usr/local/lib/gorilla-warden/new/gw",)))

    def test_real_install_refuses_before_anything_is_made(self):
        r = MacRec()
        with mock.patch.object(service, "program_problem", lambda c, w: "/usr/local/lib can be changed by x"), \
                self.assertRaises(service.ServiceError) as e:
            service.install_system_mac(["/usr/local/lib/gorilla-warden/gorilla-warden"], runner=r, euid=lambda: 0)
        self.assertIn("Install it with the .pkg", str(e.exception))
        self.assertEqual(r.calls, [])
        with mock.patch.object(service, "program_problem", lambda c, w: "/opt can be changed by x"), \
                self.assertRaises(service.ServiceError) as e:
            service.install_system_linux(["/opt/gorilla-warden/current/gorilla-warden"], runner=r, euid=lambda: 0)
        self.assertEqual(r.calls, [])


@unittest.skipIf(os.name == "nt", "POSIX sessions")
class RunnerTerminalTest(unittest.TestCase):
    def test_commands_get_no_terminal(self):
        # under sudo, runuser / launchctl asuser run a user's program: it must not hold root's terminal (the Nov 14
        # review: it could type into it or read what the admin types next)
        import sys
        r = service.Runner().run([sys.executable, "-c",
                                  "import os; print(os.getsid(0) == os.getpid(), "
                                  "os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev)"])
        self.assertEqual(r.stdout.split(), ["True", "True"])


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.name == "nt", "Linux and macOS service account")
class ServiceAccountGroupsTest(unittest.TestCase):
    """Audit 2, F-002: the service account gets no groups beyond its own; the install checks it after making the
    account, and the service refuses to start if it has any."""
    PROG = "/opt/gorilla-warden/current/gorilla-warden"

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)

    def install(self, runner, groups):
        return service.install_system_linux([self.PROG], runner=runner, root=self.root, chown=lambda p, u, g: None,
                                            account=lambda n: self.acct, euid=lambda: 0, groups=groups)

    def test_useradd_asks_for_no_extra_groups(self):
        r = Rec()
        self.install(r, groups=lambda u, g: [])
        add = r.calls[1]
        self.assertEqual(add[add.index("--groups") + 1], "")

    def test_install_stops_when_the_account_has_other_groups(self):
        r = Rec(has_user=True)        # an account that was already there, put in the docker group
        with self.assertRaises(service.ServiceError) as e:
            self.install(r, groups=lambda u, g: ["docker"])
        self.assertIn("docker", str(e.exception))
        self.assertIn("Advanced: sudo gpasswd -d gorilla-warden <group>", str(e.exception))
        self.assertFalse(any(c[0] == "systemctl" for c in r.calls))       # nothing started
        self.assertEqual(os.listdir(self.root), [])                        # nothing made

    def g(self, name, gid, mem):
        return types.SimpleNamespace(gr_name=name, gr_gid=gid, gr_mem=mem)

    @unittest.skipIf(sys.platform == "darwin", "Linux group list")
    def test_extra_groups_reads_the_group_list(self):
        db = lambda: [self.g("gorilla-warden", 991, []), self.g("docker", 998, ["casey", "gorilla-warden"]),
                      self.g("users", 100, ["casey"])]
        self.assertEqual(service.extra_groups("gorilla-warden", 991, group_db=db), ["docker"])
        self.assertEqual(service.extra_groups("gorilla-warden", 991, group_db=lambda: db()[:1]), [])

    def as_user(self, name, gid=991):
        return mock.patch("pwd.getpwuid", return_value=types.SimpleNamespace(pw_name=name, pw_gid=gid))

    @unittest.skipIf(sys.platform == "darwin", "Linux group list")
    def test_the_service_refuses_to_start_with_extra_groups(self):
        db = lambda: [self.g("adm", 4, ["gorilla-warden"])]
        with self.as_user("gorilla-warden"):
            msg = service.service_account_problem(group_db=db, getgroups=lambda: [991, 4])
        self.assertIn("won't run this way", msg)
        self.assertIn("adm", msg)
        with self.as_user("gorilla-warden"):      # the list is clean but the process holds a group anyway
            self.assertIsNotNone(service.service_account_problem(group_db=lambda: [], getgroups=lambda: [991, 27]))
        with self.as_user("gorilla-warden"):
            self.assertIsNone(service.service_account_problem(group_db=lambda: [], getgroups=lambda: [991]))

    def test_a_per_user_install_is_not_checked(self):
        with self.as_user("casey", gid=1000):
            self.assertIsNone(service.service_account_problem(group_db=lambda: [self.g("sudo", 27, ["casey"])],
                                                              getgroups=lambda: [1000, 27]))

    # `dscl . -list /Groups GroupMembership` as a Mac prints it (Mac mini, macOS 27.2.1, Nov 28): group, then members
    MAC_LIST = ("_analyticsusers          _analyticsd _networkd _timed\n"
                "admin                    root initech\n"
                "com.apple.access_ssh     gwtest CC\n"
                "staff                    root\n")

    def mac_run(self, rc, out, err=""):
        r = mock.Mock()
        r.run.return_value = subprocess.CompletedProcess([], rc, out, err)
        return r

    def test_mac_counts_only_groups_that_name_the_account(self):
        with mock.patch.object(service.sys, "platform", "darwin"):
            r = self.mac_run(0, self.MAC_LIST.replace("root initech", "root initech _gorillawarden"))
            self.assertEqual(service.extra_groups("_gorillawarden", 394, r), ["admin"])
            self.assertEqual(r.run.call_args[0][0], ["dscl", ".", "-list", "/Groups", "GroupMembership"])
            self.assertEqual(service.extra_groups("_gorillawarden", 394, self.mac_run(0, self.MAC_LIST)), [])
            # a name inside another one isn't a match
            self.assertEqual(service.extra_groups("_gorilla", 394, self.mac_run(0, self.MAC_LIST.replace(
                "root initech", "root _gorillawarden"))), [])

    def test_mac_fails_closed_when_the_groups_cant_be_read(self):
        """Third review, the reviewer's F-001: a failed or empty dscl answer used to read as "no extra groups"."""
        broken = {"failed, nothing printed": self.mac_run(1, "", "directory unavailable"),
                  "failed, a list printed": self.mac_run(1, self.MAC_LIST),
                  "exit 0, nothing printed": self.mac_run(0, ""),
                  "exit 0, no admin group": self.mac_run(0, "staff                    root\n")}
        gone = mock.Mock()
        gone.run.side_effect = service.ServiceError("dscl isn't available on this computer")
        broken["dscl missing"] = gone
        with mock.patch.object(service.sys, "platform", "darwin"):
            for case, r in broken.items():
                with self.subTest(case):
                    with self.assertRaises(service.GroupCheckError) as cm:
                        service.extra_groups("_gorillawarden", 394, r)
                    self.assertIn("couldn't check which groups its own account (_gorillawarden)", str(cm.exception))
                    self.assertIsInstance(cm.exception, service.ServiceError)   # the Mac install stops on it
                    with self.as_user("_gorillawarden", gid=394):              # and the service doesn't start
                        msg = service.service_account_problem(runner=r)
                    self.assertIsNotNone(msg)
                    self.assertIn("won't run this way", msg)
            with self.as_user("_gorillawarden", gid=394):        # a clean, readable list still starts
                self.assertIsNone(service.service_account_problem(runner=self.mac_run(0, self.MAC_LIST)))
