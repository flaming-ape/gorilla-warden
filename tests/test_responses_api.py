# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""OpenAI Responses API (/v1/responses, Codex CLI): metered, limited and loop-stopped like Chat Completions,
against a local stub (the frozen fake provider has no Responses mode)."""
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.proxy import ENGINE, make_app as proxy_app

KEY = "fake-responses-123"
AUTH = {"Authorization": f"Bearer {KEY}"}
ANSWER = {"id": "resp_1", "object": "response", "model": "gpt-5", "status": "completed",
          "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}],
          "usage": {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 50}}
# /v1/responses/compact (shape from OpenAI's API reference): no status, user messages + one encrypted item
COMPACTED = {"id": "cmp_1", "object": "response.compaction", "created_at": 1791000000, "output": [
    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix the tests"}]},
    {"type": "compaction", "encrypted_content": "zzz"}],
    "usage": {"input_tokens": 9000, "input_tokens_details": {"cached_tokens": 8000}, "output_tokens": 400,
              "output_tokens_details": {"reasoning_tokens": 64}, "total_tokens": 9400}}


def events(*evs) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in evs)


STREAM = events({"type": "response.created", "response": dict(ANSWER, status="in_progress", output=[], usage=None)},
                {"type": "response.output_text.delta", "delta": "hi"},
                {"type": "response.completed", "response": ANSWER})


def loop_body(n: int) -> dict:
    """An agent that keeps running the same shell command and getting the same output."""
    items = [{"role": "user", "content": [{"type": "input_text", "text": "is the service up?"}]}]
    for i in range(n):
        items += [{"type": "function_call", "call_id": f"c{i}", "name": "shell", "arguments": '{"cmd":"curl x"}'},
                  {"type": "function_call_output", "call_id": f"c{i}", "output": "connection refused"}]
    return {"model": "gpt-5", "instructions": "You are a coder.", "input": items,
            "tools": [{"type": "function", "name": "shell", "parameters": {}}]}


class ResponsesApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def respond(request):
            body = await request.json()
            self.seen.append((request.path, body))
            if body.get("stream"):
                r = web.StreamResponse(headers={"Content-Type": self.stream_type})
                await r.prepare(request)
                await r.write(self.stream)
                return r
            return web.json_response(COMPACTED if request.path.endswith("/compact") else ANSWER)
        self.stream, self.stream_type = STREAM, "text/event-stream"
        app = web.Application()
        app.router.add_post("/v1/responses", respond)
        app.router.add_post("/v1/responses/compact", respond)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"

    async def proxy(self, **kw):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": self.up, "anthropic": self.up}, **kw)
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def rows(self, client):
        engine = client.server.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(engine.cfg.db).execute(
            "SELECT fmt, status, input, cache_read, output, cost_usd, rules, error FROM requests ORDER BY id").fetchall()

    async def test_metered_plain_and_streamed(self):
        client = await self.proxy()
        body = {"model": "gpt-5", "input": "say hi"}
        r = await client.post("/t/initech/team/codex/v1/responses", json=body, headers=AUTH)
        self.assertEqual((r.status, (await r.json())["id"]), (200, "resp_1"))
        r = await client.post("/t/initech/team/codex/v1/responses", json={**body, "stream": True}, headers=AUTH)
        self.assertEqual(await r.read(), STREAM)   # the agent gets the provider's events unchanged
        self.assertEqual([p for p, _ in self.seen], ["/v1/responses"] * 2)
        self.assertNotIn("stream_options", self.seen[1][1])
        for fmt, status, inp, cached, out, usd, rules, error in self.rows(client):
            self.assertEqual((fmt, status, inp, cached, out), ("openai-responses", 200, 200, 1000, 50))
            self.assertGreater(usd, 0)
            self.assertNotIn("passthrough", rules or "")

    async def test_mislabelled_stream(self):
        """Ollama 0.35 sends /v1/responses event streams as application/x-ndjson. Before, the proxy took it for
        one JSON answer: the agent got nothing until the end, and the request was logged with 0 tokens."""
        self.stream_type = "application/x-ndjson"
        client = await self.proxy()
        r = await client.post("/t/initech/team/codex/v1/responses", json={"model": "gpt-5", "input": "x", "stream": True},
                              headers=AUTH)
        self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(await r.read(), STREAM)
        (_, status, inp, cached, out, _, _, error), = self.rows(client)
        self.assertEqual((status, inp, cached, out, error), (200, 200, 1000, 50, None))

    async def test_mislabelled_stream_other_first_lines(self):
        """A mislabelled stream may open with any field the SSE spec defines, or a byte order mark. Before, only
        `event:`, `data:` and comments were recognised: one opening with `id:`/`retry:` or a BOM was read whole at the
        end and logged as an unparseable answer with 0 tokens (the framing fuzz, Oct 16)."""
        self.stream_type = "application/x-ndjson"
        client = await self.proxy()
        for head in (b"id: 1\n", b"retry: 3000\r\n", b"\xef\xbb\xbf", b"\xef\xbb\xbfid: 7\n"):
            self.stream = head + STREAM
            r = await client.post("/t/initech/team/codex/v1/responses",
                                  json={"model": "gpt-5", "input": head.hex(), "stream": True}, headers=AUTH)
            self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"), head)
            await r.read()
        rows = self.rows(client)
        self.assertEqual([(r[1], r[2], r[3], r[4], r[7]) for r in rows], [(200, 200, 1000, 50, None)] * 4)

    async def test_loop_stopped(self):
        client = await self.proxy(loop_detect=True)
        r = await client.post("/t/initech/team/codex/v1/responses", json=loop_body(3), headers=AUTH)
        self.assertEqual(r.status, 200)
        r = await client.post("/t/initech/team/codex/v1/responses", json=loop_body(6), headers=AUTH)
        self.assertEqual(r.status, 400)
        err = (await r.json())["error"]
        self.assertEqual(err["type"], "gorilla_warden_loop_detected")
        self.assertIn("shell", err["message"])
        # in plain words, for the agent reading it (reviewer, Oct 15)
        self.assertIn("doesn't reset on its own", err["message"])
        self.assertIn("don't retry it", err["message"])
        self.assertEqual(r.headers.get("x-should-retry"), "false")   # the same request is stopped again
        self.assertEqual(len(self.seen), 1)   # the looping request never reached the provider

    async def test_block_budget(self):
        # a request reserves its longest possible answer (audit F-001): 100 tokens at gpt-5's $10/M is $0.001,
        # so $0.0015 fits one, and once its ~$0.0009 is logged, not a second
        client = await self.proxy(agents={"initech/codex": config.AgentCfg(on_limit="block", max_usd_per_day=0.0015)})
        statuses = []
        for _ in range(3):
            r = await client.post("/t/initech/team/codex/v1/responses",
                                  json={"model": "gpt-5", "input": "x", "max_output_tokens": 100}, headers=AUTH)
            statuses.append(r.status)
        self.assertEqual(statuses[0], 200)
        self.assertIn(429, statuses[1:])

    async def test_compaction_metered(self):
        """Codex's compaction call is billed like a turn. Before, it went through the generic pass-through:
        logged under its agent with 0 tokens and $0, so budgets left it out."""
        client = await self.proxy()
        r = await client.post("/t/initech/team/codex/v1/responses/compact",
                              json={"model": "gpt-5", "input": loop_body(1)["input"]}, headers=AUTH)
        self.assertEqual((r.status, await r.json()), (200, COMPACTED))   # the agent gets the answer unchanged
        self.assertEqual(self.seen[0][0], "/v1/responses/compact")
        (fmt, status, inp, cached, out, usd, rules, error), = self.rows(client)
        self.assertEqual((fmt, status, inp, cached, out, error), ("openai-responses-compact", 200, 1000, 8000, 400, None))
        self.assertGreater(usd, 0)
        self.assertNotIn("passthrough", rules or "")

    async def test_compaction_counts_toward_budget(self):
        # neither call sets a longest answer, so each reserves 32,768 tokens at gpt-5's $10/M, ~$0.328 (audit
        # F-001): $0.33 fits one such call, and a second only if the compaction's ~$0.006 weren't counted
        client = await self.proxy(agents={"initech/codex": config.AgentCfg(on_limit="block", max_usd_per_day=0.33)})
        r = await client.post("/t/initech/team/codex/v1/responses/compact", json={"model": "gpt-5", "input": "x"}, headers=AUTH)
        self.assertEqual(r.status, 200)
        r = await client.post("/t/initech/team/codex/v1/responses", json={"model": "gpt-5", "input": "x"}, headers=AUTH)
        self.assertEqual(r.status, 429)   # the compaction's cost left too little of the day's budget

    async def test_websocket_refused_with_426(self):
        """Codex CLI with its built-in openai provider tries a WebSocket first. It was passed to the provider as a
        plain GET; a 400 answer to that made Codex give up. 426 makes it switch to HTTPS at once (measured)."""
        client = await self.proxy()
        r = await client.get("/t/initech/team/codex/v1/responses",
                             headers={**AUTH, "Connection": "Upgrade", "Upgrade": "websocket",
                                      "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="})  # gitleaks:allow (RFC 6455 sample nonce)
        self.assertEqual(r.status, 426)
        self.assertIn("WebSocket", (await r.json())["error"]["message"])
        self.assertEqual(self.seen, [])   # never reached the provider
        (fmt, status, *_, rules, error), = self.rows(client)
        self.assertEqual((status, rules), (426, "websocket_refused:/v1/responses"))

    async def test_no_cache_or_trim(self):
        """Stored responses have server-side ids: replaying one would hand two requests the same id."""
        client = await self.proxy(exact_cache=True)
        body = {"model": "gpt-5", "input": "same question", "temperature": 0}
        for _ in range(2):
            r = await client.post("/t/initech/team/codex/v1/responses", json=body, headers=AUTH)
            self.assertEqual(r.status, 200)
        self.assertEqual(len(self.seen), 2)
        self.assertFalse(any("cache_hit" in (row[6] or "") for row in self.rows(client)))

    async def test_failed_stream_logged_not_ok(self):
        self.stream = events({"type": "response.created", "response": {"id": "r", "status": "in_progress"}},
                             {"type": "response.failed", "response": {"id": "r", "status": "failed",
                                                                      "error": {"code": "server_error",
                                                                                "message": "The server had an error"}}})
        client = await self.proxy()
        r = await client.post("/t/initech/team/codex/v1/responses", json={"model": "gpt-5", "input": "x", "stream": True},
                              headers=AUTH)
        await r.read()
        (_, status, *_, error), = self.rows(client)
        self.assertEqual(status, 502)
        self.assertIn("The server had an error", error)

    async def test_different_screenshots_are_not_a_loop(self):
        """Before, image-only tool outputs became "" in the loop stop's view: six different screenshots were
        stopped as a loop."""
        client = await self.proxy(loop_detect=True)
        items = [{"role": "user", "content": [{"type": "input_text", "text": "watch the build"}]}]
        for i in range(8):
            items += [{"type": "function_call", "call_id": f"s{i}", "name": "screenshot", "arguments": "{}"},
                      {"type": "function_call_output", "call_id": f"s{i}",
                       "output": [{"type": "input_image", "image_url": f"data:image/png;base64,AAA{i}"}]}]
        r = await client.post("/t/initech/team/codex/v1/responses", json={"model": "gpt-5", "input": items}, headers=AUTH)
        self.assertEqual(r.status, 200)

    async def test_local_shell_and_computer_loops_are_seen(self):
        """Before, local_shell_call and computer_call items were invisible to the loop stop."""
        client = await self.proxy(loop_detect=True)
        for call, out in (("local_shell_call", "connection refused"),
                          ("computer_call", {"type": "computer_screenshot", "image_url": "data:image/png;base64,SAME"})):
            items = [{"role": "user", "content": [{"type": "input_text", "text": "is it up?"}]}]
            for i in range(8):
                items += [{"type": call, "call_id": f"c{i}", "action": {"type": "exec", "command": ["curl", "x"]}},
                          {"type": call + "_output", "call_id": f"c{i}", "output": out}]
            r = await client.post("/t/initech/team/codex/v1/responses", json={"model": "gpt-5", "input": items},
                                  headers=AUTH)
            self.assertEqual(r.status, 400, call)
            self.assertEqual((await r.json())["error"]["type"], "gorilla_warden_loop_detected")

    async def test_background_mode_refused_where_it_matters(self):
        """Background responses are answered "queued"; the usage only comes on a later polled GET, so they
        can't be metered. Before, they went through for any agent, unmetered."""
        client = await self.proxy(agents={"initech/strict": config.AgentCfg(on_limit="block", max_usd_per_day=5)})
        body = {"model": "gpt-5", "input": "long job", "background": True}
        r = await client.post("/t/initech/team/strict/v1/responses", json=body, headers=AUTH)
        self.assertEqual(r.status, 403)
        r = await client.post("/t/initech/team/relaxed/v1/responses", json=body, headers=AUTH)
        self.assertEqual(r.status, 200)
        rows = self.rows(client)
        self.assertEqual(rows[0][1], 403)
        self.assertIn("background_unmetered", rows[1][6])
        self.assertEqual(len(self.seen), 1)

class ViewTest(unittest.TestCase):
    a = providers.get("openai-responses")

    def test_chat_view(self):
        v = self.a.chat_view({"instructions": "sys", "max_output_tokens": 77, "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "q"}]},
            {"type": "reasoning", "encrypted_content": "zzz"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "let me look"}]},
            {"type": "function_call", "call_id": "a", "name": "ls", "arguments": "{}"},
            {"type": "function_call", "call_id": "b", "name": "cat", "arguments": "{\"f\":1}"},
            {"type": "function_call_output", "call_id": "a", "output": "x.py"},
            {"type": "function_call_output", "call_id": "b", "output": [{"type": "input_text", "text": "body"}]}]})
        roles = [m["role"] for m in v["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "tool"])
        self.assertEqual([t["id"] for t in v["messages"][2]["tool_calls"]], ["a", "b"])
        self.assertEqual(v["messages"][4]["content"], "body")
        self.assertEqual(v["max_tokens"], 77)

    def test_answer(self):
        resp = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [
            {"type": "function_call", "name": "shell", "arguments": "{}"}]}
        self.assertEqual(self.a.calls(resp), ([("shell", "{}")], ""))
        self.assertTrue(self.a.truncated(resp))
        self.assertFalse(self.a.finished(resp))

    def test_cut_off_stream_keeps_text(self):
        acc = self.a.accumulator()
        acc.add(json.dumps({"type": "response.created", "response": {"id": "r", "status": "in_progress", "output": []}}))
        acc.add(json.dumps({"type": "response.output_text.delta", "delta": "half an ans"}))
        r = acc.result()
        self.assertEqual(self.a.calls(r)[1], "half an ans")
        self.assertFalse(self.a.finished(r))

    def test_shares_openai_upstream(self):
        self.assertEqual(self.a.upstream_key, "openai")
        self.assertNotIn("openai-responses", providers.UPSTREAMS)
        self.assertEqual(providers.detect({"Authorization": "Bearer x"}).fmt, "openai")
        self.assertEqual(providers.get("openai-responses-compact").upstream_key, "openai")

    def test_compaction_answer(self):
        c = providers.get("openai-responses-compact")
        self.assertEqual(c.calls(COMPACTED), ([], ""))   # the kept user messages aren't the model's answer
        self.assertTrue(c.finished(COMPACTED))
        self.assertFalse(c.truncated(COMPACTED))
        self.assertFalse(c.savings)


if __name__ == "__main__":
    unittest.main()
