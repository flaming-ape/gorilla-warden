# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A finished request's budget hold counts its actual cost until its log row is committed (Nov 3).

Before, the hold kept the estimate made before sending until the row was written. A check made in between (the
agent's next request, back to back, or another agent of the same team) saw neither the row nor the actual cost, so
when the provider billed far more than the estimate (an input the estimate can't see), a block-mode limit let request
after request through while the log writer was behind: in a probe, 10 sequential requests on a $0.10 limit, $0.55."""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import admission, config
from gw.proxy import STORE, make_app as proxy_app

KEY = "fake-finish-hold-key"
BILLED = 100_000      # input tokens the provider bills for a two-word question


def big_bill_upstream() -> web.Application:
    async def messages(r):
        await r.read()
        return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
                                  "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                  "usage": {"input_tokens": BILLED, "output_tokens": 5}})
    app = web.Application()
    app.router.add_post("/v1/messages", messages)
    return app


class FinishHoldBase(unittest.IsolatedAsyncioTestCase):
    async def start(self, env=None):
        up_srv = TestServer(big_bill_upstream())
        await up_srv.start_server()
        self.addAsyncCleanup(up_srv.close)
        up = f"http://127.0.0.1:{up_srv.port}"
        db = os.path.join(tempfile.mkdtemp(), "t.db")
        with mock.patch.dict(os.environ, env or {}):
            cfg = config.Config(db=db, test_mode=True, upstreams={"openai": up, "anthropic": up},
                                exact_cache=False, cache_markers=False)
            # one billed request (100,005 tokens) fills the hour's limit; the estimate before sending is ~30 tokens
            cfg.agents = {"initech/b": config.AgentCfg(on_limit="block", max_tokens_per_hour=BILLED)}
            app = proxy_app(cfg)
            self.client = TestClient(TestServer(app))
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        st = app[STORE]
        # the log writer is behind: rows aren't committed (nor counted by the logged-usage check) until let go
        self.kept, real = [], st.log
        st.log = lambda row, on_written=None, begun=None: self.kept.append((row, on_written, begun))
        self.addCleanup(lambda: [real(r, w, begun=b) for r, w, b in self.kept])

    async def ask(self, i):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 5, "messages": [{"role": "user", "content": f"hi {i}"}]}
        r = await self.client.post("/t/initech/team/b/v1/messages", json=body, headers={"x-api-key": KEY})
        return r.status, await r.read()


class InProcessAdmissionTest(FinishHoldBase):
    async def test_next_request_sees_the_finished_ones_actual_cost(self):
        await self.start()
        self.assertEqual((await self.ask(0))[0], 200)
        status, body = await self.ask(1)
        self.assertEqual(status, 429, body[:300])        # was 200, and so on for every request after
        self.assertIn(b"in flight", body)
        self.assertEqual(len(self.kept), 2)              # the refused one is logged too, nothing was written


class SharedAdmissionTest(FinishHoldBase):
    async def test_shared_process_gets_the_actual_cost(self):
        adm = admission.Admission()
        asrv = TestServer(admission.make_admission_app(adm, "x"))
        await asrv.start_server()
        self.addAsyncCleanup(asrv.close)
        await self.start({"GW_ADMISSION": f"http://127.0.0.1:{asrv.port}", "GW_RELAY_SECRET": "x",
                          "GW_WORKERS": "1"})
        self.assertEqual((await self.ask(0))[0], 200)
        for _ in range(100):      # sent to the shared process right after the answer
            held = list(adm.inflight.get("agent:initech:b:hour", {}).values())
            if held and held[0][1] == BILLED + 5:
                break
            await asyncio.sleep(0.02)
        self.assertEqual([h[1] for h in held], [BILLED + 5])
        self.assertEqual((await self.ask(1))[0], 429)


class AdmissionFinishTest(unittest.TestCase):
    def test_finish_sets_the_actual_cost_and_never_adds_a_released_hold_back(self):
        adm = admission.Admission()
        scopes = {"agent:t:a:hour": {"usd": 1.0, "tokens": None}}
        rid = adm.reserve(scopes, 0.01, 10)["reservation"]
        adm.finish(rid, list(scopes), 0.5, 900)
        self.assertEqual(adm.inflight["agent:t:a:hour"][rid][:2], (0.5, 900))
        self.assertFalse(adm.reserve(scopes, 0.6, 10).get("ok"))     # 0.5 held + 0.6 > 1.0
        adm.release(rid, list(scopes), 0.5, 900)
        adm.finish(rid, list(scopes), 0.5, 900)                       # late: released already
        self.assertNotIn(rid, adm.inflight.get("agent:t:a:hour", {}))


if __name__ == "__main__":
    unittest.main()
