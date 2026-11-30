# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A conversation kept on OpenAI's side that crosses the upgrade to 0.6.1. 0.6.0 stored tool-call arguments up to
300 characters as sent (HAL-001 made every one a digest). Read by 0.6.1, such a chain must (1) not be stored again
with readable arguments (each turn's copy gets a new 6-hour expiry, so they'd outlive the old row for as long as
the conversation goes on) and (2) compare with the new turns, so a loop is stopped as if no upgrade happened
(found by harness.upgrade_check, Nov 7: v0.6.0 -> e7db726 stopped 4 turns later than a fresh conversation and
re-stored the arguments in all 6 new rows)."""
import json
import unittest

from gw import rules

ARGS = '{"cmd": "curl -H token-abc http://svc/health"}'
RESULT = "curl: (7) Failed to connect to svc port 80: Connection refused"


def raw(n: int) -> list:
    """n turns of the same call and result, as the agent sent them."""
    out = []
    for i in range(n):
        out.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "shell", "arguments": ARGS}}]})
        out.append({"role": "tool", "tool_call_id": f"c{i}", "content": RESULT})
    return out


def as_060(chain: list) -> list:
    """The same chain in 0.6.0's stored form: arguments (under 300 characters) as sent, the rest digests."""
    out = []
    for m in chain:
        m = dict(m)
        if m.get("tool_calls"):
            m["tool_calls"] = [{**tc, "function": {**tc["function"], "arguments": ARGS}} for tc in m["tool_calls"]]
        out.append(m)
    return out


class ChainUpgradeTest(unittest.TestCase):
    def test_old_chain_reads_as_new(self):
        new_prior = rules.compact_chain(raw(3))
        old_prior = as_060(new_prior)
        self.assertIn("token-abc", json.dumps(old_prior))     # the fixture really is the old form
        view = {"messages": [{"role": "system", "content": "You are a coder."}] + raw(1)}
        v_old, c_old = rules.chain_view(view, old_prior, 1)
        v_new, c_new = rules.chain_view(view, new_prior, 1)
        self.assertEqual(c_old, c_new)          # stored as if 0.6.1 had kept it all along
        self.assertEqual(v_old, v_new)          # and the loop stop reads the same
        self.assertNotIn("token-abc", json.dumps(c_old))
        self.assertNotIn("curl", json.dumps(c_old))

    def test_new_chain_unchanged(self):
        prior = rules.compact_chain(raw(2))
        _, chain = rules.chain_view({"messages": []}, prior)
        self.assertEqual(chain, prior)          # digests aren't digested again

    def test_loop_count_carries_across(self):
        """The loop stop decides on the upgraded chain as on the same conversation never upgraded."""
        for n in range(1, 9):
            old_prior = as_060(rules.compact_chain(raw(n)))
            view_old, _ = rules.chain_view({"messages": raw(1)}, old_prior)
            view_new, _ = rules.chain_view({"messages": raw(1)}, rules.compact_chain(raw(n)))
            self.assertEqual(view_old, view_new, n)

    def test_odd_entries_kept(self):
        """Whatever else an old row holds passes through as before: no arguments, dict arguments, non-JSON text."""
        prior = [{"role": "user", "content": "gw-digest:ab"},
                 {"role": "assistant", "content": None, "tool_calls": [
                     {"id": "a", "type": "function", "function": {"name": "x"}},
                     {"id": "b", "type": "function", "function": {"name": "y", "arguments": {"k": "secret-1"}}},
                     {"id": "c", "type": "function", "function": {"name": "z", "arguments": "not json secret-2"}},
                     "junk"]}]
        _, chain = rules.chain_view({"messages": []}, prior)
        self.assertEqual(chain[0], prior[0])
        calls = chain[1]["tool_calls"]
        self.assertEqual(calls[0], prior[1]["tool_calls"][0])
        self.assertEqual(calls[3], "junk")
        self.assertNotIn("secret", json.dumps(chain))

    def test_new_chain_read_without_parsing(self):
        """A 0.6.1 chain is read on every Responses request: its digests are recognised as written, without a JSON
        parse per stored call (that parse added ~100 us per request on a full chain)."""
        prior = rules.compact_chain(raw(rules.CHAIN_KEEP // 2))
        loads = rules.json.loads
        calls = []
        rules.json.loads = lambda *a, **k: calls.append(a) or loads(*a, **k)
        try:
            _, chain = rules.chain_view({"messages": []}, prior)
        finally:
            rules.json.loads = loads
        self.assertEqual(chain, prior)
        self.assertEqual(calls, [])

    def test_digest_check_same_as_parse(self):
        """The quick check decides every argument text exactly as parsing it would."""
        def parsed(a):
            try:
                x = json.loads(a) if isinstance(a, str) and '"gw-digest"' in a else None
            except ValueError:
                return False
            return isinstance(x, dict) and set(x) == {"gw-digest"}
        good = json.dumps({"gw-digest": rules._digest("<task-notification> x")})
        cases = [good, json.dumps({"gw-digest": rules._digest({"k": 1})}), '{"gw-digest": "x"}',
                 '{"gw-digest":"gw-digest:' + "a" * 64 + '"}', '{"gw-digest": 1, "b": 2}', ARGS, None, 5,
                 '{"gw-digest": "gw-digest:' + "a" * 64 + '\n"}', '{"gw-digest": "gw-digest:' + "a" * 64 + '\\"}']
        for i in range(len(good)):
            for ch in '"\\{} a0\n:':
                cases.append(good[:i] + ch + good[i + 1:])
        for c in cases:
            self.assertEqual(rules._digested(c), parsed(c), repr(c))


if __name__ == "__main__":
    unittest.main()
