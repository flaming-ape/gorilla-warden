# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Probe round 10: stream events the reader can't follow (a delta or usage that isn't an object, a tool-call index
that isn't a number) and a streamed pass-through answer cut by the provider. Before, the first ended the stream as a
500 (traceback, no error event, nothing counted); the second was logged with no usage though the provider had
reported it, so a block-mode agent's spend escaped its limits."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient

from gw import config, formats
from gw.proxy import ENGINE, make_app as proxy_app
from tests.test_upstream_errors import ProductionServer
from tests.waits import async_until

AUTH = {"Authorization": "Bearer fake-odd-123"}
XAUTH = {"x-api-key": "fake-odd-123", "anthropic-version": "2023-06-01"}


def sse(obj) -> bytes:
    return b"data: " + (obj if isinstance(obj, bytes) else json.dumps(obj).encode()) + b"\n\n"


ANTHROPIC = [
    {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                                          "model": "claude-sonnet-4-5", "content": [],
                                          "usage": {"input_tokens": 100, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": "not an object"},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 50}},
    {"type": "message_stop"}]
OPENAI = [
    {"id": "c", "model": "gpt-5", "choices": [{"index": 0, "delta": {"tool_calls": [
        {"function": {"name": "a"}}, {"index": "1", "function": {"name": "b"}}, {"index": [2]}]}}]},
    {"id": "c", "model": "gpt-5", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 50}}]


class OddEventsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def stream(events, cut=False):
            async def h(request):
                r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await r.prepare(request)
                for e in events:
                    await r.write(sse(e))
                    await asyncio.sleep(0.01)
                if cut:
                    request.transport.close()
                    return r
                await r.write(sse(b"[DONE]"))
                await r.write_eof()
                return r
            return h
        app = web.Application()
        app.router.add_post("/v1/messages", await stream(ANTHROPIC))
        app.router.add_post("/v1/chat/completions", await stream(OPENAI))
        app.router.add_post("/v1/completions", await stream([
            {"object": "text_completion", "model": "gpt-5-mini", "choices": [{"text": "z" * 400, "index": 0}]},
            {"choices": [], "usage": {"prompt_tokens": 5000, "completion_tokens": 400}}], cut=True))
        up = ProductionServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": base, "anthropic": base})
        self.client = TestClient(ProductionServer(proxy_app(self.cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        self.client.server.app[ENGINE].store.flush()
        return sqlite3.connect(self.cfg.db).execute("SELECT model, status, input, output FROM requests").fetchall()

    async def test_anthropic_event_with_odd_delta(self):
        r = await self.client.post("/t/initech/team/a/v1/messages", headers=XAUTH, json={
            "model": "claude-sonnet-4-5", "max_tokens": 10, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        text = await r.text()
        self.assertIn("message_stop", text)   # the whole stream reached the agent
        self.assertEqual(self.rows(), [("claude-sonnet-4-5", 200, 100, 50)])

    async def test_openai_tool_call_index_not_a_number(self):
        r = await self.client.post("/t/initech/team/a/v1/chat/completions", headers=AUTH, json={
            "model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        self.assertTrue((await r.text()).rstrip().endswith("data: [DONE]"))
        self.assertEqual(self.rows(), [("gpt-5", 200, 100, 50)])

    async def test_cut_passthrough_stream_counts_reported_usage(self):
        r = await self.client.post("/t/initech/team/a/v1/completions", headers=AUTH, json={
            "model": "gpt-5-mini", "stream": True, "prompt": "hi"})
        try:
            await r.read()
        except Exception:
            pass   # the provider dropped the connection: so does Gorilla Warden
        self.assertTrue(await async_until(lambda: self.rows()))
        self.assertEqual(self.rows(), [("gpt-5-mini", 502, 5000, 400)])

    async def test_agent_gone_before_the_answer_starts_is_not_a_provider_error(self):
        """Before, an agent that hung up while the provider was still thinking was logged as a provider 502
        ("upstream connection error: ClientConnectionResetError"): the failed write was the response's start."""
        arrived = []

        async def slow(request):
            arrived.append(request.path)
            await asyncio.sleep(0.5)
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(sse(OPENAI[1]) + sse(b"[DONE]"))
            return r
        app = web.Application()
        app.router.add_post("/{tail:.*}", slow)
        up = ProductionServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.cfg.upstreams["openai"] = f"http://127.0.0.1:{up.port}"
        for n, path in enumerate(("/v1/chat/completions", "/v1/completions"), 1):
            body = json.dumps({"model": "gpt-5", "stream": True, "messages": [], "prompt": "hi"}).encode()
            _reader, writer = await asyncio.open_connection("127.0.0.1", self.client.port)
            writer.write(f"POST /t/initech/team/a{path} HTTP/1.1\r\nHost: x\r\nAuthorization: {AUTH['Authorization']}\r\n"
                         f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
            self.assertTrue(await async_until(lambda: len(arrived) == n))   # the provider is now thinking
            writer.close()
        self.assertTrue(await async_until(lambda: len(self.rows()) >= 2))
        self.client.server.app[ENGINE].store.flush()
        got = sqlite3.connect(self.cfg.db).execute("SELECT status, error FROM requests").fetchall()
        self.assertEqual(sorted(e for _, e in got), ["agent closed the connection"] * 2)

    def test_odd_index_is_not_cached(self):
        acc = formats.OpenAIAccumulator()
        for e in OPENAI:
            acc.add(json.dumps(e))
        resp = acc.result()
        self.assertTrue(resp.get("_gw_incomplete"))
        self.assertEqual([c["function"]["name"] for c in resp["choices"][0]["message"]["tool_calls"]], ["a"])


if __name__ == "__main__":
    unittest.main()
