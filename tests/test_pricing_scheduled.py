# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Announced price changes (gw/pricing.py SCHEDULED): the new rate from its start, the old one before, a dated
snapshot id follows its model, and a signed table made before the change can't hide it."""
import unittest

from gw import pricing
from gw.pricing import Price, Usage, cost, price_of

DEC1 = 1796083200     # 2026-12-01 00:00 UTC
JAN1 = 1798761600     # 2027-01-01 00:00 UTC


class ScheduledPricesTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(pricing.set_overrides, {})

    def test_rows_are_well_formed(self):
        for model, rows in pricing.SCHEDULED.items():
            self.assertIn(model, pricing.PRICES, model)          # a change to a model the table prices today
            starts = [s for s, _ in rows]
            self.assertEqual(starts, sorted(starts), model)
            for start, row in rows:
                self.assertGreater(start, pricing.TABLE_DATE, model)
                self.assertEqual(row.provider, pricing.PRICES[model].provider, model)
                self.assertTrue(row.input > 0 and row.output > 0, model)

    def test_google_rises_on_their_dates(self):
        u = Usage(input=1_000_000, output=1_000_000)
        for model, start, before, after in (("gemini-4-argon", DEC1, 12.0, 24.0),
                                            ("gemini-3.8-flash", JAN1, 4.5, 9.0),
                                            ("gemini-3.6-flash", JAN1, 4.5, 9.0)):
            p0, p1 = price_of(model, start - 1), price_of(model, start)
            self.assertAlmostEqual(p0.input + p0.output, before, msg=model)
            self.assertAlmostEqual(p1.input + p1.output, after, msg=model)
            self.assertAlmostEqual(p1.cache_read, 2 * p0.cache_read, msg=model)
        self.assertIs(price_of("gemini-4-argon-20261201", DEC1), price_of("gemini-4-argon", DEC1))
        self.assertIs(price_of("gemini-3.1-pro-preview", DEC1), pricing.PRICES["gemini-3.1-pro-preview"])    # not scheduled
        self.assertGreater(cost("gemini-4-argon", u), 0)      # the current time: one of the two rows

    def test_signed_table_made_before_the_change_does_not_hide_it(self):
        old = Price("google", 2.0, 10.0, 0.1, 2.0, 1024, True)
        pricing.set_overrides({"gemini-4-argon": old}, issued=DEC1 - 86400)
        self.assertIs(price_of("gemini-4-argon", DEC1 - 1), old)
        self.assertEqual(price_of("gemini-4-argon", DEC1).input, 4.0)

    def test_signed_table_made_after_the_change_wins(self):
        newer = Price("google", 3.0, 15.0, 0.15, 3.0, 1024, True)
        pricing.set_overrides({"gemini-4-argon": newer}, issued=DEC1 + 86400)
        self.assertIs(price_of("gemini-4-argon", DEC1 + 2 * 86400), newer)
        pricing.set_overrides({"gemini-4-argon": newer})      # issue time not given: the table's row, as before
        self.assertIs(price_of("gemini-4-argon", DEC1 + 1), newer)


if __name__ == "__main__":
    unittest.main()
