# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Provider adapters: the only place that knows how a particular provider speaks.

The engine (proxy, rules, admission, guard, store, dashboard) works in neutral terms and asks the request's
adapter for anything provider-specific: request/response format, auth header, how usage is counted against
rate limits, rate-limit headers, subscription detection, optional features such as Anthropic cache markers.
Adding a provider means adding an adapter here (initech, 2026-10-04: "one adapter, never touching the engine");
tests/test_neutral.py fails if provider specifics appear in engine modules.
"""
import base64
import json
import re
from urllib.parse import parse_qsl, urlencode, urlparse

from .base import LIMIT_KEYS, RESPONSE_MARKER, Adapter
from .anthropic import AnthropicAdapter
from .openai_compat import OpenAICompatAdapter
from .openai_responses import OpenAIResponsesAdapter, OpenAIResponsesCompactAdapter
from .google import GoogleAdapter

ADAPTERS: dict[str, Adapter] = {a.fmt: a for a in (AnthropicAdapter(), OpenAICompatAdapter(), OpenAIResponsesAdapter(),
                                                 OpenAIResponsesCompactAdapter(), GoogleAdapter())}
UPSTREAMS = list(dict.fromkeys(a.upstream_key for a in ADAPTERS.values()))   # [upstreams] keys
# the real provider address per [upstreams] key, as the shipped settings file names them (gw/app.py DEFAULT_CONFIG);
# used for settings files written before the google line was shipped (gw/config.py, 1.1 #22)
SHIPPED_UPSTREAMS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
                     "google": "https://generativelanguage.googleapis.com"}
LATE_UPSTREAMS = ("google",)     # keys the shipped settings file got later: older files lack them (1.1 #22)


def get(fmt: str) -> Adapter:
    return ADAPTERS[fmt]


def answer_length_required(fmt: str | None) -> bool:
    """Requests in this format always carry an answer length (Anthropic's max_tokens is required)."""
    a = ADAPTERS.get(fmt or "")
    return bool(a and a.answer_length_required)


def native_format_sets_length(model: str) -> bool:
    """The model's own provider speaks a format whose requests always carry an answer length: a Claude model
    reached in Anthropic's format can't send a request without max_tokens (an OpenAI-format gateway still can)."""
    from ..pricing import price_of
    from .catalog import CATALOG
    p = price_of(model)
    return p is not None and answer_length_required(CATALOG.get(p.provider, {}).get("fmt"))


def detect(headers, query: str = "") -> Adapter:
    """Which adapter a request without a fixed route belongs to (pass-through calls): by its headers, else by a
    credential in the query (Google's GET /v1beta/models?key=...)."""
    for a in ADAPTERS.values():
        if a.claims(headers):
            return a
    names = {k for k, _ in parse_qsl(query or "", keep_blank_values=True)}
    for a in ADAPTERS.values():
        if names & set(a.auth_query_names):
            return a
    return ADAPTERS["openai"]


def is_batch(path: str) -> bool:
    """A clean path that some format uses to submit a batch job (Google's :batchGenerateContent, ...)."""
    return any(a.is_batch(path) for a in ADAPTERS.values())


SIGNIN_REFUSED = {"google": ("Gorilla Warden doesn't pass Google-account sign-ins through (Gemini CLI's \"Sign in "
                             "with Google\"): Google's terms don't allow other tools to use that login. Use a Gemini "
                             "API key instead: in Gemini CLI run /auth and choose \"Use Gemini API Key\" (keys: "
                             "aistudio.google.com/app/apikey)."),
                  "chatgpt": ("Gorilla Warden doesn't pass ChatGPT sign-ins through (Codex CLI's \"Sign in with "
                              "ChatGPT\"). Use an OpenAI API key instead: 1. Get a key at platform.openai.com/api-keys. "
                              "2. Sign Codex CLI in with that key.\nAdvanced, in a terminal: `printenv OPENAI_API_KEY | "
                              "codex login --with-api-key`")}


def chatgpt_signin(headers) -> bool:
    """A ChatGPT account login (Codex CLI's "Sign in with ChatGPT") rather than an OpenAI API key: the
    ChatGPT-Account-ID header Codex sends with it, or a bearer that is a token from OpenAI's sign-in service (a JWT
    whose issuer is auth.openai.com or that carries OpenAI's auth claim). API keys (sk-...) are never JWTs. The
    token's signature isn't checked: this only recognises it, to refuse it (audit HAL-003)."""
    if any(k.lower() == "chatgpt-account-id" and str(v).strip() for k, v in headers.items()):
        return True
    return any(_chatgpt_jwt(a) for a in _auth_values(headers))


def _auth_values(headers) -> list[str]:
    """Every Authorization header's value: a request may carry several, and the one forwarded upstream isn't
    always the first (post-audit review, Nov 3: a second header slipped a login past a check of the first)."""
    return [str(v).strip() for k, v in headers.items() if k.lower() == "authorization"]


def _chatgpt_jwt(auth: str) -> bool:
    if not auth.lower().startswith("bearer "):
        return False
    parts = auth[7:].strip().split(".")
    if len(parts) != 3 or not parts[0].startswith("eyJ") or len(parts[1]) > 16384:
        return False
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(claims, dict):
        return False
    iss = claims.get("iss")
    return (isinstance(iss, str) and urlparse(iss).hostname == "auth.openai.com") or \
        "https://api.openai.com/auth" in claims


GOOGLE_ACCOUNT_PREFIX = "ya29."   # a Google OAuth access token (Gemini CLI's "Sign in with Google", gcloud)


def google_account_token(headers, query: str = "") -> bool:
    """A Google-account access token on a request, in any format: the bearer, or `access_token=` in the query
    (Google's APIs read both). Refused on every path (audit HAL-004, HAL-010): before, only Google-format requests
    without an API key were, so the same login on an OpenAI-format path, or next to an API key, was forwarded.
    Google Vertex (which takes these tokens for paid use) isn't supported yet; revisit when it is."""
    if any(a.lower().startswith("bearer ") and a[7:].strip().startswith(GOOGLE_ACCOUNT_PREFIX)
           for a in _auth_values(headers)):
        return True
    return any(k.lower() == "access_token" and v.strip().startswith(GOOGLE_ACCOUNT_PREFIX)
               for k, v in parse_qsl(query or "", keep_blank_values=True))


def refused_signin(path: str, fmt: str, headers, query: str = "") -> str | None:
    """A provider-account sign-in Gorilla Warden refuses in every build, as the message to send back, else None.
    Today Gemini CLI's "Sign in with Google" (initech, Oct 30: Google's terms don't let third-party tools use that
    login): the Code Assist service's paths (`/v1internal:...`, reached when CODE_ASSIST_ENDPOINT points here), a
    Google-account token on any path, or a Gemini API request carrying a bearer instead of an API key; and Codex
    CLI's "Sign in with ChatGPT" (chatgpt_signin; audit HAL-003). A Warden pass ("gw-...") in the bearer is an
    agent's own, not a login."""
    if "/v1internal" in path or google_account_token(headers, query):
        return SIGNIN_REFUSED["google"]
    if chatgpt_signin(headers):
        return SIGNIN_REFUSED["chatgpt"]
    if fmt != "google":
        return None
    auth = (headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer ") or auth[7:].strip().startswith("gw-"):
        return None
    # an API key next to the bearer: only where the proxy reads one (the header, or `key=` exactly as
    # auth_query_names spells it), and not empty. `?KEY=x` or an empty header would otherwise let the Google login
    # through as if a key came with it.
    if (any(k.lower() == "x-goog-api-key" and str(v).strip() for k, v in headers.items())
            or any(v.strip() for _, v in _query_credentials(query))):
        return None
    return SIGNIN_REFUSED["google"]


# Header facts shared across adapters (the engine uses these instead of naming provider headers itself)
AUTH_HEADERS = frozenset(h.lower() for a in ADAPTERS.values() for h in a.auth_header_names)
# x-should-retry: the official SDKs obey it before looking at the status; the rest describe a downloaded file
RETURN_HEADER_PREFIXES = ("x-request-id", "request-id", "retry-after", "x-should-retry", "content-disposition",
                          "etag", "last-modified", "x-fake-provider") + tuple(
    p for a in ADAPTERS.values() for p in a.return_header_prefixes)


# a path segment naming an API version: v1, v4, v1beta, v1alpha1 (not a name such as "v1model")
_VERSION = re.compile(r"v\d+(?:alpha|beta)?\d*", re.I)


def _names_version(base_path: str) -> bool:
    """Whether an address's path ends in its own API version: .../v4 (Z.ai's /api/paas/v4), a version followed by
    openai (Google Gemini's /v1beta/openai), or Vertex AI's .../endpoints/openapi. Only the end counts: a version
    earlier in the path belongs to something in front of the provider (Cloudflare's /client/v4/.../ai and AI
    Gateway's /v1/<account>/<gateway>/groq/openai still take /v1/...)."""
    seg = [x for x in base_path.lower().split("/") if x]
    return bool(seg) and (bool(_VERSION.fullmatch(seg[-1]))
                          or (len(seg) >= 2 and seg[-1] == "openai" and bool(_VERSION.fullmatch(seg[-2])))
                          or seg[-2:] == ["endpoints", "openapi"])


def upstream_url(base: str, path: str) -> str:
    """The provider's address for a request path. Agents call Gorilla Warden at /v1/..., and most providers'
    addresses are kept without their /v1 (registry._clean_base), so the path is added as is. An address whose path
    ends in its own API version (see _names_version) takes the path without its leading /v1. Before, those got
    .../v1/chat/completions added (a 404)."""
    base = base.rstrip("/")
    if (path == "/v1" or path.startswith(("/v1/", "/v1?"))) and _names_version(urlparse(base).path):
        path = path[3:]
    return base + path


def _query_credentials(query: str) -> list[tuple[str, str]]:
    names = {n for a in ADAPTERS.values() for n in a.auth_query_names}
    return [(k, v) for k, v in parse_qsl(query or "", keep_blank_values=True) if k in names] if names else []


def strip_query_credentials(query: str, everything: bool, prefix: str) -> str:
    """The query string without its credentials (Google's ?key=): all of them when a stored key replaces the
    agent's, else only Gorilla Warden tokens (`prefix`), which no provider must ever see. Unchanged when it has
    none, so other formats' query strings go on byte for byte."""
    creds = _query_credentials(query)
    if not any(everything or v.strip().startswith(prefix) for _, v in creds):
        return query
    names = {k for k, _ in creds}
    return urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
                      if k not in names or not (everything or v.strip().startswith(prefix))])


def client_credential(headers, prefer: str = "", query: str = "") -> str:
    """The credential an agent sent (an API key or Gorilla Warden token), in whichever auth header it used, or in
    a query parameter a format allows (`query`: the raw query string). With several, one starting with `prefer`
    wins (a Gorilla Warden token next to the agent's own key must be the one recognised, never forwarded to the
    provider)."""
    found = [c for c in (a.credential(headers) for a in ADAPTERS.values()) if c]
    found += [v.strip() for _, v in _query_credentials(query) if v.strip()]
    if prefer:
        for c in found:
            if c.startswith(prefer):
                return c
    return found[0] if found else ""


def raw_credential(headers, query: str = "") -> str:
    """The auth header value exactly as sent, else a query credential (hashed into the admission account key;
    never stored)."""
    for a in ADAPTERS.values():
        c = a.raw_credential(headers)
        if c:
            return c
    return next((v for _, v in _query_credentials(query) if v), "")


CACHE_HINT_KEYS = frozenset(k for a in ADAPTERS.values() for k in a.cache_hint_keys)
# values that are the agent's or a tool's own data (tool call arguments, JSON schemas, metadata): a key named like a
# cache hint inside them is data, so it is neither stripped nor counted
DATA_KEYS = frozenset(("input", "input_schema", "parameters", "arguments", "json_schema", "schema", "metadata"))


def strip_cache_hints(o, top: bool = True):
    """A request with every provider's cache hints removed: they don't change what is being asked, so loop
    detection and the response cache ignore them. The request body's own keys are never data (a Responses `input`
    is the conversation, not a tool call's arguments)."""
    if isinstance(o, dict):
        return {k: (v if k in DATA_KEYS and not top else strip_cache_hints(v, False))
                for k, v in o.items() if k not in CACHE_HINT_KEYS}
    if isinstance(o, list):
        return [strip_cache_hints(v, False) for v in o]
    return o


def count_cache_hints(o, top: bool = True) -> int:
    if isinstance(o, dict):
        return (sum(k in CACHE_HINT_KEYS for k in o)
                + sum(count_cache_hints(v, False) for k, v in o.items() if top or k not in DATA_KEYS))
    if isinstance(o, list):
        return sum(count_cache_hints(v, False) for v in o)
    return 0


def plan_usage_any(headers) -> dict:
    """Subscription plan-usage headers recognised by any adapter (the dashboard keeps nothing else)."""
    out = {}
    for a in ADAPTERS.values():
        out.update(a.plan_usage(headers))
    return out


def plan_windows_any(usage: dict) -> list[dict]:
    """Neutral subscription usage windows from kept plan-usage headers (whichever adapter knows them)."""
    for a in ADAPTERS.values():
        w = a.plan_windows(usage or {})
        if w:
            return w
    return []


def rate_windows_any(usage: dict) -> list[dict]:
    """Neutral API-key rate-limit windows from kept rate-limit headers (whichever adapter knows them)."""
    for a in ADAPTERS.values():
        w = a.rate_windows(usage or {})
        if w:
            return w
    return []


def neutral_limits(headers: dict) -> dict:
    """Normalise rate-limit headers from any provider (used for limits remembered before adapters existed)."""
    out = {}
    for a in ADAPTERS.values():
        out.update(a.limit_fields(headers))
    return out


__all__ = ["ADAPTERS", "UPSTREAMS", "SHIPPED_UPSTREAMS", "LATE_UPSTREAMS", "AUTH_HEADERS", "chatgpt_signin", "google_account_token", "RETURN_HEADER_PREFIXES", "client_credential", "raw_credential", "strip_query_credentials", "Adapter", "LIMIT_KEYS", "RESPONSE_MARKER", "detect", "get", "is_batch", "neutral_limits", "upstream_url"]
