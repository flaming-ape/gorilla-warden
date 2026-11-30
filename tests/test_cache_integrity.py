# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The exact-response cache keeps only whole, finished answers: a 200 that isn't a finished answer, or a stream
with parts the proxy doesn't rebuild, is passed on but never replayed later."""
import json
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.formats import AnthropicAccumulator, OpenAIAccumulator
from gw.proxy import make_app as proxy_app

KEY = "fake-cache-integrity-1"


def sse(events) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"


class CacheIntegrityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.answer = None   # what the stub sends: (content type, body bytes)
        self.calls = 0

        async def reply(request):
            self.calls += 1
            ctype, data = self.answer
            return web.Response(body=data, content_type=ctype)
        up = web.Application()
        up.router.add_post("/v1/chat/completions", reply)
        up.router.add_post("/v1/messages", reply)
        self.up = TestServer(up, host="127.0.0.1")
        await self.up.start_server()
        base = f"http://127.0.0.1:{self.up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base}, exact_cache=True)
        cfg.agents = {"initech/a": config.AgentCfg(exact_cache="always")}
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.up.close()

    async def twice(self, path, body):
        """Send the same request twice; True if the second came from the cache."""
        for _ in range(2):
            r = await self.client.post(f"/t/initech/team/a{path}", json=body, headers={"x-api-key": KEY})
            await r.read()
            self.assertEqual(r.status, 200)
        return r.headers.get("X-GW-Cache") == "hit"

    async def test_unfinished_plain_answer_not_cached(self):
        body = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
        self.answer = ("application/json", json.dumps({"error": {"message": "busy"}}).encode())
        self.assertFalse(await self.twice("/v1/chat/completions", body))
        self.answer = ("application/json", json.dumps({"choices": [{"index": 0, "finish_reason": None,
                                                                    "message": {"content": "par"}}]}).encode())
        self.assertFalse(await self.twice("/v1/chat/completions", body))
        self.answer = ("application/json", json.dumps({"choices": [{"index": 0, "finish_reason": "stop",
                                                                    "message": {"content": "ok"}}]}).encode())
        self.assertTrue(await self.twice("/v1/chat/completions", body))

    async def test_stream_with_two_choices_not_cached(self):
        body = {"model": "m", "n": 2, "stream": True, "messages": [{"role": "user", "content": "x"}]}
        self.answer = ("text/event-stream", sse(
            [{"choices": [{"index": 0, "delta": {"content": "A"}}]},
             {"choices": [{"index": 1, "delta": {"content": "B"}}]},
             {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"},
                          {"index": 1, "delta": {}, "finish_reason": "stop"}]}]))
        self.assertFalse(await self.twice("/v1/chat/completions", body))
        self.assertEqual(self.calls, 2)

    async def test_empty_answer_not_cached(self):
        # a finished answer with nothing in it (no text, no tool call: Claude's empty end_turn after a tool result,
        # a blank chat completion) is what an agent retries; a replay would hand it the same nothing for an hour
        body = {"model": "m", "temperature": 0, "messages": [{"role": "user", "content": "x"}]}
        for content in ("", " \n"):
            self.answer = ("application/json", json.dumps(
                {"choices": [{"index": 0, "finish_reason": "stop", "message": {"content": content}}]}).encode())
            self.assertFalse(await self.twice("/v1/chat/completions", body))
        for content in ([], [{"type": "text", "text": "\n\n"}],
                        [{"type": "thinking", "thinking": "hm", "signature": "s"}]):
            self.answer = ("application/json", json.dumps(
                {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": content,
                 "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 1}}).encode())
            self.assertFalse(await self.twice("/v1/messages", {**body, "max_tokens": 9}))
        # a tool call with no text is an answer
        self.answer = ("application/json", json.dumps(
            {"id": "msg_2", "type": "message", "role": "assistant", "model": "m", "stop_reason": "tool_use",
             "content": [{"type": "tool_use", "id": "toolu_1", "name": "ls", "input": {}}],
             "usage": {"input_tokens": 3, "output_tokens": 1}}).encode())
        self.assertTrue(await self.twice("/v1/messages", {**body, "max_tokens": 10}))
        self.assertEqual(self.calls, 11)


class AccumulatorTest(unittest.TestCase):
    def feed(self, acc, events):
        for e in events:
            acc.add(json.dumps(e))
        return acc.result()

    def test_server_tool_input_kept(self):
        r = self.feed(AnthropicAccumulator(), [
            {"type": "message_start", "message": {"id": "m", "content": [], "usage": {"input_tokens": 3}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"query": "x"}'}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 2}}])
        self.assertEqual(r["content"][0]["input"], {"query": "x"})
        self.assertEqual(r["stop_reason"], "end_turn")
        self.assertNotIn("_gw_incomplete", r)

    def test_unknown_delta_marks_incomplete(self):
        r = self.feed(AnthropicAccumulator(), [
            {"type": "message_start", "message": {"id": "m", "content": [], "usage": {}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "citations_delta", "citation": {"cited_text": "c"}}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}])
        self.assertTrue(r["_gw_incomplete"])

    def test_openai_refusal_and_logprobs_mark_incomplete(self):
        for chunk in ({"choices": [{"index": 0, "delta": {"refusal": "no"}}]},
                      {"choices": [{"index": 0, "delta": {"content": "a"}, "logprobs": {"content": []}}]}):
            r = self.feed(OpenAIAccumulator(), [chunk])
            self.assertTrue(r.get("_gw_incomplete"), chunk)
        r = self.feed(OpenAIAccumulator(), [{"choices": [{"index": 0, "delta": {"role": "assistant",
                                                                                "content": "a", "refusal": None}}]}])
        self.assertNotIn("_gw_incomplete", r)

    def test_openai_tool_calls_without_index_stay_apart(self):
        """Some compatible servers send each streamed tool call whole and without an `index`. Before, every such call
        went into slot 0: two calls rebuilt (and cached, then replayed) as one named "readlist" with arguments
        '{"p":"a"}{"d":"b"}'."""
        calls = [{"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"p":"a"}'}},
                 {"id": "call_2", "type": "function", "function": {"name": "list", "arguments": '{"d":"b"}'}}]
        r = self.feed(OpenAIAccumulator(), [{"choices": [{"index": 0, "delta": {"tool_calls": [c]}}]} for c in calls]
                      + [{"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}])
        self.assertEqual(r["choices"][0]["message"]["tool_calls"], calls)
        # an index-less piece without an id continues the call before it
        r = self.feed(OpenAIAccumulator(), [{"choices": [{"index": 0, "delta": {"tool_calls": [d]}}]} for d in (
            {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"p":'}},
            {"function": {"arguments": '"a"}'}})])
        self.assertEqual(r["choices"][0]["message"]["tool_calls"], calls[:1])


if __name__ == "__main__":
    unittest.main()
