# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The hub outbox (plan F1): per-minute usage and limit records built from the request log, with no content
fields; nothing lost or counted twice across calls, late rows and folding."""
import json
import os
import sqlite3
import tempfile
import unittest

from gw import outbox
from gw.store import Store
from tests.test_store_writer import row

T0 = 1_800_000_000.0   # a minute boundary


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "o.db")
        self.st = Store(self.path)
        self.addCleanup(self.st.close)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)

    def log(self, *rows):
        for r in rows:
            self.st.log(r)
        self.st.flush()

    def test_usage_and_limit_records_without_content(self):
        secret = "PROMPT TEXT sk-ant-fake-123"
        self.log(row("a", ts=T0 + 1, input=100, output=10, cost_usd=0.5),
                 row("a", ts=T0 + 30, input=50, output=5, cost_usd=0.25),
                 row("a", ts=T0 + 61, status=429, input=0, output=0, cost_usd=0, rules="blocked:agent_usd_per_day",
                     error="blocked: " + secret),
                 row("b", ts=T0 + 2, rules="trim:120,limit_warn:agent_tokens_per_hour,loop_halt", error=secret))
        self.assertEqual(outbox.collect(self.db, now=T0 + 120), 4)
        recs = outbox.pending(self.db)
        self.assertNotIn(secret[:11], json.dumps(recs))
        self.assertNotIn("error", json.dumps(recs))
        usage = {(b["agent"], b["minute"]): b for _, k, b in recs if k == "usage"}
        a0 = usage[("initech/a", T0)]
        self.assertEqual((a0["requests"], a0["ok"], a0["input"], a0["output"], a0["cost_usd"]), (2, 2, 150, 15, 0.75))
        a1 = usage[("initech/a", T0 + 60)]
        self.assertEqual((a1["requests"], a1["ok"], a1["blocks"]), (1, 0, 1))
        b0 = usage[("initech/b", T0)]
        self.assertEqual((b0["warnings"], b0["loops"], b0["blocks"]), (1, 1, 0))
        rules = sorted(b["rule"] for _, k, b in recs if k == "limit")
        self.assertEqual(rules, ["blocked:agent_usd_per_day", "limit_warn:agent_tokens_per_hour", "loop_halt"])
        for _, k, b in recs:
            self.assertEqual(set(b), set(outbox.FIELDS[k]))
        seqs = [s for s, _, _ in recs]
        self.assertEqual(len(set(seqs)), len(seqs))
        self.assertGreater(min(seqs), 4)   # one sequence with the request rows (1-4)

    def test_late_rows_add_a_delta_never_recount(self):
        self.log(row("a", ts=T0 + 1, input=10, output=0))
        outbox.collect(self.db, now=T0 + 120)
        self.assertEqual(outbox.collect(self.db, now=T0 + 130), 0)     # nothing new: nothing added
        self.log(row("a", ts=T0 + 2, input=5, output=0))                # logged late, same minute
        outbox.collect(self.db, now=T0 + 140)
        recs = [b for _, k, b in outbox.pending(self.db) if k == "usage"]
        self.assertEqual([b["input"] for b in recs], [10, 5])

    def test_ack_and_fold(self):
        old = T0 - outbox.FOLD_AFTER_S - 7200
        self.log(row("a", ts=old + 1, input=1, output=0), row("a", ts=old + 61, input=2, output=0))
        outbox.collect(self.db, now=old + 120)          # collected then, never confirmed
        self.log(row("a", ts=T0, input=4, output=0))
        outbox.collect(self.db, now=T0 + 60)
        recs = outbox.pending(self.db)
        self.assertEqual(len(recs), 3)
        self.assertEqual(outbox.ack(self.db, [recs[0][0]]), 1)    # the hub got the first one
        self.assertEqual(outbox.fold(self.db, now=T0 + 60), 1)
        second = recs[1][0]
        recs = outbox.pending(self.db)
        hour = [b for _, k, b in recs if k == "usage_hour"]
        self.assertEqual([(b["input"], b["hour"], b["replaces"]) for b in hour],
                         [(2, int((old + 61) // 3600) * 3600, [[second, second]])])
        self.assertEqual(sorted(b["input"] for _, k, b in recs if k == "usage"), [4])

    def test_envelope_has_identity_only(self):
        self.log(row("a", ts=T0))
        outbox.collect(self.db, now=T0 + 60)
        env = outbox.envelope(self.db, outbox.pending(self.db), now=T0 + 61)
        self.assertEqual(set(env), {"protocol", "warden_id", "machine", "org", "sent", "records"})
        self.assertEqual(env["warden_id"], self.st.warden_id)

    def test_history_before_joining_stays_local(self):
        self.log(row("a", ts=T0))
        outbox.start(self.db)
        self.log(row("b", ts=T0 + 1))
        outbox.collect(self.db, now=T0 + 60)
        self.assertEqual([b["agent"] for _, k, b in outbox.pending(self.db)], ["initech/b"])

    def test_rows_after_a_prune_emptied_the_log_are_collected(self):
        """Request ids restart at 1 once a prune has emptied the table; the outbox reads by seq (review, Oct 7)."""
        from gw.store import prune
        outbox.start(self.db)
        self.log(*[row("a", ts=T0 - 10 * 86400) for _ in range(5)])
        self.assertEqual(outbox.collect(self.db, now=T0 - 10 * 86400 + 60), 5)
        prune(self.path, 3, now=T0)
        self.log(*[row("b", ts=T0) for _ in range(3)])
        self.assertEqual(outbox.collect(self.db, now=T0 + 60), 3)

    def test_build_refuses_unknown_fields(self):
        with self.assertRaises(ValueError):
            outbox.build("usage", agent="initech/a", prompt="hello")

    def test_a_damaged_row_doesnt_stop_the_outbox(self):
        # a request row with no time or a text count raised in collect (rolled back: stuck on it for good), and a
        # record body that isn't JSON raised in pending and fold
        self.log(row("a", ts=T0 + 1, input=10), row("a", ts=T0 + 2, input=20), row("a", ts=T0 + 3, input=30))
        ids = [r[0] for r in self.db.execute("SELECT id FROM requests ORDER BY id")]
        self.db.execute("UPDATE requests SET ts = NULL WHERE id = ?", (ids[0],))
        self.db.execute("UPDATE requests SET input = 'abc' WHERE id = ?", (ids[1],))
        self.assertEqual(outbox.collect(self.db, now=T0 + 60), 3)
        [(_, _, b)] = [r for r in outbox.pending(self.db) if r[1] == "usage"]
        self.assertEqual((b["requests"], b["input"]), (2, 30))
        self.db.execute("INSERT INTO outbox(seq, kind, ts, body, created) VALUES(9999, 'usage', 0, '{cut', 0)")
        # JSON, but a name missing or not text: a KeyError or TypeError in fold, rolled back, stuck there for good
        for seq, b in ((9997, {"minute": T0, "requests": 5}), (9998, {"minute": T0, "agent": ["x"], "requests": 5})):
            self.db.execute("INSERT INTO outbox(seq, kind, ts, body, created) VALUES(?, 'usage', 0, ?, 0)",
                            (seq, json.dumps(b)))
        self.assertEqual(len(outbox.pending(self.db)), 3)
        self.assertEqual(outbox.fold(self.db, now=T0 + outbox.FOLD_AFTER_S + 120), 4)
        [(_, k, h)] = outbox.pending(self.db)
        self.assertEqual((k, h["requests"], h["input"]), ("usage_hour", 2, 30))


if __name__ == "__main__":
    unittest.main()
