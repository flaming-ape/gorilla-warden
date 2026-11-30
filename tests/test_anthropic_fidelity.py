# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Anthropic protocol fidelity and pre-send estimates (review, 2026-10-06). Each test fails on the code before."""
import base64
import dataclasses
import json
import os
import sqlite3
import tempfile
import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, formats, providers, rules
from gw.pricing import Usage, cost
from gw.proxy import CHARS_PER_TOKEN, STORE, make_app as proxy_app

LONG = "You are a careful assistant. " * 400          # well over any model's minimum cacheable prefix


def est_tokens(body: dict) -> float:
    """What the proxy's pre-send estimate now counts for a request."""
    return (len(json.dumps(body)) + formats.attachment_adjustment(body, CHARS_PER_TOKEN)) / CHARS_PER_TOKEN


def pdf(pages: int) -> str:
    doc = b"%PDF-1.7\n" + b"".join(b"<< /Type /Page /Parent 2 0 R >>\n" + b"x" * 40000 for _ in range(pages))
    return base64.b64encode(doc + b"<< /Type /Pages /Count %d >>" % pages).decode()


class EstimateTest(unittest.TestCase):
    def test_base64_screenshot_counts_as_an_image_not_its_bytes(self):
        """Before: a 3 MB screenshot was estimated at ~860k tokens (billed ~1.6k), so a block budget held $3+
        for it and refused the agent's other requests while it ran."""
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 3_000_000}}
        body = {"model": "claude-opus-5-5", "max_tokens": 100,
                "messages": [{"role": "user", "content": [img, {"type": "text", "text": "what's on screen?"}]}]}
        self.assertLess(est_tokens(body), 3000)
        self.assertGreater(est_tokens(body), 1500)
        # the same in a tool result (computer use), and in the OpenAI formats' data URLs
        tr = {"type": "tool_result", "tool_use_id": "t1", "content": [img]}
        self.assertLess(est_tokens({"messages": [{"role": "user", "content": [tr]}]}), 3000)
        url = "data:image/png;base64," + "A" * 3_000_000
        chat = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]}
        resp = {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": url}]}]}
        self.assertLess(est_tokens(chat), 3000)
        self.assertLess(est_tokens(resp), 3000)

    def test_documents_by_reference_and_pdf_pages(self):
        """Before: a PDF sent by file id or URL was estimated at a few tokens (the stub billed 150k)."""
        for src in ({"type": "file", "file_id": "file_011"}, {"type": "url", "url": "https://example.com/a.pdf"}):
            body = {"messages": [{"role": "user", "content": [{"type": "document", "source": src}]}]}
            self.assertGreaterEqual(est_tokens(body), formats.DOC_BY_REF_TOKENS)
        b64 = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf(10)}}
        self.assertAlmostEqual(est_tokens({"messages": [{"role": "user", "content": [b64]}]}),
                               10 * formats.PDF_PAGE_TOKENS, delta=200)
        # a plain-text document is text: counted as before
        text = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "word " * 7000}}
        body = {"messages": [{"role": "user", "content": [text]}]}
        self.assertEqual(formats.attachment_adjustment(body, CHARS_PER_TOKEN), 0)

    def test_small_inline_file_counts_as_its_bytes(self):
        """Probe 14: an inline file under 1,000 base64 characters counted as a 25k-token file by reference, so ten
        small CSVs reserved ~250k tokens against a block-mode budget."""
        csv = base64.b64encode(b"a,b\n1,2\n" * 40).decode()
        oai = {"input": [{"role": "user", "content": [
            {"type": "input_file", "filename": "t.csv", "file_data": "data:text/csv;base64," + csv}]}]}
        ant = {"messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64", "media_type": "text/plain", "data": csv}}]}]}
        for body in (oai, ant):
            self.assertLess(est_tokens(body), 500)
        # by file id: still the by-reference size
        ref = {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file-1"}]}]}
        self.assertGreaterEqual(est_tokens(ref), formats.DOC_BY_REF_TOKENS)

    def test_pdf_pages_in_compressed_object_streams(self):
        """Probe 14: a PDF 1.5+ keeps its page objects in compressed object streams, so no page was found and the
        file's bytes counted as text: a 3-page PDF with a 3 MB scan was estimated at ~857k tokens (billed ~9k),
        which a block-mode dollar cap refused."""
        import zlib
        objs = b"".join(b"%d 0 obj << /Type /Page /Parent 2 0 R >> endobj\n" % (10 + i) for i in range(3))
        z = zlib.compress(objs + b"2 0 obj << /Type /Pages /Count 3 >> endobj\n")
        doc = (b"%PDF-1.7\n" + b"1 0 obj << /Type /ObjStm /N 4 /First 30 /Filter /FlateDecode /Length %d >>\nstream\n"
               % len(z) + z + b"\nendstream\nendobj\n5 0 obj << /Subtype /Image /Filter /DCTDecode >>\nstream\n"
               + os.urandom(3_000_000) + b"\nendstream\nendobj\n%%EOF\n")
        b64 = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                              "data": base64.b64encode(doc).decode()}}
        self.assertAlmostEqual(est_tokens({"messages": [{"role": "user", "content": [b64]}]}),
                               3 * formats.PDF_PAGE_TOKENS, delta=200)

    def test_tool_schemas_and_tool_arguments_arent_attachments(self):
        """Review of this change: a schema property named "type" (Claude Code's Grep tool has one) or a nullable
        union crashed the estimate, so every request was a 500; a past tool call's {"type": "file"} argument
        counted as a 25k-token document."""
        tools = [{"name": "Grep", "input_schema": {"type": "object", "properties": {
                     "type": {"type": "string"}, "glob": {"type": ["string", "null"]},
                     "doc": {"type": "object", "properties": {"type": {"const": "document"}}}}}}]
        call = {"type": "tool_use", "id": "t1", "name": "Write", "input": {"type": "file", "path": "/a"}}
        oai = {"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["image", "file"]}}}}}
        body = {"tools": tools + [oai], "messages": [{"role": "assistant", "content": [call]}],
                "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}}}
        self.assertEqual(formats.attachment_adjustment(body, CHARS_PER_TOKEN), 0)
        deep = cur = {}
        for _ in range(5000):
            cur["a"] = {}
            cur = cur["a"]
        self.assertEqual(formats.attachment_adjustment(deep, CHARS_PER_TOKEN), 0)

    def test_odd_shapes_dont_crash(self):
        for body in ({}, {"messages": None}, {"messages": [{"content": None}]}, {"messages": [{"content": "x"}]},
                     {"messages": [{"content": [{"type": "image", "source": "not a dict"}]}]},
                     {"messages": [{"content": [{"type": "document", "source": {"type": "base64", "data": 5}}]}]}):
            formats.attachment_adjustment(body, CHARS_PER_TOKEN)


class MarkerTest(unittest.TestCase):
    def mark(self, body):
        return providers.get(formats.ANTHROPIC).add_cache_markers(body, lambda k: True)

    def convo(self, **extra):
        return {"model": "claude-sonnet-5-5", "max_tokens": 100, **extra,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "do it"}]},
                             {"role": "assistant", "content": [{"type": "text", "text": "done " * 300}]},
                             {"role": "user", "content": [{"type": "text", "text": "again"}]}]}

    def test_top_level_cache_control_is_left_to_the_client(self):
        """Before: 5-minute markers went ahead of a client's top-level 1-hour cache_control."""
        body = self.convo(system=LONG, cache_control={"type": "ephemeral", "ttl": "1h"})
        before = json.dumps(body, sort_keys=True)
        self.assertEqual(self.mark(body), [])
        self.assertEqual(json.dumps(body, sort_keys=True), before)

    def test_no_marker_on_an_empty_text_block(self):
        body = self.convo(system=LONG)
        body["messages"][-1]["content"].append({"type": "text", "text": ""})
        self.mark(body)
        self.assertNotIn("cache_control", body["messages"][-1]["content"][-1])
        sysbody = self.convo(system=[{"type": "text", "text": LONG}, {"type": "text", "text": ""}])
        self.mark(sysbody)
        self.assertNotIn("cache_control", sysbody["system"][-1])

    def test_prefix_marker_skips_deferred_tools(self):
        tools = [{"name": "a", "description": LONG, "input_schema": {"type": "object"}},
                 {"name": "b", "description": "x", "input_schema": {"type": "object"}, "defer_loading": True}]
        body = self.convo(tools=tools)
        self.assertIn("prefix", self.mark(body))
        self.assertIn("cache_control", tools[0])
        self.assertNotIn("cache_control", tools[1])


class RoutingTest(unittest.TestCase):
    def test_cheap_models_refusal_or_overflow_isnt_kept(self):
        """Before: a cheaper model's refusal or context overflow with some text was handed to the agent."""
        req = {"messages": [{"role": "user", "content": "hi"}]}
        for stop in ("refusal", "model_context_window_exceeded", "pause_turn"):
            resp = {"content": [{"type": "text", "text": "partial"}], "stop_reason": stop}
            self.assertFalse(rules.routed_ok(resp, req, formats.ANTHROPIC, "always"), stop)
        ok = {"content": [{"type": "text", "text": "fine"}], "stop_reason": "end_turn"}
        self.assertTrue(rules.routed_ok(ok, req, formats.ANTHROPIC, "always"))
        oai = {"choices": [{"message": {"content": "x"}, "finish_reason": "content_filter"}]}
        self.assertFalse(rules.routed_ok(oai, req, formats.OPENAI, "always"))


class WebSearchCostTest(unittest.TestCase):
    def test_web_searches_are_priced(self):
        """Before: usage.server_tool_use.web_search_requests was ignored; 40 searches ($0.40) logged as $0.008."""
        resp = {"usage": {"input_tokens": 1000, "output_tokens": 100, "server_tool_use": {"web_search_requests": 40}}}
        u = formats.usage_from_response(resp, formats.ANTHROPIC)
        self.assertEqual(u.web_searches, 40)
        tokens_only = cost("claude-sonnet-5-5", Usage(input=1000, output=100))
        self.assertAlmostEqual(cost("claude-sonnet-5-5", u), tokens_only + 0.40)
        self.assertEqual((u + u).web_searches, 80)
        # with a refusal fallback, searches reported at the top level still count once
        resp["usage"]["iterations"] = [{"input_tokens": 500, "output_tokens": 50},
                                       {"input_tokens": 500, "output_tokens": 50, "type": "fallback_message"}]
        u2 = formats.usage_from_response(resp, formats.ANTHROPIC, "claude-sonnet-5-5")
        self.assertEqual(u2.web_searches, 40)
        self.assertAlmostEqual(cost("claude-sonnet-5-5", u2),
                               cost("claude-sonnet-5-5", dataclasses.replace(u2, web_searches=0)) + 0.40)


class ReplayTest(unittest.TestCase):
    def test_replayed_stream_keeps_stop_details_and_full_usage(self):
        """Before: a cached or routed answer replayed as a stream lost stop_details (a refusal's category),
        server_tool_use, the 5m/1h cache_creation split and service_tier."""
        usage = {"input_tokens": 10, "output_tokens": 3, "cache_creation_input_tokens": 4,
                 "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 4},
                 "server_tool_use": {"web_search_requests": 2}, "service_tier": "standard"}
        resp = {"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "no"}], "stop_reason": "refusal", "stop_sequence": None,
                "stop_details": {"type": "refusal", "category": "cyber"}, "usage": usage}
        acc = formats.AnthropicAccumulator()
        for ev in formats.anthropic_sse(resp):
            for line in ev.decode().splitlines():
                if line.startswith("data: "):
                    acc.add(line[6:])
        out = acc.result()
        self.assertEqual(out["stop_details"], resp["stop_details"])
        self.assertEqual(out["usage"], {**usage, "cache_read_input_tokens": 0})


class MaxTokensTest(unittest.IsolatedAsyncioTestCase):
    async def test_non_number_max_tokens_isnt_a_500(self):
        """Before: an agent with a block budget got a 500 (which SDKs retry) for max_tokens "abc"."""
        async def provider(r: web.Request):      # the real API answers a bad max_tokens with a 400
            await r.read()
            return web.json_response({"type": "error", "error": {"type": "invalid_request_error",
                                                                  "message": "max_tokens: not a number"}}, status=400)
        stub = web.Application()
        stub.router.add_post("/v1/messages", provider)
        fake = TestServer(stub)
        await fake.start_server()
        self.addAsyncCleanup(fake.close)
        up = f"http://127.0.0.1:{fake.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "m.db"), test_mode=True,
                            upstreams={"openai": up, "anthropic": up})
        cfg.agents = {"initech/*": config.AgentCfg(on_limit="block", max_usd_per_day=5.0)}
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        for bad in ("abc", [1], {"n": 1}):
            body = {"model": "claude-sonnet-5-5", "max_tokens": bad, "messages": [{"role": "user", "content": "hi"}]}
            r = await client.post("/t/initech/team/a/v1/messages", json=body,
                                  headers={"x-api-key": "fake-mt-1", "anthropic-version": "2023-06-01"})
            await r.read()
            self.assertEqual(r.status, 400, bad)


class ThroughProxyTest(unittest.IsolatedAsyncioTestCase):
    async def test_claude_code_style_tools_and_web_search_baseline(self):
        """A request with a schema property named "type" goes through (it was a 500), and a request no rule changed
        that ran web searches has baseline = cost (the baseline left the searches out: a -$0.05 "saving")."""
        answer = {"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
                  "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
                  "usage": {"input_tokens": 20, "output_tokens": 2, "server_tool_use": {"web_search_requests": 5}}}

        async def provider(r: web.Request):
            await r.read()
            return web.json_response(answer)
        stub = web.Application()
        stub.router.add_post("/v1/messages", provider)
        up = TestServer(stub)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        db = os.path.join(tempfile.mkdtemp(), "p.db")
        cfg = config.Config(db=db, test_mode=True, upstreams={"openai": base, "anthropic": base})
        app = proxy_app(cfg)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        body = {"model": "claude-sonnet-5-5", "max_tokens": 50, "messages": [{"role": "user", "content": "find it"}],
                "tools": [{"name": "Grep", "input_schema": {"type": "object", "properties": {
                    "type": {"type": "string"}, "glob": {"type": ["string", "null"]}}}}]}
        r = await client.post("/t/initech/team/cc/v1/messages", json=body,
                              headers={"x-api-key": "fake-cc-1", "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 200, await r.text())
        app[STORE].flush()
        cost_usd, baseline = sqlite3.connect(db).execute("SELECT cost_usd, baseline_usd FROM requests").fetchone()
        self.assertAlmostEqual(cost_usd, cost("claude-sonnet-5-5", Usage(input=20, output=2)) + 0.05)
        self.assertAlmostEqual(baseline, cost_usd)


class LargeUploadTest(unittest.IsolatedAsyncioTestCase):
    async def test_upload_over_64_mb_is_streamed_through(self):
        """Before: the proxy read the whole upload and refused anything over 64 MB with a 413 (Files APIs take
        hundreds of MB)."""
        got = {}

        async def files(r: web.Request):
            n = 0
            async for chunk in r.content.iter_any():
                n += len(chunk)
            got["n"], got["ct"] = n, r.headers.get("Content-Type", "")
            return web.json_response({"id": "file_1"})
        app = web.Application()
        app.router.add_post("/v1/files", files)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base})
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        size = 70 * 1024 * 1024
        form = aiohttp.FormData()
        form.add_field("file", b"\0" * size, filename="big.bin", content_type="application/octet-stream")
        r = await client.post("/t/initech/team/up/v1/files", data=form,
                              headers={"x-api-key": "fake-up-1", "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertGreater(got["n"], size)
        self.assertTrue(got["ct"].startswith("multipart/form-data; boundary="))


if __name__ == "__main__":
    unittest.main()
