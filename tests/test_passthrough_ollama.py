# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Calls to Ollama's own API (POST /api/chat, /api/generate) go through the pass-through path. Before, they were
logged with 0 tokens: the answer is one JSON object without a "usage" field, or (Ollama's default) a stream of
application/x-ndjson lines, neither of which was read, so token limits never applied to an agent using that API.
The counts are in prompt_eval_count (input) and eval_count (output) of the answer, or of the stream's last line
("done": true). The stub below sends what a local Ollama sends (checked against 0.x: Content-Type
application/x-ndjson, one object per line)."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, make_app as proxy_app
from tests.waits import async_until

AUTH = {"Authorization": "Bearer fake-ollama-123"}
MODEL = "qwen3:8b"
LINES = [{"model": MODEL, "created_at": "2026-10-12T23:37:15Z", "response": t, "done": False}
         for t in ("Hello", "!", " How")]
DONE = {"model": MODEL, "created_at": "2026-10-12T23:37:16Z", "response": "", "done": True, "done_reason": "length",
        "context": list(range(2000)), "total_duration": 7969963767, "prompt_eval_count": 17, "eval_count": 3}
NDJSON = b"".join(json.dumps(o).encode() + b"\n" for o in LINES + [DONE])


class OllamaPassthroughTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def generate(r):
            body = await r.json()
            if body.get("stream") is False:
                return web.json_response({**DONE, "response": "Hello! How"})
            sr = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await sr.prepare(r)
            for line in NDJSON.split(b"\n")[:-1]:
                await sr.write(line + b"\n")
                await asyncio.sleep(0.01)
            return sr

        async def split(r):
            # the same stream cut into pieces that end mid-line (even mid-number in the last line)
            sr = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await sr.prepare(r)
            for i in range(0, len(NDJSON), 7):
                await sr.write(NDJSON[i:i + 7])
                await asyncio.sleep(0)
            return sr

        async def cut(r):
            # the model server stops (crash, restart) before the last line: no counts were reported
            sr = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await sr.prepare(r)
            for o in LINES:
                await sr.write(json.dumps(o).encode() + b"\n")
            await asyncio.sleep(0.05)
            r.transport.close()
            return sr

        async def missing(_r):
            # an error status, even one carrying counts, is not counted
            return web.Response(status=404, content_type="application/x-ndjson",
                                body=json.dumps({**DONE, "error": "model 'x' not found"}).encode() + b"\n")
        app = web.Application()
        app.router.add_post("/api/generate", generate)
        app.router.add_post("/api/chat", generate)
        app.router.add_post("/api/split", split)
        app.router.add_post("/api/cut", cut)
        app.router.add_post("/api/missing", missing)

        async def no_last_newline(r):
            await r.read()
            sr = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await sr.prepare(r)
            await sr.write(NDJSON[:-1])   # the last line (with the counts) not ended by a newline
            await sr.write_eof()
            return sr
        app.router.add_post("/api/nonl", no_last_newline)

        async def embed(r):
            await r.read()
            return web.json_response({"model": MODEL, "embeddings": [[0.1, 0.2]], "total_duration": 1,
                                      "load_duration": 1, "prompt_eval_count": 9})
        app.router.add_post("/api/embed", embed)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = up
        await self.start()

    async def start(self, agents=None):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": f"http://127.0.0.1:{self.up.port}"}, agents=agents or {})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(engine.cfg.db).execute(
            "SELECT model, status, input, output, rules FROM requests ORDER BY id").fetchall()

    async def post(self, path, body):
        r = await self.client.post("/t/initech/team/local" + path, json=body, headers=AUTH)
        return r.status, await r.read()

    async def test_answer_counted(self):
        status, data = await self.post("/api/chat", {"model": "other-name", "messages": [], "stream": False})
        self.assertEqual((status, json.loads(data)["response"]), (200, "Hello! How"))   # passed on unchanged
        (m, s, i, o, rules), = self.rows()
        self.assertEqual((m, s, i, o), (MODEL, 200, 17, 3))   # the model the answer names
        self.assertNotIn("usage_estimated", rules)

    async def test_stream_counted(self):
        for path in ("/api/generate", "/api/chat"):
            status, data = await self.post(path, {"model": MODEL, "prompt": "hi"})   # streamed by default
            self.assertEqual((status, data), (200, NDJSON))   # every byte passed on unchanged
        self.assertEqual([r[:4] for r in self.rows()], [(MODEL, 200, 17, 3)] * 2)

    async def test_stream_split_mid_line_counted(self):
        status, data = await self.post("/api/split", {"model": MODEL, "prompt": "hi"})
        self.assertEqual((status, data), (200, NDJSON))
        self.assertEqual([r[:4] for r in self.rows()], [(MODEL, 200, 17, 3)])

    async def test_embed_counted(self):
        status, _ = await self.post("/api/embed", {"model": MODEL, "input": "hi"})
        self.assertEqual(status, 200)
        self.assertEqual([r[:4] for r in self.rows()], [(MODEL, 200, 9, 0)])

    async def test_last_line_without_newline_counted(self):
        status, data = await self.post("/api/nonl", {"model": MODEL, "prompt": "hi"})
        self.assertEqual((status, data), (200, NDJSON[:-1]))
        self.assertEqual([r[:4] for r in self.rows()], [(MODEL, 200, 17, 3)])

    async def test_cut_stream_counts_nothing_more(self):
        await self.post("/api/generate", {"model": MODEL, "prompt": "hi"})
        try:
            await self.post("/api/cut", {"model": MODEL, "prompt": "hi"})
        except Exception:     # the agent's connection is dropped, as the model server's was
            pass
        self.assertTrue(await async_until(lambda: len(self.rows()) >= 2))
        rows = self.rows()
        self.assertEqual(rows[0][:4], (MODEL, 200, 17, 3))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][2:4], (0, 0))   # no counts were reported for the cut one

    async def test_error_not_counted(self):
        status, _ = await self.post("/api/missing", {"model": "x", "prompt": "hi"})
        self.assertEqual(status, 404)
        await self.post("/api/generate", {"model": MODEL, "prompt": "hi", "stream": False})
        self.assertEqual([r[1:4] for r in self.rows()], [(404, 0, 0), (200, 17, 3)])

    async def test_warden_refusal_in_ollama_shape(self):
        """Gorilla Warden's own refusal of an /api/ call is {"error": "message"}, the shape Ollama's clients read
        (it was the OpenAI one, {"error": {"message": ...}}), its headers kept; the provider's errors unchanged."""
        await self.start({"initech/local": config.AgentCfg(allowed_models=["llama3"])})
        r = await self.client.post("/t/initech/team/local/api/chat", json={"model": MODEL, "messages": []}, headers=AUTH)
        self.assertEqual((r.status, r.headers.get("x-should-retry")), (403, "false"))
        self.assertIn('is not allowed for "local" (owner "initech")', (await r.json())["error"])
        status, data = await self.post("/api/missing", {"model": "llama3", "prompt": "hi"})
        self.assertEqual((status, json.loads(data)["error"]), (404, "model 'x' not found"))


if __name__ == "__main__":
    unittest.main()
