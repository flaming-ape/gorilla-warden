# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 12 evening: a release build (subscriptions off: API keys only, per policy) shows no subscription option and
no subscription text anywhere, not just Add an agent's step 1. The browser check (every tab, sub-tab, wizard step and
form, read for visible text, tooltips, placeholders and options) is in the load review's subscan; these pin the
pieces: every subscription word in the page sits in something a release build hides, and the server's words."""
import os
import re
import tempfile
import time
import unittest

from gw import config, features
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import UI
from gw.vault import Vault

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class ReleaseBuildWordsTest(unittest.TestCase):
    def test_every_subscription_word_in_the_page_is_hidden_without_pass_through(self):
        html = read("gw", "static", "index.html")
        # shown only where subscriptions aren't built in: no-subs-note (the initech's review 8, note 3)
        hidden_by = ('class="subs-only"', 'id="subs-', 'id="conn-sub-text"', 'value="subscription"', "subs-only {",
                     'class="no-subs-note"', ".no-subs-note {")
        for n, line in enumerate(html.splitlines(), 1):
            if re.search(r"subscri", line, re.I):
                self.assertTrue(any(h in line for h in hidden_by), f"index.html:{n} {line.strip()[:120]}")

    def test_page_code(self):
        js = read("gw", "static", "app.js")
        # step 1 kept, its subscription choice grayed with the amber line (the initech's review 7, note 2)
        self.assertNotIn("ADD.step = 2; }", js)
        self.assertIn('choice("add-sub", "My agent signs in with a subscription", "", \'disabled aria-describedby="add-sub-wait"\')', js)
        self.assertIn('if (!sb.available) return;', js)
        self.assertIn('if (opt && !sb.available) opt.remove();', js)                                # no type to pick
        self.assertIn('document.body.classList.toggle("no-subs", !sb.available);', js)
        self.assertIn("${subsOn() ? `<li><b>Subscriptions:</b>", js)
        self.assertIn('if (c.kind === "subscription" && !subsOn()) return [SIGNIN_REFUSED, ""];', js)

    def test_usage_tab_words(self):
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "r.db"))
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        ui = UI(cfg, reg, EventHub())
        self.addCleanup(ui.db.close)
        self.addCleanup(setattr, features, "SUBSCRIPTIONS", features.SUBSCRIPTIONS)
        features.SUBSCRIPTIONS = False
        s = ui.savings_data(1, time.time())
        self.assertNotRegex(s["avoided"]["how"] + s["subscription"]["how"] + " ".join(s["how"]), r"(?i)subscri")
        features.SUBSCRIPTIONS = True
        s = ui.savings_data(1, time.time())
        self.assertIn("subscription traffic included", s["avoided"]["how"])          # a developer build: as before


if __name__ == "__main__":
    unittest.main()
