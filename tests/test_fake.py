# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app
from gw.formats import ANTHROPIC, OPENAI, SSEParser, accumulator

BIG = "alpha beta gamma delta " * 400  # ~1600 tokens
SPEC = {"job": "j1", "kind": "tool_loop", "final_difficulty": 3, "final_tokens": 20,
        "steps": [{"tool": "read_file", "args": {"path": "a.py"}, "difficulty": 3}]}


def anth(model="claude-sonnet-5-5", cc=True, messages=None, stream=False):
    sys_block = {"type": "text", "text": BIG}
    if cc:
        sys_block["cache_control"] = {"type": "ephemeral"}
    return {"model": model, "max_tokens": 1000, "system": [sys_block], "stream": stream,
            "messages": messages or [{"role": "user", "content": "hi <task-spec>" + json.dumps(SPEC) + "</task-spec>"}]}


class FakeProviderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TestClient(TestServer(make_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def post(self, path, body, key="fake-test"):
        r = await self.client.post(path, json=body, headers={"x-api-key": key, "Authorization": f"Bearer {key}"})
        return r.status, (await r.json() if not body.get("stream") else await r.read())

    async def test_rejects_non_fake_key(self):
        st, _ = await self.post("/v1/messages", anth(), key="sk-real-looking")
        self.assertEqual(st, 401)

    async def test_anthropic_cache_write_then_read(self):
        _, a = await self.post("/v1/messages", anth())
        _, b = await self.post("/v1/messages", anth())
        self.assertGreater(a["usage"]["cache_creation_input_tokens"], 1000)
        self.assertEqual(a["usage"]["cache_read_input_tokens"], 0)
        self.assertEqual(b["usage"]["cache_read_input_tokens"], a["usage"]["cache_creation_input_tokens"])
        _, c = await self.post("/v1/messages", anth(cc=False))
        self.assertEqual(c["usage"]["cache_read_input_tokens"], 0)
        # other key = other org: no read
        _, d = await self.post("/v1/messages", anth(), key="fake-other")
        self.assertEqual(d["usage"]["cache_read_input_tokens"], 0)

    async def test_openai_auto_cache(self):
        body = {"model": "gpt-5", "messages": [{"role": "system", "content": BIG},
                                                {"role": "user", "content": "q"}]}
        _, a = await self.post("/v1/chat/completions", body)
        _, b = await self.post("/v1/chat/completions", body)
        self.assertEqual(a["usage"]["prompt_tokens_details"]["cached_tokens"], 0)
        self.assertGreaterEqual(b["usage"]["prompt_tokens_details"]["cached_tokens"], 1024)
        self.assertEqual(b["usage"]["prompt_tokens_details"]["cached_tokens"] % 128, 0)

    async def test_tier_controls_tool_args(self):
        _, strong = await self.post("/v1/messages", anth())
        _, weak = await self.post("/v1/messages", anth(model="claude-haiku-4-5"))
        tu = lambda r: [b for b in r["content"] if b["type"] == "tool_use"][0]["input"]
        self.assertEqual(tu(strong), {"path": "a.py"})
        self.assertNotEqual(tu(weak), {"path": "a.py"})

    async def test_stream_matches_nonstream(self):
        for fmt, path, body in (
                (ANTHROPIC, "/v1/messages", anth()),
                (OPENAI, "/v1/chat/completions",
                 {"model": "gpt-5", "stream_options": {"include_usage": True},
                  "messages": [{"role": "user", "content": "x <task-spec>" + json.dumps(SPEC) + "</task-spec>"}]})):
            _, full = await self.post(path, dict(body, stream=False))
            _, raw = await self.post(path, dict(body, stream=True))
            acc, p = accumulator(fmt), SSEParser()
            for _, data in p.feed(raw):
                acc.add(data)
            res = acc.result()
            if fmt == ANTHROPIC:
                self.assertEqual(res["content"], full["content"])
            else:
                self.assertEqual(res["choices"][0]["message"]["tool_calls"],
                                 full["choices"][0]["message"]["tool_calls"])
                self.assertEqual(res["usage"]["completion_tokens"], full["usage"]["completion_tokens"])


if __name__ == "__main__":
    unittest.main()


class RateLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_rpm_and_cache_reads_free(self):
        from fakeprovider.server import make_app as mk
        c = TestClient(TestServer(mk(rpm=3, itpm=10_000)))
        await c.start_server()
        try:
            h = {"x-api-key": "fake-rl"}
            body = anth()
            codes = []
            for _ in range(4):
                r = await c.post("/v1/messages", json=body, headers=h)
                codes.append(r.status)
                last = r
            self.assertEqual(codes, [200, 200, 200, 429])          # 4th request in the minute is over 3 rpm
            self.assertGreaterEqual(int(last.headers["retry-after"]), 1)
            self.assertEqual((await last.json())["error"]["type"], "rate_limit_error")
        finally:
            await c.close()
        c = TestClient(TestServer(mk(rpm=60)))           # token bucket: 60/min refills at 1 per second
        await c.start_server()
        try:
            h = {"x-api-key": "fake-rl-bucket"}
            codes = [(await c.post("/v1/messages", json=anth(), headers=h)).status for _ in range(61)]
            self.assertEqual(codes.count(429), 1)             # a full minute's allowance can go at once
            await asyncio.sleep(1.1)                          # ... and capacity comes back continuously,
            self.assertEqual((await c.post("/v1/messages", json=anth(), headers=h)).status, 200)   # not after 60 s
        finally:
            await c.close()
        c = TestClient(TestServer(mk(otpm=60)))            # output tokens: refused once the bucket is spent
        await c.start_server()
        try:
            h = {"x-api-key": "fake-rl-otpm"}
            st = [(await c.post("/v1/messages", json=anth(), headers=h)).status for _ in range(6)]
            self.assertIn(429, st)
            led = await (await c.get("/_test/ledger", headers=h)).json()
            self.assertGreater(led["rate_limited_by"].get("output_tokens", 0), 0)
        finally:
            await c.close()
        c = TestClient(TestServer(mk(itpm=5000)))
        await c.start_server()
        try:
            h = {"x-api-key": "fake-rl2"}
            st = [(await c.post("/v1/messages", json=anth(), headers=h)).status for _ in range(4)]
            self.assertEqual(st, [200, 200, 200, 200])   # ~1.6k-token prefix cached: reads don't count towards 5k ITPM
            st2 = [(await c.post("/v1/messages", json=anth(cc=False), headers={"x-api-key": "fake-rl3"})).status
                   for _ in range(4)]
            self.assertIn(429, st2)                          # same requests uncached: limit reached
        finally:
            await c.close()
