# SPDX-License-Identifier: Apache-2.0
"""Today's dollar figures use one format, so the same money reads the same everywhere.

Found Nov 7 (preview-flight walk): the API spend tile showed $0.00 while the Warden's
"Spent today" showed $0.001 for the same requests (fmtUsd vs fmtUsdFine)."""
import os
import re
import unittest

APP = os.path.join(os.path.dirname(__file__), "..", "gw", "static", "app.js")


class SpendDecimalsTest(unittest.TestCase):
    def setUp(self):
        with open(APP, encoding="utf-8") as f:
            self.src = f.read()

    def test_tiny_amounts_stay_visible(self):
        # review 5, note 6: fmtUsd itself keeps enough digits under $1 (tests/test_review5.py runs it)
        self.assertIn("const fmtUsdFine = fmtUsd;", self.src)
        self.assertIn("const d = Math.min(6, Math.max(2, Math.ceil(-Math.log10(a)) + 1));", self.src)

    def test_todays_spend_and_savings_use_the_fine_format(self):
        # the "Spent today" tile under the flow went in the layout pass (Nov 12); the row's API spend shows it
        for pat in (r'\["API spend", (\w+)\(t\.api_usd\)',
                    r'\["Bloat removed", (\w+)\(t\.saved_usd\)',
                    r"(\w+)\(d\.warden\.saved_today\)"):
            found = re.findall(pat, self.src)
            self.assertTrue(found, pat)
            self.assertEqual(set(found), {"fmtUsdFine"}, pat)

    def test_connection_spend_today_uses_the_fine_format(self):
        found = re.findall(r"(\w+)\(c\.spend_today\)", self.src)
        self.assertTrue(found)
        self.assertEqual(set(found), {"fmtUsdFine"})


if __name__ == "__main__":
    unittest.main()
