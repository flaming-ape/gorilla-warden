# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Running totals for the dashboard (gw/rollup.py): after any mix of new rows, late rows, a sliding window, a new
day, the clock set back and a replaced log, the totals equal a full count of the same rows."""
import math
import os
import random
import shutil
import sqlite3
import tempfile
import unittest

from gw import rollup
from gw.rollup import Period, Rollup
from gw.store import Store

TOK = "input + output"


class _Log(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.path = os.path.join(d, "r.db")
        Store(self.path).close()      # the real schema and indexes
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.rng = random.Random(7)

    def log(self, ts, agent="a", model="m", status=200, tokens=10, cost=0.25, billing="api"):
        self.db.execute("INSERT INTO requests(ts, tenant, agent, model, status, input, output, cost_usd, billing) "
                        "VALUES(?,?,?,?,?,?,?,?,?)", (ts, "initech", agent, model, status, tokens, 0, cost, billing))

    def rand_rows(self, n, lo, hi):
        for _ in range(n):
            self.log(self.rng.uniform(lo, hi), self.rng.choice("abcd"), self.rng.choice(["m", "-"]),
                     self.rng.choice([200, 200, 429]), self.rng.randrange(100), self.rng.random(),
                     self.rng.choice(["api", "subscription", None]))



class RollupTest(_Log):
    def check(self, r, since, now, keep_days=0.0):
        got = r.totals(self.db, since, now, keep_days)
        fresh = Rollup(r.keys, r.cols, r.where).totals(self.db, since, now)
        self.assertEqual(set(got), set(fresh))
        for k in fresh:
            for g, f in zip(got[k], fresh[k]):
                if isinstance(f, float) or isinstance(g, float):
                    self.assertTrue(math.isclose(g or 0, f or 0, rel_tol=1e-9, abs_tol=1e-9), (k, got[k], fresh[k]))
                elif f is None:      # a window's group whose rows all left it: 0 where a full count has no row
                    self.assertIn(g, (None, 0))
                else:
                    self.assertEqual(g, f, (k, got[k], fresh[k]))
        return got

    def rollups(self):
        return [Rollup(["tenant", "agent"], [(f"SUM({TOK})", "sum"), ("SUM(CASE WHEN COALESCE(billing,'api')='api' "
                                                                         "THEN cost_usd END)", "sum")], "model != '-'"),
                Rollup(["tenant", "agent", "COALESCE(billing,'api')"], [("MAX(model)", "max"), ("MAX(ts)", "max"),
                                                                         ("SUM(status != 200)", "sum")]),
                Rollup([], [("COUNT(*)", "sum"), (f"SUM({TOK})", "sum")], "(model != '-' OR status != 200)")]

    def test_matches_a_full_count_through_random_polls(self):
        now = 100_000.0
        rs = self.rollups()
        for step in range(60):
            # new rows: mostly recent, some logged late (stamped at their start, minutes back), some before the period
            self.rand_rows(self.rng.randrange(6), now - 30, now)
            self.rand_rows(self.rng.randrange(2), now - 2000, now - 30)
            for r in rs:
                win = now - 1200      # a window sliding with the clock (only the all-sum ones slide)
                self.check(r, win if r.slides else 90_000.0, now)
            now += self.rng.choice([5, 10, 60])
        self.assertGreater(self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 100)

    def test_tops_up_rather_than_recounting(self):
        r = self.rollups()[0]
        self.rand_rows(20, 0, 100)
        self.check(r, 0, 100)
        seen = []
        self.db.set_trace_callback(seen.append)
        self.rand_rows(3, 100, 110)
        self.check(r, 5, 110)     # (check's own fresh count runs too)
        self.db.set_trace_callback(None)
        mine = [s for s in seen if "FROM requests" in s and "INSERT" not in s]
        self.assertTrue(any("id > " in s for s in mine), mine)          # the new rows, by id
        self.assertTrue(any("ts <= 5" in s for s in mine), mine)        # what left the window
        for s in mine:
            plan = " / ".join(x[-1] for x in self.db.execute("EXPLAIN QUERY PLAN " + s))
            self.assertNotIn("SCAN requests", plan, s)

    def test_counts_afresh_when_it_must(self):
        r = self.rollups()[1]
        self.rand_rows(30, 0, 1000)
        self.check(r, 500, 1000)
        # a new day (the start jumps forward), then the clock set back
        self.rand_rows(10, 1000, 3000)
        self.check(r, 2000, 3000)
        self.check(r, 500, 1200)
        # the log replaced by a shorter one (a restored backup): last id below the last one read
        self.db.execute("DELETE FROM requests WHERE id > 5")
        self.check(r, 500, 1210)
        # every REFRESH_S at most, whatever happened in between
        self.check(r, 0, 1300 + rollup.REFRESH_S + 1)

    def test_no_kept_totals_when_pruning_reaches_into_the_period(self):
        """keep_days shorter than the period: the hourly prune deletes counted rows, so every poll counts afresh."""
        r = self.rollups()[0]
        self.rand_rows(20, 0, 86400)
        self.check(r, 0, 86400, keep_days=0.5)
        self.assertIsNone(r.state)
        self.db.execute("DELETE FROM requests WHERE ts < 43200")
        self.check(r, 0, 86400, keep_days=0.5)
        self.check(r, 0, 86400, keep_days=90)
        self.assertIsNotNone(r.state)


class PeriodTest(_Log):
    """A period that has ended (this month's days before today): counted once, equal to a full count of its rows."""

    def full(self, p, since, until):
        return {k: v for k, v in Rollup(p.keys, p.cols, p.where)._rows(
            self.db, p._closed, (since, until))[0].items()}

    def period(self):
        return Period(["tenant", "agent"], [("SUM(CASE WHEN COALESCE(billing,'api')='api' THEN cost_usd END)", "sum")],
                      "model != '-'")

    def test_matches_a_full_count_of_the_period(self):
        p = self.period()
        self.rand_rows(200, 0, 20_000)
        got = p.totals(self.db, 1000, 10_000, now=20_000)
        self.assertEqual(got, self.full(p, 1000, 10_000))
        self.assertTrue(got)
        # nothing at or before since, nothing after until; until itself is in
        self.db.execute("DELETE FROM requests")
        for ts, cost in ((1000, 1.0), (1000.5, 2.0), (10_000, 4.0), (10_000.5, 8.0)):
            self.log(ts, cost=cost)
        p.state = None
        self.assertEqual(p.totals(self.db, 1000, 10_000, now=20_000), {("initech", "a"): [6.0]})
        self.assertEqual(p.totals(self.db, 5, 5, now=20_000), {})       # the 1st of the month: no days before today

    def test_counted_once_while_polled(self):
        """The fix: a month at 100k requests a day took 2.2 s a count, redone every 10 min (every poll with
        keep_days under a month). Polls after the first, with new rows logged today, read no rows."""
        p = self.period()
        self.rand_rows(50, 0, 10_000)
        first = p.totals(self.db, 0, 10_000, now=20_000)
        seen = []
        self.db.set_trace_callback(seen.append)
        for i in range(30):
            self.rand_rows(2, 10_001, 20_000 + i * 600)          # today's rows: not in the period
            self.assertEqual(p.totals(self.db, 0, 10_000, now=20_000 + i * 600), first)
        self.db.set_trace_callback(None)
        self.assertFalse([s for s in seen if "SUM(" in s], seen[:3])

    def test_counts_again_when_it_must(self):
        p = self.period()
        self.rand_rows(40, 0, 10_000)
        p.totals(self.db, 0, 10_000, now=20_000)
        # a new day: the period grows
        self.rand_rows(5, 10_000, 15_000)
        self.assertEqual(p.totals(self.db, 0, 15_000, now=20_000), self.full(p, 0, 15_000))
        # a request that started before `until` and was logged after the count, within SETTLE_S: picked up at the
        # next count after REFRESH_S
        late_until = 30_000
        p.totals(self.db, 0, late_until, now=late_until + 10)
        self.log(late_until - 5, cost=100.0)
        self.assertEqual(p.totals(self.db, 0, late_until, now=late_until + 10 + rollup.REFRESH_S + 1),
                         self.full(p, 0, late_until))
        # a replaced log (last id below the one seen)
        self.db.execute("DELETE FROM requests WHERE id > 10")
        self.assertEqual(p.totals(self.db, 0, late_until, now=late_until + 2 * rollup.REFRESH_S + 5),
                         self.full(p, 0, late_until))
        # Delete all history (gw/ui.py) resets the state of every Rollup: a Period is one
        self.assertIsInstance(p, Rollup)


if __name__ == "__main__":
    unittest.main()
