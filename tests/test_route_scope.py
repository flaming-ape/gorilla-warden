"""Routing stays with the agents that opted in: a routed (cheaper-model) answer is never served from the cache to
an agent without routing, and routing never sends to a model outside the agent's model list."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, make_app


def answer(model):
    return {"id": "c", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer from " + model},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3}}


class RouteScopeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.models = []

        async def provider(r):
            m = (await r.json())["model"]
            self.models.append(m)
            return web.json_response(answer(m))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        self.up = TestServer(app)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        u = f"http://127.0.0.1:{self.up.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, routing=True,
                            exact_cache=True, exact_cache_ttl_s=60, upstreams={"openai": u, "anthropic": u},
                            agents={"initech/a": config.AgentCfg(routing="always"), "initech/b": config.AgentCfg(),
                                    "initech/d": config.AgentCfg(routing="always", allowed_models=["gpt-5"])})
        self.c = TestClient(TestServer(make_app(cfg)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def ask(self, agent, key="fake-shared"):
        r = await self.c.post(f"/t/initech/team/{agent}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                              json={"model": "gpt-5", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]})
        return r.status, (await r.json())["model"], r.headers.get("X-GW-Cache")

    async def test_routed_answer_not_served_to_agent_without_routing(self):
        self.assertEqual((await self.ask("a"))[:2], (200, "gpt-5-mini"))
        self.assertEqual(await self.ask("b"), (200, "gpt-5", None))      # before: gpt-5-mini, from the cache
        self.assertEqual(await self.ask("b"), (200, "gpt-5", "hit"))     # its own answers are still cached
        self.assertEqual(await self.ask("a"), (200, "gpt-5-mini", "hit"))
        self.assertEqual(self.models, ["gpt-5-mini", "gpt-5"])

    async def test_routing_respects_model_list(self):
        self.assertEqual((await self.ask("d", "fake-d"))[:2], (200, "gpt-5"))   # before: gpt-5-mini
        self.assertEqual(self.models, ["gpt-5"])


class RouteOddAnswerTest(unittest.IsolatedAsyncioTestCase):
    """The cheaper model's answer is read before the agent gets anything. Before, an answer that was JSON but not
    an object ([], "overloaded", null), had a usage that wasn't an object, or (streamed) a tool call whose name or
    arguments weren't strings was a 500 (SDKs retry it: billed again) or a stream broken after its first line; and
    token counts that weren't numbers were logged as 0 tokens. Now: the requested model answers, or the answer is
    passed on and its usage estimated."""
    async def asyncSetUp(self):
        self.cheap, self.models = None, []

        async def provider(r):
            b = await r.json()
            self.models.append(b["model"])
            anthropic = r.path.endswith("/messages")
            if b["model"] in ("gpt-5-mini", "claude-haiku-4-5"):
                return web.Response(body=json.dumps(self.cheap(anthropic, b["model"])), content_type="application/json")
            return web.json_response(anth(b["model"]) if anthropic else answer(b["model"]))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        app.router.add_post("/v1/messages", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        u = f"http://127.0.0.1:{up.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "t.db")
        cfg = config.Config(db=self.db, test_mode=True, routing=True, upstreams={"openai": u, "anthropic": u},
                            agents={"initech/a": config.AgentCfg(routing="always")})
        self.c = TestClient(TestServer(make_app(cfg)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def ask(self, anthropic, stream):
        if anthropic:
            r = await self.c.post("/t/initech/team/a/v1/messages", headers={"x-api-key": "fake-a", "anthropic-version": "2023-06-01"},
                                  json={"model": "claude-sonnet-5-5", "max_tokens": 50, "stream": stream,
                                        "messages": [{"role": "user", "content": "hi"}]})
        else:
            r = await self.c.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": "Bearer fake-o"},
                                  json={"model": "gpt-5", "stream": stream, "messages": [{"role": "user", "content": "hi"}]})
        body = await r.read()
        return r.status, body

    def last_row(self):
        self.c.server.app[ENGINE].store.flush()
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT status, model, input, output, rules FROM requests ORDER BY id DESC LIMIT 1").fetchone()

    async def test_odd_cheaper_answers_fall_back(self):
        odd_tool = {"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t", "type": "function", "function": {"name": "f", "arguments": 7}}]}, "finish_reason": "tool_calls"}
        cases = {"list": lambda a, m: [], "string": lambda a, m: "overloaded", "null": lambda a, m: None,
                 "usage string": lambda a, m: dict(anth(m) if a else answer(m), usage="lots"),
                 "usage list": lambda a, m: dict(anth(m) if a else answer(m), usage=[1, 2]),
                 "content odd": lambda a, m: dict(anth(m), content=["x"]) if a else dict(answer(m), choices=["x"])}
        for name, cheap in cases.items():
            for anthropic in (False, True):
                for stream in (False, True):
                    with self.subTest(name, anthropic=anthropic, stream=stream):
                        self.cheap, self.models = cheap, []
                        status, body = await self.ask(anthropic, stream)
                        self.assertEqual(status, 200)
                        self.assertIn(b"answer from", body)
                        self.assertEqual(len(self.models), 2)
                        self.assertIn("route_rejected", self.last_row()[4])
        # a streamed tool call whose arguments aren't a string: the stream couldn't be built (a broken stream before)
        self.cheap, self.models = (lambda a, m: dict(answer(m), choices=[odd_tool])), []
        status, body = await self.ask(False, True)
        self.assertEqual((status, len(self.models)), (200, 2))
        self.assertIn(b"answer from gpt-5", body)

    async def test_counts_that_arent_numbers_are_estimated(self):
        self.cheap = lambda a, m: dict(anth(m), usage={"input_tokens": [1], "output_tokens": {}})
        status, body = await self.ask(True, False)
        self.assertEqual(status, 200)
        st, model, inp, out, rules_ = self.last_row()
        self.assertEqual((st, model), (200, "claude-haiku-4-5"))
        self.assertGreater(inp, 0)
        self.assertGreater(out, 0)
        self.assertIn("usage_estimated", rules_)
        # a number in a string is read
        self.cheap = lambda a, m: dict(anth(m), usage={"input_tokens": "10", "output_tokens": "3"})
        await self.ask(True, False)
        self.assertEqual(self.last_row()[2:4], (10, 3))

    async def test_rejected_attempt_tokens_count(self):
        """The cheaper model's answer, cut off at max tokens and so not used, was billed into the row's dollars but
        its tokens weren't logged: token limits, the report and the dashboard left them out."""
        self.cheap = lambda a, m: dict(answer(m), choices=[{"index": 0, "finish_reason": "length", "message": {
            "role": "assistant", "content": "cut"}}], usage={"prompt_tokens": 4000, "completion_tokens": 500})
        status, body = await self.ask(False, False)
        self.assertEqual((status, len(self.models)), (200, 2))
        st, model, inp, out, rules_ = self.last_row()
        self.assertIn("route_rejected", rules_)
        self.assertEqual((model, inp, out), ("gpt-5", 4010, 503))    # both attempts' tokens


def anth(model):
    return {"id": "m", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": "answer from " + model}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 3}}


class DebugDumpNameTest(unittest.IsolatedAsyncioTestCase):
    async def test_job_id_stays_in_dump_folder(self):
        """The job id comes from the agent (X-GW-Job); '../x' once wrote outside debug_dump_dir."""
        async def provider(r):
            return web.json_response(answer("gpt-5"))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        d = tempfile.mkdtemp()
        dump = os.path.join(d, "dump")
        u = f"http://127.0.0.1:{up.port}"
        c = TestClient(TestServer(make_app(config.Config(db=os.path.join(d, "t.db"), test_mode=True,
                                                         debug_dump_dir=dump, upstreams={"openai": u, "anthropic": u}))))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        r = await c.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": "Bearer fake-x", "X-GW-Job": "../escaped"},
                         json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)
        self.assertFalse([f for f in os.listdir(d) if "escaped" in f])
        self.assertEqual(len(os.listdir(dump)), 1)

    async def test_body_too_deep_for_the_content_log_never_fails_the_request(self):
        """Nested near the JSON depth limit with a repeated name: the proxy read it, the content log's check raised
        RecursionError and the request was a Warden 500."""
        async def provider(r):
            return web.json_response(answer("gpt-5"))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        lo, hi = 1, 1_000_000      # the deepest object nesting json.loads reads on this machine
        while lo < hi:
            m = (lo + hi + 1) // 2
            try:
                json.loads('{"k":' * m + '1' + '}' * m)
                lo = m
            except RecursionError:
                hi = m - 1
        d = tempfile.mkdtemp()
        dump = os.path.join(d, "dump")
        u = f"http://127.0.0.1:{up.port}"
        c = TestClient(TestServer(make_app(config.Config(db=os.path.join(d, "t.db"), test_mode=True,
                                                         debug_dump_dir=dump, upstreams={"openai": u, "anthropic": u}))))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        deep = '{"k":' * (lo - 2) + '1' + '}' * (lo - 2)
        raw = ('{"model": "gpt-5", "model": "gpt-5", "messages": [{"role": "user", "content": "hi"}], "metadata": '
               + deep + '}').encode()
        r = await c.post("/t/initech/team/a/v1/chat/completions", data=raw,
                         headers={"Authorization": "Bearer fake-x", "Content-Type": "application/json"})
        self.assertNotEqual(r.status, 500, await r.text())

    async def test_unwritable_content_log_never_fails_the_request(self):
        """A full disk or read-only content log folder answered every agent request with a 500."""
        async def provider(r):
            return web.json_response(answer("gpt-5"))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        d = tempfile.mkdtemp()
        dump = os.path.join(d, "dump")
        with open(dump, "w") as f:       # a file where the folder should be: every write fails
            f.write("x")
        u = f"http://127.0.0.1:{up.port}"
        c = TestClient(TestServer(make_app(config.Config(db=os.path.join(d, "t.db"), test_mode=True,
                                                         debug_dump_dir=dump, upstreams={"openai": u, "anthropic": u}))))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        r = await c.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": "Bearer fake-x"},
                         json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)
