# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Active AI Agents as one line per agent (the initech's spec, Nov 12): a summary strip (agents by status, agents and spend
per model, spend per provider key, total), then one line per agent with its status dot, name, model, provider key,
today's spend, limit, % used and last active, the buttons Disconnect, Settings, New token and Delete (set apart),
and a ⚠ whose full text is on hover. Worst first; the column headers sort. The Agent Alert System's summary lines
still land on their group. Source checks, the rows run in node when it is there, and flow_data's models."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

from gw import config
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import UI
from gw.vault import Vault

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class AgentsListSourceTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")
        self.line = self.js[self.js.index("function agentLine"):self.js.index("function agentsSummary")]

    def test_section_has_strip_filter_and_list(self):
        sec = self.html[self.html.index('<section id="v-agents"'):self.html.index("</section>", self.html.index('<section id="v-agents"'))]
        self.assertLess(sec.index('id="agents-sum"'), sec.index('id="agents-filter"'))
        self.assertLess(sec.index('id="agents-filter"'), sec.index('id="agents"'))
        self.assertNotIn('class="list', sec)                  # no list of cards

    def test_one_line_per_agent_no_cards(self):
        self.assertTrue(self.line.lstrip().startswith("function agentLine(r) {"))
        self.assertIn('return `<tr data-id="${a.id}" data-key="${esc(r.key)}" data-agent-box="${r.box}"', self.line)
        self.assertNotIn('class="card"', self.line)
        self.assertIn("parts = list.map(agentLine)", self.js)          # all rows built as one string...
        self.assertIn('${list.length ? parts.join("")', self.js)
        # ...a refresh redraws changed lines (a stopped agent's are two rows: its line and its stop line, Nov 12)
        self.assertIn('if (h === prev.parts[i]) return;', self.js)
        self.assertIn('old[0].before(...t.children); old.forEach(x => x.remove());', self.js)
        # text 12-14 px, one line each
        rule = re.search(r"\.alist \{([^}]*)\}", self.html).group(1)
        self.assertIn("font-size: 13px", rule)
        self.assertIn("white-space: nowrap", re.search(r"\.alist th, \.alist td \{([^}]*)\}", self.html).group(1))
        # columns in the initech's order: status, name, model, provider key, today, limit, used, last active
        cols = re.findall(r'\["(\w+)", "([^"]+)", "(?:a|de)scending"', self.js)
        self.assertEqual([c[1] for c in cols], ["Status", "Agent", "Model", "Provider key", "Today", "Limit", "Used",
                                                "Connection", "Last active"])

    def test_four_buttons_with_delete_apart(self):
        acts = re.findall(r'data-act="(\w+)" data-id="\$\{a\.id\}" aria-label="(?:\$\{a\.enabled|Settings|New token|Delete)', self.line)
        # The initech's 0.6.2 install test, note 6: Settings is a blue button of its own at the end of the row; "⋯" keeps
        # Disconnect, New token and Delete
        self.assertEqual(acts, ["toggle", "rotate", "del", "limits"])
        self.assertIn('<td class="set"><button class="btn primary sm" data-act="limits"', self.line)
        self.assertGreater(self.line.index('data-act="limits"'), self.line.index("</details>"))
        self.assertIn('title="Disconnect, New token, Delete">⋯</summary>', self.line)
        self.assertIn('${a.enabled ? "Disconnect" : "Reconnect"}', self.line)
        self.assertIn('class="lnk danger" data-act="del"', self.line)
        self.assertRegex(self.html, r"\.lnk\.danger \{[^}]*margin-left: 1\dpx")
        # the buttons keep the cards' handler: Delete and New token still ask first
        handler = self.js[self.js.index('$("#agents").addEventListener("click", async (e) => {'):]
        self.assertIn('await confirmDlg(`Delete ${ownerWords(a.tenant, a.name)}?`', handler[:2000])
        self.assertIn('await confirmDlg("Make a new token?", "The old one stops working immediately."', handler[:2000])
        # How to connect: the name (and "How to connect" for an agent not seen yet)
        self.assertIn('class="lnk name" data-act="connect"', self.line)

    def test_warning_is_a_sign_with_its_text_on_hover(self):
        # The initech's 0.6.2 install test, note 9: the sign before the status word ("⚠ Stopped"), no ⚠ column; its text in
        # the status cell's title and the sign's label
        ico = self.js[self.js.index("function stIcon"):self.js.index("function agentLine")]
        self.assertIn('aria-label="Warning${warn ? ": " + esc(warn) : ""}">⚠</span>', ico)
        self.assertIn('title="${esc(st + (warn ? "\\n" + warn : ""))}">${stIcon(r, a, warn)}${esc(st)}</td>', self.line)
        self.assertNotIn("warn-ico", self.line)
        self.assertNotIn("c-wn", self.js)
        self.assertNotIn('class="noprice"', self.line)

    def test_worst_first_and_sortable_headers(self):
        self.assertIn('let AGENT_SORT = {col: "status", dir: "ascending"};', self.js)
        self.assertIn('const AGENT_RANK = {red: 0, yellow: 1, green: 2, idle: 3, grey: 4};', self.js)
        self.assertIn('aria-sort="${on ? AGENT_SORT.dir : "none"}"><button class="th-sort" data-sort="${k}">', self.js)
        self.assertIn('AGENT_SORT.dir === "ascending" ? "descending" : "ascending"', self.js)

    def test_status_colours_only_on_the_status_dot(self):
        self.assertIn(".sdot.red { background: var(--critical); } .sdot.yellow { background: var(--warning); }", self.html)
        ico = self.js[self.js.index("function stIcon"):self.js.index("function agentLine")]
        self.assertIn('<span class="sdot ${r.box}', ico)
        self.assertLess(self.line.index("stIcon("), self.line.index('class="sw"'))   # the status sign comes first

    def test_summary_strip(self):
        s = self.js[self.js.index("function agentsSummary"):self.js.index("function renderAgents")]
        for piece in ('grp("red", "stopped", n.red, "stopped")', 'grp("yellow", "caution", n.yellow, "caution")',
                      'grp("green", "running", n.green, "running")', 'grp("idle", "idle", n.idle, "idle")', "Spent today (${rows.length === 1", '"Models today"',
                      'Provider keys today (all agents, including removed)</span>', "fmtCount(m.agents)} · ${fmtUsdFine(m.spend_today)}"):
            self.assertIn(piece, s)
        self.assertIn('api("GET", "/api/flow?models=1")', self.js)

    def test_summary_line_landing_kept(self):
        r = self.js[self.js.index("function renderAgents"):]
        self.assertIn("all.filter(r => (AGENT_FILTER.now ? r.box : r.hist) === AGENT_FILTER.box)", r)   # "+N more": the box; a summary group: the state now
        self.assertIn('${esc(AGENT_GROUP[AGENT_FILTER.box])}: ${fmtCount(list.length)}</h2>', r)
        self.assertIn('id="agents-filter-clear">Show all agents</button>', r)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_rows_in_node(self):
        pick = lambda start, end: self.js[self.js.index(start):self.js.index(end, self.js.index(start))]
        src = ("const FLOW = {data: {agents: [], connections: [], models: [], fleet: {red: {kinds: {'t/red': 'blocked'}},"
               " yellow: {kinds: {'t/amb': 'errors'}}}}}; let LIVE = null; const out = {}; let AGENT_FOCUS = 't/green1';"
               "const $ = (s) => out[s] || (out[s] = {}); const BOX = {'t/red': 'red', 't/amb': 'yellow', 't/new': 'grey'};"
               "const agentBox = (k) => BOX[k] || 'green'; const agentNow = agentBox;"
               + pick("const AGENT_GROUP", "let AGENT_FILTER") + "let AGENT_FILTER = null;"     # the strip's groups (review 5)
               + pick("const FLEET_WHAT", "const FLEET = ") + pick("function midName", "// one compact line")
               + pick("const esc", "const SERIES") + pick("const fmtCount", "const hhmm") + pick("const ago", "const dur")
               + pick("function limitText", "function renderAgents(") +
               "const ag = (id, name, extra) => ({id, name, tenant: 't', team: 'x', enabled: true, last_ts: 1, settings: {},"
               " connection_id: 1, ...extra});"
               "const A = [ag(1, 'green1'), ag(2, 'red'), ag(3, 'amb'), ag(4, 'green2', {reserve_warnings: ['too <small>']}),"
               " ag(5, 'new', {last_ts: null})];"
               "LIVE = {meters: [{agent: 't/green1', limits: [{label: 'usd/day', used: 1, limit: 2, pct: 50}]},"
               " {agent: 't/green2', limits: [{label: 'tokens/hour', used: 9, limit: 10, pct: 90}]}]};"
               "const NOW = Date.now() / 1000;"
               "FLOW.data.agents = [{key: 't/red', spend_today: 0.004, model: 'gpt-5', problem_text: 'blocked: usd/day', last_ts: NOW - 5},"
               " {key: 't/green1', spend_today: 2.5, model: 'gpt-5-nano', last_ts: NOW - 3, inflight: 1},"
               " {key: 't/green2', last_ts: NOW - 600}];"
               "FLOW.data.models = [{model: 'gpt-5-nano', agents: 3, spend_today: 0.001}];"
               "FLOW.data.connections = [{name: 'OpenAI work', kind: 'api', agents: 4, spend_today: 2.504}];"
               "const conns = {1: {id: 1, name: 'OpenAI work', kind: 'api'}};"
               "const rows = agentRows(A, conns), order = (s) => { AGENT_SORT = s; return sortAgentRows(rows.slice()).map(r => r.a.name); };"
               "agentsSummary(rows);"
               "console.log(JSON.stringify({worst: order({col: 'status', dir: 'ascending'}),"
               " spend: order({col: 'spend', dir: 'descending'}), name: order({col: 'name', dir: 'descending'}),"
               " lines: rows.map(agentLine), sum: out['#agents-sum'].innerHTML}));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        # stopped, caution, not connected, then normal by % used, highest first
        self.assertEqual(d["worst"], ["red", "amb", "green2", "green1", "new"])   # the AAS's order (Nov 12 note D)
        self.assertEqual(d["spend"][0], "green1")
        self.assertEqual(d["name"], ["red", "new", "green2", "green1", "amb"])
        red, amb, green1, green2, new = d["lines"][1], d["lines"][2], d["lines"][0], d["lines"][3], d["lines"][4]
        # note 3: the status in words and colour; green only when running normally
        self.assertIn('<td class="st red" title="Stopped: blocked', red)
        self.assertIn('⚠</span>Stopped: blocked</td>', red)                  # the sign before the word (0.6.2, note 9)
        self.assertIn('<td class="st yellow" title="Caution', amb)          # why: its own line under it (review 5b, note 2)
        self.assertIn('⚠</span>Caution</td>', amb)
        self.assertIn('<td class="st green" title="Normal"><span class="sdot green" aria-hidden="true"></span>Normal</td>', green1)
        # notes 4 and 5: active (green) while working, inactive when idle; never connected: no "active" beside it
        self.assertIn('Connected · <span class="act ok">active</span>', green1)
        self.assertIn('Connected · <span class="act">active</span>', red)                 # not green on a stopped agent
        self.assertIn('Connected · <span class="muted">inactive</span>', green2)
        self.assertIn('<td class="st grey" title="Not connected yet">', new)
        self.assertIn('<td class="ln"><button class="lnk" data-act="connect"', new)       # how to connect it
        self.assertNotIn("active", new.replace("inactive", ""))
        self.assertIn(' hl">', green1)                                                     # note 7: the focused line
        self.assertIn('aria-label="Warning: blocked: usd/day">⚠</span>', red)            # its warning on the sign
        self.assertIn(">gpt-5<", red)
        self.assertIn("$0.004", red)
        self.assertIn("$2.00/24 h", green1)
        self.assertIn(">50%<", green1)
        self.assertIn('aria-label="Warning: too &lt;small&gt;">⚠</span>Normal', green2)      # escaped, on the sign
        self.assertNotIn("<small>", green2)
        self.assertNotIn("warn-ico", green1)
        # five agents and the caution one's reason line: a Caution row always has its line (self-check 6)
        self.assertEqual(len(re.findall(r"<tr ", "".join(d["lines"]))), 6)
        self.assertIn('<tr class="stopln cautln', amb)
        for piece in ("5 agents", "1 stopped", "1 caution", "2 running", "0 idle", "1 not connected", "gpt-5-nano 3 · $0.001", "OpenAI work $2.50",
                      "Spent today (these 5 agents) <b>$2.50</b>"):
            # the counts carry data-count for the load review's checker (the initech's load review, Nov 12)
            self.assertIn(piece, re.sub(r"<span data-count=\"\w+\">([^<]*)</span>", r"\1",
                                        re.sub(r"<span class=\"sdot \w+\" aria-hidden=\"true\"></span>", "", d["sum"])))


class FlowModelsTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "s.db"))
        self.store = Store(self.cfg.db)
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        if hasattr(self.reg, "close"):
            self.addCleanup(self.reg.close)
        self.ui = UI(self.cfg, self.reg, EventHub())
        self.addCleanup(self.ui.db.close)
        cid = self.reg.add_connection("API", "api", "openai", "http://127.0.0.1:9", api_key="fake-key-1")
        self.now = time.time()
        for name in ("a", "b", "c"):
            self.reg.add_agent("initech", "t", name, cid)
        rows = [("a", "gpt-5", 0.02, -50), ("a", "gpt-5-nano", 0.001, -20), ("b", "gpt-5-nano", 0.002, -30)]
        for agent, model, cost, age in rows:
            self.store.log({"ts": self.now + age, "tenant": "initech", "team": "t", "agent": agent, "job": "", "model": model,
                            "status": 200, "input": 100, "cache_read": 0, "cache_write": 0, "output": 10,
                            "cost_usd": cost, "baseline_usd": cost, "rules": "", "billing": "api"})
        self.store.flush()

    def test_models_only_when_asked(self):
        if time.localtime(self.now - 60).tm_mday != time.localtime(self.now).tm_mday:
            self.skipTest("rows straddle midnight")
        plain = self.ui.flow_data(self.now)
        self.assertNotIn("models", plain)                    # the Dashboard's polls don't count models
        d = self.ui.flow_data(self.now, models=True)
        a = {x["key"]: x for x in d["agents"]}
        self.assertEqual(a["initech/a"]["model"], "gpt-5-nano")   # its latest today
        self.assertEqual(a["initech/b"]["model"], "gpt-5-nano")
        self.assertNotIn("model", a["initech/c"])                 # no request today
        m = {x["model"]: x for x in d["models"]}
        self.assertEqual(m["gpt-5-nano"]["agents"], 2)
        self.assertAlmostEqual(m["gpt-5-nano"]["spend_today"], 0.003)
        self.assertEqual(m["gpt-5"]["agents"], 1)
        self.assertEqual(d["models"][0]["model"], "gpt-5")    # most spend first


if __name__ == "__main__":
    unittest.main()
