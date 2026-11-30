# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""What the proxy forwards after rewriting a request, and how it answers bodies it can't use (review, 2026-10-05)."""
import gzip
import json
import os
import tempfile
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, formats, providers
from gw import proxy as proxy_mod
from gw.proxy import make_app as proxy_app

ANTH = {"x-api-key": "fake-rw-123", "anthropic-version": "2023-06-01"}
OAI = {"Authorization": "Bearer fake-rw-123"}
MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-4-5",
           "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
           "usage": {"input_tokens": 5, "output_tokens": 1}}


class ForwardingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def capture(r: web.Request):
            # auto_decompress off: see exactly the bytes and headers the proxy sent
            self.seen.append((dict(r.headers), await r.read()))
            return web.json_response(MESSAGE if r.path == "/v1/messages" else {"id": "file_1"})
        app = web.Application()
        app.router.add_post("/v1/messages", capture)
        app.router.add_post("/v1/files", capture)
        up = TestServer(app, auto_decompress=False)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_multipart_upload_keeps_its_content_type(self):
        """Before, every forwarded call was labelled application/json, so an upload lost its multipart boundary."""
        form = aiohttp.FormData()
        form.add_field("purpose", "assistants")
        form.add_field("file", b"line 1\nline 2\n", filename="notes.txt", content_type="text/plain")
        r = await self.client.post("/t/initech/team/up/v1/files", data=form, headers=OAI)
        self.assertEqual(r.status, 200)
        headers, body = self.seen[0]
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="), headers["Content-Type"])
        self.assertIn(headers["Content-Type"].split("boundary=")[1].strip('"').encode(), body)

    async def test_compressed_request_body_forwarded_unpacked_without_encoding(self):
        """aiohttp unpacks a gzip body on read; before, Content-Encoding: gzip still went upstream with plain JSON."""
        req = {"model": "claude-haiku-4-5", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
        r = await self.client.post("/t/initech/team/z/v1/messages", data=gzip.compress(json.dumps(req).encode()),
                                   headers={**ANTH, "Content-Encoding": "gzip", "Content-Type": "application/json"})
        self.assertEqual(r.status, 200)
        headers, body = self.seen[0]
        self.assertNotIn("content-encoding", {k.lower() for k in headers})
        self.assertEqual(json.loads(body)["messages"], req["messages"])

    async def test_body_still_forwarded_when_the_copy_runs_out_of_depth(self):
        """The request's untouched copy is made from the parsed body; too deep for that, it's parsed again."""
        req = {"model": "claude-haiku-4-5", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
        with mock.patch("gw.proxy._json_copy", side_effect=RecursionError):
            r = await self.client.post("/t/initech/team/deep/v1/messages", data=json.dumps(req),
                                       headers={**ANTH, "Content-Type": "application/json"})
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(self.seen[0][1])["messages"], req["messages"])

    async def test_malformed_bodies_get_a_provider_style_400(self):
        """Before, these crashed the handler: a plain-text 500, which SDKs retry."""
        cases = [[1, 2], "x", 5, None,
                 {"model": "m", "messages": "hello"},
                 {"model": "m", "messages": ["hello"]},
                 {"model": "m", "messages": [None]},
                 {"model": "m", "messages": [{"role": "user", "content": ["hi"]}]},
                 {"model": "m", "system": ["be brief"], "messages": []},
                 {"model": "m", "messages": [{"role": "assistant", "tool_calls": "x"}]}]
        for body in cases:
            for path, h in (("/v1/messages", ANTH), ("/v1/chat/completions", OAI)):
                with self.subTest(body=body, path=path):
                    r = await self.client.post("/t/initech/team/bad" + path, data=json.dumps(body),
                                               headers={**h, "Content-Type": "application/json"})
                    self.assertEqual(r.status, 400)
                    self.assertIn("invalid_request_error", json.dumps(await r.json()))
        self.assertEqual(self.seen, [])


class CacheMarkerTtlTest(unittest.TestCase):
    def body(self, ttl):
        cc = {"type": "ephemeral", **({"ttl": ttl} if ttl else {})}
        return {"model": "claude-sonnet-5-5", "system": "rules " * 3000, "tools": [{"name": "t", "input_schema": {}}],
                "messages": [{"role": "user", "content": [{"type": "text", "text": "a", "cache_control": cc}]},
                             {"role": "assistant", "content": "b"},
                             {"role": "user", "content": [{"type": "text", "text": "c"}]}]}

    def test_no_5_minute_marker_ahead_of_a_client_1_hour_marker(self):
        """Anthropic requires 1-hour entries before 5-minute ones; before, a 5-minute prefix marker went first."""
        body = self.body("1h")
        added = providers.get("anthropic").add_cache_markers(body, lambda k: True)
        self.assertNotIn("prefix", added)
        self.assertIsInstance(body["system"], str)
        self.assertIn("conversation", added)   # a 5-minute marker after the 1-hour one is allowed

    def test_prefix_marker_still_added_after_5_minute_client_markers(self):
        self.assertIn("prefix", providers.get("anthropic").add_cache_markers(self.body(None), lambda k: True))

    def test_no_marker_on_a_trailing_thinking_block(self):
        body = self.body(None)
        body["messages"].append({"role": "assistant", "content": [{"type": "thinking", "thinking": "x",
                                                                  "signature": "s"}]})
        providers.get("anthropic").add_cache_markers(body, lambda k: True)
        self.assertNotIn("cache_control", body["messages"][-1]["content"][-1])


class JsonCopyTest(unittest.TestCase):
    def test_copy_equals_a_second_parse_and_shares_nothing_changeable(self):
        raw = json.dumps({"a": [1, 2.5, None, True, {"b": "\ud800 é", "c": []}], "d": {"e": {"f": [[]]}}, "g": -0.0})
        body = json.loads(raw)
        copy = proxy_mod._json_copy(body)
        self.assertEqual(copy, json.loads(raw))
        self.assertEqual(json.dumps(copy), raw)
        body["a"][4]["c"].append(1)
        body["d"]["e"]["f"][0].append(2)
        body["a"].append("x")
        self.assertEqual(copy, json.loads(raw))


class CacheMarkerSizeTest(unittest.TestCase):
    """The conversation marker needs the whole request over the model's cache minimum (512 tokens for Sonnet 5.5).
    When the tools and system prompt alone are over it, the body isn't written out again to measure it."""
    def body(self, system_chars, last_chars):
        return {"model": "claude-sonnet-5-5", "system": "s" * system_chars, "tools": [{"name": "t", "input_schema": {}}],
                "messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                             {"role": "user", "content": [{"type": "text", "text": "c" * last_chars}]}]}

    def test_over_on_tools_and_system_alone(self):
        body = self.body(5000, 1)
        with mock.patch("gw.providers.anthropic.json.dumps", wraps=json.dumps) as dumps:
            added = providers.get("anthropic").add_cache_markers(body, lambda k: True)
        self.assertIn("conversation", added)
        self.assertNotIn(body, [c.args[0] for c in dumps.call_args_list])

    def test_line_decided_on_the_whole_body_otherwise(self):
        ad = providers.get("anthropic")
        for last in range(1700, 1900, 3):     # the whole request crosses 2,045 characters at 1,797
            body = self.body(10, last)
            added = ad.add_cache_markers(body, lambda k: False)
            body["messages"][-1]["content"][-1].pop("cache_control", None)   # measure it as it came in
            with self.subTest(last=last):
                self.assertEqual("conversation" in added, (len(json.dumps(body)) + 3) // 4 >= 512)


def events(chunks):
    out = []
    for c in chunks:
        for line in c.decode().splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                out.append(json.loads(line[6:]))
    return out


class ReplayedStreamTest(unittest.TestCase):
    def test_anthropic_keeps_stop_sequence_and_citations(self):
        cite = {"type": "char_location", "cited_text": "x", "document_index": 0, "start_char_index": 0,
                "end_char_index": 1}
        resp = dict(MESSAGE, stop_reason="stop_sequence", stop_sequence="END",
                    content=[{"type": "text", "text": "ok", "citations": [cite]}])
        evs = events(formats.anthropic_sse(resp))
        delta = next(e for e in evs if e["type"] == "message_delta")
        self.assertEqual(delta["delta"]["stop_sequence"], "END")
        self.assertIn({"type": "citations_delta", "citation": cite},
                      [e["delta"] for e in evs if e["type"] == "content_block_delta"])

    def test_openai_keeps_every_choice_refusal_and_logprobs(self):
        lp = {"content": [{"token": "hi", "logprob": -0.1, "bytes": None, "top_logprobs": []}], "refusal": None}
        resp = {"id": "c1", "model": "gpt-5", "created": 1, "usage": {"prompt_tokens": 1},
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop",
                             "logprobs": lp},
                            {"index": 1, "message": {"role": "assistant", "content": None, "refusal": "no"},
                             "finish_reason": "stop"}]}
        acc = {}
        for e in events(formats.openai_sse(resp, True)):
            for ch in e["choices"]:
                a = acc.setdefault(ch["index"], {"content": "", "refusal": "", "logprobs": []})
                a["content"] += ch["delta"].get("content") or ""
                a["refusal"] += ch["delta"].get("refusal") or ""
                a["logprobs"] += (ch.get("logprobs") or {}).get("content") or []
        self.assertEqual(acc[0], {"content": "hi", "refusal": "", "logprobs": lp["content"]})
        self.assertEqual(acc[1], {"content": "", "refusal": "no", "logprobs": []})


if __name__ == "__main__":
    unittest.main()
