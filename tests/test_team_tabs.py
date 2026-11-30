"""The dashboard's Paid Tier Tools tab (beta list item 3, initech, Oct 18; one tab with sub-tabs since his Nov 10 flight
note 3): placeholders for the planned paid team features.
The no-request check runs in harness/ui_walkthrough.py (a real browser); these check the page's source."""
import os
import re
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


def read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


class TeamTabsTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("index.html"), read("app.js")
        self.tabs = re.findall(r'<button role="tab" data-team="(\w+)">([^<]+)</button>', self.html)

    def test_one_menu_tab_for_all_paid_features(self):
        nav = self.html[self.html.index("<nav>"):self.html.index("</nav>")]
        self.assertEqual(re.findall(r'data-view="team"[^>]*>([^<]+)<', nav), ["Paid Tier Tools (In Development)"])   # The initech's review 6, note 3
        self.assertNotIn("data-team", nav)
        self.assertNotIn("Central policies", self.html + self.js)   # flight note 4: "Company-wide rules"

    def test_plan_badge_is_neutral(self):
        self.assertIn('<span class="plan-badge" id="plan-badge">Plan: Free</span>', self.html)
        rule = re.search(r"\.plan-badge \{([^}]*)\}", self.html).group(1)
        self.assertNotRegex(rule, r"--(good|warning|critical)")   # flight note 2: never a status colour

    def test_six_sub_tabs_each_with_a_summary(self):
        self.assertEqual([k for k, _ in self.tabs], ["installs", "policies", "budgets", "history", "alerts", "support"])
        table = self.js[self.js.index("const TEAM = {"):self.js.index("};", self.js.index("const TEAM = {"))]
        for key, _ in self.tabs:
            self.assertRegex(table, rf'\n  {key}: \["[^"]+", "[^"]+"\]', key)

    def test_interest_link_carries_no_data(self):
        url = re.search(r'const TEAM_INTEREST_URL = "([^"]*)"', self.js).group(1)
        self.assertTrue(url.startswith(("https://", "mailto:")), url)
        self.assertNotIn("?", url)
        self.assertNotIn("#", url)
        # the panel sets the link to that constant and nothing else
        self.assertEqual(re.findall(r'\$\("#team-interest"\)\.href = (\w+)', self.js), ["TEAM_INTEREST_URL"])

    def test_no_dates_or_prices_in_the_summaries(self):
        table = self.js[self.js.index("const TEAM = {"):self.js.index("};", self.js.index("const TEAM = {"))]
        self.assertNotRegex(table, r"[$€£]|\bfree trial\b|\bper (seat|month|user)\b|\b20\d\d\b|\b(Q[1-4]|January|February|"
                                   r"March|April|May|June|July|August|September|October|November|December)\b")


if __name__ == "__main__":
    unittest.main()
