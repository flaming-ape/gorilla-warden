# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Review of what Warden itself changes under the default config (2026-10-07): a request the provider would accept
must reach it unharmed, and the provider's answer headers that clients act on must reach the agent."""
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, rules
from gw.proxy import make_app

KEY = "fake-default-review-1"


class TrimNeverEmptiesTextTest(unittest.TestCase):
    def test_noise_only_output_is_kept(self):
        """`clear` prints only escape codes: trimmed to "", which Anthropic refuses (empty text block)."""
        for text in ("\x1b[H\x1b[2J", "\x1b[31m\x1b[0m", "\x1b[0m\n"):
            body = {"model": "m", "messages": [
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                                              "content": [{"type": "text", "text": text}]}]}]}
            rules.trim(body, "anthropic")
            self.assertEqual(body["messages"][0]["content"][0]["content"][0]["text"], text)
            body = {"model": "m", "messages": [{"role": "tool", "tool_call_id": "t1", "content": text}]}
            rules.trim(body, "openai")
            self.assertEqual(body["messages"][0]["content"], text)

    def test_noise_around_content_is_still_removed(self):
        self.assertEqual(rules.clean_text("\x1b[32mok\x1b[0m"), "ok")


class ProviderHeadersReachTheAgentTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def err(request):
            return web.json_response({"error": {"type": "api_error", "message": "boom"}}, status=500, headers={
                "x-should-retry": "false", "anthropic-organization-id": "org-1", "openai-processing-ms": "12",
                "openai-organization": "org-x"})

        async def download(request):
            return web.Response(body=b"a,b\n", content_type="text/csv", headers={
                "Content-Disposition": 'attachment; filename="out.csv"', "ETag": '"abc"'})
        up = web.Application()
        up.router.add_post("/v1/messages", err)
        up.router.add_post("/v1/chat/completions", err)
        up.router.add_get("/v1/files/file-1/content", download)
        ups = TestServer(up, host="127.0.0.1")
        await ups.start_server()
        self.addAsyncCleanup(ups.close)
        base = f"http://127.0.0.1:{ups.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = config.Config(db=os.path.join(d.name, "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base}, trim=True, loop_detect=True)
        self.cl = TestClient(TestServer(make_app(cfg)))
        await self.cl.start_server()
        self.addAsyncCleanup(self.cl.close)

    async def test_should_retry_and_org_headers(self):
        """The SDKs obey x-should-retry before the status: without it they retried what the provider said not to."""
        r = await self.cl.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY, "anthropic-version": "2023-06-01"},
                               json={"model": "claude-haiku-4-5", "max_tokens": 5,
                                     "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 500)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertEqual(r.headers.get("anthropic-organization-id"), "org-1")
        r = await self.cl.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                               json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertEqual(r.headers.get("openai-processing-ms"), "12")
        self.assertEqual(r.headers.get("openai-organization"), "org-x")

    async def test_file_download_keeps_its_name(self):
        r = await self.cl.get("/t/initech/team/a/v1/files/file-1/content", headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.read(), b"a,b\n")
        self.assertEqual(r.headers.get("Content-Disposition"), 'attachment; filename="out.csv"')
        self.assertEqual(r.headers.get("ETag"), '"abc"')


if __name__ == "__main__":
    unittest.main()
