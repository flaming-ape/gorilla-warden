# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Loop stop across conversations OpenAI keeps (`previous_response_id`): each request sends only the newest turn,
so the proxy keeps a compact copy of each stored answer's conversation and the loop stop reads the whole chain.
Against a local stub (the frozen fake provider has no Responses mode)."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
import unittest.mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, rules, store
from gw.proxy import CHARS_PER_TOKEN, ENGINE, make_app as proxy_app

AUTH = {"Authorization": "Bearer fake-responses-123"}
URL = "/t/initech/team/codex/v1/responses"
TOOLS = [{"type": "function", "name": "shell", "parameters": {}}]


def answer(n: int, args: str) -> dict:
    return {"id": f"resp_{n}", "object": "response", "model": "gpt-5", "status": "completed",
            "output": [{"type": "function_call", "call_id": f"c{n}", "name": "shell", "arguments": args}],
            "usage": {"input_tokens": 500, "output_tokens": 20}}


class ResponsesChainTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen, self.args, self.no_usage = [], '{"cmd":"curl x"}', False
        self.incomplete_at = None   # turn number answered "incomplete" (max_output_tokens)

        async def respond(request):
            body = await request.json()
            self.seen.append(body)
            a = answer(len(self.seen), self.args)
            if self.no_usage:
                del a["usage"]
            if self.incomplete_at == len(self.seen):
                a.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
            if body.get("stream"):
                r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await r.prepare(request)
                for e in ({"type": "response.created", "response": dict(a, status="in_progress", output=[])},
                          {"type": "response.completed", "response": a}):
                    await r.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
                return r
            return web.json_response(a)
        app = web.Application()
        app.router.add_post("/v1/responses", respond)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"

    async def proxy(self, **kw):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, loop_detect=True,
                            upstreams={"openai": self.up, "anthropic": self.up}, **kw)
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def run_chain(self, client, turns: int, *, stream=False, store=None, output=lambda i: "connection refused",
                        url=URL):
        """An agent continuing its stored conversation: each turn sends only the last call's output.
        Returns the statuses and the error of the first refused turn."""
        extra = {"stream": True} if stream else {}
        if store is not None:
            extra["store"] = store
        r = await client.post(url, headers=AUTH, json={"model": "gpt-5", "instructions": "You are a coder.",
                                                       "input": "is the service up?", "tools": TOOLS, **extra})
        statuses, prev, err = [r.status], f"resp_{len(self.seen)}", None
        await r.read()
        for i in range(turns):
            body = {"model": "gpt-5", "instructions": "You are a coder.", "previous_response_id": prev,
                    "input": [{"type": "function_call_output", "call_id": f"c{len(self.seen)}", "output": output(i)}],
                    "tools": TOOLS, **extra}
            r = await client.post(url, headers=AUTH, json=body)
            statuses.append(r.status)
            if r.status != 200:
                err = (await r.json())["error"]
                break
            await r.read()
            prev = f"resp_{len(self.seen)}"
        return statuses, err

    async def test_loop_stopped_across_the_chain(self):
        """Before: each request held one call and its output, so this agent was never stopped."""
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.seen = []
                client = await self.proxy()
                statuses, err = await self.run_chain(client, 10, stream=stream)
                self.assertEqual(statuses[-1], 400, statuses)
                # the tenant's first answer isn't kept (no chain seen yet), so one turn later than full history
                self.assertLessEqual(len(statuses), 8)
                self.assertEqual(err["type"], "gorilla_warden_loop_detected")
                self.assertIn("shell", err["message"])
                self.assertEqual(len(self.seen), len(statuses) - 1)   # the stopped turn never reached the provider

    async def test_estimates_count_the_kept_conversation(self):
        """A continued turn's own text is a few tokens; the provider bills the whole conversation. Pre-send
        estimates (fair share, in-flight budgets, usage when none is reported) add what the provider counted
        for the answer it continues (500 input + 20 output in the stub)."""
        client = await self.proxy()
        engine = client.server.app[ENGINE]
        seen = []
        real = engine._est_input
        engine._est_input = lambda ctx: seen.append(ctx.prior_tokens) or real(ctx)
        statuses, _ = await self.run_chain(client, 2, output=lambda i: f"{i} tests left")
        self.assertEqual(statuses, [200] * 3)
        # less the instructions and tools, which every request sends again (counted in its own length)
        size = int(520 - len(json.dumps(["You are a coder.", TOOLS])) / CHARS_PER_TOKEN)
        self.assertEqual(engine.store.chain_get("initech", "resp_2", time.time())[1], size)
        self.no_usage = True   # a server that reports none: the logged estimate includes the conversation
        r = await client.post(URL, headers=AUTH, json={"model": "gpt-5", "previous_response_id": "resp_3",
                                                       "input": "go on", "tools": TOOLS})
        self.assertEqual(r.status, 200)
        engine.store.flush()
        row = sqlite3.connect(engine.cfg.db).execute(
            "SELECT input, rules FROM requests ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIn("usage_estimated", row[1])
        self.assertGreaterEqual(row[0], size)
        self.assertEqual(seen[-1], size)
        # an estimated answer isn't kept with a size: the error would grow with every turn
        self.assertEqual(engine.store.chain_get("initech", "resp_4", time.time()), (unittest.mock.ANY, 0))
        # a compaction of the conversation is billed for all of it
        n = len(seen)
        await client.post("/t/initech/team/codex/v1/responses/compact", headers=AUTH,
                          json={"model": "gpt-5", "previous_response_id": "resp_3"})
        self.assertEqual(set(seen[n:]), {size})   # every estimate of it (admission, the in-flight journal)

    async def test_changing_output_is_not_a_loop(self):
        client = await self.proxy()
        statuses, _ = await self.run_chain(client, 12, output=lambda i: f"{i} tests left")
        self.assertEqual(statuses, [200] * 13)

    async def test_unstored_answers_are_not_kept(self):
        """store=false: OpenAI can't continue them, so nothing is kept (Codex CLI sends store=false)."""
        client = await self.proxy()
        statuses, _ = await self.run_chain(client, 8, store=False)
        self.assertEqual(statuses, [200] * 9)
        engine = client.server.app[ENGINE]
        self.assertEqual(engine.store.db.execute("SELECT COUNT(*) FROM response_chain").fetchone()[0], 0)

    async def test_incomplete_answer_is_kept(self):
        """An answer cut at max_output_tokens ("incomplete") is stored by OpenAI and can be continued with
        previous_response_id (it has an id, output and usage; Responses API reference, response object `status`:
        completed, failed, in_progress, cancelled, queued or incomplete). Before, it wasn't kept, so one cut-off
        turn dropped the whole conversation from the loop stop and the pre-send estimates of every later turn."""
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.seen, self.incomplete_at = [], 3
                client = await self.proxy()
                statuses, _ = await self.run_chain(client, 3, stream=stream, output=lambda i: f"{i} tests left")
                self.assertEqual(statuses, [200] * 4)
                engine = client.server.app[ENGINE]
                kept, size = engine.store.chain_get("initech", "resp_3", time.time())
                self.assertIsNotNone(kept)
                self.assertGreater(size, 0)
                # the turn after it carries the whole conversation on, not just itself
                after = engine.store.chain_get("initech", "resp_4", time.time())[0]
                self.assertGreater(len(after), len(kept))

    async def test_full_history_agents_keep_nothing(self):
        """Agents resending their whole conversation (most SDKs) never continue one: no rows written for them."""
        client = await self.proxy()
        for _ in range(3):
            r = await client.post(URL, headers=AUTH, json={"model": "gpt-5", "input": "hi", "tools": TOOLS})
            self.assertEqual(r.status, 200)
        engine = client.server.app[ENGINE]
        self.assertEqual(engine.store.db.execute("SELECT COUNT(*) FROM response_chain").fetchone()[0], 0)

    async def test_chain_is_per_tenant(self):
        """Another tenant naming the same answer id doesn't get (or extend) this tenant's conversation."""
        client = await self.proxy()
        await self.run_chain(client, 3)
        engine = client.server.app[ENGINE]
        self.assertIsNotNone(engine.store.chain_get("initech", "resp_4", time.time())[0])
        self.assertIsNone(engine.store.chain_get("initech", "resp_1", time.time())[0])   # before the tenant chained
        self.assertIsNone(engine.store.chain_get("other", "resp_4", time.time())[0])

    async def test_person_stepping_in_lets_the_agent_go_on(self):
        client = await self.proxy()
        statuses, _ = await self.run_chain(client, 10)
        self.assertEqual(statuses[-1], 400)
        prev = f"resp_{len(self.seen)}"
        r = await client.post(URL, headers=AUTH, json={
            "model": "gpt-5", "previous_response_id": prev, "tools": TOOLS,
            "input": [{"type": "function_call_output", "call_id": f"c{len(self.seen)}", "output": "connection refused"},
                      {"role": "user", "content": [{"type": "input_text", "text": "check the port instead"}]}]})
        self.assertEqual(r.status, 200)

    async def test_unknown_previous_id_is_checked_on_its_own(self):
        client = await self.proxy()
        r = await client.post(URL, headers=AUTH, json={"model": "gpt-5", "previous_response_id": "resp_elsewhere",
                                                       "input": "go on", "tools": TOOLS})
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(client.server.app[ENGINE].store.chain_get("initech", "resp_1", time.time())[0])


def stops(turns, threshold=3):
    """The first turn the loop stop refuses, (with full history, following the chain). `turns`: per turn, the
    input items the agent adds and the output items of the answer."""
    from gw.providers.openai_responses import OpenAIResponsesAdapter
    a, full, prior, first = OpenAIResponsesAdapter(), [], [], [None, None]
    for n, (new, out) in enumerate(turns):
        full += new
        body = {"instructions": "be brief", "input": list(full)}
        if first[0] is None and rules.loop_detected(a.chat_view(body), "openai", threshold):
            first[0] = n
        view = a.chat_view({"instructions": "be brief", "input": new})
        loop_view, chain = rules.chain_view(view, prior, a.setup_messages(body))
        if first[1] is None and rules.loop_detected(loop_view, "openai", threshold):
            first[1] = n
        prior = chain + rules.compact_chain(a.answer_view({"output": out}))
        full += out
    return tuple(first)


def call(i, args='{"cmd":"curl x"}'):
    return [{"type": "function_call", "call_id": f"c{i}", "name": "shell", "arguments": args}]


def output(i, text="connection refused"):
    return [{"type": "function_call_output", "call_id": f"c{i}", "output": text}]


def user(content):
    return [{"type": "message", "role": "user", "content": content}]


class ChainMatchesFullHistoryTest(unittest.TestCase):
    """Following the chain decides as the same conversation sent whole would (cases from the review)."""

    def test_plain_loop(self):
        turns = [(user("is it up?"), call(0))] + [(output(i), call(i + 1)) for i in range(8)]
        a, b = stops(turns)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)

    def test_system_message_in_each_turn_is_not_dropped(self):
        turns = [([{"type": "message", "role": "system", "content": f"state {i}"}] + user("ping"),
                  [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}])
                 for i in range(8)]
        self.assertEqual(stops(turns), (None, None))

    def test_image_only_user_message_is_not_a_person_stepping_in(self):
        img = [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]
        turns = [(user("is it up?"), call(0))]
        for i in range(8):
            turns.append((output(i) + (user(img) if i == 1 else []) + (user(" ") if i == 2 else []), call(i + 1)))
        a, b = stops(turns)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)

    def test_client_text_after_each_result_is_not_a_person(self):
        # a client's reminder, a wrapper block and a harness's "continue" after every result (audit F-002):
        # stopped as the plain loop is (turn 3 at threshold 3), "continue" one turn later (its first time counts)
        for extra, at in (("<system-reminder>same call again</system-reminder>", 3),
                          ("<environment_details>cwd=/repo</environment_details>", 3), ("continue", 4)):
            turns = [(user("is it up?"), call(0))] + [(output(i) + user(extra), call(i + 1)) for i in range(8)]
            a, b = stops(turns)
            self.assertEqual((a, b), (at, at), extra)

    def test_reminder_shapes_decide_alike(self):
        # the open review note "reminder handling in Responses stored conversations" (Nov 16): reminders as
        # input_text parts, several parts, left open, changing every turn, or in a developer message are not a
        # person, and the chain stops the loop at the same turn full history does
        r = "<system-reminder>same call again</system-reminder>"
        shapes = {
            "parts": lambda i: user([{"type": "input_text", "text": r}]),
            "two blocks": lambda i: user([{"type": "input_text", "text": r},
                                          {"type": "input_text", "text": "<environment_details>x</environment_details>"}]),
            "left open": lambda i: user([{"type": "input_text", "text": "<system-reminder>left open"}]),
            "changing": lambda i: user([{"type": "input_text", "text": f"<system-reminder>turn {i}</system-reminder>"}]),
            "developer": lambda i: [{"type": "message", "role": "developer", "content": r}],
        }
        for name, extra in shapes.items():
            turns = [(user("is it up?"), call(0))] + [(output(i) + extra(i), call(i + 1)) for i in range(8)]
            self.assertEqual(stops(turns), (3, 3), name)

    def test_person_among_reminders_restarts_alike(self):
        # a person's text in its own message, or in the same part after a reminder, restarts the count in both
        r = "<system-reminder>same call again</system-reminder>"
        for person in (user(r) + user([{"type": "input_text", "text": "try port 80"}]),
                       user([{"type": "input_text", "text": r + " try port 80"}])):
            turns = [(user("is it up?"), call(0))] + [
                (output(i) + (person if i == 1 else user(r)), call(i + 1)) for i in range(8)]
            self.assertEqual(stops(turns), (5, 5))

    def test_timings_in_tool_output(self):
        turns = [(user("go"), call(0))] + [(output(i, f"refused, took {i}.5s"), call(i + 1)) for i in range(8)]
        a, b = stops(turns)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)

    def test_reworded_description_near_the_digest_length(self):
        def args(i):
            return json.dumps({"cmd": "y" * 280, "description": "z" * (10 if i % 2 else 90)})
        turns = [(user("go"), call(0, args(0)))] + [(output(i), call(i + 1, args(i + 1))) for i in range(8)]
        a, b = stops(turns)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)


    # 4 shell calls taken in an order with no repeating cycle of up to 6 calls (LOOP_MAX_PERIOD), so only the replay
    # rule can stop them: a fixed rotation of 4 calls with the same results is a tool loop since audit 2 (F-003)
    NO_CYCLE = [int(c) for c in "0102010301020103010201030102010"]

    def test_rotating_calls_with_short_results(self):
        # audit F-019 (CH4): 4 different shell calls in rotation, each answered "OK". The replay rule leaves
        # short results out; the chain's digest of "OK" was long, so the chain stopped it at turn 12 and full
        # history never did.
        order = self.NO_CYCLE
        turns = [(user("go"), call(0, json.dumps({"cmd": f"step {order[0]}"})))] + [
            (output(i, "OK"), call(i + 1, json.dumps({"cmd": f"step {order[i + 1]}"}))) for i in range(30)]
        self.assertEqual(stops(turns), (None, None))
        # the same calls answered with one long result are still stopped, alike in both modes
        long = "error: device busy, try again later"
        turns = [(user("go"), call(0, json.dumps({"cmd": f"step {order[0]}"})))] + [
            (output(i, long), call(i + 1, json.dumps({"cmd": f"step {order[i + 1]}"}))) for i in range(30)]
        a, b = stops(turns)
        self.assertIsNotNone(a)
        self.assertEqual(a, b)
        # a fixed rotation of the 4 calls, each answered "OK": the same 4 calls with the same results coming round
        # again is a tool loop (audit 2, F-003), stopped at the same turn in both modes
        turns = [(user("go"), call(0, json.dumps({"cmd": "step 0"})))] + [
            (output(i, "OK"), call(i + 1, json.dumps({"cmd": f"step {(i + 1) % 4}"}))) for i in range(30)]
        self.assertEqual(stops(turns), (8, 8))

    def test_result_just_under_and_at_the_short_length(self):
        order = self.NO_CYCLE
        for n in (rules.REPLAY_MIN_CHARS - 1, rules.REPLAY_MIN_CHARS):
            text = "e" * n
            turns = [(user("go"), call(0, json.dumps({"cmd": f"step {order[0]}"})))] + [
                (output(i, text), call(i + 1, json.dumps({"cmd": f"step {order[i + 1]}"}))) for i in range(30)]
            a, b = stops(turns)
            self.assertEqual(a, b, n)
            self.assertEqual(a is None, n < rules.REPLAY_MIN_CHARS, n)


class CompactChainTest(unittest.TestCase):
    def test_no_readable_arguments_or_text_stored(self):
        # audit HAL-001 (initech, Nov 3): short arguments were kept as sent; now every argument is a digest
        secret = "hunter2-Secret-Passw0rd"  # gitleaks:allow (made-up test password)
        msgs = [{"role": "assistant", "content": None, "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "login", "arguments": json.dumps(
                        {"user": "initech", "password": secret})}},
                    {"id": "b", "type": "function", "function": {"name": "echo", "arguments": "not json " + secret}},
                    {"id": "c", "type": "function", "function": {"name": "noop", "arguments": ""}}]},
                {"role": "tool", "tool_call_id": "a", "content": secret},
                {"role": "tool", "tool_call_id": "b", "content": [{"type": "text", "text": "OK " + secret}]},
                {"role": "user", "content": "use " + secret}]
        stored = json.dumps(rules.compact_chain(msgs))
        for readable in (secret, "hunter2", "initech", "not json", "OK"):
            self.assertNotIn(readable, stored)
        for call_ in rules.compact_chain(msgs)[0]["tool_calls"]:
            self.assertEqual(list(json.loads(call_["function"]["arguments"])), ["gw-digest"])

    def test_short_result_marker(self):
        c = rules.compact_chain([{"role": "tool", "tool_call_id": "a", "content": "OK"},
                                 {"role": "tool", "tool_call_id": "b", "content": "  ok\n"},
                                 {"role": "tool", "tool_call_id": "c", "content": "x" * rules.REPLAY_MIN_CHARS},
                                 {"role": "tool", "tool_call_id": "d", "content": [{"type": "text", "text": "OK"}]},
                                 {"role": "tool", "tool_call_id": "e", "content": "<task-notification> ok"},
                                 {"role": "user", "content": "OK"}])
        short = [m["content"].endswith(" " + rules.SHORT_MARK) for m in c]
        self.assertEqual(short, [True, True, False, True, False, False])
        self.assertEqual([rules._steady_facts(m["content"])[1] for m in c[:4]], [False, False, True, False])
        self.assertTrue(rules._steady_facts("OK, the agent wrote gw-short")[1])   # only a digest carries it


    def test_disk_use_is_capped(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.addCleanup(s.close)
        now, chain = time.time(), [{"role": "tool", "tool_call_id": "x", "content": "gw-digest:" + "0" * 64}] * 100
        for i in range(50):
            s.chain_put("initech", f"r{i}", chain, now + i)
        total = s.db.execute("SELECT SUM(size) FROM response_chain").fetchone()[0]
        self.assertEqual(store.cache_trim(s.db, total // 2, table="response_chain") > 0, True)
        self.assertLessEqual(s.db.execute("SELECT SUM(size) FROM response_chain").fetchone()[0], total // 2)
        self.assertIsNotNone(s.chain_get("initech", "r49", now + 49)[0])   # the newest are kept

    def test_kept_size_round_trip_and_older_rows(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.addCleanup(s.close)
        now, chain = time.time(), [{"role": "user", "content": "gw-digest:" + "0" * 64}]
        s.chain_put("initech", "a", chain, now, tokens=1234)
        self.assertEqual(s.chain_get("initech", "a", now), (chain, 1234))
        s.db.execute("INSERT INTO response_chain VALUES('initech','old',?,?,1)", (json.dumps(chain), now + 60))
        self.assertEqual(s.chain_get("initech", "old", now), (chain, 0))     # kept before the size was
        for bad in ('{"chain": 1}', '"x"', '{"chain": [], "tokens": "9"}'):
            s.db.execute("INSERT OR REPLACE INTO response_chain VALUES('initech','bad',?,?,1)", (bad, now + 60))
            self.assertEqual(s.chain_get("initech", "bad", now)[1], 0)
        self.assertEqual(s.chain_get("initech", "missing", now), (None, 0))

    def test_digests_keep_what_the_loop_stop_compares(self):
        big = {"cmd": "x" * 5000}
        msgs = [{"role": "system", "content": "sys"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "sh", "arguments": json.dumps(
                        {**big, "description": "first try"})}}]},
                {"role": "tool", "tool_call_id": "a", "content": "y" * 9000},
                {"role": "user", "content": "<task-notification> done"}]
        c = rules.compact_chain(msgs)
        self.assertEqual([m["role"] for m in c], ["system", "assistant", "tool", "user"])
        self.assertLess(len(json.dumps(c)), 800)
        self.assertIn("<task-notification>", c[3]["content"])   # automatic messages stay automatic
        again = json.loads(json.dumps(msgs))
        again[1]["tool_calls"][0]["function"]["arguments"] = json.dumps({**big, "description": "reworded"})
        self.assertEqual(rules.compact_chain(again), c)          # a reworded description is still the same call

    def test_kept_length_is_capped(self):
        msgs = [{"role": "tool", "tool_call_id": str(i), "content": "r"} for i in range(rules.CHAIN_KEEP + 50)]
        _, chain = rules.chain_view({"messages": msgs}, [], 0)
        self.assertEqual(len(chain), rules.CHAIN_KEEP)
        self.assertEqual(chain[-1]["tool_call_id"], str(rules.CHAIN_KEEP + 49))

    def test_expired_chains_are_pruned(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        s = store.Store(path)
        now = time.time()
        s.chain_put("initech", "old", [], now - store.CHAIN_TTL - 10)
        s.chain_put("initech", "new", [], now)
        s.close()
        self.assertEqual(store.prune(path, keep_days=30, now=now)["response_chain"], 1)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT id FROM response_chain").fetchall(), [("new",)])
