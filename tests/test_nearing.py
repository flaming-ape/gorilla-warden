# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The caution light's "nearing a cap" (docs/beta-ui-list.md item 4): a request that goes through at 80% or more
of a limit set to stop lights the light yellow, once per agent per quiet period; warn-mode limits don't."""
import os
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import alerts, config, guard
from gw.proxy import ENGINE, STORE, make_app as proxy_app
from tests.test_alerts import FakeReg, done
from tests.test_guard import BODY, KEY


class FakeStore:
    """guard's reads: (tokens, usd, requests) per window, job usage, and the minutes for Retry-After."""
    def __init__(self, hour=(0, 0.0), day=(0, 0.0), job=(0, 0.0), tenant=None):
        self.hour, self.day, self.job, self.tenant = hour, day, job, tenant

    def window(self, tenant, agent, since, now):
        if agent is None and self.tenant is not None:
            return (*self.tenant, 0)
        return (*(self.hour if now - since <= guard.HOUR else self.day), 0)

    def job_usage(self, tenant, agent, job):
        return self.job

    def window_minutes(self, tenant, agent, since, now):
        return []


def check(store, job="j1", tc=None, **agent):
    near = []
    # a priced model: a stop-mode dollar limit refuses one with no price before any limit is read (initech, Nov 2)
    found = guard.check(store, "initech", "a", job, "claude-sonnet-5-5", 1000.0, config.AgentCfg(**agent),
                        tc or config.TenantCfg(), near=near)
    return found, near


class GuardNearTest(unittest.TestCase):
    def test_at_and_under_the_threshold(self):
        _, near = check(FakeStore(hour=(800, 0.0)), on_limit="block", max_tokens_per_hour=1000)
        self.assertEqual(near, ['"a" (owner "initech") used 80% of the 1-hour token limit (800 of 1,000 tokens in the last hour)'])
        _, near = check(FakeStore(hour=(799, 0.0)), on_limit="block", max_tokens_per_hour=1000)
        self.assertEqual(near, [])

    def test_past_the_limit_is_a_block_not_a_near(self):
        found, near = check(FakeStore(hour=(1000, 0.0)), on_limit="block", max_tokens_per_hour=1000)
        self.assertEqual(([d.action for d in found], near), (["block"], []))

    def test_just_under_reads_99_not_100(self):
        _, near = check(FakeStore(day=(0, 9.99)), on_limit="block", max_usd_per_day=10.0)
        self.assertEqual(near, ['"a" (owner "initech") used 99% of the 24-hour spend limit ($9.99 of $10.00 in the last 24 hours)'])

    def test_warn_mode_and_zero_limits_report_nothing(self):
        found, near = check(FakeStore(hour=(900, 0.0)), max_tokens_per_hour=1000)      # warn is the default
        self.assertEqual((found, near), ([], []))
        found, near = check(FakeStore(), on_limit="block", max_tokens_per_hour=0)     # 0 stops everything
        self.assertEqual(([d.action for d in found], near), (["block"], []))

    def test_job_and_owner_limits(self):
        _, near = check(FakeStore(job=(0, 0.45)), on_limit="block", max_job_cost_usd=0.5)
        self.assertEqual(near, ['job "j1" of "a" (owner "initech") used 90% of the spend limit ($0.45 of $0.50)'])
        _, near = check(FakeStore(job=(950, 0.0)), job="-", on_limit="block", max_job_tokens=1000)
        self.assertEqual(near, [])                                                     # no job: no job limit
        _, near = check(FakeStore(tenant=(85, 0.0)), on_limit="block",
                        tc=config.TenantCfg(max_tokens_per_hour=100))
        self.assertEqual(near, ['all of owner "initech"\'s agents together used 85% of the 1-hour token limit '
                                "(85 of 100 tokens in the last hour)"])

    def test_without_a_list_nothing_changes(self):
        found = guard.check(FakeStore(hour=(900, 0.0)), "initech", "a", "j1", "m", 1000.0,
                            config.AgentCfg(on_limit="block", max_tokens_per_hour=1000), config.TenantCfg())
        self.assertEqual(found, [])


class BookNearTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.book = alerts.AlertBook(FakeReg(), clock=lambda: self.now)
        self.addCleanup(self.book.close)

    def near(self, agent="t/a", outcome="ok"):
        ev = done(agent=agent, outcome=outcome)
        ev["near"] = f"{alerts.agent_words(agent)} used 85% of the 1-hour token limit (850 of 1,000 tokens in the last hour)"
        return self.book.on_event(ev)

    def test_yellow_once_per_agent_per_hour(self):
        a = self.near()
        self.assertEqual((a["kind"], a["title"]), ("nearing", "Nearing a limit"))
        self.assertEqual(a["text"], '"a" (owner "t") used 85% of the 1-hour token limit (850 of 1,000 tokens in the '
                                    "last hour). Its requests stop at the limit.")
        self.assertLessEqual(len(a["text"]), alerts.MAX_REASON)
        self.assertEqual(self.book.light()["level"], "caution")
        self.assertIsNone(self.near())                       # the next request, still near: no second alert
        self.assertIsNotNone(self.near(agent="t/b"))         # another agent: its own
        self.now += alerts.QUIET_S["nearing"]
        self.assertIsNotNone(self.near())

    def test_a_shared_limit_alerts_once_not_per_agent(self):
        line = "all agents on this computer used 90% of the 24-hour spend limit ($45.00 of $50.00 in the last 24 hours)"
        got = [self.book.on_event({**done(agent=a, outcome="ok"), "near": line}) for a in ("t/a", "t/b", "t/c")]
        self.assertEqual([g is not None for g in got], [True, False, False])

    def test_a_stop_after_it_still_turns_red(self):
        self.near()
        self.book.on_event(done(outcome="blocked"))
        self.assertEqual(self.book.light()["level"], "warning")

    def test_none_after_the_agent_was_stopped(self):
        """Two proxies: a request checked at 84% can be answered after another one was refused. The light must
        not go yellow again after the user opened the stop."""
        stop = self.book.on_event(done(outcome="blocked"))
        self.book.ack(stop["id"])
        self.assertIsNone(self.near())
        self.assertEqual(self.book.light()["level"], "ok")
        self.assertIsNotNone(self.near(agent="t/b"))         # another agent isn't stopped

    def test_none_after_a_stop_even_with_stop_alerts_off(self):
        alerts.save_settings(self.book.reg, True, [k for k in alerts.KINDS if k not in ("blocked", "loop")])
        self.book.changed()
        self.assertIsNone(self.book.on_event(done(outcome="loop")))
        self.assertIsNone(self.near())

    def test_a_long_name_keeps_the_last_sentence(self):
        agent = "team-with-a-long-name/" + "x" * 30
        line = "all agents on this computer used 90% of the 24-hour spend limit ($45.00 of $50.00 in the last 24 hours)"
        a = self.book.on_event({**done(agent=agent, outcome="ok"), "near": line})
        self.assertTrue(a["text"].endswith(". Its requests stop at the limit."), a["text"])
        self.assertLessEqual(len(a["text"]), alerts.MAX_REASON)

    def test_job_limits_alert_once_per_agent_not_per_job(self):
        got = [self.book.on_event({**done(outcome="ok"), "near": f"job run-{i} of a (owner t) used 90% of the token "
                                                                  f"limit (900 of 1,000 tokens)"}) for i in range(3)]
        self.assertEqual([g is not None for g in got], [True, False, False])

    def test_only_on_requests_that_went_through(self):
        self.assertIsNone(self.near(outcome="error"))
        self.assertEqual(self.book.light()["level"], "ok")

    def test_can_be_turned_off(self):
        alerts.save_settings(self.book.reg, True, [k for k in alerts.KINDS if k != "nearing"])
        self.book.changed()
        self.assertIsNone(self.near())

    def test_a_new_kind_starts_on_for_settings_saved_before_it(self):
        self.book.reg.set_setting("alerts_kinds_off", "[]")      # saved by a version without "nearing"
        self.book.changed()
        self.assertIn("nearing", self.book.settings()["kinds"])


class ProxyNearTest(unittest.IsolatedAsyncioTestCase):
    """The proxy sends the line with the request's "done" event; the agent sees nothing different."""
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

    async def send(self, clock):
        self.app[STORE].flush()      # the limit check reads logged usage
        r = await self.client.post("/t/initech/team/a/v1/messages", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01",
                                            "X-Test-Clock": str(clock), "X-GW-Job": "j1"})
        await r.read()
        return r
    async def test_done_event_carries_near_then_the_block(self):
        # each request reserves ~600 tokens (its prompt and max_tokens in full: audit F-001) and logs 445, so
        # a request goes through at 80% only if 20% of the limit still holds its reservation: 2,670 used before the
        # 7th (81% of 3,300, and 600 more fit), 3,115 before the 8th (600 more don't)
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_hour": 3300}})
        q = self.app[ENGINE].hub.subscribe()
        statuses, headers = [], []
        for i in range(8):
            r = await self.send(clock=1000 + i)
            statuses.append(r.status)
            headers.append(r.headers.get("X-GW-Warning"))
        self.assertEqual(statuses, [200] * 7 + [429])
        self.assertEqual(headers[:7], [None] * 7)
        dones = []
        while not q.empty():
            ev = q.get_nowait()
            if ev.get("type") == "done":
                dones.append(ev)
        self.assertEqual([("near" in ev, ev["outcome"]) for ev in dones],
                         [(False, "ok")] * 6 + [(True, "ok"), (False, "blocked")])
        self.assertEqual(dones[6]["near"], '"a" (owner "initech") used 80% of the 1-hour token limit '
                                           "(2,670 of 3,300 tokens in the last hour)")
        # ...and the request's own row says so, for the Warnings tile, the events and the fleet view
        self.assertEqual([(("near_limit" in r.split(",")), e) for r, e in self.rows()],
                         [(False, None)] * 6 + [(True, "nearing: " + dones[6]["near"])]
                         + [(False, 'blocked: "a" (owner "initech") used 3,115 tokens in the last hour (the limit is 3,300); this request '
                                     "may use up to 570 more, counting the longest answer it allows (200 tokens)")])

    def rows(self):
        import sqlite3
        self.app[STORE].flush()
        db = sqlite3.connect(self.app[STORE].path)
        self.addCleanup(db.close)
        return db.execute("SELECT rules, error FROM requests ORDER BY id").fetchall()

    async def test_warn_mode_sends_no_near(self):
        await self.start({"initech/a": {"max_tokens_per_hour": 2000}})
        q = self.app[ENGINE].hub.subscribe()
        for i in range(5):
            await self.send(clock=1000 + i)
        evs = [q.get_nowait() for _ in range(q.qsize())]
        self.assertFalse(any("near" in ev for ev in evs))
        self.assertFalse(any("near_limit" in r for r, _ in self.rows()))


if __name__ == "__main__":
    unittest.main()
