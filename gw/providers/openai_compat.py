# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""OpenAI-compatible Chat Completions (OpenAI, and the providers that copy its API). Provider-specific
"flavours" (usage fields, header names, model names) are added here (docs/provider-adapters-plan.md)."""
import re

from ..formats import OPENAI, OpenAIAccumulator, openai_extras, openai_sse, response_calls, usage_from_response
from ..pricing import Usage
from .base import Adapter, pick, rate_window


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _first_choice(resp: dict) -> dict:
    """The first choice, or {} when an odd answer has none that's an object (was a Warden 500; fuzzed, Oct 16)."""
    c = _list(resp.get("choices"))[:1] or [{}]
    return c[0] if isinstance(c[0], dict) else {}


LIMIT_HEADERS = {"gw-req-limit": ("x-ratelimit-limit-requests",),
                 "gw-req-left": ("x-ratelimit-remaining-requests",),
                 "gw-tok-limit": ("x-ratelimit-limit-tokens",),
                 "gw-tok-left": ("x-ratelimit-remaining-tokens",)}


class OpenAICompatAdapter(Adapter):
    fmt = OPENAI
    path = "/v1/chat/completions"
    auth_header_names = ("authorization",)
    return_header_prefixes = ("x-ratelimit", "openai-")     # openai-organization, openai-processing-ms, ...
    # organization and project pick project-scoped models, retention settings and billing under one key
    answer_header_names = ("openai-organization", "openai-project")

    def set_answer_limit(self, body: dict, tokens: int) -> bool:
        # max_completion_tokens: OpenAI's field (its reasoning models refuse the older max_tokens)
        if body.get("max_tokens") is not None or body.get("max_completion_tokens") is not None:
            return False
        body["max_completion_tokens"] = tokens
        return True

    def credential(self, headers) -> str:
        auth = headers.get("Authorization", "")
        return auth[7:].strip() if auth[:7].lower() == "bearer " else ""   # the scheme is case-insensitive

    def raw_credential(self, headers) -> str:
        return headers.get("Authorization", "")

    def claims(self, headers) -> bool:
        return "authorization" in {k.lower() for k in headers}

    def auth_headers(self, key: str) -> dict:
        return {"Authorization": f"Bearer {key}"}

    def force_stream_usage(self, body: dict) -> bool:
        if body.get("stream") and not (body.get("stream_options") or {}).get("include_usage"):
            body["stream_options"] = dict(body.get("stream_options") or {}, include_usage=True)
            return True
        return False

    def error_body(self, etype: str, msg: str) -> dict:
        return {"error": {"message": msg, "type": etype, "code": etype}}

    def usage(self, resp: dict, sent: str | None = None) -> Usage:
        return usage_from_response(resp, OPENAI)

    def calls(self, resp: dict):
        return response_calls(resp, OPENAI)

    def finished(self, resp: dict) -> bool:
        return bool(_first_choice(resp).get("finish_reason"))

    def stream_end(self, data: str, event) -> bool:
        return data.strip() == "[DONE]"

    def replayable(self, resp: dict) -> bool:
        # annotations, audio, reasoning text, ...: their streamed form isn't checked against a real stream (openai_sse
        # sends each as one delta, good enough for a routed answer), so like the stream reader, don't cache them
        return not openai_extras(resp)

    def has_answer(self, resp: dict) -> bool:
        for c in _list(resp.get("choices")):
            m = c.get("message") if isinstance(c, dict) else None
            m = m if isinstance(m, dict) else {}
            if str(m.get("content") or "").strip() or any(m.get(k) for k in ("tool_calls", "function_call", "refusal")):
                return True
        return False

    def truncated(self, resp: dict) -> bool:
        return _first_choice(resp).get("finish_reason") == "length"

    def sse(self, resp: dict, include_usage: bool = True) -> list[bytes]:
        return openai_sse(resp, include_usage)

    def accumulator(self):
        return OpenAIAccumulator()

    def limit_fields(self, headers) -> dict:
        return pick(headers, LIMIT_HEADERS)

    def plan_usage(self, headers) -> dict:
        # the rate-limit headers, for the provider card's "% used · resets in" (numbers and durations only)
        return {k.lower(): v for k, v in headers.items() if k.lower().startswith("x-ratelimit-")}

    def rate_windows(self, usage: dict) -> list[dict]:
        # x-ratelimit-{limit,remaining,reset}-{requests,tokens}; the reset is a duration such as "1s" or "6m0s"
        # (platform.openai.com, "Rate limits", rate limits in headers), counted from when the headers were kept
        out = []
        for key in ("requests", "tokens"):
            reset, left = None, usage.get(f"x-ratelimit-reset-{key}")
            if isinstance(left, str) and isinstance(usage.get("ts"), (int, float)):
                parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", left)
                if parts and "".join(n + u for n, u in parts) == left.strip():
                    reset = usage["ts"] + sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600}[u] for n, u in parts)
            w = rate_window(key, usage.get(f"x-ratelimit-limit-{key}"), usage.get(f"x-ratelimit-remaining-{key}"), reset)
            if w:
                out.append(w)
        return out
