# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Request-path behaviour the other tests didn't reach: streamed cache hits and routed streams, routing fall-backs,
keyless and non-local connections, pass-through refusals and drops, broken streams, job cost caps, and the
accounting of loop stops and added cache markers."""
import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import types
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, conntest, formats, limits, rules
from gw.formats import SSEParser, AnthropicAccumulator, OpenAIAccumulator, anthropic_sse, openai_sse
from gw.pricing import Usage, cost, price_of
from gw.proxy import CHARS_PER_TOKEN, ENGINE, REGISTRY, Engine, make_app as proxy_app
from tests.waits import async_until

KEY = "fake-gaps-key-123"
HAIKU, SONNET = "claude-haiku-4-5", "claude-sonnet-5-5"


def amsg(model, text="Hello there", inp=20, out=7, **usage):
    return {"id": "m1", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": inp, "output_tokens": out, **usage}}


def omsg(model, text="Hello there", inp=20, out=7):
    return {"id": "c1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}}


def replay(raw: bytes, acc):
    """An event stream as the agent would rebuild it."""
    p = SSEParser()
    for _, data in p.feed(raw):
        acc.add(data)
    return acc.result()


class Up:
    """An in-process provider: records what reached it, answers with self.handler."""
    def __init__(self):
        self.seen = []
        self.handler = None

    async def start(self, case):
        async def h(request):
            body = await request.read()
            self.seen.append((request.path, dict(request.headers), json.loads(body) if body else None))
            return await self.handler(request, self.seen[-1][2])
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", h)
        self.server = TestServer(app)
        await self.server.start_server()
        case.addAsyncCleanup(self.server.close)
        self.url = f"http://127.0.0.1:{self.server.port}"
        return self


async def sse_response(request, chunks, eof=True, gap=0.0):
    r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await r.prepare(request)
    for c in chunks:
        await r.write(c)
        if gap:
            await asyncio.sleep(gap)   # separate reads at the proxy
    if eof:
        await r.write_eof()
    return r


class Base(unittest.IsolatedAsyncioTestCase):
    async def proxy(self, up, agents=None, **flags):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": up.url, "anthropic": up.url}, **flags)
        cfg.agents = agents or {}
        self.papp = proxy_app(cfg)
        client = TestClient(TestServer(self.papp))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.engine = self.papp[ENGINE]
        return client

    def rows(self, cols="status, model, input, output, error"):
        self.engine.store.flush()
        return sqlite3.connect(self.engine.cfg.db).execute(f"SELECT {cols} FROM requests ORDER BY id").fetchall()


class StreamedReplayTest(Base):
    async def test_streamed_cache_hit_is_replayed_as_an_anthropic_event_stream(self):
        up = await Up().start(self)
        up.handler = lambda req, body: sse_response(req, anthropic_sse(amsg(HAIKU)))
        client = await self.proxy(up, exact_cache=True)
        body = {"model": HAIKU, "max_tokens": 50, "stream": True, "temperature": 0,
                "messages": [{"role": "user", "content": "hi"}]}
        answers = []
        for _ in range(2):
            r = await client.post("/t/initech/team/a/v1/messages", json=body, headers={"x-api-key": KEY})
            self.assertEqual(r.status, 200)
            self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"))
            answers.append((r.headers.get("X-GW-Cache"), replay(await r.read(), AnthropicAccumulator())))
        self.assertEqual(len(up.seen), 1)                       # the second came from the cache
        self.assertEqual(answers[1][0], "hit")
        for _, a in answers:
            self.assertEqual(a["content"], [{"type": "text", "text": "Hello there"}])
            self.assertEqual(a["stop_reason"], "end_turn")
        self.assertEqual(self.rows("status, cache_hit, cost_usd > 0"), [(200, 0, 1), (200, 1, 0)])

    async def test_streamed_cache_hit_openai_without_usage_chunk_unless_asked(self):
        up = await Up().start(self)
        up.handler = lambda req, body: sse_response(req, openai_sse(omsg("gpt-5"), True))
        client = await self.proxy(up, exact_cache=True)
        body = {"model": "gpt-5", "stream": True, "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
        texts = []
        for _ in range(2):
            r = await client.post("/t/initech/team/a/v1/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {KEY}"})
            raw = await r.read()
            self.assertNotIn(b'"usage"', raw.replace(b'"usage": null', b""))   # the agent didn't ask for usage
            self.assertTrue(raw.endswith(b"data: [DONE]\n\n"))
            texts.append(replay(raw, OpenAIAccumulator())["choices"][0]["message"]["content"])
        self.assertEqual(texts, ["Hello there"] * 2)
        self.assertEqual(len(up.seen), 1)
        self.assertEqual(self.rows("status, cache_hit, input"), [(200, 0, 20), (200, 1, 0)])


class RoutingTest(Base):
    async def routed(self, cheap_answer):
        up = await Up().start(self)

        async def handler(req, body):
            if body["model"] == HAIKU:
                return await cheap_answer(req, body)
            return web.json_response(amsg(SONNET, text="from sonnet"))
        up.handler = handler
        client = await self.proxy(up, routing=True,
                                  agents={"initech/a": config.AgentCfg(routing="always", route_map={SONNET: HAIKU})})
        return up, client

    async def test_routed_stream_request_gets_an_event_stream_from_the_cheaper_model(self):
        up, client = await self.routed(lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU))))
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": SONNET, "max_tokens": 50, "stream": True,
                                    "messages": [{"role": "user", "content": "hi"}]})
        self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"))
        a = replay(await r.read(), AnthropicAccumulator())
        self.assertEqual(a["content"][0]["text"], "Hello there")
        self.assertEqual(len(up.seen), 1)
        self.assertNotIn("stream", up.seen[0][2])     # the cheaper model is asked for a whole answer
        (status, model, rules_), = self.rows("status, model, rules")
        self.assertEqual((status, model), (200, HAIKU))
        self.assertIn(f"routed:{HAIKU}", rules_)

    async def test_dated_snapshot_of_a_mapped_model_is_routed(self):
        """Probe 11A: an agent opted in to routing that names a dated snapshot of a mapped model
        ("gpt-5-2025-08-07", "claude-sonnet-5-5-20261001") was never routed: the map was looked up by exact id,
        though pricing, model lists and fallbacks all count a snapshot as its model."""
        up, client = await self.routed(lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU))))
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": SONNET + "-20261001", "max_tokens": 50,
                                    "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)
        self.assertEqual([s[2]["model"] for s in up.seen], [HAIKU])
        (model, rules_), = self.rows("model, rules")
        self.assertEqual(model, HAIKU)
        self.assertIn(f"routed:{HAIKU}", rules_)

    async def test_routing_falls_back_to_the_requested_model_when_the_cheaper_one_fails(self):
        async def server_error(req, body):
            return web.json_response({"type": "error", "error": {"type": "api_error", "message": "x"}}, status=500)

        async def not_json(req, body):
            return web.Response(text="<html>gateway</html>", content_type="application/json")

        async def hang_up(req, body):
            req.transport.close()
            return web.Response()
        for cheap in (server_error, not_json, hang_up):
            with self.subTest(cheap.__name__):
                up, client = await self.routed(cheap)
                r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                                      json={"model": SONNET, "max_tokens": 50,
                                            "messages": [{"role": "user", "content": "hi"}]})
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["content"][0]["text"], "from sonnet")
                self.assertEqual([b["model"] for _, _, b in up.seen], [HAIKU, SONNET])
                self.assertEqual(self.rows("status, model"), [(200, SONNET)])


class ConnectionTest(Base):
    async def test_keyless_local_connection_sends_no_credential_and_never_the_agent_token(self):
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(omsg("llama3")))
        client = await self.proxy(up)
        reg = self.papp[REGISTRY]
        cid = reg.add_connection("Local", "api", "openai_compatible", up.url)
        _, token = reg.add_agent("initech", "t", "bot", cid, {})
        r = await client.post("/v1/chat/completions", json={"model": "llama3", "messages": [{"role": "user", "content": "x"}]},
                              headers={"Authorization": f"Bearer {token}", "x-api-key": token})
        self.assertEqual(r.status, 200)
        sent = {k.lower(): v for k, v in up.seen[0][1].items()}
        self.assertNotIn("authorization", sent)
        self.assertNotIn("x-api-key", sent)
        self.assertNotIn(token, json.dumps(sent))

    async def test_agent_address_on_a_keyless_connection_passes_the_programs_own_key(self):
        """Hermes connected from the dashboard: /a/default/hermes forwards to its own endpoint with its own key."""
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(omsg("llama3")))
        client = await self.proxy(up)
        reg = self.papp[REGISTRY]
        cid = reg.add_connection("Hermes's endpoint", "api", "openai_compatible", up.url)
        reg.add_agent("default", "default", "hermes", cid, {"on_limit": "warn"})
        r = await client.post("/a/default/hermes/v1/chat/completions",
                              json={"model": "llama3", "messages": [{"role": "user", "content": "x"}]},
                              headers={"Authorization": "Bearer fake-hermes-own-1"})
        self.assertEqual(r.status, 200)
        self.assertEqual(up.seen[0][0], "/v1/chat/completions")
        sent = {k.lower(): v for k, v in up.seen[0][1].items()}
        self.assertEqual(sent["authorization"], "Bearer fake-hermes-own-1")

    async def test_chat_path_with_a_trailing_slash_is_a_chat_call(self):
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(
            amsg(HAIKU) if req.path.endswith("messages") else omsg("llama3")))
        client = await self.proxy(up)
        r = await client.post("/v1/messages/", json={"model": HAIKU, "max_tokens": 10,
                                                     "messages": [{"role": "user", "content": "x"}]},
                              headers={"x-api-key": KEY})
        self.assertEqual(r.status, 200)
        r = await client.post("/a/default/bot/v1/chat/completions/?x=1",
                              json={"model": "llama3", "messages": [{"role": "user", "content": "x"}]},
                              headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual(r.status, 200)
        # the chat handler sends to the adapter's own path; a pass-through would have kept the slash
        self.assertEqual([s[0] for s in up.seen], ["/v1/messages", "/v1/chat/completions"])
        self.assertEqual([row[:4] for row in self.rows()], [(200, HAIKU, 20, 7), (200, "llama3", 20, 7)])

    async def test_chat_path_with_doubled_slashes_is_a_chat_call(self):
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU)))
        client = await self.proxy(up)
        body = json.dumps({"model": HAIKU, "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}).encode()
        for path in ("//v1/messages", "/v1//messages", "/v1/messages//?beta=true", "/a/initech/bot//v1/messages"):
            # sent raw: aiohttp's client reads "//v1/..." as a host name
            reader, writer = await asyncio.open_connection("127.0.0.1", client.server.port)
            writer.write(f"POST {path} HTTP/1.1\r\nHost: x\r\nx-api-key: {KEY}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            self.assertIn(b" 200 ", (await reader.read()).split(b"\r\n", 1)[0], path)
            writer.close()
        # the chat handler sends to the adapter's own path; a pass-through would have kept the slashes
        self.assertEqual([s[0] for s in up.seen], ["/v1/messages"] * 4)
        self.assertEqual(self.rows("tenant, agent, model, input, rules NOT LIKE '%passthrough%'"),
                         [("default", "default", HAIKU, 20, 1)] * 3 + [("initech", "bot", HAIKU, 20, 1)])

    async def test_chat_path_with_doubled_v1_is_a_chat_call(self):
        """An agent's base URL ending in /v1 (ANTHROPIC_BASE_URL=http://127.0.0.1:8790/v1) sends /v1/v1/messages: the
        provider answered a bare 404 and the dashboard kept saying the agent hadn't sent a request yet."""
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU)))
        client = await self.proxy(up)
        for path in ("/v1/v1/messages", "/a/initech/bot/v1/v1/messages/"):
            r = await client.post(path, json={"model": HAIKU, "max_tokens": 10,
                                              "messages": [{"role": "user", "content": "x"}]},
                                  headers={"x-api-key": KEY})
            self.assertEqual(r.status, 200, path)
        self.assertEqual([s[0] for s in up.seen], ["/v1/messages"] * 2)
        self.assertEqual(self.rows("tenant, agent, model, rules NOT LIKE '%passthrough%'"),
                         [("default", "default", HAIKU, 1), ("initech", "bot", HAIKU, 1)])

    async def test_connection_address_with_its_own_version(self):
        """Google Gemini's OpenAI-compatible address is .../v1beta/openai: Warden added /v1/chat/completions to it
        (a 404). An address whose path ends in its API version takes the path without the leading /v1; one with a
        version earlier in the path (Cloudflare AI Gateway's /v1/<account>/<gateway>/...) keeps it."""
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(omsg("gemini-x")))
        client = await self.proxy(up)
        reg = self.papp[REGISTRY]
        tokens = []
        for i, suffix in enumerate(("/v1beta/openai", "/api/paas/v4/", "/v1/acct/gw/anthropic")):
            cid = reg.add_connection(f"c{i}", "api", "openai_compatible", up.url + suffix, api_key="fake-gem-1")
            tokens.append(reg.add_agent("initech", "t", f"bot{i}", cid, {})[1])
        for token in tokens:
            r = await client.post("/v1/chat/completions", json={"model": "gemini-x",
                                                                "messages": [{"role": "user", "content": "x"}]},
                                  headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(r.status, 200)
        r = await client.get("/v1/models?x=1", headers={"Authorization": f"Bearer {tokens[0]}"})   # pass-through
        self.assertEqual(r.status, 200)
        self.assertEqual([s[0] for s in up.seen], ["/v1beta/openai/chat/completions",
                                                    "/api/paas/v4/chat/completions",
                                                    "/v1/acct/gw/anthropic/v1/chat/completions",
                                                    "/v1beta/openai/models"])

    async def test_non_local_connection_refused_unless_allowed(self):
        up = await Up().start(self)
        client = await self.proxy(up)
        reg = self.papp[REGISTRY]
        cid = reg.add_connection("Remote", "api", "openai", "http://gw-test.invalid:9", api_key="fake-remote-1")
        _, token = reg.add_agent("initech", "t", "bot", cid, {})
        r = await client.post("/v1/chat/completions", json={"model": "gpt-5", "messages": [{"role": "user", "content": "x"}]},
                              headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status, 400)
        self.assertIn("allow_nonlocal", (await r.json())["error"]["message"])
        self.assertEqual(up.seen, [])

    async def test_unknown_token_on_a_pass_through_call_is_refused_not_forwarded(self):
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response({"data": []}))
        client = await self.proxy(up)
        r = await client.get("/v1/models", headers={"Authorization": "Bearer gw-not-a-real-token"})
        self.assertEqual(r.status, 401)
        self.assertEqual((await r.json())["error"]["type"], "authentication_error")
        self.assertEqual(up.seen, [])

    async def test_trim_leaves_odd_tool_result_parts_to_the_provider(self):
        # a tool_result content list with a non-object part: was a 500 from the trim rule (SDKs retry 500s);
        # now passed on unchanged for the provider to judge, like any other field the rules don't read
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU)))
        client = await self.proxy(up, trim=True)
        msgs = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ls", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                              "content": [{"type": "text", "text": "\x1b[1mok\x1b[0m"}, "stray"]}]}]
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": HAIKU, "max_tokens": 5, "messages": msgs})
        self.assertEqual(r.status, 200)
        self.assertEqual(up.seen[0][2]["messages"][2]["content"][0]["content"], [{"type": "text", "text": "ok"}, "stray"])

    async def test_odd_values_the_loop_check_reads_are_400s(self):
        # a message content that is a number, a text that is a list, a tool call id that is an object: each was a
        # 500 from the loop check (SDKs retry 500s); the provider would answer 400
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(HAIKU)))
        client = await self.proxy(up, loop_detect=True, trim=True)
        use = {"type": "tool_use", "id": "t1", "name": "ls", "input": {}}
        bad = [[{"role": "user", "content": "go"}, {"role": "assistant", "content": 5}, {"role": "user", "content": "y"}],
               [{"role": "user", "content": "go"}, {"role": "assistant", "content": "x"},
                {"role": "user", "content": [{"type": "text", "text": ["hi"]}]}],
               [{"role": "user", "content": "go"}, {"role": "assistant", "content": [{**use, "id": ["t1"]}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}],
               [{"role": "user", "content": "go"}, {"role": "assistant", "content": [use]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": 5}]}]]
        for msgs in bad:
            r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                                  json={"model": HAIKU, "max_tokens": 5, "messages": msgs})
            self.assertEqual(r.status, 400, msgs)
        r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                              json={"model": "gpt-5", "messages": [
                                  {"role": "user", "content": "go"},
                                  {"role": "assistant", "content": None,
                                   "tool_calls": [{"id": {"a": 1}, "type": "function", "function": {"name": "f"}}]},
                                  {"role": "tool", "tool_call_id": {"a": 1}, "content": "ok"}]})
        self.assertEqual(r.status, 400)
        self.assertEqual(up.seen, [])

    async def test_body_that_is_not_json_is_a_400_in_the_provider_shape(self):
        up = await Up().start(self)
        client = await self.proxy(up)
        r = await client.post("/v1/messages", data=b"{not json", headers={"x-api-key": KEY})
        self.assertEqual(r.status, 400)
        self.assertEqual((await r.json())["type"], "error")
        self.assertEqual(up.seen, [])


class BrokenStreamTest(Base):
    async def test_pass_through_answer_cut_short_is_logged_as_502(self):
        up = await Up().start(self)

        async def cut(req, body):
            r = web.StreamResponse(headers={"Content-Type": "application/json", "Content-Length": "5000"})
            await r.prepare(req)
            await r.write(b'{"data": [')
            await asyncio.sleep(0.05)
            req.transport.close()
            return r
        up.handler = cut
        client = await self.proxy(up)
        try:
            r = await client.get("/v1/models", headers={"Authorization": f"Bearer {KEY}"})
            await r.read()
        except Exception:
            pass   # the agent's connection is dropped, as the provider dropped it
        self.assertTrue(await async_until(lambda: self.rows("status, error")))
        (status, error), = self.rows("status, error")
        self.assertEqual(status, 502)
        self.assertTrue(error.startswith("upstream connection error"))

    async def test_oversized_event_ends_the_stream_with_an_error_and_keeps_the_usage(self):
        up = await Up().start(self)
        start = anthropic_sse(amsg(HAIKU, inp=33))[0]
        up.handler = lambda req, body: sse_response(req, [start, b"data: " + b"x" * 500], gap=0.05)
        client = await self.proxy(up)
        with mock.patch.object(formats.SSEParser, "MAX_EVENT", 200):
            r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                                  json={"model": HAIKU, "max_tokens": 5, "stream": True,
                                        "messages": [{"role": "user", "content": "x"}]})
            text = await r.text()
        self.assertIn("event: error", text)
        (status, inp, error), = self.rows("status, input, error")
        self.assertEqual((status, inp), (502, 33))
        self.assertIn("ClientPayloadError", error)

    async def test_last_event_without_a_blank_line_still_counts(self):
        up = await Up().start(self)
        events = anthropic_sse(amsg(HAIKU, inp=20, out=9))
        events = [e for e in events if b"message_stop" not in e]
        events[-1] = events[-1].rstrip(b"\n")                  # message_delta (output tokens) ends the stream
        up.handler = lambda req, body: sse_response(req, events)
        client = await self.proxy(up)
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": HAIKU, "max_tokens": 5, "stream": True,
                                    "messages": [{"role": "user", "content": "x"}]})
        self.assertIn(b"message_delta", await r.read())
        self.assertEqual(self.rows("status, input, output"), [(200, 20, 9)])

    async def test_error_as_the_unterminated_last_event_is_logged_as_502(self):
        up = await Up().start(self)
        start = anthropic_sse(amsg(HAIKU, inp=12))[0]
        err = b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
        up.handler = lambda req, body: sse_response(req, [start, err])
        client = await self.proxy(up)
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": HAIKU, "max_tokens": 5, "stream": True,
                                    "messages": [{"role": "user", "content": "x"}]})
        self.assertIn(b"overloaded_error", await r.read())
        self.assertEqual(self.rows("status, input, error"), [(502, 12, "upstream error in stream: Overloaded")])

    async def stream(self, up, path, body, auth):
        client = await self.proxy(up)
        r = await client.post(path, headers=auth, json={**body, "stream": True})
        self.assertEqual(r.status, 200)
        return await r.read()

    async def test_stream_closed_mid_answer_is_logged_as_the_providers_502(self):
        # the provider closed the connection cleanly before the answer's end (no stop reason, no last event): the
        # agent gets what came, unchanged; the log says it failed instead of counting a full answer
        a_events = anthropic_sse(amsg(HAIKU, inp=15))[:3]                # message_start, block start, one delta
        o_events = openai_sse(omsg("gpt-5"), True)[:2]                   # role, one text delta
        created = b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1","status":"in_progress","output":[]}}\n\n'
        cases = [("/t/initech/team/a/v1/messages", {"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]},
                  {"x-api-key": KEY}, a_events),
                 ("/t/initech/team/a/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "x"}]},
                  {"Authorization": f"Bearer {KEY}"}, o_events),
                 ("/t/initech/team/a/v1/responses", {"model": "gpt-5", "input": "hi"},
                  {"Authorization": f"Bearer {KEY}"}, [created])]
        for path, body, auth, events in cases:
            with self.subTest(path):
                up = await Up().start(self)
                up.handler = lambda req, b, events=events: sse_response(req, events)
                self.assertEqual(await self.stream(up, path, body, auth), b"".join(events))
                (status, error, inp), = self.rows("status, error, input")
                self.assertEqual((status, error), (502, "upstream stream ended before the answer was finished"))
                self.assertGreater(inp, 0)                                  # what was used still counts

    async def test_streams_that_end_normally_stay_200(self):
        # a stop reason without the last event, or the last event without a stop reason (a lax compatible server)
        a_events = [e for e in anthropic_sse(amsg(HAIKU)) if b"message_stop" not in e]
        o_events = [e for e in openai_sse(omsg("gpt-5"), True) if b'"stop"' not in e]
        incomplete = ('event: response.incomplete\ndata: ' + json.dumps({"type": "response.incomplete", "response": {
            "id": "r1", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
            "output": [], "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13}}}) + '\n\n').encode()
        cases = [("/t/initech/team/a/v1/messages", {"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]},
                  {"x-api-key": KEY}, a_events),
                 ("/t/initech/team/a/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "x"}]},
                  {"Authorization": f"Bearer {KEY}"}, o_events),
                 ("/t/initech/team/a/v1/responses", {"model": "gpt-5", "input": "hi"},
                  {"Authorization": f"Bearer {KEY}"}, [incomplete])]
        for path, body, auth, events in cases:
            with self.subTest(path):
                up = await Up().start(self)
                up.handler = lambda req, b, events=events: sse_response(req, events)
                await self.stream(up, path, body, auth)
                self.assertEqual(self.rows("status, error"), [(200, None)])

    async def test_responses_stream_error_events_are_logged_as_502(self):
        created = b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1","status":"in_progress","output":[]}}\n\n'
        for err, reason in [({"type": "error", "message": "Rate limit reached"}, "Rate limit reached"),
                            ({"type": "error", "error": {"message": "Bad gateway"}}, "Bad gateway"),
                            ({"type": "error", "error": "model not loaded"}, "model not loaded"),   # Ollama-style
                            ({"type": "response.failed", "response": {"error": {"message": "boom"}}}, "boom"),
                            ({"type": "response.failed", "response": {"error": "quota exceeded"}}, "quota exceeded")]:
            with self.subTest(reason):
                up = await Up().start(self)
                up.handler = lambda req, body, err=err: sse_response(
                    req, [created, f"event: {err['type']}\ndata: {json.dumps(err)}\n\n".encode()])
                client = await self.proxy(up)
                r = await client.post("/t/initech/team/a/v1/responses", headers={"Authorization": f"Bearer {KEY}"},
                                      json={"model": "gpt-5", "input": "hi", "stream": True})
                self.assertEqual(r.status, 200)
                self.assertIn(reason.encode(), await r.read())     # the agent gets the provider's error event
                (status, error), = self.rows("status, error")
                self.assertEqual((status, error), (502, f"upstream error in stream: {reason}"))


class AccountingTest(Base):
    def anthropic_up(self, **usage):
        up = Up()
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(body["model"], inp=1000, out=1000, **usage)))
        return up

    async def test_job_cost_cap_blocks_that_job_only(self):
        up = await self.anthropic_up().start(self)
        client = await self.proxy(up, agents={"initech/a": config.AgentCfg(on_limit="block", max_job_cost_usd=0.001)})
        body = {"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}

        async def ask(job):
            r = await client.post("/t/initech/team/a/v1/messages", json=body, headers={"x-api-key": KEY, "X-GW-Job": job})
            return r.status, await r.json()
        self.assertEqual((await ask("j1"))[0], 200)
        self.engine.store.flush()
        status, ans = await ask("j1")
        self.assertEqual(status, 400)
        self.assertEqual(ans["error"]["type"], "gorilla_warden_limit")
        self.assertIn('job "j1" of "a" (owner "initech") used', ans["error"]["message"])
        self.assertEqual((await ask("j2"))[0], 200)            # another job of the same agent still runs
        self.assertEqual(len(up.seen), 2)

    async def test_stopped_loop_is_credited_at_most_what_is_left_of_the_job_budget(self):
        up = await self.anthropic_up().start(self)
        cap = 0.02
        client = await self.proxy(up, loop_detect=True, agents={"initech/a": config.AgentCfg(max_job_cost_usd=cap)})
        hdr = {"x-api-key": KEY, "X-GW-Job": "j1"}
        r = await client.post("/t/initech/team/a/v1/messages", headers=hdr,
                              json={"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "go"}]})
        self.assertEqual(r.status, 200)
        self.engine.store.flush()
        msgs = [{"role": "user", "content": "deploy"}]
        for i in range(6):
            msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "same"}]}]
        r = await client.post("/t/initech/team/a/v1/messages", headers=hdr,
                              json={"model": HAIKU, "max_tokens": 5, "messages": msgs,
                                    "tools": [{"name": "read_file", "input_schema": {}}]})
        self.assertEqual((await r.json())["error"]["type"], "gorilla_warden_loop_detected")
        (c1, _), (c2, base2) = self.rows("cost_usd, baseline_usd")
        self.assertGreater(c1 * Engine.LOOP_PROJECTION, cap - c1)   # the cap is what binds
        self.assertEqual(c2, 0.0)
        self.assertAlmostEqual(base2, cap - c1)

    async def test_stopped_loop_credit_uses_this_agents_job_spend_only(self):
        """Probe 11A: the job cap is per agent (job ids are the agents' own labels), but the loop-stop credit
        subtracted every agent's spend on that job id: another agent's "j1" spend cut this agent's credit to 0."""
        up = await self.anthropic_up().start(self)
        cap = 0.02
        client = await self.proxy(up, loop_detect=True, agents={"initech/a": config.AgentCfg(max_job_cost_usd=cap)})
        first = {"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "go"}]}
        for agent in ("b", "b", "b", "b", "a"):
            r = await client.post(f"/t/initech/team/{agent}/v1/messages", json=first,
                                  headers={"x-api-key": KEY, "X-GW-Job": "j1"})
            self.assertEqual(r.status, 200)
        self.engine.store.flush()
        msgs = [{"role": "user", "content": "deploy"}]
        for i in range(6):
            msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "same"}]}]
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY, "X-GW-Job": "j1"},
                              json={"model": HAIKU, "max_tokens": 5, "messages": msgs,
                                    "tools": [{"name": "read_file", "input_schema": {}}]})
        self.assertEqual((await r.json())["error"]["type"], "gorilla_warden_loop_detected")
        rows = self.rows("agent, cost_usd, baseline_usd")
        c_a = rows[4][1]
        self.assertGreater(sum(c for _, c, _ in rows[:4]), cap)    # agent b alone spent past a's cap on "j1"
        self.assertAlmostEqual(rows[5][2], min(c_a * Engine.LOOP_PROJECTION, cap - c_a))

    async def test_added_cache_markers_baseline_is_the_uncached_price(self):
        up = await self.anthropic_up(cache_creation_input_tokens=6000).start(self)
        client = await self.proxy(up, cache_markers=True)
        body = {"model": HAIKU, "max_tokens": 5, "system": "You are a careful agent. " * 2000,
                "tools": [{"name": "read_file", "input_schema": {}}],
                "messages": [{"role": "user", "content": "x"}]}
        r = await client.post("/t/initech/team/a/v1/messages", json=body, headers={"x-api-key": KEY})
        self.assertEqual(r.status, 200)
        self.assertIn("cache_control", json.dumps(up.seen[0][2]["system"]))   # Gorilla Warden added the marker
        (c, base, rules_), = self.rows("cost_usd, baseline_usd, rules")
        self.assertIn("markers:prefix", rules_)
        # without Gorilla Warden the same 7,000 input tokens would all have been plain input
        self.assertAlmostEqual(base, cost(HAIKU, Usage(input=7000, output=1000)))
        self.assertAlmostEqual(c, cost(HAIKU, Usage(input=1000, cache_write=6000, output=1000)))


class ReservationRenewTest(unittest.IsolatedAsyncioTestCase):
    async def test_renewing_survives_admission_errors_and_stops_when_the_hold_is_gone(self):
        eng = Engine.__new__(Engine)
        calls = []

        async def renew(rid, scopes):
            calls.append(rid)
            if len(calls) == 1:
                raise ConnectionError("admission restarting")
            return None if len(calls) == 2 else False
        eng.adm = types.SimpleNamespace(renew=renew)
        ctx = types.SimpleNamespace(recorded=False)
        with mock.patch("gw.admission.RESERVATION_RENEW_S", 0.001):
            await asyncio.wait_for(eng._renew_reservation(ctx, 7, []), 2)
            self.assertEqual(calls, [7, 7, 7])
            ctx.recorded, calls[:] = True, []
            await asyncio.wait_for(eng._renew_reservation(ctx, 7, []), 2)
        self.assertEqual(calls, [])


class PureHelpersTest(unittest.TestCase):
    def test_passthrough_usage_never_fails_on_odd_answers(self):
        pu = Engine._passthrough_usage
        self.assertEqual(pu("openai", b"", b"not json"), ("-", Usage()))
        self.assertEqual(pu("openai", b"", b'{"usage": {"prompt_tokens": "x"}}')[0], "-")
        usage = b'{"usage": {"prompt_tokens": 12, "total_tokens": 12}}'
        self.assertEqual(pu("openai", b'{"model": "text-embedding-3-small"}', usage)[0], "text-embedding-3-small")
        self.assertEqual(pu("openai", b"--multipart--", usage), ("unknown", Usage(input=12)))
        self.assertEqual(pu("openai", b"[1, 2]", usage)[0], "unknown")

    def test_routed_tool_step_with_bad_arguments_is_rejected(self):
        req = {"tools": [{"type": "function", "function": {"name": "read"}}]}

        def resp(args):
            return {"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "read", "arguments": args}}]}}]}
        self.assertTrue(rules.routed_ok(resp('{"path": "a"}'), req, "openai", "tool_steps"))
        self.assertFalse(rules.routed_ok(resp('{"path": '), req, "openai", "tool_steps"))
        self.assertFalse(rules.routed_ok(resp('["a"]'), req, "openai", "tool_steps"))

    def test_openai_tool_results_are_trimmed_and_anthropic_odd_parts_left_alone(self):
        noisy = "\x1b[32mok\x1b[0m"
        body = {"messages": [{"role": "tool", "tool_call_id": "1", "content": noisy},
                             {"role": "tool", "tool_call_id": "2", "content": [{"type": "text", "text": noisy},
                                                                               {"type": "image_url"}]}]}
        self.assertEqual(rules.trim(body, "openai"), 2 * (len(noisy) - 2))
        self.assertEqual(body["messages"][0]["content"], "ok")
        self.assertEqual(body["messages"][1]["content"][0]["text"], "ok")
        body = {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1",
                                                          "content": [{"type": "text", "text": noisy}, "stray"]}]}]}
        self.assertEqual(rules.trim(body, "anthropic"), len(noisy) - 2)
        self.assertEqual(body["messages"][0]["content"][0]["content"], [{"type": "text", "text": "ok"}, "stray"])

    def test_new_team_over_the_team_limit_is_refused(self):
        lim = limits.Limits(max_teams=2)
        self.assertFalse(limits.check_new_agent(lim, 0, 2, True).ok)
        self.assertTrue(limits.check_new_agent(lim, 0, 2, False).ok)   # an existing team can still grow


class ConnTestMessagesTest(unittest.IsolatedAsyncioTestCase):
    def conn(self, base, provider="openai"):
        return types.SimpleNamespace(kind="api", provider=provider, base_url=base)

    async def test_missing_address_or_key_is_explained_without_a_call(self):
        r = await conntest.check(self.conn(""), "fake-k", False)
        self.assertEqual(r["ok"], False)
        self.assertIn("no server address", r["message"])
        r = await conntest.check(self.conn("http://127.0.0.1:9"), None, False)
        self.assertIn("no API key", r["message"])

    async def test_busy_failing_and_silent_providers(self):
        statuses = iter([429, 503])

        async def h(request):
            if request.headers.get("Authorization") == "Bearer fake-slow":
                await asyncio.sleep(1)
            return web.json_response({}, status=next(statuses))
        app = web.Application()
        app.router.add_get("/v1/models", h)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        base = f"http://127.0.0.1:{srv.port}"
        r = await conntest.check(self.conn(base), "fake-k", False)
        self.assertEqual((r["ok"], r["status"]), (False, 429))
        r = await conntest.check(self.conn(base), "fake-k", False)
        self.assertEqual((r["ok"], r["status"]), (False, 503))
        r = await conntest.check(self.conn(base), "fake-slow", False, timeout=0.2)
        self.assertIn("didn't answer within 0.2 seconds", r["message"])
        self.assertNotIn("fake-", json.dumps(r))


def wav_b64(seconds: float, rate: int = 16000) -> str:
    """A mono 16-bit PCM WAV of silence, base64 (as OpenAI input_audio carries it)."""
    data = b"\0\0" * int(seconds * rate)
    fmt = (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little") \
        + (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    riff = b"WAVE" + b"fmt " + len(fmt).to_bytes(4, "little") + fmt + b"data" + len(data).to_bytes(4, "little") + data
    return base64.b64encode(b"RIFF" + len(riff).to_bytes(4, "little") + riff).decode()


def deltas(raw: bytes) -> list[dict]:
    return [d for _, data in SSEParser().feed(raw) if data and data != "[DONE]"
            for ch in json.loads(data).get("choices") or [] for d in [ch.get("delta") or {}]]


class OpenAIChatFidelityTest(Base):
    """OpenAI Chat Completions review (2026-10-06): each test fails on the code before."""
    OAI = {"Authorization": f"Bearer {KEY}"}

    async def post(self, client, body):
        return await client.post("/t/initech/team/a/v1/chat/completions", json=body, headers=self.OAI)

    async def test_malformed_stream_options_and_tool_call_function_are_400s(self):
        """Before: stream_options true / "yes" / [1], or a tool call's function null or a string, was a 500
        (which SDKs retry) from inside the proxy."""
        up = await Up().start(self)
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(omsg("gpt-5")))
        client = await self.proxy(up, loop_detect=True)
        for bad in (True, "yes", [1]):
            r = await self.post(client, {"model": "gpt-5", "stream": True, "stream_options": bad,
                                         "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(r.status, 400, bad)
            self.assertEqual((await r.json())["error"]["type"], "invalid_request_error")
        for fn in (None, "read_file"):
            msgs = [{"role": "user", "content": "go"},
                    {"role": "assistant", "content": None,
                     "tool_calls": [{"id": "c1", "type": "function", "function": fn}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
            r = await self.post(client, {"model": "gpt-5", "messages": msgs})
            self.assertEqual(r.status, 400 if fn is not None else 200, fn)   # absent/null: the provider judges
        self.assertEqual(len(up.seen), 1)
        # the loop stop reads such a body without failing, whatever reaches it
        steps = formats.tool_steps({"messages": [{"role": "assistant", "tool_calls": [
            {"id": "a", "function": "x"}, {"id": "b", "function": {"name": "f", "arguments": {"k": 1}}}]}]},
            formats.OPENAI)
        self.assertEqual([(s.name, s.args) for s in steps], [("", {}), ("f", None)])

    async def test_whole_answer_without_usage_is_estimated(self):
        """Before: logged as 0 tokens and $0, and counted as priced."""
        up = await Up().start(self)
        answer = omsg("gpt-5", text="word " * 200)
        del answer["usage"]
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(answer))
        client = await self.proxy(up)
        r = await self.post(client, {"model": "gpt-5", "messages": [{"role": "user", "content": "x " * 700}]})
        self.assertEqual(r.status, 200)
        (inp, out, cost_usd, rules_), = self.rows("input, output, cost_usd, rules")
        self.assertGreater(inp, 300)
        self.assertGreater(out, 200)
        self.assertGreater(cost_usd, 0)
        self.assertIn("usage_estimated", rules_)

    async def test_reported_output_stands_when_only_input_is_missing(self):
        """Review of this shift's change: an answer reporting prompt_tokens 0 and completion_tokens 30 was
        logged with ~59 output tokens (the answer's JSON length); only the input is estimated now."""
        up = await Up().start(self)
        answer = omsg("gpt-5", text="word " * 200)
        answer["usage"] = {"prompt_tokens": 0, "completion_tokens": 30, "total_tokens": 30}
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(answer))
        client = await self.proxy(up)
        r = await self.post(client, {"model": "gpt-5", "messages": [{"role": "user", "content": "x " * 700}]})
        self.assertEqual(r.status, 200)
        (inp, out, rules_), = self.rows("input, output, rules")
        self.assertGreater(inp, 300)
        self.assertEqual(out, 30)
        self.assertIn("usage_estimated", rules_)

    async def test_answer_with_fields_a_stream_replay_drops_isnt_cached(self):
        """Before: a cached answer with annotations / audio / reasoning text, replayed to a streaming client, lost
        them (the cache key ignores `stream`). A plain answer (empty annotations, null audio) is still cached."""
        for extra, cached in (({"annotations": [{"type": "url_citation", "url_citation": {"url": "u"}}]}, False),
                              ({"reasoning_content": "thinking"}, False),
                              ({"annotations": [], "audio": None, "refusal": None}, True)):
            with self.subTest(extra=extra):
                up = await Up().start(self)
                answer = omsg("gpt-5")
                answer["choices"][0]["message"].update(extra)
                up.handler = lambda req, body, a=answer: asyncio.sleep(0, web.json_response(a))
                client = await self.proxy(up, exact_cache=True)
                body = {"model": "gpt-5", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
                for stream in (False, True):
                    r = await self.post(client, dict(body, stream=stream))
                    self.assertEqual(r.status, 200)
                    await r.read()
                self.assertEqual(len(up.seen), 1 if cached else 2)

    def test_routed_answer_replayed_as_a_stream_keeps_every_message_field(self):
        """Before: openai_sse sent only content, refusal and tool calls (a routed answer to a streaming client)."""
        resp = omsg("gpt-5-mini", text="answer")
        msg = resp["choices"][0]["message"]
        msg.update(reasoning_content="first I think", annotations=[{"type": "url_citation"}],
                   audio={"id": "au1", "transcript": "answer"}, refusal=None)
        resp["service_tier"] = "priority"
        raw = b"".join(openai_sse(resp, True))
        ds = deltas(raw)
        got = {k: v for d in ds for k, v in d.items() if k not in ("role", "content")}
        self.assertEqual(got, {"reasoning_content": "first I think", "annotations": [{"type": "url_citation"}],
                               "audio": {"id": "au1", "transcript": "answer"}})
        order = [k for d in ds for k in d if k != "role" and d[k]]
        self.assertLess(order.index("reasoning_content"), order.index("content"))
        self.assertEqual(replay(raw, OpenAIAccumulator())["service_tier"], "priority")

    def test_priority_tier_is_priced_at_twice_standard_and_flex_at_standard(self):
        """Before: service_tier was ignored; a priority answer was logged at half its price."""
        u = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 200}}
        std = cost("gpt-5", formats.usage_from_response({"usage": u}, formats.OPENAI))
        pri = formats.usage_from_response({"usage": u, "service_tier": "priority"}, formats.OPENAI)
        self.assertEqual(pri.service_tier, "priority")
        self.assertAlmostEqual(cost("gpt-5", pri), 2 * std)
        flex = formats.usage_from_response({"usage": u, "service_tier": "flex"}, formats.OPENAI)
        self.assertAlmostEqual(cost("gpt-5", flex), std)      # billed lower; counted high, the safe side
        self.assertAlmostEqual(cost("gpt-5", pri + Usage(input=1)), cost("gpt-5", Usage(input=801, cache_read=200,
                                                                                        output=100)) * 2)
        # the tier reaches the meter through the stream reader and the Responses API too
        acc = OpenAIAccumulator()
        acc.add(json.dumps({"id": "c", "service_tier": "priority", "choices": []}))
        self.assertEqual(formats.usage_from_response(acc.result(), formats.OPENAI).service_tier, "priority")
        from gw.providers.openai_responses import OpenAIResponsesAdapter
        r = OpenAIResponsesAdapter().usage({"service_tier": "priority",
                                                     "usage": {"input_tokens": 10, "output_tokens": 1}})
        self.assertEqual(r.service_tier, "priority")
        # an Anthropic answer's usage.service_tier isn't a price tier
        a = formats.usage_from_response({"usage": {"input_tokens": 1000, "output_tokens": 10,
                                                   "service_tier": "priority"}}, formats.ANTHROPIC)
        self.assertAlmostEqual(cost(HAIKU, a), cost(HAIKU, Usage(input=1000, output=10)))

    def test_input_audio_is_estimated_by_its_length_not_its_bytes(self):
        """Before: 30 s of WAV was estimated at ~366k tokens (its base64), so a block budget held it at hundreds of
        times its billed size."""
        def est(part):
            body = {"model": "gpt-4o-audio-preview", "messages": [{"role": "user", "content": [
                {"type": "text", "text": "transcribe"}, part]}]}
            return (len(json.dumps(body)) + formats.attachment_adjustment(body, CHARS_PER_TOKEN)) / CHARS_PER_TOKEN
        wav = {"type": "input_audio", "input_audio": {"data": wav_b64(30), "format": "wav"}}
        self.assertGreater(est(wav), 300)          # OpenAI: ~1 token per 100 ms
        self.assertLess(est(wav), 500)
        mp3 = {"type": "input_audio", "input_audio": {"data": "SUQz" + "A" * 400_000, "format": "mp3"}}
        self.assertAlmostEqual(est(mp3), formats.AUDIO_TOKENS, delta=60)
        for odd in ("not base64 at all!", "UklGRg", "UklGRiQAAABXQVZFZGF0YQAAAAA=", "", None):   # never raises
            formats.attachment_adjustment({"messages": [{"content": [
                {"type": "input_audio", "input_audio": {"data": odd, "format": "wav"}}]}]}, CHARS_PER_TOKEN)

    async def test_stream_event_that_isnt_an_object_ends_with_an_error_and_a_502(self):
        """Before: data: "overloaded" (or null, or a list) crashed the relay: the agent's stream was cut with no
        error event and a 500 was logged with 0 tokens. A null choice is skipped."""
        first = b"data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-5",
                                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hel"},
                                                     "finish_reason": None}]}).encode() + b"\n\n"
        for bad, reason in ((b'data: "overloaded"\n\n', "overloaded"), (b"data: null\n\n", "not an object"),
                            (b"data: []\n\n", "not an object")):
            with self.subTest(bad):
                up = await Up().start(self)
                up.handler = lambda req, body, bad=bad: sse_response(req, [first, bad, b"data: [DONE]\n\n"])
                client = await self.proxy(up)
                r = await self.post(client, {"model": "gpt-5", "stream": True,
                                             "messages": [{"role": "user", "content": "x " * 300}]})
                self.assertEqual(r.status, 200)
                raw = await r.read()
                self.assertIn(b'"error"', raw)          # an error event the agent's SDK can read
                self.assertNotIn(bad, raw)
                (status, inp, error, rules_), = self.rows("status, input, error, rules")
                self.assertEqual(status, 502)
                self.assertIn(reason, error)
                self.assertGreater(inp, 0)
                self.assertIn("usage_estimated", rules_)
        up = await Up().start(self)
        nul = b'data: {"id":"c","choices":[null,{"index":0,"delta":"x","finish_reason":"stop"}]}\n\n'
        up.handler = lambda req, body: sse_response(req, [first, nul, b"data: [DONE]\n\n"])
        client = await self.proxy(up)
        r = await self.post(client, {"model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        await r.read()
        self.assertEqual(self.rows("status"), [(200,)])

    async def test_reservation_reads_max_completion_tokens_and_n(self):
        eng = Engine.__new__(Engine)
        seen = []

        async def reserve(scopes, usd, tokens, now=None, read_at=None):
            seen.append(tokens)
            return {"ok": True}
        eng.adm = types.SimpleNamespace(reserve=reserve)
        eng.learn = {}
        eng.store = None
        eng.cfg, eng.registry = types.SimpleNamespace(tenant=lambda t: None, machine=None), None
        with mock.patch("gw.guard.remaining", return_value=[{"scope": "agent:initech/a"}]):
            # the longest possible answer in full, n times, with no 1,000 cap; none set: 32,768 (audit F-001)
            for extra, out in (({"max_completion_tokens": 50}, 50), ({"max_tokens": 50, "n": 3}, 150),
                               ({"max_completion_tokens": 5000, "n": 2}, 10000), ({}, 32768)):
                ctx = types.SimpleNamespace(now=0.0, tenant="initech", agent="a", job="-", raw_len=0, input_scale=1.0, prior_tokens=0,
                                            view=None, orig_model="gpt-5", rules=[],
                                            body={"model": "gpt-5", "messages": [], **extra})
                self.assertIsNone(await eng._reserve_budget(ctx, None))
                self.assertEqual(seen[-1], out, extra)
            # continuing a conversation the provider keeps: its size counts, and it learns as a later turn
            ctx = types.SimpleNamespace(now=0.0, tenant="initech", agent="a", job="-", raw_len=35, input_scale=1.0,
                                        prior_tokens=4000, view=None, orig_model="gpt-5", rules=[],
                                        body={"model": "gpt-5", "max_tokens": 50})
            self.assertIsNone(await eng._reserve_budget(ctx, None))
            self.assertEqual(seen[-1], 4000 + 10 + 50)
            self.assertEqual(eng._phase(ctx), "later")


    async def test_reservation_prices_fast_mode_and_priority_tier(self):
        """Probe 11A: the in-flight reservation priced every request at the standard rate, so a fast-mode Opus
        request (2x) or an OpenAI priority-tier one (2x) reserved half its cost against a blocking budget."""
        eng = Engine.__new__(Engine)
        seen = []

        async def reserve(scopes, usd, tokens, now=None, read_at=None):
            seen.append(usd)
            return {"ok": True}
        eng.adm = types.SimpleNamespace(reserve=reserve)
        eng.learn = {}
        eng.store = None
        eng.cfg, eng.registry = types.SimpleNamespace(tenant=lambda t: None, machine=None), None
        with mock.patch("gw.guard.remaining", return_value=[{"scope": "agent:initech/a"}]):
            for model, extra, mult in (("claude-opus-5-5", {}, 1), ("claude-opus-5-5", {"speed": "fast"}, 2),
                                       ("gpt-5", {"service_tier": "priority"}, 2), ("gpt-5", {}, 1)):
                ctx = types.SimpleNamespace(now=0.0, tenant="initech", agent="a", job="-", raw_len=3500, input_scale=1.0,
                                            prior_tokens=0, view=None, orig_model=model, rules=[],
                                            body={"model": model, "max_tokens": 1000, **extra})
                self.assertIsNone(await eng._reserve_budget(ctx, None))
                p = price_of(model)
                self.assertAlmostEqual(seen[-1], (1000 * p.input + 1000 * p.output) * mult / 1e6, msg=(model, extra))

if __name__ == "__main__":
    unittest.main()
