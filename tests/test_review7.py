# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's answers and notes from load review 6 (Nov 14): the Status on Active AI Agents is what the agent is doing now,
its alert staying in its Agent Alert System box until acknowledged or Reset All; the summary's two totals say what
each counts (note 1); Limit events can pause its live feed (note 2); the paid tab says it is in development (note 3).
On screen at 5, 10, 100 and 1,000 agents: ~/gw-review/r7shots.py."""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class ReviewSevenTest(unittest.TestCase):
    def setUp(self):
        self.js, self.html = read("gw", "static", "app.js"), read("gw", "static", "index.html")

    def test_status_is_the_state_now(self):
        rows = self.js[self.js.index("function agentRows(list, conns) {"):]
        rows = rows[:rows.index("\n}\n")]
        self.assertIn("const box = agentNow(key), hist = agentBox(key);", rows)
        self.assertNotIn("box = agentBox(key)", rows)
        # a box's "+N more" still lists the agents the box lists; a summary group the agents in that state now
        self.assertIn("(AGENT_FILTER.now ? r.box : r.hist) === AGENT_FILTER.box", self.js)

    def test_the_two_totals_say_what_they_count(self):                       # note 1
        self.assertIn('Spent today (${rows.length === 1 ? "this agent" : `these ${fmtCount(rows.length)} agents`}) <b>', self.js)
        self.assertIn("Provider keys today (all agents, including removed)</span>", self.js)

    def test_pause_live_feed(self):                                           # note 2
        self.assertIn('id="events-pause" aria-pressed="false"', self.html)
        self.assertLess(self.html.index('id="events-pause"'), self.html.index('id="events-mine"'))   # beside My actions
        self.assertIn('pb.textContent = p ? "Resume live feed" : "Pause live feed"', self.js)
        self.assertIn("`Paused · ${fmtCount(n)}${more} new event", self.js)
        self.assertIn("if (p && p.drawn) return;", self.js)                   # frozen: the list isn't redrawn
        self.assertIn("if (EVENTS_PAUSE && EVENTS_PAUSE.filter !== f) EVENTS_PAUSE = null;", self.js)

    def test_paid_tab_in_development(self):                                   # note 3
        self.assertIn('<button data-view="team">Paid Tier Tools (In Development)</button>', self.html)


if __name__ == "__main__":
    unittest.main()
