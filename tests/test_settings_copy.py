# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A damaged settings table no longer stops Warden: the dashboard keeps a copy of the settings, and a start that
finds a settings table damaged moves the file aside and starts from the copy (gw/settingscopy.py).

Before (measured on a scratch install with one page overwritten): a damaged `connections` table stopped the start,
`registry_version` gave a traceback, and `agents` started a Warden that knew no agents. Damage here is real: the
table's root page is overwritten in the file, as in the scratch install."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from gw import settingscopy as sc, warden
from gw.registry import Registry
from gw.store import Store
from gw.vault import Vault


def damage(db: str, table: str) -> None:
    c = sqlite3.connect(db)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ps = c.execute("PRAGMA page_size").fetchone()[0]
    root = c.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
    c.close()
    with open(db, "r+b") as f:
        f.seek((root - 1) * ps)
        f.write(b"\xa5" * ps)


def read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = os.path.join(self.d, "gw.db")
        self.vault = Vault(os.path.join(self.d, "k"))
        Store(self.db).close()
        self.reg = Registry(self.db, self.vault)
        self.cid = self.reg.add_connection("fake", "api", "anthropic", "http://127.0.0.1:8791", "fake-key-123456")
        self.tokens = {}
        for i in range(40):     # enough rows for the agents table to span several pages
            aid, tok = self.reg.add_agent("initech", "eng", f"bot{i}", self.cid)
            self.tokens[f"bot{i}"] = tok
        self.reg.set_setting("mode", "off")
        self.wid = warden.ensure(self.reg.db)
        self.reg.close()

    def registry(self) -> Registry:
        return Registry(self.db, self.vault)


class SaveTest(Base):
    def test_written_once_then_only_on_change_and_previous_kept(self):
        self.assertTrue(sc.save(self.db))
        path = sc.copy_path(self.db)
        self.assertTrue(os.path.exists(path))
        self.assertFalse(sc.save(self.db))                      # nothing changed
        if os.name != "nt":
            self.assertEqual(os.stat(path).st_mode & 0o077, 0)
        c = sqlite3.connect(self.db)
        c.execute("UPDATE warden SET seq = seq + 500")          # moves with every request: not a change
        c.commit()
        c.close()
        self.assertFalse(sc.save(self.db))
        r = self.registry()
        r.add_agent("initech", "eng", "late", self.cid)
        r.close()
        self.assertTrue(sc.save(self.db))
        self.assertTrue(os.path.exists(path[:-3] + ".prev.db"))
        names = {x[0] for x in sqlite3.connect(path).execute("SELECT name FROM agents")}
        self.assertIn("late", names)

    def test_a_damaged_read_never_replaces_a_good_copy(self):
        sc.save(self.db)
        before = read(sc.copy_path(self.db))
        damage(self.db, "agents")
        self.assertFalse(sc.save(self.db))
        self.assertEqual(read(sc.copy_path(self.db)), before)

    def test_an_empty_database_never_pushes_a_good_copy_out(self):
        sc.save(self.db)
        os.rename(self.db, self.db + ".gone")       # the file replaced: a new start makes empty tables
        for f in ("-wal", "-shm"):
            if os.path.exists(self.db + f):
                os.remove(self.db + f)
        Store(self.db).close()
        r = self.registry()
        r.set_setting("updates_status", "x")        # changes keep coming (the daily check)
        r.close()
        for _ in range(3):
            self.assertFalse(sc.save(self.db))
        names = {x[0] for x in sqlite3.connect(sc.copy_path(self.db)).execute("SELECT name FROM agents")}
        self.assertEqual(len(names), 40)

    def test_a_full_disk_leaves_no_half_made_copy(self):
        """A failed write left <copy>.tmp-<pid> behind, a new one for every process id, on the disk that was full."""
        real = sc._connect

        class Full:
            def __init__(self, path):
                self.c = real(path)

            def execute(self, sql, *a):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("database or disk is full")
                return self.c.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self.c, name)
        with mock.patch("gw.settingscopy._connect", lambda p: Full(p) if ".tmp-" in p else real(p)):
            with self.assertRaises(sqlite3.OperationalError):
                sc.save(self.db)
        self.assertEqual(os.listdir(os.path.dirname(sc.copy_path(self.db))), [])
        self.assertTrue(sc.save(self.db))                       # room again: written

    def test_no_copy_before_the_tables_exist(self):
        empty = os.path.join(self.d, "new.db")
        self.assertFalse(sc.save(empty))
        self.assertFalse(os.path.exists(sc.copy_path(empty)))


class RecoverTest(Base):
    def test_healthy_database_is_left_alone(self):
        sc.save(self.db)
        self.assertEqual(sc.recover(self.db), (None, None))
        self.assertEqual(sorted(f for f in os.listdir(self.d) if "damaged" in f), [])
        self.assertEqual(sc.recover(os.path.join(self.d, "missing.db")), (None, None))

    def test_each_damaged_settings_table_recovers_from_the_copy(self):
        sc.save(self.db)
        for table in ("agents", "connections", "ui_settings", "registry_version", "warden"):
            with self.subTest(table=table):
                damage(self.db, table)
                self.assertIn(table, sc.damaged(self.db))
                problem, note = sc.recover(self.db)          # several in the same second
                self.assertIsNone(problem)
                self.assertIn("moved it to", note)
                self.assertIn("40 agent(s)", note)
                self.assertIsNone(sc.damaged(self.db))
                Store(self.db).close()                          # a normal start on the new file
                r = self.registry()
                try:
                    pair = r.by_token(self.tokens["bot7"])
                    self.assertEqual(pair[0].name, "bot7")
                    self.assertEqual(r.secret(self.cid), "fake-key-123456")      # same master key
                    self.assertEqual(r.get_setting("mode"), "off")
                    self.assertEqual(warden.ensure(r.db), self.wid)
                    self.assertGreaterEqual(warden.take_seq(r.db, 1), sc.SEQ_JUMP)
                    self.assertIn("40 agents", json.loads(r.get_setting(sc.NOTICE_KEY))["short"])
                finally:
                    r.close()
        moved = [f for f in os.listdir(self.d) if ".damaged-" in f and not f.endswith(("-wal", "-shm"))]
        self.assertEqual(len(moved), 5)                         # each damaged file kept, none deleted

    def test_the_wal_moves_with_the_damaged_file(self):
        sc.save(self.db)
        damage(self.db, "agents")
        c = sqlite3.connect(self.db)        # a WAL holding writes the damaged file hasn't taken in yet
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA wal_autocheckpoint=0")
        c.execute("INSERT INTO ui_settings VALUES('late', 'x')")
        c.commit()
        self.assertTrue(os.path.exists(self.db + "-wal"))
        # what a crashed process leaves: the file and its WAL, no handle open (Windows can't move an open file)
        for ext in ("", "-wal"):
            shutil.copyfile(self.db + ext, self.db + ext + ".crash")
        c.close()                           # checkpoints and deletes the WAL; the copies put the crash state back
        for ext in ("", "-wal"):
            os.replace(self.db + ext + ".crash", self.db + ext)
        if os.path.exists(self.db + "-shm"):
            os.remove(self.db + "-shm")
        problem, note = sc.recover(self.db)
        self.assertIsNone(problem)
        moved = note.split("moved it to ")[1].split(" and started")[0]
        m = sqlite3.connect(moved)          # the late write went with the damaged file (in its WAL, or folded in)
        self.assertEqual(m.execute("SELECT value FROM ui_settings WHERE key='late'").fetchone(), ("x",))
        m.close()
        r = self.registry()
        self.assertIsNone(r.get_setting("late"))               # the new file didn't pick up the old WAL
        r.close()

    @unittest.skipIf(os.name == "nt", "Windows can't move a file another handle has open")
    def test_a_wal_still_open_moves_with_the_damaged_file(self):
        sc.save(self.db)
        damage(self.db, "agents")
        c = sqlite3.connect(self.db)        # another handle keeps the WAL from being folded in by the check
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA wal_autocheckpoint=0")
        c.execute("INSERT INTO ui_settings VALUES('late', 'x')")
        c.commit()
        problem, note = sc.recover(self.db)
        c.close()
        self.assertIsNone(problem)
        moved = note.split("moved it to ")[1].split(" and started")[0]
        self.assertTrue(os.path.exists(moved + "-wal"))
        r = self.registry()
        self.assertIsNone(r.get_setting("late"))               # the new file didn't pick up the old WAL
        r.close()

    def test_without_a_copy_the_start_stops_with_plain_words_and_nothing_moves(self):
        damage(self.db, "registry_version")
        problem, note = sc.recover(self.db)
        self.assertIsNone(note)
        self.assertIn("no copy of its settings", problem)
        self.assertIn("registry_version", problem)
        self.assertEqual([f for f in os.listdir(self.d) if "damaged" in f], [])

    def test_a_file_that_cannot_be_moved_stays_whole(self):
        sc.save(self.db)
        damage(self.db, "agents")
        held = sqlite3.connect(self.db)     # another program has it open: its -wal/-shm stay while it does
        held.execute("PRAGMA journal_mode=WAL")
        held.execute("SELECT 1 FROM requests LIMIT 1").fetchall()
        self.addCleanup(held.close)
        self.assertTrue(os.path.exists(self.db + "-shm"))
        real = os.replace

        def refuse_main(src, dst):          # Windows: another program has the database open
            if src == self.db:
                raise PermissionError(13, "The process cannot access the file")
            return real(src, dst)
        with mock.patch("gw.settingscopy.os.replace", side_effect=refuse_main):
            problem, note = sc.recover(self.db)
        self.assertIsNone(note)
        self.assertIn("couldn't move", problem)
        self.assertTrue(os.path.exists(self.db + "-shm"))      # rolled back
        self.assertEqual([f for f in os.listdir(self.d) if "damaged" in f], [])

    def test_a_damaged_copy_falls_back_to_the_previous_one(self):
        sc.save(self.db)
        r = self.registry()
        r.add_agent("initech", "eng", "late", self.cid)
        r.close()
        sc.save(self.db)
        damage(sc.copy_path(self.db), "agents")
        damage(self.db, "connections")
        problem, note = sc.recover(self.db)
        self.assertIsNone(problem)
        self.assertIn("40 agent(s)", note)                      # the .prev copy, without "late"

    def test_a_failed_restore_puts_the_damaged_file_back(self):
        sc.save(self.db)
        damage(self.db, "agents")
        with mock.patch("gw.settingscopy._restore", side_effect=sqlite3.OperationalError("disk I/O error")):
            problem, note = sc.recover(self.db)
        self.assertIsNone(note)
        self.assertIn("failed", problem)
        self.assertIn("agents", sc.damaged(self.db))           # the next start says so again


class CutOffTest(Base):
    def test_a_start_stopped_mid_restore_is_finished_by_the_next(self):
        sc.save(self.db)
        damage(self.db, "agents")
        real = os.replace

        def power_cut(src, dst):        # killed after the new file was built, before it was moved in
            if src.endswith(".restoring"):
                raise KeyboardInterrupt
            return real(src, dst)
        with mock.patch("gw.settingscopy.os.replace", side_effect=power_cut):
            with self.assertRaises(KeyboardInterrupt):
                sc.recover(self.db)
        self.assertFalse(os.path.exists(self.db))
        problem, note = sc.recover(self.db)
        self.assertIsNone(problem)
        self.assertIn("cut off", note)
        Store(self.db).close()
        r = self.registry()
        try:
            self.assertEqual(r.by_token(self.tokens["bot3"])[0].name, "bot3")
            self.assertIn("40 agents", json.loads(r.get_setting(sc.NOTICE_KEY))["short"])
        finally:
            r.close()


class DashboardAlertTest(Base):
    def test_a_recovery_is_alerted_once(self):
        from gw import config
        from gw.events import EventHub
        from gw.ui import UI
        sc.save(self.db)
        damage(self.db, "agents")
        sc.recover(self.db)
        Store(self.db).close()
        cfg = config.Config(db=self.db)
        r = self.registry()
        try:
            ui = UI(cfg, r, EventHub())
            a = ui.recovered_alert()
            self.assertIn("moved aside", a["text"])
            self.assertEqual(a["kind"], "warden")
            self.assertIsNone(UI(cfg, r, EventHub()).recovered_alert())      # a later start: not again
        finally:
            r.close()


if __name__ == "__main__":
    unittest.main()
