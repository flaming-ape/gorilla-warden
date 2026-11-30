# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, limits
from gw.proxy import ENGINE, STORE, make_app as proxy_app
from tests.waits import async_until

KEY = "fake-guard-test"
BODY = {"model": "claude-sonnet-5-5", "max_tokens": 200,
        "messages": [{"role": "user", "content": "hello " * 200}]}  # ~200 input tokens


# headers real Claude Code 2.1.286 sends on a Pro/Max login (captured 2026-10-04; the token itself not recorded)
CLAUDE_CODE = {"anthropic-beta": "oauth-2025-04-20", "User-Agent": "claude-cli/2.1.286 (external, sdk-cli)", "x-app": "cli"}


class GuardTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, agents: dict, tenants: dict | None = None, trim=False, subs=True, machine=None):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "g.db")
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": up, "anthropic": up}, trim=trim)
        cfg.allow_subscriptions = subs   # these tests exercise subscription detection
        cfg.agents = {k: config.AgentCfg(**v) for k, v in agents.items()}
        cfg.tenants = {k: config.TenantCfg(**v) for k, v in (tenants or {}).items()}
        cfg.machine = config.TenantCfg(**(machine or {}))
        self.app = proxy_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def send(self, agent="a", body=BODY, clock=1000.0, job="j1", extra=None, tenant="initech"):
        self.app[STORE].flush()
        r = await self.client.post(f"/t/{tenant}/team/{agent}/v1/messages", json=body,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01",
                                            "X-Test-Clock": str(clock), "X-GW-Job": job, **(extra or {})})
        await r.read()
        return r

    def rows(self, sql):
        self.app[STORE].flush()
        return sqlite3.connect(self.db).execute(sql).fetchall()

    async def test_warn_mode_never_blocks(self):
        await self.start({"initech/a": {"max_tokens_per_hour": 100}})
        r1 = await self.send()
        r2 = await self.send(clock=1001)
        self.assertEqual((r1.status, r2.status), (200, 200))
        self.assertIsNone(r1.headers.get("X-GW-Warning"))
        self.assertIn("the limit is 100", r2.headers.get("X-GW-Warning"))
        self.assertIn(("limit_warn:agent_tokens_per_hour",), self.rows("SELECT rules FROM requests"))

    async def test_new_agent_over_the_agent_limit_is_final(self):
        # an install with an agent count limit: a new agent's 403 is final, it only clears when a person removes one
        await self.start({})
        self.assertEqual((await self.send(agent="a")).status, 200)
        self.app[ENGINE].limits = limits.Limits(max_agents=1)
        r = await self.send(agent="b", clock=1001)
        self.assertEqual((r.status, r.headers.get("x-should-retry")), (403, "false"))
        self.assertEqual((await self.send(agent="a", clock=1002)).status, 200)   # the running agent is unaffected

    async def test_block_mode_and_window_rolls(self):
        # one request reserves its prompt and its longest possible answer (~600 tokens) and logs ~445: a limit that
        # fits one request, not two (initech, Nov 2: stop mode reserves max_tokens in full)
        await self.start({"initech/a": {"max_tokens_per_hour": 700, "on_limit": "block"}})
        self.assertEqual((await self.send()).status, 200)
        r = await self.send(clock=1010)
        self.assertEqual(r.status, 429)
        # per-minute totals: request at t=1000 sits in minute [960, 1020), so retry once that minute ages out
        self.assertEqual(int(r.headers["Retry-After"]), 1020 + 3600 - 1010 + 1)
        # past the 60 s the official SDKs wait: told not to retry, else they retry at once (twice)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertEqual((await self.send(agent="other", clock=1010)).status, 200)  # other agents unaffected
        self.assertEqual((await self.send(clock=1020 + 3600 + 1)).status, 200)      # once the minute aged out: allowed
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests WHERE status=429")[0][0], 1)

    async def test_limit_about_to_clear_may_be_retried(self):
        """A block that clears within the SDKs' 60 s wait keeps their retry: Retry-After, no x-should-retry."""
        await self.start({"initech/a": {"max_tokens_per_hour": 700, "on_limit": "block"}})
        await self.send()
        r = await self.send(clock=1020 + 3600 - 30)
        self.assertEqual((r.status, int(r.headers["Retry-After"])), (429, 31))
        self.assertNotIn("x-should-retry", r.headers)

    async def test_model_allowlist_blocks_even_in_warn_mode(self):
        await self.start({"initech/a": {"allowed_models": ["claude-haiku-4-5"]}})
        r = await self.send()
        self.assertEqual(r.status, 403)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertEqual((await self.send(body={**BODY, "model": "claude-haiku-4-5"})).status, 200)
        r = await self.send(body={**BODY, "model": "claude-haiku-4-5-20251001"})
        self.assertNotEqual(r.status, 403)  # dated snapshot of an allowed model is allowed

    async def test_job_cap(self):
        await self.start({"initech/a": {"max_job_tokens": 700, "on_limit": "block"}})
        await self.send(job="big")
        r = await self.send(job="big", clock=1001)
        self.assertEqual(r.status, 400)
        msg = (await r.json())["error"]["message"]
        self.assertIn('job "big" of "a" (owner "initech") used', msg)
        self.assertIn("Don't retry: stop this job and ask a human.", msg)
        self.assertTrue(msg.endswith("\nAdvanced: a smaller max_tokens reserves less."))   # the setting, last
        self.assertEqual((await self.send(job="small", clock=1001)).status, 200)

    async def test_tenant_cap_spans_agents(self):
        # one request reserves ~$0.0028 (its prompt and a 200-token answer at Sonnet 5.5's rates) and logs ~$0.0012:
        # a limit that fits one request, not two
        await self.start({"initech/*": {"on_limit": "block"}}, {"initech": {"max_usd_per_day": 0.0035}})
        await self.send(agent="a")
        self.assertEqual((await self.send(agent="b", clock=1001)).status, 429)
        self.assertEqual((await self.send(agent="b", clock=1001, tenant="acme")).status, 200)

    async def test_machine_cap_spans_tenants(self):
        """[machine] caps count every tenant on this Warden (plan F1: limits at agent and machine level)."""
        await self.start({"*/*": {"on_limit": "block"}}, machine={"max_tokens_per_hour": 1100})
        self.assertEqual((await self.send(agent="a", tenant="initech")).status, 200)          # ~445 tokens
        self.assertEqual((await self.send(agent="b", tenant="acme", clock=1001)).status, 200)
        r = await self.send(agent="c", tenant="other", clock=1002)
        self.assertEqual(r.status, 429)
        self.assertIn("all agents on this computer used", (await r.json())["error"]["message"])
        self.assertTrue(r.headers.get("Retry-After"))
        # the limit by name and the request's largest cost are kept for the dashboard's Resume (initech, Nov 12)
        self.assertIn(("blocked:budget_in_flight,over:machine_tokens_per_hour,need:570",),
                      self.rows("SELECT rules FROM requests WHERE status=429"))
        self.assertEqual((await self.send(agent="c", tenant="other", clock=1000 + 3700)).status, 200)

    async def test_machine_cap_warns_by_default(self):
        await self.start({}, machine={"max_tokens_per_hour": 1})
        await self.send()
        r = await self.send(clock=1001)
        self.assertEqual(r.status, 200)
        self.assertIn("all agents on this computer used", r.headers["X-GW-Warning"])

    async def test_job_dollar_cap_ignores_subscription_use(self):
        """Subscription use fills no dollar cap (store.billed_usd), the per-job one included: it was summed from the
        log's API-equivalent cost, so a subscription agent's job was refused with 400 after its first request."""
        await self.start({"initech/a": {"on_limit": "block", "max_job_cost_usd": 0.0001, "max_usd_per_day": 0.0001}})
        codes = []
        for i in range(3):
            codes.append((await self.send(extra=CLAUDE_CODE, clock=1000.0 + i)).status)
            self.app[STORE].flush()
        self.assertEqual(codes, [200, 200, 200])
        self.assertGreater(self.app[STORE].job_usage("initech", "a", "j1")[0], 0)
        self.assertEqual(self.app[STORE].job_usage("initech", "a", "j1")[1], 0.0)

    async def test_finished_subscription_request_holds_no_dollars(self):
        """A subscription request's reservation was released (or parked, while the database can't be written) with
        its API-equivalent cost: until a check's read of the log included its row, other requests saw those
        dollars against the agent's, tenant's and machine's dollar caps."""
        import asyncio
        from gw.proxy import ENGINE
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 5.0}})
        self.assertEqual((await self.send(extra=CLAUDE_CODE)).status, 200)
        self.app[STORE].flush()
        self.assertTrue(await async_until(lambda: self.app[ENGINE].adm.adm.settled))
        settled = self.app[ENGINE].adm.adm.settled
        self.assertTrue(settled)
        self.assertEqual({x[1] for v in settled.values() for x in v}, {0.0})   # tokens still held
        self.assertTrue(all(x[2] > 0 for v in settled.values() for x in v))

    async def test_subscription_detected_and_unmodified(self):
        """Subscription traffic passes through unchanged (initech, Oct 7): no trim, cache markers or routing."""
        await self.start({}, trim=True)
        body = {**BODY, "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "same\n" * 50}]}]}
        await self.send(body=body, extra=CLAUDE_CODE)
        await self.send(clock=1001)
        billing, rules = zip(*self.rows("SELECT billing, rules FROM requests ORDER BY id"))
        self.assertEqual(billing, ("subscription", "api"))
        self.assertNotIn("trim:", rules[0])
        self.assertNotIn("markers:", rules[0])
        self.assertIn("unmodified:subscription", rules[0])
        from gw.report import report
        text = report(self.db, None, 24, now=1002)
        self.assertIn("a [subscription]", text)
        self.assertIn("API-equivalent", text)
        self.assertIn("a [api]", text)

    async def test_subscription_login_unmodified_whatever_the_billing_label(self):
        """An agent labelled billing = "api" sending its own subscription login: the gate already treated it as a
        subscription, but the request was still trimmed (and open to markers, cache and routing)."""
        await self.start({"initech/a": {"billing": "api", "routing": "always"}}, trim=True)
        body = {**BODY, "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "same\n" * 50}]}]}
        await self.send(body=body, extra=CLAUDE_CODE)
        (rules,), = self.rows("SELECT rules FROM requests")
        self.assertNotIn("trim:", rules)
        self.assertIn("unmodified:subscription", rules)

    async def test_subscription_traffic_refused_by_default(self):
        """Subscription (OAuth) routing is off unless [subscriptions] enabled = true (and builds without it refuse it in any case)."""
        await self.start({}, subs=False)
        r = await self.send(extra={"anthropic-beta": "oauth-2025-04-20"})
        self.assertEqual(r.status, 403)
        self.assertIn("subscription", (await r.json())["error"]["message"])
        r = await self.client.post("/t/initech/team/a/v1/messages/count_tokens", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01",
                                            "anthropic-beta": "oauth-2025-04-20"})
        self.assertEqual(r.status, 403)                                   # pass-through routes too
        self.assertEqual((await self.send(clock=1001)).status, 200)        # API-key traffic unaffected

    async def test_subscription_refused_even_for_an_agent_labelled_api(self):
        """billing = "api" on the agent is a label for reports; it must not let a subscription login through."""
        await self.start({"initech/a": {"billing": "api"}}, subs=False)
        r = await self.send(extra={"anthropic-beta": "oauth-2025-04-20", **CLAUDE_CODE})
        self.assertEqual(r.status, 403)
        r = await self.client.post("/t/initech/team/a/v1/messages/count_tokens", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01", **CLAUDE_CODE})
        self.assertEqual(r.status, 403)
        self.assertEqual((await self.send(clock=1001)).status, 200)

    async def test_subscription_pass_through_is_claude_code_only(self):
        """The initech's beta rule: a sign-in login passes through for Claude Code only; other tools are refused."""
        await self.start({})
        r = await self.send(extra={"anthropic-beta": "oauth-2025-04-20", "User-Agent": "hermes-agent/1.0"})
        self.assertEqual(r.status, 403)
        msg = (await r.json())["error"]["message"]
        self.assertIn("only from supported programs", msg)
        self.assertIn("hermes-agent/1.0", msg)
        r = await self.client.post("/t/initech/team/a/v1/messages/count_tokens", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01",
                                            "anthropic-beta": "oauth-2025-04-20", "x-app": "cli"})
        self.assertEqual(r.status, 403)                                   # pass-through routes too; x-app alone isn't enough
        self.assertEqual((await self.send(clock=1001, extra=CLAUDE_CODE)).status, 200)
        self.assertEqual((await self.send(clock=1002, extra={"User-Agent": "hermes-agent/1.0"})).status, 200)  # API key: any client

    async def test_build_without_subscriptions_refuses_claude_code_too(self):
        """Beta and public builds leave pass-through out (initech, Oct 30; release.yml --no-subscriptions): even with
        `[subscriptions] enabled = true` and real Claude Code headers, a sign-in login is refused before it reaches
        the provider, on pass-through routes too, with the build's own message; API-key traffic is unaffected."""
        from gw import features
        self.addCleanup(setattr, features, "SUBSCRIPTIONS", features.SUBSCRIPTIONS)
        features.SUBSCRIPTIONS = False
        await self.start({})
        r = await self.send(extra=CLAUDE_CODE)
        self.assertEqual(r.status, 403)
        msg = (await r.json())["error"]["message"]
        self.assertIn("Function Awaiting Providers' Approval. Use an API key for now", msg)
        self.assertNotIn("subscription", msg.lower())                      # no subscription words (initech, Nov 12)
        self.assertNotIn("switch", msg.lower())                           # no switch to point at in this build
        self.assertIn("add the agent with an API key", msg)
        r = await self.client.post("/t/initech/team/a/v1/messages/count_tokens", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01", **CLAUDE_CODE})
        self.assertEqual(r.status, 403)
        self.assertEqual((await self.send(clock=1001, extra={"User-Agent": CLAUDE_CODE["User-Agent"]})).status, 200)
        rows = self.rows("SELECT status, billing, rules, error FROM requests ORDER BY id")
        self.assertEqual([x[:2] for x in rows], [(403, "subscription")] * 2 + [(200, "api")])   # neither forwarded
        for _, _, rules, error in rows[:2]:
            self.assertIn("blocked:subscriptions_off", rules)
            self.assertEqual(error, "refused: this version works with API keys only")

    async def test_savings_off_per_agent(self):
        await self.start({"initech/a": {"savings": False}}, trim=True)
        body = {**BODY, "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "same\n" * 50}]}]}
        await self.send(body=body)
        self.assertEqual(self.rows("SELECT rules FROM requests"), [("",)])

    async def test_other_paths_pass_through(self):
        await self.start({})
        r = await self.client.get("/t/initech/team/a/_test/health")
        self.assertEqual((r.status, json.loads(await r.read())), (200, {"fake": "TEST-ONLY"}))
        r = await self.client.post("/t/initech/team/a/v1/messages/count_tokens", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 404)  # fake has no such endpoint: upstream status is passed through
        paths = [x[0] for x in self.rows("SELECT rules FROM requests")]
        self.assertEqual(paths, ["passthrough:GET /_test/health", "passthrough:POST /v1/messages/count_tokens"])


if __name__ == "__main__":
    unittest.main()


class InFlightTest(GuardTest):
    async def test_budget_holds_under_concurrency(self):
        """S05 under concurrency in miniature: 20 agents at once against one company budget."""
        import asyncio
        await self.start({"initech/*": {"on_limit": "block"}}, {"initech": {"max_usd_per_day": 0.01}})
        await self.send(agent="warmup", clock=1000)   # teaches the per-agent estimate
        bodies = [{**BODY, "messages": [{"role": "user", "content": f"task {i} " + "hello " * 200}]} for i in range(20)]
        rs = await asyncio.gather(*(self.send(agent=f"a{i}", body=b, clock=1001) for i, b in enumerate(bodies)))
        cost, per = self.rows("SELECT SUM(cost_usd), MAX(cost_usd) FROM requests WHERE status=200")[0]
        self.assertLessEqual(cost, 0.01 + per)          # at most one request over the budget
        self.assertGreater(sum(r.status == 429 for r in rs), 0)
        self.assertTrue(all(r.startswith("blocked:budget_in_flight,over:tenant_usd_per_day,need:")
                            for r, in self.rows("SELECT rules FROM requests WHERE status=429")))
        for r in rs:   # every 429 is either waited out by the SDKs (Retry-After under 60 s) or not retried
            if r.status == 429:
                self.assertTrue(r.headers.get("x-should-retry") == "false" or int(r.headers["Retry-After"]) < 60)
                self.assertNotIn("tenant:initech", (await r.json())["error"]["message"])   # no internal key

    async def test_long_answer_keeps_its_hold(self):
        """A hold expires after RESERVATION_TTL_S (15 min) so a crashed proxy can't keep a budget forever; an answer
        still streaming past that used to lose its hold, letting other requests start against the same budget. The
        proxy now renews it while the request runs (here scaled down: 0.5 s expiry, renewed every 0.15 s)."""
        import asyncio
        import time
        from unittest import mock
        import gw.admission as A
        from gw.proxy import ENGINE
        with mock.patch.object(A, "RESERVATION_TTL_S", 0.5), mock.patch.object(A, "RESERVATION_RENEW_S", 0.15):
            await self.start({"initech/*": {"on_limit": "block", "max_usd_per_day": 5.0}})
            await self.fake.close()
            self.fake = TestServer(fake_app(ttft_ms=1500))      # the answer starts, then runs for 1.5 s
            await self.fake.start_server()
            self.app[ENGINE].cfg.upstreams["anthropic"] = f"http://127.0.0.1:{self.fake.port}"
            adm = self.app[ENGINE].adm.adm
            task = asyncio.ensure_future(self.send(body={**BODY, "stream": True}))
            await asyncio.sleep(1.0)                             # twice the expiry, still answering
            adm._expire(time.time())
            self.assertTrue(adm.inflight, "the running answer lost its budget hold")
            r = await task
            self.assertEqual(r.status, 200)
            for _ in range(400):                                 # released once its log row is written
                if not adm.inflight:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(adm.inflight, {})


class FairShareProxyTest(GuardTest):
    async def test_provider_limit_is_queued_not_passed_through(self):
        import asyncio
        self.fake = TestServer(fake_app(rpm=10))
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "g.db")
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": up, "anthropic": up})
        cfg.admission_max_wait_s = 0.5
        self.app = proxy_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        await self.send(agent="first")                  # limits are learned from this response's headers
        from gw.proxy import ENGINE
        adm = self.app[ENGINE].adm.adm                  # (settled just after the response)
        self.assertTrue(await async_until(lambda: not adm.tickets and any(a.gated() for a in adm.accounts.values())))
        bodies = [{**BODY, "messages": [{"role": "user", "content": f"task {i} " + "hello " * 200}]} for i in range(30)]
        rs = await asyncio.gather(*(self.send(agent=f"a{i}", body=b) for i, b in enumerate(bodies)))
        ok, refused = sum(r.status == 200 for r in rs), [r for r in rs if r.status == 429]
        # 10/min bucket: 9 left after the first request, minus a 1% cushion = 8; the bucket refills ~0.17/s by design,
        # so a slower machine may legitimately earn a 9th (CI #13, Windows). Either stays within the provider's limit.
        self.assertIn(ok, (8, 9))
        self.assertEqual(len(refused), 30 - ok)
        self.assertTrue(all(int(r.headers["Retry-After"]) >= 1 for r in refused))
        # every refusal came from Gorilla Warden's queue, none from the provider
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests WHERE rules LIKE '%fair_share%'")[0][0], 30 - ok)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests WHERE status = 429 AND rules NOT LIKE '%fair_share%'")[0][0], 0)


class ForwardingTest(GuardTest):
    async def test_headers_and_query_forwarded_but_internal_ones_dropped(self):
        await self.start({})
        r = await self.client.post("/t/initech/team/a/_test/echo?beta=true", json={},
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01",
                                            "anthropic-beta": "oauth-2025-04-20", "x-app": "cli",
                                            "User-Agent": "claude-cli/2.1", "X-GW-Job": "j"})
        got = json.loads(await r.read())
        self.assertEqual(got["query"], "beta=true")
        for h in ("x-api-key", "anthropic-beta", "x-app", "user-agent"):
            self.assertIn(h, got["headers"])
        self.assertNotIn("x-gw-job", got["headers"])

    async def test_messages_query_string_kept(self):
        await self.start({})
        r = await self.client.post("/t/initech/team/a/v1/messages?beta=true", json=BODY,
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 200)


class BucketScalingTest(unittest.TestCase):
    def test_window_cost_does_not_grow_with_traffic(self):
        import time as _t
        from gw.store import Store
        db = os.path.join(tempfile.mkdtemp(), "b.db")
        st = Store(db)
        row = lambda ts, agent: {"ts": ts, "tenant": "acme", "agent": agent, "job": "-", "status": 200, "input": 10,
                                 "cache_read": 0, "cache_write": 0, "output": 5, "cost_usd": 0.001}
        for i in range(20000):                      # 20k requests over ~5.5 hours from 50 agents
            st.log(row(1000 + i, f"a{i % 50}"))
        st.flush()
        n = st.db.execute("SELECT COUNT(*) FROM tenant_minute").fetchone()[0]
        self.assertLessEqual(n, 334)                # one row per minute, not per request
        tok, usd, _ = st.window("acme", None, 1000 + 20000 - 3600)
        self.assertGreaterEqual(tok, 3600 * 15)     # at least the last hour (may include one extra minute)
        self.assertLessEqual(tok, 3660 * 15)
        t0 = _t.perf_counter()
        for _ in range(200):
            st.window("acme", None, 1000)
        self.assertLess((_t.perf_counter() - t0) / 200, 0.005)   # well under 5 ms per check
        st.close()


class MachineWindowTest(unittest.TestCase):
    def test_machine_totals_and_upgrade(self):
        from gw.store import Store
        db = os.path.join(tempfile.mkdtemp(), "m.db")
        st = Store(db)
        row = lambda ts, tenant, tok, usd, billing="api": {"ts": ts, "tenant": tenant, "agent": "a", "job": "-",
                                                           "status": 200, "input": tok, "cache_read": 0,
                                                           "cache_write": 0, "output": 0, "cost_usd": usd,
                                                           "billing": billing}
        for r in (row(1000, "initech", 10, 0.1), row(1010, "acme", 20, 0.2), row(1070, "acme", 5, 0.5, "subscription")):
            st.log(r)
        st.flush()
        tok, usd, oldest = st.window(None, None, 900, 1100)
        self.assertEqual((tok, round(usd, 6), oldest), (35, 0.3, 960.0))   # subscription use: tokens, not dollars
        self.assertEqual([(m, t) for m, t, _ in st.window_minutes(None, None, 900, 1100)], [(960.0, 30), (1020.0, 5)])
        st.close()
        # a database from before machine totals: built once from the tenant totals
        c = sqlite3.connect(db)
        c.execute("DELETE FROM machine_minute"); c.commit(); c.close()
        st = Store(db)
        self.assertEqual(st.window(None, None, 900, 1100)[0], 35)
        st.close()


class RetryAfterTest(unittest.TestCase):
    """Retry-After is when usage really falls back under the limit, not when the oldest minute leaves."""
    def setUp(self):
        from gw.store import Store
        self.st = Store(os.path.join(tempfile.mkdtemp(), "r.db"))
        self.addCleanup(self.st.close)

    def log(self, ts, tokens, usd=0.0, job="-"):
        self.st.log({"ts": ts, "tenant": "initech", "agent": "a", "job": job, "status": 200, "input": tokens,
                     "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": usd})
        self.st.flush()

    def check(self, now, **lim):
        from gw import guard
        # a priced model: a stop-mode dollar limit refuses one with no price before any window is read
        return {d.kind: d.retry_after for d in guard.check(self.st, "initech", "a", "-", "claude-sonnet-5-5", now,
                                                          config.AgentCfg(on_limit="block", **lim),
                                                          config.TenantCfg())}

    def test_small_old_request_does_not_shorten_the_wait(self):
        now = 100000.0
        self.log(now - 3590, 10)            # minute [96360, 96420)
        self.log(now - 30, 5000)            # minute [99960, 100020)
        r = self.check(now, max_tokens_per_hour=1000)["agent_tokens_per_hour"]
        self.assertEqual(r, int(99960 + 60 + 3600 - now) + 1)       # it said 61 before
        self.assertEqual(self.check(now + 61, max_tokens_per_hour=1000).keys(), {"agent_tokens_per_hour"})
        self.assertEqual(self.check(now + r, max_tokens_per_hour=1000), {})

    def test_zero_limit_still_gets_a_retry_after(self):
        self.assertEqual(self.check(100000.0, max_usd_per_day=0)["agent_usd_per_day"], 86400)


class RetryAfterProxyTest(GuardTest):
    async def test_day_and_hour_block(self):
        await self.start({"initech/a": {"max_tokens_per_hour": 700, "max_tokens_per_day": 700, "on_limit": "block"}})
        self.assertEqual((await self.send(clock=1000)).status, 200)
        r = await self.send(clock=1010)
        self.assertEqual(r.status, 429)
        self.assertEqual(int(r.headers["Retry-After"]), 1020 + 86400 - 1010 + 1)   # the day's wait, not the hour's
        msg = (await r.json())["error"]["message"]
        self.assertIn('"a" (owner "initech") used', msg)            # names whose limit, and says when it frees up
        self.assertIn("in the last 24 hours", msg)
        self.assertIn("It frees up in about 24 hours.", msg)
        # and, since waiting a minute won't clear it, not to retry (Claude Code hands this text to the model)
        self.assertIn("Don't retry before then; if it can't wait, ask a human to raise the limit.\nAdvanced: a smaller "
                      "max_tokens reserves less.", msg)
        self.assertTrue(msg.endswith("\nAdvanced: a smaller max_tokens reserves less."))

    async def test_job_cap_reached_in_flight_is_400(self):
        import asyncio
        await self.start({"initech/*": {"on_limit": "block", "max_job_tokens": 1500}})
        await self.send(agent="a", job="warm", clock=1000)              # teaches the per-agent estimate
        bodies = [{**BODY, "messages": [{"role": "user", "content": f"task {i} " + "hello " * 200}]} for i in range(6)]
        rs = await asyncio.gather(*(self.send(agent="a", body=b, job="j1", clock=1001) for b in bodies))
        refused = [r for r in rs if r.status != 200]
        self.assertTrue(refused)
        self.assertEqual({r.status for r in refused}, {400})
        self.assertTrue(all("Retry-After" not in r.headers for r in refused))
        self.assertTrue(all(r.headers.get("x-should-retry") == "false" for r in refused))
        for r in refused:
            msg = (await r.json())["error"]["message"]
            self.assertIn("requests in flight hold", msg)
            self.assertIn("Don't retry: stop this job and ask a human.", msg)
            self.assertTrue(msg.endswith("\nAdvanced: a smaller max_tokens reserves less."))


class LimitMessageTest(unittest.TestCase):
    def test_small_budgets_readable(self):
        """A $0.002 budget read "used $0.00 (limit $0.00)" in the refusal."""
        from gw.guard import _usd
        self.assertEqual([_usd(x) for x in (0, 0.002, 0.0021, 0.05, 0.1, 12.345)],
                         ["$0.00", "$0.002", "$0.0021", "$0.05", "$0.10", "$12.35"])

    def test_scope_keys_in_words(self):
        """The in-flight block showed the internal key ("tenant:initech:*:day")."""
        from gw.guard import describe_scope
        self.assertEqual(describe_scope("agent:initech:coder:hour"), 'the 1-hour limit of "coder" (owner "initech")')
        self.assertEqual(describe_scope("tenant:initech:*:day"), 'the 24-hour limit for all of owner "initech"\'s agents together')
        self.assertEqual(describe_scope("machine:*:*:day"), "the 24-hour limit for all agents on this computer")
        self.assertEqual(describe_scope("job:initech:coder:run:7"), 'the limit of job "run 7" of "coder" (owner "initech")')   # ":" is taken out of a quoted name (gw/names.py)

    def test_wait_words(self):
        from gw.proxy import _wait_words
        self.assertEqual([_wait_words(s) for s in (0, 59, 89, 90, 3611, 5399, 5400, 86411)],
                         ["1 second", "59 seconds", "89 seconds", "about 2 minutes", "about 60 minutes",
                          "about 90 minutes", "about 2 hours", "about 24 hours"])
