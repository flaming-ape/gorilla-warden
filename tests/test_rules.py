# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import json
import unittest

from gw import rules
from gw.formats import ANTHROPIC, OPENAI


def anth_loop(pairs):
    """Anthropic body from [(tool, args, result), ...]."""
    msgs = [{"role": "user", "content": "go"}]
    for i, (name, args, result) in enumerate(pairs):
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": args}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": result}]})
    return {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": msgs,
            "tools": [{"name": "run", "input_schema": {}}, {"name": "check", "input_schema": {}}]}


def renumber(msgs, prefix):
    """The same messages with tool-call ids that don't clash with an earlier part of the conversation."""
    for m in msgs:
        for blk in m["content"] if isinstance(m["content"], list) else []:
            for k in ("id", "tool_use_id"):
                if k in blk:
                    blk[k] = prefix + blk[k]
    return msgs


class LoopTest(unittest.TestCase):
    def test_only_the_steps_compared_are_fingerprinted(self):
        # probe round 22: every tool result of the conversation went through the timing regex on every request
        from unittest import mock
        seen = []
        with mock.patch.object(rules, "_steady", side_effect=lambda t: seen.append(t) or t):
            b = anth_loop([("run", {"x": i}, f"out {i}") for i in range(300)] + [("run", {"x": 1}, "fail")] * 6)
            self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))
            self.assertLess(len(seen), 30)
            seen.clear()
            self.assertIsNone(rules.loop_detected(anth_loop([("run", {"x": i}, f"out {i}") for i in range(300)]),
                                                  ANTHROPIC, 6))
            self.assertLess(len(seen), 13)      # the last 12 steps at most: cycles of up to 6 calls (audit 2)

    def test_period_1(self):
        b = anth_loop([("run", {"x": 1}, "fail")] * 6)
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(anth_loop([("run", {"x": 1}, "fail")] * 5), ANTHROPIC, 6))

    def test_period_2(self):
        b = anth_loop([("run", {}, "restarted"), ("check", {}, "failing")] * 3)
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_parallel_calls_count_as_one_turn(self):
        """Three CI runs checked in parallel, still running on the second check, were 6 identical calls and
        stopped after 2 polls. Now parallel polls get the same 6 turns as polling one run."""
        def polls(jobs, rounds):
            msgs = [{"role": "user", "content": "Wait for the CI runs, then merge."}]
            for r in range(rounds):
                msgs.append({"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"r{r}j{j}", "name": "Bash", "input": {"command": f"gh run view {j}"}}
                    for j in range(jobs)]})
                msgs.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": f"r{r}j{j}", "content": f"run {j}: in_progress"}
                    for j in range(jobs)]})
            return {"messages": msgs}
        for jobs in (2, 3):
            self.assertIsNone(rules.loop_detected(polls(jobs, 5), ANTHROPIC, 6), jobs)
            self.assertIsNotNone(rules.loop_detected(polls(jobs, 6), ANTHROPIC, 6), jobs)
        # one call per turn is unchanged: a cycle of 2 or 3 calls is stopped after 6 steps
        self.assertIsNotNone(rules.loop_detected(anth_loop([("a", {}, "x"), ("b", {}, "y"), ("c", {}, "z")] * 2),
                                                 ANTHROPIC, 6))

    def test_polling_that_changes_is_fine(self):
        b = anth_loop([("check", {}, "pending")] * 4 + [("check", {}, "passed")])
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_timings_in_the_output_dont_hide_a_loop(self):
        """Before: a test run failing the same way each time, with a different "Ran ... in 0.0Xs", never stopped."""
        runs = [("run", {"cmd": "pytest"}, f"FAILED test_x\nRan 3 tests in 0.0{i}s\nreal\t0m1.{i}s\ntook {i} ms")
                for i in range(6)]
        self.assertIsNotNone(rules.loop_detected(anth_loop(runs), ANTHROPIC, 6))

    def test_waiting_with_a_moving_clock_is_progress(self):
        """Ages, elapsed columns and timestamps are how a wait shows progress (review finding): not a loop."""
        for out in ("web-1 0/1 ContainerCreating {i}5s", "in_progress 4m1{i}s", "abc Up {i} seconds",
                    "ETA 1{i} s remaining", "20:0{i}:33 status: pending"):
            runs = [("check", {"cmd": "poll"}, out.format(i=i)) for i in range(6)]
            self.assertIsNone(rules.loop_detected(anth_loop(runs), ANTHROPIC, 6), out)

    def test_counts_and_percentages_still_count_as_progress(self):
        runs = [("run", {"cmd": "status"}, f"{i}/6 done, {i * 15}% in 2.5s") for i in range(6)]
        self.assertIsNone(rules.loop_detected(anth_loop(runs), ANTHROPIC, 6))

    def test_a_person_stepping_in_ends_the_loop(self):
        # once stopped, the same history must not stay refused after a person types a new instruction
        b = anth_loop([("run", {"x": 1}, "fail")] * 6)
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))
        b["messages"].append({"role": "user", "content": "That isn't working. Try reading the log instead."})
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))
        b["messages"].append({"role": "assistant", "content": "OK."})
        b["messages"].append({"role": "user", "content": [{"type": "text", "text": "go on"}]})
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))
        # ... but the agent repeating itself 6 more times after that is a loop again
        b["messages"] += renumber(anth_loop([("run", {"x": 1}, "fail")] * 6)["messages"][1:], "u")
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_a_person_stepping_in_after_a_tool_result_ends_the_loop(self):
        """Claude Code merges the person's next message into the turn that carries the last tool result. Before,
        that message was ignored, so after a stop the session was refused again whatever the person typed."""
        b = anth_loop([("run", {"x": 1}, "fail")] * 6)
        b["messages"][-1]["content"].append({"type": "text", "text": "That isn't working. Read the log instead."})
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))
        # reminders a client attaches to every tool result aren't a person: the loop is still stopped
        b = anth_loop([("run", {"x": 1}, "fail")] * 6)
        for m in b["messages"][2::2]:
            m["content"].append({"type": "text", "text": "<system-reminder>The todo list is empty.</system-reminder>"})
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_automatic_notifications_dont_end_the_loop(self):
        b = anth_loop([("run", {"x": 1}, "fail")] * 3)
        b["messages"].append({"role": "user", "content": "<task-notification>build finished</task-notification>"})
        b["messages"] += renumber(anth_loop([("run", {"x": 1}, "fail")] * 3)["messages"][1:], "v")
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_different_screenshots_are_different_results(self):
        def shot(n):
            return [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": f"img{n}"}}]
        b = anth_loop([("computer", {"action": "screenshot"}, shot(i)) for i in range(6)])
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))
        b = anth_loop([("computer", {"action": "screenshot"}, shot(0)) for i in range(6)])
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))   # the very same screen 6 times still is


def first_stop(build, most=20, threshold=6):
    """The number of tool results after which the loop stop first fires on build(n), or None."""
    return next((n for n in range(1, most + 1) if rules.loop_detected(build(n), *build.fmt, threshold)), None)


def anth_with_text(text):
    """Anthropic: the same Bash failure n times, `text` (if any) added to every tool-result turn."""
    def build(n):
        b = anth_loop([("Bash", {"command": "make"}, "error: no rule to make target")] * n)
        for m in b["messages"][2::2]:
            if text:
                m["content"].append({"type": "text", "text": text})
        return b
    build.fmt = (ANTHROPIC,)
    return build


GROK_REMINDER = ("<system-reminder>\nYou have called the same tool (`read_file`) with the exact same arguments "
                 "4 times in a row and got the same result. Try something different.\n</system-reminder>")


def chat_with_user(after):
    """OpenAI chat: the same read_file call and result n times; after(k) is the user message (or None) the client
    sends after result k (1-based)."""
    def build(n):
        msgs = [{"role": "user", "content": "look at notes.txt"}]
        for k in range(1, n + 1):
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": f"c{k}", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "notes.txt"}'}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c{k}", "content": "1→nothing here\n"})
            if after(k):
                msgs.append({"role": "user", "content": after(k)})
        return {"model": "grok-code", "messages": msgs}
    build.fmt = (OPENAI,)
    return build


class ClientTextIsNotAPersonTest(unittest.TestCase):
    """Text a client adds itself to user messages restarted the loop count, so the loop stop never fired (audit
    Audit F-002; Grok Build's own repeat reminder). A person typing something new still restarts it."""

    def test_anthropic_tool_result_turns(self):
        self.assertEqual(first_stop(anth_with_text(None)), 6)                                               # A1
        self.assertEqual(first_stop(anth_with_text("Tool ran.")), 7)        # A2: its first time counts as typed
        self.assertEqual(first_stop(anth_with_text("<system-reminder>todo list empty</system-reminder>")), 6)  # A3
        self.assertEqual(first_stop(anth_with_text("<environment_details>cwd=/repo</environment_details>")), 6)  # A4
        self.assertEqual(first_stop(anth_with_text("<environment_details>cwd=/repo</environment_details>\n"
                                                   "<system-reminder>x</system-reminder>  ")), 6)

    def test_openai_chat(self):
        self.assertEqual(first_stop(chat_with_user(lambda k: None)), 6)                                    # O1
        self.assertEqual(first_stop(chat_with_user(lambda k: "continue")), 7)                              # O2
        self.assertEqual(first_stop(chat_with_user(lambda k: " continue\n")), 7)   # whitespace aside

    def test_grok_build_repeat_reminder(self):
        self.assertEqual(first_stop(chat_with_user(lambda k: GROK_REMINDER if k == 4 else None)), 6)
        self.assertEqual(first_stop(chat_with_user(lambda k: GROK_REMINDER if k % 4 == 0 else None)), 6)
        self.assertEqual(first_stop(chat_with_user(lambda k: GROK_REMINDER if k >= 4 else None)), 6)
        # a reminder left open (no closing tag) is still the client's
        self.assertEqual(first_stop(chat_with_user(lambda k: "<system-reminder>same call again" if k >= 4
                                                   else None)), 6)

    def test_a_person_typing_something_new_still_restarts_the_count(self):
        typed = {3: "try a different approach", 6: "read the README first", 9: "ok, now the other file"}
        self.assertIsNone(first_stop(chat_with_user(lambda k: typed.get(k)), most=11))
        # ... also when a client's reminder or wrapper comes with it
        self.assertIsNone(first_stop(chat_with_user(
            lambda k: f"<environment_details>cwd=/repo</environment_details>\n{typed[k]}" if k in typed else None),
            most=11))
        # and a person typing the same words again after a stop, with tool turns between, still counts
        b = chat_with_user(lambda k: "go on" if k in (6, 12) else None)
        self.assertIsNone(rules.loop_detected(b(12), OPENAI, 6))
        self.assertIsNone(rules.loop_detected(b(17), OPENAI, 6))      # 5 results after the second "go on" ...
        self.assertIsNotNone(rules.loop_detected(b(18), OPENAI, 6))   # ... and 6 are a loop again

    def test_in_turn_text_from_a_person_after_a_stop(self):
        b = anth_with_text(None)(6)
        b["messages"][-1]["content"].append({"type": "text", "text": "<system-reminder>r</system-reminder>"})
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))
        b["messages"][-1]["content"].append({"type": "text", "text": "That isn't working. Read the log instead."})
        self.assertIsNone(rules.loop_detected(b, ANTHROPIC, 6))

    def test_parallel_calls_and_short_runs_unchanged(self):
        b = {"model": "m", "messages": [{"role": "user", "content": "go"}, {"role": "assistant", "content": None,
             "tool_calls": [{"id": f"p{i}", "type": "function", "function": {"name": "read_file",
                             "arguments": "{}"}} for i in range(6)]}]
             + [{"role": "tool", "tool_call_id": f"p{i}", "content": "same"} for i in range(6)]
             + [{"role": "user", "content": "continue"}]}
        self.assertIsNone(rules.loop_detected(b, OPENAI, 6))
        self.assertIsNone(rules.loop_detected(chat_with_user(lambda k: GROK_REMINDER)(5), OPENAI, 6))

    def test_google_format(self):
        from gw.providers.google import GoogleAdapter

        def build(n, text):
            contents = [{"role": "user", "parts": [{"text": "look at notes.txt"}]}]
            for k in range(n):
                contents.append({"role": "model", "parts": [
                    {"functionCall": {"name": "read_file", "args": {"path": "notes.txt"}}}]})
                parts = [{"functionResponse": {"name": "read_file", "response": {"out": "nothing here"}}}]
                contents.append({"role": "user", "parts": parts + ([{"text": text(k + 1)}] if text(k + 1) else [])})
            return GoogleAdapter().chat_view({"contents": contents})

        def stop(text):
            return next((n for n in range(1, 15) if rules.loop_detected(build(n, text), OPENAI, 6)), None)
        self.assertEqual(stop(lambda k: None), 6)
        self.assertEqual(stop(lambda k: "continue"), 7)
        self.assertEqual(stop(lambda k: GROK_REMINDER if k >= 4 else None), 6)
        typed = {3: "try another file", 7: "stop and summarise"}.get
        self.assertIsNone(rules.loop_detected(build(12, typed), OPENAI, 6))
        self.assertIsNotNone(rules.loop_detected(build(13, typed), OPENAI, 6))   # 6 results after the last


class TrimTest(unittest.TestCase):
    def test_clean_keeps_facts(self):
        text = "\x1b[32mok\x1b[0m\nbar 10%\rbar 50%\rbar 100%\n" + "warn\n" * 10 + "FACT-abcd: owner=x\nend"
        out = rules.clean_text(text)
        self.assertIn("FACT-abcd: owner=x", out)
        self.assertNotIn("\x1b", out)
        self.assertIn("bar 100%", out)
        self.assertNotIn("bar 10%", out)
        self.assertIn("[previous line repeated 9 more times]", out)

    def test_lone_surrogates_in_tool_results(self):
        """JSON escapes such as "\\ud800" decode to text UTF-8 can't encode. Hashing it made the loop stop and
        trim's duplicate check raise UnicodeEncodeError: a Warden 500 (the surrogate fuzz, Oct 16)."""
        bad = "x\ud800" * 300
        self.assertIsNotNone(rules.loop_detected(anth_loop([("run", {"x": 1}, bad)] * 6), ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(anth_loop([("run", {"x": 1}, bad + str(i)) for i in range(6)]),
                                              ANTHROPIC, 6))
        b = anth_loop([("run", {"x": 1}, bad), ("run", {"x": 2}, bad), ("run", {"x": 3}, bad[:-1] + "\udfff")])
        self.assertGreater(rules.trim(b, ANTHROPIC), 0)
        res = [m["content"][0]["content"] for m in b["messages"][2::2]]
        self.assertEqual(res[0], bad)
        self.assertTrue(res[1].startswith("[Output identical"))   # the duplicate still found
        self.assertEqual(res[2], bad[:-1] + "\udfff")             # a different surrogate is different text

    def test_trim_never_grows_a_result(self):
        # twelve one-letter lines became "x" plus a 39-character note: trim "removed" -17 characters
        b = {"messages": [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "content": "x\n" * 12}]}]}
        self.assertEqual(rules.trim(b, ANTHROPIC), 0)
        self.assertEqual(b["messages"][0]["content"][0]["content"], "x\n" * 12)

    def test_trim_leaves_a_text_that_isnt_a_string_to_the_provider(self):
        # "text": null in a tool result's list was a TypeError in trim: a 500, which SDKs retry, not the provider's 400
        for bad in (None, 5):
            b = {"messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": bad}]}]}]}
            self.assertEqual(rules.trim(b, ANTHROPIC), 0)
            self.assertEqual(b["messages"][0]["content"][0]["content"], [{"type": "text", "text": bad}])
            o = {"messages": [{"role": "tool", "tool_call_id": "c", "content": [{"type": "text", "text": bad}]}]}
            self.assertEqual(rules.trim(o, "openai"), 0)

    def test_clean_leaves_content_that_only_looks_like_noise(self):
        code = "def f():\n" + "    x = 1\n" * 3 + "    return x\n"
        self.assertEqual(rules.clean_text(code), code)                  # a few repeated code lines
        crlf = "a,b\r\n1,2\r\n3,4\r\n"
        self.assertEqual(rules.clean_text(crlf), crlf)                  # Windows line endings
        mac = "id,name\rr1,a\rr2,b\r"
        self.assertEqual(rules.clean_text(mac), mac)                    # CR-separated data
        self.assertEqual(rules.clean_text("Downloading x 1/3\rDownloading x 3/3\r\n"), "Downloading x 3/3\r\n")

    def test_duplicate_result_replaced_later_kept_earlier(self):
        big = "line %d\n" * 100 % tuple(range(100))
        b = anth_loop([("run", {}, big), ("check", {}, "x"), ("run", {}, big)])
        rules.trim(b, ANTHROPIC)
        results = [blk["content"] for m in b["messages"] if m["role"] == "user" and isinstance(m["content"], list)
                   for blk in m["content"]]
        self.assertEqual(results[0], big)
        self.assertTrue(results[2].startswith("[Output identical"))

    def test_duplicate_kept_when_provider_clears_old_tool_results(self):
        # Anthropic context editing clears the oldest tool results (and compaction summarises old turns) before
        # the model reads them: a later repeat pointing "see above" would then point at nothing
        big = "line %d\n" * 100 % tuple(range(100))
        for edits, kept in (([{"type": "clear_tool_uses_20250919"}], True), ([{"type": "compact_20260112"}], True),
                            ([{"type": "clear_thinking_20251015"}], False), ([], False)):
            b = anth_loop([("run", {}, big), ("check", {}, "x"), ("run", {}, big)])
            b["context_management"] = {"edits": edits}
            rules.trim(b, ANTHROPIC)
            last = [blk["content"] for m in b["messages"] if m["role"] == "user" and isinstance(m["content"], list)
                    for blk in m["content"]][2]
            self.assertEqual(last == big, kept, edits)

    def test_trim_is_stable_across_turns(self):
        big = "same\n" * 50 + "\x1b[1mz\x1b[0m"
        b1 = anth_loop([("run", {}, big)])
        b2 = anth_loop([("run", {}, big), ("check", {}, "y")])
        rules.trim(b1, ANTHROPIC)
        rules.trim(b2, ANTHROPIC)
        self.assertEqual(b1["messages"][:3], b2["messages"][:3])


class CacheKeyTest(unittest.TestCase):
    def test_stream_flag_ignored_model_not(self):
        a = {"model": "gpt-5", "messages": [{"role": "user", "content": "x"}]}
        self.assertEqual(rules.cache_key(a, OPENAI), rules.cache_key(dict(a, stream=True), OPENAI))
        self.assertNotEqual(rules.cache_key(a, OPENAI), rules.cache_key(dict(a, model="gpt-5-mini"), OPENAI))

    def test_eligibility(self):
        self.assertFalse(rules.cache_eligible({}, "deterministic_only"))
        self.assertTrue(rules.cache_eligible({"temperature": 0}, "deterministic_only"))
        self.assertTrue(rules.cache_eligible({}, "always"))
        self.assertFalse(rules.cache_eligible({"temperature": 0}, "off"))


class MarkerTest(unittest.TestCase):
    def test_single_shot_needs_recent_reuse(self):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 10, "system": "policy " * 3000,
                "messages": [{"role": "user", "content": "classify"}]}
        self.assertEqual(rules.add_markers(json.loads(json.dumps(body)), ANTHROPIC, lambda k: False), [])
        b = json.loads(json.dumps(body))
        self.assertEqual(rules.add_markers(b, ANTHROPIC, lambda k: True), ["prefix"])
        self.assertIn("cache_control", b["system"][0])

    def test_never_more_than_four(self):
        b = anth_loop([("run", {}, "r")] * 3)
        b["system"] = "s " * 3000
        for m in b["messages"][:4]:
            if isinstance(m["content"], list):
                m["content"][0]["cache_control"] = {"type": "ephemeral"}
        rules.add_markers(b, ANTHROPIC, lambda k: True)
        self.assertLessEqual(rules._count_markers(b), 4)

    def test_openai_untouched(self):
        self.assertEqual(rules.add_markers({"model": "gpt-5", "messages": []}, OPENAI, lambda k: True), [])


class RoutingTest(unittest.TestCase):
    def test_policies(self):
        b = anth_loop([("run", {}, "ok")])
        self.assertIsNone(rules.route_target(b, ANTHROPIC, "off", "claude-haiku-4-5"))
        self.assertEqual(rules.route_target(b, ANTHROPIC, "tool_steps", "claude-haiku-4-5"), "claude-haiku-4-5")
        err = anth_loop([("run", {}, "Error: boom")])
        self.assertIsNone(rules.route_target(err, ANTHROPIC, "tool_steps", "claude-haiku-4-5"))
        first = {"messages": [{"role": "user", "content": "x"}], "tools": [{"name": "run"}]}
        self.assertIsNone(rules.route_target(first, ANTHROPIC, "tool_steps", "claude-haiku-4-5"))

    def test_tool_steps_rejects_final_text(self):
        req = anth_loop([("run", {}, "ok")])
        text = {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"}
        call = {"content": [{"type": "tool_use", "id": "a", "name": "run", "input": {}}], "stop_reason": "tool_use"}
        bad = {"content": [{"type": "tool_use", "id": "a", "name": "rm_rf", "input": {}}], "stop_reason": "tool_use"}
        self.assertFalse(rules.routed_ok(text, req, ANTHROPIC, "tool_steps"))
        self.assertTrue(rules.routed_ok(call, req, ANTHROPIC, "tool_steps"))
        self.assertFalse(rules.routed_ok(bad, req, ANTHROPIC, "tool_steps"))

    def test_openai_parallel_calls_one_failed_not_routed(self):
        """Probe 11A: OpenAI parallel tool calls come back as one tool message each; only the last was checked,
        so a failed earlier one still sent the next step to the cheaper model (Anthropic checked them all)."""
        calls = [{"id": i, "type": "function", "function": {"name": "run", "arguments": json.dumps({"c": c})}}
                 for i, c in (("a", "make"), ("b", "ls"))]
        b = {"tools": [{"type": "function", "function": {"name": "run", "parameters": {}}}], "messages": [
            {"role": "user", "content": "build and list"},
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "a", "content": "Error: make failed"},
            {"role": "tool", "tool_call_id": "b", "content": "a.py b.py"}]}
        self.assertIsNone(rules.route_target(b, OPENAI, "tool_steps", "gpt-5-mini"))
        b["messages"][2]["content"] = "built"
        self.assertEqual(rules.route_target(b, OPENAI, "tool_steps", "gpt-5-mini"), "gpt-5-mini")


if __name__ == "__main__":
    unittest.main()


class ThinkingStreamTest(unittest.TestCase):
    def test_thinking_blocks_round_trip(self):
        from gw.formats import SSEParser, accumulator, anthropic_sse
        resp = {"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
                "content": [{"type": "thinking", "thinking": "plan " * 20, "signature": "sig123"},
                            {"type": "redacted_thinking", "data": "opaque"},
                            {"type": "text", "text": "hi"},
                            {"type": "tool_use", "id": "t", "name": "run", "input": {"a": 1}}],
                "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 9}}
        acc, p = accumulator(ANTHROPIC), SSEParser()
        for ev in anthropic_sse(resp):
            for _, d in p.feed(ev):
                acc.add(d)
        self.assertEqual(acc.result()["content"], resp["content"])


class PricingTest(unittest.TestCase):
    def test_dated_ids(self):
        from gw.pricing import price_of
        self.assertIs(price_of("claude-haiku-4-5-20251001"), price_of("claude-haiku-4-5"))
        self.assertIsNone(price_of("claude-haiku-4-5-extra"))
        self.assertIsNone(price_of("unknown-model"))


class CacheTTLPricingTest(unittest.TestCase):
    def test_one_hour_writes_cost_double_input(self):
        from gw.formats import usage_from_response
        from gw.pricing import cost
        resp = {"usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0,
                          "cache_creation_input_tokens": 1_000_000,
                          "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1_000_000}}}
        u = usage_from_response(resp, ANTHROPIC)
        self.assertAlmostEqual(cost("claude-opus-5-5", u), 8.00)   # 2 x $4 input
        u.cache_write_1h = 0
        self.assertAlmostEqual(cost("claude-opus-5-5", u), 5.00)   # 5-minute write price


class LoopVariantsTest(unittest.TestCase):
    def test_reworded_description_still_a_loop(self):
        b = anth_loop([("run", {"command": "python3 check.py", "description": f"check #{i}"}, "starting")
                       for i in range(6)])
        self.assertIsNotNone(rules.loop_detected(b, ANTHROPIC, 6))

    def event_loop(self, n, with_tools=False, vary=False):
        msgs = [{"role": "user", "content": "wait until healthy"}]
        for i in range(n):
            reply = [{"type": "text", "text": "Still starting. Monitoring..."}]
            if with_tools:
                reply.append({"type": "tool_use", "id": f"t{i}", "name": "run", "input": {}})
            msgs.append({"role": "assistant", "content": reply})
            if with_tools:
                msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}",
                                                          "content": f"result {i}"}]})
            else:
                text = (f"status update {i}: still starting" if vary   # changing, human-style messages
                        else "<task-notification>status=starting</task-notification>")
                msgs.append({"role": "user", "content": [{"type": "text", "text": text}]})
        return {"messages": msgs}

    def test_event_loop_detected(self):
        self.assertIsNotNone(rules.loop_detected(self.event_loop(6), ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(self.event_loop(5), ANTHROPIC, 6))

    def test_changing_events_or_tool_work_is_not_a_loop(self):
        self.assertIsNone(rules.loop_detected(self.event_loop(10, vary=True), ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(self.event_loop(10, with_tools=True), ANTHROPIC, 6))


class IdleNotificationLoopTest(unittest.TestCase):
    def convo(self, n, marker="<task-notification>", tools_every=None):
        msgs = [{"role": "user", "content": "wait until healthy"}]
        for i in range(n):
            reply = [{"type": "text", "text": "Still starting."}]
            if tools_every and i % tools_every == 0:
                reply.append({"type": "tool_use", "id": f"t{i}", "name": "run", "input": {}})
            msgs.append({"role": "assistant", "content": reply})
            if tools_every and i % tools_every == 0:
                msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": f"x{i}"}]})
            else:
                msgs.append({"role": "user", "content": [{"type": "text", "text": f"{marker}<task-id>id{i}</task-id> event {i}"}]})
        return {"messages": msgs}

    def test_varied_notifications_acknowledged_idly(self):
        self.assertIsNotNone(rules.loop_detected(self.convo(8), ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(self.convo(7), ANTHROPIC, 6))

    def fan_out(self, ids):
        msgs = [{"role": "user", "content": "review these 10 modules in parallel"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": f"a{i}", "name": "Agent",
                                                   "input": {"prompt": f"review module {i}", "run_in_background": True}}
                                                  for i in range(10)]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"a{i}", "content": f"started ag{i}"}
                                             for i in range(10)]}]
        for n, tid in enumerate(ids):
            if n:
                msgs.append({"role": "assistant", "content": [{"type": "text", "text": "Done. Waiting for the rest."}]})
            msgs.append({"role": "user", "content": [{"type": "text", "text": f"<task-notification>\n<task-id>{tid}"
                         "</task-id>\n<status>completed</status>\n<summary>review done</summary></task-notification>"}]})
        return {"messages": msgs}

    def test_fan_out_coming_back_is_not_a_loop(self):
        """Builder probe, 2026-10-11: a Claude Code fan-out to 10 background agents was stopped at the 8th agent's
        "completed" notice (each answered "waiting for the rest"), before the results were merged."""
        self.assertIsNone(rules.loop_detected(self.fan_out([f"ag{i}" for i in range(10)]), ANTHROPIC, 6))
        self.assertIsNotNone(rules.loop_detected(self.fan_out(["ag1"] * 10), ANTHROPIC, 6))   # one task, again and again

    def test_client_nudge_after_an_empty_reply_is_not_a_person(self):
        """Probe 28: Claude Code answers a reply with no visible text by sending "[Your previous response had no
        visible output. ...]" itself; taken for a person, it reset the count, and an agent idly acknowledging
        monitor events for 30 turns was never stopped."""
        body = self.convo(12)
        nudge = "[Your previous response had no visible output. Please continue and produce a user-visible response.]"
        for i in (20, 14, 8):     # after a reply with no text, its own turn
            body["messages"][i + 1:i + 1] = [{"role": "assistant", "content": [{"type": "text", "text": ""}]},
                                             {"role": "user", "content": nudge}]
        self.assertIsNotNone(rules.loop_detected(body, ANTHROPIC, 6))
        self.assertIsNone(rules.loop_detected(self.convo(20, marker="hi again"), ANTHROPIC, 6))

    def test_human_chat_is_not_a_loop(self):
        self.assertIsNone(rules.loop_detected(self.convo(20, marker="hi again"), ANTHROPIC, 6))

    def test_agent_doing_work_between_notifications(self):
        self.assertIsNone(rules.loop_detected(self.convo(20, tools_every=3), ANTHROPIC, 6))


class LegacyFormatsAndCountdownsTest(unittest.TestCase):
    def test_legacy_function_call_counts_as_using_a_tool(self):
        """An agent on OpenAI's legacy functions API writing 6 files, each answered "File written successfully.",
        was stopped as acknowledging the same message 6 times: its function_call didn't count as using a tool."""
        msgs = [{"role": "user", "content": "write the six config files"}]
        for i in range(6):
            msgs.append({"role": "assistant", "content": None,
                         "function_call": {"name": "write_file", "arguments": json.dumps({"path": f"f{i}.toml"})}})
            msgs.append({"role": "function", "name": "write_file", "content": "File written successfully."})
        self.assertIsNone(rules.loop_detected({"messages": msgs}, OPENAI, 6))

    def test_legacy_function_call_runaway_still_stops(self):
        msgs = [{"role": "user", "content": "deploy"}]
        for i in range(10):
            msgs.append({"role": "assistant", "content": None,
                         "function_call": {"name": "run", "arguments": json.dumps({"cmd": "make deploy"})}})
            msgs.append({"role": "function", "name": "run", "content": "error: permission denied"})
        self.assertIn("same run call", rules.loop_detected({"messages": msgs}, OPENAI, 6))

    def test_codex_exec_command_loop_stops(self):
        # Codex CLI 0.160's exec_command result, as it sent it through Warden: a random chunk id and the run time
        # change every call, so 889 identical "echo hi" calls in 74 s were never stopped (probe round 24)
        from gw import providers

        def body(chunks):
            inp = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}]
            for i, chunk in enumerate(chunks):
                inp.append({"type": "function_call", "call_id": f"call_{i}", "name": "exec_command",
                            "arguments": json.dumps({"cmd": "make test"})})
                inp.append({"type": "function_call_output", "call_id": f"call_{i}",
                            "output": f"Chunk ID: {chunk}\nWall time: 0.{i}012 seconds\nProcess exited with code 2\n"
                                      "Original token count: 3\nOutput:\nmake: *** [test] Error 2\n"})
            a = providers.get("openai-responses")
            return rules.loop_detected(a.chat_view({"model": "gpt-5", "input": inp}), a.rules_fmt, 2)
        self.assertIn("same exec_command call", body(["bb7f1d", "79486e", "66aead"]))
        self.assertIsNone(body(["bb7f1d"]))
        self.assertEqual(rules._steady("Wall time: 0.0000 seconds"), rules._steady("Wall time: 1.5 seconds"))
        self.assertEqual(rules._steady("Chunk ID: 4f2a9c\r\nok"), rules._steady("Chunk ID: 0b1e77\r\nok"))  # CRLF (review)

    def test_codex_code_mode_results_repeat(self):
        # Codex 0.165's code mode: one JavaScript "exec" tool (a custom tool call); each result is headed
        # "Wall time 0.1 seconds" (no colon) and, when the script prints exec_command's whole answer, carries a random
        # chunk id and the run time. Shape as Codex sent it (smoke-test rehearsal, Dec 10: 1,434 checks, never stopped).
        from gw import providers

        def out(i):
            return [{"type": "input_text", "text": f"Script completed\nWall time 0.{1 + i % 2} seconds\nOutput:\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": f"{(0x19c8be * (i + 3)) % 0xffffff:06x}",
                                                               "wall_time_seconds": 5.229e-06 * (i + 1),
                                                               "exit_code": 0, "original_token_count": 2,
                                                               "output": "waiting\n"}, separators=(",", ":"))}]

        def body(n, outputs=out):
            inp = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "wait for ready"}]}]
            for i in range(n):
                inp.append({"type": "custom_tool_call", "call_id": f"call_{i}", "name": "exec",
                            "input": 'text(await tools.exec_command({cmd: "cat status.txt"}));'})
                inp.append({"type": "custom_tool_call_output", "call_id": f"call_{i}", "output": outputs(i)})
            a = providers.get("openai-responses")
            return rules.loop_detected(a.chat_view({"model": "gpt-6-luna", "input": inp}), a.rules_fmt, 6)
        self.assertIn("same exec call", body(6))
        self.assertIsNone(body(5))
        # a real change still counts: the file's content moves on each check
        self.assertIsNone(body(8, lambda i: [{"type": "input_text", "text": "Script completed\nWall time 0.1 seconds"
                                                                             f"\nOutput:\nstep {i}\n"}]))
        self.assertNotEqual(rules._steady('{"exit_code":0,"output":"a"}'), rules._steady('{"exit_code":1,"output":"a"}'))

    def test_hermes_loop_notes_dont_hide_a_loop(self):
        # Hermes appends its own loop warnings to a tool result, with a count that goes up each call: the crew's
        # local-model task called the same failing tool 40 times in 20 minutes and was never stopped (Oct 14).
        # Arguments as Hermes sent them (key order varies), results as it sent them.
        err = '{"error": "tool_call requires \'calls\' (an array of {name, arguments})"}'
        orders = (("path", "pattern", "target"), ("target", "path", "pattern"), ("pattern", "target", "path"))
        a = {"path": "/tmp/x/report.md", "pattern": "INC-4420", "target": "content"}

        def body(n_calls, notes=True):
            msgs = [{"role": "user", "content": "Extract the incident fields."}]
            for i in range(n_calls):
                count = 11 + i
                res = err
                if notes:
                    res += (f"\n\n[Tool loop warning: repeated_exact_failure_warning; count={count}; tool_call has failed "
                            f"{count} times with identical arguments. This looks like a loop; inspect the error and "
                            "change strategy instead of retrying it unchanged.]")
                    if i % 2:
                        res += (f"\n\n[hermes note: this is the {count - 7}th consecutive identical call to tool_call "
                                "with identical arguments returning the same result. Do not repeat it.]")
                args = {k: a[k] for k in orders[i % 3]}
                msgs.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"call_{i}", "type": "function",
                     "function": {"name": "tool_call", "arguments": json.dumps(args)}}]})
                msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": res})
            return {"messages": msgs}
        self.assertIn("same tool_call call", rules.loop_detected(body(6), OPENAI, 6))
        self.assertIsNone(rules.loop_detected(body(5), OPENAI, 6))   # as many turns as without the notes
        self.assertIn("same tool_call call", rules.loop_detected(body(6, notes=False), OPENAI, 6))
        # the tool's own output still counts; only the trailing notes are left out
        self.assertNotEqual(rules._steady("result A\n\n[Tool loop warning: x; count=3; y]"),
                            rules._steady("result B\n\n[Tool loop warning: x; count=4; y]"))
        self.assertNotEqual(rules._steady("[Tool loop warning: x; count=3; y] then more output"),
                            rules._steady("[Tool loop warning: x; count=4; y] then more output"))

    def test_steady_is_linear_on_large_adversarial_results(self):
        # The newest tool result goes through _steady on every request. Patterns that scanned to the end of the text
        # from each candidate start were quadratic: 100 KB of unclosed loop notes took 0.2 s, a line repeating "Full
        # output saved to: " 1 s, a run repeating "pytest-of-" 6 s (probe 33b). Linear now: ~0.1 s for all three
        # (bound 20x that, for slow CI machines).
        import time
        big = [("\n\n[Tool loop warning: same; count=1; unchanged " + "x" * 50) * 1000,
               ("Full output saved to: /a/b/c " + "z" * 20) * 2000,
               "pytest-of-" * 10000]
        t0 = time.perf_counter()
        for t in big:
            rules._steady(t)
        self.assertLess(time.perf_counter() - t0, 2.0)
        # the same notes stripped as by the pattern alone
        for t in ("out\n\n[Tool loop warning: a; count=2]", "out\n\n[hermes note: n]\n\n[Tool loop warning: b] \n",
                  "x\n\n[hermes note: a] y\n\n[hermes note: b]\n\n[z", "\n\n[hermes note: a]]\n\n[hermes note: b",
                  "\n\n[Tool loop hard stop: a\n\n[Tool loop warning: b]", "no notes ] here\n\n[", big[0][:5000]):
            self.assertEqual(rules._strip_loop_notes(t), rules._AGENT_LOOP_NOTE.sub("", t), t[:80])
        # the bounded parts still match real paths
        self.assertEqual(rules._steady("Full output saved to: C:\\Users\\you\\.claude\\tool-results\\b0l62xjvd.txt"),
                         rules._steady("Full output saved to: C:\\Users\\you\\.claude\\tool-results\\zz91kq.txt"))
        self.assertEqual(rules._steady("/tmp/pytest-of-initech/pytest-12/test_x0/a.py"),
                         rules._steady("/tmp/pytest-of-initech/pytest-13/test_x0/a.py"))

    def test_agent_cycling_through_calls_it_already_made_is_a_loop(self):
        # A local-model Hermes agent sent its tool bridge 71 calls in a row, rotating a handful of argument sets in
        # no fixed order, and every one got the same "requires 'calls'" error: no period of 1-3 ever repeated, so
        # it was never stopped (probe 29a, Oct 14). Synthetic calls shaped like it.
        err = '{"error": "tool_call requires \'calls\' (an array of {name, arguments})"}'
        sets = {"A": {"queries": ["extract fields"]}, "B": {"path": "/srv/r.txt", "pattern": "INC-1"},
                "C": {"path": "/srv", "pattern": "INC-1", "target": "content"}, "D": {"path": "/srv/r.txt", "limit": 50},
                "E": {"pattern": "INC-1"}, "F": {"path": "/srv/x"}, "G": {"path": "/srv/y"}, "H": {"path": "/srv/z"},
                "I": {"path": "/srv/w"}, "J": {"path": "/srv/v"}, "K": {"path": "/srv/u"}}

        def body(seq, results=None):
            msgs = [{"role": "user", "content": "Extract the incident fields."}]
            for i, key in enumerate(seq):
                msgs.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"call_{i}", "type": "function",
                     "function": {"name": "tool_call", "arguments": json.dumps(sets[key])}}]})
                msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": (results or {}).get(i, err)})
            return {"messages": msgs}
        cycling = "ABCDBADCACBD"
        for n in range(len(cycling)):   # never a period of 1-3: only the new rule can stop it
            self.assertNotIn("same tool_call call", rules.loop_detected(body(cycling[:n + 1]), OPENAI, 6) or "")
        self.assertIsNone(rules.loop_detected(body(cycling[:9]), OPENAI, 6))     # 5 calls made again
        self.assertIn("repeated calls it had already made", rules.loop_detected(body(cycling[:10]), OPENAI, 6))
        # something new every time that happens to get the same answer isn't a replay
        self.assertIsNone(rules.loop_detected(body("ABCDEFGHIJK"), OPENAI, 6))
        # a different answer in between starts the run again
        self.assertIsNone(rules.loop_detected(body(cycling[:10], {4: '{"ok": true}'}), OPENAI, 6))
        # nor does a call repeating the one just before it count (a poll with backoff, each wait sent twice)
        self.assertIsNone(rules.loop_detected(body("AABBCCDDEEFF"), OPENAI, 6))
        # silent commands all answer nothing: sed edits between repeated "git add"s aren't a replay
        self.assertIsNone(rules.loop_detected(body(cycling, {i: "" for i in range(len(cycling))}), OPENAI, 6))

    def test_repeat_flagged_by_the_agent_as_failed_again_counts_as_replay(self):
        # Crew Hermes, Nov 8 21:08: 37 identical "requires 'calls'" errors, each argument set sent 2-5 times in a
        # row before the next, so only 3 turns went back to an earlier call and nothing stopped it (42 requests).
        # Hermes marks a call that failed again with the same arguments; such a repeat counts as a replay turn.
        err = '{"error": "tool_call requires \'calls\' (an array of {name, arguments})"}'
        again = ("\n\n[Tool loop warning: repeated_exact_failure_warning; count={c}; tool_call has failed {c} times "
                 "with identical arguments. This looks like a loop; inspect the error and change strategy instead of "
                 "retrying it unchanged.]")
        same_tool = ("\n\n[Tool loop warning: same_tool_failure_warning; count={c}; tool_call has failed {c} times "
                     "this turn. This looks like a loop.]")

        def body(seq, note=again, result=err):
            msgs, count = [{"role": "user", "content": "Extract the incident fields."}], 0
            for i, key in enumerate(seq):
                msgs.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"call_{i}", "type": "function",
                     "function": {"name": "tool_call", "arguments": json.dumps({"path": f"/srv/{key}"})}}]})
                count += 1
                tail = (note if i and seq[i - 1] == key else same_tool).format(c=count) if i else ""
                msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": result + tail})
            return {"messages": msgs}
        pairs = "AABBCCDDEEFFGG"
        self.assertIsNone(rules.loop_detected(body(pairs[:11]), OPENAI, 6))     # 5 flagged repeats
        self.assertIn("repeated calls it had already made", rules.loop_detected(body(pairs[:12]), OPENAI, 6))
        # the same calls without the framework's failure note: a poll with backoff, still not stopped
        self.assertIsNone(rules.loop_detected(body(pairs, note=""), OPENAI, 6))
        # notes that don't say "failed again with these arguments" don't count: a succeeding identical call
        # (Hermes's own notice or its no-progress codes), or another tool failing ("same tool" only)
        for note in ("\n\n[hermes note: this is the 3rd consecutive identical call to tool_call with identical "
                     "arguments returning the same result. Do not repeat it.]",
                     "\n\n[Tool loop warning: idempotent_no_progress_warning; count={c}; tool_call returned the "
                     "same result {c} times.]",
                     "\n\n[Tool loop hard stop: identical_call_streak_halt; count={c}; Stopped tool_call.]",
                     same_tool):
            self.assertIsNone(rules.loop_detected(body(pairs, note=note, result="still running: 3 of 9 checks pending"
                                                       if "failure" not in note else err), OPENAI, 6), note[:40])
        halt = "\n\n[Tool loop hard stop: same_tool_failure_halt; count={c}; Stopped tool_call: it failed {c} times.]"
        self.assertIn("repeated calls", rules.loop_detected(body(pairs[:12], note=halt), OPENAI, 6))
        # only as the framework's trailing note: the tool's own output quoting one (an agent reading a Hermes log)
        quoted = err + again.format(c=2) + " (quoted from agent.log, line 41)"
        self.assertIsNone(rules.loop_detected(body(pairs, note="", result=quoted), OPENAI, 6))
        self.assertFalse(rules._flagged_failed_again(quoted))
        self.assertTrue(rules._flagged_failed_again(err + again.format(c=2) + same_tool.format(c=5)))

    def test_failures_with_different_errors_flagged_by_the_agent_count_as_one_answer(self):
        # Crew Hermes, Nov 8 23:09: its tool bridge called with 4 argument sets in turn, each answered by a different
        # error ("requires 'calls'", "cannot invoke 'tool_search'", ...), every result with Hermes's own "tool_call
        # has failed N times" note: 28 failures in a row, never stopped (no two neighbouring results alike)
        errs = {k: '{"error": "tool_call: %s"}' % e for k, e in
                zip("ABCD", ("requires 'calls' (an array of {name, arguments})", "cannot invoke 'tool_search'",
                             "cannot invoke 'tool_describe'", "'structured_data_extractor' is not a known tool"))}
        failing = ("\n\n[Tool loop warning: same_tool_failure_warning; count={c}; tool_call has failed {c} times "
                   "this turn. This looks like a loop.]")

        def body(seq, note=failing, result=None, tool=lambda key: "tool_call"):
            msgs = [{"role": "user", "content": "Extract the incident fields."}]
            for i, key in enumerate(seq):
                msgs.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"call_{i}", "type": "function",
                     "function": {"name": tool(key), "arguments": json.dumps({"q": key})}}]})
                text = (result or errs.get(key) or '{"error": "tool_call: %s"}' % key) + note.format(c=i + 1)
                msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": text})
            return {"messages": msgs}
        cycle = "ABCD" * 3
        self.assertIsNone(rules.loop_detected(body(cycle[:7]), OPENAI, 6))       # 3 calls repeated so far
        # since audit 2 (the fixer F-003, Nov 24) the same 4 calls with the same 4 answers, twice round, are a tool loop
        # (cycles of 1-6 calls), so it's stopped at 8 steps, before the replay rule's 10
        self.assertIn("identical results 2 times in a row (8 tool steps)", rules.loop_detected(body(cycle[:8]), OPENAI, 6))
        # the same 4 calls in no fixed order: no cycle, and the replay rule stops it once 6 calls were repeated
        shuffled = "ABCDBADCADBC"
        self.assertIsNone(rules.loop_detected(body(shuffled[:9]), OPENAI, 6))       # 5 calls repeated so far
        self.assertIn("repeated calls it had already made", rules.loop_detected(body(shuffled[:10]), OPENAI, 6))
        # without the framework's note: the same 4 calls, each answered as before, three times round: a loop now
        # (it wasn't stopped before audit 2: no two neighbouring results alike)
        self.assertIn("identical results 3 times in a row", rules.loop_detected(body(cycle, note=""), OPENAI, 6))
        # but four different answers to calls that change every round is trying things, not a loop
        b = body(cycle, note="")
        for i, m in enumerate(b["messages"][1::2]):
            m["tool_calls"][0]["function"]["arguments"] = json.dumps({"q": cycle[i], "try": i // 4})
        self.assertIsNone(rules.loop_detected(b, OPENAI, 6))
        # failing every time but with new arguments each time: trying things, not replaying
        self.assertIsNone(rules.loop_detected(body("ABCDEFGHIJKL"), OPENAI, 6))
        # another tool in between that fails too: the run is per tool, so it ends there
        self.assertIsNone(rules.loop_detected(body("ABCDABXCDABC", tool=lambda k: "read_file" if k == "X" else
                                                   "tool_call"), OPENAI, 6))
        # the newest result without the note (it succeeded): nothing before it is joined to it
        msgs = body(cycle)["messages"]
        msgs[-1]["content"] = '{"result": "fields extracted: 9 of 9"}'
        self.assertIsNone(rules.loop_detected({"messages": msgs}, OPENAI, 6))
        # earlier calls of the same tool that worked (no note) aren't joined to the failures after them
        msgs = body("ABCDAB" + "CDAB")["messages"]
        for i in range(6):
            msgs[2 + 2 * i]["content"] = '{"result": "page %d of the report"}' % i
        self.assertIsNone(rules.loop_detected({"messages": msgs}, OPENAI, 6))
        # the note only as the trailing note: a tool's own output quoting one (an agent reading a Hermes log)
        quoted = ' (quoted from agent.log, line 41)'
        self.assertIsNone(rules.loop_detected(body(cycle, note=failing + quoted), OPENAI, 6))
        self.assertFalse(rules._flagged_failed(errs["A"] + failing.format(c=3) + quoted))

    def test_hermes_execute_code_bookkeeping_doesnt_hide_a_loop(self):
        # Hermes's execute_code result (tools/code_kernel.py): the run time and the kernel's execution count change
        # on every call, so the same failing cell re-run forever never looked repeated
        def res(i, out="NameError: name 'df' is not defined"):
            return json.dumps({"status": "error", "output": out, "exit_code": 0, "tool_calls_made": 0,
                               "duration_seconds": round(0.31 + i * 0.07, 2),
                               "kernel": {"mode": "session", "reused": True, "execution_count": 4 + i,
                                          "state_reset": False}}, ensure_ascii=False)
        code = {"code": "print(df.head())"}
        self.assertIn("same execute_code call",
                      rules.loop_detected(anth_loop([("execute_code", code, res(i)) for i in range(6)]), ANTHROPIC, 6))
        self.assertEqual(rules._steady(json.dumps({"status": "error", "error": "boom", "tool_calls_made": 0,
                                                   "duration_seconds": 0.12})),
                         rules._steady(json.dumps({"status": "error", "error": "boom", "tool_calls_made": 0,
                                                   "duration_seconds": 3})))
        # what the cell printed still counts
        self.assertNotEqual(rules._steady(res(0, "rows: 10")), rules._steady(res(1, "rows: 11")))

    def test_saved_output_file_names_dont_hide_a_loop(self):
        # a long output is saved to a new file on every call; the same long failing run was never seen repeating
        head = "FAILED tests/test_api.py::test_x - AssertionError\n" * 3
        cc = ["<persisted-output>\nOutput too large (29.3KB). Full output saved to: /home/u/.claude/projects/-p/"
              f"28ce3c90-c8dd-4f77-af13-34306e63592b/tool-results/{fid}.txt\n\nPreview (first 2KB):\n{head}"
              "</persisted-output>" for fid in ("b0l62xjvd", "b7nvqx0im", "bp9d2sr0u", "bkili1l5s", "bzsvo9coz",
                                                "byitkwgxp")]
        self.assertIn("same Bash call", rules.loop_detected(
            anth_loop([("Bash", {"command": "pytest"}, r) for r in cc]), ANTHROPIC, 6))
        hermes = [json.dumps({"output": head, "exit_code": 1, "error": None, "output_total_chars": 81234,
                              "full_output_path": rf"C:\Users\you\.hermes\cache\terminal-output\out-17604{i}1234-{8100 + i}-{i}f3a.log"})
                  for i in range(6)]
        self.assertIn("same terminal call", rules.loop_detected(
            anth_loop([("terminal", {"command": "pytest"}, r) for r in hermes]), ANTHROPIC, 6))
        # how much output there was still counts
        self.assertNotEqual(rules._steady(cc[0]), rules._steady(cc[1].replace("29.3KB", "31.0KB")))

    def test_temp_dirs_dont_hide_a_loop(self):
        # the same failing test run again and again: pytest numbers its temp dir per run, tempfile names are random
        runs = [f"E   FileNotFoundError: /tmp/pytest-of-initech/pytest-{40 + i}/test_load0/cfg.toml\n"
                f"E   while reading /tmp/tmp{s}/state.json\n1 failed in 0.{i}2s"
                for i, s in enumerate(("k3j2_x9a", "a8d0qz1m", "p0w9e8r7", "zz_1bc4d", "m2n3b4v5", "q1w2e3r4"))]
        self.assertIn("same Bash call", rules.loop_detected(
            anth_loop([("Bash", {"command": "pytest -x"}, r) for r in runs]), ANTHROPIC, 6))
        self.assertEqual(rules._steady(r"C:\\Users\\you\\AppData\\Local\\Temp\\tmpab12cd_x\\a.txt"),
                         rules._steady(r"C:\\Users\\you\\AppData\\Local\\Temp\\tmp9z8y7x6w\\a.txt"))
        # other names still count
        self.assertNotEqual(rules._steady("/tmp/tmp_backup1/a"), rules._steady("/tmp/tmp_backup2/a"))
        self.assertNotEqual(rules._steady("/srv/tmpfiles/report-41.txt"), rules._steady("/srv/tmpfiles/report-42.txt"))

    def test_http_error_request_ids_dont_hide_a_loop(self):
        # the same failing request, each answer with its own request id / trace id / time
        sdk = ["Traceback (most recent call last):\n  ...\nanthropic.NotFoundError: Error code: 404 - {'type': 'error', "
               "'error': {'type': 'not_found_error', 'message': 'model: claude-x'}, "
               f"'request_id': 'req_011CS{r}'}}" for r in ("HoEeqs5C35K2UUqR7Fy", "Jq8vW1pLmN3x", "Zz9aB2cD4eF6",
                                                          "Qa1Ws2Ed3Rf4", "Tg5Yh6Uj7Ik8", "Ol9Pm0Nb1Vc2")]
        self.assertIn("same Bash call", rules.loop_detected(
            anth_loop([("Bash", {"command": "python call.py"}, r) for r in sdk]), ANTHROPIC, 6))
        for a, b in (('{"type":"error","error":{"type":"x"},"request_id":"req_011CSa"}',
                      '{"type":"error","error":{"type":"x"},"request_id":"req_011CSb"}'),
                     ('{"title":"One or more validation errors occurred.","status":400,'
                      '"traceId":"00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-00"}',
                      '{"title":"One or more validation errors occurred.","status":400,'
                      '"traceId":"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-00"}'),
                     ('{"timestamp":"2026-10-14T07:49:12.123+00:00","status":500,"error":"Internal Server Error",'
                      '"path":"/api/orders"}',
                      '{"timestamp":"2026-10-14T07:50:03.981+00:00","status":500,"error":"Internal Server Error",'
                      '"path":"/api/orders"}'),
                     ('{\n  "timestamp": 1760428152123,\n  "status": 404,\n  "error": "Not Found"\n}',
                      '{\n  "timestamp": 1760428213456,\n  "status": 404,\n  "error": "Not Found"\n}')):
            self.assertEqual(rules._steady(a), rules._steady(b), a)
        # the status still counts, and a timestamp elsewhere (a status page, a log line) is still a change
        self.assertNotEqual(rules._steady('{"timestamp":"2026-10-14T07:49:12Z","status":500,"error":"x"}'),
                            rules._steady('{"timestamp":"2026-10-14T07:50:12Z","status":200,"error":"x"}'))
        self.assertNotEqual(rules._steady('{"timestamp":"2026-10-14T07:49:12Z","state":"deploying"}'),
                            rules._steady('{"timestamp":"2026-10-14T07:50:12Z","state":"deploying"}'))

    def test_countdown_is_a_change_but_a_run_time_is_not(self):
        self.assertNotEqual(rules._steady("rollout starts in 60 seconds"), rules._steady("rollout starts in 50 seconds"))
        self.assertEqual(rules._steady("Ran 3 tests in 0.04s"), rules._steady("Ran 3 tests in 0.31s"))
        self.assertEqual(rules._steady("real 0m0.004s"), rules._steady("real 0m1.250s"))
        self.assertEqual(rules._steady("took 12 ms"), rules._steady("took 15 ms"))
        for x, y in (("BUILD FAILED in 2s", "BUILD FAILED in 3s"), ("BUILD SUCCESSFUL in 1m 2s", "BUILD SUCCESSFUL in 1m 5s"),
                     ("compiled with 1 error in 1234 ms", "compiled with 1 error in 1500 ms"),
                     ("Done in 12ms", "Done in 9ms")):     # whole-number build times stay blanked (review)
            self.assertEqual(rules._steady(x), rules._steady(y), x)


class SteadyMemoTest(unittest.TestCase):
    def test_memo_gives_the_uncached_digest_and_stays_bounded(self):
        """The loop stop's per-result memo (S01 regression, Oct 20) must answer exactly what computing it would,
        including for texts _steady changes and lone surrogates, and never grow past its bound."""
        import hashlib
        texts = ["took 12 ms", "Chunk ID: 3fa2\nok", '{"request_id": "req_abc123"} failed', "lone \ud800 here", ""]
        for t in texts * 2:                 # second round answered from the memo
            self.assertEqual(rules._steady_digest(t), hashlib.sha256(rules._utf8(rules._steady(t))).digest(), t)
        self.assertEqual(rules._steady_digest("took 12 ms"), rules._steady_digest("took 15 ms"))
        for i in range(rules._STEADY_MEMO_MAX + 50):
            rules._steady_digest(f"result {i}")
        self.assertLessEqual(len(rules._STEADY_MEMO), rules._STEADY_MEMO_MAX)

    def test_memo_gives_the_uncached_replay_length_check(self):
        """The replay rule's "long enough" check comes from the memo too (S01 drift, Oct 22): the same answer as
        measuring the steady text, right at the 20-character line and where _steady shortens the text across it."""
        texts = ["", " ", "x" * 19, "x" * 20, "  " + "y" * 19 + "  ", "  " + "y" * 20 + "\n", "took 123456789 ms ok",
                 "Ran 3 tests in 0.04s", "result A\n\n[Tool loop warning: x; count=3; y]", "lone \ud800 surrogate here!!"]
        for t in texts * 2:                 # second round answered from the memo
            self.assertEqual(rules._steady_facts(t)[1], len(rules._steady(t).strip()) >= rules.REPLAY_MIN_CHARS, t)
            self.assertEqual(rules._steady_facts(t)[0], rules._steady_digest(t), t)


class CleanMemoTest(unittest.TestCase):
    def test_memo_gives_the_uncached_text_and_stays_bounded(self):
        """Trim's per-result memo (S01 regression, Oct 20) answers exactly what clean_text would, for texts it
        changes and texts it keeps, and stays inside its entry and character bounds."""
        pad = "x" * rules._CLEAN_MEMO_MIN
        texts = [pad + "\nDownloading 10%\rDownloading 99%\nend", pad + "\n" + "same\n" * 20,
                 pad + "\x1b[32mok\x1b[0m", pad + "\nplain\r\nlines", "short 10%\rshort 99%", "lone \ud800 " + pad]
        for t in texts * 2:                 # second round answered from the memo
            self.assertEqual(rules._clean_cached(t), rules.clean_text(t), t[-20:])
        for i in range(rules._CLEAN_MEMO_MAX + 50):
            rules._clean_cached(f"{pad} {i} 10%\r{pad} {i} 99%")
        self.assertLessEqual(len(rules._CLEAN_MEMO), rules._CLEAN_MEMO_MAX)
        big = "y" * (rules._CLEAN_MEMO_CHARS // 3) + "\x1b[0m"
        for i in range(5):
            self.assertEqual(rules._clean_cached(f"{i}{big}"), f"{i}{big[:-4]}")
        kept = sum(len(v) for v in rules._CLEAN_MEMO.values() if v is not None)
        self.assertEqual(kept, rules._clean_memo_chars)
        self.assertLessEqual(kept, rules._CLEAN_MEMO_CHARS)
        huge = "z" * (rules._CLEAN_MEMO_CHARS + 1) + "\x1b[0m"
        self.assertEqual(rules._clean_cached(huge), huge[:-4])     # too big to keep: cleaned, not stored
        self.assertLessEqual(rules._clean_memo_chars, rules._CLEAN_MEMO_CHARS)


class LongerCycleTest(unittest.TestCase):
    """Audit 2, the fixer F-003 (Nov 24): a cycle of 4 calls with identical results was never stopped (only 1-3 were)."""
    def cycle(self, p, rounds, noise=False):
        steps = []
        for r in range(rounds):
            for i in range(p):
                out = f"step {i}: error: build failed at line {10 + i}"
                if noise:     # what the loop stop already ignores: timings
                    out += f"\nRan 3 tests in 0.0{r}s"
                steps.append((f"tool{i}", {"arg": i}, out))
        return anth_loop(steps)

    def test_cycles_of_4_5_and_6_calls_are_stopped_after_two_rounds(self):
        for p in (4, 5, 6):
            self.assertIsNone(rules.loop_detected(self.cycle(p, 1), ANTHROPIC, 6), p)
            hit = rules.loop_check(self.cycle(p, 2), ANTHROPIC, 6)
            self.assertIsNotNone(hit, p)
            self.assertEqual(hit.rule, "c")
            self.assertIn(f"identical results 2 times in a row ({2 * p} tool steps)", hit.reason)

    def test_a_cycle_with_changing_timings_is_still_stopped(self):
        for p in (4, 5, 6):
            self.assertIsNotNone(rules.loop_detected(self.cycle(p, 2, noise=True), ANTHROPIC, 6), p)

    def test_a_cycle_entered_after_real_work(self):
        work = [("read", {"f": f"file{i}.py"}, f"contents of file {i}") for i in range(20)]
        loop = [("edit", {"f": "a.py"}, "ok, 1 line changed"), ("run", {"cmd": "pytest"}, "FAILED test_a: assert 1 == 2"),
                ("read", {"f": "a.py"}, "def a(): return 1"), ("grep", {"q": "a("}, "a.py:1: def a(): return 1")]
        self.assertIsNone(rules.loop_detected(anth_loop(work + loop + loop[:3]), ANTHROPIC, 6))
        self.assertIsNotNone(rules.loop_detected(anth_loop(work + loop * 2), ANTHROPIC, 6))

    def test_a_cycle_of_7_is_not_looked_for(self):
        # documented: cycles of 1-6 calls (README, Known limits)
        self.assertIsNone(rules.loop_detected(self.cycle(7, 3), ANTHROPIC, 6))

    def test_parallel_calls_still_count_as_one_turn(self):
        # 4 jobs polled side by side in one turn: a cycle of 4 calls, but still the 6 turns one poll gets
        def polls(rounds):
            msgs = [{"role": "user", "content": "Wait for the CI runs, then merge."}]
            for r in range(rounds):
                msgs.append({"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"r{r}j{j}", "name": "Bash", "input": {"command": f"gh run view {j}"}}
                    for j in range(4)]})
                msgs.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": f"r{r}j{j}", "content": f"run {j}: in_progress"}
                    for j in range(4)]})
            return {"messages": msgs}
        self.assertIsNone(rules.loop_detected(polls(5), ANTHROPIC, 6))
        self.assertIsNotNone(rules.loop_detected(polls(6), ANTHROPIC, 6))

    def test_healthy_work_is_not_stopped(self):
        # varied work: every call different
        varied = [(("read", "edit", "run", "grep")[i % 4], {"n": i}, f"result {i}") for i in range(60)]
        self.assertIsNone(rules.loop_detected(anth_loop(varied), ANTHROPIC, 6))
        # edit, test, edit a different file, test: the test output changes as the work moves on
        tdd = []
        for i in range(12):
            tdd += [("edit", {"f": f"m{i}.py"}, "ok, 1 line changed"),
                    ("run", {"cmd": "pytest"}, f"{12 - i} failed, {i} passed")]
        self.assertIsNone(rules.loop_detected(anth_loop(tdd), ANTHROPIC, 6))
        # revisiting a few steps (status, diff) between new work
        revisit = []
        for i in range(10):
            revisit += [("git", {"c": "status"}, "clean"), ("edit", {"f": f"f{i}.py"}, "ok"),
                        ("run", {"cmd": "pytest"}, f"{i + 1} passed"), ("git", {"c": "diff"}, f"diff {i}")]
        self.assertIsNone(rules.loop_detected(anth_loop(revisit), ANTHROPIC, 6))
        # polling one status a few times, then it changes
        poll = [("check", {}, "pending")] * 5 + [("check", {}, "passed")]
        self.assertIsNone(rules.loop_detected(anth_loop(varied[:8] + poll), ANTHROPIC, 6))

    def test_a_release_of_a_4_cycle_holds_for_threshold_more_turns(self):
        hit = rules.loop_check(self.cycle(4, 2), ANTHROPIC, 6)
        rel = [(hit.rule, hit.sig, hit.run, hit.anchor)]
        self.assertIsNone(rules.loop_check(self.cycle(4, 3), ANTHROPIC, 6, released=rel))
        self.assertIsNotNone(rules.loop_check(self.cycle(4, 4), ANTHROPIC, 6, released=rel))
