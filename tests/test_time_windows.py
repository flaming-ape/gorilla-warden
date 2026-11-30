# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Time windows: when a request's usage counts against per-hour / per-day limits (probe round 21)."""
import os
import tempfile
import unittest

from gw import config, guard
from gw.store import Store


class LongRequestWindowTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.st = Store(os.path.join(d.name, "w.db"))
        self.addCleanup(self.st.close)      # runs before the directory's cleanup

    def log(self, ts, tokens, total_ms):
        self.st.log({"ts": ts, "tenant": "initech", "agent": "a", "job": "-", "status": 200, "input": tokens,
                     "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0, "total_ms": total_ms})

    def check(self, now):
        return [d.kind for d in guard.check(self.st, "initech", "a", "-", "m", now,
                                            config.AgentCfg(on_limit="block", max_tokens_per_hour=1000),
                                            config.TenantCfg())]

    def test_long_request_counts_when_it_ends(self):
        # a 70-minute answer is logged when it ends, stamped with its start: its 50k tokens were spent in the
        # last hour but used to land in a minute already out of the hour's window, so the limit never saw them
        now = 100000.0
        self.log(now - 70 * 60, 50000, 70 * 60 * 1000)
        self.st.flush()
        self.assertEqual(self.check(now), ["agent_tokens_per_hour"])
        self.assertEqual(self.st.window("initech", "a", now - 3600, now)[0], 50000)

    def test_long_request_counts_when_held(self):
        # the same while the writer holds the row (the database can't take it): the held tally agrees
        now = 100000.0
        self.st._count_held([tuple({"ts": now - 70 * 60, "tenant": "initech", "agent": "a", "job": "-", "input": 50000,
                                    "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0,
                                    "total_ms": 70 * 60 * 1000}.get(k) for k in __import__("gw.store").store.COLS)], 1)
        self.assertEqual(self.st.window("initech", "a", now - 3600, now)[0], 50000)
        self.st._count_held([], 0)


if __name__ == "__main__":
    unittest.main()
