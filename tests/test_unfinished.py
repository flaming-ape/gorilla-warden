# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-012 (the initech's Nov 2 decision): a proxy killed mid-request (SIGKILL, the watchdog's kill(), OOM, a
power cut) left no row, so what the provider billed was never counted, and once the request's hold expired its
budget let requests through as if nothing had been spent. Now each request sent upstream gets a provisional row at
its estimate in the process's in-flight journal, ended when its real row is in; the next start logs the ones a
stopped process left, marked unfinished."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from gw.store import Store
from tests.test_audit_money import Base, body

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def row(**kw):
    r = {"ts": 1000.0, "tenant": "initech", "team": "team", "agent": "a", "job": "-", "fmt": "anthropic", "stream": 1,
         "orig_model": "claude-sonnet-5-5", "model": "claude-sonnet-5-5", "status": 0, "input": 1200,
         "cache_read": 0, "cache_write": 0, "output": 20000, "cost_usd": 0.3036, "baseline_usd": 0.3036,
         "wasted_usd": 0.0, "cache_hit": 0, "rules": "markers:system", "total_ms": 0.0, "overhead_ms": 0.0,
         "priced": 1, "error": None, "billing": "api"}
    r.update(kw)
    return r


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "u.db")

    def store(self):
        s = Store(self.db)
        self.addCleanup(s.close)
        return s

    def journals(self):
        return [n for n in os.listdir(self.dir) if Store.INFLIGHT in n]

    def rows(self):
        con = sqlite3.connect(self.db)
        try:
            return con.execute("SELECT agent, status, input, output, cost_usd, rules, error, total_ms "
                               "FROM requests ORDER BY id").fetchall()
        finally:
            con.close()

    def test_killed_process_left_rows_are_logged_at_the_estimate(self):
        # a real hard kill: the process ends with no cleanup at all (os._exit), one request still in flight and
        # one already logged
        code = ("import os, sys; from gw.store import Store; from tests.test_unfinished import row\n"
                "s = Store(sys.argv[1])\n"
                "k = s.begin(row(agent='done')); s.log(row(agent='done', status=200, output=50, cost_usd=0.01), "
                "begun=k); s.flush()\n"
                "s.begin(row(agent='cut'))\n"
                "os._exit(9)\n")
        subprocess.run([sys.executable, "-c", code, self.db], cwd=ROOT, check=False, timeout=60,
                       env={**os.environ, "PYTHONPATH": ROOT})
        self.assertEqual(len(self.journals()), 1)
        s = self.store()
        s.flush()
        rows = self.rows()
        self.assertEqual([r[0] for r in rows], ["done", "cut"])
        agent, status, inp, out, usd, rules, error, total_ms = rows[1]
        self.assertEqual((status, inp, out, usd), (0, 1200, 20000, 0.3036))
        self.assertEqual(rules, "markers:system,unfinished")
        self.assertTrue(error.startswith("unfinished: "))
        self.assertGreater(total_ms, 0)          # placed when the dead process last wrote, not at its start
        self.assertEqual(self.journals(), [])
        # its usage counts toward the limits (per-minute totals)
        self.assertGreaterEqual(s.window("initech", "cut", 0)[0], 21200)
        # taken once: a second start finds nothing
        s2 = self.store()
        s2.flush()
        self.assertEqual(len(self.rows()), 2)

    def test_a_running_process_journal_is_never_taken(self):
        a = self.store()
        k = a.begin(row(agent="live"))
        self.assertIsNotNone(k)
        b = self.store()       # another proxy starting on the same database while a's request is in flight
        b.flush()
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.journals()), 1)
        a.log(row(agent="live", status=200, output=40), begun=k)
        a.flush()
        self.assertEqual([(r[0], r[1]) for r in self.rows()], [("live", 200)])

    def test_ended_rows_leave_only_the_column_names_and_close_removes_the_file(self):
        s = Store(self.db)
        try:
            keys = [s.begin(row(agent=f"a{i}")) for i in range(3)]
            path = s._j_path
            self.assertGreater(os.path.getsize(path), s._j_head)
            for k in keys:
                s.log(row(status=200), begun=k)
            s.flush()
            self.assertEqual(os.path.getsize(path), s._j_head)
        finally:
            s.close()
        self.assertEqual(self.journals(), [])

    def test_a_busy_journal_is_rewritten_with_only_what_is_in_flight(self):
        s = self.store()
        with mock.patch.object(Store, "JOURNAL_MAX", 2000):
            keep = s.begin(row(agent="long"))
            for i in range(30):
                k = s.begin(row(agent=f"short{i}"))
                s.log(row(status=200), begun=k)
                s.flush()
            self.assertLess(os.path.getsize(s._j_path), 2000 + 1000)
            with open(s._j_path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        self.assertIn('"long"', "".join(lines))
        self.assertEqual(list(s._j_open), [keep])

    def test_a_held_row_keeps_its_provisional_row_until_written(self):
        s = self.store()
        k = s.begin(row())
        seen = []
        s.log(row(status=200), on_written=seen.append, begun=k)
        s.flush()
        self.assertEqual(len(seen), 1)
        self.assertEqual(s._j_open, {})

    def test_in_memory_database_has_no_journal(self):
        s = Store(":memory:")
        self.addCleanup(s.close)
        self.assertIsNone(s.begin(row()))


class ProxyJournalTest(Base):
    async def test_request_in_flight_has_its_estimate_and_ends_with_its_row(self):
        await self.start()
        begun = []
        real = Store.begin

        def spy(store, r):
            k = real(store, r)
            begun.append((r, k, dict(store._j_open)))
            return k
        with mock.patch.object(Store, "begin", spy):
            r = await self.send(body(max_tokens=700, text="x" * 3500))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(begun), 1)
        prov, k, open_then = begun[0]
        self.assertIn(k, open_then)
        self.assertEqual(prov["output"], 700)               # the longest possible answer, as a stop budget reserves
        self.assertGreaterEqual(prov["input"], 1000)        # 3,500 characters at 3.5 a token
        self.assertGreater(prov["cost_usd"], 0)
        self.assertEqual((prov["agent"], prov["tenant"]), ("a", "initech"))
        self.rows()
        from gw.proxy import STORE
        self.assertEqual(self.app[STORE]._j_open, {})       # ended with the real row
        self.assertEqual([x[0] for x in self.rows()], [200])

    async def test_a_refused_request_is_never_journalled(self):
        await self.start(agents={"initech/a": {"allowed_models": ["claude-haiku-4-5"]}})
        with mock.patch.object(Store, "begin", side_effect=AssertionError("journalled")) as b:
            r = await self.send(body())
        self.assertEqual(r.status, 403)
        b.assert_not_called()


if __name__ == "__main__":
    unittest.main()
