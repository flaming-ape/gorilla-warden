# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Known limits (initech, Nov 12: approved as drafted, filled in for F-015 fix A and F2): a Settings sub-tab and a README
section with the same words, no draft brackets left, and the public F-015 wording the initech chose (no percentage)."""
import html
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


def words(text):
    """The plain words of a list, without markup, so the app's HTML and the README's Markdown compare."""
    text = re.sub(r"(?m)^\s*- ", " ", text)                       # Markdown list marks
    text = re.sub(r"</?span[^>]*>", "", text)                      # inline: the release build's .subs-only parts
    text = html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("*", "")
    return " ".join(text.replace("“", '"').replace("”", '"').split())


class KnownLimitsTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js, self.readme = read("gw", "static", "index.html"), read("gw", "static", "app.js"), read("README.md")
        self.card = re.search(r'<div class="card hidden" id="known-card"[^>]*>(.*?)\n    </div>', self.html, re.S).group(1)
        self.section = re.search(r"\n## Known limits\n.*?\n\n(.*?)\n\n## ", self.readme, re.S).group(1)

    def test_settings_sub_tab_opens_the_card(self):
        self.assertIn('<button role="tab" data-settings-tab="known">Known limits</button>', self.html)
        self.assertIn('["alerts", "updates", "history", "known", "look"].includes(team)', self.js)

    def test_app_and_readme_say_the_same(self):
        card = words(self.card).replace("Known limits ", "", 1)
        self.assertEqual(card, words(self.section))

    def test_no_draft_brackets_and_kens_wording(self):
        for text in (self.card, self.section):
            self.assertNotRegex(text, r"\[(With the fix|Not measured|F2)")
            self.assertIn("a limit can be passed by at most one document's cost", text)
            self.assertNotRegex(text, r"\d+ ?%")


if __name__ == "__main__":
    unittest.main()
