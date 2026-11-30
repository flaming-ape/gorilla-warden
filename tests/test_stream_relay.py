# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The streaming relay under bad conditions (review, 2026-10-05): an agent that stops reading, an upstream that
never ends an event or ends the stream without a blank line, and non-JSON answers."""
import asyncio
import json
import os
import random
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient

from gw import config, formats
from gw import proxy as proxy_mod
from gw.proxy import ENGINE, make_app as proxy_app
from tests.test_upstream_errors import ProductionServer

KEY = "fake-relay-123"
BODY = {"model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]}


def chunk(text):
    return ("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "model": "gpt-5",
                                   "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
            + "\n\n").encode()


class ParserTest(unittest.TestCase):
    def test_same_events_however_the_stream_is_split(self):
        stream = b"".join([b": ping\n\n", chunk("a"), b"event: x\r\ndata: 1\r\n\r\n", chunk("b" * 5000),
                           b"data: [DONE]\n\n"])
        whole = formats.SSEParser().feed(stream)
        rnd = random.Random(7)
        for _ in range(50):
            p, got, i = formats.SSEParser(), [], 0
            while i < len(stream):
                n = rnd.randint(1, 300)
                got += p.feed(stream[i:i + n])
                i += n
            self.assertEqual(got, whole)

    def test_crlf_then_lf_split_byte_by_byte(self):
        """A line ended CRLF, then a blank line ended LF (mixed line ends are valid SSE). Before, with the CR, the LF
        and the blank line's LF in separate chunks, the second LF was taken for the CR's and dropped: the event
        never ended, and merged with the next one (data "1\\n2", which nothing can read)."""
        stream = b"data: 1\r\n\ndata: 2\n\n"
        p = formats.SSEParser()
        got = [d for i in range(len(stream)) for _, d in p.feed(stream[i:i + 1])]
        self.assertEqual(got, ["1", "2"])

    def test_long_event_is_linear(self):
        """Before, each feed copied and rescanned the whole buffer: 64 MB without a blank line took 25 s."""
        p, piece = formats.SSEParser(), b"x" * 65536
        t = time.perf_counter()
        p.feed(b"data: ")
        for _ in range(256):   # 16 MB
            self.assertEqual(p.feed(piece), [])
        self.assertEqual(len(p.feed(b"\n\n")), 1)
        self.assertLess(time.perf_counter() - t, 1.0)

    def test_event_without_end_is_capped(self):
        p = formats.SSEParser()
        with mock.patch.object(formats.SSEParser, "MAX_EVENT", 1000), self.assertRaises(formats.SSEOverflow):
            for _ in range(20):
                p.feed(b"x" * 100)

    def test_flush_returns_an_unended_last_event(self):
        p = formats.SSEParser()
        self.assertEqual(p.feed(chunk("a") + b"data: [DONE]\n"), [(chunk("a"), chunk("a")[6:-2].decode())])
        self.assertEqual(p.flush(), (b"data: [DONE]\n\n", "[DONE]"))
        self.assertIsNone(p.flush())


class RelayTest(unittest.IsolatedAsyncioTestCase):
    async def proxy(self, handler):
        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        up = ProductionServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base})
        self.client = TestClient(ProductionServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(engine.cfg.db).execute("SELECT status, error FROM requests").fetchall()

    async def test_last_event_without_blank_line_reaches_the_agent(self):
        async def h(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(chunk("hello"))
            await r.write(b"data: [DONE]\n")   # the provider closes without the blank line
            await r.write_eof()
            return r
        await self.proxy(h)
        r = await self.client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                   headers={"Authorization": f"Bearer {KEY}"})
        text = await r.text()
        self.assertTrue(text.rstrip().endswith("data: [DONE]"), text[-80:])

    async def test_events_read_together_go_out_in_one_write(self):
        """A burst (the provider's events arriving faster than they're relayed) went out one write per event: 600
        events at once added 4.2 ms to the agent's wait (harness.stream_speed, Oct 15). The events of one read now go
        out in one write; the agent gets the same bytes."""
        stream = b"".join(chunk(f"w{i} ") for i in range(200)) + b"data: [DONE]\n\n"

        async def h(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(stream)   # all at once
            await r.write_eof()
            return r
        await self.proxy(h)
        with mock.patch.object(proxy_mod, "_to_agent", wraps=proxy_mod._to_agent) as to_agent:
            r = await self.client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                       headers={"Authorization": f"Bearer {KEY}"})
            self.assertEqual(await r.read(), stream)
        self.assertLess(to_agent.call_count, 50)   # 202 before: the start, one per event, the end

    async def test_non_json_answer_keeps_its_label(self):
        async def h(request):
            return web.Response(status=502, text="<html>Bad gateway</html>", content_type="text/html")
        await self.proxy(h)
        r = await self.client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                                   headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual((r.status, r.content_type), (502, "text/html"))

    async def test_agent_that_stops_reading_is_let_go(self):
        """Before, a write to an agent that stopped reading blocked forever, holding the upstream request open
        (aiohttp pauses upstream reads, and with them the read timeout)."""
        upstream_done = asyncio.Event()

        async def h(request):
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            try:
                for _ in range(100000):
                    await r.write(chunk("x" * 1000))
            except (ConnectionError, RuntimeError):
                pass
            finally:
                upstream_done.set()
            return r
        await self.proxy(h)
        with mock.patch.object(proxy_mod, "AGENT_WRITE_TIMEOUT", 0.5):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.client.port)
            body = json.dumps(BODY).encode()
            writer.write(b"POST /t/initech/team/a/v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
                         b"Authorization: Bearer " + KEY.encode() + b"\r\nContent-Type: application/json\r\n"
                         b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()   # and never read
            await asyncio.wait_for(upstream_done.wait(), 15)
            writer.close()
        for _ in range(200):
            if self.rows():
                break
            await asyncio.sleep(0.1)
        # the stream had started, so it counts as answered (like a hang-up), with the reason logged
        self.assertEqual(self.rows()[0], (200, "agent stopped reading for 0.5 s"))


if __name__ == "__main__":
    unittest.main()
