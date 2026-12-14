# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Savings rules. Each is independently switchable in the config.

  loop       Halt a job whose recent tool calls repeat with identical results
             (a cycle of 1-6 calls, LOOP_MAX_PERIOD, repeated, over `loop_threshold`
             of the agent's turns; or one tool's same result while
             the agent cycles back to calls it already made), or that passed its
             per-job spend cap. Detection reads only the request itself.
  cache      Exact-response cache, keyed by tenant + full request, with TTL.
             Only for requests with temperature 0, unless the agent opts in
             with exact_cache = "always".
  trim       Lossless-intent cleanup of tool results: strip ANSI codes, keep
             only the final frame of carriage-return progress bars, collapse
             runs of 10+ identical lines, and replace a tool result that is
             byte-identical to an earlier one with a short reference.
             Deterministic per message, so provider prompt caches stay valid.
  markers    provider cache hints, where the provider has them (Anthropic adapter): breakpoints on the stable
             prefix (system/tools) and on the latest message of multi-turn
             conversations. A cache write costs 1.25x, so the prefix marker is
             only added when reuse is likely: the request is part of a tool
             loop, or the tenant sent the same prefix in the last 5 minutes.
             OpenAI caches prefixes automatically.
  routing    Per-agent opt-in. "tool_steps": intermediate steps after a
             successful tool result go to the cheaper model; the answer is
             accepted only if it is a well-formed call to a declared tool,
             otherwise it is discarded and the original model is used.
             "always": every request goes to the cheaper model (answer must
             be non-empty and not truncated).
"""
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Callable

from . import tokens
from .formats import (assistant_turns, last_turn_kind,
                      map_tool_results, response_calls, tool_names, tool_steps)
from .pricing import price_of
from .providers import strip_cache_hints

# ------------------------------------------------------------------ loop

# Free-text fields an agent may reword on every call without changing what
# the call does (Claude Code's Bash tool has "description").
FREE_TEXT_ARGS = {"description"}


def _args_fp(args) -> str:
    if isinstance(args, dict):
        args = {k: v for k, v in args.items() if k not in FREE_TEXT_ARGS}
    return json.dumps(args, sort_keys=True)


# Markers agent frameworks put on automatic (non-human) messages. Claude Code
# wraps background-task events in <task-notification>, and when a reply had no visible text it sends
# "[Your previous response had no visible output. Please continue ...]" itself: taken for a person, that nudge
# restarted the count, and a crew agent answering monitor events "task complete" (it wasn't) for 30 turns,
# nudged now and then, was never stopped (probe 28, Oct 14).
AUTOMATED_MARKERS = ("<task-notification>", "[SYSTEM NOTIFICATION", "[Your previous response had no visible output")


def _exchanges(body: dict) -> list[tuple[bytes, bool, bool]]:
    """(fingerprint of what came in, whether the agent's reply used a tool,
    whether what came in was an automatic notification) per assistant turn.
    'What came in' is everything between two assistant turns."""
    out, incoming = [], []
    for m in body.get("messages") or []:
        if m.get("role") == "assistant":
            if incoming:
                used_tool = bool(m.get("tool_calls") or m.get("function_call")) or any(   # legacy functions too
                    isinstance(b, dict) and b.get("type") == "tool_use" for b in (m.get("content") or [])
                    if not isinstance(m.get("content"), str))
                out.append(_incoming(incoming) + (used_tool,))
            incoming = []
        else:
            incoming.append(m.get("content"))
    if incoming:  # the message this request is answering
        out.append(_incoming(incoming) + (False,))
    return [(h, used, auto) for h, auto, used in out]


_TASK_ID = re.compile(r"<task-id>([^<]{1,200})</task-id>")
_TASK_DONE = re.compile(r"<status>(?:completed|failed|killed)</status>")


def _utf8(text: str) -> bytes:
    """Text from a request as bytes to hash. JSON may carry lone surrogates ("\\ud800", valid escapes the provider
    accepts) that plain UTF-8 can't encode: they made the loop stop and trim's duplicate check a Warden 500."""
    return text.encode("utf-8", "surrogatepass")


def _incoming(contents: list) -> tuple[bytes, bool]:
    raw = json.dumps(_strip_cc(contents), sort_keys=True)
    return hashlib.sha256(raw.encode()).digest(), any(m in raw for m in AUTOMATED_MARKERS)


def _finished_tasks(contents: list) -> frozenset:
    """The task ids an incoming message reports as finished, if every notification in it is a finish (a task ends
    once, so N different background tasks finishing is a fan-out coming back, not a loop); else empty."""
    raw = json.dumps(_strip_cc(contents), sort_keys=True)
    n = raw.count("<task-notification>")
    ids = _TASK_ID.findall(raw)
    if n and len(ids) == n and len(_TASK_DONE.findall(raw)) == n:
        return frozenset(ids)
    return frozenset()


def _incoming_messages(body: dict) -> list[list]:
    """What came in before each assistant turn, and the newest, in the same order as _exchanges."""
    out, incoming = [], []
    for m in body.get("messages") or []:
        if m.get("role") == "assistant":
            if incoming:
                out.append(incoming)
            incoming = []
        else:
            incoming.append(m.get("content"))
    if incoming:
        out.append(incoming)
    return out


def _strip_cc(o):
    """The request without provider cache hints (they don't change what is being asked)."""
    from . import providers
    return providers.strip_cache_hints(o)


# Blocks a client wraps around text it adds to a user message itself, removed before deciding whether a person
# typed something: Claude Code's and Grok Build's `<system-reminder>` (Grok Build sends "You have called the same
# tool with the exact same arguments..." in one as a user message of its own, after the 4th identical result:
# taken for a person, it restarted the count, and a read_file loop was never stopped), and Cline's and Roo Code's
# `<environment_details>` (working folder, open files; sent with every tool result).
CLIENT_BLOCKS = ("system-reminder", "environment_details")
_CLIENT_BLOCK = re.compile(r"<(" + "|".join(CLIENT_BLOCKS) + r")>.*?</\1>", re.S)


def _typed_text(c) -> str:
    """What a person may have typed in a user message's content: its text without the blocks a client adds
    (a reminder left open counts as one to the end of its text block), whitespace collapsed; "" if none."""
    parts = [{"type": "text", "text": c}] if isinstance(c, str) else (c if isinstance(c, list) else [])
    texts = [_CLIENT_BLOCK.sub("", p["text"]) for p in parts
             if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)]
    return " ".join(" ".join(t for t in texts if not t.lstrip().startswith("<system-reminder>")).split())


def _since_human(body: dict) -> dict:
    """The conversation from the last message a person typed: a user message with text, not an automatic
    notification. Repeats before it don't count, so once a loop is stopped, a person stepping in ("try something
    else") lets the agent carry on instead of being refused for the same history again."""
    msgs = body.get("messages") or []
    start, before, turn_text, turn_results = 0, None, "", False
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        if m.get("role") == "assistant":
            before = turn_text if turn_results else None
            turn_text, turn_results = "", False
            continue
        if m.get("role") in ("tool", "function"):
            turn_results = True
            continue
        if m.get("role") != "user":
            continue
        c = m.get("content")
        # A person's message sent after a tool result is merged into that turn (Claude Code merges consecutive
        # user messages; the tool results come first), so after a stop "try something else" arrives here too.
        turn_results |= isinstance(c, list) and any(
            isinstance(p, dict) and p.get("type") in ("tool_result", "function_call_output") for p in c)
        text = _typed_text(c)
        if not text or any(mk in text for mk in AUTOMATED_MARKERS):
            continue
        turn_text = text
        # The same text after the tool results of two turns in a row is the client or a harness ("Tool ran.",
        # "continue" after every result), not a person: it kept restarting the count and a loop was never stopped
        # (audit F-002). Its first time still counts, as would a person typing it.
        if not (turn_results and text == before):
            start = i
    return {**body, "messages": msgs[start:]} if start else body


# Durations a command reports about its own run ("Ran 3 tests in 0.04s", "real 0m0.004s", "took 12 ms",
# "Time: 1.2 s"), which change on every run though nothing else does. Compared without them, so a command that
# keeps failing the same way is seen as repeating. Only after such a word: bare ages, elapsed columns, countdowns
# and timestamps ("Up 5 seconds", "in_progress 4m12s", "ETA 12 s") are how a wait shows progress, so they still
# count as changes (review finding).
# After a bare "in", only a time with decimals or in ms/µs/ns ("starts in 60 seconds" is a countdown), or whole
# seconds after a build's verdict ("BUILD FAILED in 2s", "Done in 12s").
_UNIT = r"\s?(?:ms|s|secs?|seconds?|[uµn]s)\b"
# Codex CLI (0.160) heads every exec_command result with "Chunk ID: <random hex>" and "Wall time: 0.0012 seconds":
# without blanking both, a Codex agent running the same failing command forever was never seen as repeating.
# Codex 0.165's code mode (one JavaScript "exec" tool) heads each result "Script completed\nWall time 0.1 seconds"
# (no colon; 0.1 or 0.2 for the same command), see _PER_CALL for the rest of its shape
_VOLATILE = re.compile(
    r"(?m)(?<![\w.])(?:((?:took|real|user|sys|Time:|Wall time:?|time=)\s*)\d+(?:m\d+)?(?:\.\d+)?" + _UNIT
    + r"|(in\s*)(?:\d+\.\d+" + _UNIT + r"|\d+\s?(?:ms|[uµn]s)\b)"
    + r"|((?:FAILED|SUCCESSFUL|[Dd]one)\s+in\s+)\d+(?:m\s?\d+)?" + _UNIT
    + r"|(^Chunk ID: )[0-9a-f]+(?=\r?$))")


# Notes an agent framework appends to a tool result about the repetition itself, with a count that goes up on every
# call. Hermes (agent/tool_guardrails.py) adds "[Tool loop warning: <code>; count=N; ...]" and "[hermes note: this is
# the Nth consecutive identical call ...]": its local-model crew task called the same failing tool 40 times in 20
# minutes (Oct 14) and each result looked new to the loop stop. Only such blocks after the tool's own output.
_AGENT_LOOP_NOTE = re.compile(r"\n\n\[(?:Tool loop (?:warning|hard stop)|hermes note): .*?\](?=\n\n\[|\s*\Z)", re.S)
# Where such a note can end. A note starting after the last of these can't match, and the engine scanned from each
# one to the end of the text: a 100 KB result quoting 1,000 notes (an agent reading a Hermes log) took 0.2 s per
# request (probe 33b). Only the text up to the last possible end is searched, which finds the same notes.
_NOTE_END = re.compile(r"\](?=\n\n\[|\s*\Z)")


def _strip_loop_notes(text: str) -> str:
    end = None
    for end in _NOTE_END.finditer(text):
        pass
    if end is None:
        return text
    return _AGENT_LOOP_NOTE.sub("", text[:end.end()]) + text[end.end():]


# Of those notes, the ones where the framework says the call FAILED again with the same arguments. Hermes
# (agent/tool_guardrails.py) adds them only to a call it classed as failed (an "error" in the result), never to a
# poll that succeeds (that one gets "[hermes note: ... returning the same result]" or an identical_call_streak /
# idempotent_no_progress code, which don't count here). Only these two codes; read only after the same call.
_FAILED_AGAIN = ("\n\n[Tool loop warning: repeated_exact_failure_warning;",
                 "\n\n[Tool loop hard stop: same_tool_failure_halt;")


_FAILED_ANY = _FAILED_AGAIN + ("\n\n[Tool loop warning: same_tool_failure_warning;",)


def _flagged_failed(text: str) -> bool:
    """Whether a tool result ends with the agent framework's own note that this tool keeps failing."""
    if not any(m in text for m in _FAILED_ANY):
        return False
    end = None
    for end in _NOTE_END.finditer(text):
        pass
    return end is not None and any(m.group(0).startswith(_FAILED_ANY)
                                   for m in _AGENT_LOOP_NOTE.finditer(text[:end.end()]))


def _flagged_failed_again(text: str) -> bool:
    """Whether a tool result ends with the agent framework's own note that this exact call failed again."""
    if not any(m in text for m in _FAILED_AGAIN):
        return False
    end = None
    for end in _NOTE_END.finditer(text):
        pass
    return end is not None and any(m.group(0).startswith(_FAILED_AGAIN)
                                   for m in _AGENT_LOOP_NOTE.finditer(text[:end.end()]))


# Bookkeeping a tool adds to every result that differs per call and never says anything about progress. Each
# pattern keeps its prefix (group 1) and blanks the value after it. Compiled one by one, not as one alternation:
# joined, the engine lost each pattern's literal-prefix scan and tried all of them at every position, 1.6 ms per
# 18 KB tool result against 0.2 ms; on every step of a 1,000-agent load that saturated the proxies' CPU and
# added 2.7 s per request (S01 pre-flight, Oct 20).
_PER_CALL = tuple(re.compile(p) for p in (
    # Codex 0.165 code mode, when the model's script prints exec_command's whole answer: a random chunk id and the
    # run time in it, {"chunk_id":"19c8be","wall_time_seconds":0.000005229,"exit_code":0,...} (a smoke-test
    # rehearsal, Dec 10: 1,434 identical "cat status.txt" checks, never stopped)
    r'("chunk_id":\s*")[0-9a-f]+(?=")',
    r'("wall_time_seconds":\s*)\d+(?:\.\d+)?(?:[eE][-+]?\d+)?',
    # Hermes execute_code (tools/code_kernel.py, code_execution_tool.py): the cell's run time and the kernel's
    # execution count; Hermes's own loop guard drops both too (agent/tool_guardrails.py: "a model re-ran one
    # empty execute_code call 147 times unflagged")
    r'("tool_calls_made": \d+, "duration_seconds": )\d+(?:\.\d+)?',
    r'("kernel": \{"mode": "session", "reused": (?:true|false), "execution_count": )\d+',
    # where a too-long output was saved, a new file each call: Hermes terminal
    # (tools/environments/base_output.py: "out-{time}-{pid}-{hex}.log"), Claude Code ("Full output saved to:
    # .../tool-results/b0l62xjvd.txt")
    r'(terminal-output[/\\]+out-)\d+-\d+-[0-9a-f]+(?=\.log)',
    # (the folders between bounded: unbounded, a long line repeating the phrase without such a path was scanned
    # to its end from each one, 1 s for 100 KB; likewise the user name below, 6 s; probe 33b)
    r'(Full output saved to: [^\n]{0,1024}?[/\\]tool-results[/\\]+)[\w-]+(?=\.\w+)',
    # per-run temporary directories in a failing test's paths: pytest's numbered basetemp
    # (/tmp/pytest-of-<user>/pytest-<N>/, N goes up each run) and Python tempfile names ("tmp" + 8 of [a-z0-9_]),
    # only with a digit and not "_" first, so a name like "tmp_backup1" or "tmpreports" still counts
    r'(pytest-of-[^/\\\s]{1,255}[/\\]+pytest-)\d+',
    r'([/\\]tmp)(?!_)(?=[a-z_]{0,7}\d)[a-z0-9_]{8}(?!\w)',
    # ids and times an HTTP error body carries for each request: Anthropic's "request_id" (also in the Python
    # SDK's "Error code: 404 - {..., 'request_id': 'req_...'}"), ASP.NET Core ProblemDetails' W3C "traceId", and
    # the "timestamp" heading Spring Boot's default error body ({"timestamp":..,"status":500,"error":..})
    r'''(['"]request_id['"]:\s*['"])req_[A-Za-z0-9]+(?=['"])''',
    r'("traceId":\s*"00-)[0-9a-f]{32}-[0-9a-f]{16}(?=-0[0-9a-f]")',
    r'(\{\s*"timestamp"\s*:\s*)(?:"[^"\n]{10,40}"|\d{10,13})(?=\s*,\s*"status"\s*:\s*\d{3}\s*,\s*"error"\s*:)',
))


def _steady(text: str) -> str:
    if text and "\n\n[" in text:
        text = _strip_loop_notes(text)
    if text:
        for pat in _PER_CALL:
            text = pat.sub(lambda m: m.group(1) + "<id>", text)
    return _VOLATILE.sub(lambda m: (m.group(1) or m.group(2) or m.group(3) or m.group(4)) + "<t>",
                         text) if text else text


def _steady_content(c):
    """A tool output with _steady applied to its text, whatever its shape."""
    if isinstance(c, str):
        return _steady(c)
    if isinstance(c, list):
        return [{**p, "text": _steady(p["text"])} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
                for p in c]
    return c


# raw tool result's digest -> its steady digest, and whether its steady text is long enough for the replay rule
# (REPLAY_MIN_CHARS). An agent resends its whole history every turn, so every result but the newest was normalized
# on an earlier request: ~4 ms per request at S01's 1,000 agents (6 results of 18 KB), enough with trim to saturate
# the proxies' CPU (Oct 20). The length check ran _steady on the newest result again on every request (0.6 of the
# loop stop's 1.0 ms on S01's request, Oct 22). _steady is a pure function of the text, so this is exact.
_STEADY_MEMO: dict[bytes, tuple[bytes, bool, bool]] = {}
_STEADY_MEMO_MAX = 4096
REPLAY_MIN_CHARS = 20   # a shorter (or empty) result is left out of the replay rule


def _steady_facts(text: str) -> tuple[bytes, bool, bool]:
    """(digest of the steady text, whether the steady text has REPLAY_MIN_CHARS or more once stripped, whether the
    agent framework's own note says this exact call failed again)."""
    raw = hashlib.sha256(_utf8(text)).digest()
    got = _STEADY_MEMO.get(raw)
    if got is None:
        st = _steady(text)
        # a stored chain's digest of a short result says so (audit F-019): short in chain mode as in full history
        got = (hashlib.sha256(_utf8(st)).digest(),
               len(st.strip()) >= REPLAY_MIN_CHARS and not _SHORT_DIGEST.fullmatch(text),
               _flagged_failed_again(text))
        if len(_STEADY_MEMO) >= _STEADY_MEMO_MAX:
            _STEADY_MEMO.pop(next(iter(_STEADY_MEMO)))     # oldest first (dicts keep insertion order)
        _STEADY_MEMO[raw] = got
    return got


def _steady_digest(text: str) -> bytes:
    return _steady_facts(text)[0]


@dataclass(frozen=True)
class LoopHit:
    """One loop the stop found, with what a person's Release remembers of it (gw/registry.py loop_releases):
    rule "c" (the same calls, rule 1), "r" (replay, 1b), "e" (the same incoming message, 2) or "i" (idle, 3); sig: a
    digest of what repeats (never its text); run: how long the run is, in the unit its rule counts against the
    threshold; anchor: a digest of what came just before the run, so a new run of the same repeat later in the
    conversation isn't taken for the released one ("" where the rule has no fixed start)."""
    reason: str
    rule: str
    sig: str
    run: int
    anchor: str

    def entry(self) -> str:
        """As kept in the request log's rules (one entry, no commas): loop_run:<rule>.<sig>.<run>.<anchor>."""
        return f"loop_run:{self.rule}.{self.sig}.{self.run}.{self.anchor or '-'}"


def parse_loop_runs(rules: str) -> list[tuple[str, str, int, str]]:
    """The loop_run entries of a request's rules: [(rule, sig, run, anchor)]."""
    out = []
    for r in (rules or "").split(","):
        if r.startswith("loop_run:"):
            parts = r[9:].split(".")
            if len(parts) == 4 and parts[0] in ("c", "r", "e", "i") and parts[2].isdigit():
                out.append((parts[0], parts[1], int(parts[2]), "" if parts[3] == "-" else parts[3]))
    return out


def _h(x) -> str:
    return hashlib.sha256(repr(x).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _canon(tail: list) -> tuple:
    """A repeating pattern the same however the run is cut: its shortest period, rotated to its smallest form
    ([A, B] and [B, A, B, A] are one pattern)."""
    n = len(tail)
    for q in range(1, n + 1):
        if n % q == 0 and tail == tail[:q] * (n // q):
            tail = tail[:q]
            break
    reps = [repr(x) for x in tail]
    i = min(range(len(reps)), key=lambda j: reps[j:] + reps[:j])
    return tuple(tail[i:] + tail[:i])


# The longest cycle of calls the tool-loop rule looks for (audit 2, the fixer F-003, Nov 24: a 4-step cycle with identical
# results was never stopped while 1-3 were). A cycle counts once it has come round twice in a row, as before, and the
# run still needs `threshold` of the agent's turns, so a longer cycle is never stopped sooner than a shorter one.
LOOP_MAX_PERIOD = 6


def loop_detected(body: dict, fmt: str, threshold: int, released=()) -> str | None:
    hit = loop_check(body, fmt, threshold, released)
    return hit.reason if hit else None


def loop_check(body: dict, fmt: str, threshold: int, released=(), every: bool = False):
    """The loop this request is in (a LoopHit), or None. released: what a person released for this agent, as
    (rule, sig, run, anchor) tuples (initech, Nov 12, Release): a run matching one is stopped only once it has gone
    `threshold` further than it was at the release; anything else is checked as usual. every=True: a list of every
    loop found (the stopped request's log row keeps them all, so a Release covers each rule the run trips)."""
    found: list = []
    rel: dict = {}
    for r in released or ():
        try:
            rule, sig, run, anchor = r
        except (TypeError, ValueError):
            continue
        k = (rule, sig, anchor or "")
        rel[k] = max(rel.get(k, 0), int(run))

    def need(rule: str, sig: str, anchor: str, run: int, base_ok: bool) -> bool:
        m0 = rel.get((rule, sig, anchor))
        return base_ok if m0 is None else run >= m0 + threshold

    def hit(h: LoopHit):
        found.append(h)
        return not every

    # 1) tool loop: the same call (ignoring reworded descriptions) keeps returning the same result (timings aside)
    human = _since_human(body)
    steps = [s for s in tool_steps(human, fmt) if s.result is not None]
    # fingerprinted from the newest back, only as far as a repeat reaches: every step's whole result through the
    # timing regex took ~3 ms per request on a 150k-token conversation, though only the last few are compared
    memo: dict[int, tuple] = {}

    def fps(lo: int, hi: int) -> list:
        for i in range(lo, hi):
            if i not in memo:
                s = steps[i]
                memo[i] = (s.name, _args_fp(s.args), _steady_digest(s.result or ""),
                           s.media)
        return [memo[i] for i in range(lo, hi)]

    def before(i: int) -> str:
        """What came just before step i: the step itself (as compared) or, at the start, the conversation's start."""
        return _h(fps(i - 1, i)[0]) if i > 0 else "start"
    n = len(steps)
    for p in range(1, LOOP_MAX_PERIOD + 1):
        if n < 2 * p:
            continue
        tail, k = fps(n - p, n), 1
        while n >= (k + 1) * p and fps(n - (k + 1) * p, n - k * p) == tail:
            k += 1
        # counted in the agent's turns, not calls: three CI runs checked in parallel and still running on the
        # second check were 6 identical calls, and stopped after 2 polls instead of the 6 a single run gets
        ok = k >= 2 and len({s.turn for s in steps[-k * p:]}) >= threshold
        if k >= 2 and (ok or rel):
            # the run's start whatever the period: back while each step repeats the one a period later
            start = n - k * p
            while start > 0 and fps(start - 1, start) == fps(start - 1 + p, start + p):
                start -= 1
            run = len({s.turn for s in steps[start:]})
            sig = _h(_canon(tail))
            names = "/".join(t[0] for t in tail)
            if need("c", sig, before(start), run, ok) and hit(LoopHit(
                    f"the same {names} call(s) returned identical results {k} times in a row ({k * p} tool steps)",
                    "c", sig, run, before(start))):
                return found[0]
            if found and found[-1].rule == "c":
                break         # the same run seen at a longer period: one entry
    # 1b) replay loop: one tool keeps returning the very same result while the agent cycles through calls it
    # already made in that run, in no fixed order. A local-model Hermes crew agent sent its tool bridge 71 calls
    # in a row, rotating ~6 argument sets, each answered by the same "requires 'calls'" error; no period of 1-3 (all
    # the tool-loop rule then looked at) ever repeated, so it was never stopped (probe 29a, Oct 14). Only calls
    # repeated within the run count: an
    # agent trying something new each time (other files, other patterns) that happens to get the same answer
    # isn't replaying anything. Nor does a call repeating the one just before it: that is a poll (a wait with
    # backoff, "sleep 2 && check", "sleep 5 && check", each sent twice, would be stopped after 10 checks), left
    # to the rule above with its own count.
    # A short or empty result is left out: silent commands ("git add x", "sed -i ...", "mkdir -p d") all answer
    # nothing, and an agent iterating sed edits between repeated "git add"s would look like a replay.
    if n >= threshold and _steady_facts(steps[-1].result or "")[1]:
        def same_answer(a, b):
            return a[0] == b[0] and a[2:] == b[2:]   # name, result, media; arguments aside
        newest, i = fps(n - 1, n)[0], n - 1
        # results that differ but each carry the agent framework's own "this tool keeps failing" note count as the
        # same answer (a failure) for the same tool: crew Hermes, Nov 8 23:09, cycled 4 argument sets through its
        # tool bridge, answered by 4 different errors, 28 failures in a row and never stopped. A poll never carries
        # such a note; the replay count below still needs calls the agent had already made
        failing = _flagged_failed(steps[-1].result or "")
        while i > 0 and (same_answer(fps(i - 1, i)[0], newest) or failing and fps(i - 1, i)[0][0] == newest[0]
                         and _flagged_failed(steps[i - 1].result or "")):
            i -= 1
        if n - i > threshold:
            seen, replay_turns, prev = set(), set(), None
            for j, fp in zip(range(i, n), fps(i, n)):
                # a repeat of the call just before counts too when the agent's own framework says that exact
                # call failed again: a poll doesn't fail, so the backoff-poll case above is unaffected (crew
                # Hermes, Nov 8: 37 identical bridge errors, each argument set sent 2-5 times in a row, never
                # stopped; DECISIONS.md probe 29a)
                if (fp[1] in seen and fp[1] != prev
                        or fp[1] == prev and _steady_facts(steps[j].result or "")[2]):
                    replay_turns.add(steps[j].turn)
                seen.add(fp[1])
                prev = fp[1]
            sig = _h(("replay", newest[0], newest[2], newest[3], failing))
            if need("r", sig, before(i), len(replay_turns), len(replay_turns) >= threshold) and hit(LoopHit(
                    f"the {newest[0]} tool returned the same result {n - i} times in a row while the agent "
                    f"repeated calls it had already made ({len(replay_turns)} repeats)",
                    "r", sig, len(replay_turns), before(i))):
                return found[0]
    # 2) event loop: the same message keeps arriving and the agent only replies with text
    ex = _exchanges(body)
    more = max((m for (r, _, _), m in rel.items() if r == "e"), default=0)   # a released run: counted further back
    window = ex[-(threshold + 2 + more):]
    if len(window) >= threshold:
        counts: dict[bytes, int] = {}
        for h, _, _ in window:
            counts[h] = counts.get(h, 0) + 1
        h, cnt = max(counts.items(), key=lambda kv: kv[1])
        replies_used_tools = any(used for hh, used, _ in window[:-1] if hh == h)
        sig = _h(("event", h))
        if more and (("e", sig, "") not in rel):
            # counted in the usual window, as without a release (the wider window is for the released message only)
            narrow = ex[-(threshold + 2):]
            counts = {}
            for hh, _, _ in narrow:
                counts[hh] = counts.get(hh, 0) + 1
            h, cnt = max(counts.items(), key=lambda kv: kv[1])
            replies_used_tools = any(used for hh, used, _ in narrow[:-1] if hh == h)
            sig = _h(("event", h))
            window = narrow
        if not replies_used_tools and len(window) >= threshold and need("e", sig, "", cnt, cnt >= threshold) \
                and hit(LoopHit(f"the same incoming message arrived {cnt} times in the last {len(window)} turns and "
                                "the agent only acknowledged it each time", "e", sig, cnt, "")):
            return found[0]
    # 3) idle loop: a run of automatic notifications, each answered without doing anything. A background task's
    # first "finished" notice doesn't count: a Claude Code fan-out to 10 agents gets 10 of them, each answered
    # "waiting for the rest" (it was stopped at the 8th); a task reporting again and again still counts.
    streak, seen, span = 0, set(), 0
    incoming = _incoming_messages(body)
    for i, (_, used, auto) in enumerate(reversed(ex)):
        replied_without_tools = i == 0 or not used  # the newest one has no reply yet
        if not (auto and replied_without_tools):
            break
        span = i + 1
        done = _finished_tasks(incoming[-1 - i]) if len(incoming) == len(ex) else frozenset()
        if done and not done & seen:
            seen |= done
            continue
        seen |= done
        streak += 1
    if streak:
        first = len(ex) - span
        anchor = _h(ex[first - 1][0]) if first > 0 else "start"
        if need("i", "idle", anchor, streak, streak >= threshold + 2) and hit(LoopHit(
                f"the agent acknowledged {streak} automatic notifications in a row without doing anything "
                "(each acknowledgement resends the whole conversation)", "i", "idle", streak, anchor)):
            return found[0]
    return found if every else None


# ------------------------------------------------------- stored chains
# A request continuing a conversation the provider keeps (OpenAI Responses `previous_response_id`) sends only the
# newest turn, so on its own it can't show a loop. The proxy keeps each stored answer's conversation in compact
# form (roles, tool names, call ids; digests of all text and every tool call's arguments) and the loop stop
# reads the whole chain. Digests keep what the loop stop compares (equal or not), the automatic-message markers
# (Warden's fixed list above, never the agent's text) and whether a tool result was short (SHORT_MARK).
# Audit HAL-001, initech, Nov 3: no readable tool arguments are stored, not even short ones (a password passed to a
# tool in plain text isn't acceptable even locally); until then arguments up to 300 characters were kept as sent.

CHAIN_KEEP = 160          # messages kept per chain: many times the longest loop the stop looks for
# Put on the digest of a tool result shorter than REPLAY_MIN_CHARS (steady text, stripped): the replay rule leaves
# short results out, and a 75-character digest of "OK" would otherwise count as long (audit F-019).
SHORT_MARK = "gw-short"
_SHORT_DIGEST = re.compile(r"gw-digest:[0-9a-f]{64}(?: \S[^\n]*)? " + SHORT_MARK)


def _digest(o) -> str:
    raw = json.dumps(_strip_cc(o), sort_keys=True)
    return ("gw-digest:" + hashlib.sha256(raw.encode()).hexdigest()
            + "".join(" " + mk for mk in AUTOMATED_MARKERS if mk in raw))


def _compact_call(tc) -> dict:
    if not isinstance(tc, dict):
        return {}
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    args = fn.get("arguments")
    if args is not None:
        if isinstance(args, str):
            try:
                fp = _args_fp(json.loads(args))
            except ValueError:
                fp = args
        else:
            fp = _args_fp(args)
        # digest of what the loop stop compares (descriptions aside), so a reworded call decides alike
        args = json.dumps({"gw-digest": _digest(fp)})
    return {"id": tc.get("id", ""), "type": "function", "function": {"name": fn.get("name", ""), "arguments": args}}


def _compact_content(role, c):
    if c is None or c == "":
        return c
    d = _digest(_steady_content(c) if role == "tool" else c)   # compared as the full-history check does
    if role == "tool" and len(_result_text(c).strip()) < REPLAY_MIN_CHARS:
        d += " " + SHORT_MARK
    if role == "user" and not _typed_text(c):
        # no text (an image, a blank, only a client's reminder): not a person stepping in
        return [{"type": "gw-digest", "digest": d}]
    return d


def _result_text(c) -> str:
    """A tool result's steady text, as the replay rule measures it (text parts joined)."""
    from .formats import _content_text
    return _steady(_content_text(c)) if isinstance(c, (str, list)) else ""


def compact_chain(messages: list) -> list:
    """A chat-style conversation as the loop stop keeps it between requests."""
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        cm = {"role": m.get("role"), "content": _compact_content(m.get("role"), m.get("content"))}
        if m.get("tool_calls"):
            cm["tool_calls"] = [_compact_call(tc) for tc in m["tool_calls"]]
        if "tool_call_id" in m:
            cm["tool_call_id"] = m["tool_call_id"]
        out.append(cm)
    return out[-CHAIN_KEEP:]


def chain_view(view: dict, prior: list, setup: int = 0) -> tuple[dict, list]:
    """(what the loop stop reads for a request continuing the stored chain `prior`, the chain so far to keep
    with this request's answer). `setup`: leading messages sent with every request rather than once (the
    Responses `instructions`), kept out of the chain. The current turn is compacted too, so its results compare
    with earlier ones."""
    msgs = view.get("messages") or []
    chain = (_digest_args(prior) + compact_chain(msgs[setup:]))[-CHAIN_KEEP:]
    return {**view, "messages": msgs[:setup] + chain}, chain


# The exact text _compact_call writes (json.dumps of {"gw-digest": _digest(...)}): valid JSON with that one key,
# so it's recognised without parsing. Runs for every stored call on every Responses request with a chain.
_DIGESTED_ARGS = re.compile(r'\{"gw-digest": "gw-digest:[0-9a-f]{64}[^"\\\x00-\x1f]*"\}')


def _digested(args) -> bool:
    if isinstance(args, str) and _DIGESTED_ARGS.fullmatch(args):
        return True
    try:
        a = json.loads(args) if isinstance(args, str) and '"gw-digest"' in args else None
    except ValueError:
        return False
    return isinstance(a, dict) and set(a) == {"gw-digest"}


def _digest_args(prior: list) -> list:
    """A chain stored before 0.6.1 (HAL-001) kept tool-call arguments up to 300 characters as sent: digest them
    as this version does when the chain is read, so they aren't stored again with this turn (each turn's copy
    gets a new 6-hour expiry) and compare with this turn's digests (else the loop count restarts at the
    upgrade). Tool results were digests already; their short-result mark is missing, so a short result stored
    before the upgrade reads as full, as it did then."""
    out = []
    for m in prior:
        calls = m.get("tool_calls") if isinstance(m, dict) else None
        if isinstance(calls, list) and not all(map(_keep_call, calls)):
            m = {**m, "tool_calls": [tc if _keep_call(tc) else _compact_call(tc) for tc in calls]}
        out.append(m)
    return out


def _keep_call(tc) -> bool:
    fn = tc.get("function") if isinstance(tc, dict) else None
    if not isinstance(fn, dict):
        return True
    args = fn.get("arguments")
    return args is None or _digested(args)


# ----------------------------------------------------------------- cache

def cache_key(orig: dict, fmt: str, scope: str = "") -> str:
    """Same answer only for the same request body (cache hints and stream settings aside) sent the same way
    (`scope`: upstream address, beta/version headers, credential hash)."""
    body = strip_cache_hints({k: v for k, v in orig.items() if k not in ("stream", "stream_options")})
    return hashlib.sha256((fmt + scope + json.dumps(body, sort_keys=True, separators=(",", ":"))).encode()).hexdigest()


def cache_eligible(orig: dict, mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "deterministic_only":
        return orig.get("temperature") == 0 and (orig.get("n") in (None, 1))
    return False


# ------------------------------------------------------------------ trim

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


REPEAT_MIN = 10   # identical lines collapsed only from 10 in a row (log spam); shorter runs can be real file content


_PROGRESS_BAR = re.compile(r"\d%|\[[=#>\-\s.*]*\]|[\u2500-\u259f]")   # a percentage, [==>  ], or bar/box glyphs
_PROGRESS_COUNT = re.compile(r"\d+\s*/\s*\d")
_PROGRESS_GLYPHS = re.compile(r"[=#>\-\s.*\[\]|\u2500-\u259f]+")


def _progress_frames(segments: list[str]) -> bool:
    """Carriage-return segments that redraw one terminal line (a progress bar), not CR-separated data."""
    seg = [x for x in segments if x.strip()]
    if len(seg) < 2:
        return True
    # all frames have the same label before their first number (bar glyphs aside), and each shows a bar or a
    # percentage, or a count ("Downloading x 1/3") when that label isn't empty: "Receiving objects: 45% (450/1000),
    # 1.20 MiB | ..." or "Building [==>  ] 45/100: serde". What follows the first number may change (units,
    # ", done."). CR-only data rows ("2026-01-01,5", "3/4,0.75", "a,10%", plain text lines) have no bar and no
    # label, or differ in their label, so they are kept.
    labels = {_PROGRESS_GLYPHS.sub("", re.split(r"\d", x, maxsplit=1)[0]) for x in seg}
    if len(labels) != 1:
        return False
    label = labels.pop()
    return all(_PROGRESS_BAR.search(x) or (label and _PROGRESS_COUNT.search(x)) for x in seg)


def _redraw(line: str) -> str:
    # keep CRLF (and CR CR LF, Windows text-mode output translated twice) line endings as they are: a CR with
    # nothing after it redraws nothing
    body = line.rstrip("\r")
    end = line[len(body):]
    if "\r" not in body:
        return line
    seg = body.split("\r")
    if not _progress_frames(seg):
        return body + end
    # the last frame with text: a blank one after it ("hello world\r " or a short clear) overwrote only part of it on
    # a terminal, so the text still showed; keeping the blank one dropped it
    shown = [x for x in seg if x.strip()]
    return (shown[-1] if shown else seg[-1]) + end


def clean_text(text: str) -> str:
    """Terminal noise out, content kept: colour codes, progress-bar redraws, and long runs of one repeated
    line. Text that only looks like noise (CR-separated data, a few repeated code lines, CRLF) is kept."""
    if "\x1b" in text:
        text = ANSI.sub("", text)
    lines = text.split("\n")
    if "\r" in text:
        lines = [_redraw(ln) for ln in lines]
    out, i = [], 0
    while i < len(lines):
        j = i
        while j + 1 < len(lines) and lines[j + 1] == lines[i]:
            j += 1
        run = j - i + 1
        out.append(lines[i])
        note = f"[previous line repeated {run - 1} more times]"
        # only where the note is shorter than the lines it stands for: ten "x" lines would grow, not shrink
        if run >= REPEAT_MIN and lines[i].strip() and len(note) < (run - 1) * (len(lines[i]) + 1):
            out.append(note)
        elif run > 1:
            out.extend(lines[i + 1:j + 1])
        i = j + 1
    return "\n".join(out)


# raw tool result's digest -> its cleaned text (None: unchanged). Like the loop stop's memo: every result but the
# newest was cleaned on an earlier request of the same agent; at S01's 1,000 agents a log with CR progress lines
# cost ~3.4 ms per request (Oct 20). clean_text is a pure function of the text, so this is exact. Bounded in entries
# and in the characters of the cleaned texts it keeps.
_CLEAN_MEMO: dict[bytes, str | None] = {}
_CLEAN_MEMO_MAX = 4096
_CLEAN_MEMO_CHARS = 4_000_000
_CLEAN_MEMO_MIN = 256       # shorter texts are cheaper to clean than to look up
_clean_memo_chars = 0


def _clean_cached(text: str) -> str:
    global _clean_memo_chars
    if len(text) < _CLEAN_MEMO_MIN:
        return clean_text(text)
    raw = hashlib.sha256(_utf8(text)).digest()
    if raw in _CLEAN_MEMO:
        got = _CLEAN_MEMO[raw]
        return text if got is None else got
    t = clean_text(text)
    keep = None if t == text else t
    size = len(keep) if keep is not None else 0
    if size <= _CLEAN_MEMO_CHARS:
        while _CLEAN_MEMO and (len(_CLEAN_MEMO) >= _CLEAN_MEMO_MAX or _clean_memo_chars + size > _CLEAN_MEMO_CHARS):
            old = _CLEAN_MEMO.pop(next(iter(_CLEAN_MEMO)))     # oldest first (dicts keep insertion order)
            _clean_memo_chars -= len(old) if old is not None else 0
        _CLEAN_MEMO[raw] = keep
        _clean_memo_chars += size
    return t


def trim(body: dict, fmt: str) -> int:
    """Clean tool results in place. Returns characters removed. A repeat of an earlier tool result becomes a
    pointer to it, except where the provider may clear or summarise earlier turns itself (the earlier copy, and
    so the content, would be gone)."""
    from . import providers
    seen: set[bytes] = set()
    dedup = not providers.get(fmt).history_edited_upstream(body)

    def fn(text: str) -> str:
        t = _clean_cached(text)
        if not t.strip() and text.strip():
            return text     # only noise (`clear`'s output): emptied, Anthropic would refuse the empty block
        if dedup and len(t) >= 400:
            h = hashlib.sha256(_utf8(t)).digest()
            if h in seen:
                return "[Output identical to an earlier tool result in this conversation; see above.]"
            seen.add(h)
        return t

    return map_tool_results(body, fmt, fn)


# --------------------------------------------------------------- markers

def _count_markers(body: dict) -> int:
    from . import providers
    return providers.count_cache_hints(body)


def prefix_key(body: dict) -> str:
    return hashlib.sha256(json.dumps([body.get("model"), body.get("system"), body.get("tools")],
                                     sort_keys=True).encode()).hexdigest()


def add_markers(body: dict, fmt: str, seen_recently: Callable[[str], bool]) -> list[str]:
    """Provider-side cache hints, if the provider has any (Anthropic does; see gw/providers)."""
    from . import providers
    return providers.get(fmt).add_cache_markers(body, seen_recently)


# --------------------------------------------------------------- routing

def route_target(body: dict, fmt: str, policy: str, target: str | None) -> str | None:
    if not target or policy == "off":
        return None
    if policy == "always":
        return target
    if policy == "tool_steps":
        if body.get("tools") and assistant_turns(body) >= 1 and last_turn_kind(body, fmt) == "tool_ok":
            return target
    return None


def routed_ok(resp: dict, req: dict, fmt: str, policy: str) -> bool:
    calls, text = response_calls(resp, fmt)
    from . import providers
    if providers.get(fmt).truncated(resp):
        return False
    # a refusal, a context window the cheaper model can't fit, or a paused server-tool turn isn't a usable
    # answer: fall back to the requested model rather than hand the agent the cheaper model's
    choice = (resp.get("choices") or [{}])[0] if isinstance(resp.get("choices"), list) else {}
    stop = resp.get("stop_reason") or (choice.get("finish_reason") if isinstance(choice, dict) else None)
    if stop in ("refusal", "model_context_window_exceeded", "pause_turn", "content_filter"):
        return False
    if policy == "tool_steps":
        if not calls:
            return False
        allowed = tool_names(req, fmt)
        for name, args in calls:
            if name not in allowed:
                return False
            try:
                if not isinstance(json.loads(args), dict):
                    return False
            except ValueError:
                return False
        return True
    return bool(calls) or bool(text.strip())
