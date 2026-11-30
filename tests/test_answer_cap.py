# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A request that sets no max_tokens on a small stop-mode limit (initech, Nov 5, #5 fixes 1-3).

Such a request reserves its longest possible answer, 32,768 tokens (audit F-001, initech, Nov 2): on gpt-5.5-pro
($180 per M output) that is $5.90, so every request under a $2 limit was refused, however short its answer.
Fix 3: a model whose own longest answer is known and smaller reserves that instead.
Fix 2: an agent's optional answer cap (off by default) is sent as the request's answer length and reserved.
Fix 1: a stop-mode limit too small for one such request is warned about when it is saved (never refused)."""
import os
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, guard, pricing
from gw.providers.google import GoogleAdapter
from gw.providers.openai_compat import OpenAICompatAdapter
from gw.providers.openai_responses import OpenAIResponsesAdapter, OpenAIResponsesCompactAdapter
from gw.proxy import UNSET_ANSWER_TOKENS, answer_allowance
from gw.registry import Registry, RegistryError
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.test_audit_money import Base

PRO = "gpt-5.5-pro"          # $30 / $180 per M: 32,768 answer tokens reserve $5.90
OA = {"Authorization": "Bearer fake-answer-cap"}


def chat(model=PRO, **extra):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}


class OpenAIBase(Base):
    def upstream_app(self):
        """An OpenAI stand-in that answers any model and keeps each body it got (the frozen fake knows only its
        own models): 10 tokens in, 40 out."""
        self.seen = []

        async def answer(request):
            b = await request.json()
            self.seen.append(b)
            return web.json_response({"id": "c1", "object": "chat.completion", "model": b["model"],
                                      "choices": [{"index": 0, "finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": "ok"}}],
                                      "usage": {"prompt_tokens": 10, "completion_tokens": 40, "total_tokens": 50}})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", answer)
        return app

    async def ask(self, b, agent="a"):
        return await self.send(b, agent=agent, path="/v1/chat/completions", headers=OA)


class ModelMaximumTest(OpenAIBase):
    """Fix 3."""
    def test_allowance_uses_the_smaller_model_maximum(self):
        self.assertEqual(answer_allowance({}, 4000), 4000)
        self.assertEqual(answer_allowance({"n": 2}, 4000), 8000)
        self.assertEqual(answer_allowance({}, 100_000), UNSET_ANSWER_TOKENS)       # never above the 32,768
        self.assertEqual(answer_allowance({}, None), UNSET_ANSWER_TOKENS)
        self.assertEqual(answer_allowance({"max_tokens": 9000}, 4000), 9000)        # what the request sets is kept

    def test_lookup_by_any_spelling(self):
        with mock.patch.dict(pricing.MAX_ANSWER_TOKENS, {PRO: 4000}):
            self.assertEqual(pricing.max_answer_tokens(PRO + "-2026-06-01"), 4000)
            self.assertEqual(pricing.unset_answer_tokens(PRO), 4000)
            self.assertEqual(pricing.unset_answer_tokens(PRO, cap=1000), 1000)
        self.assertIsNone(pricing.max_answer_tokens("gpt-6-sol"))
        self.assertEqual(pricing.unset_answer_tokens("gpt-6-sol"), UNSET_ANSWER_TOKENS)

    async def test_known_maximum_lets_a_request_fit(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 2.0}})
        r = await self.ask(chat())
        self.assertEqual(r.status, 400)                                             # $5.90 reserved: never fits
        self.assertIn("the longest answer it allows, 32,768 tokens", (await r.json())["error"]["message"])
        with mock.patch.dict(pricing.MAX_ANSWER_TOKENS, {PRO: 4000}):
            self.assertEqual((await self.ask(chat())).status, 200)                  # $0.72 reserved
        self.assertNotIn("max_completion_tokens", self.seen[-1])                    # the request isn't changed

    async def test_not_for_an_agent_whose_requests_may_be_routed(self):
        # reserved before routing picks the model, and the cheaper model may answer longer
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 2.0, "routing": "always"}}, routing=True)
        with mock.patch.dict(pricing.MAX_ANSWER_TOKENS, {PRO: 4000}):
            self.assertEqual((await self.ask(chat())).status, 400)


class ModelMaximumTableTest(unittest.TestCase):
    """Fix 3's table: figures from OpenAI's model pages, read 2026-11-05 (gw/pricing.py)."""
    def test_figures_from_the_provider_pages(self):
        page = {"gpt-4o": 16_384, "gpt-4o-mini": 16_384, "chatgpt-4o-latest": 16_384, "gpt-4-turbo": 4_096,
                "gpt-4": 8_192, "gpt-3.5-turbo": 4_096, "gpt-5-chat-latest": 16_384,
                "gpt-5.1-chat-latest": 16_384, "gpt-5.2-chat-latest": 16_384}
        for model, n in page.items():
            self.assertEqual(pricing.unset_answer_tokens(model), n, model)
        # snapshots take their model's page figure
        self.assertEqual(pricing.unset_answer_tokens("gpt-4o-2024-08-06"), 16_384)
        self.assertEqual(pricing.unset_answer_tokens("gpt-4-turbo-2024-04-09"), 4_096)
        self.assertEqual(pricing.unset_answer_tokens("gpt-4-0613"), 8_192)
        self.assertEqual(pricing.unset_answer_tokens("gpt-3.5-turbo-0125"), 4_096)

    def test_rows_are_known_models_below_the_default(self):
        for model, n in pricing.MAX_ANSWER_TOKENS.items():
            # priced itself, or its page's model name for a priced snapshot (gpt-4-turbo for gpt-4-turbo-2024-04-09)
            self.assertTrue(pricing.price_of(model) or any(k.startswith(model + "-") for k in pricing.PRICES), model)
            self.assertLess(n, UNSET_ANSWER_TOKENS, model)       # a row at or above 32,768 changes nothing

    def test_models_not_on_a_page_keep_the_default(self):
        for model in ("gpt-4.1", "gpt-4.1-mini", "gpt-5.5", "o3", "claude-sonnet-5-5", "gemini-2.5-pro", "grok-4.7"):
            self.assertEqual(pricing.unset_answer_tokens(model), UNSET_ANSWER_TOKENS, model)


class AnswerCapTest(OpenAIBase):
    """Fix 2."""
    async def test_off_by_default(self):
        self.assertIsNone(config.AgentCfg().answer_cap)
        await self.start({"initech/a": {"on_limit": "warn"}})
        self.assertEqual((await self.ask(chat())).status, 200)
        self.assertNotIn("max_completion_tokens", self.seen[-1])
        self.assertNotIn("max_tokens", self.seen[-1])

    async def test_cap_is_sent_and_reserved(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 2.0, "answer_cap": 4000}})
        self.assertEqual((await self.ask(chat())).status, 200)
        self.assertEqual(self.seen[-1]["max_completion_tokens"], 4000)
        self.assertIn("answer_cap:4000", self.rows()[-1][2])
        # reserved at the cap ($0.72 for the answer), and logged at the real 40 tokens: the next one fits too
        self.assertEqual((await self.ask(chat())).status, 200)

    async def test_a_max_tokens_the_agent_sets_is_kept(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 2.0, "answer_cap": 4000}})
        for field in ("max_tokens", "max_completion_tokens"):
            self.assertEqual((await self.ask(chat(**{field: 100}))).status, 200)
            sent = self.seen[-1]
            self.assertEqual(sent[field], 100)
            self.assertEqual(len({"max_tokens", "max_completion_tokens"} & set(sent)), 1)
            self.assertNotIn("answer_cap", self.rows()[-1][2])
        # a larger one too: never lowered, and reserved in full (60,000 x $180 per M = $10.80)
        r = await self.ask(chat(max_tokens=60_000))
        self.assertEqual(r.status, 400)
        self.assertEqual(len(self.seen), 2)

    async def test_too_large_cap_still_refused(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_day": 2.0, "answer_cap": 20_000}})
        self.assertEqual((await self.ask(chat())).status, 400)                      # $3.60: the cap is the reservation
        self.assertEqual(self.seen, [])

    def test_each_format_field(self):
        for adapter, field in ((OpenAICompatAdapter(), "max_completion_tokens"),
                               (OpenAIResponsesAdapter(), "max_output_tokens")):
            b = {"model": "m"}
            self.assertTrue(adapter.set_answer_limit(b, 500))
            self.assertEqual(b[field], 500)
            self.assertFalse(adapter.set_answer_limit(b, 900))
            self.assertEqual(b[field], 500)
        self.assertFalse(OpenAIResponsesCompactAdapter().set_answer_limit({"model": "m"}, 500))
        g = GoogleAdapter()
        b = {"contents": []}
        self.assertTrue(g.set_answer_limit(b, 500))
        self.assertEqual(b["generationConfig"], {"maxOutputTokens": 500})
        b = {"generationConfig": {"maxOutputTokens": 50, "temperature": 0}}
        self.assertFalse(g.set_answer_limit(b, 500))
        self.assertEqual(b["generationConfig"]["maxOutputTokens"], 50)
        self.assertEqual(g.chat_view({"generationConfig": {"maxOutputTokens": 500}})["max_tokens"], 500)

    def test_setting_checked(self):
        for bad in (0, -5, True, "4000", 4000.5, 2_000_000):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.check_settings({"answer_cap": bad}, "agents.x")
        config.check_settings({"answer_cap": 4000}, "agents.x")
        d = tempfile.mkdtemp()
        reg = Registry(os.path.join(d, "r.db"), Vault(os.path.join(d, "k")))
        aid, _ = reg.add_agent("initech", "eng", "bot", None, {"answer_cap": 4000})
        self.assertEqual(reg.agent(aid).cfg().answer_cap, 4000)
        with self.assertRaises(RegistryError):
            reg.add_agent("initech", "eng", "bot2", None, {"answer_cap": 0})
        # the config file's cap applies where the dashboard sets none
        self.assertEqual(reg.agent(aid).cfg(config.AgentCfg(answer_cap=900)).answer_cap, 4000)
        aid2, _ = reg.add_agent("initech", "eng", "bot3", None, {})
        self.assertEqual(reg.agent(aid2).cfg(config.AgentCfg(answer_cap=900)).answer_cap, 900)


class LimitSaveWarningTest(unittest.IsolatedAsyncioTestCase):
    """Fix 1."""
    def test_warnings(self):
        ac = config.AgentCfg(on_limit="block", max_usd_per_day=2.0)
        w = guard.reservation_warnings(ac, [PRO, "gpt-6-sol"])
        self.assertEqual(w, [f"This limit is smaller than one request on {PRO}: when the agent doesn't say how long its "
                             "answer may be, Gorilla Warden has to hold back $5.90 for the longest possible answer. "
                             "Choose an answer cap below, or raise the limit.\nAdvanced: the agent's own setting for "
                             "this is max_tokens."])
        self.assertEqual(guard.reservation_warnings(ac, ["gpt-6-sol"]), [])                 # $0.33 fits in $2
        self.assertEqual(guard.reservation_warnings(config.AgentCfg(max_usd_per_day=2.0), [PRO]), [])   # warn mode
        self.assertEqual(guard.reservation_warnings(
            config.AgentCfg(on_limit="block", max_usd_per_day=2.0, answer_cap=4000), [PRO]), [])
        self.assertEqual(guard.reservation_warnings(
            config.AgentCfg(on_limit="block", max_usd_per_day=2.0, billing="subscription"), [PRO]), [])
        with mock.patch.dict(pricing.MAX_ANSWER_TOKENS, {PRO: 4000}):
            self.assertEqual(guard.reservation_warnings(ac, [PRO]), [])
        t = guard.reservation_warnings(config.AgentCfg(on_limit="block", max_tokens_per_hour=20_000), [])
        self.assertEqual(len(t), 1)
        self.assertIn("hold back 32,768 tokens", t[0])
        self.assertEqual(guard.reservation_warnings(
            config.AgentCfg(on_limit="block", max_tokens_per_hour=40_000), []), [])

    def test_claude_models_skipped_in_anthropic_format(self):
        """Anthropic's Messages format always carries max_tokens (Nov 5: the warning named claude-sonnet-5-5)."""
        ac = config.AgentCfg(on_limit="block", max_usd_per_day=0.10)
        self.assertEqual(len(guard.reservation_warnings(ac, ["claude-sonnet-5-5"])), 1)    # an OpenAI-format route
        self.assertEqual(guard.reservation_warnings(ac, ["claude-sonnet-5-5"], native_only=True), [])
        self.assertEqual(guard.reservation_warnings(ac, [], native_only=True), [])
        tok = config.AgentCfg(on_limit="block", max_tokens_per_hour=20_000)
        self.assertEqual(guard.reservation_warnings(tok, ["claude-opus-5-5"], native_only=True), [])
        w = guard.reservation_warnings(ac, ["claude-sonnet-5-5", "gpt-6-sol"], native_only=True)
        self.assertEqual(len(w), 1)                                                         # gpt-6-sol still counts
        self.assertIn("on gpt-6-sol", w[0])

    async def test_dashboard_claude_connection_no_warning(self):
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        await uiauth.sign_up(c, cfg.db)
        H = {"X-GW-UI": "1"}
        small = {"on_limit": "block", "max_usd_per_day": 0.10, "allowed_models": ["claude-sonnet-5-5"]}
        claude = reg.add_connection("Claude", "api", "anthropic", api_key="fake-test-key-123456")
        aid, _ = reg.add_agent("initech", "eng", "coder", claude, {})
        st, r = await uiauth.call(c, cfg.db, "PATCH", f"/api/agents/{aid}", {"settings": small}, H)
        self.assertEqual((st, r["warnings"]), (200, []))
        gateway = reg.add_connection("Gateway", "api", "openai_compatible", "http://127.0.0.1:9", "fake-test-key-654321")
        aid2, _ = reg.add_agent("initech", "eng", "coder2", gateway, {})
        st, r = await uiauth.call(c, cfg.db, "PATCH", f"/api/agents/{aid2}", {"settings": small}, H)
        self.assertEqual(len(r["warnings"]), 1)                    # an OpenAI-format gateway can leave it out
        self.assertIn("claude-sonnet-5-5", r["warnings"][0])

    async def test_dashboard_save_warns_and_saves(self):
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        await uiauth.sign_up(c, cfg.db)
        aid, _ = reg.add_agent("initech", "eng", "bot", None, {})
        H = {"X-GW-UI": "1"}
        small = {"on_limit": "block", "max_usd_per_day": 2.0, "allowed_models": [PRO]}
        st, r = await uiauth.call(c, cfg.db, "PATCH", f"/api/agents/{aid}", {"settings": small}, H)
        self.assertEqual(st, 200)
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("hold back $5.90", r["warnings"][0])
        self.assertEqual(reg.agent(aid).settings["max_usd_per_day"], 2.0)                    # saved anyway
        st, s = await uiauth.call(c, cfg.db, "GET", "/api/state", None, H)
        self.assertEqual(s["agents"][0]["reserve_warnings"], r["warnings"])
        st, r = await uiauth.call(c, cfg.db, "PATCH", f"/api/agents/{aid}",
                                  {"settings": {**small, "answer_cap": 4000}}, H)
        self.assertEqual(r["warnings"], [])


class AnswerCapCacheTest(OpenAIBase):
    """An answer cut off at one agent's cap is never served from the response cache to an agent without that cap
    (the cache key is made from the agent's request, before Warden adds the cap)."""
    def upstream_app(self):
        self.seen = []

        async def answer(request):
            b = await request.json()
            self.seen.append(b)
            cut = b.get("max_completion_tokens") is not None
            return web.json_response({"id": f"c{len(self.seen)}", "object": "chat.completion", "model": b["model"],
                                      "choices": [{"index": 0, "finish_reason": "length" if cut else "stop",
                                                   "message": {"role": "assistant",
                                                               "content": "short" if cut else "the whole answer"}}],
                                      "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                                "total_tokens": 15}})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", answer)
        return app

    async def test_capped_answer_not_served_to_an_uncapped_agent(self):
        from gw.proxy import ENGINE
        await self.start({"initech/a": {"on_limit": "warn", "answer_cap": 5}, "initech/b": {"on_limit": "warn"}})
        self.client.server.app[ENGINE].cfg.exact_cache = True
        b = chat(temperature=0)
        r = await self.ask(b, agent="a")
        self.assertEqual((await r.json())["choices"][0]["finish_reason"], "length")
        r = await self.ask(b, agent="b")
        self.assertEqual(len(self.seen), 2)
        self.assertEqual((await r.json())["choices"][0]["finish_reason"], "stop")
        # the same cap still shares the cache
        r = await self.ask(b, agent="a")
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(r.headers.get("X-GW-Cache"), "hit")
