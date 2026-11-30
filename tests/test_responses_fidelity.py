# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""OpenAI Responses API (/v1/responses) protocol fidelity: odd-but-legal shapes, usage and cost accounting, stream
errors and the pre-send estimate, against a local stub on 127.0.0.1 with fake keys. Each test failed on the code
before the fix it covers."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, formats, providers
from gw.pricing import Usage, WEB_SEARCH_USD, cost
from gw.proxy import CHARS_PER_TOKEN, ENGINE, make_app as proxy_app

AUTH = {"Authorization": "Bearer fake-responses-fidelity"}
URL = "/t/initech/team/codex/v1/responses"
USAGE = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 50,
         "output_tokens_details": {"reasoning_tokens": 20}}
ANSWER = {"id": "resp_1", "object": "response", "model": "gpt-5", "status": "completed",
          "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}],
          "usage": USAGE}


def ev(e: dict) -> bytes:
    return f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()


CREATED = ev({"type": "response.created",
              "response": dict(ANSWER, status="in_progress", output=[], usage=None)})
DELTA = ev({"type": "response.output_text.delta", "output_index": 0, "delta": "Hel"})


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        self.answer = ANSWER
        self.stream = [CREATED, ev({"type": "response.completed", "response": ANSWER})]

        async def respond(request):
            body = await request.json()
            self.seen.append(body)
            if self.delay:
                await asyncio.sleep(self.delay)
            if body.get("stream"):
                r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await r.prepare(request)
                for chunk in self.stream:
                    await r.write(chunk)
                return r
            return web.json_response(self.answer)
        self.delay = 0
        app = web.Application(client_max_size=64 << 20)
        app.router.add_post("/v1/responses", respond)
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
        self.client = client
        return client

    def rows(self, cols="status, input, cache_read, output, cost_usd, rules, error"):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(engine.cfg.db).execute(f"SELECT {cols} FROM requests ORDER BY id").fetchall()


class ResponsesFidelityTest(Base):
    async def test_stream_event_that_isnt_an_object_ends_with_an_error_and_a_502(self):
        """Before: data: "overloaded" (or null, or a list) was passed to the agent as is and the request logged as a
        200, as if answered. Now the agent gets an error event a Responses client reads, the row is a 502 with the
        reason, and the usage is estimated."""
        for bad, reason in ((b'data: "overloaded"\n\n', "overloaded"), (b"data: null\n\n", "not an object"),
                            (b"data: []\n\n", "not an object")):
            with self.subTest(bad):
                self.stream = [CREATED, DELTA, bad]
                await self.proxy()
                r = await self.client.post(URL, json={"model": "gpt-5", "input": "x " * 300, "stream": True},
                                           headers=AUTH)
                self.assertEqual(r.status, 200)
                raw = await r.read()
                self.assertNotIn(bad, raw)
                last = raw.strip().split(b"\n\n")[-1]
                self.assertTrue(last.startswith(b"event: error\n"), last)
                err = json.loads(last.split(b"data: ", 1)[1])
                self.assertEqual(err["type"], "error")
                self.assertIn(reason, err["message"])
                (status, inp, _, _, _, rules_, error), = self.rows()
                self.assertEqual(status, 502)
                self.assertIn(reason, error)
                self.assertGreater(inp, 0)
                self.assertIn("usage_estimated", rules_)

    async def test_untyped_error_event_in_stream_is_a_502(self):
        """An OpenAI-compatible server reports a mid-stream failure as data: {"error": {...}} with no type. Before,
        the Responses reader only knew typed error events: logged as a 200."""
        self.stream = [CREATED, DELTA, b'data: {"error": {"message": "model overloaded", "code": 503}}\n\n']
        await self.proxy()
        r = await self.client.post(URL, json={"model": "gpt-5", "input": "x", "stream": True}, headers=AUTH)
        await r.read()
        (status, *_, error), = self.rows()
        self.assertEqual(status, 502)
        self.assertIn("model overloaded", error)

    async def test_wrongly_typed_token_counts_dont_make_a_500(self):
        """Before: "output_tokens": "50" (a compatible server's string) crashed pricing after the provider had
        answered: a 500 to the agent (SDKs retry it: billed twice) and, for a stream, no log row at all."""
        bad = dict(ANSWER, usage={"input_tokens": 1200, "output_tokens": "50"})
        self.answer = bad
        self.stream = [CREATED, ev({"type": "response.completed", "response": bad})]
        await self.proxy()
        r = await self.client.post(URL, json={"model": "gpt-5", "input": "x"}, headers=AUTH)
        self.assertEqual((r.status, (await r.json())["id"]), (200, "resp_1"))
        r = await self.client.post(URL, json={"model": "gpt-5", "input": "x", "stream": True}, headers=AUTH)
        await r.read()
        rows = self.rows()
        self.assertEqual([(s, i, o) for s, i, _, o, *_ in rows], [(200, 1200, 50)] * 2)

    async def test_web_search_calls_are_priced(self):
        """The web search tool is billed per call ($10 per 1,000) on top of tokens. Before, an answer that searched
        three times was priced as tokens only."""
        searched = dict(ANSWER, output=[
            {"type": "web_search_call", "id": f"ws_{i}", "status": "completed",
             "action": {"type": "search", "query": "q"}} for i in range(3)] + ANSWER["output"])
        self.answer = searched
        self.stream = [CREATED, ev({"type": "response.completed", "response": searched})]
        await self.proxy()
        await (await self.client.post(URL, json={"model": "gpt-5", "input": "x"}, headers=AUTH)).read()
        await (await self.client.post(URL, json={"model": "gpt-5", "input": "x", "stream": True}, headers=AUTH)).read()
        tokens = cost("gpt-5", Usage(input=200, cache_read=1000, output=50))
        for row in self.rows():
            self.assertAlmostEqual(row[4], tokens + 3 * WEB_SEARCH_USD, places=9)

    async def test_cut_stream_counts_the_unfinished_items(self):
        """A stream that stops before response.completed (the agent hung up, or the provider dropped it) is counted
        from what arrived. Before, only finished items, or plain text when nothing had finished, counted: a long
        tool call in progress (Codex writing a file) was logged as 0 output tokens."""
        args = b"".join(ev({"type": "response.function_call_arguments.delta", "output_index": 0,
                           "item_id": "fc_1", "delta": "x" * 100}) for _ in range(40))
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": []}
        for stream, minimum in (
                ([CREATED, ev({"type": "response.output_item.added", "output_index": 0,
                               "item": {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "write",
                                        "arguments": ""}}), args], 1000),
                ([CREATED, ev({"type": "response.output_item.done", "output_index": 0, "item": reasoning}),
                  b"".join(ev({"type": "response.output_text.delta", "output_index": 1, "delta": "y" * 100})
                           for _ in range(40))], 1000)):
            with self.subTest(minimum):
                self.stream = stream
                await self.proxy()
                r = await self.client.post(URL, json={"model": "gpt-5", "input": "x", "stream": True}, headers=AUTH)
                await r.read()
                (status, inp, _, out, _, rules_, _), = self.rows()
                self.assertGreater(out, minimum)
                self.assertIn("usage_estimated", rules_)

    async def test_image_only_user_turns_are_not_a_loop(self):
        """A vision agent that sends a new camera frame each turn (an input_image, no text) and gets a short text
        reply. Before, the loop stop read every frame as the same empty message and stopped the agent."""
        await self.proxy(loop_detect=True)
        items = []
        for i in range(8):
            items += [{"role": "user", "content": [{"type": "input_image",
                                                    "image_url": f"data:image/jpeg;base64,FRAME{i}"}]},
                      {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]
        items.append({"role": "user", "content": [{"type": "input_image", "image_url": "data:image/jpeg;base64,F9"}]})
        r = await self.client.post(URL, json={"model": "gpt-5", "input": items}, headers=AUTH)
        self.assertEqual(r.status, 200)

    async def test_odd_call_ids_and_names_go_to_the_provider(self):
        """Before: a call_id that isn't a string (an object or list) and, in a repeated call, a name that isn't a
        string crashed the loop stop: a 500, which SDKs retry. Now the request goes on (the provider judges it),
        and a repeated call with an odd name is still stopped as a loop."""
        await self.proxy(loop_detect=True)
        items = [{"role": "user", "content": "go"},
                 {"type": "function_call", "call_id": {"odd": 1}, "name": "ls", "arguments": "{}"},
                 {"type": "function_call_output", "call_id": ["odd"], "output": "x"}]
        r = await self.client.post(URL, json={"model": "gpt-5", "input": items}, headers=AUTH)
        self.assertEqual(r.status, 200)
        items = [{"role": "user", "content": "go"}]
        for i in range(8):
            items += [{"type": "function_call", "call_id": f"c{i}", "name": 7, "arguments": "{}"},
                      {"type": "function_call_output", "call_id": f"c{i}", "output": "same"}]
        r = await self.client.post(URL, json={"model": "gpt-5", "input": items}, headers=AUTH)
        self.assertEqual(r.status, 400)
        self.assertEqual((await r.json())["error"]["type"], "gorilla_warden_loop_detected")

    async def test_shell_and_apply_patch_loops_are_seen(self):
        """The hosted shell and apply_patch tools (GPT-5.1 and later; Agents SDK ShellTool / ApplyPatchTool) send
        shell_call / apply_patch_call items. Before, the loop stop didn't see them."""
        await self.proxy(loop_detect=True)
        for call, field, value, out in (
                ("shell_call", "action", {"commands": ["curl x"], "timeout_ms": 1000},
                 [{"stdout": "", "stderr": "connection refused", "outcome": {"type": "exit", "exit_code": 7}}]),
                ("apply_patch_call", "operation", {"type": "update_file", "path": "a.py", "diff": "@@ -1 +1 @@"},
                 "error: patch does not apply")):
            items = [{"role": "user", "content": [{"type": "input_text", "text": "fix it"}]}]
            for i in range(8):
                items += [{"type": call, "call_id": f"c{i}", field: value, "status": "completed"},
                          {"type": call + "_output", "call_id": f"c{i}", "output": out}]
            r = await self.client.post(URL, json={"model": "gpt-5", "input": items}, headers=AUTH)
            self.assertEqual(r.status, 400, call)
            self.assertEqual((await r.json())["error"]["type"], "gorilla_warden_loop_detected")

    async def test_computer_screenshots_are_estimated_as_images(self):
        """Computer-use agents send each screenshot back as a computer_call_output with a base64
        computer_screenshot. Before, the pre-send estimate counted its bytes (~110k tokens for a 400 kB PNG, billed
        about 1-2k), so on a block budget the request held far more than it could cost and a second request
        sent while it ran got a false 429."""
        # each request also reserves its longest possible answer (no max_output_tokens: 32,768 tokens, ~$0.33 at
        # gpt-5's rate; audit F-001), so $1 has room for two; counted by bytes the screenshots alone were ~$1.1
        await self.proxy(agents={"initech/codex": config.AgentCfg(on_limit="block", max_usd_per_day=1.0)})
        self.delay = 0.5
        items = [{"role": "user", "content": [{"type": "input_text", "text": "book the flight"}]}]
        for i in range(8):
            items += [{"type": "computer_call", "call_id": f"c{i}", "action": {"type": "click", "x": i, "y": 1}},
                      {"type": "computer_call_output", "call_id": f"c{i}",
                       "output": {"type": "computer_screenshot",
                                  "image_url": "data:image/png;base64," + str(i) * 400_000}}]

        async def send(wait):
            await asyncio.sleep(wait)
            r = await self.client.post(URL, json={"model": "gpt-5", "input": items}, headers=AUTH)
            return r.status
        self.assertEqual(await asyncio.gather(send(0), send(0.2)), [200, 200])
        shot ={"type": "computer_screenshot", "image_url": "data:image/png;base64," + "A" * 400_000}
        n = len(json.dumps(shot)) + formats.attachment_adjustment(shot, CHARS_PER_TOKEN)
        self.assertAlmostEqual(n / CHARS_PER_TOKEN, formats.IMAGE_TOKENS, delta=50)

    async def test_absurd_token_count_still_logs_the_request(self):
        """A count too large to store (1e300 from a broken compatible server; or a huge whole number) lost the
        request's log row: the store couldn't write it, so the request went uncounted. Now capped."""
        for n in (1e300, 10 ** 20):
            with self.subTest(n):
                self.answer = dict(ANSWER, usage={"input_tokens": 1200, "output_tokens": n})
                await self.proxy()
                r = await self.client.post(URL, json={"model": "gpt-5", "input": "x"}, headers=AUTH)
                self.assertEqual(r.status, 200)
                (status, inp, _, out, *_), = self.rows()
                self.assertEqual((status, inp), (200, 1200))
                self.assertGreater(out, 10 ** 9)

    async def test_usage_kept_or_estimated(self):
        """Checked fine before (kept as a guard): an incomplete answer's usage counts, service_tier is priced, and
        an answer without usage is estimated and marked."""
        incomplete = dict(ANSWER, status="incomplete", incomplete_details={"reason": "max_output_tokens"},
                          service_tier="priority")
        self.stream = [CREATED, ev({"type": "response.incomplete", "response": incomplete})]
        await self.proxy()
        await (await self.client.post(URL, json={"model": "gpt-5", "input": "x", "stream": True}, headers=AUTH)).read()
        self.answer = dict(ANSWER, usage=None)
        await (await self.client.post(URL, json={"model": "gpt-5", "input": "x " * 100}, headers=AUTH)).read()
        (s1, i1, c1, o1, usd1, r1, _), (s2, i2, _, o2, _, r2, _) = self.rows()
        self.assertEqual((s1, i1, c1, o1), (200, 200, 1000, 50))
        self.assertAlmostEqual(usd1, 2 * cost("gpt-5", Usage(input=200, cache_read=1000, output=50)), places=9)
        self.assertNotIn("usage_estimated", r1 or "")
        self.assertEqual(s2, 200)
        self.assertGreater(i2, 0)
        self.assertIn("usage_estimated", r2)


class ResponsesUnitTest(unittest.TestCase):
    a = providers.get("openai-responses")

    def test_error_event_is_in_the_responses_format(self):
        raw = self.a.sse_error("api_error", "boom")
        self.assertTrue(raw.startswith(b"event: error\ndata: "))
        e = json.loads(raw.split(b"data: ", 1)[1])
        self.assertEqual((e["type"], e["message"], e["error"]["message"]), ("error", "boom", "boom"))


if __name__ == "__main__":
    unittest.main()
