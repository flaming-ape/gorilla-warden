# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's Oct 19 hands-on finding 4b, the alert half: an agent with a dollar limit that uses a model with no price
(its requests count as $0, so the dollar limit can't count them) lights the caution light yellow, once a day per
agent and model."""
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import alerts, config
from gw.proxy import ENGINE, STORE, make_app as proxy_app
from tests.test_alerts import FakeReg, done
from tests.test_guard import BODY, KEY


class BookPriceTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.book = alerts.AlertBook(FakeReg(), clock=lambda: self.now)
        self.addCleanup(self.book.close)

    def ev(self, agent="t/a", model="gpt-9", outcome="ok"):
        return self.book.on_event({**done(agent=agent, outcome=outcome), "unpriced": model})

    def test_yellow_once_a_day_per_agent_and_model(self):
        self.ev()
        a = self.book.recent(1)[0]
        self.assertEqual((a["kind"], a["title"], a["agent"]), ("price", "No price for a model", "t/a"))
        self.assertEqual(a["text"], '"a" (owner "t") used gpt-9, which has no price: its requests count as $0, so its dollar '
                                    "limit can't count them. Its token limits still apply.")
        self.assertEqual(self.book.light()["level"], "caution")
        self.ev()
        self.assertEqual(len(self.book.recent()), 1)          # the next request: no second alert
        self.ev(model="gpt-10")
        self.ev(agent="t/b")
        self.assertEqual(len(self.book.recent()), 3)          # another model, another agent: their own
        self.now += alerts.QUIET_S["price"]
        self.ev()
        self.assertEqual(len(self.book.recent()), 4)

    def test_a_warn_mode_limit_alerts_as_well(self):
        got = self.ev(outcome="warn")
        self.assertEqual(got["kind"], "limit")
        self.assertEqual(sorted(a["kind"] for a in self.book.recent()), ["limit", "price"])

    def test_not_on_a_refused_or_failed_request(self):
        for o in ("blocked", "loop", "error"):
            self.ev(outcome=o)
        self.assertNotIn("price", [a["kind"] for a in self.book.recent()])

    def test_long_names_stay_within_the_line(self):
        self.ev(agent="team/" + "x" * 60, model="m" * 80)
        self.assertLessEqual(len(self.book.recent(1)[0]["text"]), alerts.MAX_REASON)

    def test_can_be_turned_off(self):
        alerts.save_settings(self.book.reg, True, [k for k in alerts.KINDS if k != "price"])
        self.book.changed()
        self.ev()
        self.assertEqual(self.book.recent(), [])

    def test_a_new_kind_starts_on_for_settings_saved_before_it(self):
        self.book.reg.set_setting("alerts_kinds_off", '["nearing"]')     # saved by a version without "price"
        self.book.changed()
        self.assertIn("price", self.book.settings()["kinds"])


class ProxyPriceTest(unittest.IsolatedAsyncioTestCase):
    """The proxy names the model in the request's "done" event only when the agent has a dollar limit."""
    async def start(self, agents: dict):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        self.addAsyncCleanup(self.fake.close)
        up = f"http://127.0.0.1:{self.fake.port}"
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "g.db"), test_mode=True, upstreams={"openai": up, "anthropic": up})
        cfg.agents = {k: config.AgentCfg(**v) for k, v in agents.items()}
        self.app = proxy_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def dones(self, agent="a", priced=False):
        q = self.app[ENGINE].hub.subscribe()
        with mock.patch("gw.proxy.price_of", lambda m: None) if not priced else mock.patch.dict({}):
            r = await self.client.post(f"/t/initech/team/{agent}/v1/messages", json=BODY,
                                       headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"})
            await r.read()
        self.app[STORE].flush()
        self.assertEqual(r.status, 200)
        return [ev for ev in (q.get_nowait() for _ in range(q.qsize())) if ev.get("type") == "done"]

    async def test_dollar_limits_name_the_model(self):
        await self.start({"initech/a": {"max_usd_per_day": 5.0}, "initech/b": {"max_job_cost_usd": 1.0},
                          "initech/c": {"on_limit": "block", "max_usd_per_hour": 1.0}})
        for agent in ("a", "b", "c"):
            (ev,) = await self.dones(agent)
            self.assertEqual(ev.get("unpriced"), BODY["model"], agent)

    async def test_nothing_without_a_dollar_limit_or_with_a_price(self):
        await self.start({"initech/a": {"max_usd_per_day": 5.0}, "initech/t": {"max_tokens_per_day": 10_000}})
        (ev,) = await self.dones("t")
        self.assertNotIn("unpriced", ev)
        (ev,) = await self.dones("a", priced=True)
        self.assertNotIn("unpriced", ev)


if __name__ == "__main__":
    unittest.main()
