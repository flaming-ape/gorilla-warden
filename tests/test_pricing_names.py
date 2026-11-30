# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Other spellings of a priced model are priced as it (audit F-003/F-004, initech, Nov 2): a router's or SDK's
prefix, capitals, Bedrock ids, Vertex's @date, a -latest alias, Gemini's versions. A different product with its own
price isn't a spelling and stays unpriced unless it has its own row."""
import unittest

from gw.pricing import Usage, canonical, cost, name_forms, price_of, same_model, standin


class PricingNamesTest(unittest.TestCase):
    def test_spellings_of_a_priced_model(self):
        for name, base in (("anthropic/claude-sonnet-4-6", "claude-sonnet-4-6"),
                           ("Claude-Sonnet-4-6", "claude-sonnet-4-6"),
                           ("claude-sonnet-4-6@20260101", "claude-sonnet-4-6"),
                           ("us.anthropic.claude-sonnet-4-6-20260101-v1:0", "claude-sonnet-4-6"),
                           ("anthropic.claude-sonnet-4-6-20260101-v1:0", "claude-sonnet-4-6"),
                           ("claude-sonnet-4-6-latest", "claude-sonnet-4-6"),
                           ("models/gemini-2.5-flash", "gemini-2.5-flash"),
                           ("gemini-2.5-flash-001", "gemini-2.5-flash"),
                           ("gemini-2.5-flash-preview-09-2025", "gemini-2.5-flash"),
                           ("grok-4.7-latest", "grok-4.7"),
                           ("openai/gpt-4o", "gpt-4o"), ("GPT-4o", "gpt-4o"),
                           ("gpt-4o-2024-08-06", "gpt-4o"), ("o3-2025-04-16", "o3")):
            with self.subTest(name):
                self.assertIs(price_of(name), price_of(base))
                self.assertIsNotNone(price_of(name))
                self.assertEqual(canonical(name), base)

    def test_other_products_stay_unpriced(self):
        for name in ("o3-pro-unknown-sku", "gpt-5-codex-unknown", "made-up-model", ""):
            self.assertIsNone(price_of(name), name)

    def test_exact_row_wins_over_a_spelling(self):
        forms = name_forms("Claude-Sonnet-4-6-latest")
        self.assertEqual(forms[0], "Claude-Sonnet-4-6-latest")
        self.assertIn("claude-sonnet-4-6", forms)

    def test_same_model(self):
        self.assertTrue(same_model("gemini-2.5-flash", "gemini-2.5-flash-001"))
        self.assertTrue(same_model("claude-haiku-4-5", "claude-haiku-4-5-20251001"))
        self.assertFalse(same_model("claude-opus-5-5", "claude-sonnet-5-5"))

    def test_standin_price(self):
        p = standin([15, 75])
        self.assertEqual(cost("no-such-model", Usage(input=1_000_000, output=1_000_000), p), 90.0)
        self.assertEqual(cost("no-such-model", Usage(input=1_000_000, cache_read=1_000_000), p), 30.0)  # reads at input
        self.assertEqual(cost("no-such-model", Usage(input=1_000_000)), 0.0)
        # a priced model keeps its own price
        self.assertEqual(cost("gpt-4o", Usage(input=1_000_000), p), cost("gpt-4o", Usage(input=1_000_000)))
        self.assertIsNone(standin(None))


if __name__ == "__main__":
    unittest.main()
