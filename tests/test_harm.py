# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""gw.harm: `gw.report --harm`, per agent from the proxy's log: Warden's own time, queue waits, refusals and failed
requests by cause (initech, Oct 15: the report proves no harm before it shows savings)."""
import os
import shutil
import sqlite3
import tempfile
import unittest

from gw import harm, report


class HarmSectionTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.path = os.path.join(d, "gw.db")
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE requests(ts REAL, tenant TEXT, agent TEXT, job TEXT, model TEXT, rules TEXT, "
                        "overhead_ms REAL, status INT, error TEXT, input INT, cache_read INT, cache_write INT, "
                        "output INT, cost_usd REAL, baseline_usd REAL)")
        rows = [
            ("a", "trim:10,queued:2.500", 2504.0, 200, None),     # 4 ms of its own, 2.5 s held on purpose
            ("a", "", 8.0, 200, None),
            ("a", "cache_hit", 0.5, 200, None),                   # never reached the provider: not timed
            ("a", "blocked:agent_hour", 0.4, 429, "blocked: hour limit"),
            ("a", "loop_halt", 0.6, 400, "halted: same calls"),
            ("a", "", 1.0, 500, "internal error: KeyError"),
            ("a", "queued:0.750", 750.0, 499, "agent closed the connection while held in the queue"),
            ("a", "", 30000.0, 499, "agent closed the connection"),
            ("a", "", 2.0, 502, "upstream connection error: ClientPayloadError"),
            ("a", "", 3.0, 529, "upstream 529: overloaded"),
            ("a", "", 3.0, 529, "upstream 529: overloaded again"),
            ("a", "", 3.0, 500, "upstream 500: Internal server error"),   # the provider's 500, not Warden's
            ("a", "websocket_refused:/v1/responses", 0.9, 426, "WebSocket not relayed; the agent can use HTTPS"),
            ("b", "", 1.0, 200, None)]
        self.db.executemany("INSERT INTO requests(ts, tenant, agent, job, model, rules, overhead_ms, status, error, "
                            "input, cache_read, cache_write, output, cost_usd) VALUES (?, 'initech', ?, 'j', 'm', ?, ?, ?, "
                            "?, 1, 0, 0, 1, 0)", [(100.0 + i, *r) for i, r in enumerate(rows)])
        self.db.execute("INSERT INTO requests(ts, tenant, agent, job, model, rules, overhead_ms, status, error, "
                        "input, cache_read, cache_write, output, cost_usd) "
                        "VALUES (5, 'initech', 'old', 'j', 'm', '', 99, 500, 'internal error: before the period', "
                        "0, 0, 0, 0, 0)")
        self.db.commit()

    def test_per_agent_time_waits_refusals_and_causes(self):
        text = "\n".join(harm.section(self.db, 50, 1000))
        self.assertIn("initech/a: Warden's own time per forwarded request (7): median 3.0 ms, worst 8.0 ms; "
                      "queue waits 2 (total 3.2 s, longest 2.5 s)", text)
        self.assertIn(harm.OWN_TIME_NOTE, text)   # streamed answers: the logged sum isn't the agent's added wait
        self.assertIn("refused 2 (blocked:agent_hour x1, loop_halt x1); failed requests: "
                      "Warden: Warden internal error x1, the agent gave up in Warden's queue x1; "
                      "possibly Warden (check by hand): dropped stream (502) x1, the agent hung up (499) x1; "
                      "provider/network: HTTP 500 x1, HTTP 529 x2; WebSocket upgrades answered 426 by Warden "
                      "(the agent switches to HTTPS) x1", text)
        self.assertNotIn("HTTP 426", text)
        self.assertIn("initech/b: Warden's own time per forwarded request (1): median 1.0 ms, worst 1.0 ms; "
                      "queue waits 0\n      refused 0; failed requests: none", text)
        self.assertNotIn("initech/old", text)             # outside the period

    def test_empty_period(self):
        self.assertEqual(harm.section(self.db, 2000, 3000)[-1], "  no requests in this period")

    def test_report_flag(self):
        plain = report.report(self.path, None, 0.25, now=1000)      # from ts 100: the "old" row is outside
        self.assertNotIn("hurt production", plain)
        with_harm = report.report(self.path, None, 0.25, now=1000, harm=True)
        self.assertTrue(with_harm.startswith(plain))
        self.assertIn("Does Gorilla Warden hurt production?", with_harm)
        self.assertIn("initech/a: Warden's own time", with_harm)
        self.assertNotIn("initech/old", with_harm)

    def test_old_log_without_timing_column(self):
        # a copy without the column (ALTER TABLE ... DROP COLUMN needs SQLite 3.35)
        self.db.execute("CREATE TABLE old AS SELECT ts, tenant, agent, rules, status, error FROM requests")
        self.db.execute("DROP TABLE requests")
        self.db.execute("ALTER TABLE old RENAME TO requests")
        text = "\n".join(harm.section(self.db, 50, 1000))
        self.assertIn("initech/a: Warden's own time per forwarded request (0): none logged", text)
        self.assertIn("Warden internal error x1", text)


if __name__ == "__main__":
    unittest.main()


class CauseTest(unittest.TestCase):
    def test_502_the_provider_reported_or_caused_is_the_providers(self):
        for err in ("upstream error in stream: Overloaded", "upstream error in a 200 answer: No endpoints found",
                    "upstream stream ended before the answer was finished"):
            self.assertEqual(harm.cause_of(502, err, [])[0], "provider", err)
        # a dropped connection may be Warden's own stream-size limit: still checked by hand
        self.assertEqual(harm.cause_of(502, "upstream connection error: ClientPayloadError", [])[0], "maybe")
