# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Gate 1 (docs/beta-ui-list.md item 6): presets for xAI (Grok) and Gemini's OpenAI-compatible address, and their
models priced, so a dollar limit on a Grok or Gemini agent can fire."""
import os
import tempfile
import unittest
from unittest import mock

from gw import pricing, providers, updatecheck
from gw.providers.catalog import CATALOG
from gw.registry import Registry
from gw.vault import Vault


class PresetTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.reg = Registry(os.path.join(self.d.name, "gw.db"), Vault(os.path.join(self.d.name, "k")))
        self.addCleanup(self.reg.close)      # before the folder goes: Windows can't delete an open database

    def test_default_addresses(self):
        cases = {"xai": ("https://api.x.ai/v1/chat/completions", "https://api.x.ai/v1/models"),
                 "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                            "https://generativelanguage.googleapis.com/v1beta/openai/models")}
        for preset, (chat, models) in cases.items():
            with self.subTest(preset=preset):
                self.assertEqual(CATALOG[preset]["fmt"], "openai")
                cid = self.reg.add_connection(preset, "api", preset, "", "fake-key")
                base = self.reg.connection(cid).base_url
                self.assertEqual(providers.upstream_url(base, "/v1/chat/completions"), chat)
                self.assertEqual(providers.upstream_url(base, providers.get("openai").models_path), models)

    def test_key_required(self):
        for preset in ("xai", "gemini"):
            with self.subTest(preset=preset):
                self.assertFalse(CATALOG[preset].get("key_optional"))


class PriceTest(unittest.TestCase):
    def test_rows(self):
        for model, provider in (("grok-4.7", "xai"), ("grok-build-0.1", "xai"), ("grok-4.20-0309-reasoning", "xai"),
                                ("gemini-2.5-flash", "google"), ("gemini-4-argon", "google")):
            with self.subTest(model=model):
                p = pricing.price_of(model)
                self.assertIsNotNone(p)
                self.assertEqual(p.provider, provider)
                self.assertTrue(p.verified)     # checked on the providers' pages 2026-11-02

    def test_grok_long_card_from_200k(self):
        # xAI: from 200K prompt tokens every token of the request is billed at 2x
        short = pricing.Usage(input=199_999, output=1_000_000)
        long = pricing.Usage(input=200_000, output=1_000_000)
        self.assertAlmostEqual(pricing.cost("grok-4.7", short), 0.199999 * 2.00 + 6.00)
        self.assertAlmostEqual(pricing.cost("grok-4.7", long), (0.2 * 2.00 + 6.00) * 2)

    def test_gemini_cached_and_long(self):
        u = pricing.Usage(input=1_000_000, cache_read=1_000_000, output=1_000_000)
        # the rates before Google's announced Dec 1, 2026 change (gw/pricing.py SCHEDULED): this test read the clock
        # and went red at 2026-12-01 00:00 UTC, when the product rightly switched to the new rates
        with mock.patch("gw.pricing.time.time", return_value=1796083200 - 1):
            self.assertAlmostEqual(pricing.cost("gemini-2.5-flash", u), 0.30 + 0.03 + 2.50)
            # 2.5 Pro above 200K: priced at 2x for all rates (output really 1.5x: counts high, the safe side)
            self.assertAlmostEqual(pricing.cost("gemini-2.5-pro", u), (1.25 + 0.125 + 10.00) * 2)
        with mock.patch("gw.pricing.time.time", return_value=1796083200):
            self.assertAlmostEqual(pricing.cost("gemini-2.5-flash", u), 0.30 + 0.03 + 2.50)
            # from Dec 1 served as gemini-3.8-flash: its rates, no long-prompt card
            self.assertAlmostEqual(pricing.cost("gemini-2.5-pro", u), 0.75 + 0.075 + 3.75)

    def test_priority_tier_only_for_openai(self):
        u = pricing.Usage(input=100_000, service_tier="priority")
        self.assertAlmostEqual(pricing.cost("grok-4.3", u), 0.125)

    def test_signed_table_may_carry_them(self):
        self.assertIn("xai", updatecheck.PROVIDERS)
        self.assertIn("google", updatecheck.PROVIDERS)


if __name__ == "__main__":
    unittest.main()
