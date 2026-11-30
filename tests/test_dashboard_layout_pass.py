# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Dashboard layout pass (initech, Nov 12; simulation findings 1, 6, 7): one row of tiles so the page fits a 1366x768
laptop, a summary-line click lands on a titled, counted group with a way back, and colour dot option (a): an agent's
own colour is never red, amber/orange/yellow, green or brown (next to the warning ink), so it can't read as a status."""
import colorsys
import os
import re
import unittest

from gw import ui

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


def status_like(hex_colour):
    """Red, amber/orange/yellow/brown or green: hue 0-170 or 345-360, unless it is nearly grey."""
    r, g, b = (int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, _, s = colorsys.rgb_to_hls(r, g, b)
    return s >= 0.2 and (h * 360 < 170 or h * 360 >= 345)


class LayoutPassTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")

    def test_agent_colours_are_never_status_colours(self):
        self.assertEqual(len(ui.UI.PALETTE), 8)
        for c in ui.UI.PALETTE:
            self.assertFalse(status_like(c), c)
        series = re.findall(r"--s([1-7]): (#[0-9a-f]{6});", self.html)
        self.assertEqual(len(series), 21)                 # light, dark (system) and dark (chosen)
        for n, c in series:
            self.assertFalse(status_like(c), (n, c))
        self.assertEqual(ui.UI.PALETTE[:7], [c for _, c in series[:7]])
        self.assertIn('SERIES.slice(0, 7).find(x => !used.has(x));', self.js)   # --s8 (red) never an agent's

    def test_the_check_would_catch_status_colours(self):
        for c in ("#d03b3b", "#fab219", "#8a5a00", "#8b5e34", "#0ca30c", "#1d9e75"):
            self.assertTrue(status_like(c), c)

    def test_one_row_of_tiles(self):
        self.assertIn('<div class="grid tiles" id="dash-tiles">', self.html)
        self.assertNotIn('class="ftile', self.html + self.js)
        self.assertNotIn('<div class="label">Agents busy</div>', self.js)     # gone: the initech's load review, Nov 12, note 15
        self.assertNotRegex(self.js, r">(Spent today|Saved today|Queued)<")

    def test_short_window_rules_match(self):
        self.assertIn('const SHORT_WINDOW = matchMedia("(max-height: 780px)");', self.js)
        self.assertIn("@media (max-height: 780px) {", self.html)

    def test_summary_line_lands_on_a_titled_counted_group(self):
        self.assertIn('const AGENT_GROUP = {red: "Stopped agents", yellow: "Agents in caution", '
                      'green: "Agents running normally",\n                     idle: "Idle agents", grey: "Agents not connected"};', self.js)
        self.assertIn('${esc(AGENT_GROUP[AGENT_FILTER.box])}: ${fmtCount(list.length)}', self.js)
        self.assertIn('id="agents-filter-clear">Show all agents</button>', self.js)
        self.assertIn('if (e.target.id === "agents-filter-clear") { AGENT_FILTER = null; renderAgents(); }', self.js)

    def test_events_link_to_limit_events(self):
        self.assertIn("<button type=\"button\" data-go-events>All limit events</button>", self.js)
        self.assertIn('if (e.target.closest("[data-go-events]")) go("events");', self.js)


if __name__ == "__main__":
    unittest.main()
