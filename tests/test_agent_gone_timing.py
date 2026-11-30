# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""F1 (real-key Codex CLI test, Nov 9): Codex hangs up as soon as the answer's last event arrives. The provider's wait
was already counted when the stream ended, and the hang-up during the stream's end was counted again, so Warden's
own time (overhead_ms, gw/harm.py) came out negative: 42 of 49 real requests, about minus the whole answer time."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient

from gw import config
from gw.proxy import ENGINE, make_app as proxy_app
from tests.test_upstream_errors import ProductionServer

AUTH = {"Authorization": "Bearer fake-gone-123"}
WAIT_S = 0.4      # the provider's thinking time before its answer


def sse(obj) -> bytes:
    return b"event: " + obj["type"].encode() + b"\ndata: " + json.dumps(obj).encode() + b"\n\n"


EVENTS = [
    {"type": "response.created", "response": {"id": "r1", "model": "gpt-5", "status": "in_progress", "output": []}},
    {"type": "response.output_text.delta", "item_id": "m1", "output_index": 0, "content_index": 0, "delta": "hi"},
    {"type": "response.completed", "response": {
        "id": "r1", "model": "gpt-5", "status": "completed",
        "output": [{"type": "message", "id": "m1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "hi"}]}],
        "usage": {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105,
                  "input_tokens_details": {"cached_tokens": 0}}}}]


class AgentGoneTimingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def answer(request):
            await asyncio.sleep(WAIT_S)
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            await r.write(b"".join(sse(e) for e in EVENTS))
            await r.write_eof()
            return r
        app = web.Application()
        app.router.add_post("/v1/responses", answer)
        up = ProductionServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        base = f"http://127.0.0.1:{up.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": base, "anthropic": base})
        self.client = TestClient(ProductionServer(proxy_app(self.cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        self.client.server.app[ENGINE].store.flush()
        return sqlite3.connect(self.cfg.db).execute(
            "SELECT status, input, output, overhead_ms, total_ms, error FROM requests").fetchall()

    async def test_hang_up_at_the_streams_end_counts_the_wait_once(self):
        real = web.StreamResponse.write_eof

        async def gone(self_, *a, **kw):    # the agent closed its connection after the last event (Warden's
            if self_._req is not None and self_._req.path.startswith("/t/"):   # answer only, not the provider's)
                raise ConnectionResetError("agent hung up")
            return await real(self_, *a, **kw)
        with mock.patch.object(web.StreamResponse, "write_eof", gone):
            r = await self.client.post("/t/initech/team/codex/v1/responses", headers=AUTH, json={
                "model": "gpt-5", "stream": True, "input": "hi"})
            try:
                await r.read()
            except Exception:
                pass
        [(status, inp, out, overhead, total, error)] = self.rows()
        self.assertEqual((status, inp, out, error), (200, 100, 5, "agent closed the connection"))
        self.assertGreaterEqual(total, WAIT_S * 1000)
        # Warden's own time is what's left after the provider's wait: never negative, and far below the wait
        # (before the fix: about -400 ms, the wait counted twice)
        self.assertGreaterEqual(overhead, 0)
        self.assertLess(overhead, WAIT_S * 1000 / 2)


if __name__ == "__main__":
    unittest.main()
