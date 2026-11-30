# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A 200 answer of an odd shape, or JSON nested too deep to read, reaches the agent as it came, as over a direct
connection (fuzzed, Oct 15). Before, 8 of 39 odd shapes (choices or content that isn't a list of objects) and every
answer nested too deep were a Warden 500 "internal error", counted against Warden in the no-harm reports; a request
nested too deep was a 500 instead of a 400."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient

from gw import config
from gw.formats import ANTHROPIC, OPENAI, answering_model, response_calls
from gw.proxy import ENGINE, make_app as proxy_app
from tests.test_upstream_errors import ProductionServer

DEEP = "[" * 200000 + "]" * 200000   # json.loads raises RecursionError on it
OPENAI_ODD = [None, "x", 5, [None], [[]], ["x"], [{"message": []}], [{"message": None}],
              [{"message": {"tool_calls": "x"}}], [{"message": {"tool_calls": [[]]}}]]
ANTHROPIC_ODD = [None, "x", 5, {}, [None], [[]], ["t"], [{"type": "text", "text": None}],
                 [{"type": "tool_use", "name": None}]]


class ShapesTest(unittest.TestCase):
    def test_odd_shapes_have_no_calls(self):
        for ch in OPENAI_ODD:   # a tool call that isn't an object counts as one with no name, as before
            self.assertIn(response_calls({"choices": ch}, OPENAI)[0], ([], [("", "")]), ch)
        for ct in ANTHROPIC_ODD:
            calls, text = response_calls({"content": ct}, ANTHROPIC)
            self.assertIsInstance(text, str)
            self.assertIsNone(answering_model({"content": ct}), ct)

    def test_normal_answers_unchanged(self):
        o = {"choices": [{"message": {"content": "hi", "tool_calls": [
            {"function": {"name": "bash", "arguments": "{}"}}]}}]}
        self.assertEqual(response_calls(o, OPENAI), ([("bash", "{}")], "hi"))
        a = {"content": [{"type": "text", "text": "a"}, {"type": "tool_use", "name": "bash", "input": {"c": 1}},
                         {"type": "text", "text": "b"}]}
        self.assertEqual(response_calls(a, ANTHROPIC), ([("bash", '{"c": 1}')], "ab"))


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.answer = b""
        self.stream = False
        self.calls = 0

        async def h(request):
            await request.read()
            self.calls += 1
            if not self.stream:
                return web.Response(body=self.answer, content_type="application/json")
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(self.answer)
            await r.write_eof()
            return r
        app = web.Application()
        app.router.add_post("/v1/chat/completions", h)
        app.router.add_post("/v1/messages", h)
        up = ProductionServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, d, True)
        base = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(d, "t.db"), test_mode=True, upstreams={"openai": base, "anthropic": base})
        self.client = TestClient(ProductionServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.n = 0

    async def post(self, fmt, body=None, raw=None):
        self.n += 1
        if fmt == OPENAI:
            path, hdr = "/t/initech/team/a/v1/chat/completions", {"Authorization": "Bearer fake-odd-1"}
            body = body or {"model": "gpt-5", "messages": [{"role": "user", "content": f"q{self.n}"}]}
        else:
            path, hdr = "/t/initech/team/a/v1/messages", {"x-api-key": "fake-odd-1", "anthropic-version": "2023-06-01"}
            body = body or {"model": "claude-haiku-5-5", "max_tokens": 9,
                            "messages": [{"role": "user", "content": f"q{self.n}"}]}
        if body.get("stream"):
            self.stream = True
        r = await self.client.post(path, data=raw or json.dumps(body), headers={**hdr, "Content-Type": "application/json"})
        return r.status, await r.read()

    async def test_odd_shapes_reach_the_agent(self):
        for ch in OPENAI_ODD:
            self.answer = json.dumps({"id": "c", "object": "chat.completion", "model": "gpt-5", "choices": ch,
                                      "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
            self.assertEqual(await self.post(OPENAI), (200, self.answer), ch)
        for ct in ANTHROPIC_ODD:
            self.answer = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                                      "content": ct, "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 3, "output_tokens": 1}}).encode()
            self.assertEqual(await self.post(ANTHROPIC), (200, self.answer), ct)

    async def test_odd_shapes_reach_the_agent_with_the_cache_on(self):
        """With Warden's answer cache on, the checks before keeping an answer (finished? anything in it?) were a
        Warden 500 on 99 of 2,856 fuzzed odd answers (choices not a list of objects, a message that isn't an
        object; Oct 16). They reach the agent as they came, and aren't cached."""
        self.client.server.app[ENGINE].cfg.exact_cache = True
        for ch in OPENAI_ODD + [[{"finish_reason": "stop", "message": "x"}], [{"finish_reason": "stop"}, 5]]:
            self.answer = json.dumps({"id": "c", "object": "chat.completion", "model": "gpt-5", "choices": ch,
                                      "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
            body = {"model": "gpt-5", "temperature": 0, "messages": [{"role": "user", "content": json.dumps(ch)}]}
            self.assertEqual(await self.post(OPENAI, body), (200, self.answer), ch)
        for ct in ANTHROPIC_ODD:
            self.answer = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                                      "content": ct, "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 3, "output_tokens": 1}}).encode()
            body = {"model": "claude-haiku-5-5", "max_tokens": 9, "temperature": 0,
                    "messages": [{"role": "user", "content": json.dumps(ct)}]}
            self.assertEqual(await self.post(ANTHROPIC, body), (200, self.answer), ct)

    async def test_answer_that_cannot_be_replayed_as_a_stream_is_not_cached(self):
        """The cache key ignores `stream`: a finished answer with an item that isn't an object was kept, and the same
        request sent streamed got a Warden 500 building the stream from it (review finding, Oct 16)."""
        self.client.server.app[ENGINE].cfg.exact_cache = True
        odd = [(OPENAI, {"id": "c", "object": "chat.completion", "model": "gpt-5", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}, "junk"],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1}}),
               (ANTHROPIC, {"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                            "content": ["x", {"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                            "usage": {"input_tokens": 3, "output_tokens": 1}})]
        for fmt, answer in odd:
            body = ({"model": "gpt-5"} if fmt == OPENAI else {"model": "claude-haiku-5-5", "max_tokens": 9})
            body.update(temperature=0, messages=[{"role": "user", "content": f"replay {fmt}"}])
            self.stream, self.answer = False, json.dumps(answer).encode()
            self.assertEqual(await self.post(fmt, body), (200, self.answer))
            calls = self.calls
            self.answer = b"data: [DONE]\n\n"
            status, _ = await self.post(fmt, {**body, "stream": True})
            self.assertEqual((status, self.calls), (200, calls + 1), fmt)   # sent to the provider, not the cache

    async def test_kept_answer_that_cannot_be_replayed_is_not_served_to_a_stream(self):
        """One kept by an earlier version: a streamed request goes to the provider instead of a 500."""
        engine = self.client.server.app[ENGINE]
        engine.cfg.exact_cache = True
        body = {"model": "gpt-5", "temperature": 0, "messages": [{"role": "user", "content": "old entry"}]}
        self.stream, self.answer = False, json.dumps({
            "id": "c", "object": "chat.completion", "model": "gpt-5", "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
        self.assertEqual((await self.post(OPENAI, body))[0], 200)
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        self.addCleanup(db.close)
        (kept,) = db.execute("SELECT body FROM response_cache").fetchone()
        old = json.loads(kept)
        old["choices"].append("junk")
        db.execute("UPDATE response_cache SET body = ?", (json.dumps(old),))
        db.commit()
        self.assertEqual((await self.post(OPENAI, body))[0], 200)   # not streamed: served from the cache as kept
        calls, self.answer = self.calls, b"data: [DONE]\n\n"
        status, _ = await self.post(OPENAI, {**body, "stream": True})
        self.assertEqual((status, self.calls), (200, calls + 1))

    async def test_stream_block_not_an_object_is_not_cached(self):
        """A content block that isn't an object was left out of the rebuilt answer, which was then cached without
        it (review finding, Oct 16)."""
        self.client.server.app[ENGINE].cfg.exact_cache = True

        def ev(name, d):
            return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()
        for i, bad in enumerate(({"type": "content_block_start", "index": 1, "content_block": "x"},
                                 {"type": "content_block_start", "index": 1})):
            self.stream = True
            self.answer = b"".join([
                ev("message_start", {"type": "message_start", "message": {
                    "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
                    "usage": {"input_tokens": 3, "output_tokens": 1}}}),
                ev("content_block_start", {"type": "content_block_start", "index": 0,
                                           "content_block": {"type": "text", "text": "hi"}}),
                ev("content_block_start", bad),
                ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                     "usage": {"output_tokens": 2}}),
                ev("message_stop", {"type": "message_stop"})])
            body = {"model": "claude-haiku-5-5", "max_tokens": 9, "stream": True, "temperature": 0,
                    "messages": [{"role": "user", "content": f"block {i}"}]}
            calls = self.calls
            for _ in range(2):
                self.assertEqual(await self.post(ANTHROPIC, body), (200, self.answer))
            self.assertEqual(self.calls, calls + 2, bad)   # both went to the provider

    async def test_stream_block_index_not_a_number_is_passed_on(self):
        """A content block whose index is null or "x": the agent had the whole stream, then Warden failed putting
        the blocks in order (logged as an internal error, the connection dropped; fuzzed, Oct 16)."""
        def ev(name, d):
            return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()
        for index in (None, "x"):
            self.answer = b"".join([
                ev("message_start", {"type": "message_start", "message": {
                    "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
                    "usage": {"input_tokens": 3, "output_tokens": 1}}}),
                ev("content_block_start", {"type": "content_block_start", "index": 0,
                                           "content_block": {"type": "text", "text": ""}}),
                ev("content_block_start", {"type": "content_block_start", "index": index,
                                           "content_block": {"type": "text", "text": ""}}),
                ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                     "usage": {"output_tokens": 2}}),
                ev("message_stop", {"type": "message_stop"})])
            body = {"model": "claude-haiku-5-5", "max_tokens": 9, "stream": True,
                    "messages": [{"role": "user", "content": f"s{index}"}]}
            self.assertEqual(await self.post(ANTHROPIC, body), (200, self.answer), index)
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT status, error, output FROM requests").fetchall(), [(200, None, 2)] * 2)

    async def test_answer_nested_too_deep_reaches_the_agent(self):
        self.answer = ('{"choices": ' + DEEP + '}').encode()
        self.assertEqual(await self.post(OPENAI), (200, self.answer))

    async def test_stream_event_nested_too_deep_is_passed_on(self):
        def ev(text):
            return ("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "model": "gpt-5", "choices": [
                {"index": 0, "delta": {"content": text}, "finish_reason": None}]}) + "\n\n").encode()
        self.answer = ev("a") + ("data: " + DEEP + "\n\n").encode() + ev("b") + b"data: [DONE]\n\n"
        body = {"model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "s"}]}
        self.assertEqual(await self.post(OPENAI, body), (200, self.answer))

    async def test_stream_tool_input_piece_not_a_string_is_passed_on(self):
        """An Anthropic input_json_delta whose partial_json isn't a string: the stream was cut as a Warden 500."""
        def ev(name, d):
            return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()
        self.answer = b"".join([
            ev("message_start", {"type": "message_start", "message": {
                "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
                "usage": {"input_tokens": 3, "output_tokens": 1}}}),
            ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
                "type": "tool_use", "id": "t", "name": "bash", "input": {}}}),
            ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "input_json_delta", "partial_json": 5}}),
            ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
                                 "usage": {"output_tokens": 2}}),
            ev("message_stop", {"type": "message_stop"})])
        body = {"model": "claude-haiku-5-5", "max_tokens": 9, "stream": True,
                "messages": [{"role": "user", "content": "s"}]}
        self.assertEqual(await self.post(ANTHROPIC, body), (200, self.answer))
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        self.addCleanup(db.close)
        # logged as the answer it was, with its usage; before, a Warden 500 "internal error: TypeError" with none
        self.assertEqual(db.execute("SELECT status, error, output FROM requests").fetchall(), [(200, None, 2)])

    async def test_request_nested_too_deep_is_a_400(self):
        status, text = await self.post(OPENAI, raw='{"model": "gpt-5", "messages": ' + DEEP + '}')
        self.assertEqual(status, 400)
        self.assertIn(b"nested too deeply", text)

    async def test_request_messages_null_is_sent_on(self):
        """"messages": null with the loop check on was a Warden 500 (TypeError in tool_steps; fuzzed, Oct 16). It
        goes to the provider as it came, which answers it, as over a direct connection."""
        cfg = self.client.server.app[ENGINE].cfg
        cfg.loop_detect = cfg.trim = cfg.cache_markers = cfg.exact_cache = True
        for fmt in (OPENAI, ANTHROPIC):
            for stream in (False, True):
                self.stream = False
                self.answer = b"data: [DONE]\n\n" if stream else b'{"choices": []}'
                body = ({"model": "gpt-5"} if fmt == OPENAI else {"model": "claude-haiku-5-5", "max_tokens": 9})
                body.update(messages=None, stream=stream)
                self.assertEqual(await self.post(fmt, body), (200, self.answer), (fmt, stream))


if __name__ == "__main__":
    unittest.main()
