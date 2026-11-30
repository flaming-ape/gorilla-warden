# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""OpenAI Responses API (`/v1/responses`): what OpenAI's Codex CLI and the OpenAI Agents SDK use.

Same account, key and rate limits as Chat Completions (shares the `openai` upstream), different wire format:
the request has `instructions` + `input` items instead of `messages`, the answer has `output` items, and a
stream is a series of typed events ending with `response.completed`, which carries the whole answer and its
usage. For the engine's rules (loop stop, turn phase, estimates) the adapter gives a read-only Chat Completions
view of the request (`chat_view`). Rules that rewrite the request or replay answers (trim, response cache,
routing) are off for this format (`savings = False`): stored responses have server-side ids that a replayed
answer would reuse, and trimming would change items the provider may hold encrypted reasoning for.
"""
import json

from ..formats import OPENAI, StreamEventError, count
from ..pricing import Usage
from .openai_compat import OpenAICompatAdapter

RESPONSES = "openai-responses"

CALL_ITEMS = ("function_call", "custom_tool_call", "local_shell_call", "computer_call", "shell_call",
              "apply_patch_call")
OUTPUT_ITEMS = ("function_call_output", "custom_tool_call_output", "local_shell_call_output", "computer_call_output",
                "shell_call_output", "apply_patch_call_output")
# built-in tools whose call item holds its arguments in one field: (tool name, field)
BUILTIN_CALLS = {"local_shell_call": ("local_shell", "action"), "computer_call": ("computer", "action"),
                 "shell_call": ("shell", "action"), "apply_patch_call": ("apply_patch", "operation")}


def _str(v) -> str:
    """An id or name as a string whatever the agent sent (the provider judges odd ones; the loop stop mustn't crash)."""
    return v if isinstance(v, str) else "" if v is None else json.dumps(v, sort_keys=True)


def _call(it: dict) -> tuple[str, str]:
    """(name, JSON arguments) of a tool-call item, whatever its kind."""
    t = it.get("type")
    if t == "function_call":
        return _str(it.get("name")), it.get("arguments") or ""
    if t == "custom_tool_call":
        return _str(it.get("name")), json.dumps({"input": it.get("input", "")})
    # built-in tools (local_shell_call, computer_call, shell_call, apply_patch_call): the action is the arguments
    name, field = BUILTIN_CALLS[t]
    return name, json.dumps(it.get(field), sort_keys=True)


def _result(output):
    """A tool output as chat-style content: text parts as text, anything else (screenshots, files) kept whole,
    so two different image-only results don't look like the same empty text to the loop stop."""
    if isinstance(output, dict):   # computer_call_output: {"type": "computer_screenshot", "image_url": ...}
        output = [output]
    if not isinstance(output, list) or all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in output):
        return _text(output)
    return [{"type": "text", "text": p["text"]} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
            for p in output]


def _text(content) -> str:
    """Plain text of a Responses content value: a string, or parts such as input_text / output_text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


class OpenAIResponsesAdapter(OpenAICompatAdapter):
    fmt = RESPONSES
    upstream = OPENAI
    path = "/v1/responses"
    view_fmt = OPENAI
    savings = False

    def claims(self, headers) -> bool:
        return False   # pass-through calls without a fixed route are Chat Completions' (same auth header)

    def force_stream_usage(self, body: dict) -> bool:
        return False   # response.completed always carries usage

    def set_answer_limit(self, body: dict, tokens: int) -> bool:
        if body.get("max_output_tokens") is not None:
            return False
        body["max_output_tokens"] = tokens
        return True

    # ---------------------------------------------------------------- requests
    def chat_view(self, body: dict) -> dict:
        msgs = []
        if isinstance(body.get("instructions"), str) and body["instructions"]:
            msgs.append({"role": "system", "content": body["instructions"]})
        inp = body.get("input")
        if isinstance(inp, str):
            msgs.append({"role": "user", "content": inp})
        for it in inp if isinstance(inp, list) else []:
            if not isinstance(it, dict):
                continue
            t = it.get("type") or ("message" if "role" in it else None)
            if t == "message":
                # images and files kept whole (as in a tool output): two different image-only messages aren't the
                # same empty text to the loop stop
                msgs.append({"role": it.get("role", "user"), "content": _result(it.get("content"))})
            elif t in CALL_ITEMS:
                name, args = _call(it)
                tc = {"id": _str(it.get("call_id")), "type": "function",
                      "function": {"name": name, "arguments": args}}
                if msgs and msgs[-1]["role"] == "assistant":
                    msgs[-1].setdefault("tool_calls", []).append(tc)   # text then calls = one assistant turn
                else:
                    msgs.append({"role": "assistant", "content": None, "tool_calls": [tc]})
            elif t in OUTPUT_ITEMS:
                msgs.append({"role": "tool", "tool_call_id": _str(it.get("call_id") or it.get("id")),
                             "content": _result(it.get("output"))})
        tools = [{"type": "function", "function": {"name": t["name"]}}
                 for t in body.get("tools") or [] if isinstance(t, dict) and t.get("name")]
        return {"model": body.get("model"), "messages": msgs, "tools": tools,
                "max_tokens": body.get("max_output_tokens"), "stream": body.get("stream")}

    # ---------------------------------------------------------------- responses
    def usage(self, resp: dict, sent: str | None = None) -> Usage:
        u = resp.get("usage") or {}   # not an object: raises, an odd answer (as before)
        # counts sent as strings ("50") are read (audit F-006): before, they raised and the answer was estimated
        total = count(u.get("input_tokens"))
        details = u.get("input_tokens_details")
        details = details if isinstance(details, dict) else {}
        cached = count(details.get("cached_tokens"))
        # cache writes (GPT-5.6 and later bill them at 1.25x input for "30m", 2.5x for "12h"; prompt-caching guide,
        # read 2026-11-11): input_tokens counts reads, writes and ordinary input together ("12000 - 4000 - 7000"),
        # and cache_write_tokens_details splits the writes by TTL (ttl_30m_tokens + ttl_12h_tokens = the total).
        # The 12-hour part goes in cache_write_1h, the field for the longer, dearer write.
        written = count(details.get("cache_write_tokens"))
        split = details.get("cache_write_tokens_details")
        long_ttl = count(split.get("ttl_12h_tokens")) if isinstance(split, dict) else 0
        written = max(written, long_ttl)
        tier = resp.get("service_tier")     # as in Chat Completions: "priority" is billed higher (pricing.py)
        # the hosted web search tool is billed per call on top of tokens; the answer lists each as an output item
        # (usage doesn't count them). Every web_search_call counts, whatever its action: the high side
        out = resp.get("output")
        searches = sum(1 for it in out if isinstance(it, dict) and it.get("type") == "web_search_call") \
            if isinstance(out, list) else 0
        return Usage(input=max(0, total - cached - written), cache_read=cached, cache_write=written,
                     cache_write_1h=long_ttl, output=count(u.get("output_tokens")),
                     service_tier=tier if isinstance(tier, str) else "", web_searches=searches)

    def calls(self, resp: dict):
        calls, text = [], []
        for it in resp.get("output") or []:
            if not isinstance(it, dict):
                continue
            if it.get("type") in CALL_ITEMS:
                calls.append(_call(it))
            elif it.get("type") == "message":
                text.append(_text(it.get("content")))
        return calls, "".join(text)

    def finished(self, resp: dict) -> bool:
        return resp.get("status") == "completed"

    def conversation(self, body: dict) -> str | None:
        # `conversation`: an id, or {"id": ...}; the provider adds each turn to it, so a request sends only the
        # newest items (audit F-014: the loop stop never saw the history). "conv:" keeps it apart from
        # answer ids ("resp_...")
        c = body.get("conversation")
        c = c.get("id") if isinstance(c, dict) else c
        return "conv:" + c if isinstance(c, str) and c else None

    def continues(self, body: dict) -> tuple[str | None, bool]:
        prev = body.get("previous_response_id")
        conv = self.conversation(body)
        # `store` defaults to true; background answers arrive later on a polled GET, which isn't seen here
        return (prev if isinstance(prev, str) and prev else conv,
                (body.get("store") is not False or conv is not None) and body.get("background") is not True)

    def ended(self, resp: dict) -> bool:
        # an answer cut at max_output_tokens (or by the content filter) is stored and can be continued too
        return resp.get("status") in ("completed", "incomplete")

    def stream_end(self, data: str, event) -> bool:
        return isinstance(event, dict) and event.get("type") in (
            "response.completed", "response.incomplete", "response.failed")

    def setup_messages(self, body: dict) -> int:
        return 1 if isinstance(body.get("instructions"), str) and body["instructions"] else 0   # as chat_view

    def answer_view(self, resp: dict) -> list:
        out = resp.get("output")
        return self.chat_view({"input": out})["messages"] if isinstance(out, list) else []

    def truncated(self, resp: dict) -> bool:
        return (resp.get("status") == "incomplete"
                and (resp.get("incomplete_details") or {}).get("reason") == "max_output_tokens")

    def stream_error(self, event: dict) -> str | None:
        """`{"type": "error", "message": ...}` or `response.failed` (reason in response.error)."""
        if not isinstance(event, dict):
            return None
        if event.get("type") == "error":
            e = event.get("error")
            m = event.get("message") or (e.get("message") if isinstance(e, dict) else e)   # Ollama-style: a string
            return m if isinstance(m, str) and m else "error event"
        if event.get("type") == "response.failed":
            r = event.get("response")
            e = r.get("error") if isinstance(r, dict) else None
            m = e.get("message") if isinstance(e, dict) else e
            return m if isinstance(m, str) and m else "response failed"
        if not event.get("type"):   # an OpenAI-compatible server's untyped {"error": {...}}
            return super().stream_error(event)
        return None

    def sse_error(self, etype: str, msg: str) -> bytes:
        """A Responses stream's error event (`event: error`, type "error", code, message). The nested "error" is
        what the OpenAI SDKs check to raise it as an API error rather than hand it on as an ordinary event."""
        return ("event: error\ndata: " + json.dumps({"type": "error", "code": etype, "message": msg, "param": None,
                                                     **self.error_body(etype, msg)}) + "\n\n").encode()

    def sse(self, resp: dict, include_usage: bool = True) -> list[bytes]:
        """A whole answer as a minimal event stream (start and end; clients rebuild the answer from the end)."""
        def ev(t, **kw):
            return f"event: {t}\ndata: {json.dumps({'type': t, **kw})}\n\n".encode()
        started = dict(resp, status="in_progress", output=[], usage=None)
        return [ev("response.created", response=started, sequence_number=0),
                ev("response.completed", response=resp, sequence_number=1)]

    def accumulator(self):
        return ResponsesAccumulator()


class ResponsesAccumulator:
    """Rebuilds the answer from a Responses event stream. The final event (`response.completed`, or
    `response.incomplete` / `response.failed`) carries the whole answer; if the stream stops before it, the
    finished output items and what has arrived of the unfinished ones (text, tool-call arguments, reasoning
    summaries: every `*.delta`) are what's known."""

    def __init__(self):
        self.resp: dict = {"object": "response", "status": None, "output": [], "usage": None}
        self._items: list[dict] = []
        self._partial: dict = {}     # output_index -> [event type of its first delta, pieces]

    def add(self, data: str) -> dict | None:
        if not data or data == "[DONE]":
            return None
        e = json.loads(data)
        if not isinstance(e, dict):     # e.g. data: "overloaded" from a compatible server
            raise StreamEventError(e if isinstance(e, str) and e else f"stream event is not an object: {data[:80]}")
        t = e.get("type", "")
        idx = e.get("output_index")
        idx = idx if isinstance(idx, int) else -1
        if isinstance(e.get("response"), dict):
            self.resp = dict(e["response"])
        elif t == "response.output_item.done" and isinstance(e.get("item"), dict):
            self._items.append(e["item"])
            self._partial.pop(idx, None)
        elif isinstance(t, str) and t.endswith(".delta") and isinstance(e.get("delta"), str):
            self._partial.setdefault(idx, [t, []])[1].append(e["delta"])
        return e

    def result(self) -> dict:
        r = dict(self.resp)
        if not r.get("output"):
            items = list(self._items)
            for idx in sorted(self._partial):   # cut off mid-item: kept so that it's counted
                t, pieces = self._partial[idx]
                if t == "response.output_text.delta":
                    items.append({"type": "message", "role": "assistant",
                                  "content": [{"type": "output_text", "text": "".join(pieces)}]})
                else:   # not a usable call or answer: only its length matters
                    items.append({"type": "unfinished", "event": t, "text": "".join(pieces)})
            r["output"] = items
        return r


COMPACT = "openai-responses-compact"


class OpenAIResponsesCompactAdapter(OpenAIResponsesAdapter):
    """`/v1/responses/compact`: Codex CLI and the Agents SDK can shrink a long conversation with this call. It's
    billed like a normal turn (the whole conversation goes in), so it's metered and limited the same way. The
    answer is one JSON object, never a stream: `{"object": "response.compaction", "output": [the user messages,
    one encrypted compaction item], "usage": {...}}` in the same usage shape as /v1/responses (OpenAI's API
    reference, checked 2026-10-05). It has no `status`, and its output is a summary, not tool calls."""
    fmt = COMPACT
    path = "/v1/responses/compact"

    def set_answer_limit(self, body: dict, tokens: int) -> bool:
        return False   # a summary of the conversation: the call takes no answer length

    def finished(self, resp: dict) -> bool:
        return resp.get("object") == "response.compaction"

    def truncated(self, resp: dict) -> bool:
        return False

    def calls(self, resp: dict):
        return [], ""

    def continues(self, body: dict) -> tuple[str | None, bool]:
        return None, False   # a summary, not a turn: nothing for the loop stop to follow

    def billed_from(self, body: dict) -> str | None:
        prev = body.get("previous_response_id")   # the whole stored conversation is read (and billed)
        return prev if isinstance(prev, str) and prev else None
