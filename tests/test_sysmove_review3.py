# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Third review of the root-run move (Nov 14 14:xx), of the second review's fixes: a planted rollback journal made
root delete any file, case-variant table names kept the agent's sign-in, a rewritten virtual table passed, test_mode
carried over, and files added after the size check could fill the disk."""
import os
import sqlite3
import struct
import tempfile
import unittest
from unittest import mock

from gw import config, service, sysmove
from tests import test_sysmove as base


def plant_journal(db: str, victim: str) -> None:
    """A rollback journal with no pages whose super-journal name is victim: SQLite deletes victim on playback."""
    psz = 4096
    magic = bytes.fromhex("d9d505f920a163d7")
    hdr = (magic + struct.pack(">IIIII", 0, 0, max(1, os.path.getsize(db) // psz), 512, psz)).ljust(512, b"\0")
    name = victim.encode()
    tail = struct.pack(">I", 0x40000000 // psz + 1) + name + struct.pack(">II", len(name), sum(name) & 0xffffffff)
    with open(db + "-journal", "wb") as f:
        f.write(hdr + tail + magic)


@unittest.skipIf(os.name == "nt", "Linux system service")
class PlantedThirdTest(base.MoveTest):
    def new(self, name):
        return self.root + service.SYS_DATA + "/" + name

    def plant_db(self, sql, schema_edit=None):
        con = sqlite3.connect(self.db, isolation_level=None)
        try:
            for s in sql:
                con.execute(s)
            if schema_edit:
                con.execute("PRAGMA writable_schema = ON")
                con.execute(schema_edit)
        finally:
            con.close()

    def test_planted_journal_deletes_nothing(self):
        victim = os.path.join(tempfile.mkdtemp(dir=self.root), "stands-in-for-etc-sudoers")
        with open(victim, "w") as f:
            f.write("keep me\n")
        plant_journal(self.db, victim)
        self.move(base.Rec())
        self.assertTrue(os.path.exists(victim))
        self.assertFalse(os.path.exists(self.new("gorilla-warden.db-journal")))

    def test_clean_db_refuses_a_journal_next_to_the_copy(self):
        d = tempfile.mkdtemp()
        db = os.path.join(d, "x.db")
        con = sqlite3.connect(db)
        for t in sysmove.TABLES:
            con.execute(f"CREATE TABLE {t}(id)")
        con.close()
        victim = os.path.join(d, "victim")
        open(victim, "w").close()
        plant_journal(db, victim)
        with self.assertRaises(service.ServiceError) as e:
            sysmove.clean_db(db)
        self.assertIn("-journal", str(e.exception))
        self.assertTrue(os.path.exists(victim))

    def test_case_variant_tables_are_still_cleared(self):
        self.plant_db(["DROP TABLE IF EXISTS ui_sessions", "DROP TABLE IF EXISTS ui_settings",
                       "CREATE TABLE UI_Settings(key TEXT PRIMARY KEY, value TEXT)",
                       "CREATE TABLE UI_Sessions(token_hash TEXT PRIMARY KEY, expires REAL)",
                       "INSERT INTO UI_Settings VALUES('admin_password', 'agent-hash')",
                       "INSERT INTO UI_Sessions VALUES('agent-session', 9e18)"])
        self.move(base.Rec())
        con = sqlite3.connect(self.new("gorilla-warden.db"))
        self.addCleanup(con.close)
        self.assertIsNone(con.execute("SELECT 1 FROM ui_settings WHERE key='admin_password'").fetchone())
        self.assertEqual(con.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 0)

    def test_rewritten_virtual_table_is_refused(self):
        self.plant_db(["CREATE VIRTUAL TABLE vt USING fts5(x)"],
                      "UPDATE sqlite_master SET sql='CREATE /**/ VIRTUAL TABLE vt USING fts5(x)' WHERE name='vt'")
        with self.assertRaises(service.ServiceError) as e:
            self.move(base.Rec())
        self.assertIn("virtual table", str(e.exception))
        self.assertTrue(os.path.isfile(self.db))

    def test_test_mode_and_admission_port_are_reset(self):
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f'[server]\ndb = "{self.db}"\nkey_path = "{self.kfile}"\ntest_mode = true\n'
                    '[admission]\nport = 8781\n')
        msg = self.move(base.Rec())
        cfg = config.load(self.new("gorilla-warden.toml"))
        self.assertFalse(cfg.test_mode)
        with open(self.new("gorilla-warden.toml"), "rb") as f:
            self.assertNotIn(b"8781", f.read())
        self.assertIn("server.test_mode", msg)
        self.assertIn("admission.port", msg)

    def test_many_small_sparse_files_are_refused_before_anything_stops(self):
        for i in range(3):
            with open(os.path.join(self.ddir, f"pad{i}"), "wb") as f:
                f.truncate(30 << 20)
        r = base.Rec()
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("sparse", str(e.exception))
        self.assertEqual(r.calls, [])

    def test_files_added_after_the_size_check_cant_fill_the_disk(self):
        ddir = self.ddir

        class Grow(base.Rec):
            def run(self, args, check=True):
                if "stop" in args:          # the agent adds files once the per-user Warden has stopped
                    for i in range(4):
                        with open(os.path.join(ddir, f"late{i}"), "wb") as f:
                            f.write(b"x" * (1 << 20))
                return super().run(args, check)

        with mock.patch.object(sysmove, "COPY_MARGIN", 2 << 20), self.assertRaises(service.ServiceError) as e:
            self.move(Grow())
        self.assertIn("grew past", str(e.exception))
        self.assertTrue(os.path.isfile(self.db))
        self.assertFalse(os.path.exists(self.new("gorilla-warden.db")))


if __name__ == "__main__":
    unittest.main()
