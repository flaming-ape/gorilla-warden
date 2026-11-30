# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The header's controls stay one row (initech, Nov 12: with "Warning · 5 to acknowledge" showing, Sign out wrapped alone
onto a second line on his screen): the light to Sign out sit in one unbreakable row; the light's words shorten when
room is short (whole in its hover text), and only a narrow window moves the whole row under the title."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class HeaderRowTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("gw", "static", "index.html"), read("gw", "static", "app.js")

    def test_controls_in_one_row_ending_with_sign_out(self):
        row = re.search(r'<div class="hbar">(.*?)\n  </div>\n</header>', self.html, re.S).group(1)
        ids = re.findall(r'id="([\w-]+)"', row)
        self.assertEqual(ids[0], "light")
        self.assertLess(ids.index("mode"), ids.index("logout"))
        self.assertNotIn('class="spacer"', row)
        self.assertNotIn("flex-wrap: wrap", self.html[self.html.index(".hbar {"):self.html.index(".hbar > * {")])

    def test_light_words_shorten_first_and_title_never_shrinks(self):
        self.assertIn(".light .lt { contain: inline-size;", self.html)
        self.assertIn("text-overflow: ellipsis", self.html[self.html.index(".light .lt {"):])
        self.assertIn(".hbar > * { flex: none; white-space: nowrap; }", self.html)
        self.assertRegex(self.html, r"header h1 \{[^}]*flex: none;")
        self.assertIn('<span class="lt">${esc(word)}', self.js)
        self.assertIn('b.title = (l.level !== "ok" ? lt.textContent + ". " : "")', self.js)   # the whole words on hover


if __name__ == "__main__":
    unittest.main()
