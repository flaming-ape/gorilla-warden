# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Anthropic refusal fallbacks (`fallbacks`): an answer from another model than the one requested is priced at the
model that served it, streaming or not; usage.iterations of several attempts counts every attempt at its own
model; the `fallback` content block reaches the agent unchanged, also from the response cache.
Shapes from the Claude API reference cached 2026-09-25; no real answer seen (iterations entries assumed)."""
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.formats import ANTHROPIC, usage_from_response
from gw.pricing import cost
from gw.proxy import ENGINE, make_app as proxy_app

KEY = "fake-refusal-fallback-123"
ASKED, SERVED = "claude-opus-5-5", "claude-sonnet-5-5"          # $4 / $2 per million input tokens
SWITCH = {"type": "fallback", "from": {"model": ASKED}, "to": {"model": SERVED}}
M = 1_000_000


def ev(name, d):
    return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()


def answer(usage, content=None):
    return {"id": "m1", "type": "message", "role": "assistant", "model": SERVED,
            "content": content if content is not None else [SWITCH, {"type": "text", "text": "Here you go."}],
            "stop_reason": "end_turn", "stop_sequence": None, "usage": usage}


class IterationsTest(unittest.TestCase):
    def test_one_iteration_is_the_top_level_usage(self):
        u = usage_from_response({"model": SERVED, "usage": {"input_tokens": 10, "output_tokens": 5, "iterations": [
            {"type": "message", "input_tokens": 999, "output_tokens": 999}]}}, ANTHROPIC, ASKED)
        self.assertEqual((u.input, u.output, u.attempts), (10, 5, ()))

    def test_entry_naming_its_model_is_priced_at_it(self):
        u = usage_from_response({"model": SERVED, "usage": {"input_tokens": M, "output_tokens": 0, "iterations": [
            {"type": "message", "model": "claude-fable-5-1", "input_tokens": M, "output_tokens": 0},
            {"type": "fallback_message", "input_tokens": M, "output_tokens": 0}]}}, ANTHROPIC, ASKED)
        self.assertEqual(u.input, 2 * M)
        self.assertAlmostEqual(cost(SERVED, u), 10.00 + 2.00)


class RefusalFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def run_upstream(self, handler):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base}, exact_cache=True)
        cfg.agents = {"initech/a": config.AgentCfg(exact_cache="always")}
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def rows(self, client):
        engine = client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        return (db.execute("SELECT orig_model, model, input, output, cost_usd FROM requests "
                           "WHERE cache_hit = 0").fetchall(),
                db.execute("SELECT tokens, usd FROM usage_minute").fetchall())

    async def ask(self, client, stream=False):
        return await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY}, json={
            "model": ASKED, "max_tokens": 200, "stream": stream, "fallbacks": "default",
            "messages": [{"role": "user", "content": "x"}]})

    async def test_answer_from_fallback_model_is_priced_at_it(self):
        async def h(request):
            return web.json_response(answer({"input_tokens": M, "output_tokens": 0}))
        client = await self.run_upstream(h)
        got = await (await self.ask(client)).json()
        self.assertEqual(got["content"][0], SWITCH)            # passed through unchanged
        again = await self.ask(client)                          # and kept in a cached answer
        self.assertEqual(again.headers.get("X-GW-Cache"), "hit")
        self.assertEqual((await again.json())["content"][0], SWITCH)
        reqs, minute = self.rows(client)
        self.assertEqual(reqs, [(ASKED, SERVED, M, 0, 2.00)])   # was priced at Opus 5.5: $4.00
        self.assertAlmostEqual(minute[0][1], 2.00)               # what dollar limits see

    async def test_stream_whose_message_start_names_the_fallback_model(self):
        async def h(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            msg = {**answer({"input_tokens": M, "output_tokens": 1}, []), "stop_reason": None}
            for name, d in (("message_start", {"type": "message_start", "message": msg}),
                            ("content_block_start", {"type": "content_block_start", "index": 0,
                                                     "content_block": SWITCH}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                            ("content_block_start", {"type": "content_block_start", "index": 1,
                                                     "content_block": {"type": "text", "text": ""}}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                                     "delta": {"type": "text_delta", "text": "Here you go."}}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                               "usage": {"output_tokens": 0}}),
                            ("message_stop", {"type": "message_stop"})):
                await r.write(ev(name, d))
            await r.write_eof()
            return r
        client = await self.run_upstream(h)
        body = await (await self.ask(client, stream=True)).read()
        self.assertIn(json.dumps(SWITCH).encode(), body)
        reqs, minute = self.rows(client)
        self.assertEqual(reqs, [(ASKED, SERVED, M, 0, 2.00)])
        self.assertAlmostEqual(minute[0][1], 2.00)

    async def test_stream_declined_mid_answer(self):
        """A mid-stream decline keeps the partial: message_start, sent before it, names the requested model, and
        only the fallback block names the one that carried on (found by this shift's review, 2026-10-06)."""
        async def h(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            msg = {**answer({"input_tokens": M, "output_tokens": 1}, []), "model": ASKED, "stop_reason": None}
            text = {"type": "text", "text": ""}
            for name, d in (("message_start", {"type": "message_start", "message": msg}),
                            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": text}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                     "delta": {"type": "text_delta", "text": "Part"}}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                            ("content_block_start", {"type": "content_block_start", "index": 1,
                                                     "content_block": SWITCH}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                            ("content_block_start", {"type": "content_block_start", "index": 2, "content_block": text}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 2,
                                                     "delta": {"type": "text_delta", "text": "rest"}}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 2}),
                            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                               "usage": {"input_tokens": M, "output_tokens": 0, "iterations": [
                                                   {"type": "message", "input_tokens": M, "output_tokens": 0},
                                                   {"type": "fallback_message", "input_tokens": M,
                                                    "output_tokens": 0}]}}),
                            ("message_stop", {"type": "message_stop"})):
                await r.write(ev(name, d))
            await r.write_eof()
            return r
        client = await self.run_upstream(h)
        await (await self.ask(client, stream=True)).read()
        reqs, _ = self.rows(client)
        self.assertEqual(reqs, [(ASKED, SERVED, 2 * M, 0, 4.00 + 2.00)])   # was logged at Opus 5.5, $8.00

    async def test_every_attempt_in_iterations_counts(self):
        # the declined Opus attempt and the Sonnet rescue; top-level usage covers only the rescue
        async def h(request):
            return web.json_response(answer({"input_tokens": M, "output_tokens": 0, "iterations": [
                {"type": "message", "input_tokens": M, "output_tokens": 0},
                {"type": "fallback_message", "input_tokens": M, "output_tokens": 0}]}))
        client = await self.run_upstream(h)
        await (await self.ask(client)).read()
        reqs, minute = self.rows(client)
        self.assertEqual(reqs, [(ASKED, SERVED, 2 * M, 0, 4.00 + 2.00)])
        self.assertEqual(minute[0], (2 * M, 6.00))               # token and dollar limits both see both attempts


if __name__ == "__main__":
    unittest.main()
