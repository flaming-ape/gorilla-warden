# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Anthropic Messages API (native adapter)."""
import json
import math
from datetime import datetime
from typing import Callable

from .. import tokens
from ..formats import (ANTHROPIC, AnthropicAccumulator, answering_model, anthropic_sse, assistant_turns,
                       has_cache_control, response_calls, usage_from_response)
from ..pricing import Usage, price_of, same_model
from .base import Adapter, pick, rate_window

LIMIT_HEADERS = {"gw-req-limit": ("anthropic-ratelimit-requests-limit",),
                 "gw-req-left": ("anthropic-ratelimit-requests-remaining",),
                 "gw-tok-limit": ("anthropic-ratelimit-input-tokens-limit",),
                 "gw-tok-left": ("anthropic-ratelimit-input-tokens-remaining",)}


def _blocks(resp: dict) -> list:
    """The answer's content blocks; none when an odd answer's content isn't a list."""
    c = resp.get("content")
    return c if isinstance(c, list) else []


class AnthropicAdapter(Adapter):
    fmt = ANTHROPIC
    answer_length_required = True      # Messages API: max_tokens is a required field
    path = "/v1/messages"
    output_counted_at_end = True    # message_start: the input, and 1 output token
    auth_header_names = ("x-api-key",)
    answer_header_names = ("anthropic-beta", "anthropic-version")
    return_header_prefixes = ("anthropic-ratelimit", "anthropic-organization-id")
    cache_hint_keys = ("cache_control",)

    def credential(self, headers) -> str:
        return headers.get("x-api-key", "")

    def raw_credential(self, headers) -> str:
        return headers.get("x-api-key", "")

    def client_caches(self, body: dict) -> bool:
        return has_cache_control(body)

    def claims(self, headers) -> bool:
        return "anthropic-version" in headers or "x-api-key" in headers

    def auth_headers(self, key: str) -> dict:
        return {"x-api-key": key}

    def probe_headers(self, key: str) -> dict:
        # the Models API requires a version header (docs.anthropic.com, "List Models")
        return {**self.auth_headers(key), "anthropic-version": "2023-06-01"}

    def address_probe(self):
        # token counting is free (docs.anthropic.com, "Token counting")
        return ("/v1/messages/count_tokens",
                {"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "hi"}]},
                {"anthropic-version": "2023-06-01"})

    def subscription_client(self, headers) -> str | None:
        # Claude Code 2.1.286 (captured 2026-10-04): User-Agent "claude-cli/2.1.286 (external, sdk-cli)", x-app "cli"
        if headers.get("User-Agent", "").startswith("claude-cli/") and headers.get("x-app") == "cli":
            return "Claude Code"
        return None

    def plan_windows(self, usage: dict) -> list[dict]:
        # sent on every subscription response: anthropic-ratelimit-unified-{5h,7d}-{utilization,reset}
        out = []
        for w, label in (("5h", "5-hour window"), ("7d", "week")):
            try:
                u = float(usage[f"anthropic-ratelimit-unified-{w}-utilization"])
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(u):    # "nan" / "inf" parse as floats, and NaN in the JSON broke the dashboard's page
                continue
            try:
                reset = float(usage.get(f"anthropic-ratelimit-unified-{w}-reset"))
            except (TypeError, ValueError):
                reset = None
            if reset is not None and not math.isfinite(reset):
                reset = None
            out.append({"label": label, "used": u / 100 if u > 1 else u, "reset": reset})
        return out

    def is_subscription(self, headers) -> bool:
        # Claude Code signed in with a Pro/Max subscription marks requests with an OAuth beta flag.
        return "oauth" in headers.get("anthropic-beta", "").lower()

    def add_cache_markers(self, body: dict, seen_recently: Callable[[str], bool]) -> list[str]:
        """Add cache_control breakpoints on the stable prefix (when reuse is likely) and on the conversation so
        far. Returns what was added."""
        from ..rules import _count_markers, prefix_key
        if "cache_control" in body:
            # automatic caching (a top-level cache_control): the client manages caching, and an added 5-minute
            # marker could come ahead of its 1-hour one
            return []
        p = price_of(str(body.get("model")))
        minimum = p.min_cache_tokens if p else 1024
        used = _count_markers(body)
        added = []
        system = body.get("system")
        tools_ = body.get("tools") or []
        # an added marker is the default 5-minute kind, and a 5-minute entry may not come before a 1-hour one
        # (Anthropic prompt-caching docs, "Mixing different TTLs"): no prefix marker ahead of a client's 1h marker
        prefix_has = (has_cache_control(system) or has_cache_control(tools_)
                      or _has_1h_marker(body.get("messages")))
        tools_json, system_json = json.dumps(tools_), json.dumps(system or "")
        prefix_est = tokens.estimate(tools_json) + tokens.estimate(system_json)
        # with both in the body, the whole body's JSON holds both of them (a marker added below only lengthens
        # them), so the body is at least this long: enough to skip writing out a 200 KB body just to measure it
        body_floor = len(tools_json) + len(system_json) if body.get("tools") and body.get("system") else 0
        reuse_likely = bool(tools_) or assistant_turns(body) >= 1
        if not prefix_has and used < 4 and prefix_est >= minimum and (
                reuse_likely or seen_recently(prefix_key(body))):
            # the marker goes on the last system block, else the last tool loaded up front (a deferred tool,
            # `defer_loading`, isn't part of the cached prefix); never on an empty text block (the API refuses it)
            loaded = [t for t in tools_ if isinstance(t, dict) and not t.get("defer_loading")]
            target = None
            if isinstance(system, str) and system:
                body["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
                target = True
            elif isinstance(system, list) and system and _markable(system[-1]):
                target = system[-1]
            elif not system and loaded:
                target = loaded[-1]
            if isinstance(target, dict):
                target["cache_control"] = {"type": "ephemeral"}
            if target is not None:
                used += 1
                added.append("prefix")
        msgs = body.get("messages") or []
        if msgs and used < 4 and assistant_turns(body) >= 1 and not has_cache_control(msgs[-1]):
            if (body_floor + 3) // 4 >= minimum or tokens.estimate(json.dumps(body)) >= minimum:
                # Only mark messages already in block form. Converting a plain-string message for one turn would
                # make it differ from how it is sent on the next turn, which could trip the edited-history check.
                # A refusal fallback's switch marker (type "fallback") isn't documented as taking cache_control.
                c = msgs[-1].get("content")
                if isinstance(c, list) and c and _markable(c[-1]):
                    c[-1]["cache_control"] = {"type": "ephemeral"}
                    added.append("conversation")
        return added

    def history_edited_upstream(self, body: dict) -> bool:
        # context editing (`context_management`): clear_tool_uses replaces the oldest tool results with a
        # placeholder, compaction summarises earlier turns; only clear_thinking leaves tool results alone
        cm = body.get("context_management")
        edits = cm.get("edits") if isinstance(cm, dict) else None
        if cm and not isinstance(edits, list):
            return True
        return any(not (isinstance(e, dict) and str(e.get("type", "")).startswith("clear_thinking"))
                   for e in edits or [])

    too_large_type = "request_too_large"     # its documented 413 error type

    def error_body(self, etype: str, msg: str) -> dict:
        return {"type": "error", "error": {"type": etype, "message": msg}}

    def sse_error(self, etype: str, msg: str) -> bytes:
        return b"event: error\ndata: " + json.dumps(self.error_body(etype, msg)).encode() + b"\n\n"

    def usage(self, resp: dict, sent: str | None = None) -> Usage:
        return usage_from_response(resp, ANTHROPIC, sent)

    def served_model(self, resp: dict, sent: str) -> str:
        # a refusal fallback (`fallbacks`), or sticky routing after one, answers from another model, named in the
        # answer's (or message_start's) `model`, or after a mid-stream decline only in the fallback block, and billed
        # at its rates; a dated snapshot of `sent` is still `sent`
        m = answering_model(resp) if isinstance(resp, dict) else None
        return m if m and not same_model(m, sent) else sent

    def calls(self, resp: dict):
        return response_calls(resp, ANTHROPIC)

    def finished(self, resp: dict) -> bool:
        return bool(resp.get("stop_reason"))

    def stream_end(self, data: str, event) -> bool:
        return isinstance(event, dict) and event.get("type") == "message_stop"

    # server tools that only read (search, fetch, tool lookup); others run code or MCP calls on the provider's side
    READ_ONLY_SERVER_TOOLS = ("web_search", "web_fetch", "tool_search")

    def replayable(self, resp: dict) -> bool:
        # a replay would tell the agent an action ran (a ticket filed, code run in its container) when it didn't
        for b in _blocks(resp):
            if isinstance(b, dict) and (b.get("type") == "mcp_tool_use" or (
                    b.get("type") == "server_tool_use"
                    and not str(b.get("name", "")).startswith(self.READ_ONLY_SERVER_TOOLS))):
                return False
        return True

    def has_answer(self, resp: dict) -> bool:
        # thinking alone (or blank text) shows the agent nothing; any other block (a call, a server tool) is an answer
        for b in _blocks(resp):
            if isinstance(b, dict) and b.get("type") not in ("text", "thinking", "redacted_thinking"):
                return True
            if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip():
                return True
        return False

    def truncated(self, resp: dict) -> bool:
        return resp.get("stop_reason") == "max_tokens"

    def sse(self, resp: dict, include_usage: bool = True) -> list[bytes]:
        return anthropic_sse(resp)

    def accumulator(self):
        return AnthropicAccumulator()

    def counted_tokens(self, u: Usage) -> int:
        return u.input + u.cache_write          # Anthropic: tokens read from the cache don't count

    def limit_fields(self, headers) -> dict:
        return pick(headers, LIMIT_HEADERS)

    def plan_usage(self, headers) -> dict:
        return {k.lower(): v for k, v in headers.items() if k.lower().startswith("anthropic-ratelimit")}

    def rate_windows(self, usage: dict) -> list[dict]:
        # an API key's per-minute limits: anthropic-ratelimit-{requests,input-tokens,output-tokens}-{limit,remaining,
        # reset}, the reset as an RFC 3339 time (docs.claude.com, "Rate limits", response headers)
        out = []
        for key, label in (("requests", "requests"), ("input-tokens", "input tokens"), ("output-tokens", "output tokens")):
            reset = None
            try:
                reset = datetime.fromisoformat(str(usage.get(f"anthropic-ratelimit-{key}-reset"))).timestamp()
            except (TypeError, ValueError, OverflowError):
                pass
            w = rate_window(label, usage.get(f"anthropic-ratelimit-{key}-limit"),
                            usage.get(f"anthropic-ratelimit-{key}-remaining"), reset)
            if w:
                out.append(w)
        return out


def _markable(block) -> bool:
    """Can an added cache marker go on this content block? Not on thinking blocks or a refusal fallback's switch
    marker, and not on an empty text block (the API refuses cache_control there)."""
    if not isinstance(block, dict) or block.get("type") in ("thinking", "redacted_thinking", "fallback"):
        return False
    return not (block.get("type") == "text" and not block.get("text"))


def _has_1h_marker(x) -> bool:
    if isinstance(x, dict):
        cc = x.get("cache_control")
        if isinstance(cc, dict) and cc.get("ttl") == "1h":
            return True
        return any(_has_1h_marker(v) for v in x.values() if isinstance(v, (dict, list)))
    if isinstance(x, list):
        return any(_has_1h_marker(v) for v in x)
    return False
