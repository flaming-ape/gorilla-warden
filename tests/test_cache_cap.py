# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The exact cache has a size cap (2026-10-06). Before, only its TTL bounded it: an hour of cacheable answers,
hundreds of MB on a busy install, and one huge answer was stored like any other."""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from gw import store
from gw.store import Store, prune

KB = 1024


class CacheCapTest(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "gw.db")
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        self.now = time.time()

    def keys(self):
        return {r[0] for r in sqlite3.connect(self.db).execute("SELECT key FROM response_cache")}

    def test_over_the_cap_the_soonest_to_expire_go(self):
        with mock.patch.object(store, "CACHE_MAX_BYTES", 100 * KB), mock.patch.object(store, "CACHE_CHECK_EVERY", 0):
            for i in range(20):   # 10 KB each, expiring in order
                self.store.cache_put("initech", f"k{i:02}", "x" * (10 * KB), 0.1, self.now + 60 + i)
        left = self.keys()
        total = sum(10 * KB for _ in left)
        self.assertLessEqual(total, 100 * KB)
        self.assertIn("k19", left)                       # the newest answer is kept
        self.assertNotIn("k00", left)                    # the oldest went
        self.assertEqual(left, {f"k{i:02}" for i in range(20 - len(left), 20)})

    def test_huge_answer_not_stored(self):
        self.assertFalse(self.store.cache_put("initech", "big", "x" * (store.CACHE_MAX_BODY + 1), 0.1, self.now + 60))
        self.assertTrue(self.store.cache_put("initech", "ok", "{}", 0.1, self.now + 60))
        self.assertEqual(self.keys(), {"ok"})

    def test_checks_are_spaced_out(self):
        """The cap is checked after CACHE_CHECK_EVERY bytes stored, not on every answer."""
        with mock.patch.object(store, "CACHE_MAX_BYTES", 10 * KB), \
                mock.patch.object(store, "CACHE_CHECK_EVERY", 50 * KB), mock.patch.object(store, "cache_trim") as t:
            for i in range(9):
                self.store.cache_put("initech", f"k{i}", "x" * (10 * KB), 0.1, self.now + 60)
        self.assertEqual(t.call_count, 1)

    def test_hourly_prune_applies_the_cap(self):
        for i in range(10):
            self.store.cache_put("initech", f"k{i}", "x" * (10 * KB), 0.1, self.now + 60 + i)
        with mock.patch.object(store, "CACHE_MAX_BYTES", 50 * KB):
            done = prune(self.db, 90, now=self.now)
        self.assertGreaterEqual(done["response_cache"], 5)
        self.assertLessEqual(len(self.keys()), 5)

    def test_cap_check_reads_only_the_index(self):
        c = sqlite3.connect(self.db)
        for q in ("SELECT COALESCE(SUM(size), 0) FROM response_cache",
                  "SELECT rowid, size FROM response_cache ORDER BY expires"):
            plan = " ".join(r[-1] for r in c.execute("EXPLAIN QUERY PLAN " + q))
            self.assertIn("COVERING INDEX response_cache_size", plan, q)


class CacheCapUpgradeTest(unittest.TestCase):
    def test_database_from_before_the_cap(self):
        db = os.path.join(tempfile.mkdtemp(), "gw.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE response_cache(tenant TEXT, key TEXT, body TEXT, baseline_usd REAL, expires REAL, "
                  "PRIMARY KEY(tenant, key))")
        now = time.time()
        c.execute("INSERT INTO response_cache VALUES('initech', 'old', ?, 0.1, ?)", ("é" * 100, now + 60))
        c.commit()
        c.close()
        s = Store(db)
        self.addCleanup(s.close)
        self.assertEqual(s.cache_get("initech", "old", now), ("é" * 100, 0.1))
        self.assertEqual(s.db.execute("SELECT size FROM response_cache").fetchone()[0], 200)   # bytes, not chars
        self.assertTrue(s.cache_put("initech", "new", "{}", 0.1, now + 120))
        self.assertEqual(store.cache_trim(s.db, max_bytes=100), 1)   # the one closest to expiry
        self.assertEqual({r[0] for r in s.db.execute("SELECT key FROM response_cache")}, {"new"})


if __name__ == "__main__":
    unittest.main()
