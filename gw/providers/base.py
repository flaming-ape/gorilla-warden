# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The adapter interface. The engine only ever calls these methods."""
import json
import math
from typing import Callable

from ..pricing import Usage

# Neutral rate-limit fields that admission understands, whatever the provider's header names are.
LIMIT_KEYS = ("gw-req-limit", "gw-req-left", "gw-tok-limit", "gw-tok-left")
RESPONSE_MARKER = "x-gw-response"     # added by the proxy: "a response came back" (even without limit headers)


class Adapter:
    fmt: str = ""            # wire-format family; also the [upstreams] key
    path: str = ""           # the chat endpoint agents call
    models_path: str = "/v1/models"   # read-only model list: "test connection" calls it (no tokens, no cost)
    upstream: str = ""       # [upstreams] key and connection format if shared with another adapter (default: fmt)
    view_fmt: str = ""       # format of chat_view(), which the rules read (default: fmt)
    savings: bool = True     # trim, response cache and routing may rewrite or replay this format's requests
    answer_length_required: bool = False   # every chat request must carry the answer's longest length (max_tokens)

    auth_header_names: tuple = ()          # headers that carry a credential in this format
    auth_query_names: tuple = ()           # query parameters that may carry one (Google's ?key=)
    return_header_prefixes: tuple = ()     # provider response headers passed back to the agent
    answer_header_names: tuple = ()        # request headers that change the answer (part of the response-cache key)
    cache_hint_keys: tuple = ()            # request fields that are only caching hints (ignored when comparing)
    routes: tuple = ()       # more chat paths, aiohttp patterns (a format with the model in the URL); see from_request

    @property
    def upstream_key(self) -> str:
        return self.upstream or self.fmt

    @property
    def rules_fmt(self) -> str:
        return self.view_fmt or self.fmt

    # ---------------------------------------------------------------- requests
    def matches(self, path: str) -> bool:
        """A clean chat path (no prefix, no doubled slashes) that one of `routes` stands for."""
        return False

    def from_request(self, path: str, body: dict) -> dict:
        """The body the engine works on, from the agent's path (clean, maybe with a /t/ or /a/ prefix) and body. A format that carries the model or
        streaming in the URL copies them in here as "model" and "stream" (which the engine reads), and
        to_upstream takes them out again. Default: the body as sent."""
        return body

    def to_upstream(self, body: dict) -> tuple[str, dict]:
        """The provider path and the body to send it, from the body the engine worked on (maybe routed to
        another model). Default: the adapter's chat path, the body unchanged."""
        return self.path, body

    def upstream_query(self, query: str, body: dict) -> str:
        """The query string to send the provider, from the agent's (e.g. Claude Code's ?beta=true) and the body
        the engine worked on. Default: as the agent sent it."""
        return query

    def is_batch(self, path: str) -> bool:
        """A clean path that submits a batch job (run and billed later, so neither checked nor metered here), beyond
        the engine's own list. Default: False."""
        return False

    def query_refusal(self, query: str, body: dict) -> str | None:
        """Why Gorilla Warden can't serve this request as the agent asked in its query string (sent nowhere,
        refused with a 400), or None. Default: None."""
        return None

    def set_answer_limit(self, body: dict, tokens: int) -> bool:
        """Give a request that sets no answer length this one, in the format's own field (an agent's answer cap,
        Initech, Nov 5). True if set. Default: not set (Anthropic's max_tokens is required, so it is always there)."""
        return False

    def chat_view(self, body: dict) -> dict:
        """The request as the rules read it (loop stop, turn phase, estimates), in rules_fmt. Read-only."""
        return body

    def credential(self, headers) -> str:
        """The bare credential (key or token) from this format's auth header, if present."""
        return ""

    def raw_credential(self, headers) -> str:
        return ""

    def client_caches(self, body: dict) -> bool:
        """Did the agent already ask for provider-side caching itself?"""
        return False

    def claims(self, headers) -> bool:
        """Does a request with these headers belong to this adapter (for routes that don't fix the format)?"""
        return False

    def auth_headers(self, key: str) -> dict:
        raise NotImplementedError

    def probe_headers(self, key: str) -> dict:
        """Headers for the "test connection" call to models_path."""
        return self.auth_headers(key) if key else {}

    def address_probe(self) -> tuple[str, dict, dict] | None:
        """(path, JSON body, headers) of a FREE request that checks an agent's address end to end without a
        key (the setup wizard's "Test the address"), or None if the provider has no free call for it."""
        return None

    def subscription_client(self, headers) -> str | None:
        """The client's name if it may use a subscription login through Gorilla Warden (Claude Code only, and only
        in builds that include pass-through: gw/features.py), else None. This identifies the client from its
        headers: it stops other tools from using a login by accident, and is not a security boundary (a tool could
        copy the headers)."""
        return None

    def plan_windows(self, usage: dict) -> list[dict]:
        """A subscription's usage windows from the kept plan-usage headers, neutral:
        [{"label": "5-hour window", "used": 0..1, "reset": epoch seconds or None}, ...]."""
        return []

    def rate_windows(self, usage: dict) -> list[dict]:
        """An API key's rate limits from the kept rate-limit headers, neutral, for the provider cards:
        [{"label": "requests", "used": 0..1, "reset": epoch seconds or None}, ...]. None by default."""
        return []

    def is_subscription(self, headers) -> bool:
        """Is this a subscription login (not an API key)? Restricted (gw/features.py): only
        Claude Code, in builds that include pass-through (subscription_client)."""
        return False

    # a stream reports its input at the start but its output only at the end (Anthropic's message_start says 1):
    # a stream cut before the end counts the output from what was streamed
    output_counted_at_end = False

    def force_stream_usage(self, body: dict) -> bool:
        """Make a streamed response report usage if the format needs asking. True if the body was changed
        (the proxy then removes the extra usage-only chunk before the agent sees it)."""
        return False

    def add_cache_markers(self, body: dict, seen_recently: Callable[[str], bool]) -> list[str]:
        """Optional: provider-side prompt-cache hints. Default: none."""
        return []

    def history_edited_upstream(self, body: dict) -> bool:
        """Does the provider itself clear or summarise earlier turns of this request before the model reads them?
        Then an earlier tool result may be gone, and trim mustn't point a later identical one back at it."""
        return False

    # ---------------------------------------------------------------- responses
    # the error type of a 413 for a body too large to read (Anthropic's is its own, request_too_large)
    too_large_type = "invalid_request_error"

    def error_body(self, etype: str, msg: str) -> dict:
        raise NotImplementedError

    def error_message(self, body: bytes) -> str:
        """The provider's own reason in an error response body ("" if none). Covers the common shapes:
        {"error": {"message": ...}}, {"error": "..."} and {"message": ...}."""
        try:
            d = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return ""
        if not isinstance(d, dict):
            return ""
        e = d.get("error")
        m = e.get("message") if isinstance(e, dict) else e if isinstance(e, str) else d.get("message")
        return m if isinstance(m, str) else ""

    def stream_error(self, event: dict) -> str | None:
        """The provider's reason if this event of a stream already under way reports an error, else None.
        Both formats send {"error": {...}} (Anthropic as an `event: error`)."""
        if isinstance(event, dict) and event.get("error") is not None:
            e = event["error"]
            m = e.get("message") if isinstance(e, dict) else e
            return m if isinstance(m, str) and m else "error event"
        return None

    def replayable(self, resp: dict) -> bool:
        """Can sse() replay this whole answer to a streaming client without losing anything? Else not cached."""
        return True

    def has_answer(self, resp: dict) -> bool:
        """Does the answer hold anything for the agent (text or a call)? An empty one is what agents retry, so
        it is never cached: the retry gets a fresh answer, not the same nothing again."""
        return True

    def finished(self, resp: dict) -> bool:
        """Did the answer end normally (the provider sent its stop reason)? Only finished answers are cached."""
        raise NotImplementedError

    def sse_error(self, etype: str, msg: str) -> bytes:
        """An error event that ends a stream already under way (the status line has been sent)."""
        return b"data: " + json.dumps(self.error_body(etype, msg)).encode() + b"\n\n"

    def usage(self, resp: dict, sent: str | None = None) -> Usage:
        """Billed usage of an answer to a request for model `sent`."""
        raise NotImplementedError

    def served_model(self, resp: dict, sent: str) -> str:
        """The model that produced the answer, to price it by. Only Anthropic can answer from another one."""
        return sent

    def calls(self, resp: dict) -> tuple[list[tuple[str, str]], str]:
        raise NotImplementedError

    def continues(self, body: dict) -> tuple[str | None, bool]:
        """For conversations the provider keeps (only the newest turn is sent): (id of the stored answer this
        request continues, whether the provider will store this request's answer for a later one to continue)."""
        return None, False

    def conversation(self, body: dict) -> str | None:
        """The key of a conversation the provider keeps by its own id rather than by answer (the Responses API's
        `conversation`), as chains are stored: each turn's chain is kept under it too. None if none."""
        return None

    def continuable(self, resp: dict) -> bool:
        """Can a later request continue this stored answer (keep its conversation for the loop stop)?"""
        return self.ended(resp)

    def ended(self, resp: dict) -> bool:
        """Did the provider end the answer itself (any stop reason, a length cut included)? A stream that closes
        before this, and before its last event (stream_end), was cut short."""
        return self.finished(resp)

    def stream_end(self, data: str, event) -> bool:
        """Is this stream event (its data, and the object read from it or None) the stream's last one?"""
        return False

    def billed_from(self, body: dict) -> str | None:
        """Id of the stored answer whose whole conversation this request is billed for (pre-send estimates)."""
        return self.continues(body)[0]

    def setup_messages(self, body: dict) -> int:
        """Leading messages of chat_view(body) sent with every request of a stored conversation, not once."""
        return 0

    def answer_view(self, resp: dict) -> list:
        """An answer's output as chat-style assistant messages (the read-only view the loop stop keeps)."""
        return []

    def truncated(self, resp: dict) -> bool:
        raise NotImplementedError

    def sse(self, resp: dict, include_usage: bool = True) -> list[bytes]:
        raise NotImplementedError

    def accumulator(self):
        raise NotImplementedError

    # ---------------------------------------------------------------- limits and plans
    def counted_tokens(self, u: Usage) -> int:
        """Input tokens that count against the provider's per-minute token limit."""
        return u.total_input

    def limit_fields(self, headers) -> dict:
        """The provider's rate-limit headers as neutral LIMIT_KEYS fields (only those present)."""
        return {}

    def plan_usage(self, headers) -> dict:
        """Subscription plan usage headers worth showing on the dashboard (none by default)."""
        return {}


def rate_window(label: str, limit, left, reset) -> dict | None:
    """One neutral rate-limit window from a limit and what's left of it (header strings); None if they don't parse."""
    try:
        lim, rem = float(limit), float(left)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lim) and math.isfinite(rem)) or lim <= 0:
        return None
    if reset is not None and not math.isfinite(reset):
        reset = None
    return {"label": label, "used": round(min(1.0, max(0.0, 1 - rem / lim)), 4), "reset": reset}


def pick(headers, names: dict) -> dict:
    """{neutral key: value} for the first matching header name of each neutral key."""
    h = {k.lower(): v for k, v in headers.items()}
    out = {}
    for neutral, candidates in names.items():
        for c in candidates:
            if c in h:
                out[neutral] = h[c]
                break
    return out
