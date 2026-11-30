# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import os
import tempfile
import unittest

from gw.report import report
from gw.store import Store


class ReportTest(unittest.TestCase):
    def test_numbers(self):
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        st = Store(db)
        base = {"tenant": "initech", "job": "j", "input": 1000, "cache_read": 0, "cache_write": 0, "output": 0,
                "model": "claude-sonnet-5-5", "priced": 1, "rules": "", "status": 200}
        rows = [
            {"ts": 1000, "agent": "api", "billing": "api", "cost_usd": 2.0, "baseline_usd": 3.0},
            {"ts": 1001, "agent": "api", "billing": "api", "cost_usd": 0.0, "baseline_usd": 1.0, "status": 429,
             "input": 0, "rules": "blocked:agent_usd_per_day"},
            {"ts": 1002, "agent": "api", "billing": "api", "cost_usd": 0.0, "model": "-", "status": 403,
             "input": 0, "rules": "blocked:batch"},
            {"ts": 1003, "agent": "api", "billing": "api", "cost_usd": 0.0, "model": "mystery", "priced": 0},
            {"ts": 1004, "agent": "api", "billing": "api", "cost_usd": 0.5, "rules": "usage_estimated"},
            {"ts": 1005, "agent": "cc", "billing": "subscription", "cost_usd": 50.0},
            {"ts": 1006, "agent": "cc", "billing": "subscription", "cost_usd": 0.0, "model": "-", "input": 0},
        ]
        for r in rows:
            st.log({**base, **r})
        st.flush()
        st.close()
        text = report(db, None, 24, now=1010)
        self.assertIn("initech: 4.0k tokens, $2.50 API + $50.00 API-equivalent on subscriptions "
                      "(+1 other API calls", text)                                  # not "$52.50"
        self.assertIn("api [api]: 5 requests (3 answered)", text)
        self.assertIn("~$1.00 est. less than the unmodified requests", text)              # answered requests only
        self.assertIn("~$1.00 est. avoided by stops and blocks", text)
        self.assertIn("blocked 2", text)                                             # the batch refusal too
        self.assertIn("1 on models with no known price, counted as $0", text)
        self.assertIn("1 with estimated usage", text)
        self.assertNotIn("Whole machine", text)                                      # no [machine] caps set
        from gw import config
        cfg = config.Config(db=db)
        cfg.machine = config.TenantCfg(max_usd_per_day=10.0, max_tokens_per_hour=10000)
        text = report(db, cfg, 24, now=1010)
        # $2.50 of API spend (the $50 API-equivalent on subscriptions isn't counted, as enforced); 4.0k tokens
        self.assertIn("Whole machine: 40% of tokens/hour, 25% of $/day", text)


class ReportWindowTest(unittest.TestCase):
    """The report's window ends now (the clock), not at the log's last row."""
    base = {"tenant": "initech", "job": "j", "input": 1000, "cache_read": 0, "cache_write": 0, "output": 0,
            "model": "claude-sonnet-5-5", "priced": 1, "rules": "", "status": 200, "billing": "api", "cost_usd": 1.0}

    def test_a_future_stamped_row_does_not_hide_real_usage(self):
        import time
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        st = Store(db)
        now = time.time()
        for i in range(5):
            st.log({**self.base, "agent": "real", "ts": now - 600 + i})
        st.log({**self.base, "agent": "skewed", "ts": now + 3 * 86400})    # a wrong clock
        st.flush()
        st.close()
        text = report(db, None, 24)
        self.assertIn("real [api]: 5 requests", text)
        self.assertNotIn("skewed", text)
        self.assertIn("initech: 5.0k tokens", text)
        self.assertIn("real [api]: 5 requests", report(db, None, 24, now=now))   # an explicit now still works

    def test_limits_of_an_agent_that_stopped_days_ago_read_as_now(self):
        import time
        from gw import config
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        st = Store(db)
        for i in range(10):
            st.log({**self.base, "agent": "old", "ts": time.time() - 5 * 86400 + i})
        st.flush()
        st.close()
        cfg = config.Config(db=db)
        cfg.machine = config.TenantCfg(max_tokens_per_hour=10000)
        text = report(db, cfg, 24 * 7)
        self.assertIn("old [api]: 10 requests", text)
        self.assertIn("Whole machine: 0% of tokens/hour", text)     # was 100%: the hour it stopped in
        self.assertIn("no requests in this period", report(db, cfg, 24))

    def test_limit_line_reads_what_the_limit_check_counts(self):
        """The limit check counts whole minutes from the minute holding now - 1 day; the report read request rows
        after now - 1 day exactly, so it said 1% while the proxy blocked."""
        from gw import config, guard
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        st = Store(db)
        now = 1_800_000_030.0     # 30 s into a minute
        st.log({**self.base, "agent": "a", "ts": now - 86400 - 10, "input": 99000})   # in the first counted minute
        st.log({**self.base, "agent": "a", "ts": now - 60, "input": 1000})
        st.flush()
        cfg = config.Config(db=db)
        ac = config.AgentCfg(max_tokens_per_day=100000, on_limit="block")
        cfg.agents["initech/a"] = ac
        self.assertTrue(guard.check(st, "initech", "a", "j", "m", now, ac, config.TenantCfg()))    # the proxy blocks
        st.close()
        self.assertIn("limits (block): 100% of tokens/day", report(db, cfg, 24, now=now))


class ReportCliTest(unittest.TestCase):
    """A damaged or wrong database file, or a nonsense --hours, gets a plain sentence, not a traceback."""

    def run_cli(self, *args):
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = subprocess.run([sys.executable, "-m", "gw.report", *args], cwd=root, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("Traceback", p.stderr)
        return p.stderr

    def test_bad_database_files(self):
        import sqlite3
        import time
        d = tempfile.mkdtemp()
        good = os.path.join(d, "good.db")
        st = Store(good)
        for i in range(3000):
            st.log({**ReportWindowTest.base, "agent": "a", "ts": time.time() - i})
        st.flush()
        st.close()
        raw = bytearray(open(good, "rb").read())
        for off in range(4096 * 3, len(raw), 4096):    # trash every page after the third
            raw[off + 8: off + 200] = b"\xff" * 192
        bad = os.path.join(d, "bad.db")
        open(bad, "wb").write(raw)
        other = os.path.join(d, "other.db")
        con = sqlite3.connect(other)
        con.execute("CREATE TABLE x(a)")
        con.commit()
        con.close()
        text = os.path.join(d, "notes.db")
        open(text, "w").write("hello" * 100)
        for path in (bad, text):
            self.assertIn(f"the database {path} is damaged or isn't a Gorilla Warden database", self.run_cli("--db", path))
        self.assertIn(f"the database {other} isn't a Gorilla Warden database", self.run_cli("--db", other))
        self.assertIn("gorilla-warden.db in Gorilla Warden's data folder", self.run_cli("--db", other))   # the app's
        self.assertIn(f"the database {d} can't be read", self.run_cli("--db", d))    # a folder: not "damaged"

    def test_hours_must_be_above_zero(self):
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        Store(db).close()
        for h in ("0", "-5", "nan", "inf"):
            self.assertIn("--hours must be a number above 0", self.run_cli("--db", db, "--hours", h))


if __name__ == "__main__":
    unittest.main()
