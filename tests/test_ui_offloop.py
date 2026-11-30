# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The dashboard's heavy reads (/api/live, /api/flow, /api/state's subscriptions) run off the event loop: on a
log with 1M requests a day they take seconds, and other requests and live events must not wait for them."""
import asyncio
import os
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw import ui as ui_mod
from gw.registry import Registry
from gw.vault import Vault
from tests import uiauth

H = {"X-GW-UI": "1"}


class OffLoopTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(ui_mod.make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        self.assertEqual((await uiauth.sign_up(self.c, self.cfg.db)).status, 200)

    async def asyncTearDown(self):
        await self.c.close()

    def slow(self, name, calls):
        orig = getattr(ui_mod.UI, name)

        def wrapped(ui, *a, **k):
            # True if it reads through a connection the loop also uses: the UI's, or the registry's (agents,
            # connections, mode): one connection in two threads at once fails ("bad parameter or other API misuse")
            calls.append((name, ui.db is getattr(ui, "_db", None) or ui.reg.db is getattr(ui.reg, "_db", ui.reg.db)))
            time.sleep(1.0)                       # a query on a big log: blocks whatever thread runs it
            return orig(ui, *a, **k)
        return mock.patch.object(ui_mod.UI, name, wrapped)

    async def test_loop_stays_responsive_during_slow_queries(self):
        calls = []
        with self.slow("live_data", calls), self.slow("flow_data", calls), self.slow("_subscriptions", calls):
            gaps, stop = [], False

            async def ticker():
                last = time.monotonic()
                while not stop:
                    await asyncio.sleep(0.02)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now
            tick = asyncio.create_task(ticker())
            heavy = [asyncio.create_task(self.c.get(p, headers=H)) for p in ("/api/live", "/api/flow", "/api/state")]
            await asyncio.sleep(0.2)
            t0 = time.monotonic()
            r = await self.c.get("/api/session", headers=H)     # another dashboard request meanwhile
            quick = time.monotonic() - t0
            self.assertEqual(r.status, 200)
            for resp in await asyncio.gather(*heavy):
                self.assertEqual(resp.status, 200)
                await resp.json()
            stop = True
            await tick
        # a read on the loop would stall it ~1 s (the sleep above); 0.6 s leaves room for a slow runner (GitHub's
        # Windows runner measured a 0.354 s gap on Oct 16 with every read off the loop)
        self.assertLess(quick, 0.6)
        self.assertLess(max(gaps), 0.6)
        self.assertEqual(sorted(n for n, _ in calls), ["_subscriptions", "flow_data", "live_data"])
        self.assertFalse(any(shared for _, shared in calls))   # each on a connection of its own, not the loop's

    async def test_tabs_polling_at_once_share_one_query(self):
        calls = []
        with self.slow("live_data", calls):
            rs = await asyncio.gather(*(self.c.get("/api/live", headers=H) for _ in range(5)))
            bodies = [await r.json() for r in rs]
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(b["now"] == bodies[0]["now"] for b in bodies))
        calls.clear()
        with self.slow("live_data", calls):
            await (await self.c.get("/api/live", headers=H)).json()
        self.assertEqual(len(calls), 1)                          # finished: the next poll reads afresh


    async def test_registry_own_conn_is_per_thread(self):
        shared, seen = self.reg.db, {}

        def in_thread():
            with self.reg.own_conn():
                seen["own"] = self.reg.db
                seen["agents"] = self.reg.agents()          # reads work on it
            seen["after"] = self.reg.db
        await asyncio.to_thread(in_thread)
        self.assertIsNot(seen["own"], shared)
        self.assertEqual(seen["agents"], [])
        self.assertIs(seen["after"], shared)
        self.assertIs(self.reg.db, shared)                   # other threads never saw it


if __name__ == "__main__":
    unittest.main()
