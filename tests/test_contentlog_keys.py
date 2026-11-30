# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit HAL-008: the content log hides whatever looks like a key anywhere in a request body (message text, tool-call
arguments, tool results), not only a remote MCP server's credentials; base64 images, hex digests and code names
stay as sent."""
import base64
import hashlib
import json
import os
import random
import tempfile
import time
import unittest

from gw import contentlog

NOW = 1_800_000_000.0
H = contentlog.HIDDEN
# synthetic look-alikes, built at run time (no real key has these values)
ANT = "sk-" + "ant-api03-" + "AbCdEfGhIjKlMnOp0123456789qrstUVWX"
PROJ = "sk-" + "proj-" + "Zy9Xw8Vu7Ts6Rq5Po4Nm3Lk2"
GW = "gw-" + "3f9aB7c6D5e4F3a2b1C0d9e8"
GHP = "ghp" + "_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
AWS = "AKIA" + "ABCDEFGHIJKL2345"
GOOG = "AIza" + "SyA1b2C3d4E5f6G7h8I9j0KlMnOpQrStUvW"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N"
PEM_BODY = "MIIBOgIBAAJBAKj34GkxFhD90vcNLYLInFEX6Ppy1tPf9Cnzj4p4WGeKLs1Pt8Qu"
PEM = "-----BEGIN RSA PRIVATE KEY-----\n" + PEM_BODY + "\n-----END RSA PRIVATE KEY-----"  # gitleaks:allow (synthetic)
SECRETS = [ANT, PROJ, GW, GHP, AWS, GOOG, JWT, PEM_BODY]


class HideKeysTest(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(tempfile.mkdtemp(), "content")

    def saved(self, body) -> bytes:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        p = contentlog.write(self.dir, "j", raw, now=NOW)
        with open(p, "rb") as f:
            return f.read()

    def assertNoSecrets(self, saved: bytes, secrets=SECRETS):
        for s in secrets:
            self.assertNotIn(s.encode(), saved, s[:12])
            self.assertNotIn(json.dumps(s)[1:-1].encode(), saved, s[:12])   # nor JSON-escaped (the PEM's \n)

    def test_key_in_message_text(self):
        """OpenAI chat and Anthropic messages: the agent pasted keys into the conversation."""
        text = (f"my keys: {ANT} and {PROJ}; dashboard token {GW}; github {GHP}; aws {AWS}; maps {GOOG}; "
                f"session {JWT}\n{PEM}")
        for body in ({"model": "gpt-4o", "messages": [{"role": "user", "content": text}]},
                     {"model": "claude", "system": text, "messages": [
                         {"role": "user", "content": [{"type": "text", "text": text}]}]}):
            saved = self.saved(body)
            self.assertNoSecrets(saved)
            out = json.loads(saved)
            self.assertIn("my keys: " + H, json.dumps(out))
            self.assertIn("-----BEGIN RSA PRIVATE KEY-----" + H + "-----END RSA PRIVATE KEY-----", json.dumps(out)
                          .replace("\\n", ""))
            self.assertEqual(out["model"], body["model"])

    def test_key_in_tool_call_arguments_and_results(self):
        args = json.dumps({"cmd": f"curl -H 'Authorization: Bearer {PROJ}' https://api.example.com",
                           "env": {"OPENAI_API_KEY": PROJ}, "url": "postgres://app:Pa55word9@db.internal/x"})
        body = {"model": "gpt-4o", "messages": [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "run", "arguments": args}}]},
            {"role": "tool", "tool_call_id": "c1", "content": f"export ANTHROPIC_API_KEY={ANT}\npassword: hunter22"}]}
        saved = self.saved(body)
        self.assertNoSecrets(saved, [PROJ, ANT, "Pa55word9", "hunter22"])
        out = json.loads(saved)
        args_out = out["messages"][0]["tool_calls"][0]["function"]["arguments"]
        self.assertIn("Bearer " + H, args_out)
        self.assertIn("postgres://app:" + H + "@db.internal/x", args_out)
        self.assertEqual(out["messages"][1]["content"], f"export ANTHROPIC_API_KEY={H}\npassword: {H}")
        # Anthropic: tool_use input is an object, its member named like a secret is hidden whole
        body = {"model": "claude", "messages": [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "login", "input": {"user": "ana", "password": "short"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": f"token={GW}"}]}]}
        saved = self.saved(body)
        self.assertNoSecrets(saved, [GW, '"short"'])
        out = json.loads(saved)
        self.assertEqual(out["messages"][0]["content"][0]["input"], {"user": "ana", "password": H})

    def test_labelled_values(self):
        cases = {"password=hunter22 next": f"password={H} next",
                 "DB_PASSWORD: Tr0ub4dor": f"DB_PASSWORD: {H}",
                 '"client_secret": "abcdEFGH1234"': f'"client_secret": "{H}"',  # gitleaks:allow (synthetic)
                 "api_key=Abc123def456Ghi": f"api_key={H}",  # gitleaks:allow (synthetic)
                 "x-api-key: fake-0123456789abcdefXYZ": f"x-api-key: {H}",
                 "Authorization: Basic dXNlcjpwYXNzd29yZA": f"Authorization: Basic {H}",
                 "https://bob:s3cr3t-pw@example.com/x": f"https://bob:{H}@example.com/x"}
        for text, want in cases.items():
            self.assertEqual(contentlog.hide_keys(text), want, text)

    def test_ordinary_content_is_left_as_sent(self):
        """Base64 images and files, hex digests, code and lower-case names: nothing hidden, the bytes as sent."""
        rnd = random.Random(8)      # fixed data: the same bytes on every run and machine
        png = base64.b64encode(rnd.randbytes(30000)).decode()
        url_b64 = base64.urlsafe_b64encode(rnd.randbytes(3000)).decode()
        sha = hashlib.sha256(b"x").hexdigest()
        code = ("def cache_key_for(request):\n    key = self.cache_key_for(request)\n    token = get_token()\n"
                "    password = prompt_password()\n    return hf_hub_download(repo)\n")
        body = {"model": "gpt-4o", "prompt_cache_key": "tenant-a-session-17", "max_tokens": 100, "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": f"commit {sha[:12]}, file sha256 {sha}; branch gw-builder-shift-report; "
                                         f"see sk-learn docs; uuid 123e4567-e89b-12d3-a456-426614174000\n{code}"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}},
                {"type": "text", "text": url_b64}]}]}
        raw = json.dumps(body).encode()
        self.assertEqual(self.saved(raw), raw)

    def test_non_json_body_saved_as_sent(self):
        """Only JSON bodies reach the content log (the chat path parses them first); anything else is saved as is,
        unchecked, as documented."""
        self.assertEqual(self.saved(b"not json " + ANT.encode()), b"not json " + ANT.encode())

    def test_long_and_hostile_bodies_stay_fast(self):
        """Every pattern reads a body once: label-like runs (key:key:..., ab-ab-...) were quadratic in a first draft
        (56 s for 200 KB)."""
        parts = ["key:" * 50000, "token=" * 30000, "password=" * 20000, "ab-" * 60000, "a://u:" * 30000,
                 "sk-a" * 40000, "Bearer " * 30000, base64.urlsafe_b64encode(random.Random(9).randbytes(600000)).decode()]
        t0 = time.perf_counter()
        for p in parts:
            contentlog.hide_keys(p)
        self.assertLess(time.perf_counter() - t0, 10.0)   # ~0.3 s here; generous for slow CI machines

    def test_same_result_as_every_pattern_everywhere(self):
        """hide_keys runs a pattern only where it could match (speed); the result must be what running all of them
        over the whole text gives, also for the four non-ASCII letters re's IGNORECASE matches to ASCII ones."""
        def everywhere(text):
            for pat in contentlog.KEY_PATTERNS:
                text = pat.sub(contentlog._hide_match, text)
            return text
        frags = ["sk-", "sk_", "gw-", "ghp_", "github_pat_", "xoxb-", "r8_", "AKIA", "ASIA", "AIza", "eyJ", ".",
                 "Bearer ", "BEARER\t", "bearer\n", "Basic ", "Token ", "password", "PASSWORD", "Passwd", "pwd",
                 "passphrase", "secret", "client_secret", "secret-key", "SECRET_KEY", "api_key", "x-api-key", "apikey",
                 "access_token", "refresh-token", "id-token", "token", "key", "Key", "authorization", "AUTHORIZATION",
                 "=", ":", " = ", ": ", '"', "'", ";", "(", ")", "@", "://", "https://", "user:",
                 "-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----", "\n", " ", "Abcdefgh" + "12345678",
                 "abcdefghijklmnopqrstuv", "Zq9", "x" * 20, "\u0130", "\u0131", "\u017f", "\u212a", "\u00e9",
                 "\u00df", "pa\u017f\u017fword",
                 "\u212aey", "to\u212aen", "authori\u0130ation", "api_\u212aey"]
        rnd = random.Random(8)
        hidden = 0
        for _ in range(30000):
            text = "".join(rnd.choice(frags) for _ in range(rnd.randint(1, 14)))
            want = everywhere(text)
            self.assertEqual(contentlog.hide_keys(text), want, repr(text))
            hidden += want != text
        self.assertGreater(hidden, 3000)    # the inputs do reach the patterns (~6,400 here)
        value = "Abcdefgh" + "12345678"
        for longest in ("apikey=", "clientsecret=", "refresh_token=", "Refresh-Token: ", "bearer_token=", "x-api-key=",
                        "client_secret=", "CLIENT-SECRET: ", "secret_key=", "Bearer ", "github_pat_", "glpat-",
                        "nvapi-", "xoxb-"):
            for text in (longest + value, "a " + longest + value + " b", "(" + longest + value + ")"):
                want = everywhere(text)
                self.assertNotEqual(want, text, text)
                self.assertEqual(contentlog.hide_keys(text), want, text)
        for name in ("gw/contentlog.py", "gw/proxy.py", "README.md"):   # ordinary code and prose, keys talked about
            with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name),
                      encoding="utf-8") as f:
                text = f.read()
            self.assertEqual(contentlog.hide_keys(text), everywhere(text), name)

    def test_patterns_run_only_where_they_could_match(self):
        """With all 8 patterns tried over every string, a 1 MB conversation took ~130 ms in the request path
        (~0.3 ms before HAL-008); text with nothing a pattern starts from runs none of them."""
        calls = []

        class Counted:
            def __init__(self, pat):
                self.pat = pat

            def sub(self, *a):
                calls.append("sub")
                return self.pat.sub(*a)

            def match(self, *a):
                calls.append("match")
                return self.pat.match(*a)
        text = "\n".join(f"def step_{i}(rows): return [r.get('name') for r in rows if r]  # plain code, a URL "
                         f"https://example.com/p/{i}, see -- notes" for i in range(1000))
        orig = list(contentlog.KEY_PATTERNS)
        contentlog.KEY_PATTERNS[:] = [Counted(p) for p in orig]
        try:
            self.assertEqual(contentlog.hide_keys(text), text)
            self.assertEqual(calls, [])
            contentlog.hide_keys(text + " api_key = " + GW)
            self.assertLess(len(calls), 30)     # only near the one label
        finally:
            contentlog.KEY_PATTERNS[:] = orig


if __name__ == "__main__":
    unittest.main()
