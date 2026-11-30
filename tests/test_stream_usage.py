# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Usage a stream reported is never lost: CRLF split across chunks, null fields in a delta, an error or a cut
mid-stream, a compatible server that never sends usage; fast mode and dated OpenAI ids are priced."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.formats import ANTHROPIC, AnthropicAccumulator, SSEParser, usage_from_response
from gw.pricing import Usage, cost, price_of
from gw.proxy import ENGINE, make_app as proxy_app

KEY = "fake-stream-usage-123"


def ev(name, d, nl="\n"):
    return f"event: {name}{nl}data: {json.dumps(d)}{nl}{nl}".encode()


START = {"type": "message_start", "message": {
    "id": "m1", "type": "message", "role": "assistant", "model": "claude-haiku-4-5", "content": [],
    "stop_reason": None, "usage": {"input_tokens": 5000, "cache_read_input_tokens": 0, "output_tokens": 1}}}


class ParserTest(unittest.TestCase):
    def test_crlf_split_between_cr_and_lf(self):
        raw = ev("message_start", START, "\r\n") + ev("message_stop", {"type": "message_stop"}, "\r\n")
        cut = raw.index(b"\r\n\r\n") + 3          # the first chunk ends in "\r\n\r", the next starts with "\n"
        p = SSEParser()
        events = p.feed(raw[:cut]) + p.feed(raw[cut:])
        self.assertEqual([json.loads(d)["type"] for _, d in events], ["message_start", "message_stop"])

    def test_every_split_point_and_bare_cr(self):
        for nl in ("\r\n", "\r", "\n"):
            raw = ev("message_start", START, nl) + ev("message_stop", {"type": "message_stop"}, nl)
            for cut in range(1, len(raw)):
                p = SSEParser()
                events = p.feed(raw[:cut]) + p.feed(raw[cut:])
                self.assertEqual(len(events), 2, (nl, cut))
                self.assertEqual(json.loads(events[0][1])["message"]["usage"]["input_tokens"], 5000)

    def test_null_fields_in_message_delta_keep_message_start_counts(self):
        acc = AnthropicAccumulator()
        acc.add(json.dumps(START))
        acc.add(json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                            "usage": {"input_tokens": None, "cache_read_input_tokens": None,
                                      "cache_creation_input_tokens": None, "output_tokens": 100}}))
        u = usage_from_response(acc.result(), ANTHROPIC)
        self.assertEqual((u.input, u.output), (5000, 100))


class CutEstimateTest(unittest.TestCase):
    def test_server_tool_results_are_not_counted_as_output(self):
        """A stream cut after a web search: the search results (the model's input, ~40 KB of encrypted_content)
        were estimated as ~11,800 output tokens; only what the model wrote counts."""
        import types
        from gw.proxy import Engine
        acc = AnthropicAccumulator()
        for e in (START,
                  {"type": "content_block_start", "index": 0, "content_block": {
                      "type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}}},
                  {"type": "content_block_stop", "index": 0},
                  {"type": "content_block_start", "index": 1, "content_block": {
                      "type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
                          {"type": "web_search_result", "url": f"https://e.x/{i}", "title": "t",
                           "encrypted_content": "A" * 4000} for i in range(10)]}},
                  {"type": "content_block_stop", "index": 1},
                  {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
                  {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "w " * 400}}):
            acc.add(json.dumps(e))
        ctx = types.SimpleNamespace(acc=acc, fmt=ANTHROPIC, body={"model": "claude-haiku-4-5"}, rules=[],
                                    raw_len=100, input_scale=1, prior_tokens=0)
        u = Engine._stream_usage(Engine.__new__(Engine), ctx)
        self.assertEqual(u.input, 5000)
        self.assertTrue(150 < u.output < 600, u.output)     # 800 characters written, plus the tool call
        self.assertIn("usage_estimated", ctx.rules)


class PricingTest(unittest.TestCase):
    def test_fast_mode_is_twice_the_standard_price(self):
        u = usage_from_response({"usage": {"input_tokens": 1_000_000, "output_tokens": 0, "speed": "fast"}}, ANTHROPIC)
        self.assertAlmostEqual(cost("claude-opus-5-5", u), 8.00)
        self.assertAlmostEqual(cost("claude-opus-5-5", Usage(input=1_000_000)), 4.00)
        self.assertAlmostEqual(cost("claude-opus-5-5", Usage(output=1_000_000, fast=True)), 40.00)

    def test_haiku_5_5_has_two_rate_cards(self):
        """Haiku 5.5 was missing (logged at $0, so dollar caps didn't apply). Its price depends on the prompt's
        length: $0.10/$0.50 up to 100K tokens, $0.50/$2.50 above, cache reads 0.1x and writes 1.25x the input rate."""
        self.assertAlmostEqual(cost("claude-haiku-5-5", Usage(input=100_000, output=1_000_000)), 0.51)
        self.assertAlmostEqual(cost("claude-haiku-5-5", Usage(input=100_001)), 100_001 * 0.50 / 1e6)
        long = Usage(input=1_000, cache_read=150_000, cache_write=10_000, output=2_000)    # 161K prompt
        self.assertAlmostEqual(cost("claude-haiku-5-5", long),
                               (1_000 * 0.50 + 150_000 * 0.05 + 10_000 * 0.625 + 2_000 * 2.50) / 1e6)
        self.assertAlmostEqual(cost("claude-haiku-5-5-20261001", long), cost("claude-haiku-5-5", long))

    def test_every_current_anthropic_model_is_priced(self):
        # the models Anthropic's reference lists as current (cached 2026-09-25); an unpriced one counts as $0,
        # so dollar budgets wouldn't apply to it (Fable 5.1 and Opus 5 used to be missing)
        for m in ("claude-fable-5-1", "claude-mythos-5-1", "claude-fable-5", "claude-mythos-5", "claude-opus-5-5",
                  "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5-5",
                  "claude-sonnet-5", "claude-sonnet-4-6", "claude-haiku-5-5", "claude-haiku-4-5"):
            self.assertIsNotNone(price_of(m), m)
        self.assertAlmostEqual(cost("claude-fable-5-1", Usage(input=1_000_000, output=1_000_000)), 60.00)
        self.assertAlmostEqual(cost("claude-fable-5-1", Usage(cache_read=1_000_000)), 0.25)
        self.assertAlmostEqual(cost("claude-fable-5", Usage(cache_read=1_000_000)), 1.00)
        self.assertAlmostEqual(cost("claude-opus-5", Usage(output=1_000_000, fast=True)), 50.00)
        self.assertAlmostEqual(cost("claude-fable-5-1", Usage(cache_write=1_000_000, cache_write_1h=1_000_000)), 20.00)

    def test_dated_openai_ids_are_priced(self):
        self.assertIs(price_of("gpt-5-2025-08-07"), price_of("gpt-5"))
        self.assertIs(price_of("gpt-5-mini-2025-08-07"), price_of("gpt-5-mini"))
        self.assertIs(price_of("claude-haiku-4-5-20251001"), price_of("claude-haiku-4-5"))


class StreamUsageTest(unittest.IsolatedAsyncioTestCase):
    async def run_upstream(self, handler):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": f"http://127.0.0.1:{up.port}",
                                       "anthropic": f"http://127.0.0.1:{up.port}"})
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def rows(self, client):
        engine = client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        return (db.execute("SELECT status, input, output, cost_usd, rules FROM requests").fetchall(),
                db.execute("SELECT tokens, usd FROM usage_minute").fetchall())

    async def test_crlf_stream_split_at_cr_is_counted(self):
        async def crlf(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            raw = (ev("message_start", START, "\r\n")
                   + ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                          "usage": {"output_tokens": 100}}, "\r\n")
                   + ev("message_stop", {"type": "message_stop"}, "\r\n"))
            cut = raw.index(b"\r\n\r\n") + 3
            await r.write(raw[:cut])
            await asyncio.sleep(0.05)              # two separate reads at the proxy
            await r.write(raw[cut:])
            await r.write_eof()
            return r
        client = await self.run_upstream(crlf)
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY}, json={
            "model": "claude-haiku-4-5", "max_tokens": 200, "stream": True, "messages": [{"role": "user", "content": "x"}]})
        await r.read()
        reqs, _ = self.rows(client)
        self.assertEqual(reqs[0][:3], (200, 5000, 100))

    async def test_stream_cut_after_usage_counts_against_budgets(self):
        async def cut(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(ev("message_start", START))
            await asyncio.sleep(0.05)
            request.transport.close()
            return r
        client = await self.run_upstream(cut)
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY}, json={
            "model": "claude-haiku-4-5", "max_tokens": 200, "stream": True, "messages": [{"role": "user", "content": "x"}]})
        await asyncio.wait_for(r.read(), 5)
        reqs, minute = self.rows(client)
        self.assertEqual(reqs[0][:2], (502, 5000))
        self.assertGreater(reqs[0][3], 0)
        self.assertEqual(minute[0][0], 5001)       # the budget windows see it too
        self.assertAlmostEqual(minute[0][1], reqs[0][3])

    async def test_anthropic_stream_cut_mid_answer_counts_its_output(self):
        """Anthropic reports output only at the end (message_start says 1). Before, a stream cut after thousands of
        tokens of text (provider drop, or the agent pressing Esc) was logged with 1 output token: the input was
        reported, so the answer's length wasn't looked at."""
        async def cut(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(ev("message_start", START))
            await r.write(ev("content_block_start", {"type": "content_block_start", "index": 0,
                                                     "content_block": {"type": "text", "text": ""}}))
            for _ in range(20):
                await r.write(ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                         "delta": {"type": "text_delta", "text": "word " * 70}}))
            await asyncio.sleep(0.05)
            request.transport.close()
            return r
        client = await self.run_upstream(cut)
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY}, json={
            "model": "claude-haiku-4-5", "max_tokens": 4000, "stream": True, "messages": [{"role": "user", "content": "x"}]})
        await asyncio.wait_for(r.read(), 5)
        reqs, _ = self.rows(client)
        self.assertEqual(reqs[0][:2], (502, 5000))     # the reported input stands
        self.assertGreater(reqs[0][2], 1500)           # 7000 characters of text streamed

    async def test_openai_stream_without_usage_is_estimated(self):
        async def no_usage(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            for d in ({"id": "c", "object": "chat.completion.chunk", "model": "gpt-5",
                       "choices": [{"index": 0, "delta": {"content": "Hello there " * 20}}]},
                      {"id": "c", "object": "chat.completion.chunk", "model": "gpt-5",
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}):
                await r.write(f"data: {json.dumps(d)}\n\n".encode())
            await r.write(b"data: [DONE]\n\n")
            await r.write_eof()
            return r
        client = await self.run_upstream(no_usage)
        r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"}, json={
            "model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "word " * 2000}]})
        await r.read()
        reqs, minute = self.rows(client)
        status, inp, out, usd, rules = reqs[0]
        self.assertEqual(status, 200)
        self.assertGreater(inp, 1000)
        self.assertGreater(out, 30)
        self.assertGreater(usd, 0)
        self.assertIn("usage_estimated", rules)
        self.assertEqual(minute[0][0], inp + out)


if __name__ == "__main__":
    unittest.main()
