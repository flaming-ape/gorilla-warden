# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Gate 1 (docs/beta-ui-list.md item 6): requests shaped like those of coding agents whose own runs wait for a person
(harness/real_grok_cli.py, harness/real_continue.py), through the whole proxy to a stand-in provider. Shapes read from
their source: grok-cli 0.0.34 streams Chat Completions with tools and xAI's `search_parameters` on every request;
Continue CLI 1.5.47 streams Chat Completions with `stream_options.include_usage` to any address but api.openai.com."""
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, REGISTRY, make_app

TOOLS = [{"type": "function", "function": {"name": "view_file", "description": "View a file",
                                           "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                          "required": ["path"]}}}]


class AgentShapeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def up(request):
            body = await request.json()
            self.seen.append((request.path, request.headers.get("Authorization"), body))
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"}}]},
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 3, "total_tokens": 123}}]
            for c in chunks:
                await r.write(b"data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk",
                                                      "model": body["model"]} | c).encode() + b"\n\n")
            await r.write(b"data: [DONE]\n\n")
            await r.write_eof()
            return r
        upapp = web.Application()
        upapp.router.add_route("*", "/{tail:.*}", up)
        self.up = TestServer(upapp)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        url = f"http://127.0.0.1:{self.up.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": url, "anthropic": url}, loop_detect=True)
        self.app = make_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        reg = self.app[REGISTRY]
        self.tok = {"grok-cli": reg.add_agent("initech", "coders", "grok-cli",
                                              reg.add_connection("xAI", "api", "xai", url, "fake-xai-stored"), {})[1],
                    "continue": reg.add_agent("initech", "coders", "continue",
                                              reg.add_connection("OpenAI", "api", "openai", url, "fake-oai-stored"),
                                              {})[1]}

    def rows(self):
        self.app[ENGINE].store.flush()
        db = sqlite3.connect(self.cfg.db)
        try:
            return db.execute("SELECT agent, fmt, model, stream, status, input, output, priced, cost_usd "
                              "FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def send(self, agent, body):
        r = await self.client.post("/v1/chat/completions", json=body,
                                   headers={"Authorization": f"Bearer {self.tok[agent]}"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertIn(b"Hi", await r.read())

    async def test_grok_cli_live_search_setting_removed_for_xai(self):
        # Initech, Nov 12 (option A): xAI retired Live Search and answers 410 to any request with search_parameters
        # (the initech's real-key run, Nov 12); Warden removes that one setting on xAI API requests. Before: forwarded as is.
        body = {"model": "grok-4.3", "messages": [{"role": "user", "content": "Say hi."}], "tools": TOOLS,
                "tool_choice": "auto", "temperature": 0.7, "max_tokens": 1536, "stream": True,
                "search_parameters": {"mode": "off"}}
        await self.send("grok-cli", body)
        path, auth, sent = self.seen[-1]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer fake-xai-stored"))
        self.assertNotIn("search_parameters", sent)
        for k in ("model", "messages", "tools", "tool_choice", "temperature", "max_tokens", "stream"):
            self.assertEqual(sent[k], body[k], k)                       # nothing else changes
        agent, fmt, model, stream, status, i, o, priced, cost = self.rows()[-1]
        self.assertEqual((agent, fmt, model, stream, status, i, o), ("grok-cli", "openai", "grok-4.3", 1, 200, 120, 3))
        self.assertTrue(priced)
        self.assertGreater(cost, 0)
        db = sqlite3.connect(self.cfg.db)
        try:
            self.app[ENGINE].store.flush()
            self.assertIn("xai_live_search_removed", db.execute("SELECT rules FROM requests ORDER BY id DESC").fetchone()[0])
        finally:
            db.close()
        body["search_parameters"] = {"mode": "auto"}                    # any mode: xAI refuses them all
        await self.send("grok-cli", body)
        self.assertNotIn("search_parameters", self.seen[-1][2])

    async def test_live_search_setting_kept_for_other_providers(self):
        body = {"model": "gpt-5-mini", "messages": [{"role": "user", "content": "Say hi."}], "stream": True,
                "search_parameters": {"mode": "off"}}
        await self.send("continue", body)                               # an OpenAI connection: not touched
        self.assertEqual(self.seen[-1][2]["search_parameters"], {"mode": "off"})

    async def test_continue_stream_with_usage(self):
        body = {"model": "gpt-5-mini", "messages": [{"role": "system", "content": "You are an agent."},
                                                    {"role": "user", "content": "Say hi."}],
                "stream": True, "stream_options": {"include_usage": True}, "tools": TOOLS}
        await self.send("continue", body)
        path, auth, sent = self.seen[-1]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer fake-oai-stored"))
        self.assertEqual(sent["stream_options"], {"include_usage": True})
        agent, fmt, model, stream, status, i, o, priced, cost = self.rows()[-1]
        self.assertEqual((agent, fmt, stream, status, i, o), ("continue", "openai", 1, 200, 120, 3))
        self.assertTrue(priced)
        self.assertGreater(cost, 0)



class LiveSearchRuleTest(unittest.TestCase):
    """The rule itself: only xAI, only API-key traffic, only that one setting."""
    def ctx(self, provider="xai", kind="api", billing="api"):
        from gw.proxy import Ctx
        c = Ctx.__new__(Ctx)
        c.conn_provider, c.conn_kind, c.billing, c.rules = provider, kind, billing, []
        return c

    def test_only_xai_api_traffic(self):
        from gw.proxy import without_xai_live_search
        body = {"model": "grok-4.3", "messages": [], "search_parameters": {"mode": "off"}, "x": 1}
        self.assertEqual(without_xai_live_search(body, self.ctx()), {"model": "grok-4.3", "messages": [], "x": 1})
        self.assertIn("search_parameters", body)                        # the agent's own body isn't changed in place
        for c in (self.ctx(kind="subscription"), self.ctx(billing="subscription"), self.ctx(provider="openai"),
                  self.ctx(provider=None)):
            self.assertIs(without_xai_live_search(body, c), body)
            self.assertEqual(c.rules, [])


if __name__ == "__main__":
    unittest.main()
