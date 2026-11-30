# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-014 (the initech's Nov 2 decision): a Responses request that continues a conversation by its id
(`conversation`) instead of by the previous answer (`previous_response_id`) sends only the newest items. No chain
was kept or read for it, so the loop stop saw one turn at a time and never fired (21 identical tool calls and
results went through). The conversation id is now a chain key too."""
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.proxy import make_app

AUTH = {"Authorization": "Bearer fake-responses-conv"}
URL = "/t/initech/team/codex/v1/responses"
TOOLS = [{"type": "function", "name": "shell", "parameters": {}}]


class ConversationChainTest(unittest.IsolatedAsyncioTestCase):
    async def run_turns(self, how, turns=12, tenant_db=None):
        seen = []

        async def respond(request):
            seen.append(await request.json())
            n = len(seen)
            return web.json_response({"id": f"resp_{n}", "object": "response", "model": "gpt-5", "status": "completed",
                                      "output": [{"type": "function_call", "call_id": f"c{n}", "name": "shell",
                                                  "arguments": '{"cmd":"curl x"}'}],
                                      "usage": {"input_tokens": 500, "output_tokens": 20}})
        app = web.Application()
        app.router.add_post("/v1/responses", respond)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, loop_detect=True,
                            upstreams={"openai": f"http://127.0.0.1:{up.port}",
                                       "anthropic": f"http://127.0.0.1:{up.port}"})
        cl = TestClient(TestServer(make_app(cfg)))
        await cl.start_server()
        self.addAsyncCleanup(cl.close)
        base = {"model": "gpt-5", "instructions": "You are a coder.", "tools": TOOLS}
        if how != "prev":
            base["conversation"] = how
        r = await cl.post(URL, headers=AUTH, json={**base, "input": "is the service up?"})
        await r.read()
        statuses = [r.status]
        for _ in range(turns):
            body = {**base, "input": [{"type": "function_call_output", "call_id": f"c{len(seen)}",
                                       "output": "connection refused"}]}
            if how == "prev":
                body["previous_response_id"] = f"resp_{len(seen)}"
            r = await cl.post(URL, headers=AUTH, json=body)
            await r.read()
            statuses.append(r.status)
            if r.status != 200:
                break
        return statuses

    async def test_previous_response_id_chain_is_stopped(self):     # the control: as before
        st = await self.run_turns("prev")
        self.assertEqual(st[-1], 400)
        self.assertLess(len(st), 12)

    async def test_conversation_id_chain_is_stopped(self):
        st = await self.run_turns("conv_123")
        self.assertEqual(st[-1], 400, st)
        self.assertLess(len(st), 12)

    async def test_conversation_object_chain_is_stopped(self):
        st = await self.run_turns({"id": "conv_456"})
        self.assertEqual(st[-1], 400, st)

    def test_conversation_key(self):
        a = providers.get("openai-responses")
        self.assertEqual(a.conversation({"conversation": "conv_1"}), "conv:conv_1")
        self.assertEqual(a.conversation({"conversation": {"id": "conv_2"}}), "conv:conv_2")
        self.assertIsNone(a.conversation({"conversation": 5}))
        self.assertEqual(a.continues({"conversation": "c", "store": False}), ("conv:c", True))
        self.assertEqual(a.continues({"previous_response_id": "resp_1", "conversation": "c"})[0], "resp_1")
        self.assertIsNone(providers.get("anthropic").conversation({"conversation": "x"}))


if __name__ == "__main__":
    unittest.main()
