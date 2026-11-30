# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's load review 5b (Nov 13) notes: the coffee line on paid plans (1), every stopped row's reason line (5), and the
page's other notes (2-4, 6-8), from the page's source and its functions run in node."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw import ui as ui_mod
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


class StopLineEveryAgentTest(unittest.TestCase):                              # note 5
    def test_every_stopped_agent_has_its_line(self):
        # 400 looping agents, each stopped again at every request: each snapshot (every 2 s here) sees a new stop time
        # for every one of them. Before, the cache was keyed by the stop's time and full at 200: half got no line
        class U(ui_mod.UI):
            db = reg = cfg = None           # describe is replaced: no database needed
        u = U.__new__(U)
        calls = []

        def describe(db, reg, cfg, tenant, agent, stop, now, usage):
            calls.append(agent)
            return {"tenant": tenant, "agent": agent, "kind": "loop", "line": f"Stopped: loop ({agent})", "action": "release"}
        with mock.patch.object(ui_mod.stops, "describe", describe):
            for snap in range(6):
                now = 1000.0 + 2 * snap
                lines = [u._stop_line("t", f"a{i}", now - 0.5, now, {"ts": now - 0.5, "rules": "loop_halt", "error": "", "job": None})
                         for i in range(400)]
                self.assertTrue(all(x and x["line"] == f"Stopped: loop (a{i})" for i, x in enumerate(lines)), snap)
        # the same stop again reuses the line for STOP_CACHE_S (5 s): 400 agents described at 0 and 6 s (snapshots 0-10 s)
        self.assertEqual(len(calls), 800)
        # a different stop of the same agent is described at once
        with mock.patch.object(ui_mod.stops, "describe", describe):
            u._stop_line("t", "a1", 1010.6, 1010.7, {"ts": 1010.6, "rules": "blocked:agent_usd_per_day", "error": "", "job": None})
        self.assertEqual(len(calls), 801)



def fn(js, head):
    """A top-level function (or const) of app.js, from its first line to its closing brace at the line start."""
    src = js[js.index(head):]
    return src[:src.index("\n}\n") + 3]


def node(src):
    r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class CoffeeLineTest(unittest.TestCase):                                     # note 1
    def test_hidden_on_paid_plans_like_the_support_link(self):
        js = read("gw", "static", "app.js")
        self.assertIn("const coffee = (STATE.support || {}).show && a.saved_usd > 0 ?", js)   # the Support link's switch
        self.assertIn('$("#support-link").classList.toggle("hidden", !s.show);', js)
        u = ui_mod.UI.__new__(ui_mod.UI)
        self.assertTrue(u._support()["show"])                                 # Free (every Warden today)
        for plan in ("team", "business", "enterprise"):
            with mock.patch.object(ui_mod.UI, "plan", lambda self, p=plan: p):
                self.assertFalse(u._support()["show"], plan)


class AgentsPageTest(unittest.TestCase):
    def setUp(self):
        self.js, self.html = read("gw", "static", "app.js"), read("gw", "static", "index.html")
        self.fns = "\n".join(fn(self.js, h) for h in (
            "const fmtUsd = (n) => {", "function fullestLimit(m) {", "function meterBase(f) {", "function limitNow(m, fa) {",
            "function fmtUsed(pct) {", "function usedWords(l) {", "function usedWhy(l) {", "function watchLine(text) {", "function watchWhy(t) {", "function cautionLine(why, lim, text) {"))
        self.pre = ("const fmtUsdFine = (n) => fmtUsd(n); const fmtTok = (n) => String(n); let METER_BASE = new Map();"
                    "const FLEET_WHAT = {warn: 'over limit (warn)', near: 'nearing limit', errors: 'provider errors'};\n")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_used_never_zero_and_times_past_the_limit(self):                  # note 3
        out = node(self.pre + self.fns + "\nconsole.log(JSON.stringify([0, 0.01, 0.26, 0.3, 0.96, 1, 37.4, 99.6, 100, 101, 150, 190, 1000, 19089]"
                   ".map(fmtUsed)));")
        self.assertEqual(out, ["0%", "<0.1%", "0.3%", "0.3%", "1%", "1%", "37%", "100%", "100%", "1.01× limit", "1.5× limit",
                               "1.9× limit", "10× limit", "191× limit"])

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_used_follows_today_between_meter_reads(self):                    # note 3
        # meters read with Today $0.040; 15 s later Today is $0.048: Used is $0.048 / $0.002 too, not the meter's 2,000%
        out = node(self.pre + self.fns + """
            meterBase({agents: [{key: 't/a', spend_today: 0.040, tokens_today: 1000}]});
            const m = {agent: 't/a', limits: [{label: 'usd/day', used: 0.040, limit: 0.002, pct: 2000},
                                              {label: 'tokens/hour', used: 900, limit: 100000, pct: 0.9}]};
            const l = limitNow(m, {spend_today: 0.048, tokens_today: 1100});
            console.log(JSON.stringify({label: l.label, used: l.used, pct: Math.round(l.pct), words: usedWords(l), shown: fmtUsed(l.pct)}));""")
        self.assertEqual(out, {"label": "usd/day", "used": 0.048, "pct": 2400, "words": "$0.048 of $0.002 in the last 24 hours",
                               "shown": "24× limit"})
        self.assertIn("if (l) { LIVE = l; meterBase(f); }", self.js)
        self.assertIn("lim = meters.has(key) ? limitNow(meters.get(key), fa) : null", self.js)
        # over a warn-only limit amber, as its Limits bar (review 5, note 7); room for "191× limit" (trial: "46× li…")
        self.assertIn('r.lim.pct >= 100 ? ((eff.on_limit || "warn") === "block" ? " over" : " near")', self.js)
        self.assertIn(".alist .c-pc { width: 92px; }", self.html)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_used_follows_today_whichever_was_read_first(self):              # note 3, recheck 6
        # the meters carry their own since-midnight figures: Today read before them ($0.38) or after ($0.40), Used is
        # the meter's yesterday part + the Today shown, so it never runs ahead of the row
        out = node(self.pre + self.fns + """
            const m = {agent: 't/a', today: {usd: 0.386, tokens: 5000}, limits: [{label: 'usd/day', used: 0.386, limit: 0.002, pct: 19300}]};
            const a = limitNow(m, {spend_today: 0.38, tokens_today: 4900}), b = limitNow(m, {spend_today: 0.40, tokens_today: 5100});
            const y = limitNow({...m, limits: [{label: 'usd/day', used: 0.5, limit: 1, pct: 50}]}, {spend_today: 0.40, tokens_today: 5100});
            console.log(JSON.stringify([a.used, b.used, y.used].map(v => Math.round(v * 1e6) / 1e6)));""")
        self.assertEqual(out, [0.38, 0.4, 0.514])
        # just past midnight Today is $0.00 and Used still counts the last 24 hours: its hover says why
        out = node(self.pre + self.fns + """
            const m = {agent: 't/a', today: {usd: 0, tokens: 0}, limits: [{label: 'usd/day', used: 0.034, limit: 0.037, pct: 92}]};
            const l = limitNow(m, {spend_today: 0, tokens_today: 0}), h = {label: 'usd/hour', used: 0.01, limit: 1, pct: 1};
            const n = limitNow({...m, today: {usd: 0.034, tokens: 10}}, {spend_today: 0.034, tokens_today: 10});
            console.log(JSON.stringify([usedWords(l) + usedWhy(l), usedWhy(h), usedWhy(n)]));""")
        self.assertEqual(out, ["$0.034 of $0.037 in the last 24 hours ($0.034 of it before midnight: Today counts since midnight)",
                               " (an hourly limit: Today counts since midnight)", ""])
        self.assertIn('title="${esc(usedWords(r.lim) + usedWhy(r.lim))}"', self.js)
        self.assertIn('"today": {"tokens": tk or 0, "usd": u or 0.0}', read("gw", "ui.py"))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_caution_line(self):                                              # note 2
        out = node(self.pre + self.fns + """
            const over = {label: 'usd/day', used: 0.072, limit: 0.002, pct: 3600}, near = {label: 'usd/hour', used: 0.85, limit: 1, pct: 85};
            console.log(JSON.stringify([cautionLine('warn', over, 'agent t/a used $0.072 in the last 24 hours (limit $0.002)'),
              cautionLine('near', near, ''), cautionLine('watch', over, 'agent t/a used $0.072 in the last 24 hours (limit $0.002)'),
              cautionLine('watch', null, 'the same run call(s) returned identical results 6 times in a row (6 tool steps)'),
              cautionLine('errors', null, '3 provider errors in the last 10 minutes; latest: status 503'),
              cautionLine('warn', {label: 'usd/day', used: 0.095, limit: 0.11, pct: 86}, 'agent t/a used $0.03 in the last hour (limit $0.02)'),
              cautionLine(null, null, ''), cautionLine('errors', null, '')]));""")
        self.assertEqual(out, [
            "Over limit (warn only): $0.072 of $0.002 in the last 24 hours. Still running.",
            "Nearing a limit set to stop: $0.85 of $1.00 in the last hour. Still running.",
            "Would have stopped: spend limit (watch only): $0.072 of $0.002 in the last 24 hours. Still running.",
            "Would have stopped: loop (watch only): the same run call returned identical results 6 times in a row. Still running.",   # review 7, note 5
            "3 provider errors in the last 10 minutes; latest: status 503. Still running.",
            # never without a line (self-check 6)
            "Over limit (warn): agent t/a used $0.03 in the last hour (limit $0.02). Still running.",
            "Caution. Still running.", "Provider errors. Still running."])
        self.assertIn("(fleet[box].earlier || {})[key]", self.js)
        self.assertIn('["green", "idle", "grey"].includes(cls) && f.snap ? "&snap=" + f.snap : ""', self.js)
        self.assertIn('if (r.box === "yellow") return "Caution";', self.js)
        self.assertIn('<tr class="stopln cautln', self.js)
        self.assertIn(".alist tr.cautln td { color: var(--warning-ink); }", self.html)

    def test_titles_over_their_data_and_column_lines(self):                   # note 4
        self.assertIn(".alist th, .alist td.num, .alist th.num .th-sort { text-align: left; }", self.html)
        self.assertIn(".alist th + th, .alist tbody tr:not(.stopln) td + td { border-left: 1px solid var(--grid); }", self.html)

    def test_limit_events_words_and_colours(self):                            # note 6
        self.assertIn('warn: ["⚠ Caution · over limit (warn only)", "amber"]', self.js)
        self.assertIn('block: ["⛔ Warning · stopped by a limit", "red"]', self.js)
        self.assertIn('ack: ["✓ Acknowledged", "user"]', self.js)
        self.assertNotIn('warn: "⚠ warning"', self.js)
        for c, v in (("red", "--critical-ink"), ("amber", "--warning-ink"), ("user", "--muted")):
            self.assertIn(f"#events tr.ev-{c} .evw {{ color: var({v}); }}", self.html)


class AlertBoxesTest(unittest.TestCase):                                      # notes 7 and 8
    def setUp(self):
        self.js = read("gw", "static", "app.js")
        self.fleet = fn(self.js, "function renderFleet(d) {")

    def test_no_recall_and_two_buttons(self):
        for gone in ("data-fleet-recall", "fleetRecall", "FLEET.recall", ">Recall</button>"):
            self.assertNotIn(gone, self.js)
        self.assertIn(">Acknowledge all</button>", self.fleet)
        self.assertIn(">Reset All</button>", self.fleet)

    def test_folded_over_ten_and_the_preview(self):
        self.assertIn("const folded = !!f.show;", self.fleet)
        self.assertIn("const preview = (b) => b.preview || b.rows.filter(r => !r.acked_ts);", self.fleet)
        self.assertIn('${ex === cls ? " expanded" : folded ? " folded" : ""}', self.fleet)
        self.assertIn('const box = e.target.closest("#f-agents .fbox.folded, #f-agents .fbox.expanded .bh");', self.js)

    def test_an_open_list_holds_still(self):
        self.assertNotIn("fleetAll(); }\n  // an agent's dots", self.fleet)
        self.assertNotIn("FLEET.allSig", self.js)
        self.assertIn("const fall = el.querySelector(\".fbox.expanded .fall\"), top = fall ? fall.scrollTop : 0;", self.fleet)
        refresh = fn(self.js, "async function flowRefresh() {")
        self.assertNotIn("fleetAll", refresh)



class PreviewTest(unittest.IsolatedAsyncioTestCase):                         # note 8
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
        self.assertEqual((await uiauth.call(self.c, self.cfg.db, "POST", "/api/setup", {"password": "long-enough-1"}, {"X-GW-UI": "1"}))[0], 200)

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    async def test_a_folded_box_previews_the_newest_not_acknowledged(self):
        # an old stop not acknowledged, then ten newer ones acknowledged: the box's first 8 rows are all acknowledged
        # ones; its preview is the old one alone
        now = time.time()
        names = ["old"] + [f"new{i}" for i in range(10)]
        for n in names:
            self.reg.add_agent("initech", "t", n, None, {})
        for i, n in enumerate(names):
            self.hub.publish({"type": "done", "id": i, "agent": f"initech/{n}", "connection": "c", "status": 429,
                              "outcome": "blocked", "reason": "a limit", "ts": now - 100 + i})
        self.assertEqual((await self.j("GET", "/api/flow"))[0], 200)
        rows = (await self.j("GET", "/api/fleet/list?box=red"))[1]["rows"]
        newer = [r["id"] for r in rows if r["key"] != "initech/old"]
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"ids": newer}))[0], 200)
        red = (await self.j("GET", "/api/flow"))[1]["fleet"]["red"]
        self.assertNotIn("initech/old", [r["key"] for r in red["rows"]])            # the rows: newest first, acknowledged too
        self.assertEqual([r["key"] for r in red["preview"]], ["initech/old"])
        self.assertTrue(all(r["acked_ts"] is None for r in red["preview"]))

    async def test_meters_carry_their_own_today(self):                       # note 3, recheck 6
        self.reg.add_agent("initech", "t", "a", None, {"max_usd_per_day": 1.0})
        for ts in (time.time() - 30, time.time() - 20):
            self.store.log({"ts": ts, "tenant": "initech", "team": "t", "agent": "a", "job": "", "model": "gpt-5",
                            "status": 200, "input": 100, "cache_read": 0, "cache_write": 0, "output": 50,
                            "cost_usd": 0.002, "baseline_usd": 0.002, "rules": "", "error": None, "billing": "api"})
        self.store.flush()
        m = [m for m in (await self.j("GET", "/api/live"))[1]["meters"] if m["agent"] == "initech/a"][0]
        self.assertEqual((m["today"]["tokens"], round(m["today"]["usd"], 6)), (300, 0.004))
        a = [a for a in (await self.j("GET", "/api/flow?models=1"))[1]["agents"] if a["key"] == "initech/a"][0]
        self.assertEqual((a["tokens_today"], round(a["spend_today"], 6)), (300, 0.004))       # the same figures

    async def test_a_caution_agent_whose_condition_is_over_keeps_its_reason(self):
        # self-check 6: an agent the Caution box still lists after its condition is over keeps the box's colour (until
        # Reset All) but had no reason line; the box sends its newest entry for the row's line
        now = time.time()
        self.reg.add_agent("initech", "t", "a", None, {})
        self.hub.publish({"type": "done", "id": 1, "agent": "initech/a", "connection": "c", "status": 200, "outcome": "warn",
                          "reason": "agent initech/a used $0.10 in the last 24 hours (limit $0.02)", "ts": now - 20})
        self.assertEqual((await self.j("GET", "/api/flow"))[0], 200)
        self.hub.publish({"type": "done", "id": 2, "agent": "initech/a", "connection": "c", "status": 200, "outcome": "ok",
                          "ts": now - 10})
        f = (await self.j("GET", "/api/flow"))[1]["fleet"]
        self.assertEqual(f["yellow"]["kinds"], {})
        self.assertIn("initech/a", f["yellow"]["keys"])                              # still listed, so still amber
        self.assertEqual(list(f["yellow"]["earlier"]), ["initech/a"])
        self.assertEqual(f["yellow"]["earlier"]["initech/a"][0], "warn")
        self.assertEqual(f["red"]["earlier"], {})


if __name__ == "__main__":
    unittest.main()
