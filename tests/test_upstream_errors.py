# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A provider that can't be reached gets a plain-English 502 that says what happened and where;
an agent that hangs up mid-answer still has its usage logged."""
import asyncio
import contextlib
import json
import os
import socket
import sqlite3
import tempfile
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw import proxy as proxy_mod
from gw.proxy import ENGINE, make_app as proxy_app
from gw.registry import RegistryError, check_base_url
from tests.waits import async_until

KEY = "fake-upstream-errors-123"
BODY = {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]}


def logged_rows(engine, sql: str) -> list:
    """The request log's rows as they are now (queued rows written first)."""
    engine.store.flush()
    with contextlib.closing(sqlite3.connect(engine.cfg.db)) as db:
        return db.execute(sql).fetchall()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ProductionServer(TestServer):
    """The proxy served the way gw.app runs it: aiohttp's run_app/AppRunner default is handler_cancellation=False,
    while its TestServer always turns cancellation on. An agent hanging up mid-stream then shows up as a failed
    write, not a cancelled handler (it was logged as a provider 502 with no usage)."""
    async def _make_runner(self, **kwargs):
        return await super()._make_runner(**{**kwargs, "handler_cancellation": False})


class UpstreamErrorTest(unittest.IsolatedAsyncioTestCase):
    server = TestServer

    async def proxy(self, up, agents=None, provider_wait_s=None):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": up, "anthropic": up}, provider_wait_s=provider_wait_s)
        cfg.agents = agents or {}
        client = TestClient(self.server(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def ask(self, client, path="/v1/chat/completions"):
        r = await client.post(f"/t/initech/team/a{path}", json=BODY, headers={"Authorization": f"Bearer {KEY}"})
        return r.status, (await r.json())["error"]["message"]

    async def test_nothing_listening(self):
        port = closed_port()
        client = await self.proxy(f"http://127.0.0.1:{port}")
        for path in ("/v1/chat/completions", "/v1/models"):
            status, msg = await self.ask(client, path)
            self.assertEqual(status, 502)
            self.assertIn(f"couldn't reach the provider at 127.0.0.1:{port}", msg)
            self.assertIn("Check that the provider is running", msg)

    async def test_tls_failure_is_not_called_not_running(self):
        plain = TestServer(web.Application())          # plain HTTP, addressed with https://
        await plain.start_server()
        self.addAsyncCleanup(plain.close)
        client = await self.proxy(f"https://127.0.0.1:{plain.port}")
        status, msg = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertIn("secure connection to the provider", msg)
        self.assertNotIn("Check that the provider is running", msg)

    async def test_redirect_not_followed(self):
        # aiohttp drops only Authorization on a cross-host redirect: x-api-key and the prompt would follow it
        got = []

        async def catch(request):
            got.append(dict(request.headers))
            return web.json_response({})
        sink = web.Application()
        sink.router.add_route("*", "/{p:.*}", catch)
        sink_srv = TestServer(sink, host="localhost")
        await sink_srv.start_server()
        self.addAsyncCleanup(sink_srv.close)

        async def bounce(request):
            raise web.HTTPPermanentRedirect(f"http://localhost:{sink_srv.port}{request.path}")
        hop = web.Application()
        hop.router.add_route("*", "/{p:.*}", bounce)
        hop_srv = TestServer(hop, host="127.0.0.1")
        await hop_srv.start_server()
        self.addAsyncCleanup(hop_srv.close)
        client = await self.proxy(f"http://127.0.0.1:{hop_srv.port}")
        for path in ("/v1/chat/completions", "/v1/messages", "/v1/embeddings"):
            r = await client.post(f"/t/initech/team/a{path}", json=BODY,
                                  headers={"x-api-key": KEY, "Authorization": f"Bearer {KEY}"})
            self.assertEqual(r.status, 308, path)
        self.assertEqual(got, [])

    async def test_connection_dropped(self):
        async def drop(request):
            request.transport.close()
            return web.Response()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", drop)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        status, msg = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertIn(f"provider at 127.0.0.1:{up.port} closed the connection", msg)

    async def test_provider_goes_silent(self):
        async def hang(request):
            await asyncio.sleep(5)
            return web.Response()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", hang)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        with mock.patch.object(proxy_mod, "UPSTREAM_READ_TIMEOUT", 0.3):
            client = await self.proxy(f"http://127.0.0.1:{up.port}")
            status, msg = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertIn(f"provider at 127.0.0.1:{up.port} sent nothing", msg)
        self.assertIn("stopped waiting", msg)

    async def test_provider_wait_setting(self):
        # [server] provider_wait_s replaces the 10 minutes (Dec 2: Hermes waits 30 minutes itself, so on a slow local
        # model Warden gave up first): a provider slower than the default but within the setting is waited for,
        # and the message names the setting's time
        async def slow(request):
            await asyncio.sleep(0.6)
            return web.json_response({"id": "x", "object": "chat.completion", "model": "m", "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        with mock.patch.object(proxy_mod, "UPSTREAM_READ_TIMEOUT", 0.2):
            client = await self.proxy(f"http://127.0.0.1:{up.port}", provider_wait_s=3)
            r = await client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                  headers={"Authorization": f"Bearer {KEY}"})
            self.assertEqual(r.status, 200, await r.text())
            client = await self.proxy(f"http://127.0.0.1:{up.port}", provider_wait_s=0.3)
            status, msg = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertIn("sent nothing for 0.3 seconds", msg)

    def test_provider_wait_words(self):
        e = proxy_mod.Engine.__new__(proxy_mod.Engine)
        ctx = mock.Mock(base_url="http://127.0.0.1:11434")
        for wait, words in ((None, "10 minutes"), (1800, "30 minutes"), (90, "90 seconds"), (150, "150 seconds")):
            e.cfg = config.Config(provider_wait_s=wait)
            self.assertIn(f"provider at 127.0.0.1:11434 sent nothing for {words}",
                          e._unreachable(ctx, asyncio.TimeoutError()))

    async def test_connect_timeout_is_not_called_ten_minutes_of_silence(self):
        # a host that drops connection attempts (a firewall): the attempt to this port never completes, so
        # aiohttp's own connect timeout fires. (A listener with a full backlog drops them on Linux only: macOS
        # still accepts, and the test then waited for an answer instead.) The test client's own connections
        # to the proxy go through untouched.
        port = closed_port()
        real = aiohttp.connector.aiohappyeyeballs.start_connection

        async def dropped(addr_infos, *args, **kwargs):
            if any(info[4][1] == port for info in addr_infos):
                await asyncio.sleep(3600)
            return await real(addr_infos, *args, **kwargs)
        self.enterContext(mock.patch.object(aiohttp.connector.aiohappyeyeballs, "start_connection", dropped))
        with mock.patch.object(proxy_mod, "UPSTREAM_CONNECT_TIMEOUT", 0.3):
            client = await self.proxy(f"http://127.0.0.1:{port}")
            status, msg = await asyncio.wait_for(self.ask(client), 5)
        self.assertEqual(status, 502)
        self.assertIn(f"couldn't reach the provider at 127.0.0.1:{port}", msg)
        self.assertIn("didn't answer within 0.3 seconds", msg)
        self.assertNotIn("minutes", msg)   # was "sent nothing for 10 minutes", after 10 seconds

    async def test_stream_cut_off_ends_with_an_error_event(self):
        chunks = {"/v1/chat/completions": b'data: {"id":"x","object":"chat.completion.chunk",'
                                          b'"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
                  "/v1/messages": b'event: message_start\ndata: {"type":"message_start","message":'
                                  b'{"id":"m","usage":{"input_tokens":1,"output_tokens":0}}}\n\n',
                  "/v1/models": b'{"data": ['}

        async def half(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(chunks[request.path])
            await asyncio.sleep(0.05)
            request.transport.close()
            return r
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", half)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        for path, event in (("/v1/chat/completions", b"data: {\"error\""), ("/v1/messages", b"event: error\n")):
            r = await client.post(f"/t/initech/team/a{path}", json={**BODY, "stream": True, "max_tokens": 5},
                                  headers={"Authorization": f"Bearer {KEY}", "x-api-key": KEY})
            raw = await asyncio.wait_for(r.read(), 5)   # used to hang until the agent's own timeout
            self.assertIn(chunks[path], raw)
            self.assertIn(event, raw)
            self.assertIn(b"closed the connection before it finished answering", raw)
        r = await client.get("/t/initech/team/a/v1/models", headers={"Authorization": f"Bearer {KEY}"})
        with self.assertRaises(aiohttp.ClientPayloadError):
            await asyncio.wait_for(r.read(), 5)

    async def test_agent_hangs_up(self):
        async def slow(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","model":'
                          b'"claude-haiku-4-5","usage":{"input_tokens":5000,"output_tokens":1}}}\n\n')
            for _ in range(100):
                await asyncio.sleep(0.05)
                await r.write(b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
                              b'"delta":{"type":"text_delta","text":"word "}}\n\n')
            return r
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        # a block-mode budget: the request holds a reservation while in flight
        client = await self.proxy(f"http://127.0.0.1:{up.port}",
                                  {"initech/a": config.AgentCfg(on_limit="block", max_usd_per_day=10.0)})
        r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                              json={"model": "claude-haiku-4-5", "max_tokens": 100, "stream": True,
                                    "messages": [{"role": "user", "content": "x"}]})
        await r.content.readany()
        engine = client.server.app[ENGINE]
        self.assertTrue(any(engine.adm.adm.inflight.values()))   # held while the answer streams
        r.close()
        sql = "SELECT stream, status, input, error FROM requests ORDER BY ts"
        self.assertTrue(await async_until(lambda: logged_rows(engine, sql)))
        rows = logged_rows(engine, sql)
        # mid-stream: the agent had its 200, and the 5,000 input tokens the provider counted are logged
        self.assertEqual(rows, [(1, 200, 5000, "agent closed the connection")])
        self.assertTrue(await async_until(lambda: not [k for k, v in engine.adm.adm.inflight.items() if v]))
        self.assertEqual([k for k, v in engine.adm.adm.inflight.items() if v], [])   # reservation released

    async def test_hang_up_without_provider_usage_is_estimated(self):
        async def slow(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            for _ in range(100):   # OpenAI format: the usage chunk would come last
                await r.write(b'data: {"id":"x","object":"chat.completion.chunk",'
                              b'"choices":[{"index":0,"delta":{"content":"word "}}]}\n\n')
                await asyncio.sleep(0.05)
            return r
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                              json={**BODY, "stream": True, "messages": [{"role": "user", "content": "x" * 3500}]})
        await r.content.readany()
        r.close()
        engine = client.server.app[ENGINE]
        sql = "SELECT status, input, output, rules FROM requests"
        self.assertTrue(await async_until(lambda: logged_rows(engine, sql)))
        (status, inp, out, rules), = logged_rows(engine, sql)
        self.assertEqual((status, rules), (200, "usage_estimated"))
        self.assertGreater(inp, 900)    # ~1,000 tokens sent, by the pre-send estimate
        self.assertGreater(out, 0)

    async def test_hang_up_before_the_answer_starts(self):
        async def slow(request):
            await asyncio.sleep(1.0)
            return web.json_response({})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        for stream in (True, False):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(client.post(
                    "/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                    json={"model": "claude-haiku-4-5", "max_tokens": 5, "stream": stream,
                          "messages": [{"role": "user", "content": "x"}]}), 0.3)
        engine = client.server.app[ENGINE]
        sql = "SELECT stream, status, input, error FROM requests ORDER BY stream DESC"
        self.assertTrue(await async_until(lambda: len(logged_rows(engine, sql)) >= 2))
        rows = logged_rows(engine, sql)
        self.assertEqual(rows, [(1, 499, 0, "agent closed the connection"), (0, 499, 0, "agent closed the connection")])

    async def test_hang_up_while_the_provider_works_drops_the_provider_request(self):
        """The agent hangs up while the provider is still working on the answer (a long prompt, or Ollama holding
        back a tool call): the provider's request is dropped at once, as a direct connection would be, and the
        hang-up is logged as 499, not left running for nobody until the provider answers (crew, Oct 14: Ollama
        generated 21 s on for a Hermes the harness had killed; it was then logged as a provider 502)."""
        dropped = asyncio.Event()
        async def slow(request):
            await request.read()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                dropped.set()
                raise
            return web.json_response({})
        app = web.Application(handler_args={"handler_cancellation": True})
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        engine = client.server.app[ENGINE]
        sql = "SELECT stream, status, input, error FROM requests ORDER BY id"
        for stream in (True, False):
            dropped.clear()
            # a key (account) each: the first request to an account whose limits aren't known yet holds the next
            # ones for up to admission.COLD_HOLD_S when it never gets an answer
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(client.post(
                    "/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}-{stream}"},
                    json={**BODY, "stream": stream}), 0.3)
            await asyncio.wait_for(dropped.wait(), proxy_mod.AGENT_WATCH_S + 10)
            self.assertTrue(await async_until(lambda: len(logged_rows(engine, sql)) == (1 if stream else 2)))
        self.assertEqual(logged_rows(engine, sql), [(1, 499, 0, "agent closed the connection"),
                                                    (0, 499, 0, "agent closed the connection")])

    async def test_hang_up_on_the_first_request_does_not_hold_the_next_ones(self):
        """The first request to an account (whose limits aren't known yet) holds the next ones until its answer
        shows the limits. If its agent hangs up first, the next request goes as soon as Warden notices (about
        AGENT_WATCH_S), not after the whole cold-start hold (admission.COLD_HOLD_S, 5 s; 3.5 s measured, Oct 15)."""
        calls = []
        async def first_slow(request):
            await request.read()
            calls.append(1)
            if len(calls) == 1:
                await asyncio.sleep(30)
            return web.json_response({"id": "x", "object": "chat.completion", "model": "gpt-5",
                                      "choices": [{"index": 0, "finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": "ok"}}],
                                      "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})
        app = web.Application(handler_args={"handler_cancellation": True})
        app.router.add_route("*", "/{tail:.*}", first_slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        first = asyncio.ensure_future(client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                                  headers={"Authorization": f"Bearer {KEY}"}))
        self.assertTrue(await async_until(lambda: calls))
        t = asyncio.get_running_loop().time()
        second = asyncio.ensure_future(client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                                   headers={"Authorization": f"Bearer {KEY}"}))
        await asyncio.sleep(0.2)
        self.assertEqual(len(calls), 1)                          # held for the first one's answer
        first.cancel()                                           # its agent hangs up
        with contextlib.suppress(asyncio.CancelledError):
            await first
        r = await asyncio.wait_for(second, 10)
        self.assertEqual(r.status, 200)
        r.release()
        self.assertLess(asyncio.get_running_loop().time() - t, proxy_mod.AGENT_WATCH_S + 2.0)

    async def test_provider_reason_is_logged_with_keys_masked(self):
        bodies = iter([
            {"error": {"message": "Incorrect API key provided: sk-proj-AbC1****xyz9. See your account."}},
            {"error": "registry.local/qwen2.5:7b-instruct does not support thinking"},     # Ollama's shape
            {"error": {"message": "x" * 400}},
            {"detail": "no message field"}])
        async def refuse(request):
            return web.json_response(next(bodies), status=400)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", refuse)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        r = await client.post("/t/initech/team/a/v1/chat/completions", json={**BODY, "stream": True},
                              headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual((await r.json())["error"]["message"],     # the agent gets the provider's body as it was
                         "Incorrect API key provided: sk-proj-AbC1****xyz9. See your account.")
        for _ in range(3):
            await client.post("/t/initech/team/a/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {KEY}"})
        engine = client.server.app[ENGINE]
        engine.store.flush()
        errs = [e for e, in sqlite3.connect(engine.cfg.db).execute("SELECT error FROM requests ORDER BY id")]
        self.assertEqual(errs[0], "upstream 400: Incorrect API key provided: [hidden] See your account.")
        self.assertEqual(errs[1], "upstream 400: registry.local/qwen2.5:7b-instruct does not support thinking")
        self.assertEqual(len(errs[2]), len("upstream 400: ") + proxy_mod.REASON_CHARS)
        self.assertTrue(errs[2].endswith("…"))
        self.assertEqual(errs[3], "upstream 400")
        self.assertEqual(proxy_mod.provider_reason(f"bad token {'Ab3' * 9} and {KEY}"),
                         "bad token [hidden] and [hidden]")
        for said, logged in [  # key shapes without a known prefix or a digit; model names and numbers stay readable
                (f"invalid key {'0a' * 16}", "invalid key [hidden]"),
                (f"pplx-{'0a' * 12} refused", "[hidden] refused"),
                ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "Authorization: Bearer [hidden]"),
                ('api_key="zzzzzzzzzzzz" invalid', 'api_key="[hidden]" invalid'),
                ("AbcdefghijKLMNOPqrstuvwx is not valid", "[hidden] is not valid"),
                ("model claude-haiku-4-5-20251001 not found", "model claude-haiku-4-5-20251001 not found"),
                ("max_tokens: 100000 > 64000", "max_tokens: 100000 > 64000")]:
            self.assertEqual(proxy_mod.provider_reason(said), logged)
        from gw.ui import explain_failure
        self.assertEqual(explain_failure(400, errs[1]), 'the provider refused the request as wrong. The provider '
                         'said: "registry.local/qwen2.5:7b-instruct does not support thinking"')
        self.assertEqual(explain_failure(400, "upstream 400"), "the provider refused the request as wrong. The agent "
                                                               "shows the provider's exact reason.")
        self.assertIn("got only part of it", explain_failure(502, "upstream stream ended before the answer was finished"))
        self.assertIn("held the request back", explain_failure(499, "agent closed the connection while held in the queue"))
        self.assertEqual(explain_failure(499, "agent closed the connection"), "the agent hung up before the answer came back.")

    async def test_error_event_in_a_stream_is_logged_and_not_cached(self):
        calls = []
        def ev(name, d):
            return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()
        async def overloaded(request):
            calls.append(1)
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(ev("message_start", {"type": "message_start", "message": {
                "id": "m1", "type": "message", "role": "assistant", "model": "claude-haiku-4-5", "content": [],
                "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 1}}}))
            await r.write(ev("content_block_start", {"type": "content_block_start", "index": 0,
                                                     "content_block": {"type": "text", "text": ""}}))
            await r.write(ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                     "delta": {"type": "text_delta", "text": "Half an ans"}}))
            await r.write(ev("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
            await r.write_eof()
            return r
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", overloaded)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        cfg_agents = {"initech/a": config.AgentCfg(exact_cache="always")}
        client = await self.proxy(f"http://127.0.0.1:{up.port}", agents=cfg_agents)
        client.server.app[ENGINE].cfg.exact_cache = True
        body = {"model": "claude-haiku-4-5", "max_tokens": 50, "stream": True, "temperature": 0,
                "messages": [{"role": "user", "content": "x"}]}
        for _ in range(2):
            r = await client.post("/t/initech/team/a/v1/messages", headers={"x-api-key": KEY}, json=body)
            self.assertIn("overloaded_error", await r.text())     # the agent sees the provider's error event
        self.assertEqual(len(calls), 2)                            # the partial answer was not cached
        engine = client.server.app[ENGINE]
        engine.store.flush()
        rows = sqlite3.connect(engine.cfg.db).execute("SELECT status, input, error FROM requests").fetchall()
        # the input the provider reported before the error still counts (it may bill it)
        self.assertEqual(rows, [(502, 10, "upstream error in stream: Overloaded")] * 2)

    async def test_error_chunk_in_an_openai_stream_is_logged_and_not_cached(self):
        calls = []
        async def fail(request):
            calls.append(1)
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(b'data: {"id":"c1","model":"gpt-5","choices":[{"index":0,"delta":{"content":"Half"}}]}\n\n')
            await r.write(b'data: {"error":{"message":"The server had an error","type":"server_error"}}\n\n')
            await r.write_eof()
            return r
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", fail)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}", agents={"initech/a": config.AgentCfg(exact_cache="always")})
        client.server.app[ENGINE].cfg.exact_cache = True
        for _ in range(2):
            r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                                  json={**BODY, "stream": True, "temperature": 0})
            self.assertIn("server_error", await r.text())
        self.assertEqual(len(calls), 2)
        engine = client.server.app[ENGINE]
        engine.store.flush()
        rows = sqlite3.connect(engine.cfg.db).execute("SELECT status, error FROM requests").fetchall()
        self.assertEqual(rows, [(502, "upstream error in stream: The server had an error")] * 2)

    async def test_error_in_a_200_answer_is_logged_as_an_error(self):
        # some compatible servers and gateways answer an error with status 200 and {"error": {...}}; it was logged
        # as an ok answer that used the request's length in input tokens
        async def fail(request):
            return web.json_response({"error": {"message": "No endpoints found", "code": 404}})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", fail)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        for stream in (False, True):
            r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                                  json={**BODY, "stream": stream})
            self.assertEqual(r.status, 200)                   # passed on as the provider sent it
            self.assertIn("No endpoints found", await r.text())
        engine = client.server.app[ENGINE]
        engine.store.flush()
        rows = sqlite3.connect(engine.cfg.db).execute("SELECT status, input, output, error FROM requests").fetchall()
        self.assertEqual(rows, [(502, 0, 0, "upstream error in a 200 answer: No endpoints found")] * 2)

    async def test_answer_with_usage_or_empty_error_keeps_its_usage(self):
        # an empty "error" on a normal answer, or a failed answer that reports what it used, isn't only an error:
        # both were logged as a 502 with nothing counted
        answers = iter([{"error": "", "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                                                   "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
                        {"error": {"message": "boom"}, "usage": {"prompt_tokens": 500, "completion_tokens": 200}}])

        async def answer(request):
            return web.json_response(next(answers))
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", answer)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        for _ in range(2):
            r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                                  json=BODY)
            self.assertEqual(r.status, 200)
        engine = client.server.app[ENGINE]
        engine.store.flush()
        rows = sqlite3.connect(engine.cfg.db).execute("SELECT status, input, output FROM requests").fetchall()
        self.assertEqual(rows, [(200, 7, 3), (200, 500, 200)])

    async def test_agent_still_waiting_on_a_reused_connection_is_not_taken_for_gone(self):
        """Hermes's start-up order on one keep-alive connection (a 404 probe, two model lists, then a chat the
        provider takes several watch periods to answer): the waiting agent gets its answer. Crew, Oct 16–17: 21
        of these chats were logged 499 at ~1.0 s once the agent watch shipped; Hermes closes them itself."""
        async def h(request):
            await request.read()
            if request.path.endswith("/chat/completions"):
                await asyncio.sleep(proxy_mod.AGENT_WATCH_S * 3.5)
                return web.json_response({"id": "x", "object": "chat.completion", "model": "gpt-5",
                                          "choices": [{"index": 0, "finish_reason": "stop",
                                                       "message": {"role": "assistant", "content": "ok"}}],
                                          "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})
            if request.path.endswith("/models"):
                return web.json_response({"object": "list", "data": [{"id": "gpt-5"}]})
            return web.json_response({"error": {"message": "not found"}}, status=404)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", h)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        with mock.patch.object(proxy_mod, "AGENT_WATCH_S", 0.2):
            client = await self.proxy(f"http://127.0.0.1:{up.port}")
            base = f"http://127.0.0.1:{client.port}/t/initech/team/a"
            headers = {"Authorization": f"Bearer {KEY}"}
            statuses = []
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1)) as s:
                for path in ("/api/show", "/v1/models", "/v1/models"):
                    async with s.get(base + path, headers=headers) as r:
                        await r.read()
                        statuses.append(r.status)
                async with s.post(base + "/v1/chat/completions", json=BODY, headers=headers) as r:
                    statuses.append(r.status)
                    self.assertEqual((await r.json())["choices"][0]["message"]["content"], "ok")
        self.assertEqual(statuses, [404, 200, 200, 200])
        engine = client.server.app[ENGINE]
        sql = "SELECT status FROM requests WHERE status != 200"
        self.assertTrue(await async_until(lambda: len(logged_rows(engine, "SELECT 1 FROM requests")) == 4))
        self.assertEqual(logged_rows(engine, sql), [(404,)])

    def test_credentials_in_the_url_are_refused_without_echoing_them(self):
        cfg = config.Config(upstreams={"openai": "http://user:s3cret@127.0.0.1:1"})
        with self.assertRaises(ValueError) as e:
            cfg.check()
        self.assertNotIn("s3cret", str(e.exception))
        with self.assertRaises(RegistryError) as e:
            check_base_url("https://user:s3cret@api.example.com")
        self.assertNotIn("s3cret", str(e.exception))
        check_base_url("http://127.0.0.1:11434/v1")


class UpstreamErrorProductionServerTest(UpstreamErrorTest):
    server = ProductionServer

    async def test_hang_up_before_the_answer_starts(self):
        """Without handler cancellation a hang-up is seen at the next check of the agent's connection
        (proxy.AGENT_WATCH_S); an answer that comes before that is logged as answered (the provider did the work):
        a 200 with the provider's usage, never a provider error."""
        async def slow(request):
            await asyncio.sleep(0.6)
            return web.json_response({"id": "m", "type": "message", "role": "assistant", "content": [],
                                      "stop_reason": "end_turn", "usage": {"input_tokens": 7, "output_tokens": 1}})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        client = await self.proxy(f"http://127.0.0.1:{up.port}")
        self.enterContext(mock.patch.object(proxy_mod, "AGENT_WATCH_S", 30.0))   # the answer comes first, even on a slow CI machine
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(client.post(
                "/t/initech/team/a/v1/messages", headers={"x-api-key": KEY},
                json={"model": "claude-haiku-4-5", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}), 0.2)
        engine = client.server.app[ENGINE]
        sql = "SELECT status, input, output, error FROM requests"
        self.assertTrue(await async_until(lambda: logged_rows(engine, sql)))
        rows = logged_rows(engine, sql)
        self.assertEqual(rows, [(200, 7, 1, None)])


if __name__ == "__main__":
    unittest.main()
