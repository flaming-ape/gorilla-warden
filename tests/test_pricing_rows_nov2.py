# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Prices checked on the providers' pages 2026-11-02 (audit F-004, audit F-001: a model with no row cost $0,
so a dollar limit on it never fired). Figures are the pages' (USD per 1M tokens)."""
import unittest

from gw import pricing
from gw.pricing import Usage

NOV_2 = 1793577600          # 2026-11-02 00:00 UTC
DEC_1, JAN_1 = 1796083200, 1798761600

# every model the check confirmed a per-token price for (models priced only per image / minute / second /
# character have no row: see the pricing docstring)
CONFIRMED = """
gpt-5-codex gpt-5.1-codex gpt-5.1-codex-mini gpt-5.1-codex-max gpt-5.2-codex gpt-5.3-codex codex-mini-latest o3-pro
chatgpt-4o-latest gpt-5-chat-latest gpt-5.1-chat-latest gpt-5.2-chat-latest chat-latest gpt-5.1 gpt-5.2 gpt-5.2-pro
gpt-5-pro gpt-5.4 gpt-5.4-pro gpt-5.4-mini gpt-5.4-nano gpt-5.5 gpt-5.5-pro gpt-5.5-cyber gpt-5.6-sol gpt-5.6-terra
gpt-5.6-luna gpt-5.6-cyber gpt-6-astra gpt-6-astra-law gpt-6-sol gpt-6.1-sol gpt-6.1-terra gpt-6-luna gpt-6-rosalind
gpt-rosalind-research gpt-rosalind-discovery gpt-5-search-api o1 o1-pro o3-mini gpt-4o-2024-05-13
gpt-4-turbo-2024-04-09 gpt-4-0613 gpt-3.5-turbo gpt-3.5-turbo-0125 text-embedding-3-small text-embedding-3-large
text-embedding-ada-002 omni-moderation-latest gpt-image-1 gpt-image-1-mini gpt-image-1.5 chatgpt-image-latest
gpt-image-2 gpt-image-2.5-sunburst gpt-image-2.5-flare gpt-4o-mini-tts gpt-4o-transcribe gpt-4o-mini-transcribe
gpt-4o-transcribe-diarize gpt-5 gpt-5-mini gpt-5-nano gpt-4o gpt-4o-mini gpt-4.1 gpt-4.1-mini gpt-4.1-nano o3 o4-mini
claude-opus-4-5-20251101 claude-opus-4-5 claude-sonnet-4-5-20250929 claude-sonnet-4-5 claude-opus-4-1-20250805
claude-opus-4-1 claude-opus-4-20250514 claude-sonnet-4-20250514 claude-3-5-haiku-20241022 claude-fable-5-1
claude-mythos-5-1 claude-fable-5 claude-mythos-5 claude-opus-5-5 claude-opus-5 claude-opus-4-8 claude-opus-4-7
claude-opus-4-6 claude-sonnet-5-5 claude-sonnet-5 claude-sonnet-4-6 claude-haiku-5-5 claude-haiku-4-5
gemini-embedding-001 gemini-embedding-2 gemini-3.1-pro-preview-customtools gemini-3.5-transcribe
gemini-3.5-transcribe-live gemini-omni-1.1-flash gemini-3.8-live gemini-3.8-live-extended-thinking
gemini-3.1-flash-live-preview gemini-nano-banana-2.1 gemini-3.1-flash-image gemini-3.1-flash-lite-image
gemini-3-pro-image gemini-3.8-flash-tts gemini-3.8-flash-lite-tts gemini-3.1-flash-tts-preview
gemini-2.5-flash-preview-tts gemini-2.5-pro-preview-tts gemini-2.5-flash-native-audio-preview-12-2025
gemini-robotics-er-2-preview gemini-4-argon gemini-3.8-flash gemini-3.6-flash gemini-3.5-flash-lite
gemini-3.1-pro-preview gemini-3.1-flash-lite gemini-3-flash-preview gemini-2.5-pro gemini-2.5-flash
gemini-2.5-flash-lite grok-4.7 grok-4.6 grok-4.5 grok-4.3 grok-4.20-0309-reasoning grok-4.20-0309-non-reasoning
grok-4.20-multi-agent-0309 grok-build-0.1
""".split()


def rates(model, now=NOV_2):
    p = pricing.price_of(model, now)
    return (p.input, p.output, p.cache_read) if p else None


class ConfirmedRowsTest(unittest.TestCase):
    def test_every_confirmed_model_priced_and_verified(self):
        for m in CONFIRMED:
            with self.subTest(model=m):
                p = pricing.price_of(m, NOV_2)
                self.assertIsNotNone(p)
                self.assertTrue(p.verified)

    def test_sample_per_provider(self):
        for m, want in (
                ("gpt-6-astra", (10.00, 50.00, 1.00)), ("gpt-6.1-sol", (2.00, 10.00, 0.10)),
                ("gpt-5.6-luna", (0.20, 1.20, 0.02)), ("gpt-5.5", (5.00, 30.00, 0.50)),
                ("gpt-5.4-nano", (0.20, 1.25, 0.02)), ("o3-pro", (20.00, 80.00, 20.00)),     # no cached price
                ("gpt-5.1-codex", (1.25, 10.00, 0.125)), ("codex-mini-latest", (1.50, 6.00, 0.375)),
                ("chat-latest", (5.00, 30.00, 0.50)), ("text-embedding-3-small", (0.02, 0.0, 0.02)),
                ("claude-opus-4-5-20251101", (5.00, 25.00, 0.50)), ("claude-sonnet-4-5", (3.00, 15.00, 0.30)),
                ("claude-opus-4-1", (15.00, 75.00, 1.50)), ("claude-3-5-haiku-20241022", (0.80, 4.00, 0.08)),
                ("claude-sonnet-5-5", (2.00, 10.00, 0.10)), ("claude-opus-5-5", (4.00, 20.00, 0.20)),
                ("gemini-3.1-pro-preview-customtools", (2.00, 12.00, 0.20)), ("gemini-embedding-001", (0.15, 0.0, 0.15)),
                ("gemini-3.8-flash-tts", (0.50, 9.00, 0.50)), ("gemini-robotics-er-2-preview", (1.00, 5.00, 0.10)),
                ("grok-4.5", (2.00, 6.00, 0.30)), ("grok-build-0.1", (1.00, 2.00, 0.20))):
            with self.subTest(model=m):
                self.assertEqual(rates(m), want)

    def test_openai_cache_writes_only_where_published(self):
        self.assertEqual(pricing.price_of("gpt-6-astra").cache_write, 12.50)
        self.assertEqual(pricing.price_of("gpt-5.6-cyber").cache_write, 15.625)
        self.assertEqual(pricing.price_of("gpt-6-luna").cache_write, 0.125)
        for m in ("gpt-5", "gpt-5.5", "gpt-4o", "o3", "gpt-6-astra-law"):
            with self.subTest(model=m):
                self.assertEqual(pricing.price_of(m).cache_write, 0.0)
        # a row without a write price charges writes at the input rate ("No additional cache-write charge"; before
        # F2 OpenAI writes weren't read at all and this asserted $0)
        u = Usage(input=0, cache_write=100_000)
        self.assertAlmostEqual(pricing.cost("gpt-5", u), 100_000 * pricing.price_of("gpt-5").input / 1e6)
        self.assertAlmostEqual(pricing.cost("gpt-6-sol", u), 0.25)

    def test_openai_long_context_card(self):
        # >272K input tokens: the long card (2x for all, one multiple per row)
        short = Usage(input=272_000, output=1_000_000)
        long = Usage(input=272_001, output=1_000_000)
        self.assertAlmostEqual(pricing.cost("gpt-5.4", short), (272_000 * 2.50 + 1_000_000 * 15.00) / 1e6)
        self.assertAlmostEqual(pricing.cost("gpt-5.4", long), 2 * (272_001 * 2.50 + 1_000_000 * 15.00) / 1e6)
        self.assertEqual(pricing.price_of("gpt-5.4-mini").long_from, 0)


class AliasRowsTest(unittest.TestCase):
    def test_alias_rows_win_over_strips(self):
        for alias, want in (("gpt-4o-2024-05-13", (5.00, 15.00, 5.00)),        # not gpt-4o's 2.50 / 10
                            ("gpt-4o-2024-08-06", (2.50, 10.00, 1.25)),        # the default snapshot is gpt-4o
                            ("gpt-5.1-codex-mini", (0.25, 2.00, 0.025)),       # gpt-5-mini's price, not gpt-5.1's
                            ("grok-build-latest", (2.00, 6.00, 0.30)),         # grok-4.5, not grok-build-0.1
                            ("grok-code-fast-1", (1.00, 2.00, 0.20)), ("grok-code-fast-1-0825", (1.00, 2.00, 0.20)),
                            ("grok-4.20", (1.25, 2.50, 0.20)), ("grok-4.20-non-reasoning-latest", (1.25, 2.50, 0.20)),
                            ("grok-4.20-multi-agent-beta-0309", (1.25, 2.50, 0.20)),
                            ("chatgpt-4o-latest", (5.00, 15.00, 5.00)), ("gpt-5-chat-latest", (1.25, 10.00, 0.125))):
            with self.subTest(alias=alias):
                self.assertEqual(rates(alias), want)

    def test_aliases_same_model_as_target(self):
        self.assertEqual(pricing.canonical("grok-code-fast-1"), "grok-build-0.1")
        self.assertEqual(pricing.canonical("grok-build-latest"), "grok-4.5")
        self.assertTrue(pricing.same_model("grok-4.20-beta", "grok-4.20-0309-reasoning"))
        self.assertFalse(pricing.same_model("grok-4.20-beta", "grok-4.20-0309-non-reasoning"))


class PremiumTest(unittest.TestCase):
    def test_openai_fast_mode_per_model(self):
        for m, want in (("gpt-5.5", 2.5), ("gpt-4o", 1.7), ("gpt-4.1", 1.75), ("o3", 1.75), ("gpt-5-mini", 1.8),
                        ("gpt-4o-mini", 0.25 / 0.15), ("o4-mini", 2.0 / 1.10), ("gpt-4o-2024-05-13", 1.75),
                        ("gpt-5", 2.0), ("gpt-6-astra", 2.0), ("gpt-5.6-sol", 2.0), ("o3-pro", 2.0)):
            with self.subTest(model=m):
                p = pricing.price_of(m)
                self.assertAlmostEqual(pricing.premium_mult(p, False, "priority"), want)
                self.assertEqual(pricing.premium_mult(p, False, "default"), 1.0)
        u = Usage(input=100_000, cache_read=100_000, output=100_000, service_tier="priority")   # short context
        self.assertAlmostEqual(pricing.cost("gpt-5.5", u), (12.50 + 1.25 + 75.00) / 10)  # the page's Fast row
        self.assertAlmostEqual(pricing.cost("gpt-4o", u), (4.25 + 2.125 + 17.00) / 10)

    def test_other_providers_ignore_priority(self):
        for m in ("claude-sonnet-4-6", "grok-4.7", "gemini-2.5-flash"):
            with self.subTest(model=m):
                self.assertEqual(pricing.premium_mult(pricing.price_of(m), False, "priority"), 1.0)

    def test_opus_4_8_fast_mode_priced(self):
        p = pricing.price_of("claude-opus-4-8")
        self.assertEqual((p.input * p.fast_mult, p.output * p.fast_mult), (10.00, 50.00))
        self.assertEqual(pricing.premium_mult(pricing.price_of("claude-sonnet-4-6"), True, None), 1.0)


class ScheduledTest(unittest.TestCase):
    def test_gemini_2_5_rerouted_dec_1(self):
        self.assertEqual(rates("gemini-2.5-pro"), (1.25, 10.00, 0.125))
        self.assertEqual(rates("gemini-2.5-pro", DEC_1), (0.75, 3.75, 0.075))         # gemini-3.8-flash rates
        self.assertEqual(pricing.price_of("gemini-2.5-pro", DEC_1).long_from, 0)
        self.assertEqual(rates("gemini-2.5-pro", JAN_1), (1.50, 7.50, 0.15))
        self.assertEqual(rates("gemini-2.5-flash", DEC_1), (0.30, 2.50, 0.03))        # gemini-3.5-flash-lite rates

    def test_jan_1_rises(self):
        self.assertEqual(rates("gemini-3.8-flash-tts", JAN_1), (1.00, 18.00, 1.00))
        self.assertEqual(rates("gemini-3.8-flash-lite-tts", JAN_1), (1.00, 12.00, 1.00))
        self.assertEqual(rates("gemini-robotics-er-2-preview", JAN_1), (2.00, 10.00, 0.20))

    def test_table_date(self):
        self.assertEqual(pricing.TABLE_DATE, NOV_2)


if __name__ == "__main__":
    unittest.main()
