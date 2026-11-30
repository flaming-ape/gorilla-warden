# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's load review 5 (Nov 13): over 10 agents a hint takes the View buttons' place (4); a small limit or spend never
reads "$0.00" (6); a warn-only bar over its limit is the Caution box's amber (7); the Active AI Agents summary groups
filter the list (8); the agent's name gets the width and the row's actions are one "⋯" menu, Delete still asking (9);
an alert of an agent removed since stays until Reset All, marked "agent removed" (10). Watch only: test_watch_only."""
import os
import shutil
import subprocess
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


class RemovedAgentTest(unittest.IsolatedAsyncioTestCase):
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

    async def test_an_alert_of_a_removed_agent_says_so(self):                # note 10
        now = time.time()
        ids = {n: self.reg.add_agent("initech", "t", n, None, {})[0] for n in ("keep", "gone")}
        for i, n in enumerate(("keep", "gone")):
            self.hub.publish({"type": "done", "id": i, "agent": f"initech/{n}", "connection": "c", "status": 429,
                              "outcome": "blocked", "reason": "a limit", "ts": now - 10 + i})
        self.assertEqual((await self.j("GET", "/api/flow"))[0], 200)
        self.assertEqual((await self.j("DELETE", f"/api/agents/{ids['gone']}", {}))[0], 200)    # as the dashboard deletes
        st, red = await self.j("GET", "/api/fleet/list?box=red")
        self.assertEqual(st, 200)
        marks = {r["key"]: r.get("removed", False) for r in red["rows"]}
        self.assertEqual(marks, {"initech/keep": False, "initech/gone": True})              # kept, and marked
        unacked = (await self.j("GET", "/api/fleet/unacked"))[1]["rows"]
        self.assertEqual({r["key"]: r.get("removed", False) for r in unacked}, marks)


class PageSourceTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")

    def test_hint_in_place_of_the_view_buttons(self):                        # note 4
        self.assertIn('id="f-fleet-hint" hidden>Alert view (over 10 agents) · <button type="button" class="lnk" '
                      'data-go-agents>See every agent on Active AI Agents</button>', self.html)
        self.assertIn('const hint = $("#f-fleet-hint"); if (hint) hint.hidden = !(f && f.show);', self.js)
        self.assertIn('if (e.target.closest("[data-go-agents]")) go("agents");', self.js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_small_dollars_never_read_zero(self):                            # note 6
        src = self.js[self.js.index("const fmtUsd = (n) => {"):]
        src = src[:src.index("\n};") + 3]
        out = subprocess.run(["node", "-e", src + "\nfor (const v of [0, 0.002, 0.0167, 0.03, 0.5, 12.345, 0.0004])"
                              " console.log(fmtUsd(v));"], capture_output=True, text=True, encoding="utf-8", check=True).stdout.split()
        self.assertEqual(out, ["$0.00", "$0.002", "$0.017", "$0.03", "$0.50", "$12.35", "$0.0004"])
        self.assertIn("const fmtUsdFine = fmtUsd;", self.js)

    def test_warn_only_over_is_amber(self):                                  # note 7
        self.assertIn('const col = over ? (a.mode === "block" || a.total ? "--critical" : "--warning")', self.js)
        self.assertNotIn('"--serious") : near', self.js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_summary_groups_filter(self):                                    # note 8
        self.assertIn('data-fleet-list="${box}" data-fleet-now aria-pressed="${on === box}"', self.js)
        for g in ('grp("red", "stopped"', 'grp("yellow", "caution"', 'grp("green", "running"', 'grp("idle", "idle"',
                  'grp("grey", "not_connected"'):
            self.assertIn(g, self.js)
        # a group shows the agents its number counts (the state now), not the alert box's history (self-check 5:
        # "0 stopped" in watch only listed the 55 agents stopped in the armed run before)
        self.assertIn('data-fleet-list="${box}" data-fleet-now', self.js)
        self.assertIn('(AGENT_FILTER.now ? r.box : r.hist) === AGENT_FILTER.box', self.js)
        src = self.js[self.js.index("const NOW_BOXES = new WeakMap();"):]
        src = src[:src.index("\n}\n") + 3]
        fleet = ('{red: {keys: ["t/was", "t/now"], kinds: {"t/now": "blocked"}}, yellow: {keys: ["t/old", "t/warn"], '
                 'kinds: {"t/warn": "watch"}}, idle: {keys: ["t/was", "t/z"]}, grey: {keys: ["t/g"]}}')
        out = subprocess.run(["node", "-e", f"const FLOW = {{data: {{fleet: {fleet}}}}};\n{src}\n"
                              'for (const k of ["t/was", "t/now", "t/old", "t/warn", "t/z", "t/g", "t/new"]) console.log(agentNow(k));'],
                             capture_output=True, text=True, encoding="utf-8", check=True).stdout.split()
        self.assertEqual(out, ["idle", "red", "green", "yellow", "idle", "grey", "green"])

    def test_name_width_and_one_menu(self):                                  # note 9
        self.assertIn('<details class="rowmenu" data-menu-for="${a.id}"', self.js)
        self.assertIn('<summary aria-label="Actions for ${nm}"', self.js)
        self.assertIn(".alist .c-ac { width: 40px; }", self.html)
        self.assertIn("midName(r.name, 44)", self.js)
        self.assertIn('b.dataset.act === "del" && await confirmDlg(`Delete ', self.js)                   # still asks

    def test_removed_agent_words(self):                                       # note 10
        self.assertIn('<span class="muted">· agent removed</span>', self.js)
        self.assertIn("Nothing: this agent has been removed.", self.js)


if __name__ == "__main__":
    unittest.main()
