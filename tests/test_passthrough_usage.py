# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Pass-through calls that the provider bills (embeddings, legacy completions) are counted from the usage in their
answer; free ones (token counting, model lists) are not. The agent gets every answer unchanged."""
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

AUTH = {"Authorization": "Bearer fake-pass-123"}
EMBED = {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
         "model": "text-embedding-3-small", "usage": {"prompt_tokens": 8, "total_tokens": 8}}
COMPLETION = {"object": "text_completion", "choices": [{"text": "hi", "index": 0, "finish_reason": "stop"}],
              "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}   # no model in the answer


class PassthroughUsageTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        def answer(body):
            async def h(_r):
                return web.json_response(body)
            return h
        app = web.Application()
        app.router.add_post("/v1/embeddings", answer(EMBED))
        app.router.add_post("/v1/completions", answer(COMPLETION))
        app.router.add_post("/v1/messages/count_tokens", answer({"input_tokens": 12}))
        app.router.add_get("/v1/models", answer({"data": [{"id": "gpt-5"}]}))
        app.router.add_post("/v1/big", answer({"pad": "x" * 64, "usage": {"prompt_tokens": 9}}))

        async def big_embeddings(r):
            # the auditor's stand-in (a/upstream.py): 300 vectors of 1536 numbers,
            # 6.47 MB, usage at the end
            body = await r.json()
            n = body["n_vectors"]
            out = {"object": "list", "data": [{"object": "embedding", "index": i, "embedding": [0.0123456789] * 1536}
                                              for i in range(n)],
                   "model": body["model"], "usage": {"prompt_tokens": 1000 * n, "total_tokens": 1000 * n}}
            return web.Response(body=json.dumps(out).encode(), content_type="application/json")
        app.router.add_post("/v1/embeddings_big", big_embeddings)

        async def big_ollama(r):
            # Ollama's /api/embed: the model first, the counts last
            out = {"model": "all-minilm", "embeddings": [[0.0123456789] * 1536] * 300, "total_duration": 5,
                   "load_duration": 1, "prompt_eval_count": 4321}
            return web.Response(body=json.dumps(out).encode(), content_type="application/json")
        app.router.add_post("/api/embed", big_ollama)
        # a stored Chat Completions answer (store: true): retrieving or updating it is free
        stored = {"id": "chatcmpl-1", "object": "chat.completion", "model": "gpt-5-mini",
                  "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 5000, "completion_tokens": 900, "total_tokens": 5900}}
        app.router.add_get("/v1/chat/completions/chatcmpl-1", answer(stored))
        app.router.add_post("/v1/chat/completions/chatcmpl-1", answer(stored))

        async def stream(r):
            body = await r.json()
            sr = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await sr.prepare(r)
            for t in ("hello ", "world " * 50):
                await sr.write(b"data: " + json.dumps({"object": "text_completion", "model": body["model"],
                                                       "choices": [{"text": t, "index": 0}]}).encode() + b"\n\n")
            if (body.get("stream_options") or {}).get("include_usage"):
                await sr.write(b"data: " + json.dumps({"choices": [], "usage": {
                    "prompt_tokens": 50, "completion_tokens": 400, "total_tokens": 450}}).encode() + b"\n\n")
            await sr.write(b"data: [DONE]\n\n")
            return sr
        app.router.add_post("/v1/completions_stream", stream)

        async def resume(r):
            # GET /v1/responses/{id}?stream=true: a background answer's events replayed (OpenAI API reference,
            # "Retrieve a model response": stream, starting_after), ending with response.completed and its usage
            sr = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await sr.prepare(r)
            done = {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-5-mini",
                    "output": [], "usage": {"input_tokens": 4000, "output_tokens": 700, "total_tokens": 4700}}
            await sr.write(b"event: response.output_text.delta\ndata: " + json.dumps(
                {"type": "response.output_text.delta", "output_index": 0, "delta": "word " * 400,
                 "sequence_number": 8}).encode() + b"\n\n")
            await sr.write(b"event: response.completed\ndata: " + json.dumps(
                {"type": "response.completed", "response": done, "sequence_number": 9}).encode() + b"\n\n")
            return sr
        app.router.add_get("/v1/responses/resp_1", resume)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"
        await self.start()

    async def start(self, agents=None):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": self.up, "anthropic": self.up}, agents=agents or {})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(engine.cfg.db).execute(
            "SELECT model, status, input, output, priced, rules FROM requests ORDER BY id").fetchall()

    async def test_billed_calls_counted(self):
        r = await self.client.post("/t/initech/team/rag/v1/embeddings", json={"model": "text-embedding-3-small", "input": "hi"},
                                   headers=AUTH)
        self.assertEqual(await r.json(), EMBED)
        r = await self.client.post("/t/initech/team/rag/v1/completions", json={"model": "gpt-5-mini", "prompt": "hi"},
                                   headers=AUTH)
        self.assertEqual(await r.json(), COMPLETION)
        (m1, s1, i1, o1, p1, r1), (m2, s2, i2, o2, p2, r2) = self.rows()
        self.assertEqual((m1, s1, i1, o1, p1), ("text-embedding-3-small", 200, 8, 0, 1))   # priced since Nov 2 ($0.02 / 1M input)
        self.assertEqual((m2, s2, i2, o2, p2), ("gpt-5-mini", 200, 5, 2, 1))   # model taken from the request
        self.assertEqual((r1, r2), ("passthrough:POST /v1/embeddings", "passthrough:POST /v1/completions"))
        self.assertEqual(self.client.server.app[ENGINE].learn, {})   # chat estimates don't learn from them

    async def test_free_calls_not_counted(self):
        await self.client.post("/t/initech/team/rag/v1/messages/count_tokens", json={"model": "m", "messages": []},
                               headers={"x-api-key": "fake-pass-123", "anthropic-version": "2023-06-01"})
        await self.client.get("/t/initech/team/rag/v1/models", headers=AUTH)
        self.assertEqual([r[:4] for r in self.rows()], [("-", 200, 0, 0)] * 2)

    async def test_stored_answer_not_counted_again(self):
        """Before, reading back (GET) or updating the metadata of (POST) a stored chat completion counted the usage
        in it as new spend: the tokens were billed once, when the answer was made, and logged then."""
        r = await self.client.get("/t/initech/team/rag/v1/chat/completions/chatcmpl-1", headers=AUTH)
        self.assertEqual((await r.json())["usage"]["prompt_tokens"], 5000)    # passed on unchanged
        await self.client.post("/t/initech/team/rag/v1/chat/completions/chatcmpl-1", json={"metadata": {"k": "v"}},
                               headers=AUTH)
        self.assertEqual([r[:4] for r in self.rows()], [("-", 200, 0, 0)] * 2)

    async def test_stored_answer_streamed_again_not_counted(self):
        """Before, resuming a background Responses answer as a stream (GET /v1/responses/{id}?stream=true) counted
        the usage in its replayed response.completed as new spend, once per resume: billed once, when it was made."""
        r = await self.client.get("/t/initech/team/rag/v1/responses/resp_1?stream=true", headers=AUTH)
        self.assertIn(b"response.completed", await r.read())   # passed on unchanged
        self.assertEqual([r[:4] for r in self.rows()], [("-", 200, 0, 0)])

    async def test_large_answer_still_counted(self):
        """Audit F-003: an answer over PASSTHROUGH_USAGE_MAX was passed on but logged with 0 usage. Its ends
        are kept now, and the usage at the end still counts."""
        self.client.server.app[ENGINE].PASSTHROUGH_USAGE_MAX = 16
        r = await self.client.post("/t/initech/team/rag/v1/big", json={"model": "gpt-5"}, headers=AUTH)
        self.assertEqual(len((await r.json())["pad"]), 64)
        self.assertEqual(self.rows()[0][:3], ("gpt-5", 200, 9))
        self.client.server.app[ENGINE].PASSTHROUGH_ENDS = 8    # the usage cut off: nothing counted, never a failure
        await self.client.post("/t/initech/team/rag/v1/big", json={"model": "gpt-5"}, headers=AUTH)
        self.assertEqual(self.rows()[1][:3], ("-", 200, 0))

    async def test_auditors_large_embeddings_answer_counted(self):
        """The probe's 6.47 MB embeddings answer reporting 300,000 prompt tokens (logged as 0 before)."""
        r = await self.client.post("/t/initech/team/rag/v1/embeddings_big", headers=AUTH,
                                   json={"model": "text-embedding-3-small", "input": ["x"], "n_vectors": 300})
        raw = await r.read()
        self.assertGreater(len(raw), 6_400_000)
        self.assertEqual(json.loads(raw)["usage"]["prompt_tokens"], 300000)   # passed on unchanged
        self.assertEqual(self.rows()[0][:4], ("text-embedding-3-small", 200, 300000, 0))
        r = await self.client.post("/t/initech/team/rag/api/embed", json={"model": "all-minilm", "input": "x"}, headers=AUTH)
        self.assertGreater(len(await r.read()), self.client.server.app[ENGINE].PASSTHROUGH_USAGE_MAX)
        self.assertEqual(self.rows()[1][:3], ("all-minilm", 200, 4321))

    async def test_model_policy_applies(self):
        """Before, /v1/completions went through with any model, whatever the agent's allowlist said."""
        await self.start({"initech/rag": config.AgentCfg(allowed_models=["gpt-5-mini"])})
        r = await self.client.post("/t/initech/team/rag/v1/completions", json={"model": "gpt-5", "prompt": "hi"}, headers=AUTH)
        self.assertEqual(r.status, 403)
        self.assertIn("not allowed", (await r.json())["error"]["message"])
        r = await self.client.post("/t/initech/team/rag/v1/completions", json={"model": "gpt-5-mini", "prompt": "hi"},
                                   headers=AUTH)
        self.assertEqual(r.status, 200)
        r = await self.client.get("/t/initech/team/rag/v1/models", headers=AUTH)   # names no model: not checked
        self.assertEqual(r.status, 200)

    async def test_blocking_budget_applies(self):
        # one call reserves its prompt and a 1-token answer (~$0.000007 at gpt-5-mini rates) and spends ~$0.000005: a
        # budget that fits one call's reservation but not its spend plus the next one's (initech, Nov 2: stop mode
        # reserves the longest possible answer)
        await self.start({"initech/rag": config.AgentCfg(on_limit="block", max_usd_per_day=0.00001)})
        body = {"model": "gpt-5-mini", "prompt": "hi", "max_tokens": 1}
        statuses = [(await self.client.post("/t/initech/team/rag/v1/completions", json=body, headers=AUTH)).status
                    for _ in range(3)]
        self.assertEqual(statuses[0], 200)
        self.assertEqual(statuses[-1], 429)

    async def test_streamed_answer_counted(self):
        """Before, a streamed pass-through answer (legacy completions with stream: true) was logged as 0 tokens and
        $0, so an agent set to block never reached its budget that way."""
        body = {"model": "gpt-5-mini", "prompt": "hi", "stream": True, "stream_options": {"include_usage": True}}
        r = await self.client.post("/t/initech/team/rag/v1/completions_stream", json=body, headers=AUTH)
        self.assertIn(b"[DONE]", await r.read())   # passed on unchanged
        r = await self.client.post("/t/initech/team/rag/v1/completions_stream", json={**body, "stream_options": None},
                                   headers=AUTH)
        await r.read()
        (m1, s1, i1, o1, p1, r1), (m2, s2, i2, o2, p2, r2) = self.rows()
        self.assertEqual((m1, s1, i1, o1, p1), ("gpt-5-mini", 200, 50, 400, 1))   # the provider's figures
        self.assertEqual((m2, s2), ("gpt-5-mini", 200))
        self.assertGreater(i2, 0)
        self.assertGreater(o2, 50)        # estimated from the streamed text
        self.assertIn("usage_estimated", r2)

    async def test_streamed_answers_reach_blocking_budget(self):
        await self.start({"initech/rag": config.AgentCfg(on_limit="block", max_tokens_per_day=1000)})
        # each call reserves its prompt and 100 output tokens and logs 450 tokens: the third no longer fits (it used
        # to go through and pass the limit)
        body = {"model": "gpt-5-mini", "prompt": "hi", "stream": True, "stream_options": {"include_usage": True},
                "max_tokens": 100}
        statuses = []
        for i in range(4):
            r = await self.client.post("/t/initech/team/rag/v1/completions_stream", json=body, headers=AUTH)
            await r.read()
            statuses.append(r.status)
            # a pass-through stream is logged just after its last byte: the next request is checked after that
            self.assertTrue(await async_until(lambda: len(self.rows()) >= i + 1))
        self.assertEqual(statuses, [200, 200, 429, 429])

    async def test_name_in_other_case_is_the_configured_agent(self):
        """Before, "Rag" or "INITECH" in the address was a new agent with the defaults' limits (warn), so an agent set to
        block in the config file could go on past its budget, and its spend split into another bucket."""
        await self.start({"initech/rag": config.AgentCfg(on_limit="block", max_usd_per_day=0.00001)})
        body = {"model": "gpt-5-mini", "prompt": "hi", "max_tokens": 1}
        statuses = []
        for path in ("/t/initech/team/rag/v1/completions", "/t/initech/team/Rag/v1/completions",
                     "/t/INITECH/team/rag/v1/completions", "/t/initech/team/rag%20/v1/completions"):
            r = await self.client.post(path, json=body, headers=AUTH)
            await r.read()
            self.client.server.app[ENGINE].store.flush()   # written in the background: about a request's lag otherwise
            statuses.append(r.status)
        self.assertEqual(statuses, [200, 429, 429, 429])
        self.assertEqual(self.client.server.app[ENGINE].cfg.canonical("Other", "x"), ("Other", "x"))   # kept as written

    async def test_name_with_other_whitespace_around_is_the_configured_agent(self):
        """A tab or no-break space around the name is folded away as a space is (Config.canonical strips it):
        turning it into "?" first made "rag\\t" a new agent past the configured one's block."""
        await self.start({"initech/rag": config.AgentCfg(on_limit="block", max_usd_per_day=0.00001)})
        body = {"model": "gpt-5-mini", "prompt": "hi", "max_tokens": 1}
        statuses = []
        for path in ("/t/initech/team/rag/v1/completions", "/t/initech/team/rag%09/v1/completions",
                     "/t/initech/team/rag%C2%A0/v1/completions"):
            r = await self.client.post(path, json=body, headers=AUTH)
            await r.read()
            self.client.server.app[ENGINE].store.flush()
            statuses.append(r.status)
        self.assertEqual(statuses, [200, 429, 429])

    async def test_lookalike_names_are_the_configured_agent(self):
        """Audit F-017: a zero-width character, a Cyrillic letter, fullwidth letters or a combining accent made a
        new name with a fresh allowance next to a blocked "initech/rag" (200 each, like the plain new name "rag2")."""
        await self.start({"initech/rag": config.AgentCfg(on_limit="block", max_usd_per_day=0.00001)})
        body = {"model": "gpt-5-mini", "prompt": "hi", "max_tokens": 1}
        statuses = []
        for name in ("rag", "rag%E2%80%8B", "r%D0%B0g", "%EF%BD%92%EF%BD%81%EF%BD%87", "rag%CC%81",
                     "%E2%80%AErag", "rag2"):
            r = await self.client.post(f"/t/initech/team/{name}/v1/completions", json=body, headers=AUTH)
            await r.read()
            self.client.server.app[ENGINE].store.flush()
            statuses.append(r.status)
        r = await self.client.post("/t/%EF%BD%89%EF%BD%8E%EF%BD%89%EF%BD%94%EF%BD%85%EF%BD%83%EF%BD%88/team/rag/v1/completions", json=body, headers=AUTH)
        await r.read()
        statuses.append(r.status)
        self.assertEqual(statuses, [200, 429, 429, 429, 429, 429, 200, 429])
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        con = sqlite3.connect(engine.cfg.db)
        self.addCleanup(con.close)
        agents = {row[0] for row in con.execute("SELECT agent FROM requests")}
        self.assertEqual(agents, {"rag", "rag2"})   # the invisible character is dropped, not logged as "?"

    async def test_warn_mode_header(self):
        await self.start({"initech/rag": config.AgentCfg(max_usd_per_day=0.000001)})
        body = {"model": "gpt-5-mini", "prompt": "hi"}
        for _ in range(3):
            r = await self.client.post("/t/initech/team/rag/v1/completions", json=body, headers=AUTH)
            await r.read()
            self.client.server.app[ENGINE].store.flush()   # the next request's check reads this one's spend
            self.assertEqual(r.status, 200)
        self.assertIn("limit", r.headers.get("X-GW-Warning", ""))


if __name__ == "__main__":
    unittest.main()
