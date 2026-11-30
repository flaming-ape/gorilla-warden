# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A finished request's actual cost reaches the shared admission process even if its /finish was lost (Nov 12).

/finish is sent once and not kept: if the shared process didn't take it (an error answer, a timeout), the proxy went
on its fallback and, once the process answered again, re-registered its holds with /renew. That call carries the
actual cost, but a hold the process still had kept the estimate made before sending. Until the row was committed, the
agent's next request (or another proxy's) saw the estimate, not the bill: the gap the Nov 3 fix (test_finish_hold)
closed, open again for one request per lost /finish (review note P3914, "a lost /finish under-counts")."""
import asyncio
import unittest

from aiohttp.test_utils import TestServer

from gw import admission
from tests.test_finish_hold import BILLED, FinishHoldBase

SCOPE = "agent:initech:b:hour"


class LostFinishTest(FinishHoldBase):
    async def test_actual_cost_reaches_the_shared_process_after_a_lost_finish(self):
        adm = admission.Admission()
        real, lost = adm.finish, []

        def finish_once_lost(*a):
            if not lost:
                lost.append(a)
                raise RuntimeError("lost")      # answered 500: the proxy marks it down, nothing applied
            return real(*a)
        adm.finish = finish_once_lost
        asrv = TestServer(admission.make_admission_app(adm, "x"))
        await asrv.start_server()
        self.addAsyncCleanup(asrv.close)
        await self.start({"GW_ADMISSION": f"http://127.0.0.1:{asrv.port}", "GW_RELAY_SECRET": "x",
                          "GW_WORKERS": "1"})
        self.assertEqual((await self.ask(0))[0], 200)
        # the proxy goes down on the error, its recovery check finds the process again and re-registers its holds
        held = []
        for _ in range(200):
            held = [h[1] for h in adm.inflight.get(SCOPE, {}).values()]
            if lost and held == [BILLED + 5]:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(lost)
        self.assertEqual(held, [BILLED + 5])    # was the estimate (~30 tokens) until the row was written
        status, body = await self.ask(1)
        self.assertEqual(status, 429, body[:300])

    def test_renew_with_a_cost_updates_a_hold_it_finds(self):
        adm = admission.Admission()
        scopes = {SCOPE: {"usd": 1.0, "tokens": None}}
        rid = adm.reserve(scopes, 0.01, 10)["reservation"]
        self.assertTrue(adm.renew(rid, list(scopes), 0.5, 900))
        self.assertEqual(adm.inflight[SCOPE][rid][:2], (0.5, 900))
        self.assertTrue(adm.renew(rid, list(scopes)))              # a plain renewal keeps it
        self.assertEqual(adm.inflight[SCOPE][rid][:2], (0.5, 900))
        self.assertTrue(adm.renew(rid, list(scopes), 0.01, 10))    # an older renewal arriving late: never lowered
        self.assertEqual(adm.inflight[SCOPE][rid][:2], (0.5, 900))
        adm.release(rid, list(scopes), 0.5, 900)
        self.assertFalse(adm.renew(rid, list(scopes), 0.5, 900))   # released: never added back


if __name__ == "__main__":
    unittest.main()
