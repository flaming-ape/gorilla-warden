"""Test connection's results in plain words (the initech's standing order, Nov 18): no HTTP codes, setting names or
error-class names on the main line; the technical detail on the Advanced line the dashboard already shows."""
import re
import types
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from gw import conntest

JARGON = re.compile(r"HTTP|\b[1-5]\d\d\b|allow_nonlocal|outbound_proxy|\[server\]|\[upstreams\]|Error\b|/models")


class PlainWordsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.status = 200

        async def models(request):
            return web.json_response({"error": "x"}, status=self.status)

        app = web.Application()
        app.router.add_get("/v1/models", models)
        self.up = TestServer(app, host="127.0.0.1")
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        self.base = f"http://127.0.0.1:{self.up.port}"

    async def run_check(self, status, provider="openai", key="fake-x"):
        self.status = status
        conn = types.SimpleNamespace(kind="api", provider=provider, base_url=self.base + "/v1")
        return await conntest.check(conn, key, False, timeout=10)

    async def test_every_status_plain_with_code_on_advanced_line(self):
        cases = [(401, "fake-x", "rejected the API key"), (403, "fake-x", "rejected the API key"),
                 (401, None, "wants an API key"), (404, "fake-x", "no model list at this address"),
                 (429, "fake-x", "limiting how often"), (500, "fake-x", "problem on its side"),
                 (503, "fake-x", "problem on its side"), (418, "fake-x", "didn't expect")]
        for status, key, words in cases:
            with self.subTest(status=status, key=key):
                r = await self.run_check(status, provider="openai_compatible" if key is None else "openai", key=key)
                self.assertIs(r["ok"], False)
                self.assertIn(words, r["message"])
                self.assertIsNone(JARGON.search(r["message"].replace("127.0.0.1", "")), r["message"])
                self.assertIn(f"HTTP {status}", r["advanced"])
                self.assertEqual(r["status"], status)

    async def test_refusals_before_any_request_are_plain(self):
        for conn, allow in ((types.SimpleNamespace(kind="api", provider="openai", base_url=""), True),
                            (types.SimpleNamespace(kind="api", provider="openai", base_url="https://api.openai.com/v1"),
                             False)):
            with self.subTest(base_url=conn.base_url):
                r = await conntest.check(conn, "fake-x", allow, timeout=10)
                self.assertIs(r["ok"], False)
                self.assertIsNone(JARGON.search(r["message"].replace("127.0.0.1", "")), r["message"])
                self.assertNotIn("http://", r["message"])
                self.assertTrue(r["advanced"])

    async def test_unexpected_answer_names_the_error_only_on_advanced_line(self):
        async def junk(request):
            return web.Response(text="not json", content_type="application/json")
        app = web.Application()
        app.router.add_get("/v1/models", junk)
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        conn = types.SimpleNamespace(kind="api", provider="openai", base_url=f"http://127.0.0.1:{srv.port}/v1")
        r = await conntest.check(conn, "fake-x", False, timeout=10)
        self.assertIs(r["ok"], False)
        self.assertIn("something unexpected", r["message"])
        self.assertIsNone(JARGON.search(r["message"].replace("127.0.0.1", "")), r["message"])
        self.assertIn("Error", r["advanced"])


if __name__ == "__main__":
    unittest.main()
