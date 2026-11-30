# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""An agent token belongs to one connection, so to one provider: used on another provider's request format it is
refused before anything is sent, and on its own format only its connection's key goes out, in that provider's
header. Credentials the agent adds beside its token (another header, a Gemini `?key=`) never reach the provider,
and neither does the token."""
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import REGISTRY, make_app as proxy_app

KEYS = {"openai": "fake-OPENAI-KEY-1", "anthropic": "fake-ANTHROPIC-KEY-1", "google": "fake-GOOGLE-KEY-1"}
GEMINI = {"contents": [{"role": "user", "parts": [{"text": "a"}]}]}
# request kind: (method, path, body, how the token is sent, provider whose format it is)
REQUESTS = {
    "chat": ("POST", "/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "a"}]},
             "bearer", "openai"),
    "responses": ("POST", "/v1/responses", {"model": "gpt-5", "input": "a"}, "bearer", "openai"),
    "embeddings": ("POST", "/v1/embeddings", {"model": "text-embedding-3-small", "input": "a"}, "bearer", "openai"),
    "messages": ("POST", "/v1/messages", {"model": "claude-sonnet-4-5", "max_tokens": 5,
                                          "messages": [{"role": "user", "content": "a"}]}, "x-api-key", "anthropic"),
    "count_tokens": ("POST", "/v1/messages/count_tokens", {"model": "claude-sonnet-4-5",
                                                           "messages": [{"role": "user", "content": "a"}]},
                     "x-api-key", "anthropic"),
    "gemini": ("POST", "/v1beta/models/gemini-2.5-flash:generateContent", GEMINI, "x-goog-api-key", "google"),
    "gemini_query_key": ("POST", "/v1beta/models/gemini-2.5-flash:generateContent?key={t}", GEMINI, "query",
                         "google"),
    "gemini_models": ("GET", "/v1beta/models", None, "x-goog-api-key", "google"),
}
# the header each provider's key goes in
KEY_HEADER = {"openai": "authorization", "anthropic": "x-api-key", "google": "x-goog-api-key"}
CRED_HEADERS = ("authorization", "x-api-key", "x-goog-api-key", "api-key")


class CrossFormatKeysTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []     # (connection, path, credential headers, query) per request that reached a provider

        def stub(name):
            async def respond(request):
                await request.read()
                self.seen.append((name, request.path, {k.lower(): v for k, v in request.headers.items()
                                                       if k.lower() in CRED_HEADERS}, request.query_string))
                return web.json_response({"usage": {"input_tokens": 1, "output_tokens": 1}})
            app = web.Application()
            app.router.add_route("*", "/{tail:.*}", respond)
            return app
        ups = {}
        for name in ("openai", "anthropic", "google", "default"):
            s = TestServer(stub(name))
            await s.start_server()
            self.addAsyncCleanup(s.close)
            ups[name] = f"http://127.0.0.1:{s.port}"
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "x.db"), upstreams={"openai": ups["default"],
                                                                   "anthropic": ups["default"],
                                                                   "google": ups["default"]})
        app = proxy_app(cfg)
        reg = app[REGISTRY]
        self.tokens = {}
        for prov, key in KEYS.items():
            cid = reg.add_connection(prov, "api", prov, ups[prov], key)
            _, self.tokens[prov] = reg.add_agent("initech", "t", f"a-{prov}", cid)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def send(self, method, path, body, headers):
        self.seen.clear()
        r = await self.client.request(method, path, json=body, headers=headers)
        return r.status, await r.text()

    def sent_creds(self) -> str:
        return " ".join(" ".join(h.values()) + " " + q for _, _, h, q in self.seen)

    async def test_token_only_works_on_its_own_providers_format(self):
        for prov, tok in self.tokens.items():
            for kind, (method, path, body, how, fmt_prov) in REQUESTS.items():
                with self.subTest(token=prov, request=kind):
                    headers = {"bearer": {"Authorization": f"Bearer {tok}"},
                               "x-api-key": {"x-api-key": tok, "anthropic-version": "2023-06-01"},
                               "x-goog-api-key": {"x-goog-api-key": tok}, "query": {}}[how]
                    status, text = await self.send(method, path.replace("{t}", tok), body, headers)
                    if fmt_prov != prov:
                        self.assertEqual(status, 400, text)
                        self.assertIn("which does not accept", text)
                        self.assertEqual(self.seen, [])
                        continue
                    self.assertEqual(status, 200, text)
                    self.assertEqual(len(self.seen), 1)
                    conn, _, creds, query = self.seen[0]
                    self.assertEqual(conn, prov)       # the agent's connection, not the default upstream
                    want = f"Bearer {KEYS[prov]}" if prov == "openai" else KEYS[prov]
                    self.assertEqual(creds, {KEY_HEADER[prov]: want})
                    self.assertNotIn("gw-", query)
                    self.assertNotIn("key=", query)

    async def test_credentials_beside_the_token_are_not_sent(self):
        personal = "fake-PERSONAL-KEY-9"
        cases = [
            ("openai", "/v1/chat/completions", REQUESTS["chat"][2],
             {"Authorization": "Bearer {t}", "x-api-key": personal, "x-goog-api-key": personal}),
            ("openai", "/v1/chat/completions", REQUESTS["chat"][2],      # the token in the other header
             {"Authorization": f"Bearer {personal}", "x-api-key": "{t}"}),
            ("anthropic", "/v1/messages", REQUESTS["messages"][2],
             {"x-api-key": "{t}", "Authorization": f"Bearer {personal}", "anthropic-version": "2023-06-01"}),
            ("google", f"/v1beta/models/gemini-2.5-flash:generateContent?key={personal}", GEMINI,
             {"x-goog-api-key": "{t}", "Authorization": f"Bearer {personal}"}),
        ]
        for prov, path, body, headers in cases:
            with self.subTest(token=prov, headers=sorted(headers)):
                tok = self.tokens[prov]
                status, text = await self.send("POST", path, body,
                                               {k: v.replace("{t}", tok) for k, v in headers.items()})
                self.assertEqual(status, 200, text)
                sent = self.sent_creds()
                self.assertNotIn(personal, sent)
                self.assertNotIn(tok, sent)
                self.assertIn(KEYS[prov], sent)


if __name__ == "__main__":
    unittest.main()
