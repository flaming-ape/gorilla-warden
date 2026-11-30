# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Money audit fixes (initech, Nov 2).

Audit F-001 / audit F-004: a model with no price counted as $0, so a stop-mode dollar limit couldn't hold. It is now
refused before sending, unless the provider is a model server on this computer or the agent is set to count such
models at a stand-in price ("standin") or to allow them ("allow").
Audit F-003: a Google answer names its exact version (modelVersion); one the price table doesn't know was $0.
Audit F-001: 20 concurrent requests passed a $0.05 budget 25 times over: each reserved a learned average answer
capped at 1,000 tokens, and the shared process only checked what was held, not the request's own estimate."""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import admission, config, providers
from gw.providers.catalog import CATALOG
from gw.providers.google import GoogleAdapter
from gw.proxy import ENGINE, REGISTRY, STORE, make_app as proxy_app
from gw.registry import RegistryError

KEY = "fake-audit-money"
UNPRICED = "made-up-model-7"
HEAD = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}


def body(model="claude-sonnet-5-5", max_tokens=100, text="hi", **extra):
    return {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": text}], **extra}


class Base(unittest.IsolatedAsyncioTestCase):
    def upstream_app(self):
        return fake_app()

    async def start(self, agents=None, tenants=None, machine=None, routing=False, env=None):
        self.fake = TestServer(self.upstream_app())
        await self.fake.start_server()
        self.addAsyncCleanup(self.fake.close)
        self.up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "m.db")
        with mock.patch.dict(os.environ, env or {}):
            cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": self.up, "anthropic": self.up},
                                exact_cache=False, routing=routing)
            cfg.agents = {k: config.AgentCfg(**v) for k, v in (agents or {}).items()}
            cfg.tenants = {k: config.TenantCfg(**v) for k, v in (tenants or {}).items()}
            cfg.machine = config.TenantCfg(**(machine or {}))
            self.app = proxy_app(cfg)
            self.client = TestClient(TestServer(self.app))
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def send(self, b, agent="a", tenant="initech", clock=1000.0, headers=None, path="/v1/messages"):
        self.app[STORE].flush()
        r = await self.client.post(f"/t/{tenant}/team/{agent}{path}", json=b,
                                   headers={**HEAD, "X-Test-Clock": str(clock), **(headers or {})})
        await r.read()
        return r

    def rows(self, sql="SELECT status, model, rules, priced, cost_usd, input, output, error FROM requests ORDER BY id"):
        self.app[STORE].flush()
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()


class UnpricedRefusalTest(Base):
    def upstream_app(self):
        """A stand-in Anthropic upstream that answers any model name (the frozen fake provider knows only its own,
        all priced): 10 tokens in, 40 out."""
        self.seen = []

        async def answer(request):
            b = await request.json()
            self.seen.append(b["model"])
            return web.json_response({"id": "msg_1", "type": "message", "role": "assistant", "model": b["model"],
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 10, "output_tokens": 40}})
        app = web.Application()
        app.router.add_post("/v1/messages", answer)
        return app

    async def refused(self, r, model=UNPRICED):
        self.assertEqual(r.status, 403)
        msg = (await r.json())["error"]["message"]
        self.assertIn(f"it doesn't know the price of {model}", msg)
        status, _, rules, *_ = self.rows()[-1]
        self.assertEqual(status, 403)
        self.assertIn("blocked:unpriced_model", rules)

    async def test_agent_dollar_limit_refuses_an_unpriced_model(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0}})
        await self.refused(await self.send(body(UNPRICED)))
        self.assertEqual((await self.send(body())).status, 200)            # a priced model goes as before

    async def test_job_dollar_limit_refuses_too(self):
        await self.start({"initech/a": {"on_limit": "block", "max_job_cost_usd": 1.0}})
        await self.refused(await self.send(body(UNPRICED), headers={"X-GW-Job": "j1"}))

    async def test_tenant_dollar_limit_refuses(self):
        await self.start({"initech/*": {"on_limit": "block"}}, tenants={"initech": {"max_usd_per_day": 1.0}})
        await self.refused(await self.send(body(UNPRICED)))
        # another owner without a dollar limit: not covered
        self.assertEqual((await self.send(body(UNPRICED), tenant="acme")).status, 200)

    async def test_machine_dollar_limit_refuses(self):
        await self.start({"*/*": {"on_limit": "block"}}, machine={"max_usd_per_hour": 1.0})
        await self.refused(await self.send(body(UNPRICED), tenant="acme"))

    async def test_subscription_billed_request_is_not_refused(self):
        """Initech, Nov 3 (an exception to his Nov 2 decision 1): a subscription's dollars never count toward a dollar
        limit (store.billed_usd), so refusing a model with no price there (a new Claude model on Claude Code's
        login) only stopped the agent."""
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0, "billing": "subscription"},
                          "initech/b": {"on_limit": "block", "max_usd_per_day": 1.0, "billing": "api"}})
        self.app[ENGINE].cfg.allow_subscriptions = True
        cc = {"User-Agent": "claude-cli/2.1.286 (external, sdk-cli)", "x-app": "cli"}
        with mock.patch("gw.features.SUBSCRIPTIONS", True):
            r = await self.send(body(UNPRICED), headers=cc)
            self.assertEqual(r.status, 200, await r.text())
            await self.refused(await self.send(body(UNPRICED), agent="b"))      # API-billed: refused as before

    async def test_warn_mode_is_not_refused(self):
        await self.start({"initech/a": {"on_limit": "warn", "max_usd_per_day": 1.0}})
        r = await self.send(body(UNPRICED))
        self.assertEqual(r.status, 200)
        self.assertEqual(self.rows()[-1][3], 0)                              # logged as unpriced

    async def test_token_only_limit_is_not_refused(self):
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_day": 100_000}})
        self.assertEqual((await self.send(body(UNPRICED))).status, 200)

    async def test_local_model_server_is_not_refused(self):
        await self.start()
        reg = self.app[REGISTRY]
        for host in ("127.0.0.1", "localhost"):
            cid = reg.add_connection(f"Local {host}", "api", "anthropic", f"http://{host}:{self.fake.port}",
                                     api_key=KEY)
            _, token = reg.add_agent("initech", "default", f"local-{host[:3]}", cid,
                                     {"on_limit": "block", "max_usd_per_day": 1.0})
            r = await self.client.post("/v1/messages", json=body(UNPRICED),
                                       headers={"anthropic-version": "2023-06-01", "x-api-key": token})
            self.assertEqual(r.status, 200, await r.text())

    async def test_allow_passes_at_zero(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0, "unpriced": "allow"}})
        self.assertEqual((await self.send(body(UNPRICED))).status, 200)
        status, model, rules, priced, usd, *_ = self.rows()[-1]
        self.assertEqual((status, model, priced, usd), (200, UNPRICED, 0, 0.0))
        self.assertNotIn("standin_price", rules or "")

    async def test_standin_prices_and_exhausts_the_limit(self):
        # reserves ~$0.0079 (~28 tokens at $15/M and 100 at $75/M), logs $0.00315 (10 in, 40 out): $0.009 fits
        # one, not two
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 0.009, "unpriced": "standin",
                                    "standin_usd_per_mtok": [15, 75]}})
        self.assertEqual((await self.send(body(UNPRICED))).status, 200)
        status, model, rules, priced, usd, inp, out, _ = self.rows()[-1]
        self.assertEqual((status, model, priced), (200, UNPRICED, 1))
        self.assertIn("standin_price", rules)
        self.assertEqual((inp, out), (10, 40))
        self.assertAlmostEqual(usd, (10 * 15 + 40 * 75) / 1e6, places=9)
        r = await self.send(body(UNPRICED), clock=1001)
        self.assertEqual(r.status, 429)                                       # the stand-in cost counts
        self.assertIn('"a" (owner "initech") used $0.00', (await r.json())["error"]["message"])
        # a priced model is still priced at its own rate, not the stand-in
        await self.start({"initech/b": {"on_limit": "block", "max_usd_per_day": 1.0, "unpriced": "standin",
                                    "standin_usd_per_mtok": [15, 75]}})
        self.assertEqual((await self.send(body(), agent="b")).status, 200)
        status, model, rules, priced, usd, inp, out, _ = self.rows()[-1]
        self.assertNotIn("standin_price", rules or "")
        self.assertAlmostEqual(usd, (10 * 2 + 40 * 10) / 1e6, places=9)

    async def test_spellings_of_a_priced_model_are_not_refused(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0}})
        for m in ("Claude-Sonnet-5-5", "anthropic/claude-sonnet-5-5", "claude-sonnet-5-5-20261001"):
            r = await self.send(body(m))
            self.assertEqual(r.status, 200, m)
            self.assertEqual(self.rows()[-1][3], 1, m)                        # and priced

    async def test_routing_never_picks_an_unpriced_model(self):
        agents = {"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0, "routing": "always",
                            "route_map": {"claude-sonnet-5-5": UNPRICED}},
                  "initech/w": {"on_limit": "warn", "max_usd_per_day": 1.0, "routing": "always",
                            "route_map": {"claude-sonnet-5-5": UNPRICED}}}
        await self.start(agents, routing=True)
        self.assertEqual((await self.send(body())).status, 200)
        status, model, rules, *_ = self.rows()[-1]
        self.assertEqual((model, self.seen), ("claude-sonnet-5-5", ["claude-sonnet-5-5"]))
        self.assertNotIn("routed:", rules or "")
        # the same map in warn mode does route: the check above is what kept it on the priced model
        self.assertEqual((await self.send(body(), agent="w")).status, 200)
        self.assertIn(f"routed:{UNPRICED}", self.rows()[-1][2])
        self.assertEqual(self.seen[-1], UNPRICED)


class UnpricedSettingsTest(unittest.TestCase):
    def test_settings_are_checked(self):
        ok = [{"unpriced": "refuse"}, {"unpriced": "allow"}, {"unpriced": "standin", "standin_usd_per_mtok": [15, 75]},
              {"unpriced": "standin", "standin_usd_per_mtok": [0.5, 2.0]}]
        for raw in ok:
            config.check_settings(dict(raw), "x")
        bad = [{"unpriced": "nope"}, {"unpriced": "Standin", "standin_usd_per_mtok": [1, 2]}, {"unpriced": "standin"},
               {"unpriced": "standin", "standin_usd_per_mtok": []}, {"standin_usd_per_mtok": [15]},
               {"standin_usd_per_mtok": [15, 75, 1]}, {"standin_usd_per_mtok": [15, "75"]},
               {"standin_usd_per_mtok": [True, 1]}, {"standin_usd_per_mtok": [-1, 5]},
               {"standin_usd_per_mtok": "15,75"}, {"standin_usd_per_mtok": [float("inf"), 1]},
               {"standin_usd_per_mtok": [float("nan"), 1]}]
        for raw in bad:
            with self.assertRaises(ValueError, msg=raw):
                config.check_settings(dict(raw), "x")

    def test_config_file_and_dashboard_check_them(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "c.toml")
        with open(p, "w") as f:
            f.write('[agents."initech/a"]\non_limit = "block"\nunpriced = "standin"\n')
        with self.assertRaises(ValueError):
            config.load(p)
        with open(p, "w") as f:
            f.write('[agents."initech/a"]\non_limit = "block"\nunpriced = "standin"\nstandin_usd_per_mtok = [15, 75]\n')
        self.assertEqual(config.load(p).agents["initech/a"].standin_usd_per_mtok, [15, 75])
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        db = os.path.join(d, "r.db")
        Store(db).close()
        reg = Registry(db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        cid = reg.add_connection("Claude API", "api", "anthropic", "http://127.0.0.1:1", api_key=KEY)
        for bad in ({"unpriced": "maybe"}, {"unpriced": "standin"}, {"standin_usd_per_mtok": [1]}):
            with self.assertRaises(RegistryError, msg=bad):
                reg.add_agent("initech", "default", "x", cid, bad)
        reg.add_agent("initech", "default", "y", cid, {"unpriced": "standin", "standin_usd_per_mtok": [3, 15]})


class GoogleServedModelTest(unittest.IsolatedAsyncioTestCase):
    """Audit F-003: an answer priced by the version it names only when that version has a price."""
    async def asyncSetUp(self):
        for p in (mock.patch.dict(providers.ADAPTERS, {"google": GoogleAdapter()}),
                  mock.patch.dict(CATALOG, {"google": {"label": "Google Gemini (Gemini API)", "fmt": "google",
                                                       "base_url": "https://generativelanguage.googleapis.com"}}),
                  mock.patch.object(providers, "AUTH_HEADERS", providers.AUTH_HEADERS | {"x-goog-api-key"})):
            p.start()
            self.addCleanup(p.stop)
        self.version = None

        async def up(request):
            await request.read()
            return web.json_response({
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP",
                                "index": 0}],
                "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 4000},
                "modelVersion": self.version})
        upapp = web.Application()
        upapp.router.add_route("*", "/{tail:.*}", up)
        srv = TestServer(upapp)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        url = f"http://127.0.0.1:{srv.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": url, "anthropic": url, "google": url})
        self.app = proxy_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        reg = self.app[REGISTRY]
        self.cid = reg.add_connection("Gemini", "api", "google", url, "fake-google-key")

    async def check(self, version, name):
        self.version = version
        # reserves ~$0.0128 (5,000 output tokens at $2.50/M); each answer costs $0.0103 at gemini-2.5-flash's rates
        token = self.app[REGISTRY].add_agent("initech", "coders", name, self.cid,
                                             {"on_limit": "block", "max_usd_per_day": 0.015})[1]
        b = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 5000}}
        r = await self.client.post("/v1beta/models/gemini-2.5-flash:generateContent", json=b,
                                   headers={"x-goog-api-key": token})
        self.assertEqual(r.status, 200, await r.text())
        self.app[ENGINE].store.flush()
        con = sqlite3.connect(self.cfg.db)
        try:
            (priced, usd), = con.execute("SELECT priced, cost_usd FROM requests WHERE agent=?", (name,)).fetchall()
        finally:
            con.close()
        self.assertEqual(priced, 1)
        self.assertAlmostEqual(usd, (1000 * 0.3 + 4000 * 2.5) / 1e6, places=9)     # never $0
        r = await self.client.post("/v1beta/models/gemini-2.5-flash:generateContent", json=b,
                                   headers={"x-goog-api-key": token})
        self.assertEqual(r.status, 429, await r.text())                             # the dollar limit fires

    async def test_a_version_of_the_requested_model(self):
        await self.check("gemini-2.5-flash-001", "g1")

    async def test_a_version_the_table_doesnt_know(self):
        await self.check("gemini-2.5-flash-exp-0827", "g2")


class FullReservationTest(Base):
    """Audit F-001, their probe reproduced: 20 concurrent requests with max_tokens 8,000 and answers of 6,000 tokens
    on Sonnet 5.5 ($2 / $10 per M): each may cost ~$0.083 and costs ~$0.064."""
    def task(self, i, out=6000, mt=8000):
        return body(max_tokens=mt, text=f'<task-spec>{{"kind":"chat","job":"j{i}","out_tokens":{out}}}</task-spec> '
                                        f"task {i} " + "hello " * 200)

    async def run_probe(self, shared, warm, budget, n=20):
        env, asrv = {}, None
        if shared:
            adm = admission.Admission()
            asrv = TestServer(admission.make_admission_app(adm, "x"))
            await asrv.start_server()
            self.addAsyncCleanup(asrv.close)
            env = {"GW_ADMISSION": f"http://127.0.0.1:{asrv.port}", "GW_RELAY_SECRET": "x", "GW_WORKERS": "1"}
        await self.start({"initech/*": {"on_limit": "block"}}, tenants={"initech": {"max_usd_per_day": budget}}, env=env)
        self.assertEqual(type(self.app[ENGINE].adm).__name__, "AdmissionClient" if shared else "LocalAdmission")
        if warm is not None:
            await self.send(self.task(999, out=warm), headers={"X-GW-Job": "j1"})
        rs = await asyncio.gather(*(self.send(self.task(i), clock=1001, headers={"X-GW-Job": "j1"})
                                    for i in range(n)))
        (spent,), = self.rows("SELECT COALESCE(SUM(cost_usd), 0) FROM requests WHERE status=200")
        return rs, spent

    async def test_probe_stays_within_the_budget(self):
        results = {}
        for shared in (False, True):
            for warm in (None, 50):
                # $0.05: no single request fits (it may cost ~$0.083): all refused as too big, never retried
                rs, spent = await self.run_probe(shared, warm, 0.05)
                self.assertEqual({r.status for r in rs}, {400})
                self.assertTrue(all(r.headers.get("x-should-retry") == "false" for r in rs))
                self.assertTrue(all("blocked:request_over_limit" in x for x, in
                                    self.rows("SELECT rules FROM requests WHERE status=400")))
                self.assertEqual(spent, 0.0)
                # $1: as many as fit go, the rest wait; the spend stays within the budget
                rs, spent = await self.run_probe(shared, warm, 1.0)
                ok = sum(r.status == 200 for r in rs)
                self.assertGreater(ok, 5)
                self.assertLessEqual(spent, 1.0)
                self.assertEqual({r.status for r in rs} - {200}, {429})
                results[(shared, warm)] = (ok, round(spent, 4))
        print("\nF-001 probe at $1:", results)

    async def test_request_over_the_whole_limit_is_400(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 0.05}})
        r = await self.send(self.task(1), headers={"X-GW-Job": "j1"})
        self.assertEqual(r.status, 400)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertNotIn("Retry-After", r.headers)
        msg = (await r.json())["error"]["message"]
        self.assertIn('on its own it could use more than the 24-hour limit of "a" (owner "initech") allows', msg)
        self.assertIn("the longest answer it allows, 8,000 tokens", msg)
        self.assertIn("Ask a person to raise the limit, or ask for a shorter answer", msg)
        self.assertIn("blocked:request_over_limit", self.rows()[-1][2])
        # the same task with room for its answer goes
        self.assertEqual((await self.send(self.task(1, out=100, mt=200), headers={"X-GW-Job": "j1"})).status, 200)

    async def test_refusal_names_the_limit_that_frees_up_last(self):
        # one request reserves ~600 tokens (BODY below: ~400-token prompt + max_tokens 200) and logs ~445
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_hour": 700, "max_tokens_per_day": 5000},
                          "initech/b": {"on_limit": "block", "max_tokens_per_hour": 5000, "max_tokens_per_day": 700}})
        b = body(max_tokens=200, text="hello " * 200)
        for agent, words, wait in (("a", "in the last hour", 3600), ("b", "in the last 24 hours", 86400)):
            self.assertEqual((await self.send(b, agent=agent)).status, 200)
            r = await self.send(b, agent=agent, clock=1010)
            self.assertEqual(r.status, 429, agent)
            msg = (await r.json())["error"]["message"]
            self.assertIn(f'"{agent}" (owner "initech") used', msg)
            self.assertIn(words, msg)
            self.assertIn("this request may use up to", msg)
            self.assertIn("It frees up in about", msg)
            self.assertGreater(int(r.headers["Retry-After"]), wait - 60)
            self.assertLessEqual(int(r.headers["Retry-After"]), wait + 60)
            self.assertEqual(r.headers.get("x-should-retry"), "false")         # waiting a minute won't clear it

    async def chat(self, extra, agent="a"):
        self.app[STORE].flush()
        r = await self.client.post(f"/t/initech/team/{agent}/v1/chat/completions",
                                   json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}], **extra},
                                   headers={"Authorization": f"Bearer {KEY}", "X-Test-Clock": "1000"})
        return r.status, (await r.json()).get("error", {}).get("message", "")

    async def test_unset_max_tokens_reserves_32768_times_n(self):
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_day": 50_000},
                          "initech/w": {"on_limit": "warn", "max_tokens_per_day": 1000}})
        self.assertEqual((await self.chat({}))[0], 200)                     # 32,768 + the prompt fit in 50,000
        status, msg = await self.chat({"n": 3})
        self.assertEqual(status, 400)
        self.assertIn("the longest answer it allows, 98,304 tokens", msg)      # 3 x 32,768
        status, msg = await self.chat({"n": 3, "max_tokens": 20_000})
        self.assertEqual(status, 400)
        self.assertIn("the longest answer it allows, 60,000 tokens", msg)
        self.assertEqual((await self.chat({"n": 3, "max_completion_tokens": 1000}))[0], 200)
        # warn mode reserves nothing: the same request goes, whatever it may cost
        adm = self.app[ENGINE].adm.adm
        with mock.patch.object(adm, "reserve", wraps=adm.reserve) as reserve:
            self.assertEqual((await self.chat({"n": 3}, agent="w"))[0], 200)
            self.assertEqual(reserve.call_count, 0)
            self.assertEqual((await self.chat({"n": 3, "max_tokens": 10}))[0], 200)
            self.assertEqual(reserve.call_count, 1)                          # (block mode does)


if __name__ == "__main__":
    unittest.main()


class PassthroughReservationTest(Base):
    """Audit F-002: pass-through POSTs (legacy completions, embeddings) didn't reserve: 30 at once were all admitted,
    $0.3375 logged on a $0.10 stop-mode budget, and embeddings passed a 10,000-token limit 3 times over."""

    def upstream_app(self):
        async def answer(request):
            b = await request.json()
            await asyncio.sleep(0.3)        # all 30 in flight together
            if "embeddings" in request.path:
                return web.json_response({"object": "list", "model": b.get("model"),
                                          "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
                                          "usage": {"prompt_tokens": 1000, "total_tokens": 1000}})
            return web.json_response({"id": "c", "object": "text_completion", "model": b.get("model"),
                                      "choices": [{"text": "x", "index": 0, "finish_reason": "stop"}],
                                      "usage": {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}})
        app = web.Application()
        app.router.add_post("/{tail:.*}", answer)
        return app

    async def burst(self, path, b):
        rs = await asyncio.gather(*(self.send(b, path=path, headers={"Authorization": "Bearer " + KEY})
                                    for _ in range(30)))
        return sum(r.status == 200 for r in rs)

    async def test_legacy_completions_reserve(self):
        await self.start(agents={"initech/a": {"on_limit": "block", "max_usd_per_day": 0.10}})
        ok = await self.burst("/v1/completions", {"model": "gpt-5", "prompt": "word " * 800, "max_tokens": 1000})
        spent = self.rows("SELECT SUM(cost_usd) FROM requests")[0][0]
        self.assertLess(ok, 30)
        # each answer costs $0.01125; the reservation counts the prompt and 1,000 output tokens, so the budget holds
        self.assertLessEqual(spent, 0.10 + 1e-9)
        self.assertIn("blocked:budget_in_flight", " ".join(r[2] for r in self.rows()))

    async def test_embeddings_reserve_input_only(self):
        await self.start(agents={"initech/a": {"on_limit": "block", "max_tokens_per_day": 10_000}})
        ok = await self.burst("/v1/embeddings", {"model": "text-embedding-3-small", "input": "word " * 800})
        used = self.rows("SELECT SUM(input + output) FROM requests WHERE status = 200")[0][0]
        self.assertGreater(ok, 0)           # an embedding reserves no answer: not refused as if it had 32,768 tokens
        self.assertLessEqual(used, 10_000)

    def test_image_and_speech_models_are_priced_for_the_refusal(self):
        from gw import guard
        ac = config.AgentCfg(on_limit="block", max_usd_per_day=1.0)
        self.assertFalse(guard.unpriced_refused("gpt-image-1", ac, config.TenantCfg(), None, False))
        self.assertFalse(guard.unpriced_refused("tts-1", ac, config.TenantCfg(), None, False))
        self.assertTrue(guard.unpriced_refused(UNPRICED, ac, config.TenantCfg(), None, False))


class UnpricedSpeechTest(Base):
    """A speech model priced by tokens answers /v1/audio/speech with bare audio (no token counts): its cost can't be
    told before or after, so under a stop-mode dollar limit it's refused like a model with no price, and where it
    does go through it's logged unpriced, never as a priced $0."""

    def upstream_app(self):
        async def speech(request):
            return web.Response(body=b"ID3fakeaudio", content_type="audio/mpeg")
        app = web.Application()
        app.router.add_post("/{tail:.*}", speech)
        return app

    async def test_refused_under_a_stop_mode_dollar_limit(self):
        await self.start(agents={"initech/a": {"on_limit": "block", "max_usd_per_day": 1.0},
                                 "initech/w": {"max_usd_per_day": 1.0}})
        b = {"model": "gpt-4o-mini-tts", "input": "hello", "voice": "alloy"}
        r = await self.send(b, path="/v1/audio/speech", headers={"Authorization": "Bearer " + KEY})
        self.assertEqual(r.status, 403)
        r = await self.send(b, agent="w", path="/v1/audio/speech", headers={"Authorization": "Bearer " + KEY})
        self.assertEqual(r.status, 200)          # warn mode: goes through, logged unpriced
        rows = self.rows("SELECT status, rules, priced FROM requests ORDER BY id")
        self.assertIn("blocked:unpriced_model", rows[0][1])
        self.assertEqual((rows[1][0], rows[1][2]), (200, 0))
