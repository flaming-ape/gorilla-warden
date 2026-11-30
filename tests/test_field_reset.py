# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The dashboard's resets are display only (initech, Nov 4, round 2 HARD RULE): a field's ↺ or the Agent Alert System's
Reset never touches usage records, the spend the limits count, or the limits, so an agent at its stop-mode limit
is still refused, for the same reason, after every field is reset."""
import os
import shutil
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import config, fieldresets, guard
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import clock, uiauth

H = {"X-GW-UI": "1"}


class FieldResetTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        self.store = Store(self.cfg.db)
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.hub = EventHub()
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg, self.hub)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        # an agent with a $0.10 a day limit set to stop, and $0.12 already spent today
        # all rows today: the tiles count from local midnight (tests/clock.py)
        clock.skip_near_midnight(self, 15)
        self.reg.add_agent("initech", "t", "a", None, {"on_limit": "block", "max_usd_per_day": 0.10})
        now = time.time()
        for i in range(4):
            self.store.log({"ts": now - 10 - i, "tenant": "initech", "team": "t", "agent": "a", "job": "j",
                            "model": "claude-sonnet-5-5", "status": 200, "input": 1000, "cache_read": 0,
                            "cache_write": 0, "output": 500, "cost_usd": 0.03, "baseline_usd": 0.05, "rules": "",
                            "error": None, "billing": "api"})
        self.store.log({"ts": now - 5, "tenant": "initech", "team": "t", "agent": "a", "job": "j", "model": "claude-sonnet-5-5",
                        "status": 429, "input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0,
                        "baseline_usd": 0.01, "rules": "blocked:agent_usd_per_day", "error": "blocked: limit",
                        "billing": "api"})
        self.store.flush()

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)

    def limit_view(self):
        """What the proxy's limit checks read: its refusal (guard.check), the headroom it reserves against
        (guard.remaining), the logged usage and the rows themselves."""
        now = time.time()
        a = self.reg.agents()[0]
        ac, tc = a.cfg(self.cfg.agent("initech", "a")), self.cfg.tenant("initech")
        refusal = [(d.action, d.kind, d.reason, d.status) for d in guard.check(self.store, "initech", "a", "j", "claude-sonnet-5-5",
                                                                     now, ac, tc)]
        rows = self.store.db.execute("SELECT id, ts, cost_usd, input, output, rules FROM requests ORDER BY id").fetchall()
        return refusal, guard.remaining(self.store, "initech", "a", "j", now, ac, tc), \
            self.store.window("initech", "a", now - 86400, now)[:2], rows, (ac.max_usd_per_day, ac.on_limit)

    async def test_resetting_every_field_never_gives_a_fresh_budget(self):
        before = self.limit_view()
        self.assertEqual(before[0][0][0], "block")                        # refused now
        self.assertEqual(before[1]["agent:initech:a:day"]["usd"], 0.0)       # no headroom
        live = (await self.j("GET", "/api/live"))[1]
        self.assertGreater(live["tiles"]["api_usd"], 0.1)
        await self.j("GET", "/api/flow")
        for f in fieldresets.FIELDS:
            st, body = await self.j("POST", "/api/field-reset", {"field": f})
            self.assertEqual(st, 200, (f, body))
        self.assertEqual((await self.j("POST", "/api/fleet/reset", {}))[0], 200)
        # the display counts from the resets...
        live = (await self.j("GET", "/api/live"))[1]
        self.assertEqual((live["tiles"]["api_usd"], live["tiles"]["requests"], live["tiles"]["blocks"]), (0, 0, 0))
        self.assertEqual(set(live["tiles"]["since"]), {k.split(".", 1)[1] for k in fieldresets.FIELDS if k.startswith("tile.")})
        flow = (await self.j("GET", "/api/flow"))[1]
        self.assertEqual((flow["warden"]["spent_today"], flow["warden"]["saved_today"]), (0, 0))
        # ...and the limits don't: same refusal, same reason, no headroom, the same usage and rows
        self.assertEqual(self.limit_view(), before)
        # the meters on the Limits tab show what the limit counts, unchanged
        meter = next(m for m in live["meters"] if m["agent"] == "initech/a")
        self.assertAlmostEqual(next(l for l in meter["limits"] if l["label"] == "usd/day")["used"], 0.12)

    async def test_reset_needs_the_session_and_a_known_field(self):
        await self.j("GET", "/api/live")
        self.assertEqual((await self.j("POST", "/api/field-reset", {"field": "tile.tokens"}, headers={}))[0], 403)
        self.assertEqual((await self.j("POST", "/api/field-reset", {"field": "meter.usd"}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/field-reset", {"field": "tile.active_agents"}))[0], 400)


class FieldResetsUnitTest(unittest.TestCase):
    class Reg:
        def __init__(self):
            self.s = {}

        def get_setting(self, k):
            return self.s.get(k)

        def set_setting(self, k, v):
            self.s[k] = v

    def test_counts_from_the_reset_within_its_day_and_is_kept(self):
        reg = self.Reg()
        fr = fieldresets.FieldResets(reg)
        self.assertEqual(fr.shown({"tile.tokens": 500}, 100.0), ({"tile.tokens": 500}, {}))
        self.assertTrue(fr.reset("tile.tokens", 150.0))
        self.assertEqual(fr.shown({"tile.tokens": 800}, 100.0), ({"tile.tokens": 300}, {"tile.tokens": 150.0}))
        self.assertEqual(fieldresets.FieldResets(reg).shown({"tile.tokens": 900}, 100.0)[0], {"tile.tokens": 400})
        # the next day: today's figure again
        self.assertEqual(fr.shown({"tile.tokens": 20}, 200.0), ({"tile.tokens": 20}, {}))
        self.assertFalse(fr.reset("tile.unknown", 1.0))
