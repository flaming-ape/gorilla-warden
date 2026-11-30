# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's test-Warden walkthrough (Nov 12), notes 3-14: the Agent Alert System's counts add up with a not-connected
group (11), any provider error in the last 15 minutes is CAUTION and the green line has no error count (12), full
names (10), entries that link to the agent's line and its events, also in Recall (7, 8, 13), a box expanded on its
own (9), and the header's Known limits button (14). Server checks, source checks, the endpoints over HTTP."""
import os
import re
import shutil
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import ERROR_WINDOW, UI, make_ui_app
from gw.vault import Vault
from tests import clock, uiauth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAP = {"inflight": [], "agent_state": {}, "conn_limits": {}, "storage": None, "admission": {}}


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class FleetGroupsTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "w.db"))
        self.store = Store(self.cfg.db)
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.ui = UI(self.cfg, self.reg, EventHub())
        self.addCleanup(self.ui.db.close)
        self.now = int(time.time() // 60) * 60 + 30.0
        clock.skip_near_midnight(self, ERROR_WINDOW + 400, 30)

    def log(self, ts, agent, status=200, rules="", error=None, tenant="initech"):
        self.store.log({"ts": ts, "tenant": tenant, "team": "t", "agent": agent, "job": "", "model": "gpt-5",
                        "status": status, "input": 100, "cache_read": 0, "cache_write": 0, "output": 0,
                        "cost_usd": 0.001, "baseline_usd": 0.001, "rules": rules, "error": error, "billing": "api"})

    def flow(self):
        self.store.flush()
        return self.ui.flow_data(self.now, dict(SNAP))

    def test_never_connected_is_not_running_normally(self):          # note 11: "10 running normally" of 12, 2 stopped
        for i in range(12):
            self.reg.add_agent("initech", "t", f"a{i:02d}", None, {})
        for i in range(11):                                           # a11 never sends anything
            self.log(self.now - (200 if i < 4 else 20), f"a{i:02d}")   # a02, a03: idle (nothing for 200 s)
        for i in (0, 1):
            self.log(self.now - 50, f"a{i:02d}", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        f = self.flow()["fleet"]
        self.assertEqual((f["red"]["n"], f["yellow"]["n"], f["grey"]["n"], f["idle"]["n"], f["green"]["n"]), (2, 0, 1, 2, 7))
        self.assertEqual((f["grey"]["keys"], f["idle"]["keys"]), (["initech/a11"], ["initech/a02", "initech/a03"]))
        self.assertEqual(f["red"]["n"] + f["yellow"]["n"] + f["grey"]["n"] + f["idle"]["n"] + f["green"]["n"], f["total"])
        self.assertEqual(f["red"]["kinds"], {"initech/a00": "blocked", "initech/a01": "blocked"})

    def test_idle_is_not_running_normally(self):                     # The initech's Nov 12 note D: 0 busy, "10 running"
        for name, age in (("busy", 10), ("quiet", 61), ("old", 3000)):
            self.reg.add_agent("initech", "t", name, None, {})
            self.log(self.now - age, name)
        f = self.flow()["fleet"]
        self.assertEqual((f["green"]["n"], f["idle"]["keys"]), (1, ["initech/old", "initech/quiet"]))
        self.assertEqual(f["red"]["n"] + f["yellow"]["n"] + f["grey"]["n"] + f["idle"]["n"] + f["green"]["n"], 3)
        # in flight counts as working, however long ago the last one finished
        self.store.flush()
        d = self.ui.flow_data(self.now, {**SNAP, "inflight": [{"agent": "initech/old", "connection": "c"}]})
        self.assertNotIn("initech/old", d["fleet"]["idle"]["keys"])

    def test_disconnected_is_not_running_normally(self):
        aid, _ = self.reg.add_agent("initech", "t", "off", None, {})
        self.reg.add_agent("initech", "t", "on", None, {})
        self.log(self.now - 10, "off")
        self.log(self.now - 10, "on")
        self.reg.update_agent(aid, enabled=False)
        f = self.flow()["fleet"]
        self.assertEqual((f["grey"]["keys"], f["green"]["n"]), (["initech/off"], 1))

    def test_one_provider_error_is_caution_for_15_minutes(self):    # note 12
        self.reg.add_agent("initech", "t", "e", None, {})
        self.reg.add_agent("initech", "t", "old", None, {})
        self.log(self.now - 60, "e", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 30, "e")                                  # one went through since: still caution
        self.log(self.now - ERROR_WINDOW - 60, "old", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 30, "old")                                # its error is over 15 minutes old: green
        f = self.flow()["fleet"]
        self.assertEqual([(r["key"], r["kind"]) for r in f["yellow"]["rows"]], [("initech/e", "errors")])
        self.assertTrue(f["yellow"]["rows"][0]["text"].startswith("1 provider error in the last 15 minutes"))
        self.assertEqual(f["green"]["n"], 1)
        self.assertNotIn("errors_1h", f["green"])                     # the green line never shows an error count

    def test_full_names_in_alert_entries(self):                      # note 10: "cap" twice
        self.reg.add_agent("aider", "t", "cap", None, {})
        self.reg.add_agent("grok", "t", "cap", None, {})
        named, _ = self.reg.add_agent("initech", "t", "x", None, {})
        self.reg.update_agent(named, display_name="Reviewer")
        for tenant, agent in (("aider", "cap"), ("grok", "cap"), ("initech", "x")):
            self.log(self.now - 50, agent, status=429, rules="blocked:agent_usd_per_day", error="blocked: l", tenant=tenant)
        rows = self.flow()["fleet"]["red"]["rows"]
        self.assertEqual(sorted(r["name"] for r in rows), ["Reviewer", "aider/cap", "grok/cap"])

    def test_events_for_one_agent_with_its_provider_errors(self):  # notes 7 and 13
        self.log(self.now - 90, "a", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.log(self.now - 80, "a", status=529, error="upstream 529: Overloaded")
        self.log(self.now - 70, "b", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.store.flush()
        only = self.ui.events_data("initech/a", False, self.now)["rows"]
        self.assertEqual([(r["agent"], r["kind"]) for r in only], [("initech/a", "block")])
        both = self.ui.events_data("initech/a", True, self.now)["rows"]
        self.assertEqual([(r["agent"], r["kind"]) for r in both], [("initech/a", "error"), ("initech/a", "block")])
        self.assertIn("529", both[0]["text"])
        everyone = self.ui.events_data(None, True, self.now)["rows"]
        self.assertEqual(len(everyone), 3)


class EndpointsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        self.store = Store(self.cfg.db)          # the request log's tables
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.hub = EventHub()
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg, self.hub)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    async def test_full_box_list_and_events(self):
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        now = time.time()
        for i in range(12):        # more than the flow's FLEET_ROWS
            self.reg.add_agent("initech", "t", f"s{i:02d}", None, {})
            self.hub.publish({"type": "done", "id": i, "agent": f"initech/s{i:02d}", "connection": "c", "status": 429,
                              "outcome": "blocked", "reason": "limit", "ts": now - 30 + i})
        st, flow = await self.j("GET", "/api/flow")
        self.assertEqual(st, 200)
        self.assertLess(len(flow["fleet"]["red"]["rows"]), 12)
        st, body = await self.j("GET", "/api/fleet/list?box=red")
        self.assertEqual((st, len(body["rows"])), (200, 12))
        self.assertEqual((await self.j("GET", "/api/fleet/list?box=blue"))[0], 400)    # green, idle, grey: review 4
        st, ev = await self.j("GET", "/api/events?agent=initech/s01&errors=1")
        self.assertEqual((st, ev["rows"]), (200, []))
        st, flow = await self.j("GET", "/api/flow?models=1")
        self.assertIn("models", flow)


class PageSourceTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")
        self.row = self.js[self.js.index("function fleetRow"):self.js.index("const FLEET_SHOWN")]

    def test_entries_link_to_the_line_and_the_events(self):          # notes 7, 13 (Recall, note 8, gone since review 5b)
        self.assertIn('data-agent-go="${esc(r.key)}"', self.row)
        self.assertIn('data-events-agent="${esc(r.key)}"${r.kind === "errors" ? \' data-events-errors="1"\' : ""}', self.row)
        self.assertIn("AGENT_FILTER = null; AGENT_FOCUS = b.dataset.agentGo;", self.js)
        self.assertIn('tr.scrollIntoView({block: "center"})', self.js)
        self.assertIn('id="events-filter-clear">Show all events</button>', self.js)

    def test_a_box_expands_on_its_own(self):                         # note 9; "+N more" too (note 7)
        self.assertIn('<button class="bt" data-fleet-expand="${cls}"', self.js)
        self.assertIn('data-fleet-expand="${cls}" aria-expanded="false">+${n(hiddenN(cls, b))} more</button>', self.js)
        self.assertIn('api("GET", "/api/fleet/list?box=" + cls + snap)', self.js)
        self.assertIn("shown(cls, b) && (!ex || ex === cls)", self.js)

    def test_green_line_has_no_error_count(self):                    # note 12
        body = self.js[self.js.index("function renderFleet"):self.js.index("function laneOf")]
        green = body[body.index('gbox("green"'):]          # the green box (review 4: a box per group)
        self.assertNotIn("provider error", green[:300])
        self.assertNotIn("errors_1h", self.js)

    def test_names_cut_in_the_middle(self):                          # note 10
        self.assertIn('s.slice(0, Math.ceil((max - 1) / 2)) + "…" + s.slice(s.length - Math.floor((max - 1) / 2))', self.js)

    def test_known_limits_button_next_to_the_switch(self):          # note 14
        hbar = self.html[self.html.index('<div class="hbar">'):self.html.index('id="report"')]
        self.assertLess(hbar.index('id="mode"'), hbar.index('id="known-limits"'))
        self.assertIn('opensTab("known-limits", "settings", "known"', self.js)     # and back when pushed again (Nov 12)
        self.assertIn('data-settings-tab="known">Known limits<', self.html)     # the sub-tab stays


class NotesAtoETest(unittest.TestCase):
    """The initech's Nov 12 1:00 PM screenshot notes A-E (D is FleetGroupsTest.test_idle_is_not_running_normally)."""
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")

    def test_a_total_agents(self):
        # removed in the initech's load review (Nov 12, note 14): the Agent Alert System's lines count the agents
        self.assertNotIn('["Total Agents"', self.js)
        self.assertNotIn('["Agents monitored"', self.js)

    def test_b_alerts_tile_is_the_aas_totals_and_opens_its_list(self):
        t = self.js[self.js.index("function alertsTile"):self.js.index("function renderLive")]
        self.assertIn("const w = k.warnings || 0, c = k.cautions || 0", t)    # the boxes' own numbers (one snapshot, Nov 12)
        self.assertIn('<div class="card tile alerts" id="tile-alerts"><button class="tmain" data-alerts-tile', t)
        self.assertIn('<span class="label">Warning/Caution Summary</span>', t)
        self.assertIn('<button class="w" data-alerts-box="red"', t)
        # review 4 (notes 4, 5): the tile opens the Agent Alert System without Recall; its warnings / cautions one box
        self.assertNotIn("fleetRecall()", t)
        self.assertIn("if (want) await fleetExpand(want)", t)
        self.assertIn("#v-dashboard .tile.alerts .w { color: var(--critical-ink);", self.html)
        self.assertIn("#v-dashboard .tile.alerts .c { color: var(--warning-ink);", self.html)
        self.assertIn("#v-dashboard .tile.alerts .label { white-space: normal;", self.html)
        self.assertNotIn('["Warnings", fmtCount(t.warnings)', self.js)

    def test_c_saved_and_not_spent_are_told_apart(self):
        self.assertIn("saved by trimming ${", self.js)
        self.assertIn("not spent (blocked requests", self.js)
        self.assertNotIn("} avoided${", self.js)

    def test_e_tips_say_what_the_buttons_do(self):
        for tip in ("Mark every alert here as seen, and the caution light's alerts too. This doesn't restart any agent",
                    # Initech, Nov 12: the Reset tip in his words
                    "Reset All: clears every warning and caution from the list, acknowledged or not, and its counts. It doesn't change any agent."):
            self.assertIn(tip, self.js)

if __name__ == "__main__":
    unittest.main()
