# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Beta UI list item 7 (the initech's Oct 19 hands-on finding: 9 identical plain requests in 9 s went unremarked): an agent
that sends exactly the same request REPEAT_N times within REPEAT_S seconds, each one answered, lights the caution
light yellow with a "repeating" alert. A warning only: nothing is stopped."""
import os
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import alerts, config
from gw.proxy import ENGINE, STORE, make_app as proxy_app
from tests.test_alerts import FakeReg, done
from tests.test_guard import BODY, KEY


class BookRepeatTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.book = alerts.AlertBook(FakeReg(), clock=lambda: self.now)
        self.addCleanup(self.book.close)

    def ev(self, same="h1", agent="t/a", outcome="ok", step=1.0):
        self.now += step
        return self.book.on_event({**done(agent=agent, outcome=outcome), "same": same})

    def kinds(self):
        return [a["kind"] for a in self.book.recent()]

    def test_yellow_at_the_fifth_copy_within_a_minute(self):
        for _ in range(alerts.REPEAT_N - 1):
            self.ev()
        self.assertEqual(self.kinds(), [])
        self.ev()
        a = self.book.recent(1)[0]
        self.assertEqual((a["kind"], a["title"], a["agent"]), ("repeating", "Repeating the same request", "t/a"))
        self.assertEqual(a["text"], '"a" (owner "t") sent the same request 5 times in 60 seconds, each one answered. '
                                    "Nothing was stopped.")
        self.assertEqual(self.book.light()["level"], "caution")
        for _ in range(10):
            self.ev()
        self.assertEqual(self.kinds(), ["repeating"])          # once per quiet period, not once per copy

    def test_spread_over_more_than_a_minute_is_not_repeating(self):
        for _ in range(3 * alerts.REPEAT_N):
            self.ev(step=alerts.REPEAT_S / (alerts.REPEAT_N - 1) + 0.1)
        self.assertEqual(self.kinds(), [])

    def test_different_bodies_and_agents_are_counted_apart(self):
        for i in range(2 * alerts.REPEAT_N):
            self.ev(same=f"h{i % 2}", agent=f"t/{i % 3}")      # no (agent, body) pair reaches REPEAT_N
        self.assertEqual(self.kinds(), [])
        for i in range(3 * alerts.REPEAT_N):
            self.ev(same=f"other{i}")                           # an agent working: a new body each time
        self.assertEqual(self.kinds(), [])

    def test_failed_and_refused_copies_dont_count(self):
        # an SDK retrying a failed or refused request sends the same body again: not the agent repeating itself
        for o in ("error", "blocked", "loop", "error"):
            self.ev(outcome=o)
        for _ in range(alerts.REPEAT_N - 1):
            self.ev()
        self.assertNotIn("repeating", self.kinds())

    def test_a_warn_mode_limit_counts_and_alerts_as_well(self):
        for _ in range(alerts.REPEAT_N):
            self.ev(outcome="warn")
        self.assertEqual(sorted(set(self.kinds())), ["limit", "repeating"])

    def test_clock_set_back_doesnt_count_future_copies(self):
        for _ in range(alerts.REPEAT_N - 1):
            self.ev()
        self.now -= 3600
        self.ev()
        self.assertEqual(self.kinds(), [])

    def test_many_agent_names_stay_bounded(self):
        for i in range(30 * alerts.KEEP):
            self.ev(agent=f"t/run-{i}", step=alerts.REPEAT_S)
        self.assertLessEqual(len(self.book._seen), 10 * alerts.KEEP + 1)

    def test_copies_far_apart_among_many_other_requests_still_count(self):
        # audit F-009 (probe_repeat.py): 10 copies over ~50 s with 60 other requests between each went
        # unnoticed when only the last 200 entries were kept
        for i in range(10):
            self.ev(step=0.08)
            for j in range(60):
                self.ev(same=f"other-{i}-{j}", step=0.08)
        self.assertEqual(self.kinds(), ["repeating"])

    def test_a_very_busy_agent_name_stays_bounded(self):
        for i in range(alerts.REPEAT_MAX + 500):
            self.ev(same=f"b{i}", step=0.0001)
        order, counts = self.book._seen["t/a"]
        self.assertEqual((len(order), len(counts)), (alerts.REPEAT_MAX, alerts.REPEAT_MAX))
        self.ev(same="x", step=alerts.REPEAT_S + 1)        # all old: only the new one is kept
        order, counts = self.book._seen["t/a"]
        self.assertEqual((len(order), counts), (1, {"x": 1}))

    def test_can_be_turned_off(self):
        alerts.save_settings(self.book.reg, True, [k for k in alerts.KINDS if k != "repeating"])
        self.book.changed()
        for _ in range(alerts.REPEAT_N):
            self.ev()
        self.assertEqual(self.kinds(), [])

    def test_a_new_kind_starts_on_for_settings_saved_before_it(self):
        self.book.reg.set_setting("alerts_kinds_off", '["nearing"]')     # saved by a version without "repeating"
        self.book.changed()
        self.assertIn("repeating", self.book.settings()["kinds"])


class ProxyRepeatTest(unittest.IsolatedAsyncioTestCase):
    """The proxy puts the same short body hash in the "done" event of identical answered requests."""
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        self.addAsyncCleanup(self.fake.close)
        up = f"http://127.0.0.1:{self.fake.port}"
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "g.db"), test_mode=True, upstreams={"openai": up, "anthropic": up})
        cfg.agents = {"initech/b": config.AgentCfg(on_limit="block", max_tokens_per_day=1)}
        self.app = proxy_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def done(self, body, agent="a", browser=False):
        """The request's "done" event as the alerts get it (a listener), or as a browser's live stream does."""
        hub, seen = self.app[ENGINE].hub, []
        q = hub.subscribe()
        hub.listeners.append(seen.append)
        try:
            r = await self.client.post(f"/t/initech/team/{agent}/v1/messages", json=body,
                                       headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"})
            await r.read()
            self.app[STORE].flush()
        finally:
            hub.listeners.remove(seen.append)
            hub.unsubscribe(q)
        if browser:
            seen = [q.get_nowait() for _ in range(q.qsize())]
        (ev,) = [ev for ev in seen if ev.get("type") == "done"]
        return ev

    async def test_same_body_same_hash_other_body_other_hash(self):
        a, b = await self.done(BODY), await self.done(BODY)
        self.assertEqual(a["outcome"], "ok")
        self.assertTrue(a.get("same"))
        self.assertEqual(a["same"], b["same"])
        c = await self.done({**BODY, "max_tokens": BODY.get("max_tokens", 100) + 1})
        self.assertNotEqual(a["same"], c["same"])

    async def test_browsers_never_get_the_hash(self):
        """The fingerprint is for the alerts only: not in a browser's live stream, nor in the snapshot it loads."""
        ev = await self.done(BODY, browser=True)
        self.assertEqual(ev["outcome"], "ok")
        self.assertNotIn("same", ev)
        self.assertFalse([e for e in self.app[ENGINE].hub.recent if "same" in e])
        self.assertTrue((await self.done(BODY)).get("same"))

    async def test_no_hash_on_a_refused_request(self):
        await self.done(BODY, agent="b")          # the first request passes the 1-token day, the next is refused
        ev = await self.done(BODY, agent="b")
        self.assertEqual(ev["outcome"], "blocked")
        self.assertNotIn("same", ev)

    async def test_five_identical_requests_light_the_caution_light(self):
        book = alerts.AlertBook(FakeReg())
        self.addCleanup(book.close)
        for _ in range(alerts.REPEAT_N):
            book.on_event(await self.done(BODY))
        self.assertEqual([a["kind"] for a in book.recent()], ["repeating"])


if __name__ == "__main__":
    unittest.main()
