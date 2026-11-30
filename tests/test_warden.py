# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""This Warden's identity (plan F1): one random ID per data folder, kept across restarts; the machine name; and a
sequence number on every stored request, unique even with several proxy processes on one database."""
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from gw import warden
from gw.store import Store
from tests.test_store_writer import row


class WardenIdTest(unittest.TestCase):
    def path(self):
        return os.path.join(tempfile.mkdtemp(), "w.db")

    def test_id_made_once_and_kept(self):
        p = self.path()
        a = Store(p); wid = a.warden_id; a.close()
        b = Store(p); self.addCleanup(b.close)
        self.assertEqual(b.warden_id, wid)
        self.assertRegex(wid, r"^[0-9a-f]{32}$")
        c = Store(self.path()); self.addCleanup(c.close)
        self.assertNotEqual(c.warden_id, wid)

    def test_rows_carry_id_and_unique_seq_across_processes(self):
        p = self.path()
        stores = [Store(p), Store(p)]          # two proxy workers on one database
        for s in stores:
            self.addCleanup(s.close)

        def log(s, k):
            for i in range(200):
                s.log(row(f"a{k}"))
        ts = [threading.Thread(target=log, args=(s, k)) for k, s in enumerate(stores)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        for s in stores:
            s.flush()
        rows = sqlite3.connect(p).execute("SELECT warden, seq FROM requests").fetchall()
        self.assertEqual(len(rows), 400)
        self.assertEqual({w for w, _ in rows}, {stores[0].warden_id})
        self.assertEqual(sorted(q for _, q in rows), list(range(1, 401)))

    def test_old_database_gains_columns(self):
        p = self.path()
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE requests(id INTEGER PRIMARY KEY, ts REAL, tenant TEXT, team TEXT, agent TEXT, "
                   "job TEXT, fmt TEXT, stream INT, orig_model TEXT, model TEXT, status INT, input INT, "
                   "cache_read INT, cache_write INT, output INT, cost_usd REAL, baseline_usd REAL, wasted_usd REAL, "
                   "cache_hit INT, rules TEXT, overhead_ms REAL, total_ms REAL, priced INT, error TEXT, billing TEXT)")
        db.execute("INSERT INTO requests(ts, tenant, agent) VALUES(1, 'initech', 'old')")
        db.commit(); db.close()
        s = Store(p); self.addCleanup(s.close)
        s.log(row("new")); s.flush()
        got = sqlite3.connect(p).execute("SELECT agent, warden, seq FROM requests ORDER BY id").fetchall()
        self.assertEqual(got, [("old", None, None), ("new", s.warden_id, 1)])

    def test_half_upgraded_database_starts(self):
        """A start stopped between the two ALTERs used to fail every later start with "duplicate column"."""
        p = self.path()
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE requests(id INTEGER PRIMARY KEY, ts REAL, tenant TEXT, team TEXT, agent TEXT, "
                   "job TEXT, fmt TEXT, stream INT, orig_model TEXT, model TEXT, status INT, input INT, "
                   "cache_read INT, cache_write INT, output INT, cost_usd REAL, baseline_usd REAL, wasted_usd REAL, "
                   "cache_hit INT, rules TEXT, overhead_ms REAL, total_ms REAL, priced INT, error TEXT, billing TEXT, "
                   "warden TEXT)")
        db.commit(); db.close()
        s = Store(p); self.addCleanup(s.close)
        s.log(row("a")); s.flush()
        self.assertEqual(sqlite3.connect(p).execute("SELECT seq FROM requests").fetchall(), [(1,)])

    def test_rolled_back_seq_is_reused(self):
        db = sqlite3.connect(self.path(), isolation_level=None)
        warden.ensure(db)
        db.execute("BEGIN"); self.assertEqual(warden.take_seq(db, 5), 1); db.execute("ROLLBACK")
        db.execute("BEGIN"); self.assertEqual(warden.take_seq(db, 2), 1); db.execute("COMMIT")
        db.execute("BEGIN"); self.assertEqual(warden.take_seq(db, 1), 3); db.execute("COMMIT")


class MachineNameTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)

    def test_os_name_rename_and_back(self):
        with mock.patch("socket.gethostname", return_value="build-01.corp.example"):
            self.assertEqual(warden.info(self.db)["machine"], "build-01")
            self.assertEqual(warden.set_machine(self.db, "  Initech's desk ")["machine"], "Initech's desk")
            self.assertTrue(warden.info(self.db)["machine_renamed"])
            self.assertEqual(warden.set_machine(self.db, "")["machine"], "build-01")
            self.assertFalse(warden.info(self.db)["machine_renamed"])
        with mock.patch("socket.gethostname", return_value="10.0.0.7"):
            self.assertEqual(warden.os_machine_name(), "10.0.0.7")
        with mock.patch("socket.gethostname", return_value=""):
            self.assertEqual(warden.os_machine_name(), "this computer")
        self.assertEqual(warden.info(self.db)["org"], "")

    def test_bad_names_refused(self):
        for bad in ("a\nb", "x" * 65, 5):
            with self.assertRaises(ValueError):
                warden.set_machine(self.db, bad)

    def test_agent_ids(self):
        self.assertEqual(warden.agent_uid("ab" * 16, "initech", "coder"), "ab" * 16 + ":initech/coder")
        self.assertEqual(warden.agent_label("coder", "desk"), "coder @ desk")


if __name__ == "__main__":
    unittest.main()
