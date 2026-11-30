"""The dashboard after the initech's Nov 10 flight notes 5-13 (paint groups B2 and B3): source checks; the layout (ten slots
the same height as the Agent Alert System, nothing cut off, the Usage tab on one screen) was checked in a browser. The
export's since/until (note 13) is tested in tests/test_ui.py."""
import os
import re
import unittest

from gw.ui import FLEET_VIEW_FROM

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


def read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


class DashboardPaintTest(unittest.TestCase):
    def setUp(self):
        self.js, self.html = read("app.js"), read("index.html")

    def test_ten_agent_slots_then_the_alert_system(self):     # note 5
        self.assertEqual(FLEET_VIEW_FROM, 10)
        self.assertEqual(int(re.search(r"const FLOW_SLOTS = (\d+);", self.js).group(1)), FLEET_VIEW_FROM)
        self.assertIn("d.agents.slice(0, FLOW_SLOTS)", self.js)
        # the same height with 1 agent or 10, and the Alert System in the same place
        h = re.search(r"#f-agents \{ min-height: (\d+)px;", self.html).group(1)
        self.assertRegex(self.html, rf"#f-agents\.slots \{{[^}}]*height: {h}px;")

    def test_summary_lines_worst_first(self):                 # note 6
        # review 4 (note 7a): a tile per group, worst first; not connected only when there are any
        self.assertIn('const FLEET_ORDER = ["red", "yellow", "green", "idle", "grey"];', self.js)
        body = self.js[self.js.index("function fleetSummary"):self.js.index("function groupRow")]
        self.assertIn('FLEET_ORDER.filter(cls => cls !== "grey" || c.grey > 0)', body)
        for words in ('one: "Agent Stopped",   many: "Agents Stopped"', 'one: "Agent in Caution", many: "Agents in Caution"',
                      'one: "Agent Running",   many: "Agents Running"'):
            self.assertIn(words, self.js)
        # the Active AI Agents list: worst first by default (since the initech's Nov 12 one-line list: a sort with column headers)
        self.assertIn('let AGENT_SORT = {col: "status", dir: "ascending"};', self.js)
        self.assertIn("const AGENT_RANK = {red: 0, yellow: 1, green: 2, idle: 3, grey: 4};", self.js)

    def test_tile_notes(self):                                # note 7
        self.assertNotIn("${t.active_agents ?? 0} sent requests", self.js)
        self.assertIn('title="${esc(full || n)}"', self.js)       # (the Total Agents tile is gone: load review note 14)

    def test_short_windows_fit(self):                         # note 1: 1280x800 (checked in a browser: every tab fits)
        m = re.search(r"@media \(max-height: (\d+)px\) \{ main \{ padding-top: 10px; padding-bottom: 10px; \} "
                      r"#v-dashboard \.tile \.label \{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; \} \}", self.html)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 800)
        self.assertIn('<div class="label" title="${esc(l)}">', self.js)   # a cut-off label reads in full on hover

    def test_card_tokens_say_last_request(self):              # note 8: the tile is today's total, the card one request
        self.assertIn('" · last request " + fmtTok(a.last_tokens) + " tokens"', self.js)


    # B3, the Usage tab
    def test_usage_one_pane(self):                            # notes 9 and 10
        self.assertIn("H = opts.h || 140,", self.js)
        self.assertIn('<div id="savings"></div>', self.html)     # no scroll bar of its own
        self.assertRegex(self.html, r"#savings details\[open\] > ul \{ position: absolute;")

    def test_spend_per_hour_has_a_dollar_scale(self):         # note 11
        body = self.js[self.js.index("function renderHours"):self.js.index("function anchor")]
        self.assertIn("[0.1, 0.25, 0.5, 1,", body)                # never under 10 cents
        self.assertIn('<div class="yax" aria-hidden="true"><span>${usd(top)}</span><span>${usd(top / 2)}</span><span>$0</span></div>', body)
        self.assertIn("minimumFractionDigits: v % 1 ? 2 : 0", body)   # $2.50 and $12.50, not $2.5 / $12.5

    def test_one_download_button(self):                       # notes 12 and 13
        self.assertIn('<button class="btn" id="export-open" aria-expanded="false" aria-controls="export-panel">Download usage</button>', self.html)
        self.assertIn('<div id="export-panel" class="card hidden"', self.html)
        self.assertNotIn("UTC", self.html[self.html.index('id="export-panel"'):self.html.index("</section>", self.html.index('id="export-panel"'))])
        self.assertIn('q.since = String(new Date(from + "T00:00:00").getTime() / 1000)', self.js)
        self.assertNotIn("q.from = from", self.js)


    # C, first part: the Settings tab (initech, Nov 10: Alerts, Updates and prices, Usage history move there)
    def test_settings_tab_holds_the_three_cards(self):
        nav = self.html[self.html.index("<nav>"):self.html.index("</nav>")]
        self.assertIn('<button data-view="settings">Settings</button>', nav)
        sec = self.html[self.html.index('<section id="v-settings"'):self.html.index("</section>", self.html.index('<section id="v-settings"'))]
        conn = self.html[self.html.index('<section id="v-connections"'):self.html.index("</section>", self.html.index('<section id="v-connections"'))]
        for card, sub in (("alerts-card", "alerts"), ("updates-card", "updates"), ("history-card", "history")):
            self.assertRegex(sec, rf'id="{card}" data-settings="{sub}"')
            self.assertIn(f'data-settings-tab="{sub}"', sec)
            self.assertNotIn(card, conn)
        self.assertIn('"settings", "team"].forEach(', self.js)

    def test_alert_boxes_refresh_on_a_stop(self):
        # the WARNING/CAUTION boxes come from the snapshot (polled every 10 s); a stop, warning or near-limit answer
        # fetches it sooner, rate-limited by flowRefreshSoon (checked in a browser: box within ~2 s of the block)
        start = self.js.index('} else if (ev.type === "done") {')
        done = self.js[start:self.js.index("flowSchedule();", start)]
        self.assertRegex(done, r'if \(fleetOn\(d\) && \(ev\.outcome === "loop" \|\| ev\.outcome === "blocked" \|\| '
                               r'ev\.outcome === "warn" \|\| ev\.outcome === "watch" \|\| ev\.near\)\) flowRefreshSoon\(\);')
        soon = self.js[self.js.index("function flowRefreshSoon()"):self.js.index("function flowRefreshSoon()") + 300]
        self.assertIn("if (FLOW.refreshT) return;", soon)
        self.assertIn("2000 - (Date.now() - (FLOW.refreshedAt || 0))", soon)
        # the snapshot's light is drawn with it, so the header light and the boxes agree
        self.assertIn("storageWarning(); renderLight(FLOW.data.light, asked);", self.js)

    def test_light_answers_drawn_in_request_order(self):
        # /api/flow can take seconds with many agents: its light, from before a click on the light or Acknowledge,
        # must not paint the old Warning back over the newer answer. Every caller passes when its request was sent
        fn = self.js[self.js.index("function renderLight(l, asked = performance.now()) {"):]
        self.assertIn("if (!l || asked < LIGHT_ASKED) return;\n  LIGHT_ASKED = asked;", fn[:200])
        calls = [ln for ln in self.js.splitlines() if "renderLight(" in ln and "function renderLight" not in ln]
        self.assertEqual(len(calls), 9, calls)          # + the badge's steps (review 4, note 3)
        for ln in calls:
            self.assertIn(", asked);", ln)
        self.assertEqual(self.js.count("const asked = performance.now();"), 9)
        ack = self.js[self.js.index("async function fleetAck(body) {"):self.js.index("async function fleetAck(body) {") + 250]
        self.assertIn('renderLight((await api("POST", "/api/fleet/ack", body)).light, asked);', ack)


    def test_paid_tier_line_one_place(self):                  # re-flight note 1 (Nov 11)
        self.assertEqual(self.html.count("Paid Tier Version: In Development"), 1)   # the one panel all six share
        self.assertNotIn("Team version", self.html + self.js)

    def test_spend_per_hour_not_blank_without_spend(self):    # re-flight note 4
        body = self.js[self.js.index("function renderHours"):self.js.index("function anchor")]
        self.assertNotIn('h.saved > 0)) { el.innerHTML = ""; return; }', body)
        self.assertIn("No spend in the last 24 hours.", body)

    def test_agents_tile_says_when_removed_agents_count(self):   # re-flight note 5
        # layout pass (Nov 12): "1,000 used in 30 days" was cut off at 1366 wide, so the note is "N in 30 days"; the
        # hover keeps the meaning (sent requests, including agents removed since)
        # the tile is gone (the initech's load review, Nov 12, note 14): no total that counts removed agents is shown
        self.assertNotIn('["Total Agents"', self.js)
        self.assertNotIn("active, 30 days", self.js)

if __name__ == "__main__":
    unittest.main()
