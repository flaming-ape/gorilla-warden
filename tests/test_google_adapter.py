# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The Google (Gemini API) adapter's first slice (gw/providers/google.py, not registered yet): URL model and
streaming, the key header, usage with cache and thinking, calls, stop reasons, error shape."""
import json
import unittest
from unittest import mock

from gw import providers, rules
from gw.formats import SSEParser
from gw.providers.google import GoogleAdapter


def answer(parts, finish="STOP", **usage):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
            "usageMetadata": usage, "modelVersion": "gemini-2.5-flash-001"}


class GoogleAdapterTest(unittest.TestCase):
    a = GoogleAdapter()

    def test_registered(self):
        self.assertIsInstance(providers.ADAPTERS["google"], GoogleAdapter)
        self.assertIn("x-goog-api-key", providers.AUTH_HEADERS)

    def test_model_and_stream_from_the_url_and_back(self):
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        for path, stream in (("/v1beta/models/gemini-2.5-flash:generateContent", False),
                             ("/t/initech/team/bot/v1beta/models/gemini-2.5-flash:streamGenerateContent", True)):
            with self.subTest(path=path):
                self.assertTrue(self.a.matches(path))
                b = self.a.from_request(path, body)
                self.assertEqual((b["model"], b["stream"]), ("gemini-2.5-flash", stream))
                up, out = self.a.to_upstream(b)
                self.assertEqual(up, path[path.index("/v1beta"):])
                self.assertEqual(out, body)
        self.assertFalse(self.a.matches("/v1beta/models/gemini-2.5-flash:countTokens"))
        self.assertFalse(self.a.matches("/v1beta/models"))
        # model routing rewrites the body's model: the URL follows
        self.assertEqual(self.a.to_upstream({**body, "model": "gemini-2.5-flash-lite", "stream": True})[0],
                         "/v1beta/models/gemini-2.5-flash-lite:streamGenerateContent")

    def test_alt_sse_on_streams(self):
        q = self.a.upstream_query
        self.assertEqual(q("alt=json", {"stream": True}), "alt=sse")
        self.assertEqual(q("foo=1", {"stream": True}), "foo=1&alt=sse")
        self.assertEqual(q("", {"stream": False}), "")
        self.assertEqual(q("foo=1&alt=json", {}), "foo=1&alt=json")
        self.assertEqual(q("%24alt=proto&foo=1", {"stream": True}), "foo=1&alt=sse")   # Google's other spelling

    def test_stream_needs_alt_sse(self):
        """A stream without alt=sse expects one JSON array, which Warden doesn't give back: refused, with the fix."""
        r = self.a.query_refusal
        self.assertIsNone(r("alt=sse", {"stream": True}))
        self.assertIsNone(r("key=k&alt=sse", {"stream": True}))
        self.assertIsNone(r("", {"stream": False}))           # generateContent: no stream form to choose
        self.assertIsNone(r("alt=json", {}))
        for q in ("", "key=k", "alt=json", "alt=sse&alt=json"):
            self.assertIn("alt=sse", r(q, {"stream": True}) or "", q)
        self.assertIsNone(r("$alt=sse", {"stream": True}))
        self.assertIn("alt=sse", r("alt=sse&$alt=proto", {"stream": True}) or "")

    def test_batch_paths(self):
        for p in ("/v1beta/models/gemini-2.5-flash:batchGenerateContent", "/v1/models/x:asyncBatchEmbedContent"):
            self.assertTrue(self.a.is_batch(p) and providers.is_batch(p), p)
        for p in ("/v1beta/models/gemini-2.5-flash:generateContent", "/v1beta/batches/b1:cancel", "/v1/batches"):
            self.assertFalse(providers.is_batch(p), p)

    def test_generate_content_needs_json(self):
        """An answer in another form (SSE, protobuf) can't be read, so it would be paid for but logged with 0 tokens:
        refused. JSON, with or without options, is fine."""
        r = self.a.query_refusal
        for q in ("", "alt=json", "alt=JSON", "$alt=json;enum-encoding=int", "key=k"):
            self.assertIsNone(r(q, {}), q)
        for q in ("alt=sse", "alt=proto", "$alt=proto", "alt=json&$alt=media", "alt="):
            self.assertIn("JSON only", r(q, {}) or "", q)

    def test_query_credentials(self):
        with mock.patch.dict(providers.ADAPTERS, {"google": self.a}):
            self.assertEqual(providers.client_credential({}, "gw-", "alt=sse&key=gw-tok"), "gw-tok")
            # a token in the query wins over the agent's own key in a header, as between headers
            self.assertEqual(providers.client_credential({"x-goog-api-key": "AIza-own"}, "gw-", "key=gw-tok"), "gw-tok")
            self.assertEqual(providers.raw_credential({}, "key=AIza-own"), "AIza-own")
            strip = providers.strip_query_credentials
            self.assertEqual(strip("key=gw-tok&alt=sse", False, "gw-"), "alt=sse")      # a token: always out
            self.assertEqual(strip("key=AIza-own&alt=sse", False, "gw-"), "key=AIza-own&alt=sse")  # own key, no stored key
            self.assertEqual(strip("key=AIza-own&alt=sse", True, "gw-"), "alt=sse")     # a stored key replaces it
            self.assertEqual(strip("beta=true&x=%2F", True, "gw-"), "beta=true&x=%2F")  # none: byte for byte
        # without a format that reads ?key=, query strings are untouched
        with mock.patch.dict(providers.ADAPTERS, clear=True):
            self.assertEqual(providers.strip_query_credentials("key=gw-tok", True, "gw-"), "key=gw-tok")

    def test_key_header(self):
        self.assertEqual(self.a.credential({"x-goog-api-key": " fake-g "}), "fake-g")
        self.assertEqual(self.a.auth_headers("fake-g"), {"x-goog-api-key": "fake-g"})
        self.assertTrue(self.a.claims({"X-Goog-Api-Key": "x"}))
        self.assertFalse(self.a.claims({"Authorization": "Bearer x"}))

    def test_usage_cache_and_thinking(self):
        u = self.a.usage(answer([{"text": "ok"}], promptTokenCount=1000, cachedContentTokenCount=600,
                                candidatesTokenCount=50, thoughtsTokenCount=200, totalTokenCount=1250))
        self.assertEqual((u.input, u.cache_read, u.output), (400, 600, 250))
        # totalTokenCount is "prompt + tool-use prompt + thoughts + response candidates" (ai.google.dev/api/generate-content,
        # read 2026-10-31): the tool-use prompt is not inside promptTokenCount, so it is billed input on top
        u = self.a.usage(answer([{"text": "ok"}], promptTokenCount=1000, toolUsePromptTokenCount=300,
                                candidatesTokenCount=50, totalTokenCount=1350))
        self.assertEqual((u.input, u.cache_read, u.output), (1300, 0, 50))
        self.assertEqual(self.a.usage({}).total_input, 0)
        self.assertEqual(self.a.usage({"usageMetadata": {"promptTokenCount": "x", "candidatesTokenCount": -1}}).output, 0)

    def test_calls_text_and_ends(self):
        r = answer([{"text": "thinking...", "thought": True}, {"text": "Reading it."},
                    {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}])
        calls, text = self.a.calls(r)
        self.assertEqual(calls, [("read_file", json.dumps({"path": "a.py"}))])
        self.assertEqual(text, "Reading it.")
        self.assertTrue(self.a.has_answer(r) and self.a.finished(r) and self.a.ended(r))
        self.assertEqual(self.a.served_model(r, "gemini-2.5-flash"), "gemini-2.5-flash-001")
        cut = answer([{"text": "par"}], finish="MAX_TOKENS")
        self.assertTrue(self.a.truncated(cut) and self.a.finished(cut))
        blocked = answer([], finish="SAFETY")
        self.assertTrue(self.a.ended(blocked))
        self.assertFalse(self.a.finished(blocked) or self.a.has_answer(blocked))
        self.assertFalse(self.a.ended({"candidates": [{"content": {"parts": [{"text": "x"}]}}]}))   # mid-stream chunk
        self.assertEqual(self.a.calls({"candidates": "odd"}), ([], ""))

    def test_chat_view(self):
        body = {"model": "gemini-2.5-flash", "systemInstruction": {"parts": [{"text": "Be brief."}]},
                "tools": [{"functionDeclarations": [{"name": "read_file"}, {"name": "run"}]}],
                "generationConfig": {"maxOutputTokens": 512},
                "contents": [{"role": "user", "parts": [{"text": "Fix a.py"}]},
                             {"role": "model", "parts": [{"text": "plan", "thought": True}, {"text": "Reading."},
                                                         {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}},
                                                         {"functionCall": {"id": "c9", "name": "run", "args": {}}}]},
                             {"role": "user", "parts": [{"functionResponse": {"id": "c9", "name": "run", "response": {"ok": 1}}},
                                                        {"functionResponse": {"name": "read_file",
                                                                              "response": {"content": "x=1"}}}]},
                             {"role": "user", "parts": [{"inlineData": {"mimeType": "image/png", "data": "AA"}}]}]}
        v = self.a.chat_view(body)
        self.assertEqual(v["max_tokens"], 512)
        self.assertEqual([t["function"]["name"] for t in v["tools"]], ["read_file", "run"])
        m = v["messages"]
        self.assertEqual([x["role"] for x in m], ["system", "user", "assistant", "tool", "tool", "user"])
        self.assertEqual(m[2]["content"], "Reading.")
        self.assertEqual([tc["id"] for tc in m[2]["tool_calls"]], ["call-1-2", "c9"])
        self.assertEqual((m[3]["tool_call_id"], m[4]["tool_call_id"]), ("c9", "call-1-2"))   # by id, then by name
        self.assertEqual(m[4]["content"], json.dumps({"content": "x=1"}))
        self.assertEqual(m[5]["content"], [{"inlineData": {"mimeType": "image/png", "data": "AA"}}])
        self.assertEqual(self.a.chat_view(body), v)                       # stable ids: same history, same view
        self.assertEqual(self.a.chat_view({"contents": "odd", "tools": [1]})["messages"], [])
        self.assertEqual(self.a.answer_view(answer([{"functionCall": {"name": "run", "args": {"x": 1}}}]))[0]
                         ["tool_calls"][0]["function"], {"name": "run", "arguments": json.dumps({"x": 1})})

    def test_loop_stop_sees_a_google_loop_as_it_sees_the_same_openai_one(self):
        """The same stuck agent (one call, the same error back, again and again) in both formats: the loop stop
        trips at the same turn."""
        def google(n):
            contents = [{"role": "user", "parts": [{"text": "Fix a.py"}]}]
            for _ in range(n):
                contents += [{"role": "model", "parts": [{"functionCall": {"name": "run", "args": {"cmd": "make"}}}]},
                             {"role": "user", "parts": [{"functionResponse": {"name": "run",
                                                                              "response": {"error": "make: not found"}}}]}]
            return {"model": "gemini-2.5-flash", "contents": contents}

        def openai(n):
            msgs = [{"role": "user", "content": "Fix a.py"}]
            for k in range(n):
                msgs += [{"role": "assistant", "content": None, "tool_calls": [{"id": f"c{k}", "type": "function",
                          "function": {"name": "run", "arguments": json.dumps({"cmd": "make"})}}]},
                         {"role": "tool", "tool_call_id": f"c{k}", "content": json.dumps({"error": "make: not found"})}]
            return {"model": "gpt-5", "messages": msgs}
        first = {}
        for name, make in (("google", lambda n: self.a.chat_view(google(n))), ("openai", openai)):
            first[name] = next((n for n in range(1, 30) if rules.loop_detected(make(n), "openai", 5)), None)
        self.assertIsNotNone(first["openai"])
        self.assertEqual(first["google"], first["openai"])

    def test_stream_rebuilt_and_replayed(self):
        chunks = [{"candidates": [{"content": {"role": "model", "parts": [{"text": "Let me ", "thought": True}]}}],
                   "modelVersion": "gemini-2.5-flash-001", "responseId": "r1"},
                  {"candidates": [{"content": {"role": "model", "parts": [{"text": "think.", "thought": True}]}}]},
                  {"candidates": [{"content": {"role": "model", "parts": [{"text": "Read"}]}}]},
                  {"candidates": [{"content": {"role": "model", "parts": [{"text": "ing."}]}}]},
                  {"candidates": [{"content": {"role": "model", "parts": [
                      {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "sig1"}]},
                      "finishReason": "STOP", "safetyRatings": []}],
                   "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 9, "thoughtsTokenCount": 4}}]
        acc = self.a.accumulator()
        for c in chunks:
            acc.add(json.dumps(c))
        r = acc.result()
        self.assertEqual(r["candidates"][0]["content"]["parts"],
                         [{"text": "Let me think.", "thought": True}, {"text": "Reading."},
                          {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "sig1"}])
        self.assertEqual((r["modelVersion"], r["candidates"][0]["finishReason"]), ("gemini-2.5-flash-001", "STOP"))
        self.assertEqual(self.a.usage(r).output, 13)
        self.assertTrue(self.a.replayable(r) and self.a.ended(r))
        # replayed as an event stream and read back: the same answer
        p, again = SSEParser(), self.a.accumulator()
        for frame in self.a.sse(r):
            for _, data in p.feed(frame):
                again.add(data)
        self.assertEqual(again.result(), r)

    def test_stream_parts_not_rebuilt_are_not_cached(self):
        acc = self.a.accumulator()
        acc.add(json.dumps({"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "AA"}}]},
                                            "citationMetadata": {}}]}))
        self.assertFalse(self.a.replayable(acc.result()))
        with self.assertRaises(ValueError):
            self.a.accumulator().add('"overloaded"')

    def test_error_shape(self):
        self.assertEqual(self.a.error_body("rate_limit_error", "slow down"),
                         {"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}})
        self.assertEqual(self.a.error_message(json.dumps(self.a.error_body("x", "bad")).encode()), "bad")


if __name__ == "__main__":
    unittest.main()
