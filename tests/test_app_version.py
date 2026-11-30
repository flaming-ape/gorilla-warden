# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 19: this copy's version in small gray text right under "Gorilla Warden" at the top left, e.g. "v0.6.4",
so nobody has to dig through Settings to see it (bug reports, the update banner). Nothing shows when the version
isn't known (a source checkout has no VERSION file)."""
import os
import re
import unittest
from unittest import mock

from gw import updatecheck
from tests.test_ui import UITest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class StateTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp, asyncTearDown, j = UITest.asyncSetUp, UITest.asyncTearDown, UITest.j

    async def test_state_carries_this_copys_version(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        with mock.patch.object(updatecheck, "current_version", lambda: "0.6.4"):
            self.assertEqual((await self.j("GET", "/api/state"))[1]["version"], "0.6.4")
        with mock.patch.object(updatecheck, "current_version", lambda: None):
            self.assertIsNone((await self.j("GET", "/api/state"))[1]["version"])


class PageTest(unittest.TestCase):
    def test_under_the_name_small_gray_and_hidden_when_unknown(self):
        html, js = read("gw", "static", "index.html"), read("gw", "static", "app.js")
        h1 = re.search(r"<h1>.*?</h1>", html, re.S).group(0)
        self.assertIn('<span class="app-version hidden" id="app-version"></span>', h1)
        css = re.search(r"header h1 \.app-version \{[^}]*\}", html).group(0)
        for rule in ("position: absolute", "top: calc(100% - 1px)", "font-size: 11px", "color: var(--muted)"):
            self.assertIn(rule, css)            # under the name, in the header's padding: the header keeps its height
        self.assertIn("header h1 { position: relative; }", html)
        self.assertIn('el.textContent = v ? `v${v}` : "";', js)
        self.assertIn('el.classList.toggle("hidden", !v);', js)
        body = js[js.index("function renderUpdates() {"):]
        self.assertIn("renderVersion();", body[:body.index("\n}\n")])    # drawn with every state refresh


if __name__ == "__main__":
    unittest.main()
