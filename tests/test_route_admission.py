# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A rejected routing attempt (cheaper model first) and the original-model request that follows are two provider
requests: each is admitted and settled on its own. Before, the second reused the first one's ticket, so fair share
never saw it, and the attempt's tokens were never settled."""
import asyncio
import os
import tempfile
import time
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, make_app as proxy_app


def answer(model: str, finish: str, prompt: int) -> dict:
    return {"id": "c", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": 3}}


class RouteAdmissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_admitted_separately(self):
        models = []

        async def provider(r):
            m = (await r.json())["model"]
            models.append(m)
            # the cheaper model runs out of room: the routing attempt is rejected
            return web.json_response(answer(m, "length", 700) if m == "gpt-5-mini" else answer(m, "stop", 500))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, routing=True,
                            upstreams={"openai": f"http://127.0.0.1:{up.port}", "anthropic": f"http://127.0.0.1:{up.port}"},
                            agents={"initech/a": config.AgentCfg(routing="always")})
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        engine = client.server.app[ENGINE]
        admitted, settled = [], []
        admit, settle = engine.adm.admit, engine.adm.settle

        accounts = []

        async def counting_admit(*a, **kw):
            r = await admit(*a, **kw)
            admitted.append(r.get("ticket"))
            accounts.append(a[0])
            return r

        async def counting_settle(ticket, counted, *a, **kw):
            settled.append((ticket, counted))
            return await settle(ticket, counted, *a, **kw)
        engine.adm.admit, engine.adm.settle = counting_admit, counting_settle
        r = await client.post("/t/initech/team/a/v1/chat/completions", headers={"Authorization": "Bearer fake-route-1"},
                              json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)
        await asyncio.sleep(0.1)
        self.assertEqual(models, ["gpt-5-mini", "gpt-5"])
        self.assertEqual(len(admitted), 2)
        self.assertNotEqual(admitted[0], admitted[1])
        self.assertEqual(sorted(settled), sorted([(admitted[0], 700), (admitted[1], 500)]))
        # providers meter each model separately: the two models are two rate-limit buckets on one key
        self.assertNotEqual(accounts[0], accounts[1])

    async def test_agent_hanging_up_while_queued_is_never_sent(self):
        from tests.test_upstream_errors import ProductionServer
        calls = []

        async def provider(r):
            calls.append(1)
            return web.json_response(answer("gpt-5", "stop", 5))
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        db = os.path.join(tempfile.mkdtemp(), "t.db")
        cfg = config.Config(db=db, test_mode=True,
                            upstreams={"openai": f"http://127.0.0.1:{up.port}", "anthropic": f"http://127.0.0.1:{up.port}"})
        client = TestClient(ProductionServer(proxy_app(cfg)))   # as gw.app runs it: no handler cancellation
        await client.start_server()
        self.addAsyncCleanup(client.close)
        engine = client.server.app[ENGINE]
        release = asyncio.Event()
        real_admit = engine.adm.admit

        async def queued(*a, **kw):          # the team's share is full: queued until released
            await release.wait()
            return await real_admit(*a, **kw)
        engine.adm.admit = queued
        t0 = time.perf_counter()
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(client.post("/t/initech/team/a/v1/chat/completions",
                                               headers={"Authorization": "Bearer fake-queue-1"},
                                               json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]}),
                                   timeout=0.5)                 # the agent gives up (Esc, SDK timeout)
        await asyncio.sleep(0.6)
        t_release = time.perf_counter()
        release.set()                                           # its turn comes
        await asyncio.sleep(0.3)
        self.assertEqual(calls, [])                             # nobody waits for it: not sent, not billed
        engine.store.flush()
        import sqlite3
        c = sqlite3.connect(db)
        self.addCleanup(c.close)
        (status, error, rules), = c.execute("SELECT status, error, rules FROM requests").fetchall()
        # logged as a hang-up in the queue, with how long it was held: a report can tell it was Warden's wait
        self.assertEqual((status, error), (499, "agent closed the connection while held in the queue"))
        held = [float(x.split(":", 1)[1]) for x in rules.split(",") if x.startswith("queued:")]
        self.assertEqual(len(held), 1)
        self.assertGreaterEqual(held[0], 0.4)
        # the hang-up was seen while still queued (nothing sent), so before the release: bounded by this test's
        # own clock, not a fixed figure (a busy Windows runner once stretched these sleeps to 5.5 s)
        self.assertLess(held[0], t_release - t0 + 0.01)


if __name__ == "__main__":
    unittest.main()
