# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Probe round 22: stream accumulators keep an answer's pieces and join them once, in result(). Adding each delta to
a string copied the whole answer so far every time, so a long answer (32,000 deltas) took 1.4 s of event-loop time,
stalling every other agent's request. These check the rebuilt answer is the same as before."""
import json
import unittest

from gw import formats


def ev(**kw) -> str:
    return json.dumps(kw)


class AnthropicPiecesTest(unittest.TestCase):
    def test_text_thinking_signature_joined(self):
        a = formats.AnthropicAccumulator()
        a.add(ev(type="message_start", message={"id": "m", "model": "claude-x", "content": [], "usage": {"input_tokens": 3}}))
        a.add(ev(type="content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}))
        for p in ("let ", "me ", "think"):
            a.add(ev(type="content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": p}))
        a.add(ev(type="content_block_delta", index=0, delta={"type": "signature_delta", "signature": "sig"}))
        a.add(ev(type="content_block_start", index=1, content_block={"type": "text", "text": "He"}))
        for i in range(5000):
            a.add(ev(type="content_block_delta", index=1, delta={"type": "text_delta", "text": "llo"[i % 3]}))
        first = a.result()
        self.assertEqual(first["content"][0], {"type": "thinking", "thinking": "let me think", "signature": "sig"})
        self.assertEqual(first["content"][1]["text"], "He" + "llo" * (5000 // 3) + "ll")
        self.assertEqual(json.dumps(a.result()), json.dumps(first))    # result() can be asked again (a cut stream)

    def test_restarted_block_drops_old_pieces(self):
        a = formats.AnthropicAccumulator()
        a.add(ev(type="content_block_start", index=0, content_block={"type": "text", "text": ""}))
        a.add(ev(type="content_block_delta", index=0, delta={"type": "text_delta", "text": "old"}))
        a.add(ev(type="content_block_start", index=0, content_block={"type": "text", "text": ""}))
        a.add(ev(type="content_block_delta", index=0, delta={"type": "text_delta", "text": "new"}))
        self.assertEqual(a.result()["content"], [{"type": "text", "text": "new"}])

    def test_non_string_delta_still_refused(self):
        a = formats.AnthropicAccumulator()
        a.add(ev(type="content_block_start", index=0, content_block={"type": "text", "text": ""}))
        with self.assertRaises(TypeError):     # the proxy passes such an event on and doesn't cache the answer
            a.add(ev(type="content_block_delta", index=0, delta={"type": "text_delta", "text": 5}))
        a.add(ev(type="content_block_delta", index=0, delta={"type": "text_delta", "text": "ok"}))
        self.assertEqual(a.result()["content"][0]["text"], "ok")


class OpenAIPiecesTest(unittest.TestCase):
    def test_arguments_joined(self):
        a = formats.OpenAIAccumulator()
        a.add(ev(id="c", model="gpt-x", choices=[{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "t1", "type": "function", "function": {"name": "write", "arguments": ""}}]}}]))
        for i in range(3000):
            a.add(ev(id="c", choices=[{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "ab"[i % 2]}}]}}]))
        first = a.result()
        call = first["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual((call["id"], call["function"]["name"], call["function"]["arguments"]), ("t1", "write", "ab" * 1500))
        self.assertEqual(json.dumps(a.result()), json.dumps(first))


if __name__ == "__main__":
    unittest.main()
