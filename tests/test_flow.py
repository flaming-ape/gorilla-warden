# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config
from gw.proxy import ENGINE, REGISTRY, STORE, make_app as proxy_app
from gw.ui import make_ui_app
from tests import uiauth

SPEC = {"job": "f", "kind": "tool_loop", "final_difficulty": 1, "final_tokens": 10,
        "steps": [{"tool": "read_file", "args": {"path": "a"}}]}


class FlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        db = self.db = os.path.join(tempfile.mkdtemp(), "f.db")
        cfg = config.Config(db=db, test_mode=True, upstreams={"openai": up, "anthropic": up}, loop_detect=True)
        self.papp = proxy_app(cfg)
        self.hub = self.papp[ENGINE].hub
        reg = self.papp[REGISTRY]
        cid = reg.add_connection("Claude API", "api", "anthropic", up, api_key="fake-key-123")
        _, self.token = reg.add_agent("initech", "t", "bot", cid, {"on_limit": "block", "max_tokens_per_hour": 5000})
        self.proxy = TestClient(TestServer(self.papp))
        await self.proxy.start_server()
        self.ui = TestClient(TestServer(make_ui_app(cfg, reg, self.hub)))
        await self.ui.start_server()
        self.events = []
        q = self.hub.subscribe()
        self.q = q

    async def asyncTearDown(self):
        await self.proxy.close()
        await self.ui.close()
        await self.fake.close()

    async def logged(self, n: int, timeout: float = 10.0):
        """Wait until n requests are in the usage log. The answer can reach the client before the proxy has queued
        the request's row, so a flush right after it can find nothing to wait for (verify 2026-11-15, Windows:
        the second request was checked before the first one's usage was written)."""
        import sqlite3
        import time as _t
        end = _t.monotonic() + timeout
        while True:
            self.papp[STORE].flush()
            with sqlite3.connect(f"file:{self.db}?mode=ro", uri=True) as c:
                if c.execute("SELECT COUNT(*) FROM requests").fetchone()[0] >= n or _t.monotonic() > end:
                    return
            await asyncio.sleep(0.05)

    def drain(self):
        out = []
        while not self.q.empty():
            out.append(self.q.get_nowait())
        return out

    async def send(self, messages, clock: float | None = 1000.0):
        r = await self.proxy.post("/v1/messages", json={"model": "claude-sonnet-5-5", "max_tokens": 200,
                                                        "messages": messages,
                                                        "tools": [{"name": "read_file", "input_schema": {}}]},
                                  headers={"x-api-key": self.token, "anthropic-version": "2023-06-01",
                                           "X-GW-Job": "j1", **({"X-Test-Clock": str(clock)} if clock else {})})
        await r.read()
        self.papp[STORE].flush()
        return r.status

    async def test_event_sequence_and_tool(self):
        self.assertEqual(await self.send([{"role": "user", "content": "go <task-spec>" + json.dumps(SPEC) + "</task-spec>"}]), 200)
        ev = self.drain()
        self.assertEqual([e["type"] for e in ev], ["start", "upstream", "done"])
        self.assertEqual(ev[0]["agent"], "initech/bot")
        self.assertEqual(ev[0]["connection"], "Claude API")
        self.assertEqual(ev[2]["outcome"], "ok")
        self.assertEqual(ev[2]["tool"], "read_file")
        self.assertGreater(ev[2]["tokens"], 0)
        self.assertNotIn("fake-key", json.dumps(ev))   # events never carry credentials
        self.assertEqual(self.hub.inflight, {})

    async def test_start_says_whether_the_request_carries_tool_results(self):
        # the data flow's "using tools" (initech, Oct 19, beta UI list 9b): from the request's shape, never its content
        await self.send([{"role": "user", "content": "hello"}])
        tool = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "secret text"}]}]
        await self.send(tool, clock=1001)
        starts = [e for e in self.drain() if e["type"] == "start"]
        self.assertEqual([e["tools"] for e in starts], [False, True])
        self.assertNotIn("secret text", json.dumps(starts))
        # an OpenAI-format agent: a final "tool" message
        reg = self.papp[REGISTRY]
        oc = reg.add_connection("OpenAI API", "api", "openai", f"http://127.0.0.1:{self.fake.port}", api_key="fake-key-456")
        _, otok = reg.add_agent("initech", "t", "obot", oc, {})
        r = await self.proxy.post("/v1/chat/completions", json={"model": "gpt-5-mini", "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]}, headers={"Authorization": "Bearer " + otok})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([e["tools"] for e in self.drain() if e["type"] == "start"], [True])
        # an odd shape (one the request check lets through to the provider) is a plain request, not a crash
        from gw import providers
        from gw.proxy import Engine
        odd = mock.Mock(view={"messages": [{"role": "user", "content": [7]}]})
        self.assertFalse(Engine._carries_tool_results(odd, providers.get("anthropic")))

    async def test_monthly_budget_left_and_runway(self):
        # Initech, Oct 19 (9b): "$ left · runway" from a monthly budget set per connection, shown only once one is set
        from gw.registry import RegistryError
        await uiauth.sign_up(self.ui, self.ui.server.app["ui"].cfg.db)
        reg = self.papp[REGISTRY]
        await self.send([{"role": "user", "content": "hello"}], clock=None)
        d = await (await self.ui.get("/api/flow")).json()
        self.assertNotIn("budget_left", d["connections"][0])
        for bad in ("lots", 0, -5, True, "nan"):
            with self.assertRaises(RegistryError, msg=bad):
                reg.update_connection(1, monthly_budget=bad)
        r = await self.ui.patch("/api/connections/1", json={"monthly_budget": "50"}, headers={"X-GW-UI": "1"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(reg.connection(1).monthly_budget, 50.0)
        c = (await (await self.ui.get("/api/flow")).json())["connections"][0]
        self.assertGreater(c["month_spend"], 0)
        self.assertAlmostEqual(c["budget_left"], 50 - c["month_spend"])
        self.assertAlmostEqual(c["runway_h"], c["budget_left"] / (c["usd_5h"] / 5))
        reg.update_connection(1, monthly_budget="")          # empty clears it
        self.assertIsNone(reg.connection(1).monthly_budget)

    async def test_monthly_budget_counts_the_month_once(self):
        """The month's spend: this month's days before today (counted once, gw/rollup.py Period) plus today's; last
        month's left out. Polled again with history kept under a month, the month isn't counted again (it was, in
        full, at every poll: 2.2 s of every 10 s at 100k requests a day)."""
        import sqlite3
        import time as _t
        await uiauth.sign_up(self.ui, self.ui.server.app["ui"].cfg.db)
        ui, reg = self.ui.server.app["ui"], self.papp[REGISTRY]
        await self.send([{"role": "user", "content": "hello"}], clock=None)
        now = _t.time()
        lt = _t.localtime(now)
        month0 = _t.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
        midnight = _t.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        db = sqlite3.connect(ui.cfg.db, isolation_level=None)
        self.addCleanup(db.close)
        tenant, agent = db.execute("SELECT tenant, agent FROM requests WHERE model != '-' LIMIT 1").fetchone()
        rows = [(month0 - 10, 1.0), (now - 1, 2.0)] + ([(month0 + 10, 4.0)] if month0 < midnight else [])
        for ts, cost in rows:
            db.execute("INSERT INTO requests(ts, tenant, agent, model, status, input, output, cost_usd, billing) "
                       "VALUES(?,?,?,?,?,?,?,?,?)", (ts, tenant, agent, "m", 200, 1, 1, cost, "api"))
        sent = db.execute("SELECT SUM(cost_usd) FROM requests WHERE ts > ?", (midnight,)).fetchone()[0] - 2.0
        self.assertGreater(sent, 0)
        reg.update_connection(1, monthly_budget=50)
        ui.cfg.keep_days = 7
        reads = []
        rows_of = ui._roll_month._rows
        ui._roll_month._rows = lambda *a: (reads.append(1), rows_of(*a))[1]
        c = (await (await self.ui.get("/api/flow")).json())["connections"][0]
        self.assertAlmostEqual(c["month_spend"], sent + 2.0 + (4.0 if month0 < midnight else 0.0))
        self.assertAlmostEqual(c["budget_left"], 50 - c["month_spend"])
        n = len(reads)
        for _ in range(3):
            self.assertAlmostEqual((await (await self.ui.get("/api/flow")).json())["connections"][0]["month_spend"],
                                   c["month_spend"])
        self.assertEqual(len(reads), n)

    async def test_last_24_hours_per_hour(self):
        # "Last 24 hours · spend per hour" under the flow (9b): 24 clock hours, the current one last
        import time as _t
        await uiauth.sign_up(self.ui, self.ui.server.app["ui"].cfg.db)
        await self.send([{"role": "user", "content": "hello"}], clock=None)
        d = await (await self.ui.get("/api/flow")).json()
        hrs = d["hours"]
        self.assertEqual(len(hrs), 24)
        self.assertEqual(hrs[-1]["t"], int(_t.time() // 3600) * 3600)
        self.assertEqual([h["t"] - hrs[0]["t"] for h in hrs], [i * 3600 for i in range(24)])
        self.assertGreater(hrs[-1]["spent"], 0)
        self.assertTrue(all(h["saved"] >= 0 for h in hrs))

    async def test_job_name_in_the_snapshot(self):
        await uiauth.sign_up(self.ui, self.ui.server.app["ui"].cfg.db)
        reg = self.papp[REGISTRY]
        d = await (await self.ui.get("/api/flow")).json()
        self.assertIsNone(d["agents"][0]["job"])
        reg.update_agent(1, job_label="  reviewing   PRs ")
        d = await (await self.ui.get("/api/flow")).json()
        self.assertEqual(d["agents"][0]["job"], "reviewing PRs")

    async def test_block_and_loop_outcomes(self):
        big = [{"role": "user", "content": "x " * 6000}]   # ~6k tokens: one request passes the 5k/h cap
        await self.send(big)
        # the first request's usage is logged by the store's background writer: wait for it, as a real second request
        # a second later would (a slow Windows runner checked the second one first: CI gate 2026-10-08)
        await asyncio.to_thread(self.papp[ENGINE].store.flush)
        await self.logged(1)                             # its row is written, not only queued
        await self.send(big, clock=1001)                 # over 5000 tokens/hour -> blocked
        done = [e for e in self.drain() if e["type"] == "done"]
        self.assertEqual(done[-1]["outcome"], "blocked")
        self.assertGreater(done[-1]["saved_est"], 0)     # one request at the agent's last cost (est.)
        msgs = [{"role": "user", "content": "deploy"}]
        for i in range(6):
            msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "same"}]}]
        self.papp[REGISTRY].update_agent(1, settings={})  # remove the cap so the loop rule is what fires
        await self.send(msgs, clock=1002)
        done = [e for e in self.drain() if e["type"] == "done"]
        self.assertEqual(done[-1]["outcome"], "loop")

    async def test_snapshot_and_stream_need_sign_in(self):
        self.assertEqual((await self.ui.get("/api/flow")).status, 401)
        self.assertEqual((await self.ui.get("/api/flow/stream")).status, 401)
        await uiauth.sign_up(self.ui, self.ui.server.app["ui"].cfg.db)
        await self.send([{"role": "user", "content": "hello"}], clock=None)  # real clock: counts as today
        r = await self.ui.get("/api/flow")
        d = await r.json()
        self.assertEqual(d["agents"][0]["key"], "initech/bot")
        self.assertGreater(d["agents"][0]["spend_today"], 0)
        self.assertEqual(d["connections"][0]["name"], "Claude API")
        self.assertIn("saved_today", d["warden"])
        self.assertEqual(d["agents"][0]["unpriced"], [])
        # a model Gorilla Warden has no price for counts as $0: the dashboard says so instead of a plain total
        with mock.patch("gw.proxy.price_of", return_value=None):   # as if claude-haiku-4-5 had no price
            r = await self.proxy.post("/v1/messages", json={"model": "claude-haiku-4-5", "max_tokens": 50,
                                                            "messages": [{"role": "user", "content": "hi"}]},
                                      headers={"x-api-key": self.token, "anthropic-version": "2023-06-01"})
            self.assertEqual(r.status, 200)
        self.papp[STORE].flush()
        d = await (await self.ui.get("/api/flow")).json()
        self.assertEqual(d["agents"][0]["unpriced"], ["claude-haiku-4-5"])
        # the Warden box: sent and answered in the last minute (initech, Oct 19)
        self.assertEqual((d["warden"]["req_per_min"], d["warden"]["answered_per_min"]), (2, 2))


if __name__ == "__main__":
    unittest.main()


class LimitsHeaderTest(unittest.TestCase):
    def test_usage_headers_kept_without_anything_else(self):
        from gw.events import EventHub
        hub = EventHub()
        hub.note_limits("Claude sub", {"anthropic-ratelimit-unified-5h-utilization": "0.06",
                                       "anthropic-ratelimit-unified-7d-reset": "1791111600",
                                       "authorization": "Bearer secret", "content-type": "x"})
        kept = hub.conn_limits["Claude sub"]
        self.assertEqual(kept["anthropic-ratelimit-unified-5h-utilization"], "0.06")
        self.assertNotIn("authorization", kept)
        self.assertNotIn("content-type", kept)

    def test_api_key_rate_windows_for_the_provider_cards(self):
        # Initech, Oct 19 (beta UI list 9b): an API key's card says "% used · resets in" from the provider's headers
        from gw import providers
        from gw.events import EventHub
        hub = EventHub()
        with mock.patch("gw.events.time.time", return_value=1000.0):
            hub.note_limits("OpenAI", {"x-ratelimit-limit-requests": "500", "x-ratelimit-remaining-requests": "499",
                                       "x-ratelimit-reset-requests": "120ms", "x-ratelimit-limit-tokens": "200000",
                                       "x-ratelimit-remaining-tokens": "50000", "x-ratelimit-reset-tokens": "6m0s",
                                       "authorization": "Bearer secret", "set-cookie": "x"})
        kept = hub.conn_limits["OpenAI"]
        self.assertNotIn("authorization", kept)
        self.assertNotIn("set-cookie", kept)
        w = {x["label"]: x for x in providers.rate_windows_any(kept)}
        self.assertAlmostEqual(w["requests"]["used"], 0.002)
        self.assertAlmostEqual(w["requests"]["reset"], 1000.12)
        self.assertEqual((w["tokens"]["used"], w["tokens"]["reset"]), (0.75, 1360.0))
        hub.note_limits("Claude API", {"anthropic-ratelimit-requests-limit": "50",
                                       "anthropic-ratelimit-requests-remaining": "40",
                                       "anthropic-ratelimit-requests-reset": "2026-10-19T12:00:30Z",
                                       "anthropic-ratelimit-input-tokens-limit": "30000",
                                       "anthropic-ratelimit-input-tokens-remaining": "nan",
                                       "anthropic-ratelimit-output-tokens-limit": "0",
                                       "anthropic-ratelimit-output-tokens-remaining": "0"})
        w = providers.rate_windows_any(hub.conn_limits["Claude API"])
        self.assertEqual(w, [{"label": "requests", "used": 0.2, "reset": 1792411230.0}])   # odd ones left out
        # odd values: no window, never a crash
        for odd in ({"x-ratelimit-limit-tokens": "x", "x-ratelimit-remaining-tokens": "1"},
                    {"x-ratelimit-limit-tokens": "10", "x-ratelimit-remaining-tokens": "5",
                     "x-ratelimit-reset-tokens": "soon", "ts": 5.0}):
            self.assertIn(providers.rate_windows_any(odd), ([], [{"label": "tokens", "used": 0.5, "reset": None}]))
        # a subscription's plan windows are not rate windows
        self.assertEqual(providers.rate_windows_any({"anthropic-ratelimit-unified-5h-utilization": "0.4"}), [])

    def test_flow_log_collapses_runs_and_keeps_the_latest(self):
        from gw.ui import UI
        ev = [{"type": "start", "id": 1, "agent": "t/a"}, {"type": "done", "outcome": "ok", "agent": "t/a"}]
        ev += [{"type": "queued", "id": i, "agent": "t/a", "connection": "C", "ts": i} for i in range(50)]
        ev += [{"type": "done", "outcome": "blocked", "agent": "t/a", "reason": "limit", "ts": 60},
               {"type": "done", "outcome": "loop", "agent": "t/b", "reason": "same call", "ts": 61}]
        log = UI.flow_log(ev)
        self.assertEqual([(e["kind"], e["agent"], e["n"]) for e in log],
                         [("queued", "t/a", 50), ("blocked", "t/a", 1), ("loop", "t/b", 1)])
        self.assertEqual((log[0]["ts"], log[0]["connection"]), (49, "C"))
        near = UI.flow_log([{"type": "done", "outcome": "ok", "agent": "t/a", "ts": 1, "near": "85% used", "reason": ""},
                            {"type": "done", "outcome": "ok", "agent": "t/a", "ts": 2}])
        self.assertEqual([(e["kind"], e["reason"]) for e in near], [("near", "85% used")])
        many = [{"type": "done", "outcome": "warn", "agent": f"t/{i}", "ts": i} for i in range(20)]
        self.assertEqual([e["agent"] for e in UI.flow_log(many)], [f"t/{i}" for i in range(12, 20)])

    def test_queued_stage(self):
        from gw.events import EventHub
        hub = EventHub()
        hub.publish({"type": "start", "id": 1, "agent": "initech/a", "connection": "c"})
        hub.publish({"type": "queued", "id": 1, "agent": "initech/a"})
        self.assertEqual(hub.inflight[1]["stage"], "queued")
        hub.publish({"type": "upstream", "id": 1, "status": 200})
        self.assertEqual(hub.inflight[1]["stage"], "streaming")

    def test_plan_usage_still_relayed_after_the_clock_is_set_back(self):
        # unchanged values were relayed again only once now - last >= a minute: with the clock set back an hour,
        # a restarted dashboard got no plan usage for that hour
        from gw.events import EventHub
        hub, sent = EventHub(), []
        hub.forward = sent.append
        hd = {"anthropic-ratelimit-unified-5h-utilization": "0.06"}
        for t in (2e9, 2e9 - 3600, 2e9 - 3500):
            with mock.patch("gw.events.time.time", return_value=t):
                hub.note_limits("c", hd)
        self.assertEqual(len(sent), 3)

    def test_agent_per_session_doesnt_grow_the_hub_for_good(self):
        # an agent named per session (X-GW-Agent: session-<n>) kept an entry per name in two dicts forever
        from gw import events
        hub = events.EventHub()
        n = events.AGENTS_KEPT + 50
        for i in range(n):
            hub.publish({"type": "done", "id": i, "agent": f"initech/s{i}", "outcome": "ok", "cost": 0.01})
        hub.publish({"type": "done", "id": n, "agent": "initech/s10", "outcome": "ok", "cost": 0.02})  # seen again: kept
        self.assertLessEqual(len(hub.agent_state), events.AGENTS_KEPT)
        self.assertLessEqual(len(hub.last_cost), events.AGENTS_KEPT)
        self.assertNotIn("initech/s0", hub.agent_state)
        self.assertEqual(hub.last_cost["initech/s10"], 0.02)
        self.assertIn(f"initech/s{n - 1}", hub.agent_state)


class StreamShutdownTest(unittest.IsolatedAsyncioTestCase):
    async def test_open_dashboard_stream_ends_on_shutdown(self):
        """Stopping the service with a dashboard open took ~10 s (the live stream held shutdown)."""
        import asyncio
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "s.db"))
        Store(cfg.db).close()
        c = TestClient(TestServer(make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), EventHub())))
        await c.start_server()
        h = {"X-GW-UI": "1"}
        await uiauth.sign_up(c, cfg.db, headers=h)
        r = await c.get("/api/flow/stream")
        self.assertIn(b"hello", await r.content.readline())
        await asyncio.wait_for(c.app.shutdown(), 2)
        await asyncio.wait_for(r.content.read(), 2)       # the stream ends instead of hanging
        self.assertTrue(r.content.at_eof())
        r.release()
        await c.close()


class StalledClientTest(unittest.IsolatedAsyncioTestCase):
    """A client that keeps the connection open but stops reading held a streaming handler forever, and the
    dashboard took ~2 minutes to shut down (systemd kills it first)."""

    def _ui(self, hub=None):
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "s.db"))
        Store(cfg.db).close()
        app = make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), hub)
        app["ui"].STREAM_WRITE_S = 0.5
        return app

    async def test_live_stream_to_a_client_that_stopped_reading(self):
        import socket
        import time
        from aiohttp import web
        from gw.events import EventHub
        hub = EventHub()
        runner = web.AppRunner(self._ui(hub), access_log=None, keepalive_timeout=75)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        c = TestClient(TestServer(web.Application()))   # only for its client session
        await c.start_server()
        db = runner.app["ui"].cfg.db
        r = await c.session.post(f"http://127.0.0.1:{port}/api/setup", headers={"X-GW-UI": "1"},
                                 json={"password": "long-enough-1", "setup_token": uiauth.setup_token(db)})
        token = (await r.json())["token"]
        await c.close()
        sk = socket.socket()
        sk.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sk.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sk, ("127.0.0.1", port))
        sk.sendall(f"GET /api/flow/stream HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\n\r\n".encode())
        await asyncio.sleep(0.3)
        try:
            self.assertIn(b" 200 ", sk.recv(300).split(b"\r\n")[0])
            name = "initech/" + "x" * 4000    # then never read: the server's send buffer fills
            for i in range(3000):
                hub.publish({"type": "done", "id": i, "agent": name, "outcome": "ok", "status": 200})
                if i % 100 == 0:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(1.5)
            t = time.monotonic()
            await asyncio.wait_for(runner.cleanup(), 10)
            self.assertLess(time.monotonic() - t, 5)
        finally:
            sk.close()

    async def test_a_slow_client_that_is_reading_is_not_cut_off(self):
        """The limit is per slice, not per write: a 5000-row CSV chunk (~1 MB) on a slow link took longer than
        the limit as one write and the export was cut off."""
        ui = self._ui()["ui"]
        got = []

        class Slow:     # drains at 256 KB/s
            async def write(self, data):
                await asyncio.sleep(len(data) / 262144)
                got.append(len(data))
        request = mock.Mock()
        await ui._write(request, Slow(), b"x" * 300000)          # 1.1 s in all, over the 0.5 s limit
        self.assertEqual(sum(got), 300000)
        request.transport.abort.assert_not_called()

    async def test_csv_export_to_a_client_that_stopped_reading(self):
        import aiohttp
        from aiohttp import web
        c = TestClient(TestServer(self._ui()))
        await c.start_server()
        await uiauth.sign_up(c, c.server.app["ui"].cfg.db)

        async def stuck(resp, data):
            await asyncio.sleep(3600)
        try:
            with mock.patch.object(web.StreamResponse, "write", stuck):
                with self.assertRaises(aiohttp.ClientError):    # the server drops the connection instead of hanging
                    r = await asyncio.wait_for(c.get("/api/export.csv"), 5)
                    await asyncio.wait_for(r.read(), 5)
        finally:
            await c.close()


class PlanUsageTest(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_shown_as_plan_use_not_dollars(self):
        """The initech: subscription traffic shows as usage against the plan's limits; API-key traffic shows dollars."""
        from gw import providers
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        hdr = {"anthropic-ratelimit-unified-5h-utilization": "0.37", "anthropic-ratelimit-unified-5h-reset": "1791111600",
               "anthropic-ratelimit-unified-7d-utilization": "63", "x-api-key": "fake-never-kept"}
        w = providers.plan_windows_any(providers.plan_usage_any(hdr))
        self.assertEqual([(x["label"], round(x["used"], 2)) for x in w], [("5-hour window", 0.37), ("week", 0.63)])
        self.assertEqual(w[0]["reset"], 1791111600.0)
        self.assertEqual(providers.plan_windows_any({}), [])
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "p.db"))
        Store(cfg.db).close()
        hub = EventHub()
        c = TestClient(TestServer(make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), hub)))
        await c.start_server()
        await uiauth.sign_up(c, c.server.app["ui"].cfg.db)
        tiles = (await (await c.get("/api/live")).json())["tiles"]
        self.assertIsNone(tiles["plan"])
        self.assertNotIn("sub_usd_equiv", tiles)
        hub.note_limits("Subscription login", hdr)
        tiles = (await (await c.get("/api/live")).json())["tiles"]
        self.assertEqual((tiles["plan"]["label"], round(tiles["plan"]["used"], 2)), ("week", 0.63))
        self.assertNotIn("fake-never-kept", json.dumps(hub.conn_limits))
        await c.close()


class EventIdsAndStallsTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_workers_never_share_an_event_id(self):
        # each proxy worker has its own hub; the dashboard merges their events by id
        from gw.events import EventHub
        a, b = EventHub(), EventHub()
        ids_a = {a.next_id() for _ in range(1000)}
        ids_b = {b.next_id() for _ in range(1000)}
        self.assertFalse(ids_a & ids_b)
        self.assertLess(max(ids_a | ids_b), 2 ** 53)   # exact in JavaScript

    async def test_in_flight_entries_whose_done_was_lost_are_dropped(self):
        """Before, an in-flight entry whose "done" never reached the dashboard (a relay batch lost, a worker
        restarted mid-request) stayed for the dashboard's lifetime (long-uptime review, 2026-10-06)."""
        import asyncio
        import time
        from gw.events import EventHub, EventRelay, WORKER_GONE_S
        worker, dash = EventHub(), EventHub()
        relay = EventRelay("http://dash/relay", "s", worker)
        worker.forward = relay.push
        q = dash.subscribe()

        class Post:   # stands in for the aiohttp session: delivers the batch to the dashboard's hub
            def __init__(self, batch):
                self.batch = batch

            async def __aenter__(self):
                for ev in self.batch:
                    dash.publish(ev)
                return self

            async def __aexit__(self, *a):
                return False

            async def read(self):
                return b""

        class Session:
            def post(self, url, json, headers, timeout):
                return Post(json)

        for i in (1, 2):
            worker.publish({"type": "start", "id": i, "agent": "initech/a", "connection": "c"})
        dash_batch = list(relay.buf)            # the starts reach the dashboard ...
        worker.publish({"type": "done", "id": 1, "agent": "initech/a", "status": 200, "outcome": "ok"})
        relay.buf = []                          # ... the batch with the "done" is lost
        for ev in dash_batch:
            dash.publish(ev)
        self.assertEqual(len(dash.live_inflight()), 2)
        task = asyncio.create_task(relay.run(Session()))
        await asyncio.sleep(0.2)                # the first heartbeat goes out at once
        task.cancel()
        self.assertEqual([f["agent"] for f in dash.live_inflight()], ["initech/a"])
        self.assertIn(1, [e["id"] for e in [q.get_nowait() for _ in range(q.qsize())] if e["type"] == "dropped"])
        # the worker goes silent (crashed or restarted): its requests are dropped too
        for w in dash._workers:
            dash._workers[w] = time.monotonic() - WORKER_GONE_S - 1
        self.assertEqual(dash.live_inflight(), [])

    async def test_a_stalled_tab_is_told_to_reconnect(self):
        from gw.events import EventHub
        hub = EventHub()
        q = hub.subscribe()
        for i in range(1001):
            hub.publish({"type": "upstream", "id": i})
        self.assertEqual(q.qsize(), 1)
        self.assertIsNone(q.get_nowait())       # ends its stream; the browser reconnects and reloads

    async def test_an_internal_error_still_ends_the_request_on_the_dashboard(self):
        import sqlite3
        from unittest import mock
        from aiohttp.test_utils import TestClient, TestServer
        from gw.proxy import ENGINE, make_app as proxy_app
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": "http://127.0.0.1:9", "anthropic": "http://127.0.0.1:9"})
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        engine = client.server.app[ENGINE]
        with mock.patch.object(engine, "_guard", side_effect=RuntimeError("bug")):
            r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": "Bearer fake-x"},
                                  json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 500)
        self.assertEqual(engine.hub.inflight, {})
        self.assertEqual(engine.hub.recent[-1]["type"], "done")
        engine.store.flush()
        row = sqlite3.connect(cfg.db).execute("SELECT status, error FROM requests").fetchone()
        self.assertEqual(row, (500, "internal error: RuntimeError"))


class LiveRequestKindsTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_failures_are_not_shown_as_blocks(self):
        """A refused key or an unreachable provider is "failed", not "blocked or stopped" (a limit)."""
        import time
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "p.db"))
        st = Store(cfg.db)
        now = time.time()
        for status, rules in ((200, ""), (429, "blocked:agent_tokens_per_hour"), (400, "loop_halt"),
                              (401, ""), (502, "")):
            st.log({"ts": now - 5, "tenant": "initech", "agent": "a", "job": "-", "model": "m", "status": status,
                    "rules": rules, "input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0})
        st.flush()
        st.close()
        c = TestClient(TestServer(make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), EventHub())))
        await c.start_server()
        await uiauth.sign_up(c, c.server.app["ui"].cfg.db)
        req = (await (await c.get("/api/live")).json())["requests"]
        self.assertEqual((sum(req["ok"]), sum(req["blocked"]), sum(req["failed"])), (1, 2, 2))
        await c.close()

    async def test_agent_row_says_its_last_request_failed(self):
        import time
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "p.db"))
        st = Store(cfg.db)
        now = time.time()
        row = {"tenant": "initech", "job": "-", "model": "m", "rules": "", "input": 0, "cache_read": 0,
               "cache_write": 0, "output": 0, "cost_usd": 0}
        st.log({**row, "ts": now - 9, "agent": "bad", "status": 401, "error": "upstream 401: invalid x-api-key"})
        st.log({**row, "ts": now - 9, "agent": "fixed", "status": 401, "error": "upstream 401: invalid x-api-key"})
        st.log({**row, "ts": now - 5, "agent": "fixed", "status": 200})
        st.log({**row, "ts": now - 5, "agent": "cut", "status": 502,
                "error": "upstream stream ended before the answer was finished"})
        st.log({**row, "ts": now - 5, "agent": "overloaded", "status": 502, "error": "upstream error in stream: Overloaded"})
        st.flush()
        st.close()
        c = TestClient(TestServer(make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), EventHub())))
        await c.start_server()
        await uiauth.sign_up(c, c.server.app["ui"].cfg.db)
        agents = {a["key"]: a for a in (await (await c.get("/api/flow")).json())["agents"]}
        self.assertEqual(agents["initech/bad"]["problem"], "failed")
        self.assertEqual(agents["initech/bad"]["problem_text"], "the provider answered 401: invalid x-api-key")
        self.assertIsNone(agents["initech/fixed"]["problem"])           # a later request got through
        self.assertEqual(agents["initech/cut"]["problem_text"], "the provider's stream ended before the answer was finished")
        self.assertEqual(agents["initech/overloaded"]["problem_text"], "the provider reported an error in stream: Overloaded")
        await c.close()


class DashboardNumbersTest(unittest.TestCase):
    """The dashboard's numbers match what happened (review of 2026-10-06): each test fails on the old code."""
    PLAN = {"anthropic-ratelimit-unified-5h-utilization": "0.42", "anthropic-ratelimit-unified-5h-reset": "1791111600"}

    def setUp(self):
        import time
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.store import Store
        from gw.ui import UI
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "n.db"))
        self.store = Store(self.cfg.db)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.hub = EventHub()
        self.ui = UI(self.cfg, self.reg, self.hub)
        self.now = int(time.time() // 60) * 60 + 30.0   # mid-minute, today

    def tearDown(self):
        self.store.close()

    def log(self, ts, agent="bot", model="claude-sonnet-5-5", status=200, cost=0.003, baseline=None, rules="",
            billing="api", tokens=1100, **extra):
        self.store.log({"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": "", "model": model,
                        "status": status, "input": tokens, "cache_read": 0, "cache_write": 0, "output": 0,
                        "cost_usd": cost, "baseline_usd": cost if baseline is None else baseline, "rules": rules,
                        "billing": billing, **extra})
        self.store.flush()

    def test_plan_usage_reaches_a_separate_dashboard_process(self):
        """The supervisor runs the dashboard in its own process: plan usage reached it only with --workers 0."""
        from gw.events import EventHub
        worker = EventHub()
        sent = []
        worker.forward = lambda ev: (sent.append(ev), self.hub.publish(json.loads(json.dumps(ev))))
        worker.note_limits("Claude sub", {**self.PLAN, "authorization": "Bearer fake-secret", "x-api-key": "fake-k"})
        self.assertEqual(self.ui.live_data(self.now)["tiles"]["plan"]["used"], 0.42)
        self.assertEqual(self.hub.conn_limits["Claude sub"]["anthropic-ratelimit-unified-5h-utilization"], "0.42")
        self.assertNotIn("fake-", json.dumps(sent) + json.dumps(self.hub.conn_limits))
        self.assertEqual(list(self.hub.recent), [])        # not a request event: browsers aren't sent it
        worker.note_limits("Claude sub", self.PLAN)         # unchanged within the minute: not sent again
        self.assertEqual(len(sent), 1)
        worker.note_limits("Claude sub", {**self.PLAN, "anthropic-ratelimit-unified-5h-utilization": "0.5"})
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.ui.live_data(self.now)["tiles"]["plan"]["used"], 0.5)

    def test_rows_stamped_after_now_dont_break_the_live_view(self):
        """A row logged before the wall clock went back (a later minute than now) made /api/live a 500."""
        self.log(self.now - 30)
        self.log(self.now + 90)
        d = self.ui.live_data(self.now)
        self.assertEqual(sum(d["requests"]["ok"]), 1)
        self.assertEqual(sum(d["series"][0]["tokens"]), 1100)

    def test_bloat_removed_counts_answered_requests_only(self):
        """A block's or loop stop's avoided spend counted as bloat removed by trimming and caching."""
        self.log(self.now - 5, cost=0.002, baseline=0.003)                                    # trimmed: $0.001
        self.log(self.now - 4, status=429, cost=0.0, baseline=0.003, rules="blocked:agent_tokens_per_hour")
        self.log(self.now - 3, status=400, cost=0.0, baseline=0.03, rules="loop_halt")
        self.assertAlmostEqual(self.ui.live_data(self.now)["tiles"]["saved_usd"], 0.001)
        w = self.ui.flow_data(self.now)["warden"]
        self.assertAlmostEqual(w["saved_today"], 0.001)
        self.assertAlmostEqual(w["avoided_today"], 0.033)

    def test_interrupted_or_failed_trimmed_requests_are_not_spend_avoided(self):
        """Probe round 16: a trimmed request the agent cancelled (499) or the provider cut (502) has a list price
        above its cost; the card and savings box counted that as spend avoided "by 0 loop stops and 0 blocks",
        which gw.report (refusals only) doesn't. The live view added it to saved today too."""
        self.log(self.now - 5, status=499, cost=0.02, baseline=0.05, rules="trim:3")
        self.log(self.now - 4, status=502, cost=0.01, baseline=0.03, rules="trim:2")
        self.log(self.now - 3, status=429, cost=0.0, baseline=0.004, rules="blocked:agent_tokens_per_hour")
        self.assertAlmostEqual(self.ui.flow_data(self.now)["warden"]["avoided_today"], 0.004)
        self.assertAlmostEqual(self.ui.savings_data(1, self.now)["avoided"]["usd"], 0.004)
        with open(os.path.join(os.path.dirname(__file__), "..", "gw", "static", "app.js"), encoding="utf-8") as f:
            self.assertIn('ev.saved_est > 0 && ev.outcome !== "error") d.warden.saved_today', f.read())

    def test_agent_on_its_own_subscription_login_shows_no_dollars(self):
        """A registered agent with no connection (Claude Code on its subscription) showed API-equivalent dollars."""
        self.reg.add_agent("initech", "t", "cc", None, {})
        self.reg.add_agent("initech", "t", "bot", None, {})
        for i in range(3):
            self.log(self.now - 10 + i, agent="cc", billing="subscription")
        self.log(self.now - 5, agent="bot")
        fd = self.ui.flow_data(self.now)
        rows = {a["key"]: a for a in fd["agents"]}
        self.assertEqual(rows["initech/cc"]["kind"], "subscription")
        # its traffic shows under a connection, not "No connections yet" (the initech's Sandbox test, #12)
        self.assertEqual(rows["initech/cc"]["connection"], "Subscription login")
        self.assertIn("Subscription login", {c["name"] for c in fd["connections"]})
        self.assertEqual(rows["initech/cc"]["spend_today"], 0)
        self.assertEqual(rows["initech/cc"]["tokens_today"], 3300)
        self.assertEqual(rows["initech/bot"]["kind"], "api")
        self.assertAlmostEqual(rows["initech/bot"]["spend_today"], 0.003)

    def test_subscription_use_never_fills_a_dollar_cap(self):
        """The initech's Sandbox test (#16): a subscription agent showed $0.60 of its $20/day budget with $0 API spend.
        Dollar limits count API-billed spend only; tokens count for both."""
        from gw.store import window
        self.log(self.now - 10, agent="cc", billing="subscription", cost=0.6)
        self.log(self.now - 5, agent="bot", cost=0.003)
        tok, usd, _ = window(self.ui.db, "initech", "cc", self.now - 3600, self.now)
        self.assertEqual((tok, usd), (1100, 0.0))
        tok, usd, _ = window(self.ui.db, "initech", None, self.now - 3600, self.now)
        self.assertEqual(tok, 2200)
        self.assertAlmostEqual(usd, 0.003)

    def test_top_tokens_card_matches_the_agent_cards(self):
        """The initech's Sandbox test (#14): the top card said 136k tokens, the agent card and chart about 67.5k. The top
        card counted the last 24 h, the agent card since midnight; both count today now."""
        import time
        lt = time.localtime(self.now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        self.reg.add_agent("initech", "t", "cc", None, {})
        self.log(midnight - 120, agent="cc", billing="subscription")     # yesterday evening
        self.log(self.now - 10, agent="cc", billing="subscription")
        self.log(self.now - 5, agent="bot")
        tiles = self.ui.live_data(self.now)["tiles"]
        cards = {a["key"]: a["tokens_today"] for a in self.ui.flow_data(self.now)["agents"]}
        self.assertEqual(tiles["tokens"], sum(cards.values()))
        self.assertEqual(tiles["tokens"], 2200)

    def test_limit_events_are_the_last_24_hours_past_midnight(self):
        """"Recent limit events" says last 24 hours, as the day limits count: since the tiles switched to today
        it counted from local midnight too, so at 00:30 a block from 23:50 that still holds was gone (round 32a)."""
        import time
        lt = time.localtime(self.now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))   # this machine's zone
        now = midnight + 1800
        self.log(midnight - 600, status=429, cost=0.0, rules="blocked:agent_usd_per_day")        # 23:50
        self.log(now - 25 * 3600, status=429, cost=0.0, rules="blocked:agent_usd_per_day")       # over a day ago
        live = self.ui.live_data(now)
        self.assertEqual([e["ts"] for e in live["events"]], [midnight - 600])
        self.assertEqual(live["tiles"]["blocks"], 0)            # the top cards still count today
        with open(os.path.join(os.path.dirname(__file__), "..", "gw", "static", "index.html"), encoding="utf-8") as f:
            self.assertIn("Warnings, blocks and stopped loops from the last 24 hours.", f.read())
        with open(os.path.join(os.path.dirname(__file__), "..", "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        # the subscription card's list is the last 24 h too (_subscriptions): it said "today"
        self.assertNotIn("In use today by", js)
        self.assertNotIn("agent(s) today", js)

    def test_tenant_with_a_slash_keeps_its_numbers(self):
        """A tenant sent in X-GW-Tenant may contain "/": its card was split at the wrong "/" and showed $0 and
        no tokens (probe round 18)."""
        self.log(self.now - 5, agent="bot", tenant="acme/eu", cost=0.003)
        rows = {a["key"]: a for a in self.ui.flow_data(self.now)["agents"]}
        self.assertEqual(rows["acme/eu/bot"]["tokens_today"], 1100)
        self.assertAlmostEqual(rows["acme/eu/bot"]["spend_today"], 0.003)

    def test_nothing_saved_says_why(self):
        """#17: '$0.00 saved today (est.)' with no reason looked broken."""
        self.assertEqual(self.ui.flow_data(self.now)["warden"]["saved_note"], "No answered requests yet today.")
        self.log(self.now - 20, agent="cc", billing="subscription", cost=0.2)
        self.log(self.now - 10, agent="cc", billing="subscription", cost=0.2, status=400, rules="loop_halt")
        self.assertEqual(self.ui.live_data(self.now)["tiles"]["saved_note"], "subscription: not modified")  # tile
        note = self.ui.flow_data(self.now)["warden"]["saved_note"]
        self.assertIn("Subscription traffic: monitored and guarded, not modified", note)
        self.assertIn("1 loop stopped", note)
        self.log(self.now - 5, agent="bot")
        self.assertIn("switched off in the settings", self.ui.flow_data(self.now)["warden"]["saved_note"])
        self.cfg.trim = True
        self.assertIn("Nothing to trim", self.ui.flow_data(self.now)["warden"]["saved_note"])
        self.log(self.now - 4, agent="bot", cost=0.01, baseline=0.05)
        self.assertIsNone(self.ui.flow_data(self.now)["warden"]["saved_note"])

    def test_savings_box_by_source(self):
        """Savings box (plan D, #18): saved = list price - billed per source; avoided and subscription apart."""
        sonnet = "claude-sonnet-5-5"
        self.log(self.now - 50, cost=0.0, baseline=0.04, cache_hit=1, orig_model=sonnet)        # cache: 0.04
        self.log(self.now - 40, cost=0.03, baseline=0.05, rules="trim:3", orig_model=sonnet)     # trim: 0.02
        self.log(self.now - 35, cost=0.0125, baseline=0.01, rules="markers:system", orig_model=sonnet)  # -0.0025
        self.log(self.now - 30, model="claude-haiku-4-5", cost=0.01, baseline=0.03, orig_model=sonnet,
                 rules="routed:claude-haiku-4-5")                                                  # route 0.02
        self.log(self.now - 20, cost=0.01, orig_model=sonnet)                                     # nothing saved
        self.log(self.now - 19, model=sonnet + "-20260901", cost=0.01, orig_model=sonnet)         # dated: not routed
        self.log(self.now - 10, status=400, cost=0.0, baseline=0.3, rules="loop_halt", orig_model=sonnet)
        self.log(self.now - 9, status=429, cost=0.0, baseline=0.01, rules="blocked:tokens_hour", orig_model=sonnet)
        self.log(self.now - 8, agent="cc", billing="subscription", cost=0.5, tokens=5000)
        self.log(self.now - 7, agent="cc", billing="subscription", status=400, rules="loop_halt")
        self.log(self.now - 3 * 86400, cost=0.0, baseline=9.0, cache_hit=1)                       # outside 1 day
        d = self.ui.savings_data(1, self.now)
        by = {x["key"]: x for x in d["api"]["sources"]}
        self.assertAlmostEqual(by["cache"]["saved_usd"], 0.04)
        self.assertAlmostEqual(by["trim"]["saved_usd"], 0.0175)
        self.assertEqual(by["trim"]["requests"], 2)
        self.assertAlmostEqual(by["route"]["saved_usd"], 0.02)
        self.assertEqual(by["other"]["requests"], 2)      # nothing taken off: shown, so the table adds up
        self.assertEqual(by["other"]["saved_usd"], 0)
        self.assertEqual(sum(x["requests"] for x in d["api"]["sources"]), d["api"]["requests"])
        self.assertEqual(by["route"]["requests"], 1)
        self.assertEqual(d["api"]["requests"], 6)
        self.assertAlmostEqual(d["api"]["saved_usd"], 0.0775)
        self.assertAlmostEqual(d["api"]["pct"], round(100 * 0.0775 / 0.15, 1))
        self.assertEqual((d["avoided"]["loops"], d["avoided"]["blocks"]), (2, 1))   # subscription loop too
        self.assertAlmostEqual(d["avoided"]["usd"], 0.31)
        self.assertAlmostEqual(self.ui.flow_data(self.now)["warden"]["avoided_today"], 0.31)   # same as the card
        self.assertEqual((d["subscription"]["requests"], d["subscription"]["loops"]), (2, 1))
        self.assertEqual(d["subscription"]["tokens"], 5000 + 1100)
        self.assertAlmostEqual(self.ui.savings_data(7, self.now)["api"]["saved_usd"], 9.0775)
        empty = self.ui.savings_data(1, self.now - 30 * 86400)
        self.assertIsNone(empty["api"]["pct"])

    def test_savings_counted_the_same_on_box_tile_and_flow_card(self):
        """Review: the flow card clamped each request at 0 ($0.04) while the tile and box summed ($0.0375)."""
        self.log(self.now - 50, cost=0.0, baseline=0.04, cache_hit=1)
        self.log(self.now - 40, cost=0.0125, baseline=0.01, rules="markers:system")
        self.log(self.now - 30, cost=0.03, baseline=0.01, rules="trim:1,route_rejected:claude-haiku-4-5")
        box = self.ui.savings_data(1, self.now)
        self.assertAlmostEqual(box["api"]["saved_usd"], 0.0175)
        self.assertAlmostEqual(self.ui.live_data(self.now)["tiles"]["saved_usd"], 0.0175)
        self.assertAlmostEqual(self.ui.flow_data(self.now)["warden"]["saved_today"], 0.0175)
        by = {x["key"]: x for x in box["api"]["sources"]}
        self.assertAlmostEqual(by["route"]["saved_usd"], -0.02)    # a rejected routing attempt is routing's cost
        self.assertAlmostEqual(by["trim"]["saved_usd"], -0.0025)

    def test_refused_model_less_requests_are_counted(self):
        """A blocked file upload or an unreachable pass-through call (model '-') was left out of the tiles and chart."""
        self.log(self.now - 5, model="-", status=429, cost=0.0, tokens=0,
                 rules="passthrough:/v1/files,blocked:agent_tokens_per_hour")
        self.log(self.now - 4, model="-", status=502, cost=0.0, rules="passthrough:/v1/models", tokens=0)
        self.log(self.now - 3, model="-", status=200, cost=0.0, rules="passthrough:/v1/models", tokens=0)
        d = self.ui.live_data(self.now)
        self.assertEqual((d["tiles"]["blocks"], d["tiles"]["requests"]), (1, 2))   # the answered model list isn't shown
        self.assertEqual((sum(d["requests"]["blocked"]), sum(d["requests"]["failed"])), (1, 1))

    def test_a_path_with_blocked_in_it_is_no_block(self):
        """Review (Oct 20): the events list and the agent row matched "blocked:" anywhere in the rules, so a
        pass-through path the agent chose showed an answered request as a block."""
        self.reg.add_agent("initech", "t", "bot", None, {})
        self.log(self.now - 20, model="-", rules="passthrough:/v1/files/blocked:x,loop_halt_x", tokens=0)
        d = self.ui.live_data(self.now)
        self.assertEqual(d["events"], [])
        row = [a for a in self.ui.flow_data(self.now)["agents"] if a["name"] == "bot"]
        self.assertEqual([a["problem"] for a in row], [None])
        self.log(self.now - 10, status=429, rules="passthrough:/v1/files/blocked:x,blocked:agent_tokens_per_hour")
        self.assertEqual([e["kind"] for e in self.ui.live_data(self.now)["events"]], ["block"])
        row = [a for a in self.ui.flow_data(self.now)["agents"] if a["name"] == "bot"]
        self.assertEqual([a["problem"] for a in row], ["blocked"])

    def test_rule_kind(self):
        from gw.guard import rule_kind
        self.assertEqual([rule_kind(r) for r in ("loop_halt", "trim:1,blocked:budget_in_flight",
                                                  "limit_warn:agent_usd_per_day", "passthrough:/a/blocked:b",
                                                  "passthrough:/loop_halt", "", None)],
                         ["loop", "block", "warn", None, None, None, None])
        self.assertEqual([rule_kind(r) for r in ("trim:1,near_limit", "near_limit,limit_warn:x", "blocked:x,near_limit",
                                                  "passthrough:/near_limit")], ["near", "warn", "block", None])

    def test_nearing_is_a_warning_on_the_dashboard(self):
        """80% of a limit set to stop (initech, Nov 1): counted in the Warnings tile, listed in the events and on the
        agent's row as nearing, in plain words."""
        from gw.guard import event_words
        line = "agent initech/bot used 85% of the 1-hour token limit (850 of 1,000 tokens in the last hour)"
        self.assertEqual(event_words("trim:1,near_limit", "nearing: " + line), line + "; not stopped yet")
        self.assertEqual(event_words("near_limit", "agent hung up"), "nearing a limit set to stop (agent hung up)")
        self.log(self.now - 20)
        self.log(self.now - 10, rules="trim:1,near_limit", error="nearing: " + line)
        d = self.ui.live_data(self.now)
        self.assertEqual(d["tiles"]["warnings"], 1)
        self.assertEqual([(e["kind"], e["text"]) for e in d["events"]], [("near", line + "; not stopped yet")])
        row = [a for a in self.ui.flow_data(self.now)["agents"] if a["name"] == "bot"]
        self.assertEqual([(a["problem"], a["problem_text"]) for a in row], [("near", line + "; not stopped yet")])

    def test_meter_reads_what_the_limit_counts(self):
        """The hour meter counted exactly 3600 s back; the limit counts whole minutes, so it read 0% while blocking."""
        self.reg.add_agent("initech", "t", "bot", None, {"on_limit": "block", "max_tokens_per_hour": 1000})
        t0 = (int(self.now // 60) - 60) * 60 + 5      # in the minute that holds now - 3600, but > 3600 s ago
        self.log(t0)
        self.assertEqual(self.store.window("initech", "bot", self.now - 3600, self.now)[0], 1100)   # the limit's count
        lim = self.ui.live_data(self.now)["meters"][0]["limits"][0]
        self.assertEqual((lim["label"], lim["used"]), ("tokens/hour", 1100))
