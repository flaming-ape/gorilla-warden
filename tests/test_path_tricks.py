# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Addresses that the provider would read as a different call than Warden checked. The provider's address is built
from the path, and "." / ".." segments are resolved on the way out, so ".../models/<allowed>/../<other>:generateContent"
reached the provider as a chat call to <other> while Warden logged an unknown pass-through (no model policy). An
encoded "/" (%2F) in a Gemini model name was read as model None and sent as ".../models/None:...". A tuned Gemini
model (/tunedModels/<name>:generateContent) wasn't under the model policy."""
import os
import tempfile
import unittest

import yarl
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import REGISTRY, make_app as proxy_app

GEMINI = {"contents": [{"role": "user", "parts": [{"text": "a"}]}]}
CHAT = {"model": "gpt-5-mini", "messages": [{"role": "user", "content": "a"}]}


class PathTricksTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def respond(request):
            await request.read()
            self.seen.append(request.raw_path)
            return web.json_response({"usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
                                      "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        up_app = web.Application()
        up_app.router.add_route("*", "/{tail:.*}", respond)
        up = TestServer(up_app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        u = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "p.db"),
                            upstreams={"openai": u, "anthropic": u, "google": u})
        app = proxy_app(cfg)
        reg = app[REGISTRY]
        g = reg.add_connection("g", "api", "google", u, "fake-google-1")
        o = reg.add_connection("o", "api", "openai", u, "fake-openai-1")
        _, self.listed = reg.add_agent("initech", "t", "listed", g, {"on_limit": "block",
                                                                  "allowed_models": ["gemini-2.5-flash"]})
        _, self.budget = reg.add_agent("initech", "t", "budget", g, {"on_limit": "block", "max_usd_per_day": 5})
        _, self.oai = reg.add_agent("initech", "t", "oai", o, {"on_limit": "block", "max_usd_per_day": 5})
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, path, body, headers):
        """The path sent exactly as written (an HTTP client would resolve its dot segments first)."""
        self.seen.clear()
        url = yarl.URL(f"http://127.0.0.1:{self.client.port}{path}", encoded=True)
        async with self.client.session.post(url, json=body, headers=headers) as r:
            return r.status, await r.text()

    def rules(self, agent):
        db = self.client.server.app[REGISTRY].db
        return [r[0] for r in db.execute("SELECT rules FROM requests WHERE agent = ? ORDER BY id", (agent,))]

    async def test_plain_calls_still_go_through(self):
        st, text = await self.post("/v1beta/models/gemini-2.5-flash:generateContent", GEMINI,
                                   {"x-goog-api-key": self.listed})
        self.assertEqual(st, 200, text)
        st, text = await self.post("/v1/chat/completions", CHAT, {"Authorization": f"Bearer {self.oai}"})
        self.assertEqual(st, 200, text)
        self.assertEqual(len(self.seen), 1)

    async def test_dot_segments_are_refused_before_sending(self):
        cases = [(self.listed, "/v1beta/models/gemini-2.5-flash/../gemini-2.5-pro:generateContent", GEMINI, "g"),
                 (self.budget, "/v1beta/models/x/../gemini-2.5-pro:generateContent", GEMINI, "g"),
                 (self.budget, "/v1beta/./models/gemini-2.5-pro:generateContent", GEMINI, "g"),
                 (self.oai, "/v1/x/../chat/completions", CHAT, "o"),
                 (self.oai, "/v1/chat%2F..%2Fchat/completions", CHAT, "o")]
        for tok, path, body, kind in cases:
            with self.subTest(path=path):
                h = {"x-goog-api-key": tok} if kind == "g" else {"Authorization": f"Bearer {tok}"}
                st, text = await self.post(path, body, h)
                self.assertEqual(st, 400, text)
                self.assertIn("'.' or '..' path segments", text)
                self.assertEqual(self.seen, [])
        self.assertIn("blocked:dot_path", self.rules("budget")[-1])

    async def test_encoded_slash_in_a_gemini_model_is_refused(self):
        for tok in (self.listed, self.budget):
            for path in ("/v1beta/models/gemini-2.5-flash%2F..%2Fgemini-2.5-pro:generateContent",
                         "/v1beta/models/gemini-2.5-flash%2F..%2Fgemini-2.5-pro:streamGenerateContent?alt=sse",
                         "/v1beta/models/a%2Fb:generateContent"):
                with self.subTest(path=path):
                    st, text = await self.post(path, GEMINI, {"x-goog-api-key": tok})
                    self.assertEqual(st, 400, text)
                    self.assertIn("contains '/'", text)
                    self.assertEqual(self.seen, [])

    async def test_tuned_model_is_under_the_model_list(self):
        st, text = await self.post("/v1beta/tunedModels/my-tuned:generateContent", GEMINI,
                                   {"x-goog-api-key": self.listed})
        self.assertEqual(st, 403, text)
        self.assertIn("tunedModels/my-tuned is not allowed", text)
        self.assertEqual(self.seen, [])
        reg = self.client.server.app[REGISTRY]
        aid = next(a.id for a in reg.agents() if a.name == "listed")
        reg.update_agent(aid, settings={"on_limit": "block",
                                        "allowed_models": ["gemini-2.5-flash", "tunedModels/my-tuned"]})
        st, text = await self.post("/v1beta/tunedModels/my-tuned:generateContent", GEMINI,
                                   {"x-goog-api-key": self.listed})
        self.assertEqual(st, 200, text)
        self.assertEqual(self.seen, ["/v1beta/tunedModels/my-tuned:generateContent"])


if __name__ == "__main__":
    unittest.main()
