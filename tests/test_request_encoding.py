# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A request body that says Content-Encoding: gzip but can't be unpacked: before, aiohttp raised as the proxy read it
and the agent got a bare 500 (which SDKs retry), not a 400 in its provider's error format. Packed bodies that are
fine (gzip) are unpacked and sent on as plain JSON."""
import gzip
import json
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import make_app as proxy_app

AUTH = {"Authorization": "Bearer fake-enc-123", "Content-Type": "application/json", "Content-Encoding": "gzip"}
CHAT = {"model": "gpt-5-mini", "messages": [{"role": "user", "content": "hi"}]}
ANSWER = {"id": "c1", "object": "chat.completion", "model": "gpt-5-mini",
          "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}


class RequestEncodingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def answer(r):
            self.seen.append(await r.json())
            return web.json_response(ANSWER)
        app = web.Application()
        app.router.add_post("/v1/chat/completions", answer)
        app.router.add_post("/v1/embeddings", answer)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        u = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(d.name, "t.db"), test_mode=True, upstreams={"openai": u, "anthropic": u})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_gzip_body_unpacked(self):
        r = await self.client.post("/t/initech/team/a/v1/chat/completions", data=gzip.compress(json.dumps(CHAT).encode()),
                                   headers=AUTH)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.seen, [CHAT])

    async def test_bad_gzip_body_is_400(self):
        for path in ("/v1/chat/completions", "/v1/embeddings"):     # a chat call and a pass-through call
            r = await self.client.post("/t/initech/team/a" + path, data=b"not gzip at all", headers=AUTH)
            self.assertEqual(r.status, 400, path)
            self.assertIn("can't be read", (await r.json())["error"]["message"])
        self.assertEqual(self.seen, [])

    async def test_bad_gzip_body_on_ollama_api_closes_connection(self):
        # reshaped into Ollama's error format, the 400 must still close the connection (rest of the body unread)
        r = await self.client.post("/t/initech/team/a/api/chat", data=b"not gzip at all", headers=AUTH)
        self.assertEqual(r.status, 400)
        self.assertIsInstance((await r.json())["error"], str)
        self.assertEqual(r.headers.get("Connection", "").lower(), "close")


if __name__ == "__main__":
    unittest.main()
