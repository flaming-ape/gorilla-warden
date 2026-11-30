# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's load review 4 (Nov 13, 5-agent set): caution lines stand out (1); the badge steps through every alert not yet
acknowledged with Acknowledge and Next (3); an opened box always lists every entry, also with Recall on: the Summary
tile turned Recall on and an opened WARNING then read "WARNING: 2" over an empty list (4); the Summary tile's
warnings / cautions open only that box (5); View is two buttons (6); a tile row and box titles from one count, green,
idle and not-connected boxes with their lists (7); an entry's status is whole, the name gives way (8); the blocked
pop-up's text is whole and points to Resume or Release (9). Server checks over HTTP, then the page's source."""
import os
import shutil
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class EndpointsTest(unittest.IsolatedAsyncioTestCase):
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

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    def log(self, ts, agent):
        self.store.log({"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": "", "model": "gpt-5",
                        "status": 200, "input": 100, "cache_read": 0, "cache_write": 0, "output": 0,
                        "cost_usd": 0.001, "baseline_usd": 0.001, "rules": "", "error": None, "billing": "api"})

    async def test_group_lists_match_the_counts(self):                       # note 7b
        now = time.time()
        for name in ("run1", "run2", "idle1", "never"):
            self.reg.add_agent("initech", "t", name, None, {})
        self.log(now - 5, "run1"); self.log(now - 5, "run2"); self.log(now - 400, "idle1")
        self.store.flush()
        st, flow = await self.j("GET", "/api/flow")
        self.assertEqual(st, 200)
        k = flow["fleet"]["counts"]
        for box, count in (("green", "running"), ("idle", "idle"), ("grey", "not_connected")):
            st, body = await self.j("GET", f"/api/fleet/list?box={box}")
            self.assertEqual(st, 200)
            self.assertEqual(len(body["rows"]), k[count], (box, body["rows"]))
        st, green = await self.j("GET", "/api/fleet/list?box=green")
        self.assertEqual([r["key"] for r in green["rows"]], ["initech/run1", "initech/run2"])
        self.assertEqual(sorted(flow["fleet"]["green"]["keys"]), ["initech/run1", "initech/run2"])
        self.assertEqual([r["key"] for r in (await self.j("GET", "/api/fleet/list?box=idle"))[1]["rows"]], ["initech/idle1"])
        self.assertEqual([r["key"] for r in (await self.j("GET", "/api/fleet/list?box=grey"))[1]["rows"]], ["initech/never"])
        self.assertEqual((await self.j("GET", "/api/fleet/list?box=blue"))[0], 400)
        # a list asked for by its snapshot is the one that snapshot counted, though a later one differs (self-check 6:
        # 614 listed under "617 Agents Running" at 1,000 agents)
        snap = flow["fleet"]["snap"]
        self.log(time.time() - 1, "idle1"); self.store.flush()
        later = (await self.j("GET", "/api/flow"))[1]["fleet"]
        self.assertEqual((later["counts"]["running"], later["snap"] > snap), (3, True))
        rows = (await self.j("GET", f"/api/fleet/list?box=green&snap={snap}"))[1]["rows"]
        self.assertEqual([r["key"] for r in rows], ["initech/run1", "initech/run2"])
        self.assertEqual(len((await self.j("GET", "/api/fleet/list?box=green"))[1]["rows"]), 3)          # the latest
        self.assertEqual(len((await self.j("GET", "/api/fleet/list?box=green&snap=x"))[1]["rows"]), 3)

    async def test_badge_steps_oldest_first_and_the_last_ack_clears_the_light(self):    # note 3
        now = time.time()
        for i, (name, outcome) in enumerate((("b1", "blocked"), ("w1", "warn"), ("b2", "blocked"))):
            self.reg.add_agent("initech", "t", name, None, {})
            self.hub.publish({"type": "done", "id": i, "agent": f"initech/{name}", "connection": "c",
                              "status": 429 if outcome == "blocked" else 200, "outcome": outcome,
                              "reason": "agent initech/%s used $0.0167 in the last 24 hours (limit $0.02); this request may "
                                        "cost up to $0.0039 more, counting its longest possible answer" % name,
                              "ts": now - 30 + i})
        self.assertEqual((await self.j("GET", "/api/flow"))[0], 200)
        st, body = await self.j("GET", "/api/fleet/unacked")
        self.assertEqual(st, 200)
        rows = body["rows"]
        self.assertEqual([r["key"] for r in rows], ["initech/b1", "initech/w1", "initech/b2"])           # oldest first
        self.assertEqual([r["box"] for r in rows], ["red", "yellow", "red"])
        self.assertEqual(body["light"]["level"], "warning")
        for r in rows[:-1]:
            st, out = await self.j("POST", "/api/fleet/ack", {"ids": [r["id"]]})
            self.assertEqual(st, 200)
            self.assertNotEqual(out["light"]["level"], "ok")
        st, out = await self.j("POST", "/api/fleet/ack", {"ids": [rows[-1]["id"]]})
        self.assertEqual((st, out["light"]["level"]), (200, "ok"))                         # all clear
        self.assertEqual((await self.j("GET", "/api/fleet/unacked"))[1]["rows"], [])
        # every entry is still in its box, acknowledged (note 4: a box lists them all since the last Reset All)
        st, red = await self.j("GET", "/api/fleet/list?box=red")
        self.assertEqual(len(red["rows"]), 2)
        self.assertTrue(all(r["acked_ts"] for r in red["rows"]))


class PageSourceTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")
        self.fleet = self.js[self.js.index("function renderFleet"):self.js.index("function laneOf")]

    def test_caution_lines_stand_out(self):                                  # note 1
        self.assertIn('`<span class="wico" aria-hidden="true">⚠</span> Over limit (warn only)`', self.js)
        self.assertIn(".frow.p-warn .st { font-weight: 700;", self.html)
        # the reason first, also while a request is on its way (self-check 4b: "thinking · …" hid it)
        self.assertIn("const warn = why ? \"p-warn\" : \"\", w = (doing) => why ? `${why} · ${doing}` : doing;", self.js)
        self.assertIn('return [warn, w(`thinking · ${esc(a.connection || "provider")}`)];', self.js)
        self.assertIn(".frow .st .wico { font-size: 16px;", self.html)

    def test_badge_has_acknowledge_and_next(self):                           # notes 3, 9
        self.assertIn('id="step-ack">Acknowledge</button>', self.js)
        self.assertIn('Next (${STEP.i + 1} of ${N})', self.js)
        self.assertIn('api("GET", "/api/fleet/unacked")', self.js)
        self.assertIn("(LIGHT.fleet.red || LIGHT.fleet.yellow) ? stepAlerts()", self.js)
        self.assertIn("Press <b>Resume</b> on its line", self.js)
        self.assertIn("press <b>Release</b>", self.js)
        self.assertNotIn("raise the limit in the agent's Settings on Active AI Agents or wait", self.js)
        # the flow's pop-up: a short whole sentence, the full reason on hover, and it opens the alert
        self.assertIn("reached a limit set to stop`", self.js)
        self.assertIn('$("#f-callout").addEventListener("click"', self.js)

    def test_opened_box_lists_everything(self):                              # note 4 (Recall gone since review 5b)
        self.assertIn("const list = (cls, b) => ex === cls ? (FLEET.all || b.rows) : folded ? [] : preview(b);", self.fleet)
        self.assertIn("fleetRow(r, false)", self.fleet)
        self.assertNotIn("fleetRecall", self.js)
        # an opened list holds still while open (review 5b, note 7): no refetch every 5 s
        self.assertNotIn("FLEET.allSig", self.js)

    def test_summary_tile_filters(self):                                     # note 5
        tile = self.js[self.js.index("function alertsTile"):self.js.index("function renderLive")]
        self.assertIn('data-alerts-box="red"', tile)
        self.assertIn('data-alerts-box="yellow"', tile)
        self.assertIn("if (want) await fleetExpand(want)", tile)

    def test_view_is_two_buttons(self):                                     # note 6
        self.assertNotIn('id="f-fleet-mode"', self.html)
        self.assertIn('data-fleet-mode="agents" aria-pressed="true">Agents</button>', self.html)
        self.assertIn('data-fleet-mode="aas" aria-pressed="false">Agent Alert System</button>', self.html)
        self.assertIn('b.setAttribute("aria-pressed", String(b.dataset.fleetMode === mode))', self.fleet)

    def test_tiles_and_boxes_from_one_count(self):                          # note 7
        summ = self.js[self.js.index("function fleetSummary"):self.js.index("function groupRow")]
        self.assertIn('FLEET_ORDER.filter(cls => cls !== "grey" || c.grey > 0)', summ)    # Not Connected hidden at 0
        self.assertIn('data-count="${g.count}" data-n="${c[cls]}"', summ)
        for words in ('"Agents Stopped"', '"Agents in Caution"', '"Agents Running Normally and On Budget"',
                      '"Agents Idle"', '"Agents Not Connected"'):
            self.assertIn(words, self.js)
        self.assertIn('gbox("idle") + gbox("grey")', self.fleet)
        self.assertIn('data-count="${G.count}" data-n="${C[cls]}"', self.fleet)
        self.assertNotIn("function fleetSummary(f) {\n  const n = (x) => Number(x || 0).toLocaleString(), pl", self.js)

    def test_status_whole_name_gives_way(self):                             # note 8
        self.assertIn("esc(st ? shortStop(st.line)", self.js)
        self.assertIn('grid-template-areas: "dot who tm fr" "dot why tm fr"', self.html)       # two lines: name, status
        self.assertIn("function fitOpenList()", self.js)                                         # opened: never the page
        self.assertIn('const ROWS_SHORT = matchMedia("(max-height: 860px)");', self.js)
        self.assertIn(".flow.fleet-on .fbox .r .why, .flow.fleet-on .fbox .r .why .lnk.fl { overflow: visible; text-overflow: clip; white-space: normal;", self.html)


if __name__ == "__main__":
    unittest.main()
