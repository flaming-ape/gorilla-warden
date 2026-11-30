# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The upgrade move (docs/system-account-design.md section 5, initech, Nov 13): a per-user Linux install moves into the
system service with keys, limits, agents and history kept; any failure puts everything back."""
import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

# the account being moved: a name no real computer has (the Mac mini has a real "initech", whose home the move check
# then compares against; Nov 22). Unknown names are the tests' stand-in users (sysmove.move_user_install).
STAND_IN = "gw-stand-in-user-x7"

from gw import config, service, sysmove
from gw.registry import Registry
from gw.store import Store
from gw.vault import Vault

KEY = "fake-sk-move-0123456789"


class Rec(service.Runner):
    def __init__(self):
        self.calls = []

    def run(self, args, check=True):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")


@unittest.skipIf(os.name == "nt", "Linux system service")
class MoveTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.root = tempfile.mkdtemp()
        self.ddir = os.path.join(self.home, ".local", "share", "gorilla-warden")
        self.kfile = os.path.join(self.home, ".config", "gorilla-warden", "master.key")
        os.makedirs(self.ddir, mode=0o700)
        os.makedirs(os.path.dirname(self.kfile), mode=0o700)
        unit = service.paths("linux", self.home)["unit"]
        os.makedirs(os.path.dirname(unit))
        with open(unit, "w", encoding="utf-8") as f:
            f.write(service.systemd_unit(["/usr/bin/gorilla-warden"], self.ddir))
        self.db = os.path.join(self.ddir, "gorilla-warden.db")
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f'# my settings\n[server]\nport = 8790\ndb = {json.dumps(self.db)}\n'
                    f'key_path = {json.dumps(self.kfile)}\n\n[ui]\nport = 8780\n')
        Store(self.db).close()
        reg = Registry(self.db, Vault(self.kfile))
        cid = reg.add_connection("main", "api", "anthropic", "http://127.0.0.1:9", KEY)
        reg.add_agent("initech", "default", "coder", cid, {"on_limit": "block", "max_usd_per_day": 5})
        for i in range(3):
            reg.db.execute("INSERT INTO requests(ts, tenant, agent, status) VALUES(?, 'initech', 'coder', 200)", (i,))
        reg.close()
        for d in (service.SYS_DATA, service.SYS_KEYS):
            os.makedirs(self.root + d, mode=0o700)
        self.owned = []
        self.acct = types.SimpleNamespace(pw_uid=990, pw_gid=991)

    def move(self, runner):
        return sysmove.move_user_install(STAND_IN, self.home, root=self.root, runner=runner,
                                         chown=lambda p, u, g: self.owned.append(p), account=lambda n: self.acct)

    def test_moves_everything_and_keeps_it_working(self):
        r = Rec()
        msg = self.move(r)
        self.assertIn("1 agents, 1 connections, 3 requests kept", msg)
        self.assertEqual(r.calls, [["systemctl", "--user", "-M", STAND_IN + "@", "stop", "gorilla-warden.service"],
                                   ["systemctl", "--user", "-M", STAND_IN + "@", "disable", "gorilla-warden.service"]])
        self.assertEqual(os.listdir(self.ddir), [])             # moved, not copied: nothing readable left behind
        self.assertFalse(os.path.exists(self.kfile))
        data, keys = self.root + service.SYS_DATA, self.root + service.SYS_KEYS
        self.assertTrue(os.path.isfile(os.path.join(keys, "master.key")))
        cfg = config.load(os.path.join(data, "gorilla-warden.toml"))
        self.assertEqual(cfg.db, service.SYS_DATA + "/gorilla-warden.db")
        self.assertEqual(cfg.key_path, service.SYS_KEYS + "/master.key")
        with open(os.path.join(data, "gorilla-warden.toml"), encoding="utf-8") as f:
            self.assertNotIn("# my settings", f.read())          # rebuilt from the parsed settings (no text edits)
        self.assertEqual((cfg.port, cfg.ui_port), (8790, 8780))  # the rest of the settings unchanged
        # keys, limits, agents and history: the moved key opens the moved API key; the limit is still there
        reg = Registry(os.path.join(data, "gorilla-warden.db"), Vault(os.path.join(keys, "master.key"), create=False))
        self.addCleanup(reg.close)
        self.assertTrue(sysmove.opens_a_key(os.path.join(data, "gorilla-warden.db"), os.path.join(keys, "master.key")))
        self.assertIn("5", json.dumps(reg.db.execute("SELECT * FROM agents").fetchall()))
        self.assertIn(os.path.join(data, "gorilla-warden.db"), self.owned)   # every file handed to the account
        self.assertIn(os.path.join(keys, "master.key"), self.owned)

    def test_any_failure_puts_everything_back(self):
        plain = lambda d: sorted(n for n in os.listdir(d) if not n.endswith(("-wal", "-shm")))
        listing = plain(self.ddir)
        real = sysmove.counts
        calls = []

        def counts(db):
            calls.append(db)
            c = real(db)
            return c if len(calls) == 1 else {**c, "requests": c["requests"] - 1}
        r = Rec()
        with mock.patch.object(sysmove, "counts", counts), self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("counts differ", str(e.exception))
        self.assertIn("Everything was put back", str(e.exception))
        self.assertEqual(plain(self.ddir), listing)
        # the originals were never touched (only copies were made), so nothing is handed back: as root, chowning
        # whatever the user's folder lists followed links the user planted there (the Nov 14 review)
        self.assertEqual(self.owned, [])
        self.assertTrue(os.path.isfile(self.kfile))
        self.assertEqual(plain(self.root + service.SYS_DATA), [])
        self.assertEqual(r.calls[-1], ["systemctl", "--user", "-M", STAND_IN + "@", "enable", "--now", "gorilla-warden.service"])
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), encoding="utf-8") as f:
            self.assertIn(json.dumps(self.db), f.read())          # settings as they were
        self.assertTrue(sysmove.opens_a_key(self.db, self.kfile))

    def user_files(self):
        """Connect's list and a backup of a settings file it changed, the tray's log, and the per-user tray entry."""
        with open(os.path.join(self.ddir, "connected.json"), "w", encoding="utf-8") as f:
            json.dump({"agents": {"codex": {"agent": "codex"}}}, f)
        os.makedirs(os.path.join(self.ddir, "backups", "20261114-0600"))
        with open(os.path.join(self.ddir, "backups", "20261114-0600", "config.toml"), "w", encoding="utf-8") as f:
            f.write("model = 'x'\n")
        with open(os.path.join(self.ddir, "tray.log"), "w", encoding="utf-8") as f:
            f.write("tray started\n")
        tray = service.paths("linux", self.home)["autostart"]
        os.makedirs(os.path.dirname(tray))
        with open(tray, "w", encoding="utf-8") as f:
            f.write(service.tray_autostart(["/usr/bin/gorilla-warden"], self.ddir))
        return tray

    def test_the_users_own_files_stay_with_the_user(self):
        # the user's tray reads Connect's list and backups for Disconnect: the system account must not take them
        tray = self.user_files()
        msg = self.move(Rec())
        self.assertEqual(sorted(os.listdir(self.ddir)), ["backups", "connected.json", "tray.log"])
        data = self.root + service.SYS_DATA
        for n in ("connected.json", "backups", "tray.log"):
            self.assertFalse(os.path.exists(os.path.join(data, n)), n)
        self.assertTrue(os.path.isfile(os.path.join(data, "gorilla-warden.db")))
        self.assertNotIn(os.path.join(self.ddir, "connected.json"), self.owned)     # still the user's
        # the old tray entry (the per-user program) is set aside, so the system-wide one starts at login
        self.assertFalse(os.path.exists(tray))
        self.assertTrue(os.path.isfile(tray + sysmove.SET_ASIDE))
        self.assertIn("list of connected programs", msg)

    def test_failure_puts_the_tray_entry_back(self):
        tray = self.user_files()
        real = sysmove.counts
        calls = []

        def counts(db):
            calls.append(db)
            c = real(db)
            return c if len(calls) == 1 else {**c, "agents": 0}
        with mock.patch.object(sysmove, "counts", counts), self.assertRaises(service.ServiceError):
            self.move(Rec())
        self.assertTrue(os.path.isfile(tray))
        self.assertFalse(os.path.exists(tray + sysmove.SET_ASIDE))
        self.assertTrue(os.path.isfile(os.path.join(self.ddir, "connected.json")))

    def test_wrong_key_is_caught(self):
        with mock.patch.object(sysmove, "opens_any", lambda db, k, empty=False: False), self.assertRaises(service.ServiceError):
            self.move(Rec())
        self.assertTrue(os.path.isfile(self.kfile))
        self.assertTrue(os.path.isfile(self.db))

    def test_refusals_change_nothing(self):
        with open(self.root + service.SYS_DATA + "/gorilla-warden.db", "w") as f:
            f.write("")
        r = Rec()
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("already has a database", str(e.exception))
        os.remove(self.root + service.SYS_DATA + "/gorilla-warden.db")
        os.rename(self.kfile, self.kfile + ".x")
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("isn't there", str(e.exception))
        self.assertEqual(r.calls, [])                             # nothing stopped
        self.assertTrue(os.path.isfile(self.db))

    def test_no_user_install(self):
        self.assertEqual(sysmove.move_user_install("x", tempfile.mkdtemp(), root=self.root, runner=Rec()),
                         "No per-user install to move.")



class Down(Rec):
    """The user is signed out (--from-user): their systemd isn't running, so systemctl --user -M fails."""
    def run(self, args, check=True):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "Failed to connect to bus")


@unittest.skipIf(os.name == "nt", "Linux system service")
class PlantedTest(MoveTest):
    """The Nov 14 review: everything in the user's folders can be planted by an agent running as the user, and the
    move runs as root. Each plant is refused before anything is stopped, or can't reach the system copy."""
    test_moves_everything_and_keeps_it_working = test_any_failure_puts_everything_back = None
    test_the_users_own_files_stay_with_the_user = test_failure_puts_the_tray_entry_back = None
    test_wrong_key_is_caught = test_refusals_change_nothing = test_no_user_install = None

    def victim(self):
        v = os.path.join(self.root, "etc-shadow")
        with open(v, "w", encoding="utf-8") as f:
            f.write("root:$6$hash\n")
        os.chmod(v, 0o640)
        return v

    def refused(self, why):
        r = Rec()
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn(why, str(e.exception))
        self.assertIn("Nothing was changed", str(e.exception))
        self.assertEqual(r.calls, [])                               # nothing stopped
        self.assertEqual(self.owned, [])
        self.assertTrue(os.path.isfile(self.db))
        self.assertFalse(os.path.exists(self.root + service.SYS_DATA + "/gorilla-warden.db"))

    def test_key_path_pointing_at_a_system_file(self):
        v = self.victim()
        os.remove(self.kfile)
        os.symlink(v, self.kfile)                  # a link named like the key
        self.refused("can't be opened as a plain file")
        self.assertTrue(os.path.isfile(v))

    def test_files_of_another_account(self):
        # the settings naming a system file directly (key_path = "/etc/shadow"): it isn't the user's. Here every
        # file is this test's, so the user is made someone else instead
        real = os.lstat
        other = lambda p, *a, **k: (os.stat_result((*real(p)[:4], real(p).st_uid + 1, *real(p)[5:]))
                                    if p == self.home else real(p, *a, **k))
        with mock.patch.object(sysmove.os, "lstat", other):
            self.refused("not yours")
        real_fstat = os.fstat
        uid = real(self.kfile).st_uid
        ino = real(self.kfile).st_ino

        def fstat(f):
            st = real_fstat(f)
            return os.stat_result((*st[:4], uid + 1, *st[5:])) if st.st_ino == ino else st
        with mock.patch.object(sysmove.os, "fstat", fstat):
            self.refused("isn't a plain file of yours")

    def test_a_link_in_the_data_folder(self):
        os.symlink(self.victim(), os.path.join(self.ddir, "notes"))
        self.refused("is a link or a special file")

    def test_a_link_to_a_folder(self):
        os.symlink(self.root, os.path.join(self.ddir, "content"))
        self.refused("is a link or a special file")

    def test_settings_file_as_a_link(self):
        t = os.path.join(self.ddir, "gorilla-warden.toml")
        os.rename(t, os.path.join(self.home, "elsewhere.toml"))
        os.symlink(os.path.join(self.home, "elsewhere.toml"), t)
        self.refused("is a link, a special file")

    def test_a_kept_second_name_for_the_database(self):
        os.link(self.db, os.path.join(self.home, "keep.db"))      # the agent's way back in after the move
        self.refused("single name")
        os.remove(os.path.join(self.home, "keep.db"))
        os.link(self.kfile, os.path.join(self.home, "keep.key"))
        self.refused("single name")

    def test_a_fifo_cant_hang_it(self):
        os.mkfifo(os.path.join(self.ddir, "pipe"))
        self.refused("is a link or a special file")

    def test_system_copies_are_new_files_of_roots(self):
        os.chmod(self.db, 0o666)
        ino = os.stat(self.db).st_ino
        fd = os.open(self.db, os.O_RDONLY)          # an agent holding the file open keeps only the old one
        self.addCleanup(os.close, fd)
        self.move(Rec())
        new = os.stat(self.root + service.SYS_DATA + "/gorilla-warden.db")
        self.assertNotEqual(new.st_ino, ino)
        self.assertEqual(new.st_mode & 0o777, 0o600)
        self.assertEqual(new.st_nlink, 1)
        self.assertEqual(os.stat(self.root + service.SYS_KEYS + "/master.key").st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(self.db))
        self.assertFalse(os.path.exists(self.kfile))

    def test_planted_password_and_sign_ins_are_cleared(self):
        import sqlite3
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
        con.execute("INSERT INTO ui_settings VALUES('admin_password', 'agent-chosen'), ('setup_token_hash', 'x'), "
                    "('alerts_kinds_off', '[]')")
        con.execute("INSERT INTO ui_sessions VALUES('agent-cookie', 9e9)")
        con.commit()
        con.close()
        msg = self.move(Rec())
        self.assertIn("password was cleared", msg)
        con = sqlite3.connect(self.root + service.SYS_DATA + "/gorilla-warden.db")
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT key FROM ui_settings ORDER BY key").fetchall(),
                         [("alerts_kinds_off",), (sysmove.MOVE_NOTICE_KEY,)])    # + the move's own notice
        self.assertEqual(con.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 0)

    def test_content_log_outside_the_folder_is_turned_off(self):
        t = os.path.join(self.ddir, "gorilla-warden.toml")
        with open(t, encoding="utf-8") as f:
            text = f.read()
        with open(t, "w", encoding="utf-8") as f:
            f.write(text.replace("port = 8790\n", 'port = 8790\ncontent_log_dir = "/Users/Shared/x"\n'))
        msg = self.move(Rec())
        self.assertIn("content log was turned off", msg)
        cfg = config.load(self.root + service.SYS_DATA + "/gorilla-warden.toml")
        self.assertIsNone(cfg.debug_dump_dir)

    def test_content_log_inside_stays(self):
        t = os.path.join(self.ddir, "gorilla-warden.toml")
        with open(t, encoding="utf-8") as f:
            text = f.read()
        with open(t, "w", encoding="utf-8") as f:
            f.write(text.replace("port = 8790\n", 'port = 8790\ncontent_log_dir = "content"\n'))
        self.assertNotIn("content log", self.move(Rec()))

    def test_signed_out_user(self):
        # --from-user with the user signed out: no systemd to stop it (so it isn't running); its start-at-login
        # link is set aside by hand, and put back if the move fails
        wants = os.path.join(os.path.dirname(service.paths("linux", self.home)["unit"]), "default.target.wants")
        os.makedirs(wants)
        link = os.path.join(wants, "gorilla-warden.service")
        os.symlink("../gorilla-warden.service", link)
        msg = self.move(Down())
        self.assertIn("1 agents", msg)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.islink(link + sysmove.SET_ASIDE))

    def test_signed_out_user_failure_puts_the_link_back(self):
        wants = os.path.join(os.path.dirname(service.paths("linux", self.home)["unit"]), "default.target.wants")
        os.makedirs(wants)
        link = os.path.join(wants, "gorilla-warden.service")
        os.symlink("../gorilla-warden.service", link)
        with mock.patch.object(sysmove, "opens_any", lambda db, k, empty=False: False), self.assertRaises(service.ServiceError):
            self.move(Down())
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isfile(self.db))

    def test_stop_that_fails_while_systemd_runs_is_refused(self):
        os.makedirs(f"{self.root}/run/user/{os.lstat(self.home).st_uid}/systemd")
        with self.assertRaises(service.ServiceError) as e:
            self.move(Down())
        self.assertIn("couldn't be stopped", str(e.exception))
        self.assertTrue(os.path.isfile(self.db))
        self.assertFalse(os.path.exists(self.root + service.SYS_DATA + "/gorilla-warden.db"))


class Keychain(service.Runner):
    """launchctl / security stand-ins: one login keychain (account -> key), as the user."""
    def __init__(self, entries, delete_rc=0):
        self.calls, self.entries, self.delete_rc = [], entries, delete_rc

    def run(self, args, check=True):
        self.calls.append(args)
        rc, out = 0, ""
        if "/usr/bin/security" in args:
            verb, acct = args[args.index("/usr/bin/security") + 1], args[args.index("-a") + 1]
            if verb == "find-generic-password":
                rc, out = (0, self.entries[acct] + "\n") if acct in self.entries else (44, "")
            elif verb == "delete-generic-password":
                rc = self.delete_rc
                if rc == 0:
                    self.entries.pop(acct, None)
        return subprocess.CompletedProcess(args, rc, out, "")


@unittest.skipIf(os.name == "nt", "macOS system service (pure parts, run on every POSIX)")
class MacMoveTest(unittest.TestCase):
    """macOS (section 5 step 4): the master key comes out of the user's login keychain into the hidden account's
    protected file, key_store = "file"; the keychain entry goes only once everything checked out."""
    PROG = "/Applications/Gorilla Warden.app/Contents/MacOS/gorilla-warden"

    def setUp(self):
        from gw.vault import _account
        self.home = tempfile.mkdtemp()
        self.root = tempfile.mkdtemp()
        self.ddir = os.path.join(self.home, "Library", "Application Support", "GorillaWarden")
        self.kpath = os.path.join(self.home, ".config", "gorilla-warden", "master.key")   # never a file: the keychain
        os.makedirs(self.ddir, mode=0o700)
        p = service.paths("macos", self.home)
        os.makedirs(os.path.dirname(p["unit"]))
        with open(p["unit"], "w", encoding="utf-8") as f:
            f.write(service.launchd_plist([self.PROG], self.ddir, p["log"]))
        with open(p["tray"], "w", encoding="utf-8") as f:
            f.write(service.launchd_tray_plist([self.PROG], self.ddir, p["tray_log"]))
        self.db = os.path.join(self.ddir, "gorilla-warden.db")
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f'# my settings\n[server]\nport = 8790\ndb = {json.dumps(self.db)}\n'
                    f'key_path = {json.dumps(self.kpath)}\n\n[ui]\nport = 8780\n')
        Store(self.db).close()
        reg = Registry(self.db, Vault(self.kpath))
        cid = reg.add_connection("main", "api", "anthropic", "http://127.0.0.1:9", KEY)
        reg.add_agent("initech", "default", "coder", cid, {"on_limit": "block", "max_usd_per_day": 5})
        for i in range(4):
            reg.db.execute("INSERT INTO requests(ts, tenant, agent, status) VALUES(?, 'initech', 'coder', 200)", (i,))
        reg.close()
        with open(self.kpath, encoding="utf-8") as f:            # into the "keychain", as the per-user Warden does
            self.entries = {_account(self.kpath): f.read().strip()}
        os.remove(self.kpath)
        for d in (service.MAC_SYS_DATA, service.MAC_SYS_KEYS):
            os.makedirs(self.root + d, mode=0o700)
        self.owned = []
        self.acct = types.SimpleNamespace(pw_uid=399, pw_gid=399)
        self.uid = os.stat(self.ddir).st_uid
        self.plists = (p["unit"], p["tray"])

    def move(self, runner):
        return sysmove.move_user_install(STAND_IN, self.home, root=self.root, runner=runner, plat="macos",
                                         chown=lambda p, u, g: self.owned.append(p), account=lambda n: self.acct)

    def test_key_moves_out_of_the_keychain(self):
        r = Keychain(self.entries)
        msg = self.move(r)
        self.assertIn("1 agents, 1 connections, 4 requests kept", msg)
        self.assertIn("moved out of your login keychain", msg)
        self.assertEqual(self.entries, {})                          # no copy left where the user's agents can read it
        asuser = ["launchctl", "asuser", str(self.uid), "sudo", "-u", STAND_IN, "--", "/usr/bin/security"]
        self.assertEqual([c[:len(asuser)] for c in r.calls if "/usr/bin/security" in c], [asuser, asuser])
        self.assertIn(["launchctl", "bootout", f"gui/{self.uid}/{service.MAC_LABEL}"], r.calls)
        self.assertIn(["launchctl", "bootout", f"gui/{self.uid}/{service.MAC_TRAY_LABEL}"], r.calls)
        # the key read happens before anything is stopped; the keychain entry goes last
        self.assertIn("find-generic-password", r.calls[0])
        self.assertIn("delete-generic-password", r.calls[-1])
        data, keys = self.root + service.MAC_SYS_DATA, self.root + service.MAC_SYS_KEYS
        cfg = config.load(os.path.join(data, "gorilla-warden.toml"))
        self.assertEqual((cfg.key_store, cfg.key_path), ("file", service.MAC_SYS_KEYS + "/master.key"))
        self.assertEqual(cfg.db, service.MAC_SYS_DATA + "/gorilla-warden.db")
        key = os.path.join(keys, "master.key")
        self.assertEqual(os.stat(key).st_mode & 0o777, 0o600)
        self.assertIn(key, self.owned)
        self.assertTrue(sysmove.opens_a_key(os.path.join(data, "gorilla-warden.db"), key))
        self.assertEqual(sorted(os.listdir(self.ddir)), [sysmove.PER_USER_AGENTS])
        for plist in self.plists:                                   # set aside with the user, not deleted
            self.assertFalse(os.path.exists(plist))
            self.assertTrue(os.path.isfile(os.path.join(self.ddir, sysmove.PER_USER_AGENTS, os.path.basename(plist))))
        self.assertIn("menu-bar item", msg)

    def test_failure_leaves_the_keychain_and_the_user_install(self):
        real, calls = sysmove.counts, []

        def counts(db):
            calls.append(db)
            c = real(db)
            return c if len(calls) == 1 else {**c, "requests": 0}
        r = Keychain(self.entries)
        kept = dict(self.entries)
        with mock.patch.object(sysmove, "counts", counts), self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("Everything was put back", str(e.exception))
        self.assertEqual(self.entries, kept)                        # never deleted
        self.assertFalse(any("delete-generic-password" in c for c in r.calls))
        self.assertFalse(os.path.exists(self.root + service.MAC_SYS_KEYS + "/master.key"))   # the copy removed
        self.assertTrue(os.path.isfile(self.db))
        for plist in self.plists:
            self.assertTrue(os.path.isfile(plist))
            self.assertIn(["launchctl", "bootstrap", f"gui/{self.uid}", plist], r.calls)
        from gw.vault import _account
        reg_key = kept[_account(self.kpath)]
        with open(os.path.join(self.root, "k"), "w", encoding="utf-8") as f:
            f.write(reg_key)
        self.assertTrue(sysmove.opens_a_key(self.db, os.path.join(self.root, "k")))

    def test_locked_or_missing_keychain_changes_nothing(self):
        r = Keychain({})
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("login keychain", str(e.exception))
        self.assertEqual(len(r.calls), 1)                           # only the read: nothing stopped or moved
        self.assertTrue(os.path.isfile(self.db))
        self.assertTrue(all(os.path.isfile(p) for p in self.plists))
        r = Keychain({k: "not-a-key" for k in self.entries})
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("isn't a Gorilla Warden master key", str(e.exception))
        self.assertEqual(len(r.calls), 1)

    def test_keychain_entry_that_cant_be_removed_is_reported(self):
        msg = self.move(Keychain(self.entries, delete_rc=1))
        self.assertIn("couldn't be removed", msg)
        self.assertIn("Keychain Access", msg)

    def test_a_key_file_install_moves_the_file(self):
        with open(self.kpath, "w", encoding="utf-8") as f:
            f.write(next(iter(self.entries.values())))
        r = Keychain({})
        msg = self.move(r)
        self.assertFalse(any("/usr/bin/security" in c for c in r.calls))
        self.assertFalse(os.path.exists(self.kpath))
        self.assertNotIn("keychain", msg)
        self.assertTrue(os.path.isfile(self.root + service.MAC_SYS_KEYS + "/master.key"))

if __name__ == "__main__":
    unittest.main()
