# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""F3 (Nov 9): a build without subscription pass-through (every beta and public build, initech, Oct 30) must not tell
anyone to sign in with a subscription. The setup guide's "Connect a provider" step said, in every build, "If your
agent signs in with its own subscription (for example Claude Code with Pro or Max), skip this step"; a beta user
following it was refused. The real-browser check is harness.flight_rehearsal (a --no-subscriptions copy of gw/)."""
import os
import re
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


class SubscriptionWordingTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(STATIC, "app.js"), encoding="utf-8") as f:
            self.js = f.read()

    def test_guide_skip_sentence_gone_with_the_guide(self):
        # the sentence lived in the old pop-up guide, removed after the re-flight (initech, Nov 11); Add an agent's
        # subscription choice is grayed with "Function Awaiting Providers' Approval" in builds without pass-through
        # (the initech's review 7, note 2)
        self.assertNotIn("skip this step", self.js)
        self.assertIn("${AWAITING}", self.js)

    def test_no_ungated_plan_names(self):
        # every "Pro or Max" line is gated on pass-through being available
        for line in self.js.splitlines():
            if "Pro or Max" in line:
                self.assertIn("available", line)


if __name__ == "__main__":
    unittest.main()
