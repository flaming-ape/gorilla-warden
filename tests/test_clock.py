# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The wall clock going back by hours (someone sets it by hand) must not block agents for hours, double-count
budgets or serve cached answers past their TTL. Forward jumps and sleep were already fine."""
import asyncio
import os
import tempfile
import time
import unittest
from unittest import mock

import gw.admission as A
from gw import guard
from gw.config import AgentCfg, TenantCfg
from gw.store import COLS, Store

T = 1_790_000_000.0
H = {"gw-req-limit": "60", "gw-req-left": "59", "gw-tok-limit": "100000", "gw-tok-left": "99000"}


class ClockBackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = [T]
        p = mock.patch.object(A.time, "time", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)

    async def test_admission_not_shut_for_the_jump(self):
        """A response settled after the clock went back 2 h emptied the account's request bucket for 2 h:
        every request waited the full queue time, then got a 429 saying retry in ~2 h."""
        adm = A.Admission(max_wait_s=0.5)
        adm.note_limits("acc", H)
        r = await adm.admit("acc", "team", 1000)
        self.clock[0] -= 7200
        adm.settle(r["ticket"], 1000, H)
        r2 = await adm.admit("acc", "team", 1000)
        self.assertTrue(r2["ok"], r2)

    async def test_cold_hold_capped(self):
        """The first request on an account fails before any answer, then the clock goes back: the next request
        waited until the wall clock caught up (2 h) instead of the cold-start hold (a few seconds)."""
        adm = A.Admission(max_wait_s=120)
        await adm.admit("acc2", "team", 100)
        self.clock[0] -= 7200
        r = await asyncio.wait_for(adm.admit("acc2", "team", 100), A.COLD_HOLD_S + 3)
        self.assertTrue(r["ok"])

    def test_settled_holds_not_counted_twice(self):
        """A finished request's spend, already in the log, kept counting as a hold for the length of the jump."""
        adm = A.Admission()
        sc = {"agent:t:a:day": {"usd": 1.0, "tokens": None}}
        r = adm.reserve(sc, 0.5, 0)
        adm.release(r["reservation"], r["scopes"], 0.5, 0)
        self.clock[0] -= 7200
        # the log already has the 0.5: 0.45 of the budget is left, and it must not be held again
        self.assertTrue(adm.reserve({"agent:t:a:day": {"usd": 0.45, "tokens": None}}, 0.2, 0)["ok"])

    def test_unrenewed_hold_still_expires(self):
        """A dead proxy's hold, stamped before the clock went back, expired only once the clock caught up."""
        adm = A.Admission()
        sc = {"agent:t:a:day": {"usd": 1.0, "tokens": None}}
        adm.reserve(sc, 0.9, 0)
        self.clock[0] -= 7200
        adm.reserve({"agent:t:a:day": {"usd": 0.95, "tokens": None}}, 0.01, 0)   # a check right after the jump
        self.clock[0] += A.RESERVATION_TTL_S + 60
        self.assertTrue(adm.reserve({"agent:t:a:day": {"usd": 0.5, "tokens": None}}, 0.1, 0)["ok"])


class StoreClockBackTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.addCleanup(self.s.close)

    def row(self, ts, tok):
        r = {k: None for k in COLS}
        r.update(ts=ts, tenant="t", team="d", agent="a", job="-", model="m", status=200, input=tok,
                 cache_read=0, cache_write=0, output=0, cost_usd=0.0, rules="")
        self.s.log(r)
        self.s.flush()

    def test_limit_window_ignores_future_usage(self):
        """After the clock went back 2 h, an hour's window counted 3 h of use: blocked, Retry-After ~3 h."""
        ac, tc = AgentCfg(max_tokens_per_hour=1000, on_limit="block"), TenantCfg()
        self.row(T - 30, 1200)
        self.assertTrue(guard.check(self.s, "t", "a", "-", "m", T, ac, tc))                # a normal block
        self.assertLessEqual(guard.check(self.s, "t", "a", "-", "m", T, ac, tc)[0].retry_after, 3600 + 60)
        self.assertEqual(guard.check(self.s, "t", "a", "-", "m", T - 7200, ac, tc), [])     # clock went back

    def test_cache_entry_not_served_past_ttl(self):
        self.s.cache_put("t", "k", "{}", 0.0, T + 3600)                 # stored with a 1 h TTL
        self.assertIsNotNone(self.s.cache_get("t", "k", T + 60, 3600))
        self.assertIsNone(self.s.cache_get("t", "k", T - 7200 + 60, 3600))   # clock went back 2 h


if __name__ == "__main__":
    unittest.main()
