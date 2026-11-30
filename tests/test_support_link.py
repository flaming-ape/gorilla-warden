# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 11: a quiet "support us" link, "not in their face, but not completely hidden": a small header link next
to Report a bug, a line on the Savings panel only when something was saved, one Settings switch for both, and the
same link at the bottom of the README. "Support"/"sponsor", never "donate". Never a pop-up."""
import os
import re
import unittest
from unittest import mock

from gw import ui as gw_ui
from tests.test_ui import UITest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://buymeacoffee.com/flamingapellc"


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class SupportLinkSourceTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js, self.ui = read("gw", "static", "index.html"), read("gw", "static", "app.js"), read("gw", "ui.py")

    def test_header_link_under_sign_out(self):   # Initech, Nov 12: out of the button row, its own line under Sign out
        self.assertRegex(self.html, r'<span class="acct">\n\s*<button class="btn" id="logout">Sign out</button>\n\s*'
                         r'<a class="support-link hidden" id="support-link" href="'
                         + re.escape(URL) + r'" target="_blank" rel="noopener noreferrer"[^>]*><svg class="cup" [^>]*aria-hidden="true"[^>]*>.*?</svg>Support Gorilla Warden</a>')
        # a drawn cup, the same on every system: no emoji (initech, Nov 17: Windows drew it as a cup from above)
        self.assertNotIn("☕", self.html)

    def test_savings_line_only_with_savings_on_free(self):
        self.assertIn('(STATE.support || {}).show && a.saved_usd > 0 ?', self.js)
        self.assertIn("If Gorilla Warden saved you some money, consider", self.js)
        self.assertIn("buying us a coffee</a> with a little of it.", self.js)

    def test_no_switch_free_users_always_see_both(self):     # Initech, Nov 12, note 16: the Settings checkbox goes
        for gone in ('id="support-show"', 'id="support-setting"', "/api/support", "support_links"):
            self.assertNotIn(gone, self.html + self.js + self.ui, gone)
        self.assertIn('$("#support-link").classList.toggle("hidden", !s.show);', self.js)

    def test_never_donate_and_no_pop_up(self):
        for text in (self.html, self.js, read("README.md")):
            self.assertNotRegex(text, r"(?i)\bdonat")
        self.assertNotIn("window.open(", self.js[self.js.index("function renderSupport"):self.js.index("function renderUpdates")])

    def test_readme_bottom(self):
        self.assertTrue(read("README.md").rstrip().endswith(f"[☕ buy us a coffee]({URL})."))


class SupportPlanTest(UITest):
    async def test_free_shows_both_paid_plans_hide_both(self):   # Initech, Nov 12, notes 16 and 17
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        self.assertEqual((await self.j("GET", "/api/state"))[1]["support"], {"show": True, "url": URL})
        for plan in ("team", "business", "enterprise"):
            with mock.patch.object(gw_ui.UI, "plan", lambda _self, p=plan: p):
                self.assertIs((await self.j("GET", "/api/state"))[1]["support"]["show"], False, plan)
        self.assertIs((await self.j("GET", "/api/state"))[1]["support"]["show"], True)        # Free again: shown
        js = read("gw", "static", "app.js")
        self.assertIn("(STATE.support || {}).show && a.saved_usd > 0 ?", js)       # the coffee line follows show


if __name__ == "__main__":
    unittest.main()
