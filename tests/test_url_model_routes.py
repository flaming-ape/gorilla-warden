# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A format that carries the model and streaming in the URL (Google's /v1beta/models/{model}:generateContent,
docs/design-google-adapter.md): the adapter's routes reach the engine with every prefix and with doubled slashes,
the engine reads the model and streaming copied into the body, and the provider gets its own path and the body
without them. A stand-in adapter (OpenAI answers, model in the URL) plays the format here."""
import json
import os
import re
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.providers.openai_compat import OpenAICompatAdapter
from gw.proxy import ENGINE, make_app

KEY = "fake-url-model-key"
_PATH = re.compile(r"/v9/models/([^/:]+):(chat|streamChat)$")


class UrlModelAdapter(OpenAICompatAdapter):
    fmt, upstream, view_fmt = "urlmodel", "openai", "openai"
    path = "/v9/models/-:chat"            # never called as such; the routes are the real paths
    routes = ("/v9/models/{model}:chat", "/v9/models/{model}:streamChat")

    def matches(self, path):
        return bool(_PATH.search(path))

    def from_request(self, path, body):
        m = _PATH.search(path)
        return {**body, "model": m.group(1), "stream": m.group(2) == "streamChat"} if m else body

    def to_upstream(self, body):
        body = dict(body)
        model, stream = body.pop("model", ""), body.pop("stream", False)
        body.pop("stream_options", None)
        return f"/v9/models/{model}:{'streamChat' if stream else 'chat'}", body


def answer(model):
    return {"id": "c1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}


class UrlModelRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        providers.ADAPTERS["urlmodel"] = UrlModelAdapter()
        self.addCleanup(providers.ADAPTERS.pop, "urlmodel")
        self.seen = []

        async def up(request):
            self.seen.append((request.path, await request.json()))
            return web.json_response(answer("gpt-5-mini"))
        upapp = web.Application()
        upapp.router.add_route("*", "/{tail:.*}", up)
        self.up = TestServer(upapp)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        d = tempfile.mkdtemp()
        url = f"http://127.0.0.1:{self.up.port}"
        self.cfg = config.Config(db=os.path.join(d, "t.db"), test_mode=True, upstreams={"openai": url, "anthropic": url})
        self.app = make_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        self.app[ENGINE].store.flush()
        db = sqlite3.connect(self.cfg.db)
        try:
            return db.execute("SELECT fmt, agent, orig_model, stream, status, input, output FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def test_routes_prefixes_and_doubled_slashes(self):
        body = {"messages": [{"role": "user", "content": "hello"}], "temperature": 0}
        for path in ("/v9/models/gpt-5-mini:chat", "/t/initech/team/bot/v9/models/gpt-5-mini:chat",
                     "/a/initech/bot2/v9/models/gpt-5-mini:chat", "/v9//models/gpt-5-mini:chat"):
            with self.subTest(path=path):
                r = await self.client.post(path, json=body, headers={"Authorization": f"Bearer {KEY}"})
                self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([p for p, _ in self.seen], ["/v9/models/gpt-5-mini:chat"] * 4)
        self.assertTrue(all(b == body for _, b in self.seen), self.seen)     # no model or stream added for the provider
        rows = self.rows()
        self.assertEqual([r[:5] for r in rows], [("urlmodel", "default", "gpt-5-mini", 0, 200),
                                                 ("urlmodel", "bot", "gpt-5-mini", 0, 200),
                                                 ("urlmodel", "bot2", "gpt-5-mini", 0, 200),
                                                 ("urlmodel", "default", "gpt-5-mini", 0, 200)])
        self.assertTrue(all(i == 12 and o == 3 for *_, i, o in rows))

    async def test_streaming_flag_from_the_url(self):
        r = await self.client.post("/v9/models/gpt-5-mini:streamChat", json={"messages": [{"role": "user", "content": "x"}]},
                                   headers={"Authorization": f"Bearer {KEY}"})
        await r.read()
        self.assertEqual(self.seen[0][0], "/v9/models/gpt-5-mini:streamChat")
        self.assertNotIn("stream", self.seen[0][1])
        self.assertEqual(self.rows()[0][3], 1)

    async def test_other_formats_unchanged(self):
        body = {"model": "gpt-5-mini", "messages": [{"role": "user", "content": "x"}]}
        r = await self.client.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.seen, [("/v1/chat/completions", body)])


if __name__ == "__main__":
    unittest.main()
