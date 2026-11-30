# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Per-job caps read each agent's job totals (agent_jobs), which outlive the request rows: before, they read the
rows, so a prune with keep_days below a job's length (or below 1, which is accepted) erased a running job's
earlier use and let it spend its cap again (probe round 12)."""
import os
import sqlite3
import tempfile
import time
import unittest

from gw.store import Store, prune
from tests.test_storage import DAY, row


class AgentJobsTest(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "gw.db")
        self.store = Store(self.db)
        self.addCleanup(lambda: self.store.close())
        self.now = time.time()

    def jobs(self):
        return {r[0] for r in sqlite3.connect(self.db).execute("SELECT job FROM agent_jobs")}

    def test_rows_an_older_version_wrote_after_the_upgrade_are_counted(self):
        """Upgraded, then rolled back to a release before agent_jobs (it writes rows with no seq and keeps none of
        agent_jobs, machine_minute, agents_seen), then upgraded again: the job's use under the old version counts."""
        from gw.store import COLS
        self.store.log(row(self.now - 120, cost=0.25))
        self.store.flush()
        self.store.close()
        old = sqlite3.connect(self.db)
        old.execute("UPDATE warden SET created = ?", (self.now - 600,))    # upgraded 10 minutes ago
        # then back on 0.4.1: its writer
        for ts, agent in ((self.now - 60, "a"), (self.now - 30, "new")):
            r = row(ts, agent=agent, cost=0.25)
            old.execute(f"INSERT INTO requests({','.join(COLS)}) VALUES({','.join('?' * len(COLS))})",
                        [r[k] for k in COLS])
        old.commit()
        old.close()
        for _ in range(2):      # counted once, however many starts
            self.store = Store(self.db)
            self.assertEqual(self.store.job_usage("initech", "a", "j"), (30, 0.5))
            self.assertEqual(self.store.window(None, None, self.now - 3600)[:2], (45, 0.75))
            self.assertTrue(self.store.is_active("initech", "new", self.now))
            self.store.close()
        self.store = Store(self.db)

    def test_a_running_job_keeps_its_use_after_a_prune(self):
        for age in (2 * 3600, 600, 60):          # a job running for 2 hours, keep_days a quarter of an hour
            self.store.log(row(self.now - age, cost=0.25))
        self.store.flush()
        prune(self.db, 0.01, now=self.now)
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)
        self.assertEqual(self.store.job_usage("initech", "a", "j"), (45, 0.75))

    def test_a_job_longer_than_keep_days(self):
        for age in (40, 20, 0.1):
            self.store.log(row(self.now - age * DAY))
        self.store.flush()
        prune(self.db, 30, now=self.now)
        self.assertEqual(self.store.job_usage("initech", "a", "j")[0], 45)

    def test_idle_jobs_go_after_eight_days_or_keep_days(self):
        self.store.log(row(self.now - 9 * DAY, job="idle"))
        self.store.log(row(self.now - 7 * DAY, job="week"))
        self.store.log(row(self.now - 60, job="-"))         # no job: no cap, no total
        self.store.flush()
        self.assertEqual(self.jobs(), {"idle", "week"})
        self.assertEqual(prune(self.db, 0.5, now=self.now)["agent_jobs"], 1)
        self.assertEqual(self.jobs(), {"week"})
        self.store.log(row(self.now - 20 * DAY, job="month"))
        self.store.flush()
        prune(self.db, 30, now=self.now)                     # keep_days longer than 8: kept as long as the rows
        self.assertEqual(self.jobs(), {"week", "month"})
        prune(self.db, 0, now=self.now + 365 * DAY)          # 0 = keep everything
        self.assertEqual(self.jobs(), {"week", "month"})

    def test_per_agent_and_clock_set_back(self):
        self.store.log(row(self.now - 60, agent="a"))
        self.store.log(row(self.now - 3600, agent="a"))      # an earlier start time logged later
        self.store.log(row(self.now - 60, agent="b", cost=0.5))
        self.store.flush()
        self.assertEqual(self.store.job_usage("initech", "b", "j"), (15, 0.5))
        last = sqlite3.connect(self.db).execute("SELECT last_ts FROM agent_jobs WHERE agent='a'").fetchone()[0]
        self.assertAlmostEqual(last, self.now - 60)

    def test_subscription_use_counts_tokens_not_dollars(self):
        r = row(self.now - 60, cost=0.3)
        r["billing"] = "subscription"
        self.store.log(r)
        self.store.flush()
        self.assertEqual(self.store.job_usage("initech", "a", "j"), (15, 0.0))

    def test_a_database_from_before_is_filled_once(self):
        """Every job with rows left gets its whole history (a reused job id counts what it did before; review)."""
        self.store.log(row(self.now - 30 * DAY, job="long"))
        self.store.log(row(self.now - 1 * DAY, job="long"))
        self.store.log(row(self.now - 20 * DAY, job="old"))
        sub = row(self.now - 60, job="long", cost=1.0)
        sub["billing"] = "subscription"
        self.store.log(sub)
        self.store.flush()
        self.store.close()
        c = sqlite3.connect(self.db)
        c.execute("DROP TABLE agent_jobs")
        c.commit()
        c.close()
        self.store = Store(self.db)
        self.assertEqual(self.jobs(), {"long", "old"})
        self.assertEqual(self.store.job_usage("initech", "a", "old"), (15, 0.01))
        self.assertEqual(self.store.job_usage("initech", "a", "long"), (45, 0.02))
        self.store.log(row(self.now, job="long"))
        self.store.flush()
        self.store.close()
        self.store = Store(self.db)                          # a second start doesn't fill again
        self.assertEqual(self.store.job_usage("initech", "a", "long")[0], 60)


if __name__ == "__main__":
    unittest.main()
