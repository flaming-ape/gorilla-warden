# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Storage and settings review (2026-10-05): history is pruned, hot queries use an index, and limit settings are
checked wherever they come from (config file, dashboard, gw.admin)."""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from gw import config, report
from gw.registry import Registry, RegistryError
from gw.store import Store, prune
from gw.vault import Vault

DAY = 86400


def row(ts, agent="a", job="j", cost=0.01):
    return {"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": job, "fmt": "anthropic", "stream": 0,
            "orig_model": "m", "model": "m", "status": 200, "input": 10, "cache_read": 0, "cache_write": 0,
            "output": 5, "cost_usd": cost, "baseline_usd": cost, "wasted_usd": 0, "cache_hit": 0, "rules": "",
            "overhead_ms": 1, "total_ms": 2, "priced": 1, "error": None, "billing": "api"}


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "gw.db")
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        self.now = time.time()
        for age in (200, 100, 10, 0.5):
            self.store.log(row(self.now - age * DAY))
        self.store.flush()
        self.store.cache_put("initech", "old", "{}", 0, self.now - 1)
        self.store.cache_put("initech", "fresh", "{}", 0, self.now + 600)

    def count(self, table):
        return sqlite3.connect(self.db).execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_old_history_and_expired_answers_go(self):
        """Before, nothing was ever deleted: rows, per-minute totals and expired cached answers (model output)."""
        done = prune(self.db, 90, now=self.now, batch=1)
        self.assertEqual(done["requests"], 2)
        self.assertEqual(self.count("requests"), 2)
        self.assertEqual(self.count("usage_minute"), 1)   # only the last 8 days are kept
        self.assertEqual(self.count("tenant_minute"), 1)
        self.assertIsNone(self.store.cache_get("initech", "old", self.now - 10))
        self.assertIsNotNone(self.store.cache_get("initech", "fresh", self.now))

    def test_job_totals_of_pruned_jobs_go(self):
        """Before, one job_totals row per job id stayed forever (found by the long-uptime review, 2026-10-06)."""
        for i in range(7):
            self.store.log(row(self.now - 200 * DAY, job=f"old{i}"))
        self.store.log(row(self.now - 1 * DAY, job="kept"))
        self.store.flush()
        done = prune(self.db, 90, now=self.now, batch=2)
        self.assertEqual(done["job_totals"], 7)
        self.assertEqual({r[0] for r in sqlite3.connect(self.db).execute("SELECT job FROM job_totals")}, {"j", "kept"})
        self.assertAlmostEqual(self.store.job_cost("initech", "j"), 0.04)   # a job with rows left keeps its whole total

    def test_job_totals_prune_uses_the_index(self):
        """Each batch is an index range: an OR of columns rescanned from the start (14 s at 800k totals)."""
        plan = " ".join(r[-1] for r in sqlite3.connect(self.db).execute(
            "EXPLAIN QUERY PLAN SELECT tenant, job FROM job_totals WHERE (tenant, job) > (?, ?) "
            "ORDER BY tenant, job LIMIT 5", ("a", "b")))
        self.assertIn("SEARCH", plan)

    def test_keep_forever(self):
        self.assertEqual(prune(self.db, 0, now=self.now)["requests"], 0)
        self.assertEqual(self.count("requests"), 4)

    def test_fresh_database(self):
        self.assertEqual(prune(os.path.join(tempfile.mkdtemp(), "new.db"), 90), {"requests": 0})

    def test_hot_queries_use_an_index(self):
        """Before, the dashboard's time-window queries scanned the whole table, and the per-job cap check read
        every row the agent ever logged, on every request."""
        db = sqlite3.connect(self.db)
        plan = " ".join(r[3] for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT SUM(cost_usd) FROM requests WHERE ts > ?", (0,)))
        self.assertIn("requests_ts", plan)
        plan = " ".join(r[3] for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT SUM(cost_usd) FROM requests WHERE tenant=? AND job=? AND agent=?",
            ("initech", "j", "a")))
        self.assertIn("requests_agent_job", plan)
        self.assertEqual(self.store.job_usage("initech", "a", "j")[0], 60)


class NotADatabaseTest(unittest.TestCase):
    def test_failed_open_leaves_no_handle(self):
        """A file that isn't a database (a damaged copy) raises, and the connection is closed, not left to the
        garbage collector: on Windows an open handle would keep the file from being renamed or deleted."""
        import shutil
        from unittest import mock
        from gw import db as dbm, store
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "bad.db")
        with open(p, "wb") as f:
            f.write(b"not a database at all, " * 300)
        made, real = [], dbm.connect

        def spy(*a, **k):
            made.append(real(*a, **k))
            return made[-1]
        with mock.patch.object(dbm, "connect", spy), self.assertRaises(sqlite3.DatabaseError):
            store._connect(p)
        self.assertEqual(len(made), 1)
        with self.assertRaises(sqlite3.ProgrammingError):    # "Cannot operate on a closed database"
            made[0].execute("SELECT 1")
        os.replace(p, p + ".moved")     # Windows: fails while a handle is open


class SettingsCheckTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.reg = Registry(os.path.join(d, "gw.db"), Vault(os.path.join(d, "k")))

    def test_dashboard_and_admin_reject_bad_values(self):
        """Before: "5usd" made every request a 500, a plain string was a substring model test, negatives and
        unknown choices were stored."""
        for bad in ({"max_usd_per_day": "5usd"}, {"max_tokens_per_hour": -1}, {"max_job_tokens": True},
                    {"allowed_models": "claude-haiku-4-5"}, {"routing": "yes"}, {"billing": "free"},
                    {"on_limit": "blok"}, {"savings": "no"}, {"loop_threshold": 0}):
            with self.subTest(bad=bad), self.assertRaises(RegistryError):
                self.reg.add_agent("initech", "t", "x", None, bad)
        aid, _ = self.reg.add_agent("initech", "t", "ok", None, {"max_usd_per_day": 0, "allowed_models": ["m"]})
        self.assertEqual(self.reg.agent(aid).cfg().max_usd_per_day, 0)
        with self.assertRaises(RegistryError):
            self.reg.update_agent(aid, settings={"max_usd_per_hour": "1"})
        with self.assertRaises(RegistryError):   # add_agent checked the team's characters; update didn't
            self.reg.update_agent(aid, team="bad team/../x")


class ConfigCheckTest(unittest.TestCase):
    def load(self, text):
        p = os.path.join(tempfile.mkdtemp(), "c.toml")
        with open(p, "w") as f:
            f.write(text)
        return config.load(p)

    def test_mistakes_are_plain_errors(self):
        cases = {'[agents."initech/x"]\non_limit = "blok"\n': "on_limit",
                 '[agents."initech/x"]\nallowed_models = "m"\n': "allowed_models",
                 '[agent."initech/x"]\nmax_usd_per_day = 1\n': "unknown section [agent]",
                 '[rules]\nexact_cach = true\n': "exact_cach",
                 '[server]\nport = "abc"\n': "port",
                 '[tenants]\ninitech = 5\n': "section",
                 '[admission]\nmax_wait_s = "abc"\n': "abc",
                 '[server\nport = 1\n': "not valid TOML",
                 # before: loaded silently (a typo'd weight stayed 1, "no" was truthy, an unknown store meant auto)
                 '[teams."initech/a"]\nwieght = 3\n': "wieght",
                 '[teams."initech/a"]\nweight = 0\n': "weight",
                 '[rules]\ntrim = "no"\n': "true or false",
                 '[rules]\nloop_threshold = 0\n': "loop_threshold",
                 '[server]\nkey_store = "keychain"\n': "key_store",
                 '[admission]\nport = 8781.5\n': "whole number"}
        for text, words in cases.items():
            with self.subTest(text=text), self.assertRaises(config.ConfigError) as e:
                self.load(text)
            self.assertIn(words, str(e.exception))

    def test_good_config_loads(self):
        c = self.load('[server]\nkeep_days = 30\n[agents."initech/x"]\non_limit = "block"\nmax_usd_per_day = 0\n')
        self.assertEqual((c.keep_days, c.agent("initech", "x").max_usd_per_day), (30.0, 0))


class ZeroLimitTest(unittest.TestCase):
    def test_report_shows_a_zero_limit(self):
        """Before, a 0 limit blocked every request while the report said "limits: none set"."""
        db = os.path.join(tempfile.mkdtemp(), "gw.db")
        Store(db).close()
        cfg = config.Config(db=db, agents={"initech/a": config.AgentCfg(on_limit="block", max_usd_per_day=0)})
        text = report.limit_line(sqlite3.connect(db), cfg, "initech", "a", time.time())
        self.assertIn("limit 0", text)


if __name__ == "__main__":
    unittest.main()


class AdminCliErrorsTest(unittest.TestCase):
    def test_typos_are_one_line_errors(self):
        """Before: a --set without '=', an --agent without '/' and a bad config file each ended in a traceback."""
        import subprocess
        import sys
        d = tempfile.mkdtemp()
        bad_cfg = os.path.join(d, "bad.toml")
        with open(bad_cfg, "w") as f:
            f.write("[server\n")
        cfg = os.path.join(d, "ok.toml")   # key and database in the temp folder, never the user's real key folder
        with open(cfg, "w") as f:
            f.write(f'[server]\ndb = "{d}/gw.db"\nkey_path = "{d}/master.key"\n'.replace("\\", "/"))
        cases = ([["--config", cfg, "add-agent", "--tenant", "initech", "--name", "x", "--set", "on_limit"], "KEY=VALUE"],
                 [["--config", cfg, "rotate-token", "--agent", "initech"], "tenant/name"],
                 [["--config", bad_cfg, "list"], "not valid TOML"])
        for argv, words in cases:
            with self.subTest(argv=argv):
                p = subprocess.run([sys.executable, "-m", "gw.admin", *argv], capture_output=True, text=True,
                                   timeout=60)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(words, p.stderr)
                self.assertNotIn("Traceback", p.stderr)


class AdminKeyTest(unittest.TestCase):
    # where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
    # since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_never_makes_a_second_master_key(self):
        """On Windows, gw.admin pointed at the service's folder looked in the admin's own Credential Manager, found
        nothing and made a new key: connections added with it couldn't be read by the service. A tool run next
        to an existing install now refuses instead; a fresh folder still gets its key."""
        import subprocess
        import sys
        d = tempfile.mkdtemp()
        cfg = os.path.join(d, "gw.toml")
        with open(cfg, "w") as f:
            f.write(f'[server]\ndb = "{d}/gw.db"\nkey_path = "{d}/master.key"\nkey_store = "file"\n'.replace("\\", "/"))
        run = lambda: subprocess.run([sys.executable, "-m", "gw.admin", "--config", cfg, "list"],  # noqa: E731
                                     capture_output=True, text=True, timeout=60)
        p = run()                                       # fresh: database and key are created together
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.exists(os.path.join(d, "master.key")))
        os.remove(os.path.join(d, "master.key"))       # the key lives elsewhere (another account's store)
        p = run()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("No master key found", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "master.key")))


class UpgradeBackfillTest(unittest.TestCase):
    def test_backfill_leaves_subscription_cost_out_of_dollar_totals(self):
        """A database from before the per-minute totals is filled from its rows at the first start. That fill summed
        the API-equivalent cost of subscription rows, so for a day their dollar caps were full of money nobody paid."""
        db = os.path.join(tempfile.mkdtemp(), "gw.db")
        Store(db).close()
        now = time.time()
        con = sqlite3.connect(db)
        for billing, cost in (("subscription", 5.0), ("api", 0.25)):
            r = {**row(now - 60, cost=cost), "billing": billing}
            con.execute(f"INSERT INTO requests({', '.join(r)}) VALUES({', '.join('?' * len(r))})", tuple(r.values()))
        for t in ("usage_minute", "tenant_minute", "machine_minute"):
            con.execute(f"DELETE FROM {t}")
        con.commit()
        con.close()
        store = Store(db)
        self.addCleanup(store.close)
        self.assertAlmostEqual(store.window("initech", "a", now - DAY, now + 1)[1], 0.25)
        self.assertEqual(store.window("initech", "a", now - DAY, now + 1)[0], 30)   # tokens still count both


class ReportMoneyTest(unittest.TestCase):
    def test_failures_tenant_caps_and_subscription_jobs(self):
        """Three report errors (builder probe, 2026-10-11): a provider failure's own billed cost was shown again as
        "avoided by stops and blocks"; [tenants] caps, which the proxy enforces, never appeared; and the biggest
        jobs showed a subscription job's API-equivalent cost as plain dollars."""
        db = os.path.join(tempfile.mkdtemp(), "gw.db")
        st = Store(db)
        st.log({**row(1000, cost=1.0), "input": 1000, "output": 0})
        st.log({**row(1001, cost=0.4), "input": 1000, "output": 0, "status": 502, "error": "upstream error in stream"})
        st.log({**row(1002, agent="b", job="blocked", cost=0), "status": 429, "rules": "blocked:usd_day",
                "baseline_usd": 0.3})
        st.log({**row(1003, agent="cc", job="sub-job", cost=30.0), "billing": "subscription"})
        st.flush()
        st.close()
        cfg = config.Config(db=db, tenants={"initech": config.TenantCfg(max_usd_per_day=1.0)})
        text = report.report(db, cfg, 24, now=1010)
        a = next(l for l in text.splitlines() if l.startswith("  a [api]"))
        self.assertNotIn("avoided", a)
        self.assertIn("~$0.30 est. avoided by stops and blocks", text)    # a real block still counts
        self.assertIn("    tenant limits: 140% of $/day", text)
        self.assertIn("initech/cc sub-job: 1 requests, 15 tokens, $30.00 API-equivalent on subscriptions", text)
