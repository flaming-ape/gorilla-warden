# SPDX-License-Identifier: Apache-2.0
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.pricing import Usage, cost
from gw.proxy import ENGINE, REGISTRY, make_app, whole_counts


class WholeCountsTest(unittest.TestCase):
    def test_one_hour_writes_without_a_total_still_count(self):
        # a compatible server sends cache_creation.ephemeral_1h_input_tokens but no cache_creation_input_tokens
        u = whole_counts(Usage(input=10, cache_write=0, cache_write_1h=5000, output=20))
        self.assertEqual(u.cache_write, 5000)
        self.assertGreater(cost("claude-sonnet-5-5", u), cost("claude-sonnet-5-5", Usage(input=10, output=20)))

    def test_consistent_counts_unchanged(self):
        u = whole_counts(Usage(input=10, cache_write=6000, cache_write_1h=5000, output=20))
        self.assertEqual((u.cache_write, u.cache_write_1h), (6000, 5000))



class StringCountsTest(unittest.TestCase):
    """Audit F-006: counts sent as strings ("prompt_tokens": "50"). Before, the OpenAI and Responses readers
    raised (str - int) before whole_counts could read them, so a chat answer fell back to an estimate and a
    pass-through logged 0; Google's read them as 0. Every adapter reads them now, as Anthropic's did."""

    def test_every_adapter_reads_string_counts(self):
        openai = providers.get("openai").usage({"usage": {"prompt_tokens": "50", "completion_tokens": "7",
                                                           "prompt_tokens_details": {"cached_tokens": "10"}}})
        self.assertEqual((openai.input, openai.cache_read, openai.output), (40, 10, 7))
        resp = providers.get("openai-responses").usage({"usage": {"input_tokens": "50", "output_tokens": "7",
                                                                  "input_tokens_details": {"cached_tokens": "10"}}})
        self.assertEqual((resp.input, resp.cache_read, resp.output), (40, 10, 7))
        google = providers.get("google").usage({"usageMetadata": {"promptTokenCount": "50", "candidatesTokenCount": "7",
                                                                  "cachedContentTokenCount": "10"}})
        self.assertEqual((google.input, google.cache_read, google.output), (40, 10, 7))
        anth = providers.get("anthropic").usage({"usage": {"input_tokens": "50", "output_tokens": "7",
                                                           "cache_read_input_tokens": "10",
                                                           "server_tool_use": {"web_search_requests": "2"}}})
        self.assertEqual((anth.input, anth.cache_read, anth.output, anth.web_searches), (50, 10, 7, 2))

    def test_odd_values_are_zero_not_a_crash(self):
        for odd in ("x", None, [1], {"a": 1}, True, "nan", "1e999", -5):
            u = whole_counts(providers.get("openai").usage({"usage": {"prompt_tokens": odd, "completion_tokens": odd,
                                                                       "prompt_tokens_details": odd}}))
            self.assertEqual((u.input, u.output), (0, 0), odd)
            u = whole_counts(providers.get("openai-responses").usage({"usage": {"input_tokens": odd,
                                                                                 "input_tokens_details": odd}}))
            self.assertEqual(u.input, 0, odd)
        self.assertEqual(providers.get("openai").usage({"usage": {"prompt_tokens": "12.0"}}).input, 12)


class StringCountsProxyTest(unittest.IsolatedAsyncioTestCase):
    """The auditor's run (h, agent o-str): string counts of 100,000 in and 10,000 out
    were logged as an estimate (19 in, 26 out, rule usage_estimated) for chat and Responses, and as 0 for an
    embeddings pass-through."""

    async def asyncSetUp(self):
        async def h(r):
            body = await r.json()
            m, p = body.get("model"), r.path
            if p.endswith("/chat/completions"):
                return web.json_response({"id": "x", "object": "chat.completion", "model": m, "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": "100000", "completion_tokens": "10000", "total_tokens": "110000"}})
            if p.endswith("/responses"):
                return web.json_response({"id": "r", "object": "response", "model": m, "status": "completed",
                    "output": [{"type": "message", "role": "assistant", "content": [
                        {"type": "output_text", "text": "Hello"}]}],
                    "usage": {"input_tokens": "100000", "output_tokens": "10000", "total_tokens": "110000"}})
            return web.json_response({"object": "list", "model": m, "data": [
                {"object": "embedding", "index": 0, "embedding": [0.1]}],
                "usage": {"prompt_tokens": "100000", "total_tokens": "100000"}})
        app = web.Application()
        app.router.add_post("/{t:.*}", h)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        url = f"http://127.0.0.1:{up.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": url, "anthropic": url})
        self.app = make_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        reg = self.app[REGISTRY]
        self.token = reg.add_agent("casey", "t", "o-str", reg.add_connection("o", "api", "openai", url, "fake-o"))[1]

    async def test_counted_from_the_answer(self):
        h = {"Authorization": "Bearer " + self.token}
        for path, body in (("/v1/chat/completions", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}),
                           ("/v1/responses", {"model": "gpt-4o", "input": "hi"}),
                           ("/v1/embeddings", {"model": "text-embedding-3-small", "input": "hi"})):
            r = await self.client.post(path, json=body, headers=h)
            self.assertEqual(r.status, 200, await r.text())
        self.app[ENGINE].store.flush()
        rows = sqlite3.connect(self.cfg.db).execute("SELECT input, output, rules FROM requests ORDER BY id").fetchall()
        self.assertEqual([(i, o) for i, o, _ in rows], [(100000, 10000), (100000, 10000), (100000, 0)])
        self.assertFalse(any("usage_estimated" in r for _, _, r in rows), rows)


if __name__ == "__main__":
    unittest.main()
