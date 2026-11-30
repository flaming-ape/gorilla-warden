"""OpenAI cache writes (F2): read from the answer's usage and priced at the row's write rate.

OpenAI's prompt-caching guide (read 2026-11-11): GPT-5.6 and later bill cache writes at 1.25x input ("30m") and
2.5x ("12h", Responses API only); input_tokens counts ordinary input, reads and writes together; the Responses
usage splits writes by TTL in input_tokens_details.cache_write_tokens_details. Chat Completions reports
prompt_tokens_details.cache_write_tokens with no split. Earlier models: "No additional cache-write charge".
"""
import unittest

from gw import providers
from gw.formats import OPENAI, usage_from_response
from gw.pricing import Usage, cost


def responses_answer(total, cached, written, ttl_30m=None, ttl_12h=None):
    details = {"cached_tokens": cached, "cache_write_tokens": written}
    if ttl_30m is not None or ttl_12h is not None:
        details["cache_write_tokens_details"] = {"ttl_30m_tokens": ttl_30m or 0, "ttl_12h_tokens": ttl_12h or 0}
    return {"status": "completed", "output": [],
            "usage": {"input_tokens": total, "input_tokens_details": details, "output_tokens": 0}}


def chat_answer(prompt, cached, written):
    return {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 0,
                                     "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written}}}


class ResponsesUsage(unittest.TestCase):
    def setUp(self):
        self.a = providers.get("openai-responses")

    def test_guide_example_split(self):
        # the guide's own example: 12000 input, 4000 cached, 7000 written (3000 for 30 m, 4000 for 12 h)
        u = self.a.usage(responses_answer(12000, 4000, 7000, 3000, 4000))
        self.assertEqual((u.input, u.cache_read, u.cache_write, u.cache_write_1h), (1000, 4000, 7000, 4000))
        self.assertEqual(u.total_input, 12000)   # rate limits still see the whole input

    def test_luna_priced_at_write_rates(self):
        u = self.a.usage(responses_answer(12000, 4000, 7000, 3000, 4000))
        # gpt-6-luna: $0.10 input, $0.01 cached, $0.125 30-minute write, $0.25 12-hour write (per million)
        want = (1000 * 0.10 + 4000 * 0.01 + 3000 * 0.125 + 4000 * 0.25) / 1e6
        self.assertAlmostEqual(cost("gpt-6-luna", u), want, places=12)
        # higher than the old count (writes at the input rate)
        old = (8000 * 0.10 + 4000 * 0.01) / 1e6
        self.assertGreater(cost("gpt-6-luna", u), old)

    def test_without_split_all_30m(self):
        u = self.a.usage(responses_answer(10000, 0, 6000))
        self.assertEqual((u.input, u.cache_write, u.cache_write_1h), (4000, 6000, 0))
        self.assertAlmostEqual(cost("gpt-5.6-luna", u), (4000 * 0.20 + 6000 * 0.25) / 1e6, places=12)

    def test_split_without_total_keeps_12h(self):
        u = self.a.usage(responses_answer(10000, 0, 0, 0, 5000))
        self.assertEqual((u.input, u.cache_write, u.cache_write_1h), (5000, 5000, 5000))

    def test_no_writes_unchanged(self):
        u = self.a.usage({"usage": {"input_tokens": 900, "input_tokens_details": {"cached_tokens": 300},
                                    "output_tokens": 5}})
        self.assertEqual((u.input, u.cache_read, u.cache_write, u.output), (600, 300, 0, 5))

    def test_odd_counts_never_negative(self):
        u = self.a.usage(responses_answer(100, 80, 50))
        self.assertEqual(u.input, 0)


class ChatCompletionsUsage(unittest.TestCase):
    def test_writes_read_and_priced(self):
        u = usage_from_response(chat_answer(10000, 2000, 5000), OPENAI)
        self.assertEqual((u.input, u.cache_read, u.cache_write, u.cache_write_1h), (3000, 2000, 5000, 0))
        want = (3000 * 0.20 + 2000 * 0.02 + 5000 * 0.25) / 1e6
        self.assertAlmostEqual(cost("gpt-5.6-luna", u), want, places=12)

    def test_earlier_model_writes_at_input_rate(self):
        # gpt-5.4 has no write price: "No additional cache-write charge", so the bill is as before
        u = usage_from_response(chat_answer(10000, 0, 5000), OPENAI)
        self.assertAlmostEqual(cost("gpt-5.4", u), 10000 * 2.50 / 1e6, places=12)


class OtherProvidersUnchanged(unittest.TestCase):
    def test_anthropic_one_hour_write(self):
        # claude-haiku-4-5: $1 input, $1.25 5-minute write, 1-hour write = 2x input
        u = Usage(input=1000, cache_write=3000, cache_write_1h=1000)
        self.assertAlmostEqual(cost("claude-haiku-4-5", u), (1000 * 1.0 + 2000 * 1.25 + 1000 * 2.0) / 1e6,
                               places=12)


if __name__ == "__main__":
    unittest.main()
