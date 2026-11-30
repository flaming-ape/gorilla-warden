# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The older OpenAI models are priced (initech, Oct 19: gpt-4o-mini showed $0.00 + ? on his mini-PC test, so a dollar
limit on it could never fire), including the dated names OpenAI's answers carry."""
import unittest

from gw import pricing


class OpenAIRowsTest(unittest.TestCase):
    def test_priced_with_dated_names(self):
        for model in ("gpt-4o", "gpt-4o-mini", "gpt-4o-mini-2024-07-18", "gpt-4.1", "gpt-4.1-mini-2025-04-14",
                      "gpt-4.1-nano", "o3", "o4-mini-2025-04-16"):
            with self.subTest(model=model):
                p = pricing.price_of(model)
                self.assertIsNotNone(p)
                self.assertEqual(p.provider, "openai")
                self.assertTrue(p.verified)     # checked on the providers' pages 2026-11-02

    def test_gpt_4o_mini_cost(self):
        # 1M fresh input, 1M cached input, 1M output: $0.15 + $0.075 + $0.60
        u = pricing.Usage(input=1_000_000, cache_read=1_000_000, output=1_000_000)
        self.assertAlmostEqual(pricing.cost("gpt-4o-mini-2024-07-18", u), 0.825)


if __name__ == "__main__":
    unittest.main()
