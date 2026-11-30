# SPDX-License-Identifier: Apache-2.0
"""Bugs found by the post-audit review of the audit-fix branch (Nov 3), one test each; every test fails on 8b1bdd6."""
import base64
import json
import unittest

from multidict import CIMultiDict

from gw import providers
from gw.proxy import UNSET_ANSWER_TOKENS, _dot_segments, answer_allowance


class AnswerAllowance(unittest.TestCase):
    def test_negative_or_zero_is_unset(self):
        # a negative hold cancelled other requests' holds while in flight
        self.assertEqual(answer_allowance({"max_tokens": -1_000_000_000}), UNSET_ANSWER_TOKENS)
        self.assertEqual(answer_allowance({"max_tokens": -5, "n": 2}), 2 * UNSET_ANSWER_TOKENS)
        self.assertEqual(answer_allowance({"max_completion_tokens": "-1"}), UNSET_ANSWER_TOKENS)
        self.assertEqual(answer_allowance({"max_tokens": 0}), UNSET_ANSWER_TOKENS)

    def test_best_of_counts(self):
        self.assertEqual(answer_allowance({"max_tokens": 1000, "best_of": 5}), 5000)
        self.assertEqual(answer_allowance({"max_tokens": 1000, "best_of": 2, "n": 3}), 3000)

    def test_gemini_candidate_count(self):
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                "generationConfig": {"maxOutputTokens": 1000, "candidateCount": 8}}
        view = providers.get("google").chat_view(body)
        self.assertEqual(answer_allowance(view), 8000)


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


class EveryAuthorizationHeader(unittest.TestCase):
    """A request with two Authorization headers: the check read the first, the last was forwarded."""

    def test_google_token_in_second_header(self):
        h = CIMultiDict([("Authorization", "Bearer fake-other"), ("Authorization", "Bearer ya29.x")])
        self.assertTrue(providers.google_account_token(h))

    def test_chatgpt_token_in_second_header(self):
        h = CIMultiDict([("Authorization", "Bearer fake-other"),
                         ("Authorization", "Bearer " + _jwt({"iss": "https://auth.openai.com"}))])
        self.assertTrue(providers.chatgpt_signin(h))

    def test_single_plain_key_still_fine(self):
        h = CIMultiDict([("Authorization", "Bearer fake-sk-1234567890")])
        self.assertFalse(providers.google_account_token(h))
        self.assertFalse(providers.chatgpt_signin(h))


class DotSegments(unittest.TestCase):
    def test_encoded_any_depth(self):
        for p in ("/v1/files/%2e%2e/x", "/v1/files/%252e%252e/%252e%252e/v1/organization/api_keys",
                  "/v1/files/%2E/x", "/v1/files/%25252e%25252e/x", "/v1/files/..\\x", "/v1/a/%2e%2e%2fb"):
            self.assertTrue(_dot_segments(p), p)

    def test_ordinary_paths(self):
        for p in ("/v1/models", "/v1/files/file-abc.jsonl/content", "/v1beta/models/gemini-3.5-flash:generateContent",
                  "/v1/models/a..b", "/v1/files/name%20with%20space"):
            self.assertFalse(_dot_segments(p), p)


class ReserveRetry(unittest.TestCase):
    """The shared process's /reserve, retried by a proxy after a dropped connection, or arriving after its release."""

    def test_retry_does_not_count_itself(self):
        from gw.admission import Admission
        a = Admission()
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        self.assertTrue(a.reserve(scopes, 0.6, 100, rid=7)["ok"])
        r = a.reserve(scopes, 0.6, 100, rid=7)          # the same request again: fits once, so admitted
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(a.inflight["agent:initech:a:day"]), 1)

    def test_released_rid_not_held_again(self):
        from gw.admission import Admission
        a = Admission()
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        a.release(42, list(scopes), 0.0, 0)
        r = a.reserve(scopes, 0.1, 10, rid=42)
        self.assertFalse(r["ok"])
        self.assertFalse(a.inflight.get("agent:initech:a:day"))


class RepeatCounterBounded(unittest.TestCase):
    def test_many_active_names(self):
        from gw.alerts import KEEP, AlertBook
        t = [1000.0]
        a = AlertBook(clock=lambda: t[0])
        for i in range(5000):           # 5,000 names, all active within REPEAT_S
            t[0] += 0.001
            a._repeats(f"agent-{i}", "x")
        self.assertLessEqual(len(a._seen), 10 * KEEP)
        self.assertIn("agent-4999", a._seen)        # the newest kept
        for _ in range(4):                          # and a name's own count still works
            t[0] += 0.001
            n = a._repeats("agent-4999", "x")
        self.assertEqual(n, 5)


if __name__ == "__main__":
    unittest.main()
