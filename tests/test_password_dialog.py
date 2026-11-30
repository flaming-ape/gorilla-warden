# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 18 (answer 3a): on the macOS system install the dashboard password is chosen in a dialog root shows on the
signed-in user's screen, after the Mac's administrator password (the Installer's prompt at first install; the
menu-bar item's administrator dialog later). No setup link exists for an agent running as that user to read.
gw/admin.py password_dialog; the .pkg side is in tests/test_packaging_scripts.py, the menu item in
tests/test_tray_mac_password.py."""
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from gw import admin, config as config_mod
from gw.registry import Registry
from gw.vault import Vault, check_password

ME = __import__("pwd").getpwuid(os.getuid()).pw_name if os.name != "nt" else None


@unittest.skipIf(os.name == "nt", "macOS/POSIX accounts")
class DialogTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-pwdlg-")
        self.addCleanup(shutil.rmtree, self.d, True)
        with open(os.path.join(self.d, "gorilla-warden.toml"), "w") as f:
            f.write(f'db = "{os.path.join(self.d, "gorilla-warden.db")}"\n')
        self.set, self.notes, self.waits = [], [], []

    def run_dialog(self, answers, **kw):
        asked = []

        def ask(user, uid, text, wait=None):
            asked.append(text)
            self.waits.append(wait)
            return answers.pop(0) if answers else None
        kw.setdefault("mac", True)
        kw.setdefault("root", True)
        kw.setdefault("notify", lambda user, uid, text, wait=None: self.notes.append(text))
        rc = admin.password_dialog(ME, self.d, ask_one=ask,
                                   set_password=lambda c, d, password: self.set.append((d, password)), **kw)
        return rc, asked

    def test_asks_twice_and_sets_it(self):
        rc, asked = self.run_dialog(["long-enough-1", "long-enough-1"])
        self.assertEqual(rc, 0)
        self.assertEqual(asked, [admin.DIALOG_FIRST, admin.DIALOG_AGAIN])
        self.assertEqual(self.set, [(self.d, "long-enough-1")])

    def test_short_or_different_asks_again_then_gives_up(self):
        rc, asked = self.run_dialog(["short", "long-enough-1", "other-one-22", "long-enough-1", "long-enough-1"])
        self.assertEqual(rc, 0)
        self.assertEqual(asked[1], admin.DIALOG_SHORT + admin.DIALOG_FIRST)
        self.assertEqual(asked[3], admin.DIALOG_DIFFERENT + admin.DIALOG_FIRST)
        self.assertEqual(self.set, [(self.d, "long-enough-1")])
        self.set.clear()
        rc, _ = self.run_dialog(["short"] * 3)
        self.assertEqual((rc, self.set), (3, []))

    def test_a_note_after_it_is_set_so_a_password_nobody_typed_is_noticed(self):
        self.run_dialog(["long-enough-1", "long-enough-1"])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("password was set at", self.notes[0])
        self.assertIn("If you didn't just type it", self.notes[0])
        self.notes.clear()
        self.run_dialog([])
        self.assertEqual(self.notes, [])

    def test_cancel_sets_nothing(self):
        self.assertEqual(self.run_dialog([])[0], 3)
        self.assertEqual(self.run_dialog(["long-enough-1"])[0], 3)       # Cancel at "again"
        self.assertEqual(self.set, [])

    def test_only_on_a_mac_as_root_for_a_real_user(self):
        self.assertEqual(self.run_dialog(["long-enough-1"] * 2, mac=False)[0], 1)
        self.assertEqual(self.run_dialog(["long-enough-1"] * 2, root=False)[0], 1)
        self.assertEqual(admin.password_dialog("no-such-user-gw", self.d, ask_one=lambda *a, **k: "x" * 9, mac=True,
                                               root=True, set_password=lambda *a, **k: self.set.append(1)), 1)
        self.assertEqual(admin.password_dialog("root", self.d, ask_one=lambda *a, **k: "x" * 9, mac=True, root=True,
                                               set_password=lambda *a, **k: self.set.append(1)), 1)
        empty = tempfile.mkdtemp(prefix="gw-pwdlg-none-")
        self.addCleanup(shutil.rmtree, empty, True)
        self.assertEqual(admin.password_dialog(ME, empty, ask_one=lambda *a, **k: "x" * 9, mac=True, root=True,
                                               set_password=lambda *a, **k: self.set.append(1)), 1)
        self.assertEqual(self.set, [])

    def test_within_every_window_is_gone_in_time(self):
        """Release run 44587830030 (Nov 19): on GitHub's Mac nobody answers, the window waited 10 minutes and the
        Installer stopped the script at about 10 minutes ("The install failed"). --within bounds them all."""
        now = [0.0]

        def ask(user, uid, text, wait=None):
            self.waits.append(wait)
            now[0] += wait                  # nobody answers: it gives up after `wait`
            return None
        rc = admin.password_dialog(ME, self.d, ask_one=ask, mac=True, root=True, within=385, clock=lambda: now[0],
                                   set_password=lambda *a, **k: self.set.append(1))
        self.assertEqual((rc, self.waits), (3, [385]))
        self.waits.clear()
        # typed the first one at 100 s, then walked away: "again" gets only what's left
        answers = iter([("long-enough-1", 100), (None, None)])

        def ask2(user, uid, text, wait=None):
            self.waits.append(wait)
            a, took = next(answers)
            now[0] += wait if took is None else took
            return a
        now[0] = 0.0
        rc = admin.password_dialog(ME, self.d, ask_one=ask2, mac=True, root=True, within=385, clock=lambda: now[0])
        self.assertEqual((rc, self.waits), (3, [385, 285]))
        # under 30 s left: no window opens at all
        self.waits.clear()
        now[0] = 0.0
        self.assertEqual(admin.password_dialog(ME, self.d, ask_one=ask, mac=True, root=True, within=29,
                                               clock=lambda: now[0]), 3)
        self.assertEqual(self.waits, [])
        self.assertEqual(admin.password_dialog(ME, self.d, ask_one=ask, mac=True, root=True, within=-40,
                                               clock=lambda: now[0]), 3)
        # the menu item (no limit): the full 10 minutes, and the note after it its 2
        self.waits.clear()
        notes = []
        self.assertEqual(self.run_dialog(["long-enough-1"] * 2, notify=lambda u, i, t, wait=None: notes.append(wait))[0], 0)
        self.assertEqual((self.waits, notes), ([admin.DIALOG_WAIT] * 2, [admin.NOTICE_WAIT]))

    def test_only_if_unset(self):
        con = sqlite3.connect(os.path.join(self.d, "gorilla-warden.db"))
        con.execute("CREATE TABLE ui_settings(key TEXT PRIMARY KEY, value TEXT)")
        con.commit()
        self.assertEqual(self.run_dialog(["long-enough-1"] * 2, only_if_unset=True)[0], 0)     # table, no password
        con.execute("INSERT INTO ui_settings VALUES('admin_password', 'x')")
        con.commit()
        con.close()
        rc, asked = self.run_dialog(["long-enough-1"] * 2, only_if_unset=True)
        self.assertEqual((rc, asked), (4, []))           # an upgrade: nothing asked
        self.assertEqual(self.run_dialog(["long-enough-1"] * 2)[0], 0)      # the menu item: replaces it


@unittest.skipIf(os.name == "nt", "POSIX")
class PasswordSetIsSafeTest(unittest.TestCase):
    """Security review, Nov 18 (MEDIUM): root reading the service-owned database must not open or make -wal/-shm
    files (a planted hard link would be chowned and truncated), and a FIFO in place of it must not hang."""
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-pwset-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.db = os.path.join(self.d, "gorilla-warden.db")

    def make(self, password):
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE ui_settings(key TEXT PRIMARY KEY, value TEXT)")
        if password:
            con.execute("INSERT INTO ui_settings VALUES('admin_password', 'x')")
        con.commit()
        con.close()
        for side in ("-wal", "-shm"):
            if os.path.exists(self.db + side):
                os.remove(self.db + side)

    def test_reads_without_touching_side_files(self):
        self.make(True)
        target = os.path.join(self.d, "precious")
        with open(target, "w") as f:
            f.write("keep me")
        os.link(target, self.db + "-shm")       # planted: a hard link to another file
        self.assertTrue(admin.password_set(self.d))
        with open(target) as f:
            self.assertEqual(f.read(), "keep me")
        self.assertFalse(os.path.exists(self.db + "-wal"))
        os.remove(self.db + "-shm")
        os.remove(self.db)
        self.make(False)
        self.assertFalse(admin.password_set(self.d))
        self.assertFalse(os.path.exists(self.db + "-shm"))

    def test_not_a_plain_file_or_damaged_is_an_error_not_a_hang(self):
        os.mkfifo(self.db)
        with self.assertRaises(OSError):
            admin.password_set(self.d)
        os.remove(self.db)
        with open(self.db, "wb") as f:
            f.write(b"not a database" * 100)
        with self.assertRaises(sqlite3.DatabaseError):
            admin.password_set(self.d)
        with open(os.path.join(self.d, "gorilla-warden.toml"), "w") as f:
            f.write("")
        rc = admin.password_dialog(ME, self.d, only_if_unset=True, mac=True, root=True,
                                   ask_one=lambda *a, **k: self.fail("asked"), notify=lambda *a: None)
        self.assertEqual(rc, 1)

    def test_missing_is_unset(self):
        self.assertFalse(admin.password_set(self.d))


@unittest.skipIf(os.name == "nt", "POSIX")
class DialogCommandTest(unittest.TestCase):
    def test_root_shows_it_on_the_users_screen_text_as_an_argument(self):
        seen = []

        def run(cmd, **kw):
            seen.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, stdout="pa ss\"word'1\n", stderr="")
        got = admin.dialog_ask("alice", 501, 'Choose "it"', run=run)
        self.assertEqual(got, "pa ss\"word'1")
        self.assertEqual(len(seen), 1)
        cmd, kw = seen[0]
        self.assertEqual(cmd[:4], ["/bin/launchctl", "asuser", "501", "/usr/bin/osascript"])     # root's, no sudo -u
        self.assertEqual(cmd[-1], 'Choose "it"')            # the text is an argument, never in the script
        self.assertEqual(cmd[-2], str(admin.DIALOG_WAIT))     # and how long it waits
        self.assertEqual(kw["timeout"], admin.DIALOG_WAIT + 60)
        seen.clear()
        admin.dialog_ask("alice", 501, "t", run=run, wait=200)
        self.assertEqual((seen[0][0][-2], seen[0][1]["timeout"]), ("200", 260))
        self.assertNotIn("Choose", " ".join(cmd[4:-1]))
        self.assertIn("with hidden answer", " ".join(cmd))
        self.assertEqual(kw["stdout"], subprocess.PIPE)     # the answer comes back through a pipe only
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)

    def test_as_the_user_only_when_roots_dialog_cant_show(self):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            if len(seen) == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="execution error: not allowed (-1743)")
            return subprocess.CompletedProcess(cmd, 0, stdout="long-enough-1\n", stderr="")
        self.assertEqual(admin.dialog_ask("alice", 501, "t", run=run), "long-enough-1")
        self.assertEqual(seen[1][:7], ["/bin/launchctl", "asuser", "501", "/usr/bin/sudo", "-u", "alice",
                                       "/usr/bin/osascript"])

    def test_the_note_too_is_shown_as_the_user_when_roots_cant_show(self):
        """Pre-review of Mac round 2: the note after the password is set tried only root's dialog."""
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 1 if len(seen) == 1 else 0)
        admin.dialog_notice("alice", 501, "set at 10:00", run=run)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][:4], ["/bin/launchctl", "asuser", "501", "/usr/bin/osascript"])
        self.assertEqual(seen[1][:7], ["/bin/launchctl", "asuser", "501", "/usr/bin/sudo", "-u", "alice",
                                       "/usr/bin/osascript"])
        self.assertEqual(seen[1][-1], "set at 10:00")
        seen.clear()
        admin.dialog_notice("alice", 501, "t", run=lambda c, **k: seen.append(c) or subprocess.CompletedProcess(c, 0))
        self.assertEqual(len(seen), 1)                      # root's showed: once only

    def test_cancel_timeout_or_no_dialog_is_none(self):
        seen = []

        def cancel(c, **k):
            seen.append(c)
            return subprocess.CompletedProcess(c, 1, "", "execution error: User canceled. (-128)")
        self.assertIsNone(admin.dialog_ask("a", 501, "t", run=cancel))
        self.assertEqual(len(seen), 1)          # a Cancel is never asked again as the user
        self.assertIsNone(admin.dialog_ask("a", 501, "t", run=lambda c, **k: subprocess.CompletedProcess(c, 1, "", "x")))
        self.assertIsNone(admin.dialog_ask("a", 501, "t", run=lambda c, **k: subprocess.CompletedProcess(c, 0, "\n", "")))

        def boom(c, **k):
            raise subprocess.TimeoutExpired(c, k["timeout"])
        self.assertIsNone(admin.dialog_ask("a", 501, "t", run=boom))

        def gone(c, **k):
            raise FileNotFoundError(c[0])
        self.assertIsNone(admin.dialog_ask("a", 501, "t", run=gone))


@unittest.skipIf(os.name == "nt", "POSIX")
class SetsTheRealPasswordTest(unittest.TestCase):
    def test_reset_password_with_a_given_password(self):
        d = tempfile.mkdtemp(prefix="gw-pwdlg-real-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write(f'[server]\ndb = "{os.path.join(d, "gorilla-warden.db")}"\n'
                    f'key_path = "{os.path.join(d, "master.key")}"\n')
        cfg = config_mod.load(os.path.join(d, "gorilla-warden.toml"))
        from gw.store import Store
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        reg.set_setting("admin_password", "old")
        reg.close()
        with mock.patch.object(admin, "is_admin", lambda: True), \
                mock.patch.object(admin, "ask", side_effect=AssertionError("never asks in a terminal")):
            admin.reset_password(None, d, password="long-enough-1")
        con = sqlite3.connect(cfg.db)
        stored = con.execute("SELECT value FROM ui_settings WHERE key='admin_password'").fetchone()[0]
        events = con.execute("SELECT action FROM user_actions").fetchall()
        con.close()
        self.assertTrue(check_password("long-enough-1", stored))
        self.assertIn(("password_reset",), events)
        self.assertTrue(admin.password_set(d))


if __name__ == "__main__":
    unittest.main()
