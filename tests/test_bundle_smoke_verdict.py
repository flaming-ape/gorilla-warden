# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""harness/bundle_smoke.py's real-provider check is pass/fail only (reviewer, Oct 18): it passes on Anthropic's own 401
for the fake key, and fails on everything else, including the answers it used to report as "info"."""
import json
import unittest

from harness import bundle_smoke

ANTHROPIC_401 = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"},
                            "request_id": "req_011CgABoWy8A1C1K7tSrfMDL"})


class ProviderVerdictTest(unittest.TestCase):
    def test_anthropic_refusing_the_fake_key_passes(self):
        verdict, detail = bundle_smoke.provider_verdict(401, ANTHROPIC_401)
        self.assertEqual(verdict, "pass")
        self.assertIn("req_011CgABoWy8A1C1K7tSrfMDL", detail)

    def test_everything_else_fails(self):
        warden_401 = json.dumps({"type": "error", "error": {"type": "authentication_error",
                                                            "message": "Gorilla Warden: unknown agent token"}})
        for code, body in [
            (502, '{"error": {"message": "the provider\'s certificate isn\'t trusted on this computer"}}'),
            (502, '{"error": {"message": "could not connect to the provider"}}'),      # was "info"
            (401, warden_401),                                                          # a 401 without Anthropic's id
            (401, "not json"),
            (200, '{"data": []}'),                                                      # was "info"
            (403, '<html>blocked by your network</html>'),                              # was "info"
            (401, '["error"]'),
        ]:
            with self.subTest(code=code, body=body[:40]):
                self.assertEqual(bundle_smoke.provider_verdict(code, body)[0], "fail")


if __name__ == "__main__":
    unittest.main()
