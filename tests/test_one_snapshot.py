# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's 1,000-agent load review (Nov 12), notes 10-18: every number on screen that describes the same thing comes from
the same count at the same moment. The dashboard's snapshot (/api/flow) carries one `fleet.counts`; the tiles, the
Agent Alert System's lines and box headers, the Gorilla Warden box, the provider cards and the Active AI Agents strip
read it (data-count marks each place for the load review's checker). Deleted agents are no agents anywhere; a box
lists every entry since the last Reset All and its number is that list's length."""
import os
import re
import unittest

from gw.registry import Registry  # noqa: F401  (the fixture's registry)
from tests import test_fleet_view as fv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class OneSnapshotTest(unittest.TestCase):
    setUp, log = fv.FleetViewTest.setUp, fv.FleetViewTest.log      # its scratch log and dashboard, not its tests

    def snap(self):
        self.store.flush()
        return self.ui.flow_data(self.now, {"inflight": [], "agent_state": {k: dict(v) for k, v in
                                                                            self.hub.agent_state.items()},
                                            "conn_limits": {}, "storage": None, "admission": {}})

    def test_counts_agree_with_deleted_agents_acknowledged_entries_and_mixed_states(self):
        cid = self.reg.add_connection("API", "api", "anthropic", "http://127.0.0.1:9", api_key="fake-key-1")
        for name in ("run1", "run2", "stop1", "stop2", "warn1", "idle1", "gone1", "gone2", "never"):
            self.reg.add_agent("initech", "t", name, cid)
        # self.now runs up to 30 s ahead of the clock; Reset All below uses the clock, so the stops are dated
        # before it (at now - 20 they were sometimes newer than the reset and stayed listed)
        for name in ("run1", "run2", "stop1", "stop2", "warn1", "gone1", "gone2"):
            self.log(self.now - 60, name)
        self.log(self.now - 3000, "idle1")
        self.log(self.now - 40, "stop1", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.log(self.now - 40, "stop2", status=400, rules="loop_halt", error="halted: same call")
        self.log(self.now - 40, "warn1", rules="limit_warn:agent_usd_per_day", error="warned: over")
        self.log(self.now - 40, "gone1", status=429, rules="blocked:agent_usd_per_day", error="blocked: limit")
        self.log(self.now - 10, "helper")             # a name not registered, sending today: an agent too
        self.store.flush()
        for a in self.reg.agents():                    # two agents deleted, their rows stay in the log
            if a.name in ("gone1", "gone2"):
                self.reg.delete_agent(a.id)
        d = self.snap()
        f, k = d["fleet"], d["fleet"]["counts"]
        keys = {a["key"] for a in d["agents"]}
        self.assertNotIn("initech/gone1", keys)            # deleted: no agent, row or card member
        self.assertNotIn("initech/gone2", keys)
        self.assertIn("initech/helper", keys)
        self.assertEqual(k["agents"], len(d["agents"]))
        self.assertEqual(k["agents"], f["total"])
        self.assertEqual(k["agents"], 8)               # 7 registered left, and the helper
        self.assertEqual(k["registered"], 7)
        self.assertEqual(k["stopped"], f["red"]["n"])
        self.assertEqual(k["stopped"], sum(1 for a in d["agents"] if a["problem"] in ("blocked", "loop")))
        self.assertEqual(k["stopped"], 2)
        self.assertEqual(k["caution"], f["yellow"]["n"])
        self.assertEqual(k["running"], f["green"]["n"])
        self.assertEqual(k["idle"], f["idle"]["n"])
        self.assertEqual(k["not_connected"], f["grey"]["n"])
        self.assertEqual(k["stopped"] + k["caution"] + k["running"] + k["idle"] + k["not_connected"], k["agents"])
        # provider cards: their agents are the snapshot's agents, no "Default upstream" card for deleted ones
        members = sum(c["agents"] for c in d["connections"])
        self.assertEqual(members, k["agents"])
        self.assertEqual([c["agents"] for c in d["connections"] if c["name"] == "API"], [7])
        # the box number is its list's length, acknowledged entries included
        self.assertEqual(k["warnings"], f["red"]["count"])
        self.assertEqual(k["cautions"], f["yellow"]["count"])
        self.ui.fleet_alerts.ack()
        d = self.snap()
        f, k = d["fleet"], d["fleet"]["counts"]
        self.assertEqual((k["warnings"], f["red"]["count"]), (2, 2))
        self.assertEqual(len(f["red"]["rows"]), 2)     # all acknowledged, still listed (note 17)
        self.assertTrue(all(r["acked_ts"] for r in f["red"]["rows"]))
        self.assertEqual(f["red"]["listed"], 0)        # none left to acknowledge
        self.assertEqual(k["to_acknowledge"], 0)
        self.assertTrue(all(r["on"] for r in f["red"]["rows"]))
        # Reset All: the boxes empty; the stops still on stay counted as stopped agents
        self.ui.fleet_alerts.reset()
        d = self.snap()
        self.assertEqual((d["fleet"]["counts"]["warnings"], d["fleet"]["red"]["rows"]), (0, []))
        self.assertEqual(d["fleet"]["counts"]["stopped"], 2)

    def test_spent_today_keeps_deleted_agents_spend(self):
        cid = self.reg.add_connection("API", "api", "anthropic", "http://127.0.0.1:9", api_key="fake-key-1")
        aid, _ = self.reg.add_agent("initech", "t", "gone", cid)
        self.log(self.now - 30, "gone", cost=0.5)
        self.store.flush()
        self.reg.delete_agent(aid)
        d = self.snap()
        self.assertEqual(d["agents"], [])
        self.assertAlmostEqual(d["warden"]["spent_today"], 0.5)     # its spend stays in the totals


class PageReadsTheSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.js, self.html = read("gw", "static", "app.js"), read("gw", "static", "index.html")

    def test_every_count_is_marked_and_read_from_the_snapshot(self):
        # the checker's hooks: each count has a data-count (or the strip's c("key", ...)) where it shows
        box = {"warnings": 'data-count="${cls === "red" ? "warnings" : "cautions"}"',
               "cautions": 'data-count="${cls === "red" ? "warnings" : "cautions"}"',
               "stopped": 'data-count="${cls === "red" ? "stopped" : "caution"}"',
               "caution": 'data-count="${cls === "red" ? "stopped" : "caution"}"'}
        for key, at_least in (("agents", 3), ("stopped", 4), ("caution", 3), ("running", 2), ("idle", 2),
                              ("not_connected", 2), ("warnings", 2), ("cautions", 2), ("provider_agents", 2)):
            n = (self.js.count(f'data-count="{key}"') + self.js.count(f'c("{key}"')
                 + len(re.findall(r'grp\("[a-z]+", "%s"' % key, self.js))      # review 5, note 8: the strip's groups
                 + (self.js.count(box[key]) if key in box else 0)
                 # review 4 (note 7): the group's tile and its box title, both from FLEET_GROUPS[cls].count
                 + (2 if re.search(r'count: "%s"' % key, self.js) and 'data-count="${g.count}"' in self.js
                    and 'data-count="${G.count}"' in self.js else 0))
            self.assertGreaterEqual(n, at_least, key)
        tile = self.js[self.js.index("function alertsTile"):self.js.index("function renderLive")]
        self.assertIn("const w = k.warnings || 0, c = k.cautions || 0", tile)
        warden = self.js[self.js.index('const w = $("#f-warden")'):self.js.index("const winHtml")]
        self.assertIn("const k = (d.fleet && d.fleet.counts)", warden)
        self.assertNotIn("d.agents.filter(a => a.problem", warden)      # not counted again in the browser
        self.assertNotIn("Armed", warden)                                 # note 16: the mode shows on the switch
        strip = self.js[self.js.index("function agentsSummary"):self.js.index("function renderAgents")]
        self.assertIn("n.red = k.stopped; n.yellow = k.caution; n.green = k.running;", strip)

    def test_tiles_removed_and_disarmed_header(self):
        self.assertNotIn('["Total Agents"', self.js)
        self.assertNotIn('<div class="label">Agents busy</div>', self.js)
        self.assertIn('MONITORED${f.mode === "on" ? "" : ` · <span class="mode-off" title="${esc(MODE_TIP)}">DISARMED · Watch only</span>`}', self.js)
        self.assertNotIn("guardrails on", self.js)

    def test_default_upstream_is_named_and_explained(self):
        self.assertIn('if (c.name === "Default upstream") return ["Agents without a provider key", ""];', self.js)
        self.assertIn("so their requests go to the default address. To see them under their provider: 1. Open "
                      "Add/Remove AI Agent. 2. Add the agent with a provider key. Advanced: the [upstreams] address in "
                      "the settings file.", self.js)

    def test_the_pop_is_readable(self):
        rule = re.search(r"\.pop \{([^}]*)\}", self.html).group(1)
        self.assertIn("background: var(--surface)", rule)
        self.assertIn("animation: popup 2.6s", rule)
        self.assertIn("10%, 75% { opacity: 1;", self.html)

    def test_the_pop_has_a_slot_of_its_own(self):
        """Initech, Nov 12 evening: the label rose out of the box's top over the "GORILLA WARDEN" column title. It now
        stays in a 24 px slot above the box (no negative top, no rise); the browser check measures it against every
        text on the page under load (the load review's uicheck)."""
        self.assertIn('<div class="fpopslot"><div id="f-pops" aria-hidden="true"></div>', self.html)
        self.assertIn(".fpopslot { position: relative; padding-top: 24px; }", self.html)
        rule = re.search(r"\.pop \{([^}]*)\}", self.html).group(1)
        self.assertNotRegex(rule, r"top: -")
        frames = re.search(r"@keyframes popup \{(.*?)\} \}", self.html, re.S).group(1)
        self.assertNotRegex(frames, r"translate\(-50%, -")


if __name__ == "__main__":
    unittest.main()


class DeletedAgentsSpendOnCardsTest(unittest.TestCase):
    """The initech's answers on the load-review build (Nov 12, evening): the provider cards must add up to API spend today.
    At 1,000 agents they read $72.15 against $86.60, because each card added up only the agents listed under it and
    the spend of agents deleted during the day was on no card. Warden now remembers a deleted agent's provider."""
    setUp, log = fv.FleetViewTest.setUp, fv.FleetViewTest.log

    snap = OneSnapshotTest.snap

    def test_cards_add_up_to_api_spend_today_after_deletes(self):
        a = self.reg.add_connection("OpenAI work", "api", "openai", "http://127.0.0.1:9", api_key="fake-key-1")
        b = self.reg.add_connection("Anthropic", "api", "anthropic", "http://127.0.0.1:9", api_key="fake-key-2")
        c = self.reg.add_connection("Old key", "api", "anthropic", "http://127.0.0.1:9", api_key="fake-key-3")
        for name, cid in (("keep1", a), ("gone_a", a), ("keep2", b), ("gone_b", b), ("gone_c", c)):
            self.reg.add_agent("initech", "t", name, cid)
        for name, cost in (("keep1", 1.0), ("gone_a", 2.0), ("keep2", 4.0), ("gone_b", 8.0), ("gone_c", 16.0)):
            self.log(self.now - 60, name, cost=cost)
        self.store.flush()
        for ag in self.reg.agents():
            if ag.name.startswith("gone"):
                self.reg.delete_agent(ag.id)
        self.reg.delete_connection(c)                  # its only agent deleted first, then the key itself
        d = self.snap()
        cards = {x["name"]: x for x in d["connections"]}
        self.assertAlmostEqual(d["warden"]["spent_today"], 31.0)
        self.assertAlmostEqual(sum(x["spend_today"] for x in d["connections"]), 31.0)
        self.assertAlmostEqual(cards["OpenAI work"]["spend_today"], 3.0)
        self.assertAlmostEqual(cards["Anthropic"]["spend_today"], 12.0)
        self.assertAlmostEqual(cards["Old key"]["spend_today"], 16.0)    # removed provider: its card stays today
        self.assertTrue(cards["Old key"].get("removed"))
        self.assertEqual((cards["OpenAI work"]["agents"], cards["Anthropic"]["agents"], cards["Old key"]["agents"]),
                         (1, 1, 0))                    # deleted agents are no card's members
        self.assertEqual(d["fleet"]["counts"]["agents"], 2)

    def test_renamed_provider_keeps_its_deleted_agents_spend(self):
        a = self.reg.add_connection("First name", "api", "openai", "http://127.0.0.1:9", api_key="fake-key-1")
        self.reg.add_agent("initech", "t", "keep", a)
        aid, _ = self.reg.add_agent("initech", "t", "gone", a)
        self.log(self.now - 60, "keep", cost=1.0)
        self.log(self.now - 60, "gone", cost=2.0)
        self.store.flush()
        self.reg.delete_agent(aid)
        self.reg.db.execute("UPDATE connections SET name='Second name' WHERE id=?", (a,))
        d = self.snap()
        cards = {x["name"]: x for x in d["connections"]}
        self.assertEqual(set(cards), {"Second name"})
        self.assertAlmostEqual(cards["Second name"]["spend_today"], 3.0)

    def test_page_marks_the_dollars_for_the_checker(self):
        js = read("gw", "static", "app.js")
        self.assertIn('data-money="provider_spend" data-v="${c.spend_today || 0}"', js)
        self.assertIn('data-money="api_spend"', js)
        self.assertIn("c.removed", js)

    def test_a_log_from_before_gets_the_provider_columns(self):
        import sqlite3
        import tempfile
        from gw.store import Store
        d = tempfile.mkdtemp()
        db = os.path.join(d, "old.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE agents_deleted(tenant TEXT, agent TEXT, ts REAL, PRIMARY KEY(tenant, agent))")
        con.execute("INSERT INTO agents_deleted VALUES('initech', 'a', 1.0)")
        con.commit(); con.close()
        Store(db).close()
        con = sqlite3.connect(db)
        self.assertEqual(con.execute("SELECT * FROM agents_deleted").fetchall(), [("initech", "a", 1.0, None, None)])
        con.close()
