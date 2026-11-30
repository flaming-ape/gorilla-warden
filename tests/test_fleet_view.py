# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The fleet view's boxes (initech, Nov 1): each agent in exactly one box, the worst that applies; a stop is held until
the agent's next request that goes through; the counts add up to the total. The alert entries (initech, Nov 2, the Agent
Alert System; gw/fleetalerts.py): listed until acknowledged, also once over; recalled; a condition that comes back after
it was acknowledged and had ended is a new entry."""
import os
import shutil
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.events import EventHub
from gw.fleetalerts import RECALL_S, FleetAlerts
from gw.registry import Registry
from gw.store import Store
from gw.ui import FLEET_ROWS, FLEET_VIEW_FROM, UI, make_ui_app
from gw.vault import Vault
from tests import clock, uiauth

H = {"X-GW-UI": "1"}

NEAR = "agent initech/n used 85% of the 1-hour token limit (850 of 1,000 tokens in the last hour)"


class FleetViewTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "f.db"))
        self.store = Store(self.cfg.db)
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.hub = EventHub()
        self.ui = UI(self.cfg, self.reg, self.hub)
        self.addCleanup(self.ui.db.close)
        self.now = int(time.time() // 60) * 60 + 30.0
        clock.skip_near_midnight(self, 330, 30)    # rows from now-300 (now up to 30 s ahead): all today

    def log(self, ts, agent, status=200, rules="", error=None, cost=0.003):
        self.store.log({"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": "", "model": "claude-sonnet-5-5",
                        "status": status, "input": 100, "cache_read": 0, "cache_write": 0, "output": 0,
                        "cost_usd": cost, "baseline_usd": cost, "rules": rules, "error": error, "billing": "api"})

    def fleet(self):
        self.store.flush()
        return self.ui.flow_data(self.now, {"inflight": [], "agent_state": {k: dict(v) for k, v in
                                                                            self.hub.agent_state.items()},
                                            "conn_limits": {}, "storage": None, "admission": {}})["fleet"]

    def test_each_agent_in_one_box_worst_wins(self):
        n = 30
        for i in range(n):
            self.log(self.now - 300, f"g{i:02d}")
        self.log(self.now - 50, "g00", status=429, rules="blocked:agent_usd_per_day",
                 error="blocked: agent initech/g00 used $2.01 today (limit $2.00)")
        self.log(self.now - 40, "g01", status=400, rules="loop_halt", error="halted: same call 6 times")
        self.log(self.now - 30, "g02", rules="limit_warn:agent_tokens_per_hour", error="warned: over 1,000 tokens")
        self.log(self.now - 20, "g03", rules="trim:1,near_limit", error="nearing: " + NEAR)
        for s in range(3):     # provider errors: yellow; since the initech's walkthrough note 12 one error is enough
            self.log(self.now - 100 + s, "g04", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 10, "g05", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 10, "g06", status=499, error="client disconnected")     # the agent hung up: no error
        # the loop-stopped agent also passed a warn limit before: worst wins, it's in RED only
        self.log(self.now - 45, "g01", rules="limit_warn:agent_tokens_per_hour", error="warned: x")
        f = self.fleet()
        self.assertEqual((f["total"], f["show"]), (n, n > FLEET_VIEW_FROM))
        self.assertEqual([(r["key"], r["kind"]) for r in f["red"]["rows"]], [("initech/g01", "loop"), ("initech/g00", "blocked")])
        self.assertEqual([(r["key"], r["kind"]) for r in f["yellow"]["rows"]],
                         [("initech/g05", "errors"), ("initech/g03", "near"), ("initech/g02", "warn"), ("initech/g04", "errors")])
        self.assertTrue(f["yellow"]["rows"][3]["text"].startswith("3 provider errors in the last 15 minutes"))
        self.assertTrue(f["yellow"]["rows"][0]["text"].startswith("1 provider error in the last 15 minutes"))
        self.assertEqual(f["yellow"]["rows"][3]["ts"], self.now - 98)   # dated by its latest error, sorted by it
        self.assertEqual(f["red"]["n"] + f["yellow"]["n"] + f["grey"]["n"] + f["idle"]["n"] + f["green"]["n"], n)
        # working now (the initech's Nov 12 note D): only g06 sent something in the last minute; the rest are idle
        self.assertEqual((f["green"]["n"], f["idle"]["n"]), (1, n - 7))
        self.assertNotIn("errors_1h", f["green"])               # green means all good: no error count on it
        self.assertEqual(f["green"]["req_per_min"], 1)          # g06 (g05 is in caution), in the last minute

    def test_a_stop_is_held_until_a_request_goes_through(self):
        self.log(self.now - 100, "a", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.log(self.now - 100, "b", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.log(self.now - 50, "b")                              # b went through later: back to green
        self.log(self.now - 40, "c", rules="limit_warn:x", error="warned: x")
        self.log(self.now - 30, "c", status=529, error="upstream 529: Overloaded")   # a failure doesn't clear it
        f = self.fleet()
        self.assertEqual([r["key"] for r in f["red"]["rows"]], ["initech/a"])
        self.assertEqual([r["key"] for r in f["yellow"]["rows"]], ["initech/c"])
        self.assertEqual(f["green"]["n"], 1)

    def test_a_stop_older_than_the_log_window_is_held_from_the_live_events(self):
        old = self.now - 3 * 3600
        for name in ("a", "b"):
            self.reg.add_agent("initech", "t", name, None, {})
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "blocked", "reason": "agent initech/a used $2.01 today (limit $2.00)", "ts": old})
        self.hub.publish({"type": "done", "id": 2, "agent": "initech/b", "connection": "c", "status": 400,
                          "outcome": "loop", "reason": "same call", "ts": old})
        self.hub.publish({"type": "done", "id": 3, "agent": "initech/b", "connection": "c", "status": 200,
                          "outcome": "ok", "reason": "", "ts": old + 60})
        f = self.fleet()
        self.assertEqual(f["red"]["n"], 1)
        self.assertEqual(f["idle"]["n"], 1)       # b went through after its stop (3 h ago: idle now, not stopped)
        # both listed until acknowledged (initech, Nov 2): b's stop marked over at its request that went through
        self.assertEqual([(r["key"], r["text"], r["cleared_ts"]) for r in f["red"]["rows"]],
                         [("initech/a", "agent initech/a used $2.01 today (limit $2.00); stopped", None),
                          ("initech/b", "same call", old + 60)])
        # a request that goes through now clears it: out of the count, still listed, marked over
        self.log(self.now - 5, "a")
        f = self.fleet()
        self.assertEqual(f["red"]["n"], 0)
        self.assertEqual([r["key"] for r in f["red"]["rows"] if r["cleared_ts"]], ["initech/a", "initech/b"])

    def test_rows_capped_newest_first(self):
        for i in range(FLEET_ROWS + 4):
            self.log(self.now - 200 + i, f"x{i:02d}", status=429, rules="blocked:agent_usd_per_day", error="blocked: l")
        f = self.fleet()
        self.assertEqual(f["red"]["n"], FLEET_ROWS + 4)
        self.assertEqual([r["key"] for r in f["red"]["rows"]],
                         [f"initech/x{i:02d}" for i in range(FLEET_ROWS + 3, 3, -1)])


    def test_repeated_errors_sorted_with_the_warnings_by_time(self):
        self.log(self.now - 200, "w", rules="limit_warn:agent_tokens_per_hour", error="warned: over")
        for s in range(3):     # errors newer than w's warning: listed above it
            self.log(self.now - 20 + s, "e", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 10, "e")     # then one went through: no "failed" state left to date the row by
        f = self.fleet()
        flow = self.ui.flow_data(self.now, {"inflight": [], "agent_state": {}, "conn_limits": {}, "storage": None,
                                            "admission": {}})
        # its latest request went through: its row isn't marked failed (the bare columns are the latest row's)
        self.assertEqual([a["problem"] for a in flow["agents"] if a["key"] == "initech/e"], [None])
        self.assertEqual([(r["key"], r["kind"], r["ts"]) for r in f["yellow"]["rows"]],
                         [("initech/e", "errors", self.now - 18), ("initech/w", "warn", self.now - 200)])

if __name__ == "__main__":
    unittest.main()


    def test_acknowledged_still_blocked_counted_not_listed(self):
        """Initech, Nov 2: acknowledged and still blocked stays in RED's count, unlisted."""
        for name in ("a", "b"):
            self.log(self.now - 100, name, status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        f = self.fleet()
        self.assertEqual((f["red"]["n"], f["red"]["listed"], f["red"]["acked"]), (2, 2, 0))
        a = next(r["id"] for r in f["red"]["rows"] if r["key"] == "initech/a")
        self.ui.fleet_alerts.ack({a})
        f = self.fleet()
        self.assertEqual((f["red"]["n"], f["red"]["listed"], f["red"]["acked"]), (2, 1, 1))
        self.assertEqual([r["key"] for r in f["red"]["rows"]], ["initech/b"])
        self.assertEqual(f["red"]["keys"], ["initech/a", "initech/b"])     # "+N more" still shows the whole box
        self.assertEqual(f["red"]["n"] + f["yellow"]["n"] + f["grey"]["n"] + f["idle"]["n"] + f["green"]["n"], f["total"])

class UsageByBoxTest(unittest.TestCase):
    """Round 2 #9 (initech, Nov 4): the Usage tab's tokens per minute in the Agent Alert System's view: three totals by
    the box each agent is in now, and every agent in the table, busiest first."""
    setUp, log = FleetViewTest.setUp, FleetViewTest.log
    def test_tokens_grouped_by_box_and_every_agent_listed(self):
        for i in range(30):
            self.log(self.now - 120, f"g{i:02d}")                  # 100 tokens each
        self.log(self.now - 110, "g05")                            # g05 the busiest
        self.ui.fleet_alerts.seen("initech/g00", "blocked", self.now - 100, "limit")
        self.ui.fleet_alerts.seen("initech/g01", "near", self.now - 100, "80%")
        self.ui.fleet_alerts.seen("initech/g02", "near", self.now - 100, "80%")
        self.store.flush()
        snap = {**self.ui._live_snap()}
        d = self.ui.live_data(self.now, snap)
        self.assertEqual({k: sum(v) for k, v in d["groups"].items()}, {"red": 100, "yellow": 200, "green": 2800})
        self.assertEqual(sum(sum(s["tokens"]) for s in d["series"]), 3100)    # the per-agent view's lines + Other
        rows = self.ui.usage_agents_data(self.ui.fleet_alerts.on_now(), self.now)["rows"]
        self.assertEqual(len(rows), 30)
        self.assertEqual((rows[0]["key"], rows[0]["tokens_60m"]), ("initech/g05", 200))
        self.assertEqual({r["key"]: r["box"] for r in rows if r["box"] != "green"},
                         {"initech/g00": "red", "initech/g01": "yellow", "initech/g02": "yellow"})
        # over: back in the normal total
        self.ui.fleet_alerts.ended("initech/g00", self.now - 50)
        self.assertNotIn("initech/g00", self.ui.fleet_alerts.on_now())


class FleetAlertsTest(unittest.TestCase):
    """The alert entries on their own (gw/fleetalerts.py)."""
    def setUp(self):
        self.t = 1_000_000.0
        self.book = FleetAlerts(clock=lambda: self.t)

    def ev(self, agent, outcome, ts, reason="", near=None):
        self.book.on_event({"type": "done", "agent": agent, "outcome": outcome, "ts": ts, "reason": reason,
                            "near": near})

    def rows(self, box="red"):
        return [(e["agent"], e["kind"], e["cleared_ts"]) for e in self.book.listed()[box]]

    def test_listed_until_acknowledged_also_once_over(self):
        self.ev("initech/a", "blocked", self.t - 50, "limit")
        self.ev("initech/a", "ok", self.t - 10)                     # went through: over, still listed
        self.assertEqual(self.rows(), [("initech/a", "blocked", self.t - 10)])
        self.assertEqual(self.book.ack(), 1)
        self.assertEqual(self.rows(), [])
        self.assertEqual([(e["agent"], e["acked_ts"]) for e in self.book.recall()], [("initech/a", self.t)])

    def test_still_on_after_acknowledging_stays_unlisted(self):
        self.ev("initech/a", "blocked", self.t - 50, "limit")
        self.book.ack()
        for s in range(5):                                       # the agent keeps trying: the same condition
            self.ev("initech/a", "blocked", self.t - 40 + s, "limit")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.book.acked_on(), {("initech/a", "blocked")})

    def test_back_after_acknowledged_and_over_is_a_new_entry(self):
        self.ev("initech/a", "loop", self.t - 50, "same call")
        first = self.book.listed()["red"][0]["id"]
        self.book.ack()
        self.ev("initech/a", "ok", self.t - 40)
        self.ev("initech/a", "loop", self.t - 30, "same call again")
        new = self.book.listed()["red"]
        self.assertEqual([(e["agent"], e["text"], e["cleared_ts"]) for e in new], [("initech/a", "same call again", None)])
        self.assertGreater(new[0]["id"], first)
        self.assertEqual(len(self.book.recall()), 1)              # the first one, recallable

    def test_back_before_acknowledged_is_the_same_entry_on_again(self):
        self.ev("initech/a", "blocked", self.t - 50)
        self.ev("initech/a", "ok", self.t - 40)
        self.ev("initech/a", "blocked", self.t - 30)
        self.assertEqual(self.rows(), [("initech/a", "blocked", None)])

    def test_an_older_request_answered_after_a_newer_stop_doesnt_end_it(self):
        # requests in parallel: one sent before the block finishes after it (events arrive in end order)
        self.ev("initech/a", "blocked", self.t - 20, "limit")
        self.ev("initech/a", "ok", self.t - 30)
        self.assertEqual(self.rows(), [("initech/a", "blocked", None)])

    def test_a_late_reading_of_an_over_condition_changes_nothing(self):
        self.ev("initech/a", "blocked", self.t - 50)
        self.ev("initech/a", "ok", self.t - 40)
        self.book.ack()
        self.book.reconcile({"initech/a": ("blocked", self.t - 50, "limit")}, self.t)   # the log, behind the events
        self.assertEqual(self.rows(), [])

    def test_acknowledge_some(self):
        for i, a in enumerate(("initech/a", "initech/b", "initech/c")):
            self.ev(a, "warn", self.t - 30 + i, "over")
        ids = [e["id"] for e in self.book.listed()["yellow"]]
        self.assertEqual(self.book.ack({ids[0]}), 1)            # newest first: initech/c
        self.assertEqual([a for a, _, _ in self.rows("yellow")], ["initech/b", "initech/a"])
        self.assertEqual(self.book.ack({ids[0]}), 0)            # twice: nothing more

    def test_nearing_and_repeated_errors(self):
        self.ev("initech/n", "ok", self.t - 20, near="85% of the limit")
        self.book.reconcile({"initech/e": ("errors", self.t - 5, "3 provider errors")}, self.t)
        self.assertEqual(self.rows("yellow"), [("initech/e", "errors", None), ("initech/n", "near", None)])
        self.t += 60                                             # the errors aren't counted any more
        self.book.reconcile({}, self.t)
        self.assertEqual([c for a, k, c in self.rows("yellow") if a == "initech/e"], [self.t])

    def test_recent_event_not_called_over_while_the_log_catches_up(self):
        self.ev("initech/a", "blocked", self.t - 2)
        self.book.reconcile({}, self.t)                          # its row isn't in the log yet
        self.assertEqual(self.rows(), [("initech/a", "blocked", None)])

    def test_kept_across_restarts_and_cleared(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        db = os.path.join(d, "a.db")
        book = FleetAlerts(db=db, clock=lambda: self.t)
        book.on_event({"type": "done", "agent": "initech/a", "outcome": "blocked", "ts": self.t - 9, "reason": "r"})
        book.on_event({"type": "done", "agent": "initech/b", "outcome": "loop", "ts": self.t - 8, "reason": "s"})
        book.ack({book.listed()["red"][0]["id"]})                 # initech/b
        book.close()
        again = FleetAlerts(db=db, clock=lambda: self.t)
        self.addCleanup(again.close)
        self.assertEqual([e["agent"] for e in again.listed()["red"]], ["initech/a"])
        self.assertEqual([e["agent"] for e in again.recall()], ["initech/b"])
        again.clear()
        again.flush()
        self.assertEqual((again.listed()["red"], again.recall()), ([], []))
        third = FleetAlerts(db=db, clock=lambda: self.t)
        self.addCleanup(third.close)
        self.assertEqual(third.listed()["red"], [])

    def test_writes_stay_bounded_when_the_writer_falls_behind(self):
        """An agent flipping between a stop and an ok request changes its entry on every request; with the writer
        thread behind, what waits for it stays one row per entry (it was one queued write per change: the
        dashboard grew without end in the Nov 4 soak), and the database ends with the entries as they are."""
        import sqlite3
        import threading
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        db = os.path.join(d, "w.db")
        book = FleetAlerts(db=db, clock=lambda: self.t)
        self.addCleanup(book.close)
        book.flush()
        hold = threading.Event()
        book._writer.submit(hold.wait, 30)                       # the writer is busy (a slow disk, a locked db)
        self.addCleanup(hold.set)
        for k in range(2500):
            ts = self.t - 5000 + 2 * k
            book.on_event({"type": "done", "agent": "initech/a", "outcome": "loop", "ts": ts, "reason": f"r{k % 3}"})
            book.on_event({"type": "done", "agent": "initech/a", "outcome": "ok", "ts": ts + 1})
        book.on_event({"type": "done", "agent": "initech/b", "outcome": "blocked", "ts": self.t - 1, "reason": "b"})
        book.ack({book.listed()["red"][-1]["id"]})
        self.assertLessEqual(book._writer._work_queue.qsize(), 2)
        hold.set()
        book.flush()
        c = sqlite3.connect(db)
        self.addCleanup(c.close)
        got = {r[0]: r[1:] for r in c.execute("SELECT id, agent, kind, text, cleared_ts, acked_ts FROM fleet_alerts")}
        want = {i: (e["agent"], e["kind"], e["text"], e["cleared_ts"], e["acked_ts"]) for i, e in book.items.items()}
        self.assertEqual(got, want)
        self.assertEqual(len(want), 2)
        book.clear()
        book.on_event({"type": "done", "agent": "initech/c", "outcome": "warn", "ts": self.t, "reason": "c"})
        book.flush()
        self.assertEqual([r[0] for r in c.execute("SELECT agent FROM fleet_alerts")], ["initech/c"])

    def test_old_acknowledged_entries_go(self):
        self.ev("initech/a", "blocked", self.t - 50)
        self.ev("initech/a", "ok", self.t - 40)
        self.book.ack()
        self.t += RECALL_S + 1
        self.ev("initech/b", "blocked", self.t)                       # any write trims
        self.assertEqual(self.book.recall(), [])
        # still listed until Reset All (the initech's load review, Nov 12, note 17), then gone
        self.assertEqual(len(self.book.items), 2)
        self.book.reset()
        self.t += 1
        self.ev("initech/c", "blocked", self.t)
        self.assertEqual(sorted(e["agent"] for e in self.book.items.values()), ["initech/b", "initech/c"])


class FleetCountsResetTest(unittest.TestCase):
    """Initech, Nov 4: the box counts are kept until Reset (acknowledging never lowers them); Reset empties both boxes,
    their counts and Recall."""
    def setUp(self):
        self.t = 1_000_000.0
        self.book = FleetAlerts(clock=lambda: self.t)

    def ev(self, agent, outcome, ts, reason="", near=None):
        self.book.on_event({"type": "done", "agent": agent, "outcome": outcome, "ts": ts, "reason": reason,
                            "near": near})

    def test_acknowledging_keeps_the_counts(self):
        self.ev("initech/a", "blocked", self.t - 50, "limit")
        self.ev("initech/b", "loop", self.t - 40, "same call")
        self.ev("initech/c", "ok", self.t - 30, near="80%")
        self.assertEqual(self.book.counts(), {"red": 2, "yellow": 1, "since": 0.0})
        self.book.ack()
        self.ev("initech/a", "ok", self.t - 20)
        self.assertEqual(self.book.counts()["red"], 2)
        self.assertEqual(self.book.unacked(), {"red": 0, "yellow": 0})
        self.ev("initech/a", "blocked", self.t - 10, "limit")          # over, acknowledged, back: a new entry counts
        self.assertEqual(self.book.counts()["red"], 3)

    def test_reset_clears_boxes_counts_and_recall(self):
        self.ev("initech/a", "blocked", self.t - 50, "limit")
        self.ev("initech/b", "loop", self.t - 40, "same call")
        self.book.ack({self.book.listed()["red"][-1]["id"]})
        self.ev("initech/c", "ok", self.t - 30, near="80%")
        self.assertEqual(len(self.book.recall()), 1)
        self.t += 5
        self.book.reset()
        self.assertEqual(self.book.counts(), {"red": 0, "yellow": 0, "since": self.t})
        self.assertEqual(self.book.listed(), {"red": [], "yellow": []})
        self.assertEqual(self.book.recall(), [])
        self.assertEqual(self.book.unacked(), {"red": 0, "yellow": 0})
        # still stopped at the reset: the same stop isn't listed again...
        self.ev("initech/a", "blocked", self.t + 1, "limit")
        self.assertEqual((self.book.listed()["red"], self.book.counts()["red"]), ([], 0))
        # ...until it is over and comes back
        self.ev("initech/a", "ok", self.t + 2)
        self.ev("initech/a", "blocked", self.t + 3, "limit")
        self.assertEqual(([e["agent"] for e in self.book.listed()["red"]], self.book.counts()["red"]), (["initech/a"], 1))

    def test_counts_and_reset_are_kept_across_restarts(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "f.db")
        b = FleetAlerts(db=path, clock=lambda: self.t)
        b.on_event({"type": "done", "agent": "initech/a", "outcome": "blocked", "ts": self.t - 5, "reason": "x"})
        b.on_event({"type": "done", "agent": "initech/b", "outcome": "warn", "ts": self.t - 4, "reason": "x"})
        b.ack()
        b.close()
        b = FleetAlerts(db=path, clock=lambda: self.t)
        self.assertEqual(b.counts(), {"red": 1, "yellow": 1, "since": 0.0})
        self.t += 10
        b.reset()
        b.close()
        b = FleetAlerts(db=path, clock=lambda: self.t)
        self.addCleanup(b.close)
        self.assertEqual((b.counts(), b.recall()), ({"red": 0, "yellow": 0, "since": self.t}, []))


class FleetAckAPITest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.hub = EventHub()
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg, self.hub)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)

    async def test_light_stays_lit_until_the_entries_are_acknowledged(self):
        # Initech, Nov 4: the caution light follows the Agent Alert System, not only the opened dashboard
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.reg.add_agent("initech", "t", "a", None, {})
        self.reg.add_agent("initech", "t2", "b", None, {})
        now = time.time()
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "blocked", "reason": "limit", "ts": now - 5})
        self.hub.publish({"type": "done", "id": 2, "agent": "initech/b", "connection": "c", "status": 200,
                          "outcome": "ok", "near": "80% of the daily limit", "ts": now - 4})
        st, body = await self.j("POST", "/api/alerts/ack", {})          # opening the dashboard
        self.assertEqual(st, 200)
        self.assertEqual((body["light"]["level"], body["light"]["fleet"]), ("warning", {"red": 1, "yellow": 1}))
        # over, not acknowledged: still lit
        self.hub.publish({"type": "done", "id": 3, "agent": "initech/a", "connection": "c", "status": 200,
                          "outcome": "ok", "ts": now - 3})
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "warning")
        red = [e["id"] for e in self.c.app["ui"].fleet_alerts.listed()["red"]]
        st, body = await self.j("POST", "/api/fleet/ack", {"ids": red})
        self.assertEqual((st, body["acknowledged"]), (200, 1))
        light = (await self.j("GET", "/api/alerts"))[1]["light"]
        self.assertEqual((light["level"], light["fleet"]), ("caution", {"red": 0, "yellow": 1}))
        self.assertEqual(body["light"], light)          # the answer carries the light after the acknowledge
        st, body = await self.j("POST", "/api/fleet/ack", {"all": True})
        self.assertEqual(st, 200)
        light = (await self.j("GET", "/api/alerts"))[1]["light"]
        self.assertEqual((light["level"], light["fleet"]), ("ok", {"red": 0, "yellow": 0}))
        self.assertEqual(body["light"], light)

    async def test_flow_snapshot_carries_the_light(self):
        # the dashboard refreshes the boxes after a stop from /api/flow; the light comes with them, so the two agree
        # at once instead of the light waiting for the next 2.5 s poll (flight rehearsal, Nov 11)
        store = Store(self.cfg.db)          # the request log the snapshot reads
        self.addCleanup(store.close)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.reg.add_agent("initech", "t", "a", None, {})
        flow = (await self.j("GET", "/api/flow"))[1]
        self.assertEqual(flow["light"]["level"], "ok")
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "blocked", "reason": "limit", "ts": time.time() - 1})
        flow = (await self.j("GET", "/api/flow"))[1]
        self.assertEqual((flow["light"]["level"], flow["light"]["fleet"]), ("warning", {"red": 1, "yellow": 0}))
        self.assertEqual(flow["light"], (await self.j("GET", "/api/alerts"))[1]["light"])

    async def test_tray_light_and_acknowledge_cover_the_entries(self):
        self.reg.add_agent("initech", "t", "a", None, {})
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "loop", "reason": "loop", "ts": time.time() - 5})
        self.c.app["ui"].alerts.ack()
        r = await self.c.get("/local/light")
        v = await r.json()
        self.assertEqual((v["level"], v["fleet"]["red"]), ("warning", 1))
        self.assertEqual((v["alert"], v["url"]), (None, "/#fleet"))
        r = await self.c.post("/local/light/ack", json={"upto": int(v["last"]), "fleet": True},
                              headers={"X-GW-Tray": "1"})
        v = await r.json()
        self.assertEqual((v["level"], v["fleet"]), ("ok", {"red": 0, "yellow": 0}))

    async def test_acknowledge_and_recall(self):
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.reg.add_agent("initech", "t", "a", None, {})
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "blocked", "reason": "limit", "ts": time.time() - 5})
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"ids": ["1"]}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"all": True}, headers={}))[0], 403)
        st, body = await self.j("POST", "/api/fleet/ack", {"all": True})
        self.assertEqual((st, body["acknowledged"], body["light"]["fleet"]), (200, 1, {"red": 0, "yellow": 0}))
        st, body = await self.j("GET", "/api/fleet/recall")
        self.assertEqual(st, 200)
        self.assertEqual([(r["key"], r["name"], r["kind"], r["text"]) for r in body["rows"]],
                         [("initech/a", "initech/a", "blocked", "limit")])     # full name (walkthrough note 10)

    async def test_reset_empties_the_boxes_and_needs_the_session(self):
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.reg.add_agent("initech", "t", "a", None, {})
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 429,
                          "outcome": "blocked", "reason": "limit", "ts": time.time() - 5})
        self.assertEqual((await self.j("POST", "/api/fleet/reset", {}, headers={}))[0], 403)
        self.assertEqual(self.c.app["ui"].fleet_alerts.counts()["red"], 1)
        self.assertEqual((await self.j("POST", "/api/alerts/ack", {}))[0], 200)          # opening the dashboard
        st, body = await self.j("POST", "/api/fleet/reset", {})
        self.assertEqual((st, body["reset"], body["light"]["level"]), (200, True, "ok"))
        self.assertEqual(self.c.app["ui"].fleet_alerts.counts()["red"], 0)
        self.assertEqual((await self.j("GET", "/api/fleet/recall"))[1]["rows"], [])


class MonitoredTileTest(unittest.TestCase):
    """Initech, Nov 5: the top tile read 997 "Active agents" (a request in the last 30 days) while the Agent Alert System
    counted 1,000 (every registered agent plus unregistered ones seen today). The tile now shows the AAS total, the
    30-day count as its note."""
    setUp, log = FleetViewTest.setUp, FleetViewTest.log
    def test_tile_total_is_the_aas_total(self):
        for i in range(4):
            self.reg.add_agent("initech", "t", f"r{i}", None, {})
        self.log(self.now - 60, "r0")
        self.log(self.now - 60, "r1")                  # r2 and r3 registered, never sent anything
        self.log(self.now - 60, "x")                   # unregistered, today
        self.log(self.now - 3 * 86400, "old")          # unregistered, three days ago: active, not in today's fleet
        f = FleetViewTest.fleet(self)
        t = self.ui.live_data(self.now, self.ui._live_snap())["tiles"]
        self.assertEqual(f["total"], 5)
        self.assertEqual(t["monitored_agents"], f["total"])
        # r2 and r3 never sent anything: not connected, not "running normally" (walkthrough note 11)
        self.assertEqual((f["grey"]["n"], f["idle"]["n"] + f["green"]["n"]), (2, 3))
        self.assertEqual(f["red"]["n"] + f["yellow"]["n"] + f["grey"]["n"] + f["idle"]["n"] + f["green"]["n"],
                         t["monitored_agents"])
        self.assertEqual(t["active_agents"], 4)        # r0, r1, x, old: a different count, shown as the note
