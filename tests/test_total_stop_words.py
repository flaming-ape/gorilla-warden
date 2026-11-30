# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 26: an agent whose own budget is higher than the total for all agents is stopped by the total; the
stop must name the total clearly (to the agent, on the dashboard's check, on Active AI Agents)."""
import asyncio

from tests.test_review10 import AlwaysCovered, BODY, STORE


class StoppedByTheTotal(AlwaysCovered):
    async def test_the_stop_names_the_limit_for_all_agents(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, r = await self.j("POST", "/api/agents", {"tenant": "default", "name": "big", "connection_id": self.cid,
                                                     "settings": {"on_limit": "block", "max_usd_per_day": 80}})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_day": 50.0})      # kept for beta (initech, Nov 26: no silent raise)
        # stands in for "$50 already spent today": a total a few requests big
        st, _ = await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": 0.004}})
        self.assertEqual(st, 200)
        for _ in range(30):
            resp = await self.proxy.post("/v1/messages", json=BODY,
                                         headers={"anthropic-version": "2023-06-01", "x-api-key": r["token"]})
            body = await resp.text()
            self.app[STORE].flush()
            if resp.status != 200:
                break
        self.assertEqual(resp.status, 429, body)
        self.assertIn("all agents on this computer used $0.003", body)
        self.assertIn("(the limit is $0.004)", body)
        st, chk = await self.j("GET", f"/api/agents/{r['id']}/check?since=0")
        self.assertTrue(chk["message"].startswith("Blocked: all agents on this computer together are limited to $0.004 a day"),
                        chk["message"])
        self.assertIn("Limits for all agents", chk["message"])
        ui = self.ui.server.app["ui"]
        stop = await asyncio.to_thread(ui._on_own_conn, ui._stop_now, "default", "big")
        self.assertEqual(stop["scope"], "machine")
        self.assertTrue(stop["line"].startswith("Stopped: spend limit for all agents ($0.003 of $0.004"), stop["line"])
