# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Gorilla Warden proxy.

Agents point their base URL at the proxy:
    OpenAI:    http://127.0.0.1:8790/t/<tenant>/<team>/<agent>/v1
    Anthropic: http://127.0.0.1:8790/t/<tenant>/<team>/<agent>
The job id comes from the optional `X-GW-Job` header (tags can also be sent
as X-GW-Tenant / X-GW-Team / X-GW-Agent headers).

Auth headers are forwarded to the upstream and never logged or stored.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import zlib
from dataclasses import dataclass, field
from time import perf_counter

import aiohttp
from urllib.parse import unquote, urlparse
from aiohttp import web
from aiohttp.web_protocol import RequestPayloadError

from . import config as config_mod
from . import contentlog, features, formats, guard, httpserver, limits as limits_mod, providers, rules, tls, unitprices, updatecheck
from .names import quoted
from .formats import SSEParser, attachment_adjustment, looks_like_sse
from .pricing import _DATED, UNSET_ANSWER_TOKENS, WEB_SEARCH_USD, Usage, cost, max_answer_tokens, premium_mult, price_of, same_model, standin, tier_mult
from .events import AGENTS_KEPT, EventHub
from .registry import PROVIDERS, Registry, total_cfg, unknown_cfg
from .store import Store
from .providers import paths
from .vault import TOKEN_PREFIX, Vault, open_vault

# like the Anthropic and OpenAI SDKs' default 10-minute timeout; [server] provider_wait_s overrides it
UPSTREAM_READ_TIMEOUT = 600
UPSTREAM_CONNECT_TIMEOUT = 10
DOC_SEEN_KEPT = 256   # per agent: documents by reference whose billed size it has seen (audit F-015)

# Everything the agent sends is forwarded (clients like Claude Code rely on
# their own headers) except hop-by-hop headers, ones aiohttp sets itself, and
# Gorilla Warden's own. Nothing from the headers is ever logged.
DROP_HEADERS = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te",
                "trailer", "upgrade", "proxy-authorization", "proxy-connection", "accept-encoding",
                "content-encoding", "content-type", "x-test-clock", "x-fake-script"}
DASHBOARD_COOKIE = "gw_session"    # gw/ui.py SESSION_COOKIE
# content-encoding: aiohttp unpacks a gzip/deflate/zstd request body on read, so the body always goes on unpacked
RETURN_HEADER_PREFIXES = providers.RETURN_HEADER_PREFIXES

STORE = web.AppKey("store", Store)
REGISTRY = web.AppKey("registry", Registry)
ENGINE = web.AppKey("engine", object)


def _json_copy(o):
    """A copy of parsed JSON that shares nothing changeable with the original: new dicts and lists, the same
    strings and numbers (they can't change). The same result as parsing the body again, 20 times faster on S01's
    200 KB request (0.01 vs 0.22 ms)."""
    t = type(o)
    if t is dict:
        return {k: _json_copy(v) for k, v in o.items()}
    if t is list:
        return [_json_copy(v) for v in o]
    return o


def _deep_check(body) -> None:
    """Raises RecursionError if a body read only just within the JSON depth limit can't be written out again with
    room to spare: writing JSON takes more stack per level than reading it, so a body ~50 levels under the read
    limit was read, then failed as it was sent on (a Warden 500). Run only for bodies too deep for _json_copy."""
    w = body
    for _ in range(64):     # the sending path writes it from a few calls deeper than here
        w = [w]
    json.dumps(w)


def without_xai_live_search(body: dict, ctx: "Ctx") -> dict:
    """xAI retired Live Search and answers 410 to any request carrying its setting, `search_parameters`, whatever its
    mode; grok-cli 0.0.34 (Nov 2025, its latest) sends it on every request. Initech, Nov 12 (option A): Warden removes
    that one setting, only on API-key requests to an xAI connection, so grok-cli works; nothing else changes, and
    subscription traffic is never touched. Disclosed in README (Works with, Known limits). Drop this once grok-cli
    ships a release without it (PROGRESS, Nov 12)."""
    if ("search_parameters" not in body or ctx.conn_provider != "xai" or ctx.conn_kind != "api"
            or ctx.billing != "api"):
        return body
    if "xai_live_search_removed" not in ctx.rules:
        ctx.rules.append("xai_live_search_removed")
    return {k: v for k, v in body.items() if k != "search_parameters"}


@dataclass
class Ctx:
    fmt: str                        # the adapter's format family (gw/providers)
    tenant: str
    team: str
    agent: str
    job: str
    stream: bool
    orig_model: str
    now: float
    t0: float
    body: dict                      # request as sent upstream (rules may modify)
    orig: dict                      # request as received (never modified)
    view: dict | None = None        # orig as the rules read it (adapter.chat_view)
    watch: list | None = None       # switched off (watch only): what would have been stopped, in words (initech, Nov 13)
    loop_view: dict | None = None   # view with the provider-stored conversation it continues (loop stop only)
    chain: list | None = None       # compact conversation to keep with this answer (provider stores it)
    prior_tokens: int = 0           # the stored conversation it continues, as the provider counted it (estimates)
    rules: list = field(default_factory=list)
    wasted_usd: float = 0.0
    wasted: Usage = field(default_factory=Usage)   # tokens of a cheaper model's answer that wasn't used (billed too)
    input_scale: float = 1.0        # original/sent input size, for the baseline estimate
    strip_usage_chunk: bool = False
    client_include_usage: bool = False
    upstream_s: float = 0.0
    cache_key: str | None = None
    markers_added: bool = False     # we added caching the original request did not have
    billing: str = "api"
    headers: dict = field(default_factory=dict)  # extra response headers (warnings)
    cfg: object = None              # AgentCfg for this agent
    base_url: str | None = None     # upstream from the agent's connection (else config upstreams)
    auth: dict | None = None        # provider credential injected for API connections
    conn_kind: str | None = None
    conn_provider: str | None = None  # the connection's preset (registry catalog key)
    conn_name: str = "Default upstream"
    eid: int = 0                    # live event id (dashboard data flow)
    tool: str | None = None         # first tool the agent was asked to run in this response
    near: str | None = None         # a stopping limit this request is nearing (guard.NEAR): the caution light only
    gate: bool = False              # admission control applies (guardrails on, real model request)
    raw_len: int = 0
    account: str | None = None      # provider account (connection + credential), hashed
    ticket: int = 0                 # admission ticket, settled with the provider's real count
    rl_headers: dict | None = None  # provider's rate-limit headers on this response (limits, remaining)
    reservation: tuple | None = None  # (id, scopes) budget reserved while in flight
    renewer: object = None          # task renewing the reservation while the request runs
    same: str | None = None         # short hash of the body as received: the dashboard counts identical repeats
    acc: object = None              # stream accumulator, for the usage so far if the agent hangs up
    recorded: bool = False          # the log row for this request has been written
    fell_back: bool = False         # the requested model declined; another one answered (refusal fallback)
    est: tuple | None = None        # (usd, input tokens, output tokens) estimated before sending (_estimate)
    journal: int | None = None      # its provisional row in the store's in-flight journal (Store.begin)
    doc_refs: int = 0               # documents sent by file id or URL (estimated at a fixed size, formats.py)
    doc_keys: tuple = ()            # those references (file id or URL), each once
    doc_probe: tuple = ()           # the ones this request is sizing for its agent's requests held behind it


def _name(s: str) -> str:
    """A tenant, team or agent name from a header or the address: invisible format characters (zero-width,
    direction marks) are dropped rather than shown as "?", so "bot\u200b" is the agent "bot" (audit F-017),
    not a fresh name "bot?" with its own allowance. The rest as _text."""
    return _text("".join(c for c in s if unicodedata.category(c) != "Cf")) or "default"


def _text(s: str) -> str:
    """A header or body string as text the database can store: a byte that isn't UTF-8 (aiohttp keeps it as a
    lone surrogate), or a lone surrogate escape in JSON, becomes "?". Otherwise SQLite refuses the job id or
    model in the limit checks (500) and in the request log (row dropped, so the spend escapes every limit).
    Control, direction-override and invisible characters become "?" too: an agent named "coder\\u200b" showed as
    "coder" everywhere, "x\\u202e" turned the rest of its alerts around, and an escape sequence in a name
    rewrote the terminal that `gw.report` printed to."""
    if s.isprintable():
        return s
    s = s.strip()    # a tab or no-break space around a name first: matching folds it away (Config.canonical, _fold)
    return "".join(c if c.isprintable() else "?" for c in s)


# the longest Retry-After the official SDKs wait (the Anthropic SDKs and OpenAI's TypeScript SDK: 60 s); with a
# longer one they retry after their own short backoff instead
SDK_MAX_RETRY_AFTER = 60
# a job cap is final (the job's spend only grows): what an agent reads after "a job limit doesn't reset"
_JOB_STOP = " Don't retry: stop this job and ask a human."
# a refusal counting a request's longest possible answer: the setting that shortens it, on its own line (initech, Nov 18)
_SMALLER_ANSWER = "\nAdvanced: a smaller max_tokens reserves less."
# a loop stop is decided by the request itself: the same request is stopped again, however long it waits
LOOP_STOP_ADVICE = ("This stop doesn't reset on its own: sending the same request again gets the same answer, so "
                    "don't retry it. Change approach or ask a human.")


_LIMIT_KIND = re.compile(r"^(?:agent|tenant|machine)_(?:usd|tokens)_per_(?:hour|day)$|^job_(?:usd|tokens)$")


def _limit_kind(scope: str, sc: dict, usd: float, tok: int) -> str | None:
    """A reservation scope key and the unit it refused in, as the logged-usage check names that limit
    ("agent_usd_per_day", "machine_tokens_per_hour", "job_usd"); None for an unknown key."""
    who, _, _, rest = (str(scope).split(":", 3) + ["", "", ""])[:4]
    if not sc:
        return None
    usd_out = sc.get("cap_usd") is not None and (usd > (sc.get("usd") if sc.get("usd") is not None else 0) or
                                                 usd > sc["cap_usd"])
    tok_out = sc.get("cap_tokens") is not None and (tok > (sc.get("tokens") or 0) or tok > sc["cap_tokens"])
    unit = "usd" if usd_out or not tok_out and sc.get("cap_usd") is not None else "tokens"
    if who == "job":
        return f"job_{unit}"
    if who in ("agent", "tenant", "machine") and rest in ("hour", "day"):
        return f"{who}_{unit}_per_{rest}"
    return None


def _wait_words(seconds: int) -> str:
    """Retry-After in words for a block message: "about 2 minutes", "about 3 hours"."""
    if seconds < 90:
        return "1 second" if seconds <= 1 else f"{seconds} seconds"
    if seconds < 90 * 60:
        return f"about {round(seconds / 60)} minutes"
    return f"about {round(seconds / 3600)} hours"


class Refused(Exception):
    def __init__(self, status: int, etype: str, msg: str):
        self.status, self.etype, self.msg = status, etype, msg


class AgentGone(Exception):
    """Writing to the agent failed: it closed the connection. Not the provider's fault (aiohttp reports it as
    ClientConnectionResetError, which is also an aiohttp.ClientError, so it must be told apart from upstream errors)."""


# An agent that keeps its connection open but stops reading would block a write forever, and with it the
# upstream request (aiohttp pauses reading upstream, which also stops the read timeout). SDK clients read as
# answers arrive, so a write stuck this long means the agent is gone.
AGENT_WRITE_TIMEOUT = 120


async def _to_agent(write, request: web.Request | None = None):
    try:
        await asyncio.wait_for(write, AGENT_WRITE_TIMEOUT)
    except ConnectionError as e:
        raise AgentGone() from e
    except TimeoutError as e:
        if request is not None and request.transport:
            request.transport.abort()   # drop what's buffered; aiohttp's own end-of-response write can't block
        raise AgentGone(f"agent stopped reading for {AGENT_WRITE_TIMEOUT:g} s") from e



# The production server doesn't cancel a handler when its agent hangs up (aiohttp's handler_cancellation is off);
# a hang-up shows only when Warden next writes to the agent. While the provider is still working before its first
# byte (a long prompt, or Ollama holding back a tool call until it's complete), Warden would keep the provider's
# request running for nobody: on Oct 14 Ollama generated for 21 s after the crew harness had killed Hermes, while
# a direct connection would have stopped it at once. So once a request is sent upstream, the agent's connection
# is watched, as in the queue, and the handler cancelled if it closes: the upstream request is dropped (the provider
# stops) and handle() logs the hang-up, as under aiohttp's test server.
AGENT_WATCH_S = 1.0


async def _cancel_if_agent_leaves(request: web.Request, task: asyncio.Task) -> None:
    while True:
        await asyncio.sleep(AGENT_WATCH_S)
        tr = request.transport
        if tr is None or tr.is_closing():
            task.cancel()
            return


def _watch_agent(request: web.Request) -> asyncio.Future:
    """Cancel the running handler if the agent's connection closes; cancel what this returns when done."""
    return asyncio.ensure_future(_cancel_if_agent_leaves(request, asyncio.current_task()))

# A provider's error reason is logged (the dashboard shows it), shortened and with anything key-like masked:
# some providers echo part of a refused key ("Incorrect API key provided: sk-...abcd").
REASON_CHARS = 160
KEY_LIKE = re.compile(r"\b(?:sk|fake|gw|key|xai|AIza|pplx|gsk|hf|nvapi|r8|ghp|github_pat)[-_][\w\-*.]*"
                      r"|\b[0-9a-fA-F]{32,}\b"                       # hex keys (Azure, Together, ...)
                      r"|\b(?=[\w\-*]*[A-Z])(?=[\w\-*]*[a-z])[\w\-*]{20,}")
LABELLED = re.compile(r"(?i)(\bbearer\s+|(?:token|key|secret|password)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]{8,}")


def provider_reason(msg: str) -> str:
    """A provider's error message, safe to log: key-like strings masked, whitespace collapsed, shortened."""
    msg = KEY_LIKE.sub("[hidden]", LABELLED.sub(r"\1[hidden]", msg or ""))
    msg = " ".join(msg.split())
    return msg if len(msg) <= REASON_CHARS else msg[:REASON_CHARS - 1].rstrip() + "…"


# Pass-through calls whose answer has no generated tokens (embeddings, moderations, token counts): nothing is reserved
# for an answer
INPUT_ONLY = re.compile(r"(embed|moderation|count_?tokens|counttokens|input_tokens|/tokenize)", re.I)



def _dot_segments(path: str) -> bool:
    """A "." or ".." segment in the path, also once fully decoded: the server decodes the path once, and the
    outgoing URL's library decodes %2e again and resolves the result, so "%252e%252e" arrived as "%2e%2e", passed
    the checks, and reached the provider as ".." (post-audit review, Nov 3). A backslash counts as a separator."""
    for _ in range(4):
        if any(seg in (".", "..") for seg in re.split(r"[/\\]", path)):
            return True
        decoded = unquote(path)
        if decoded == path:
            return False
        path = decoded
    return True     # still encoded after four rounds: nothing real needs that


def answer_allowance(v: dict, model_max: int | None = None) -> int:
    """The most output tokens a request allows: its max_tokens (or max_completion_tokens; the chat views carry
    Responses' max_output_tokens and Gemini's maxOutputTokens under max_tokens) times n answers, or
    UNSET_ANSWER_TOKENS when it sets none. Reserved in full by a stop-mode budget (audit F-001): the
    learned average answer, capped at 1,000 tokens, let concurrent long answers pass a budget many times over.
    model_max: the model's own longest answer where known (gw/pricing.py max_answer_tokens): an unset max_tokens
    reserves that when it is smaller (initech, Nov 5, #5 fix 3); a max_tokens the request sets is never lowered."""
    unset = min(UNSET_ANSWER_TOKENS, model_max) if model_max and model_max > 0 else UNSET_ANSWER_TOKENS
    try:
        mt = v.get("max_tokens") or v.get("max_completion_tokens")
        # best_of (legacy completions): the provider bills every candidate it generates, not only the n returned
        n = max(1, min(max(int(v.get("n") or 1), int(v.get("best_of") or 1)), 128))
        mt = int(mt) if mt else 0
        # zero or negative is not a smaller answer: some servers read it as "no limit", and a negative hold would
        # cancel other requests' holds while it is in flight (post-audit review, Nov 3)
        return (mt if mt > 0 else unset) * n
    except (TypeError, ValueError, OverflowError):     # not a number: the provider answers 400; don't fail with a 500 first
        return UNSET_ANSWER_TOKENS

def stored_secrets(auth: dict | None) -> tuple[bytes, ...]:
    """The provider key(s) Gorilla Warden sent upstream for a request, as bytes (none shorter than 8)."""
    out = []
    for k, v in (auth or {}).items():
        if k.lower() in providers.AUTH_HEADERS and isinstance(v, str):
            secret = v[7:] if v[:7].lower() == "bearer " else v
            if len(secret) >= 8:
                out.append(secret.encode())
    return tuple(out)


def hide_stored_key(data: bytes, auth: dict | None) -> bytes:
    """A body with the provider key Gorilla Warden sent, hidden: a server that echoes the request's key
    ("invalid key sk-...") would otherwise show the stored key to the agent, which only ever has its gw- token.
    Applied to every answer, not only errors (audit F-004: a 200 JSON with an error and usage, an error event
    inside a 200 stream, and pass-through 200s passed an echoed key on)."""
    for secret in stored_secrets(auth):
        data = data.replace(secret, b"[hidden]")
    return data


class KeyHider:
    """hide_stored_key over a byte stream read in pieces: a piece's end that could be the start of a key is held
    back until the next piece, so a key split across two reads is hidden too. Only such an end is held (almost
    always nothing), so a streamed answer's last event in a read isn't kept waiting for the next one."""

    __slots__ = ("secrets", "buf")

    def __init__(self, auth: dict | None):
        self.secrets = stored_secrets(auth)
        self.buf = b""

    def _held(self, data: bytes) -> int:
        """The length of the longest end of `data` that is the start of a key (shorter than the key)."""
        best = 0
        for secret in self.secrets:
            for n in range(min(len(data), len(secret) - 1), best, -1):
                if data.endswith(secret[:n]):
                    best = n
                    break
        return best

    def feed(self, chunk: bytes) -> bytes:
        if not self.secrets:
            return chunk
        data = self.buf + chunk
        for secret in self.secrets:
            data = data.replace(secret, b"[hidden]")
        n = self._held(data)
        self.buf = data[len(data) - n:] if n else b""
        return data[:len(data) - n]

    def flush(self) -> bytes:
        out, self.buf = self.buf, b""
        return out


async def _hidden(chunks, hider: KeyHider):
    """The pieces of a pass-through answer with the stored key hidden (KeyHider), the held-back end last."""
    async for c in chunks:
        yield hider.feed(c)
    yield hider.flush()


async def _aiter(chunks):
    if hasattr(chunks, "__aiter__"):
        async for c in chunks:
            yield c
    else:
        for c in chunks:
            yield c


USAGE_COUNTS = ("input", "cache_read", "cache_write", "output", "cache_write_1h", "web_searches")
MAX_COUNT = 10 ** 12   # far beyond any real answer; a larger count (e.g. 1e300) couldn't be stored: the log row was lost


def whole_counts(u: Usage) -> Usage:
    """A provider's usage with every count a whole number of 0 or more. A compatible server's odd value (a string
    such as "50", a list, a negative input when it reports more cached tokens than input) would otherwise crash the
    pricing after the answer had been passed on: a 500 the agent's SDK retries (billed twice), or no log row for a
    stream. A number in a string is read; anything else is 0, which the length estimate then covers."""
    for f in USAGE_COUNTS:
        v = getattr(u, f)
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= MAX_COUNT:
            try:
                v = min(MAX_COUNT, max(0, int(float(v))))
            except (TypeError, ValueError, OverflowError):
                v = 0
            setattr(u, f, v)
    # the 1-hour writes are part of cache_write: a server sending the breakdown with the total missing or 0 had them
    # subtracted in pricing and left out of token totals and limits; the total is at least the part
    if u.cache_write_1h > u.cache_write:
        u.cache_write = u.cache_write_1h
    u.attempts = tuple((m, whole_counts(a)) for m, a in u.attempts)
    return u


CHARS_PER_TOKEN = 3.5   # pre-send estimate; /4 under-counted English prose by ~10% (docs/realistic-limits.md)
SUBSCRIPTIONS_OFF = ("Gorilla Warden isn't letting subscription sign-ins through right now (switched off). To turn "
                     "it on: 1. Open the dashboard: {ui} 2. Go to Settings, Subscriptions. 3. Switch on Subscription "
                     "pass-through. Or set the agent back to send straight to its provider.")
# a release build (API keys only, per policy): no subscription words (initech, Nov 12 evening)
# Initech, Nov 18: never tell a release build's user about a switch it doesn't have
SUBSCRIPTIONS_NOT_IN_BUILD = ("Function Awaiting Providers' Approval. Use an API key for now: in the Gorilla Warden "
                              "dashboard, add the agent with an API key.")
SUBSCRIPTION_CLIENT_ONLY = ("Gorilla Warden lets subscription sign-ins through only from supported programs, and this "
                            "program isn't one. Add it with an API key instead.\nAdvanced: the program said it is "
                            "{client}.")


def _replays(a, resp: dict, include_usage: bool = True) -> bool:
    """Can the answer be sent again as a stream? The cache key ignores `stream`; an odd answer the agent got as it
    came (an item that isn't an object, a text that isn't a string) would break the stream built from it (a 500)."""
    try:
        a.sse(resp, include_usage)
        return True
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return False


class Engine:
    def __init__(self, cfg: config_mod.Config, store: Store, registry: Registry | None = None):
        self.cfg = cfg
        self.store = store
        self.registry = registry
        self.hub = EventHub()
        self._limit_log: dict = {}   # (tenant, agent, limit) -> (time of its last log line, lines not written since)
        self.adm = None
        # learn and _active keep the agents seen last (AGENTS_KEPT): an agent named per session grew them for good
        self.learn: dict[str, dict] = {}      # agent -> what its requests really count/cost (for estimates)
        self.ref_ratio: dict[str, float] = {}   # agent -> billed/estimated input with documents by reference
        # stop-mode budgets, documents by reference (audit F-015): agent -> references whose billed size it has
        # seen (newest last), and (agent, reference) -> the first request sending it, still in flight
        self.doc_seen: dict[str, dict] = {}
        self.doc_probes: dict[tuple, asyncio.Future] = {}
        self.limits = limits_mod.UNLIMITED     # open core: unlimited (gw/limits.py); only NEW agents are ever checked
        self._active: dict = {}                # (tenant, agent) known active: not checked again (oldest first)
        # account -> when admission was last told its limits from a response here (and they were saved): again after
        # a day, so the saved limits of an account in use don't age out of account_limits (31 days) while it runs
        self._accounts_told: dict = {}
        self._content_log_err: str | None = None   # the content log's last write error (said once)
        self.session: aiohttp.ClientSession | None = None

    async def start(self, _app=None):
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, ssl=tls.client_context()),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=UPSTREAM_CONNECT_TIMEOUT, sock_read=self._provider_wait()),
            auto_decompress=True)
        self.relay_task = None
        # budget holds of finished requests whose rows the database couldn't take yet: rid -> (scopes, usd, tokens),
        # renewed by _renew_parked until the rows are written (Admission.park)
        self._parked: dict = {}
        self._park_task = None
        self._stopping = False
        self._releases: set = set()     # release calls under way: given a moment to go out at shutdown
        if self.cfg.admission:
            from .admission import Admission, AdmissionClient, LocalAdmission
            if os.environ.get("GW_ADMISSION"):   # supervisor setup: one admission process for all workers
                self.adm = AdmissionClient(os.environ["GW_ADMISSION"], os.environ.get("GW_RELAY_SECRET", ""),
                                           self.session, self.cfg.admission_max_wait_s,
                                           share=1 / max(1, int(os.environ.get("GW_WORKERS", "1"))))
                self.adm.start()        # tells the shared process this worker is there (admission.SILENT_S)
            else:
                self.adm = LocalAdmission(Admission(self.cfg.admission_max_wait_s))
            for account, h in self.store.load_limits():   # limits learned before a restart: no cold start
                await self.adm.note_limits(account, h)
        # the request log can't be written (a full disk, ...): the dashboard says so, from the writer thread
        loop = asyncio.get_running_loop()
        self.store.on_trouble = lambda trouble, held: loop.call_soon_threadsafe(
            self.hub.publish, {"type": "storage", "error": trouble, "held": held})
        if self.registry is not None:   # the daily check's signed price table, kept by the dashboard process
            self.prices_task = asyncio.create_task(self._apply_prices())
        if os.environ.get("GW_EVENT_RELAY"):   # worker in a multi-process setup: feed the dashboard process
            from .events import EventRelay
            relay = EventRelay(os.environ["GW_EVENT_RELAY"], os.environ.get("GW_RELAY_SECRET", ""), self.hub)
            self.hub.forward = relay.push
            self.relay_task = asyncio.create_task(relay.run(self.session))

    PRICES_EVERY_S = 60

    async def _apply_prices(self):
        """Prices from the daily check (gw/updatecheck.py): its signature is checked again here before use."""
        while True:
            try:
                n = updatecheck.apply_stored(self.registry)   # one small read; the registry is used on the loop
                if n and n != getattr(self, "_prices_n", 0):
                    print(f"using the signed price table from the daily check ({n} models)", flush=True)
                self._prices_n = n
            except Exception as e:   # a busy database: the table in use stays; tried again next minute
                print(f"price table not refreshed: {e}", flush=True)
            await asyncio.sleep(self.PRICES_EVERY_S)

    async def stop(self, _app=None):
        if getattr(self, "prices_task", None):
            self.prices_task.cancel()
        if getattr(self, "relay_task", None):
            self.relay_task.cancel()
        self._stopping = True
        if getattr(self, "_park_task", None):
            self._park_task.cancel()
        # the store first: rows it writes now release their budget holds, and those releases need the session. Closed
        # after it, a parked hold (actual cost) would outlive its written row in the shared process for up to
        # RESERVATION_TTL_S, and the other proxies would count that spend twice
        self.store.close()
        await asyncio.sleep(0)          # the writer's callbacks (call_soon_threadsafe) start their releases
        if getattr(self, "_releases", None):
            await asyncio.wait(set(self._releases), timeout=2.0)
        if hasattr(self.adm, "close"):
            self.adm.close()        # its background checks would take the closed session for an outage
        if self.session:
            await self.session.close()
        if self.registry is not None:
            self.registry.close()   # Windows keeps open database files locked after shutdown otherwise

    # ------------------------------------------------------------ helpers
    def _error(self, fmt: str, status: int, etype: str, msg: str, final: bool = False) -> web.Response:
        """final: the same request would be refused again, so the agent shouldn't retry it (the official SDKs
        and Claude Code obey x-should-retry before the status: Claude Code retries even a 401 or 400)."""
        body = providers.get(fmt).error_body(etype, msg)
        resp = web.json_response(body, status=status)
        if final:
            resp.headers["x-should-retry"] = "false"
        return resp

    def _provider_wait(self) -> float:
        """Seconds a provider may send nothing before Warden gives up on the request."""
        return self.cfg.provider_wait_s or UPSTREAM_READ_TIMEOUT

    def _unreachable(self, ctx: Ctx, e: Exception) -> str:
        """What went wrong with the upstream connection, in plain English, and where."""
        where = urlparse(self._base(ctx)).netloc.rpartition("@")[2] or "the provider"
        if isinstance(e, aiohttp.ConnectionTimeoutError):   # before TimeoutError: it's a subclass
            # it was told as "sent nothing for 10 minutes", after 10 seconds
            msg = (f"Gorilla Warden couldn't reach the provider at {where}: it didn't answer within "
                   f"{UPSTREAM_CONNECT_TIMEOUT:g} seconds. Check that the provider is running and that its server "
                   "address is right (dashboard, Add/Remove Provider). A firewall can also cause this.")
        elif isinstance(e, asyncio.TimeoutError):
            wait = self._provider_wait()
            took = f"{wait / 60:g} minutes" if wait >= 120 and wait % 60 == 0 else f"{wait:g} seconds"
            msg = (f"The provider at {where} sent nothing for {took}, "
                   "so Gorilla Warden stopped waiting. "
                   "Try again; if it keeps happening, the provider may be overloaded.")
        elif isinstance(e, aiohttp.ClientProxyConnectionError):   # before ClientConnectorError: it's a subclass
            msg = (f"Gorilla Warden couldn't reach the provider at {where} through your network's proxy server "
                   f"({e.host}:{e.port}). Ask whoever runs your network to check it.\nAdvanced: the setting is "
                   "[server] outbound_proxy in gorilla-warden.toml.")
        elif isinstance(e, aiohttp.ClientHttpProxyError):
            msg = (f"Your network's proxy server refused the connection to the provider at {where}"
                   + (" because it wants a sign-in, which Gorilla Warden can't give" if e.status == 407 else "")
                   + f". Ask whoever runs your network to allow this address.\nAdvanced: HTTP {e.status}; the "
                   "setting is [server] outbound_proxy in gorilla-warden.toml.")
        elif isinstance(e, aiohttp.ClientSSLError):     # before ClientConnectorError: it's a subclass
            msg = (f"The secure connection to the provider at {where} failed: this computer doesn't trust the "
                   "provider's certificate (a company network that inspects traffic can cause this), or the server "
                   "address should start with http: instead of https:. Check the server address on the dashboard "
                   "(Add/Remove Provider).\nAdvanced: TLS certificate check failed.")
        elif isinstance(e, aiohttp.ClientConnectorError):
            msg = (f"Gorilla Warden couldn't reach the provider at {where}. Check that the provider is running and "
                   "that its server address is right (dashboard, Add/Remove Provider). A firewall can also cause "
                   "this.")
        elif isinstance(e, (aiohttp.ServerDisconnectedError, aiohttp.ClientConnectionResetError,
                            aiohttp.ClientOSError, aiohttp.ClientPayloadError)):
            msg = f"The provider at {where} closed the connection before it finished answering. Try again."
        else:
            msg = (f"Gorilla Warden couldn't reach the provider at {where}. Try again; if it keeps happening, check "
                   f"its server address (dashboard, Add/Remove Provider).\nAdvanced: {type(e).__name__}.")
        return msg

    def _refused(self, fmt: str, e: Refused) -> web.Response:
        # under 500 it's final (unknown or revoked token, disabled agent, no or wrong connection): Claude Code
        # retries even a 401 ten times over about three minutes unless told not to
        return self._error(fmt, e.status, e.etype, e.msg, final=e.status < 500)

    def _ctx(self, request: web.Request, fmt: str, body: dict, orig: dict) -> Ctx:
        mi, h = request.match_info, request.headers
        now = time.time()
        if self.cfg.test_mode and h.get("X-Test-Clock"):
            now = float(h["X-Test-Clock"])
        ctx = Ctx(fmt=fmt,
                  tenant=_name(h.get("X-GW-Tenant") or mi.get("tenant") or "default"),
                  team=_name(h.get("X-GW-Team") or mi.get("team") or "default"),
                  agent=_name(h.get("X-GW-Agent") or mi.get("agent") or "default"),
                  job=_text(h.get("X-GW-Job") or "-"),
                  stream=bool(body.get("stream")), orig_model=_text(str(body.get("model"))),
                  now=now, t0=perf_counter(), body=body, orig=orig)
        self._identify(request, ctx)
        return ctx

    def _identify(self, request: web.Request, ctx: Ctx) -> None:
        """Work out which agent is calling, its limits, where its requests go and
        with which credential. Raises Refused for unknown/disabled agents."""
        h = request.headers
        cred = providers.client_credential(h, prefer=TOKEN_PREFIX, query=request.query_string)
        hit = None
        if cred.startswith(TOKEN_PREFIX):
            hit = self.registry.by_token(cred) if self.registry else None
            if not hit:
                raise Refused(401, "authentication_error", "Unknown or revoked Gorilla Warden agent token.")
        elif self.registry:
            hit = self.registry.by_name(ctx.tenant, ctx.agent)
        if not hit:
            ctx.tenant, ctx.agent = self.cfg.canonical(ctx.tenant, ctx.agent)
            ctx.cfg = self.cfg.agent(ctx.tenant, ctx.agent)
            # a name the config file doesn't list either (a child agent, a renamed copy): the dashboard's limits for
            # unknown agents, so a new name isn't a fresh, unlimited allowance (the initech's baseline test 4b)
            if self.registry and f"{ctx.tenant}/{ctx.agent}" not in self.cfg.agents:
                ctx.cfg = unknown_cfg(self.registry.unknown_agents(), ctx.cfg)
            return
        a, c = hit
        if not a.enabled:
            raise Refused(403, "permission_error", f"{guard.agent_label(a.tenant, a.name)} is disconnected in Gorilla Warden. To use it again: 1. Open the Gorilla Warden dashboard. 2. Go to Active AI Agents. 3. Click Reconnect on it.")
        ctx.tenant, ctx.team, ctx.agent, ctx.cfg = a.tenant, a.team, a.name, a.cfg(self.cfg.agent(a.tenant, a.name))
        if not c:
            if cred.startswith(TOKEN_PREFIX):
                raise Refused(400, "invalid_request_error", f"Agent {quoted(a.name)} has no connection set in Gorilla Warden.")
            return
        if PROVIDERS[c.provider]["fmt"] != providers.get(ctx.fmt).upstream_key:
            raise Refused(400, "invalid_request_error",
                          f"Agent {quoted(a.name)} is connected to {PROVIDERS[c.provider]['label']}, which does not accept "
                          f"{ctx.fmt} format requests.")
        if urlparse(c.base_url).hostname == "address-reset.invalid":      # gw/sysmove.py RESET_URL
            raise Refused(400, "invalid_request_error",      # a retry can't help: no 5xx
                          f"The server address of connection {quoted(c.name)} was cleared when Gorilla Warden was moved into "
                          "its own protected account, for safety (programs on this computer could have changed it). "
                          "To fix it: 1. Open the dashboard as an administrator. 2. Go to Add/Remove Provider. "
                          f"3. Enter the server address of {quoted(c.name)} again.")
        if not self.cfg.allow_nonlocal and urlparse(c.base_url).hostname not in config_mod.LOCAL_HOSTS:
            raise Refused(400, "invalid_request_error",
                          f"The connection {quoted(c.name)} of agent {quoted(a.name)} sends to {urlparse(c.base_url).hostname}, but this Gorilla "
                          "Warden is set to send only to providers on this computer, so nothing was sent. Ask whoever "
                          "set up Gorilla Warden to allow outside providers, or pick a provider on this computer.\n"
                          "Advanced: allow_nonlocal = false under [upstreams] in gorilla-warden.toml.")
        ctx.base_url, ctx.conn_kind, ctx.conn_name, ctx.conn_provider = c.base_url, c.kind, c.name, c.provider
        if cred.startswith(TOKEN_PREFIX):
            if c.kind != "api":
                raise Refused(400, "invalid_request_error",
                              f"Agent {quoted(a.name)} signs in with its own subscription, so it must not use a Gorilla Warden key. "
                              f"Use the lines on the connect page of agent {quoted(a.name)} in the dashboard (Active AI Agents).\n"
                              f"Advanced: address /a/{a.tenant}/{a.name}, no gw- token.")
            same, key = self.registry.secret_for(c.id, c.base_url)
            if not same:   # changed in the dashboard within the last second: never send a key to an old address
                raise Refused(503, "api_error", f"Connection {quoted(c.name)} was just changed in Gorilla Warden; "
                                                "retry in a second.")
            if key is None:          # keyless local server: send no credential at all
                ctx.auth = {}
            else:
                ctx.auth = providers.get(ctx.fmt).auth_headers(key)

    def _upstream_headers(self, request: web.Request, ctx: Ctx | None = None) -> dict:
        drop = DROP_HEADERS | (providers.AUTH_HEADERS if ctx and ctx.auth is not None else set())
        if ctx and ctx.fmt == "google":
            # Google's API keys go in x-goog-api-key or ?key=; a bearer next to one is a leftover login, never
            # forwarded (audit HAL-010: it went upstream with the agent's own key)
            drop = drop | {"authorization"}
        out = {k: v for k, v in request.headers.items()
               if k.lower() not in drop and not k.lower().startswith("x-gw-")}
        for k in [k for k in out if k.lower() == "cookie"]:
            # the dashboard's sign-in cookie: a browser sends it to every port of 127.0.0.1 (same-site requests from a
            # page on any local port); it must never reach a provider or whatever listens at a connection's address
            kept = "; ".join(c.strip() for c in out[k].split(";")
                             if c.strip() and c.split("=", 1)[0].strip() != DASHBOARD_COOKIE)
            if kept:
                out[k] = kept
            else:
                del out[k]
        if ctx and ctx.auth:
            out.update(ctx.auth)  # the stored provider key replaces the agent's gw- token
        out["Content-Type"] = "application/json"
        if self.cfg.test_mode:  # test-only headers for the fake provider
            for h in ("X-Test-Clock", "X-Fake-Script"):
                if h in request.headers:
                    out[h] = request.headers[h]
        return out

    def _cache_scope(self, request: web.Request, ctx: Ctx) -> str:
        """What besides the body decides the answer: where it goes, the format's answer-changing headers (beta flags, API version), and the credential
        (a hash): a wrong or revoked key never gets a cached answer made with a working one."""
        h = {k.lower(): v for k, v in self._upstream_headers(request, ctx).items()}
        cred = hashlib.sha256(json.dumps([h.get(k) for k in sorted(providers.AUTH_HEADERS)]).encode()).hexdigest()
        return json.dumps([self._url(request, ctx), cred,
                           [h.get(k) for k in providers.get(ctx.fmt).answer_header_names]])

    def _base(self, ctx: Ctx) -> str:
        return ctx.base_url or self.cfg.upstreams[providers.get(ctx.fmt).upstream_key]

    def _target(self, request: web.Request, ctx: Ctx, body: dict) -> tuple[str, dict]:
        """The provider URL and the body to send it, for a body the engine worked on."""
        body = without_xai_live_search(body, ctx)
        adapter = providers.get(ctx.fmt)
        qs = self._query(request, ctx)     # e.g. Claude Code's ?beta=true
        if "mode_off" not in ctx.rules:     # switched off: the agent's own (a Gemini stream in the form it asked for)
            qs = adapter.upstream_query(qs, body)
        path, body = adapter.to_upstream(body)
        return providers.upstream_url(self._base(ctx), path) + (f"?{qs}" if qs else ""), body

    @staticmethod
    def _query(request: web.Request, ctx: Ctx) -> str:
        """The agent's query string without a credential the provider mustn't get: a Gorilla Warden token, and in a
        format that takes its key in the query, the agent's own (a stored key replaces it, as in the headers)."""
        return providers.strip_query_credentials(
            request.query_string, ctx.auth is not None and bool(providers.get(ctx.fmt).auth_query_names), TOKEN_PREFIX)

    def _url(self, request: web.Request, ctx: Ctx) -> str:
        return self._target(request, ctx, ctx.body)[0]

    def _outgoing(self, request: web.Request, ctx: Ctx, body: dict) -> tuple[str, bytes]:
        url, body = self._target(request, ctx, body)
        return url, json.dumps(body).encode()

    @staticmethod
    def _return_headers(up: aiohttp.ClientResponse) -> dict:
        return {k: v for k, v in up.headers.items() if k.lower().startswith(RETURN_HEADER_PREFIXES)}

    def baseline(self, ctx: Ctx, model: str, u: Usage) -> float:
        """Estimated cost of the original request with no rules applied."""
        scale = ctx.input_scale
        fb = self._standin(ctx)

        def at(m: str, u: Usage) -> float:
            # the speed and service tier the agent asked for would have applied without Gorilla Warden too
            if ctx.markers_added:
                return cost(m, Usage(input=round(u.total_input * scale), output=u.output,
                                     web_searches=u.web_searches, fast=u.fast, service_tier=u.service_tier), fb)
            return cost(m, Usage(input=round(u.input * scale), cache_read=round(u.cache_read * scale),
                                 cache_write=round(u.cache_write * scale), output=u.output,
                                 cache_write_1h=round(u.cache_write_1h * scale), web_searches=u.web_searches,
                                 fast=u.fast, service_tier=u.service_tier), fb)
        if ctx.fell_back:   # the provider would have fallen back without Gorilla Warden too
            if not u.attempts:
                return at(model, u)
            extra = max(0, u.web_searches - sum(a.web_searches for _, a in u.attempts))   # as cost() counts them
            return sum(at(m, a) for m, a in u.attempts) + extra * WEB_SEARCH_USD
        return at(ctx.orig_model, u)

    LOOP_PROJECTION = 10  # a stopped loop is credited with this many more of the agent's recent requests

    def avoided(self, ctx: Ctx, kind: str) -> float:
        """Estimated spend avoided by refusing this request (always shown as 'est.').
        Loop stop: the agent's last request cost x LOOP_PROJECTION, capped by what is left of
        its job budget. Limit block: one request at the agent's last request cost."""
        last = self.hub.last_cost.get(f"{ctx.tenant}/{ctx.agent}", 0.0)
        if kind != "loop":
            return last
        est = last * self.LOOP_PROJECTION
        cap = getattr(ctx.cfg, "max_job_cost_usd", None)
        if cap and ctx.job != "-":
            # what is left of this agent's own job budget, as the job cap counts it (other agents may use the same id)
            est = min(est, max(0.0, cap - self.store.job_usage(ctx.tenant, ctx.agent, ctx.job)[1]))
        return est

    def record(self, ctx: Ctx, model: str, status: int, u: Usage, *, cache_hit=False,
               baseline_usd=None, error=None, t_end=None, unit_usd=None, unit_call=False):
        """unit_usd: the cost of a call priced per item, character or minute (gw/unitprices.py) instead of by
        tokens; it counts toward dollar limits as a chat row's cost does, and the row is priced."""
        ctx.recorded = True
        self._stop_renewing(ctx)
        if error is None and status == 200 and ctx.watch:
            # watch only: what an armed Warden would have done, in words (gw/guard.py event_words)
            error = "warned: " + "; ".join(dict.fromkeys(ctx.watch))
        elif error is None and status == 200 and ctx.headers.get("X-GW-Warning"):
            # a limit passed in warn mode: the reason kept with the request, so the dashboard's events and the
            # report can say in words what happened (#8), not only the limit's code
            error = "warned: " + ctx.headers["X-GW-Warning"]
        elif error is None and status == 200 and ctx.near and "near_limit" in ctx.rules:
            # past 80% of a limit set to stop (guard.NEAR), not yet at it: kept with the request like a warning, so
            # the dashboard's Warnings tile, events and fleet view can count and list it
            error = "nearing: " + ctx.near
        fb = self._standin(ctx)
        c = (cost(model, u, fb) if unit_usd is None else unit_usd) + ctx.wasted_usd
        w = ctx.wasted   # logged with the answer's tokens, as its cost is: token limits and reports count them
        tokens = u.total_input + u.output + w.total_input + w.output
        total_ms = ((t_end or perf_counter()) - ctx.t0) * 1000
        base = baseline_usd if baseline_usd is not None else unit_usd if unit_usd is not None else \
            self.baseline(ctx, model, u)
        # a call priced per item whose cost couldn't be worked out (speech answered as bare audio, with no token
        # counts) is unpriced, even if its model has a token row: counted as $0 it would slip past a dollar limit
        priced = 1 if unit_usd is not None else 0 if unit_call else \
            int(price_of(model) is not None and all(price_of(m) for m, _ in u.attempts))
        if not priced and fb is not None and model not in ("", "-"):
            # counted at the agent's stand-in price (initech, Nov 2): priced, and said so in the rules
            priced = 1
            if "standin_price" not in ctx.rules:
                ctx.rules.append("standin_price")
        if ctx.eid:
            if "loop_halt" in ctx.rules:
                outcome = "loop"
            elif any(r.startswith("blocked:") for r in ctx.rules):
                outcome = "blocked"
            elif status != 200:
                outcome = "error"
            else:
                outcome = ("watch" if any(r.startswith("watch_") for r in ctx.rules) else
                           "warn" if any(r.startswith("limit_warn:") for r in ctx.rules) else "ok")
            self.hub.publish({"type": "done", "id": ctx.eid, "agent": f"{ctx.tenant}/{ctx.agent}",
                              "connection": ctx.conn_name, "status": status, "outcome": outcome,
                              "tokens": tokens, "cost": c, "tool": ctx.tool,
                              "cache_hit": cache_hit, "saved_est": max(0.0, base - c),
                              "reason": (error or "").removeprefix("blocked: ").removeprefix("halted: ")
                                        .removeprefix("warned: "),
                              **({"near": ctx.near} if ctx.near and outcome == "ok" else {}),
                              **({"same": ctx.same} if ctx.same and outcome in ("ok", "warn", "watch") else {}),
                              **({"unpriced": model} if self._dollar_blind(ctx, model, status, priced) else {})})
        if self.adm and (ctx.ticket or ctx.reservation):
            counted = providers.get(ctx.fmt).counted_tokens(u)
            if ctx.ticket:
                asyncio.ensure_future(self.adm.settle(ctx.ticket, counted,
                                                          ctx.rl_headers, ctx.account))
        on_written = None
        if self.adm and ctx.reservation:
            # release the reservation only once the log row with the actual cost is committed; until then
            # it counts as in flight, so a budget check can never miss this request's spend
            # (held because the database can't take it: parked, still counted for the other proxies)
            loop, rid, scopes, tok = asyncio.get_running_loop(), ctx.reservation[0], ctx.reservation[1], tokens
            # held at what dollar caps count: a subscription's API-equivalent cost isn't billed (store.billed_usd)
            usd = 0.0 if ctx.billing == "subscription" else c
            on_written = lambda written_at: loop.call_soon_threadsafe(
                self._park if written_at is None else self._release, rid, scopes, usd, tok, ctx.now, written_at)
            # until then it holds the actual cost, not the estimate: the agent's next request may come before the row
            # is committed (Admission.finish)
            self.adm.finish(rid, scopes, usd, tok)
        if status == 200 and u.total_input and not any(r.startswith("passthrough:") for r in ctx.rules):
            # pass-through calls (embeddings) aren't chat turns
            self._learn(ctx, model, u)
            self._doc_sized(ctx, True)
        else:
            self._doc_sized(ctx, False)
        self.store.log({
            "ts": ctx.now, "tenant": ctx.tenant, "team": ctx.team, "agent": ctx.agent,
            "job": ctx.job, "fmt": ctx.fmt, "stream": int(ctx.stream),
            "orig_model": ctx.orig_model, "model": model, "status": status,
            "input": u.input + w.input, "cache_read": u.cache_read + w.cache_read,
            "cache_write": u.cache_write + w.cache_write, "output": u.output + w.output, "cost_usd": c,
            "baseline_usd": base,
            "wasted_usd": ctx.wasted_usd, "cache_hit": int(cache_hit),
            "rules": ",".join(ctx.rules), "total_ms": total_ms,
            "overhead_ms": total_ms - ctx.upstream_s * 1000,
            "priced": priced,
            "error": error, "billing": ctx.billing}, on_written, begun=ctx.journal)
        ctx.journal = None

    @staticmethod
    def _standin(ctx: Ctx):
        """The agent's stand-in price for models with no price, when it's set to use one (initech, Nov 2)."""
        c = ctx.cfg
        return standin(c.standin_usd_per_mtok) if c is not None and c.unpriced == "standin" else None

    @staticmethod
    def _local(ctx: Ctx) -> bool:
        """The agent's provider is a model server on this computer (its requests really cost nothing)."""
        return bool(ctx.base_url) and urlparse(ctx.base_url).hostname in config_mod.LOCAL_HOSTS

    @classmethod
    def _no_dollars(cls, ctx: Ctx) -> bool:
        """This request's dollars never count toward a dollar limit, so a model with no price isn't refused under
        one: a model server on this computer (it costs nothing), or a subscription-billed request (store.billed_usd
        leaves its API-equivalent cost out; initech, Nov 3: refusing a new model there protects no money and stops
        the agent)."""
        return cls._local(ctx) or ctx.billing == "subscription"

    @staticmethod
    def _dollar_blind(ctx: Ctx, model: str, status: int, priced: int) -> bool:
        """An answered API-billed request on a model with no price (it counts as $0) from an agent with a dollar
        limit, which therefore can't count it (initech, Oct 19, 4b: the caution light's "no price" alert). A model
        server on this computer is left out, as on the Agents tab: its requests really cost nothing."""
        if priced or status != 200 or ctx.billing != "api" or model in ("", "-") \
                or (ctx.base_url and urlparse(ctx.base_url).hostname in config_mod.LOCAL_HOSTS):
            return False
        c = ctx.cfg
        return c is not None and any(getattr(c, k, None) is not None
                                     for k in ("max_usd_per_hour", "max_usd_per_day", "max_job_cost_usd"))

    # ------------------------------------------------------------ request path
    async def _read(self, request: web.Request, fmt: str) -> bytes | web.Response:
        """The request body, or a 400 if it can't be unpacked (Content-Encoding: gzip on bytes that aren't gzip):
        aiohttp raises that as it reads, and uncaught it was a bare 500, which SDKs retry, and wasn't logged."""
        try:
            return await request.read()
        except RequestPayloadError as e:
            why = getattr(e.__cause__, "message", "") or "it ended early"
            r = self._bad_request(request, fmt, 400, f"request body can't be read: {why}")
        except web.HTTPRequestEntityTooLarge:
            # was aiohttp's own plain-text 413 (audit F-010): answered in the provider's shape, as Anthropic
            # does (413 request_too_large); file uploads (multipart) aren't read here and have no such cap
            r = self._bad_request(request, fmt, 413, "request body is larger than Gorilla Warden accepts "
                                  f"({request.client_max_size // (1024 * 1024)} MB)",
                                  providers.get(fmt).too_large_type)
        r.force_close()   # the rest of the body is still unread on this connection: not reused
        return r

    def _bad_request(self, request: web.Request, fmt: str, status: int, msg: str,
                     etype: str = "invalid_request_error") -> web.Response:
        """A request refused before it could be read (not JSON, too deep, malformed, too large), answered like the
        provider would. Logged with its cause when the agent is known (audit F-010: a broken agent sending
        garbage in a loop showed up nowhere); an unknown or revoked token's request isn't, as on every path."""
        plain = ("This request is larger than Gorilla Warden accepts, so it wasn't sent." if status == 413 else
                 "Gorilla Warden couldn't read this request from the program, so it wasn't sent. If it keeps "
                 "happening, the program may need an update.")
        r = self._error(fmt, status, etype, f"{plain}\nAdvanced: {msg}")
        try:
            ctx = self._ctx(request, fmt, {}, {})
        except Refused:
            return r
        ctx.orig_model = "-"
        ctx.rules.append("bad_request")
        self.record(ctx, "-", status, Usage(), error=f"bad request: {msg}")
        return r

    async def handle(self, request: web.Request, fmt: str) -> web.StreamResponse:
        raw = await self._read(request, fmt)
        if isinstance(raw, web.Response):
            return raw
        try:
            body = json.loads(raw)
            try:
                orig = _json_copy(body)
            except RecursionError:   # deeper than a copy can go here: parse it again, as before
                orig = json.loads(raw)
                _deep_check(body)    # and it must still be writable when sent on (else a 400 below, not a 500)
        except ValueError:
            return self._bad_request(request, fmt, 400, "request body is not valid JSON")
        except RecursionError:   # was a Warden 500 "internal error"
            return self._bad_request(request, fmt, 400, "request body is nested too deeply to read")
        bad = formats.malformed(body)
        if bad:   # answered like the provider would (400), not as a crash (500, which SDKs retry)
            return self._bad_request(request, fmt, 400, bad)
        adapter = providers.get(fmt)
        if adapter.routes:   # the model (and streaming) in the URL: copied into the body the engine reads
            path = clean_path(request.path)   # "/v1beta//models/..." from a base URL ending in "/"
            if not adapter.matches(path):
                # the route matched the address as sent, but its model part holds an encoded "/" (%2F): read as it
                # arrives, the model was None and ".../models/None:..." was sent; with "%2F..%2F" the provider would
                # resolve it to another model
                return self._bad_request(request, fmt, 400,
                                         "the model name in its address contains '/' (sent as %2F); send the "
                                         "model's name as it is")
            body, orig = adapter.from_request(path, body), adapter.from_request(path, orig)
        try:
            ctx = self._ctx(request, fmt, body, orig)
        except Refused as e:
            return self._refused(fmt, e)
        try:
            return await self._handle(request, ctx, raw)
        except asyncio.CancelledError:
            self._agent_gone(ctx)
            raise
        except Exception as e:
            # a bug: still log it, end it on the dashboard and settle admission, then let aiohttp answer 500
            if not ctx.recorded:
                self.record(ctx, str(ctx.body.get("model")), 500, Usage(), error=f"internal error: {type(e).__name__}")
            raise
        finally:
            self._stop_renewing(ctx)   # never keep renewing a hold for a request that's over
            self._doc_sized(ctx, False)   # never keep the agent's next requests held behind one that's over

    @staticmethod
    def _stop_renewing(ctx: Ctx) -> None:
        if ctx.renewer is not None:
            ctx.renewer.cancel()
            ctx.renewer = None

    def _release(self, rid, scopes, usd, tokens, now, written_at) -> None:
        self._parked.pop(rid, None)
        f = asyncio.ensure_future(self.adm.release(rid, scopes, usd, tokens, now, written_at))
        self._releases.add(f)
        f.add_done_callback(self._releases.discard)

    def _park(self, rid, scopes, usd, tokens, now, written_at) -> None:
        self._parked[rid] = (scopes, usd, tokens)
        asyncio.ensure_future(self.adm.park([(rid, scopes, usd, tokens)]))
        if not self._stopping and (self._park_task is None or self._park_task.done()):
            self._park_task = asyncio.ensure_future(self._renew_parked())

    async def _renew_parked(self) -> None:
        """Renew the parked holds, all in one go, while any are left: an outage can outlast RESERVATION_TTL_S."""
        from .admission import RESERVATION_RENEW_S
        while self._parked:
            await asyncio.sleep(RESERVATION_RENEW_S)
            try:
                await self.adm.park([(rid, *v) for rid, v in list(self._parked.items())])
            except Exception:   # admission unreachable: the client already falls back; try again next time
                pass

    async def _renew_reservation(self, ctx: Ctx, rid, scopes) -> None:
        """Keep a running request's budget hold alive: the admission process drops holds after
        RESERVATION_TTL_S (so a crashed proxy can't hold a budget forever), but one answer can stream for
        longer than that. Stops when the request is logged (its release follows) or the hold is gone."""
        from .admission import RESERVATION_RENEW_S
        while not ctx.recorded:
            await asyncio.sleep(RESERVATION_RENEW_S)
            if ctx.recorded:
                return
            try:
                if await self.adm.renew(rid, scopes) is False:   # the hold is gone (None: try again)
                    return
            except Exception:   # admission unreachable: the client already falls back; try again next time
                pass

    def _total(self):
        """The caps across every agent on this Warden: the config file's [machine] and the dashboard's total."""
        return total_cfg(self.registry.total_limits(), self.cfg.machine) if self.registry else self.cfg.machine

    def _guard(self, ctx: Ctx) -> web.Response | None:
        """The agent's limits and model policy for this request: a refusal if one blocks it, else None (warnings
        go into ctx.headers as X-GW-Warning)."""
        near = []
        found = guard.check(self.store, ctx.tenant, ctx.agent, ctx.job,
                            None if ctx.orig_model == "-" else ctx.orig_model, ctx.now,
                            ctx.cfg, self.cfg.tenant(ctx.tenant), self._total(), near=near, local=self._no_dollars(ctx))
        ctx.near = near[0] if near else None
        for d in found:
            if d.action == "block":
                # several limits can block at once: the agent may retry only when all of them allow it, so the
                # one that holds longest is the one named (an hour limit "freeing up in 24 hours" misleads)
                d = max((b for b in found if b.action == "block" and b.status == d.status),
                        key=lambda b: b.retry_after or 0)
                retry = d.retry_after or 0
                ctx.rules.append(f"blocked:{d.kind}")
                if _LIMIT_KIND.match(d.kind):
                    # this request's largest cost in the limit's unit, so the dashboard's Resume (initech, Nov 12) offers
                    # a raise the agent's next request fits in
                    try:
                        usd, total, out = self._estimate(ctx)
                        ctx.rules.append(f"need:{usd:.6f}" if "_usd" in d.kind else f"need:{int(total + out)}")
                    except Exception:      # an estimate must never fail a refusal
                        pass
                self._log_limit(ctx, d, stopped=True)
                self.record(ctx, ctx.orig_model, d.status, Usage(), baseline_usd=self.avoided(ctx, "block"),
                            error="blocked: " + d.reason)
                # the limit's own words, when it frees up and, for a block that waiting a minute won't clear, not
                # to retry: the header alone reaches only the SDK, and Claude Code hands the text to the model
                when = f" It frees up in {_wait_words(retry)}." if retry else ""
                if d.status == 429 and retry > SDK_MAX_RETRY_AFTER:
                    when += " Don't retry before then; if it can't wait, ask a human to raise the limit."
                elif d.status == 400:
                    when += _JOB_STOP
                resp = self._error(ctx.fmt, d.status, "gorilla_warden_limit",
                                   f"Gorilla Warden blocked this request: {d.reason}.{when}")
                if retry:
                    resp.headers["Retry-After"] = str(retry)
                if d.status != 429 or retry > SDK_MAX_RETRY_AFTER:
                    # the official SDKs retry a 429 at once (twice by default) when its Retry-After is
                    # past what they wait (60 s): an hour or day limit, or a job cap, won't clear in that time
                    resp.headers["x-should-retry"] = "false"
                return resp
            ctx.rules.append(f"limit_warn:{d.kind}")
            self._log_limit(ctx, d, stopped=False)
            prev = ctx.headers.get("X-GW-Warning")
            ctx.headers["X-GW-Warning"] = f"{prev}; {d.reason}" if prev else d.reason
        if ctx.near:
            ctx.rules.append("near_limit")
        return None

    def _watch(self, ctx: Ctx, adapter) -> None:
        """Watch only: the checks an armed Warden makes, flagged, none acted on. A limit that would have stopped the
        request is a "watch_stop:<kind>" (with "limit_warn:<kind>", so it counts and lists as a passed limit), a loop
        "watch_loop"; ctx.watch keeps their words for the request's row. Nothing reaches the agent (no header)."""
        ctx.watch = []
        try:
            found = guard.check(self.store, ctx.tenant, ctx.agent, ctx.job,
                                None if ctx.orig_model == "-" else ctx.orig_model, ctx.now, ctx.cfg,
                                self.cfg.tenant(ctx.tenant), self._total(), local=self._no_dollars(ctx))
            for d in found:
                kind = d.kind
                if d.action == "block":
                    ctx.rules += [f"watch_stop:{kind}", f"limit_warn:{kind}"]
                    ctx.watch.append(d.reason)
                else:
                    ctx.rules.append(f"limit_warn:{kind}")
                    ctx.watch.append(d.reason)
                self._log_limit(ctx, d, stopped=False)
            if not any(r.startswith("watch_stop:") for r in ctx.rules):
                # an armed Warden also stops a request before sending when it wouldn't fit in what's left of a limit
                # set to stop, counting its longest possible answer (_reserve_budget); watched from logged spend
                # (nothing is reserved while switched off)
                scopes = guard.remaining(self.store, ctx.tenant, ctx.agent, ctx.job, ctx.now, ctx.cfg,
                                         self.cfg.tenant(ctx.tenant), self._total())
                if scopes:
                    usd, total, out = self._estimate(ctx)
                    tok = int(total + out)
                    for key, sc in scopes.items():
                        if (sc.get("tokens") is not None and tok > sc["tokens"]) or \
                                (sc.get("usd") is not None and usd > sc["usd"]):
                            kind = "request_over_limit" if guard.too_big(sc, usd, tok) else "budget"
                            ctx.rules += [f"watch_stop:{kind}", f"limit_warn:{kind}"]
                            ctx.watch.append(guard.describe_budget(key, sc, usd, tok)
                                             + f", counting the longest answer it allows ({out:,} tokens)")
                            self._log_limit(ctx, guard.Decision("block", kind, ctx.watch[-1]), stopped=False)
                            break
            if self.cfg.loop_detect:
                ac = ctx.cfg
                released = self.registry.loop_releases(ctx.tenant, ctx.agent, ctx.now) if self.registry else ()
                hit = rules.loop_check(ctx.loop_view or ctx.view, adapter.rules_fmt,
                                       ac.loop_threshold or self.cfg.loop_threshold, released)
                if hit:
                    ctx.rules += ["watch_loop", "limit_warn:loop"]
                    ctx.watch.append(hit.reason)
        except Exception as e:      # a check must never fail a request Warden only watches
            print(f"watch-only check skipped: {e!r}", file=sys.stderr, flush=True)

    LIMIT_LOG_EVERY = 3600

    def _log_limit(self, ctx: Ctx, d, stopped: bool) -> None:
        """One line in Warden's own log for a limit that stopped a request or was passed in warn mode (#8): the
        first time, then at most once an hour per agent and limit (per proxy process), with how many weren't
        written in between, so an agent retrying a blocked request can't fill the log."""
        now, key = time.time(), (ctx.tenant, ctx.agent, d.kind)
        last, skipped = self._limit_log.get(key, (None, 0))
        if last is not None and 0 <= now - last < self.LIMIT_LOG_EVERY:
            self._limit_log[key] = (last, skipped + 1)
            return
        if len(self._limit_log) > 10_000:     # many agent names: forget the ones not seen for an hour
            self._limit_log = {k: v for k, v in self._limit_log.items() if 0 <= now - v[0] < self.LIMIT_LOG_EVERY}
            if len(self._limit_log) > 10_000:     # that many within the hour: start over (some lines twice)
                self._limit_log = {}
        self._limit_log[key] = (now, 0)
        more = f" ({skipped} more like this in the last hour not written)" if skipped else ""
        what = "stopped the request" if stopped else "warned, the agent kept going"
        print(f"Limit: {d.reason}; {what}{more}", file=sys.stderr, flush=True)

    def _agent_gone(self, ctx: Ctx, why: str = "") -> None:
        """The agent closed the connection (e.g. the user pressed Esc mid-answer): log what the provider has used
        so far, settle admission and release the budget reservation. A stream already under way was a 200 for the
        agent, so its usage counts like any other answer's; before that, nothing was used (499, nginx's "client
        closed request"). Reached two ways: the handler is cancelled (aiohttp's handler_cancellation, as in its
        test server), or, as the production server runs it, writing to the agent fails (AgentGone)."""
        if ctx.recorded:
            return
        u = self._stream_usage(ctx) if ctx.acc is not None else Usage()
        self.record(ctx, self._stream_model(ctx), 200 if ctx.acc is not None else 499, u,
                    error=why or "agent closed the connection")

    def _stream_usage(self, ctx: Ctx, full: dict | None = None) -> Usage:
        """What a stream has used so far (or what a whole answer `full` used): the provider's own figures if it
        sent any, else an estimate from the request's and the answer's length (rule usage_estimated). OpenAI
        format sends usage only at the end, and some compatible servers never do, streamed or not; a stream that
        broke off may have reported only its input."""
        u = Usage()
        try:
            full = full if full is not None else ctx.acc.result()
            u = whole_counts(providers.get(ctx.fmt).usage(full, str(ctx.body.get("model"))))
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            full = full if isinstance(full, dict) else {}
        sent = full.get("choices") or full.get("content") or full.get("output") or ""
        est_out = int(len(json.dumps(sent)) / CHARS_PER_TOKEN) if sent else 0
        if not u.total_input:
            u = Usage(input=int(self._est_input(ctx)),
                      output=u.output or est_out,   # reported output stands
                      service_tier=u.service_tier, web_searches=u.web_searches)
            ctx.rules.append("usage_estimated")
        elif providers.get(ctx.fmt).output_counted_at_end and est_out > u.output \
                and not providers.get(ctx.fmt).finished(full) \
                and (est_out := self._est_generated(full)) > u.output:
            # cut off before the final count (Anthropic's message_start reports the input but 1 output token):
            # what was streamed so far was generated and is billed. Not for formats whose usage comes only at the
            # end with the real figures (a Responses answer's reasoning isn't seen as text)
            u.output = est_out
            ctx.rules.append("usage_estimated")
        return u

    @staticmethod
    def _est_generated(full: dict) -> int:
        """Output tokens estimated from an Anthropic answer cut off mid-stream. A server tool's result (web search
        pages, code run output) is the provider's input to the model, not text it generated: 10 search results
        are ~40 KB of encrypted_content, which counted as ~10,000 output tokens."""
        blocks = full.get("content")
        if not isinstance(blocks, list):
            return 0
        made = [b for b in blocks if not (isinstance(b, dict) and str(b.get("type", "")).endswith("_tool_result"))]
        return int(len(json.dumps(made)) / CHARS_PER_TOKEN) if made else 0

    @staticmethod
    def _est_input(ctx: Ctx) -> float:
        """Input tokens before sending: the request's length, plus the conversation the provider keeps for it."""
        return ctx.raw_len / CHARS_PER_TOKEN / max(ctx.input_scale, 1e-9) + ctx.prior_tokens

    def _served(self, ctx: Ctx, resp: dict, sent: str) -> str:
        """The model to price an answer to a request for `sent` by: the one that produced it (an Anthropic
        refusal fallback answers from another model inside the same call). Policy checks keep the requested one."""
        m = providers.get(ctx.fmt).served_model(resp, sent)
        if price_of(m) is None and price_of(sent) is not None:
            # a version the table doesn't know (Gemini's "modelVersion"), of a model it does: priced as asked for,
            # never as $0 (audit F-003)
            return sent
        if not same_model(m, sent) and sent == ctx.orig_model:   # a routed request's baseline stays at the original
            ctx.fell_back = True
        return m

    def _stream_model(self, ctx: Ctx) -> str:
        """The served model of a stream so far (message_start names it)."""
        sent = str(ctx.body.get("model"))
        resp = getattr(ctx.acc, "resp", None)
        return self._served(ctx, resp, sent) if isinstance(resp, dict) else sent

    @staticmethod
    def _carries_tool_results(ctx: Ctx, adapter) -> bool:
        """The request ends with tool results: the agent is working through its tools (the data flow's "using tools").
        Read from the shape only, never the content; an odd shape counts as no."""
        try:
            return formats.last_turn_kind(ctx.view if ctx.view is not None else ctx.body, adapter.rules_fmt) != "user"
        except Exception:
            return False

    async def _handle(self, request: web.Request, ctx: Ctx, raw: bytes) -> web.StreamResponse:
        fmt, body, orig = ctx.fmt, ctx.body, ctx.orig
        adapter = providers.get(fmt)
        ctx.view = adapter.chat_view(orig)
        if self.cfg.loop_detect:
            self._follow_chain(ctx, adapter)
        if self.cfg.debug_dump_dir:     # the opt-in content log (gw/contentlog.py); off by default
            try:
                contentlog.write(self.cfg.debug_dump_dir, ctx.job, raw)
                self._content_log_err = None
            except OSError as e:        # a full disk or read-only folder: the request goes on, unlogged (was a 500)
                if str(e) != self._content_log_err:
                    print(f"content log not written: {e}", flush=True)
                self._content_log_err = str(e)
        ctx.client_include_usage = bool((orig.get("stream_options") or {}).get("include_usage"))
        cfg, ac = self.cfg, ctx.cfg
        refused = self._check_new_agent(ctx)
        if refused is not None:
            return refused
        ctx.billing = ctx.conn_kind or self._billing(request, ac, ctx.fmt)
        refused = self._subscription_gate(request, ctx)
        if refused:
            return refused
        if ctx.conn_name == "Default upstream" and ctx.billing == "subscription":
            ctx.conn_name = "Subscription login"
        ctx.eid = self.hub.next_id()
        # the same body again (beta UI list item 7): the dashboard warns when an agent repeats one it got an answer to.
        # Length + crc32: ~0.2 ms per MB (blake2b ~1 ms); only an agent's own last minute is compared
        ctx.same = f"{len(raw):x}-{zlib.crc32(raw):08x}"
        self.hub.publish({"type": "start", "id": ctx.eid, "agent": f"{ctx.tenant}/{ctx.agent}",
                          "connection": ctx.conn_name, "kind": ctx.billing, "model": ctx.orig_model,
                          "tools": self._carries_tool_results(ctx, adapter)})
        if self.registry and self.registry.mode() == "off":
            # switched off (watch only): passed through unchanged, never refused, queued, trimmed or answered from the
            # cache, but every limit and the loop stop are still checked and flagged (initech, Nov 13: "it should flag
            # but take no action"); the agent's request and answer are as without Warden
            ctx.rules.append("mode_off")
            self._watch(ctx, adapter)
            return await self.forward(request, ctx)
        why = adapter.query_refusal(request.query_string, orig)
        if why:     # e.g. a Gemini stream without alt=sse: the answer would come back in a form it can't read
            ctx.rules.append("blocked:stream_form")
            self.record(ctx, ctx.orig_model, 400, Usage(), error="blocked: " + why)
            return self._error(fmt, 400, "invalid_request_error", why, final=True)
        if orig.get("background") is True:
            # OpenAI Responses background mode: answered "queued", the usage comes later on a polled
            # GET /v1/responses/{id}, which Gorilla Warden can't tie back to this request, so it isn't metered.
            # Refused where that matters (blocking limits or a model list), like batch jobs; logged otherwise
            if ac.on_limit == "block" or ac.allowed_models is not None:
                ctx.rules.append("blocked:background")
                self.record(ctx, ctx.orig_model, 403, Usage(), error="blocked: background responses can't be metered")
                return self._error(fmt, 403, "permission_error",
                                   "Gorilla Warden blocked this background request: its answer arrives later, so "
                                   "Gorilla Warden can't check it against this agent's limits or list of allowed "
                                   "models, or count what it costs. Send it as a normal request (not in background "
                                   "mode), or use an agent with no stopping limits and no model list.", final=True)
            ctx.rules.append("background_unmetered")
        ctx.gate = True
        # the pre-send estimates' length: attached images and documents counted as billed, not as their bytes
        try:
            refs: list = []
            ctx.raw_len = max(0, len(raw) + attachment_adjustment(orig, CHARS_PER_TOKEN, refs))
            ctx.doc_refs = len(refs)
            ctx.doc_keys = tuple(dict.fromkeys(refs))
        except Exception:       # an estimate must never fail a request: fall back to the raw length
            ctx.raw_len = len(raw)

        blocked = self._guard(ctx)
        if blocked is not None:
            return blocked

        if cfg.loop_detect:
            # what a person released of this agent's loop stops (initech, Nov 12, Release): that run is stopped again
            # only after `threshold` more repeats; every other loop as usual
            released = self.registry.loop_releases(ctx.tenant, ctx.agent, ctx.now) if self.registry else ()
            view, threshold = ctx.loop_view or ctx.view, ac.loop_threshold or cfg.loop_threshold
            hit = rules.loop_check(view, adapter.rules_fmt, threshold, released)
            why = hit.reason if hit else None
            if why:
                ctx.rules.append("loop_halt")
                # what a Release remembers: each loop this request is in (digests and counts, no content)
                ctx.rules += [h.entry() for h in (rules.loop_check(view, adapter.rules_fmt, threshold, released,
                                                                   every=True) or [hit])[:4]]
                self.record(ctx, ctx.orig_model, 400, Usage(), baseline_usd=self.avoided(ctx, "loop"),
                            error="halted: " + why)
                return self._error(fmt, 400, "gorilla_warden_loop_detected",
                                   f"Gorilla Warden stopped this job because {why}. "
                                   f"{LOOP_STOP_ADVICE}", final=True)

        # subscription traffic passes through unchanged (initech, Oct 7): monitored, loop-stopped and limited only
        # a subscription login forwarded as sent counts too, whatever the agent's billing label (as in the gate)
        modify = ctx.billing != "subscription" and not (
            ctx.auth is None and providers.get(ctx.fmt).is_subscription(request.headers))
        if not modify:
            ctx.rules.append("unmodified:subscription")

        if modify and cfg.exact_cache and ac.savings and adapter.savings and rules.cache_eligible(orig, ac.exact_cache):
            scope = self._cache_scope(request, ctx)
            if cfg.routing and adapter.savings and ac.routing != "off":
                # a routed answer comes from a cheaper model: only agents with the same routing get it from the cache
                m = str(orig.get("model"))
                scope += json.dumps(["routing", ac.routing, self._route_for(ac, m)])
            if ac.answer_cap:
                # the cap is added to the request below, after this key is made: an answer cut off at one agent's
                # cap is never served to an agent without it (a request with its own max_tokens is kept apart too,
                # a little less sharing, never a wrong answer)
                scope += json.dumps(["answer_cap", ac.answer_cap])
            ctx.cache_key = rules.cache_key(orig, fmt, scope)
            hit = self.store.cache_get(ctx.tenant, ctx.cache_key, ctx.now, self.cfg.exact_cache_ttl_s)
            resp = json.loads(hit[0]) if hit else None
            if hit and (not ctx.stream or _replays(adapter, resp, ctx.client_include_usage)):   # kept by an older version: may not replay
                ctx.rules.append("cache_hit")
                self.record(ctx, str(resp.get("model")), 200, Usage(), cache_hit=True, baseline_usd=hit[1])
                return await self._send_full(request, ctx, resp, {"X-GW-Cache": "hit"})

        if modify and cfg.trim and ac.savings and adapter.savings:
            removed = rules.trim(body, fmt)
            if removed:
                ctx.rules.append(f"trim:{removed}")
                ctx.input_scale = len(raw) / max(1, len(raw) - removed)

        if modify and cfg.cache_markers and ac.savings:
            added = providers.get(fmt).add_cache_markers(
                body, lambda k: self.store.seen_recently(ctx.tenant, k, ctx.now, 300.0))
            if added:
                ctx.rules.append("markers:" + "+".join(added))
                ctx.markers_added = not providers.get(fmt).client_caches(orig)

        if modify and ac.answer_cap and adapter.set_answer_limit(body, ac.answer_cap):
            # the agent's answer cap (initech, Nov 5): sent as the request's answer length, so the reservation below is
            # what the provider can bill, not 32,768
            ctx.rules.append(f"answer_cap:{ac.answer_cap}")
            ctx.view = {**(ctx.view or {}), "max_tokens": ac.answer_cap}

        refused = await self._reserve_budget(ctx, ac, request=request)
        if refused is not None:
            return refused

        if modify and cfg.routing and adapter.savings:
            model = str(body.get("model"))
            target = rules.route_target(body, fmt, ac.routing, self._route_for(ac, model))
            # never to a model the agent's list doesn't allow, nor to one its stop-mode dollar limit couldn't count
            if target and guard.model_allowed(ac, target) and not guard.unpriced_refused(
                    target, ac, self.cfg.tenant(ctx.tenant), self._total(), self._no_dollars(ctx)):
                routed = await self._try_route(request, ctx, target, ac.routing)
                if routed is not None:
                    return routed
        return await self.forward(request, ctx)

    def _route_for(self, ac, model: str) -> str | None:
        """The cheaper model for `model`: the agent's map, then the [rules] one; a dated snapshot of a mapped model
        ("gpt-5-2025-08-07") routes as its model, as pricing and model lists count it."""
        for m in dict.fromkeys((model, _DATED.sub("", model))):
            t = ac.route_map.get(m) or self.cfg.route_map.get(m)
            if t:
                return t
        return None

    def _check_new_agent(self, ctx: Ctx):
        """The single place scale limits apply (gw/limits.py). An agent active in the last 30 days, or already
        let through by this process, is never checked, so no limit can cut off a running agent."""
        key = (ctx.tenant, ctx.agent)
        if key in self._active:
            self._active[key] = self._active.pop(key)     # seen last: kept
            return None
        now = ctx.now              # the request's clock (wall clock outside tests), as the log records it
        if self.store.is_active(ctx.tenant, ctx.agent, now):
            self._keep_active(key)
            return None
        agents, teams = self.store.active_counts(now)
        d = limits_mod.check_new_agent(self.limits, agents, teams, not self.store.team_active(ctx.tenant, ctx.team, now))
        if d.ok:
            self._keep_active(key)
            return None
        ctx.rules.append("blocked:new_agent")
        self.record(ctx, ctx.orig_model, 403, Usage(), baseline_usd=0.0, error="blocked: " + d.reason)
        # final: the count only drops when a person removes an agent, not while this one waits (reviewer, Oct 15)
        return self._error(ctx.fmt, 403, "permission_error", f"Gorilla Warden can't add agent {quoted(ctx.agent)}: {d.reason}",
                           final=True)

    def _keep_active(self, key: tuple) -> None:
        self._active[key] = True
        while len(self._active) > AGENTS_KEPT:     # one dropped is looked up in agents_seen again: still active
            del self._active[next(iter(self._active))]

    def _subscription_refusal(self, request: web.Request, fmt: str) -> web.Response | None:
        """Subscription logins: only when switched on, and only for supported clients (the initech: Claude Code only)."""
        if not features.SUBSCRIPTIONS:
            return self._error(fmt, 403, "permission_error", SUBSCRIPTIONS_NOT_IN_BUILD, final=True)
        if not self.subscriptions_on():
            ui = f"http://127.0.0.1:{self.cfg.ui_port}/#connections"
            return self._error(fmt, 403, "permission_error", SUBSCRIPTIONS_OFF.format(ui=ui), final=True)
        if providers.get(fmt).subscription_client(request.headers) is None:
            client = (request.headers.get("User-Agent") or "no User-Agent")[:60]
            return self._error(fmt, 403, "permission_error", SUBSCRIPTION_CLIENT_ONLY.format(client=client), final=True)
        return None

    def subscriptions_on(self) -> bool:
        """Subscription pass-through, switched live from the dashboard (else the config file's setting)."""
        if not features.SUBSCRIPTIONS:
            return False
        return self.registry.subscriptions(self.cfg.allow_subscriptions) if self.registry else self.cfg.allow_subscriptions

    def _subscription_gate(self, request: web.Request, ctx: Ctx) -> web.Response | None:
        """Checked on every request: billed as a subscription, or carrying a subscription login that would be
        forwarded (no stored key replaces it). An agent or connection labelled "api" doesn't make a
        subscription login an API key. A refusal is logged with its reason, so the dashboard can show it."""
        signin = providers.refused_signin(request.path, ctx.fmt, request.headers, request.query_string)
        if signin:      # a provider-account sign-in refused in every build (gw/providers: refused_signin)
            ctx.billing = "subscription"
            ctx.rules.append("blocked:account_signin")
            self.record(ctx, ctx.orig_model or "-", 403, Usage(), baseline_usd=0.0,
                        error="account sign-in refused: use an API key")
            return self._error(ctx.fmt, 403, "permission_error", signin, final=True)
        if ctx.billing == "subscription" or (ctx.auth is None and providers.get(ctx.fmt).is_subscription(request.headers)):
            refused = self._subscription_refusal(request, ctx.fmt)
            if refused is not None:
                off = not self.subscriptions_on()
                ctx.billing = "subscription"
                ctx.rules.append("blocked:subscriptions_off" if off else "blocked:subscription_client")
                self.record(ctx, ctx.orig_model or "-", 403, Usage(), baseline_usd=0.0,
                            error="refused: this version works with API keys only" if not features.SUBSCRIPTIONS
                            else "subscription traffic refused: " +
                                  ("pass-through is off" if off else "this client isn't supported"))
            return refused
        return None

    @staticmethod
    def _billing(request: web.Request, ac, fmt: str) -> str:
        if ac.billing in ("api", "subscription"):
            return ac.billing
        return "subscription" if providers.get(fmt).is_subscription(request.headers) else "api"

    BATCH_PATHS = ("/v1/messages/batches", "/v1/batches")

    async def passthrough(self, request: web.Request) -> web.StreamResponse:
        """Forward any other API call (token counting, model lists, ...) unchanged."""
        mi, h = request.match_info, request.headers
        fmt = providers.detect(h, request.query_string).fmt
        path = "/" + mi.get("tail", "")
        # a file upload (multipart) is streamed through, not read: the 64 MB request cap is for chat bodies, and
        # the Files APIs take files of hundreds of MB. It names no model, so nothing below needs its bytes
        upload = request.method in ("POST", "PUT") and h.get("Content-Type", "").lower().startswith("multipart/")
        body = b"" if upload else await self._read(request, fmt)
        if isinstance(body, web.Response):
            return body
        try:
            ctx = self._ctx(request, fmt, {}, {})
        except Refused as e:
            return self._refused(fmt, e)
        ctx.orig_model = "-"
        if h.get("Upgrade", "").lower() == "websocket":
            # not relayed (it would reach the provider as a plain HTTP request, and some answers to that, e.g. a
            # 400, make Codex CLI give up). 426 is what makes Codex CLI 0.160 switch to HTTPS at once; with a 404,
            # 405 or 501 it retries for ~7 s first (measured against a local stub, 2026-10-05)
            ctx.rules.append("websocket_refused:" + path)
            self.record(ctx, "-", 426, Usage(), error="WebSocket not relayed; the agent can use HTTPS")
            return self._error(fmt, 426, "invalid_request_error",
                               "Gorilla Warden can't pass on this kind of live connection, so nothing was sent. The "
                               "program can use an ordinary connection instead (Codex CLI switches by itself).\n"
                               "Advanced: WebSocket isn't relayed; use HTTPS.")
        if _dot_segments(path):
            # the provider's address is built from this path, and "." / ".." segments are resolved on the way out
            # (also when sent encoded, %2E or %2F): "/v1beta/models/<allowed>/../<other>:generateContent" was checked
            # here as an unknown pass-through (model "-", no model policy) and reached the provider as a chat call to
            # <other>. HTTP clients resolve dot segments before sending, so only a hand-made request has them
            ctx.rules.append("blocked:dot_path")
            self.record(ctx, "-", 400, Usage(), error="address with '.' or '..' path segments")
            return self._error(fmt, 400, "invalid_request_error",
                               "Gorilla Warden couldn't read this request from the program, so it wasn't sent. If it "
                               "keeps happening, the program may need an update.\nAdvanced: its address has '.' or "
                               "'..' path segments, which would reach the provider as a different address than the "
                               "one checked here; send the address without them.", final=True)
        ctx.billing = ctx.conn_kind or self._billing(request, ctx.cfg, fmt)
        refused = self._subscription_gate(request, ctx)
        if refused:
            return refused
        # the method too, so a DELETE can be told from a GET in the log (audit F-005)
        ctx.rules.append(f"passthrough:{request.method} {path}")
        try:
            parsed = json.loads(body) if body else {}
        except (ValueError, UnicodeDecodeError):
            parsed = {}
        model = parsed.get("model") if isinstance(parsed, dict) else None
        # a call that changes something (any method but a bare read) is under the agent's limits like a POST, and
        # the usage its answer reports counts (audit F-016: PATCH, PUT, DELETE and a GET with a body skipped
        # both)
        writes = request.method not in ("GET", "HEAD", "OPTIONS") or bool(body)
        form_body = None
        if upload and unitprices.kind(clean_path(path)) and not (self.registry and self.registry.mode() == "off") \
                and (ctx.cfg.allowed_models is not None or ctx.cfg.on_limit == "block"):
            # an image to edit or audio to transcribe names its model in a form field: read whole before sending,
            # so the model list and a stop-mode limit check the model the provider will use (before, it was read as
            # the bytes went out, after the checks: an agent allowed only dall-e-2 edited with gpt-image-1, logged
            # as dall-e-2 at $0)
            got = await self._read_form(request, fmt)
            if isinstance(got, web.Response):
                return got
            form_body, fields = got
            models = list(dict.fromkeys(fields.get("model", [])))
            if len(models) > 1:
                return self._bad_request(request, fmt, 400, "the upload's form names more than one model "
                                         f"({', '.join(models)}); send one")
            model = models[0] if models else None
            parsed = {k: v[0] for k, v in fields.items() if k != "model"}   # n, size, quality: the reservation
        if not (isinstance(model, str) and model):
            # Google names the model in the URL (/v1beta/models/{model}:embedContent, ...), not in the body: the
            # model policy applies to it as to a model named in the body
            m = _URL_MODEL.search(clean_path(path))
            model = ("" if m.group(1) == "models/" else m.group(1)) + m.group(2) if m else None
        if not (self.registry and self.registry.mode() == "off"):
            cp = clean_path(path)
            # letter case ignored, as the allowed-paths check ignores it (gw/providers/paths.py): "/V1/batches"
            # passed that check (allowed_paths "POST /v1/batches") but skipped this one
            if request.method == "POST" and (cp.lower() in self.BATCH_PATHS or providers.is_batch(cp)) and (
                    ctx.cfg.on_limit == "block" or ctx.cfg.allowed_models is not None):
                # batch jobs run later, on models named inside them (or in an uploaded file) and billed later:
                # Gorilla Warden can't check or meter them, so an agent with a model policy or blocking limits
                # could spend past both with the stored key
                ctx.rules.append("blocked:batch")
                self.record(ctx, "-", 403, Usage(), error="blocked: batch jobs can't be checked or metered")
                return self._error(fmt, 403, "permission_error",
                                   "Gorilla Warden blocked this batch job: it runs later at the provider, so Gorilla "
                                   "Warden can't check it against this agent's limits or list of allowed models, or "
                                   "count what it costs. Send the requests one at a time, or use an agent with no "
                                   "stopping limits and no model list.", final=True)
            refused = self._path_refusal(request, ctx, path)
            if refused is not None:
                return refused
            if isinstance(model, str) and model or writes:
                # a call that names a model (embeddings, legacy completions, token counting) is under the agent's
                # model policy and limits like a chat request, and any other POST (file uploads, ...) under its
                # limits; none of them gets a loop stop, fair share or reservation
                if isinstance(model, str) and model:
                    ctx.orig_model = _text(model)
                if ctx.cfg.allowed_models is not None:
                    # a model named anywhere in the body is under the model list too (audit F-013: an eval
                    # run names its model at data_source.model): the first one not on it is refused as named
                    bad = next((m for m in _body_models(parsed) if not guard.model_allowed(ctx.cfg, m)), None)
                    if bad is not None:
                        ctx.orig_model = _text(bad)
                blocked = self._guard(ctx)
                if blocked is not None:
                    return blocked
                if request.method == "POST":
                    # reserved against stop-mode budgets like a chat request (audit F-002): 30 concurrent
                    # legacy completions passed a $0.10 budget 3.4 times over, embeddings a token limit 3 times
                    ctx.raw_len = len(body) if body else int(h.get("Content-Length") or 0)
                    ctx.body = parsed if isinstance(parsed, dict) else {}
                    what = unitprices.kind(clean_path(path))
                    if what in ("image", "speech") and unitprices.reserve(what, ctx.orig_model, ctx.body) is None \
                            and ctx.cfg.unpriced == "refuse" and not self._no_dollars(ctx) and guard.dollar_limited(
                                ctx.cfg, self.cfg.tenant(ctx.tenant), self._total()):
                        # its cost can't be told before sending, nor always after (speech comes back as bare audio):
                        # refused like a model with no price under a stop-mode dollar limit (audit F-001)
                        reason = guard.unpriced_words(ctx.orig_model, ctx.tenant, ctx.agent, " for this call")
                        ctx.rules.append("blocked:unpriced_model")
                        self.record(ctx, ctx.orig_model, 403, Usage(), error="blocked: " + reason)
                        return self._error(fmt, 403, "gorilla_warden_limit",
                                           f"Gorilla Warden blocked this request: {reason}.", final=True)
                    refused = await self._reserve_budget(ctx, ctx.cfg, path=clean_path(path), request=request)
                    if refused is not None:
                        return refused
        headers = self._upstream_headers(request, ctx)
        headers.pop("Content-Type", None)
        if (body or upload) and "Content-Type" in h:   # forwarded unchanged: multipart uploads need their boundary
            headers["Content-Type"] = h["Content-Type"]
        data = body or None
        # images, speech and transcription are counted and priced per item, character or minute (gw/unitprices.py)
        unit = unitprices.kind(clean_path(path)) if request.method == "POST" else None
        form = None
        if form_body is not None:
            data = form_body                # read whole above (its model checked)
            form = unitprices.FormFields()
            form.fields = {k: v[0] for k, v in fields.items()}
        elif upload:
            data = request.content          # already decompressed by the server, like request.read()
            if unit:   # an image to edit or audio to transcribe: its model is a form field, read as it streams past
                form = unitprices.FormFields()
                data = _sniffed(request.content, form)
            if "Content-Length" in h and "Content-Encoding" not in h:
                headers["Content-Length"] = h["Content-Length"]    # sent as is rather than chunked
        qs = self._query(request, ctx)
        url = providers.upstream_url(self._base(ctx), path) + (("?" + qs) if qs else "")
        if writes:
            self._begin(ctx, clean_path(path))
        t_up = perf_counter()
        sr = tally = None
        try:
            async with self.session.request(request.method, url, data=data, headers=headers,
                                            proxy=tls.proxy_for(url, self.cfg.outbound_proxy),
                                            allow_redirects=False) as up:
                sr = web.StreamResponse(status=up.status, headers={
                    "Content-Type": up.headers.get("Content-Type", "application/json"), **self._return_headers(up),
                    **ctx.headers})
                await _to_agent(sr.prepare(request), request)   # the agent may have hung up already: not a 502
                # a JSON answer may report usage the provider bills (embeddings, legacy completions): kept up to
                # PASSTHROUGH_USAGE_MAX bytes so it can be counted after it has been passed on unchanged
                # A stored answer read back or updated (GET or POST /v1/chat/completions/{id}) carries the usage
                # billed, and logged, when it was made: not counted again
                stored = any(clean_path(path).startswith(a.path + "/") for a in providers.ADAPTERS.values())
                keep = (up.status == 200 and writes and not stored
                        and up.headers.get("Content-Type", "").startswith("application/json"))
                # a streamed answer (legacy completions with stream: true, a chat path in other letter case) is
                # read as it passes, so its spend counts too: a block-mode agent could otherwise stream unmetered.
                # A stored answer streamed again (GET /v1/responses/{id}?stream=true resumes a background answer)
                # was billed when it was made: not counted again
                tally = (_PassthroughStream(ctx.orig_model) if up.status == 200 and not stored and
                         up.headers.get("Content-Type", "").startswith("text/event-stream") else None)
                # Ollama's own API (/api/chat, /api/generate) streams by default as one JSON object per line, the
                # counts on the last: read the same way, else a token limit never applied to an agent using it
                if up.status == 200 and not stored and up.headers.get("Content-Type", "").startswith("application/x-ndjson"):
                    tally = _NdjsonStream()
                # an answer over PASSTHROUGH_USAGE_MAX: its first and last PASSTHROUGH_ENDS bytes are kept instead,
                # since the usage is at the end (OpenAI embeddings and images, Ollama's counts) and the model near
                # either end (audit F-003: a 6.47 MB embeddings answer reporting 300,000 tokens was logged as 0)
                kept, size, head, tail = [], 0, b"", b""
                hider = KeyHider(ctx.auth)   # every answer, a 200 too (audit F-004)
                if up.status >= 400 and ctx.auth:   # read whole (errors are small)
                    chunks = [hide_stored_key(await up.read(), ctx.auth)]
                elif hider.secrets:
                    chunks = _hidden(up.content.iter_any(), hider)
                else:
                    chunks = up.content.iter_any()
                async for chunk in _aiter(chunks):
                    if not chunk:
                        continue
                    await _to_agent(sr.write(chunk), request)
                    size += len(chunk)
                    if keep and size <= self.PASSTHROUGH_USAGE_MAX:
                        kept.append(chunk)
                    elif keep:
                        if kept:
                            whole = b"".join(kept) + chunk
                            head, tail, kept = whole[:self.PASSTHROUGH_ENDS], whole[-self.PASSTHROUGH_ENDS:], []
                        else:
                            tail = (tail + chunk)[-self.PASSTHROUGH_ENDS:]
                    if tally:
                        tally.feed(chunk)
                await _to_agent(sr.write_eof(), request)
                ctx.upstream_s = perf_counter() - t_up
                model, u = "-", Usage()
                if unit and up.status == 200:
                    whole = (b"".join(kept) if size <= self.PASSTHROUGH_USAGE_MAX else _usage_from_ends(head, tail)) \
                        if keep else None
                    model, u, usd = self._unit_usage(ctx, unit, body, form, whole, tally)
                    self.record(ctx, model, up.status, u, unit_usd=usd, unit_call=True)
                    return sr
                if keep and size <= self.PASSTHROUGH_USAGE_MAX:
                    model, u = self._passthrough_usage(fmt, body, b"".join(kept), ctx.orig_model)
                elif keep:
                    model, u = self._passthrough_usage(fmt, body, _usage_from_ends(head, tail), ctx.orig_model)
                elif tally:
                    model, u = tally.result(ctx, fmt, body)
                self.record(ctx, model, up.status, u)
                return sr
        except AgentGone as e:
            if tally:   # hung up mid-stream: what the provider produced so far may still be billed
                model, u = tally.result(ctx, fmt, body)
                self.record(ctx, model, 499, u, error=str(e) or "agent closed the connection")
            else:
                self.record(ctx, "-", 499, Usage(), error=str(e) or "agent closed the connection")
            return sr
        except aiohttp.ClientError as e:
            # cut mid-stream: what the provider had reported (or produced) so far still counts, as for a chat stream
            model, u = tally.result(ctx, fmt, body) if tally else ("-", Usage())
            self.record(ctx, model, 502, u, error=f"upstream connection error: {type(e).__name__}")
            if sr is None:
                return self._error(ctx.fmt, 502, "api_error", self._unreachable(ctx, e))
            if request.transport:   # passed through as is: drop the agent's connection, as the provider did
                request.transport.close()
            return sr

    PASSTHROUGH_USAGE_MAX = 4 << 20

    @staticmethod
    def _unit_usage(ctx: Ctx, unit: str, body: bytes, form, answer: bytes | None, tally) -> tuple[str, Usage, float | None]:
        """(model, tokens, cost or None if the model has no confirmed unit price) of an answered image, speech or
        transcription call (gw/unitprices.py). Before, these were logged with 0 tokens and $0 at any size."""
        try:
            req = json.loads(body) if body else {}
        except (ValueError, UnicodeDecodeError):
            req = {}
        req = req if isinstance(req, dict) else {}
        if form is not None:
            req = {**form.fields, **req}
        try:
            ans = json.loads(answer) if answer else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            ans = None
        ans = ans if isinstance(ans, dict) else None
        stream_usage = tally.usage if isinstance(getattr(tally, "usage", None), dict) else None
        model = req.get("model") if isinstance(req.get("model"), str) and req.get("model") else \
            (ans or {}).get("model") if isinstance((ans or {}).get("model"), str) and (ans or {}).get("model") else "unknown"
        model = _text(model)
        try:
            u, usd, estimated = unitprices.count(unit, model, req, ans, stream_usage)
        except (TypeError, ValueError, AttributeError, OverflowError):   # never fail a call already passed on
            return model, Usage(), None
        if estimated and (u.input or u.output):
            ctx.rules.append("usage_estimated")
        return model, whole_counts(u), usd
    PASSTHROUGH_ENDS = 64 << 10

    FORM_MAX = 100 << 20     # bytes of an upload read whole to check its model (OpenAI: audio up to 25 MB)

    async def _read_form(self, request: web.Request, fmt: str):
        """A multipart upload read whole, and its small fields (unitprices.form_fields): (bytes, fields), or the
        refusal to send if it's over FORM_MAX, ends early or has no boundary."""
        buf, size = [], 0
        try:
            async for chunk in request.content.iter_any():
                size += len(chunk)
                if size > self.FORM_MAX:
                    r = self._bad_request(request, fmt, 413, "this upload is larger than Gorilla Warden reads to check "
                                          f"its model ({self.FORM_MAX >> 20} MB) for an agent with a model list or a "
                                          "limit set to stop", providers.get(fmt).too_large_type)
                    r.force_close()
                    return r
                buf.append(chunk)
        except (RequestPayloadError, ConnectionError, asyncio.IncompleteReadError):
            r = self._bad_request(request, fmt, 400, "the upload can't be read: it ended early")
            r.force_close()
            return r
        data = b"".join(buf)
        fields = unitprices.form_fields(data, request.headers.get("Content-Type", ""))
        if fields is None:
            return self._bad_request(request, fmt, 400, "the upload's form has no boundary")
        return data, fields

    def _path_refusal(self, request: web.Request, ctx: Ctx, path: str) -> web.Response | None:
        """A pass-through call that would go out with the stored provider key but isn't an ordinary inference call
        (gw/providers/paths.py: files, fine-tuning, deletes, account and admin endpoints, unknown paths) and isn't
        in the agent's allowed_paths: refused (audit F-005). Before, any path and method got the stored key.
        A call with the agent's own credential (or a subscription login) gets nothing from Warden it didn't have,
        and a model server on this computer has no account behind it: neither is checked."""
        if not ctx.auth:
            return None
        if paths.any_path(ctx.conn_provider, ctx.base_url, config_mod.LOCAL_HOSTS):
            return None
        family = providers.get(ctx.fmt).upstream_key
        cp = clean_path(path)
        if paths.allowed(family, request.method, cp, getattr(ctx.cfg, "allowed_paths", None)):
            return None
        what = _text(f"{request.method} {cp}")
        ctx.rules.append("blocked:path")
        self.record(ctx, "-", 403, Usage(), error=f"blocked: {what} isn't an allowed pass-through call "
                                                     "(the agent's allowed_paths setting can allow it)")
        return self._error(ctx.fmt, 403, "permission_error",
                           "Gorilla Warden blocked this call: it isn't an ordinary model call (it manages the "
                           "provider account, files, fine-tuning, batches or deletes), so it doesn't go out with the "
                           "key stored in Gorilla Warden. If this agent needs it, ask whoever runs Gorilla Warden to "
                           f"allow it for this agent.\nAdvanced: {what}; add it to the agent's allowed_paths setting, "
                           f"e.g. \"{request.method} {cp}\".", final=True)

    @staticmethod
    def _passthrough_usage(fmt: str, body: bytes, data: bytes, url_model: str = "-") -> tuple[str, Usage]:
        """(model, usage) of a passed-through answer that reports billed tokens, else ("-", nothing). Token
        counting answers ({"input_tokens": n} with no usage) and model lists report none. A Google answer reports
        them in usageMetadata (a generation call at an address the Google adapter doesn't route)."""
        try:
            resp = json.loads(data)
            u = whole_counts(providers.get(fmt).usage(resp)) if isinstance(resp, dict) and isinstance(resp.get("usage"), dict) else Usage()
            if isinstance(resp, dict) and not isinstance(resp.get("usage"), dict):
                u = ollama_counts(resp) or u   # Ollama's own API: the counts are top-level fields, no "usage"
            if isinstance(resp, dict) and isinstance(resp.get("usageMetadata"), dict) and "google" in providers.ADAPTERS:
                u = whole_counts(providers.ADAPTERS["google"].usage(resp))
                if not isinstance(resp.get("model"), str) or not resp.get("model"):
                    resp = {**resp, "model": resp.get("modelVersion") if isinstance(resp.get("modelVersion"), str)
                            and resp.get("modelVersion") else (url_model if url_model != "-" else None)}
        except (ValueError, TypeError, AttributeError):
            return "-", Usage()
        if not (u.total_input or u.output):
            return "-", Usage()
        model = resp.get("model")
        if not isinstance(model, str) or not model:
            try:
                model = json.loads(body).get("model")
            except (ValueError, AttributeError):
                model = None
        return (model if isinstance(model, str) and model else "unknown"), u

    def _upstream_event(self, ctx: Ctx, up: aiohttp.ClientResponse) -> None:
        if ctx.eid:
            self.hub.publish({"type": "upstream", "id": ctx.eid, "status": up.status})
        self.hub.note_limits(ctx.conn_name, up.headers)   # the hub keeps only plan-usage headers (adapters)
        if self.adm and ctx.ticket:   # sent with the settle: limits + the provider's remaining capacity
            ctx.rl_headers = providers.get(ctx.fmt).limit_fields(up.headers) or None   # neutral fields
            now, told = time.monotonic(), self._accounts_told.get(ctx.account)
            if ctx.account and (told is None or not 0 <= now - told < 86400):
                # first response for this account: tell admission now (headers arrive when the response
                # starts), so requests held while the limits were unknown can go; remember the limits
                if len(self._accounts_told) >= 2000:   # rotating subscription logins: forget those told a day ago
                    self._accounts_told = {a: t for a, t in self._accounts_told.items() if now - t < 86400}
                self._accounts_told[ctx.account] = now
                asyncio.ensure_future(self.adm.note_limits(ctx.account, {**(ctx.rl_headers or {}), providers.RESPONSE_MARKER: "1"}))
                if ctx.rl_headers:
                    self.store.save_limits(ctx.account, ctx.rl_headers)

    # ------------------------------------------------------------ admission (fair share, in-flight budgets)
    def _account_key(self, request: web.Request, ctx: Ctx, model: str) -> str:
        if ctx.auth:
            cred = next(iter(ctx.auth.values()), "")
        else:
            cred = providers.raw_credential(request.headers, request.query_string)
        # A 16-hex-char (64-bit) SHA-256 of provider address + credential + model: one rate-limit bucket. Providers
        # meter each model separately (a Haiku answer's headers say nothing about Sonnet's limits). The
        # credential itself is never stored or logged; this one-way hash is kept in account_limits (remembered rate
        # limits), so it can't be turned back into the key or login.
        return hashlib.sha256(f"{self._base(ctx)}|{cred}|{model}".encode()).hexdigest()[:16]

    @staticmethod
    def _phase(ctx: Ctx) -> str:
        """A conversation's first turn is counted very differently from later ones (nothing cached yet), so
        estimates learn separately for each (S13 realistic: first turns were estimated ~10x low)."""
        if ctx.prior_tokens:
            return "later"
        msgs = (ctx.view if ctx.view is not None else ctx.body).get("messages") or []
        return "later" if any(m.get("role") == "assistant" for m in msgs if isinstance(m, dict)) else "first"

    def _learned(self, ctx: Ctx) -> dict:
        return self.learn.get(f"{ctx.tenant}/{ctx.agent}#{self._phase(ctx)}",
                              {"ratio": 1.0, "cost_ratio": 1.0, "out": None})

    def _learn(self, ctx: Ctx, model: str, u: Usage) -> None:
        """Running averages of how this agent's requests are counted and priced, for pre-send estimates."""
        key = f"{ctx.tenant}/{ctx.agent}#{self._phase(ctx)}"
        st = self.learn.pop(key, None) or {"ratio": 1.0, "cost_ratio": 1.0, "out": None}
        self.learn[key] = st                        # seen last: kept; the agents seen longest ago go
        while len(self.learn) > 2 * AGENTS_KEPT:    # an entry each for first and later turns
            del self.learn[next(iter(self.learn))]
        counted = providers.get(ctx.fmt).counted_tokens(u)
        p = price_of(model) or self._standin(ctx)
        a = 0.3
        st["ratio"] = (1 - a) * st["ratio"] + a * (counted / u.total_input)
        if p and p.input:
            in_cost = cost(model, Usage(u.input, u.cache_read, u.cache_write, 0, u.cache_write_1h), p)
            base = u.total_input * p.input * tier_mult(p, u.total_input) / 1e6    # the ratio is the cache mix only
            st["cost_ratio"] = (1 - a) * st["cost_ratio"] + a * (in_cost / base)
        st["out"] = u.output if st["out"] is None else (1 - a) * st["out"] + a * u.output
        if ctx.doc_refs:
            # billed input over the pre-send estimate, for requests with documents by reference (first or later
            # turns alike): up at once (the next request likely sends the same document again), down slowly
            k = f"{ctx.tenant}/{ctx.agent}"
            seen = u.total_input / max(1.0, self._est_input(ctx))
            self.ref_ratio[k] = max(seen, (1 - a) * self.ref_ratio.pop(k, 1.0) + a * seen)
            while len(self.ref_ratio) > AGENTS_KEPT:
                del self.ref_ratio[next(iter(self.ref_ratio))]

    async def _admit(self, request: web.Request, ctx: Ctx, model: str):
        """Wait for this team's fair share of the provider account's rate limits for `model`. None = go ahead."""
        if not (ctx.gate and self.adm):
            return None
        ctx.account = self._account_key(request, ctx, model)
        team = f"{ctx.tenant}/{ctx.team}"
        est = int(self._est_input(ctx) * self._learned(ctx)["ratio"])
        t_q = perf_counter()
        task = asyncio.ensure_future(self.adm.admit(ctx.account, team, est, self.cfg.team_weights.get(team, 1.0)))
        try:
            done, _ = await asyncio.wait({task}, timeout=0.1)
            if not done and ctx.eid:
                self.hub.publish({"type": "queued", "id": ctx.eid, "agent": f"{ctx.tenant}/{ctx.agent}",
                                  "connection": ctx.conn_name})
            while not task.done():
                # production doesn't cancel the handler when the agent hangs up: watch the connection while queued, so
                # a request nobody waits for any more isn't sent (and billed) once its turn comes
                tr = request.transport
                if tr is None or tr.is_closing():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    else:
                        if task.result().get("ok") and self.adm:     # granted just before the hang-up: hand it back
                            asyncio.ensure_future(self.adm.settle(task.result().get("ticket", 0), 0))
                    # logged as a queue wait, so a report can tell this hang-up from one while the provider answered
                    ctx.rules.append(f"queued:{perf_counter() - t_q:.3f}")
                    self.record(ctx, ctx.orig_model, 499, Usage(),
                                error="agent closed the connection while held in the queue")
                    return web.Response(status=499)
                await asyncio.wait({task}, timeout=0.25)
        except asyncio.CancelledError:   # handler cancelled (shutdown, test server): leave the queue too
            if not task.done():
                task.cancel()
            elif not task.cancelled() and task.exception() is None and task.result().get("ok") and self.adm:
                asyncio.ensure_future(self.adm.settle(task.result().get("ticket", 0), 0))   # granted that same moment
            raise
        r = task.result()
        if r.get("waited", 0) >= 0.001:     # to the ms: reports take it out of Warden's own time per request
            ctx.rules.append(f"queued:{r['waited']:.3f}")
        if r.get("ok"):
            ctx.ticket = r.get("ticket", 0)
            return None
        reason = (f"the provider's rate limit is shared fairly between teams and {team}'s share stayed full "
                  f"for {self.cfg.admission_max_wait_s:g} s")
        ctx.rules.append("blocked:fair_share")
        self.record(ctx, ctx.orig_model, 429, Usage(), baseline_usd=0.0, error="blocked: " + reason)
        resp = self._error(ctx.fmt, 429, "rate_limit_error", f"Gorilla Warden held this request back: {reason}.")
        resp.headers["Retry-After"] = str(r.get("retry_after", 5))
        return resp

    def _model_max(self, ctx: Ctx) -> int | None:
        """The asked-for model's longest answer, where known, for a request that sets no max_tokens. Not for an
        agent whose requests may be routed: the reservation is made before routing picks the model, and the
        cheaper model may answer longer."""
        if getattr(self.cfg, "routing", False) and getattr(getattr(ctx, "cfg", None), "routing", "off") != "off":
            return None
        return max_answer_tokens(ctx.orig_model)

    def _estimate(self, ctx: Ctx, path: str | None = None) -> tuple:
        """This request's cost before sending: (usd, input tokens, output tokens), the output at its longest possible
        answer. What a block-mode budget reserves, and what a request a stopped proxy never logged is counted at."""
        lr = self._learned(ctx)
        total = self._est_input(ctx)
        if getattr(ctx, "doc_refs", 0):
            # a document by file id or URL is estimated at a fixed size: scaled by what this agent's requests with
            # such documents were really billed (audit F-015: a 300k-token document was reserved as 25k);
            # never below the estimate
            total *= max(1.0, self.ref_ratio.get(f"{ctx.tenant}/{ctx.agent}", 1.0))
        v = ctx.view or ctx.body
        # an embedding, a moderation or a token count answers with no generated tokens
        out = 0 if path is not None and INPUT_ONLY.search(path) else answer_allowance(v, self._model_max(ctx))
        p = price_of(ctx.orig_model) or self._standin(ctx)
        usd = (total * lr["cost_ratio"] * p.input + out * p.output) * tier_mult(p, total) / 1e6 if p else 0.0
        unit = unitprices.kind(path) if path is not None else None
        if unit:   # an image or speech: priced per item or character (gw/unitprices.py)
            est = unitprices.reserve(unit, ctx.orig_model, v)
            if est is not None:
                usd, out = est
        # asked for at a premium rate: reserved at it, as cost() will price the answer (read from the request as
        # sent: the Responses chat view doesn't carry service_tier)
        b = ctx.body if isinstance(ctx.body, dict) else {}
        if p:
            usd *= premium_mult(p, b.get("speed") == "fast", b.get("service_tier"))
        if getattr(ctx, "billing", None) == "subscription":   # no dollars against dollar caps (store.billed_usd); tokens still count
            usd = 0.0
        return usd, total, out

    def _begin(self, ctx: Ctx, path: str | None = None) -> None:
        """Just before a request goes upstream: its provisional row, at the estimate, in the in-flight journal
        (audit F-012). record() ends it; if this process is killed first, the next start logs it."""
        if ctx.journal is not None:
            return      # a routed request's fallback to its own model: still the one request
        try:
            usd, total, out = ctx.est or self._estimate(ctx, path)
            model = str(ctx.body.get("model")) if isinstance(ctx.body, dict) and ctx.body.get("model") else \
                ctx.orig_model
            ctx.journal = self.store.begin({
                "ts": ctx.now, "tenant": ctx.tenant, "team": ctx.team, "agent": ctx.agent, "job": ctx.job,
                "fmt": ctx.fmt, "stream": int(ctx.stream), "orig_model": ctx.orig_model, "model": model,
                "status": 0, "input": int(total), "cache_read": 0, "cache_write": 0, "output": int(out),
                "cost_usd": usd, "baseline_usd": usd, "wasted_usd": 0.0, "cache_hit": 0,
                "rules": ",".join(ctx.rules), "total_ms": 0.0, "overhead_ms": 0.0,
                "priced": int(bool(usd) or price_of(model) is not None or ctx.billing == "subscription"),
                "error": None, "billing": ctx.billing})
        except Exception:       # never fails a request: without it, only a hard kill loses the row
            ctx.journal = None

    def _doc_sized(self, ctx: Ctx, learned: bool) -> None:
        """The request sizing documents by reference for its agent is over: with its billed size learned, those
        references are known; either way the agent's requests held behind it go on (one becomes the next probe if
        it wasn't learned). Called more than once per request: only the first call does anything."""
        keys, ctx.doc_probe = getattr(ctx, "doc_probe", ()), ()
        if not keys:
            return
        agent = f"{ctx.tenant}/{ctx.agent}"
        if learned:
            seen = self.doc_seen.pop(agent, None) or {}
            self.doc_seen[agent] = seen     # seen last: kept; the agents seen longest ago go
            for k in keys:
                seen.pop(k, None)
                seen[k] = True
            while len(seen) > DOC_SEEN_KEPT:
                del seen[next(iter(seen))]
            while len(self.doc_seen) > AGENTS_KEPT:
                del self.doc_seen[next(iter(self.doc_seen))]
        for k in keys:
            f = self.doc_probes.pop((agent, k), None)
            if f is not None and not f.done():
                f.set_result(learned)

    async def _doc_hold(self, ctx: Ctx, request: web.Request | None):
        """A stop-mode budget and a document by reference this agent hasn't been billed for yet (audit F-015):
        estimated at a fixed size, a burst of requests sending it at once each reserved that size and together passed
        the limit by up to (requests x the document's cost). Now the first goes, and the others sending the same
        reference wait for its answer, then reserve at its billed size. Bounded: after the max queue wait they go
        as before. Per proxy process (each worker sizes a new document once). (response or None to go on, waited)."""
        agent = f"{ctx.tenant}/{ctx.agent}"
        seen = self.doc_seen.get(agent, {})
        t0 = perf_counter()
        limit = float(self.cfg.admission_max_wait_s)
        while True:
            todo = [k for k in ctx.doc_keys if k not in seen]
            busy = [self.doc_probes[(agent, k)] for k in todo if (agent, k) in self.doc_probes]
            if not busy or perf_counter() - t0 >= limit:
                break
            if ctx.eid and not any(r == "doc_hold" for r in ctx.rules):
                ctx.rules.append("doc_hold")
                self.hub.publish({"type": "queued", "id": ctx.eid, "agent": agent, "connection": ctx.conn_name})
            await asyncio.wait(busy, timeout=min(0.25, max(0.0, limit - (perf_counter() - t0))))
            tr = request.transport if request is not None else None
            if request is not None and (tr is None or tr.is_closing()):
                ctx.rules.append(f"queued:{perf_counter() - t0:.3f}")
                self.record(ctx, ctx.orig_model, 499, Usage(),
                            error="agent closed the connection while held in the queue")
                return web.Response(status=499), True
            seen = self.doc_seen.get(agent, {})
        waited = perf_counter() - t0
        if "doc_hold" not in ctx.rules and waited >= 0.001:
            ctx.rules.append("doc_hold")
        if waited >= 0.001:
            ctx.rules.append(f"queued:{waited:.3f}")   # a deliberate wait: reports keep it out of Warden's own time
        # still unsized and nobody sizing it: this request does, and the agent's next ones sending it wait for it
        mine = []
        for k in ctx.doc_keys:
            if k not in seen and (agent, k) not in self.doc_probes:
                self.doc_probes[(agent, k)] = asyncio.get_running_loop().create_future()
                mine.append(k)
        ctx.doc_probe = tuple(mine)
        return None, waited >= 0.001

    async def _reserve_budget(self, ctx: Ctx, ac, path: str | None = None, request: web.Request | None = None):
        """Reserve this request's estimated cost against every block-mode budget, counting requests
        already in flight. None = within budget. path: a pass-through call's address (its answer may be input only,
        or priced per item)."""
        if not self.adm:
            return None
        read_at = time.time()   # wall clock: anything committed to the log after this isn't in `scopes`
        scopes = guard.remaining(self.store, ctx.tenant, ctx.agent, ctx.job, ctx.now, ac, self.cfg.tenant(ctx.tenant),
                                 self._total())
        if not scopes:
            return None
        if getattr(ctx, "doc_keys", ()):
            held, waited = await self._doc_hold(ctx, request)
            if held is not None:
                return held
            if waited:
                # waited: what's logged and held since then counts (the first request's actual cost)
                read_at = time.time()
                scopes = guard.remaining(self.store, ctx.tenant, ctx.agent, ctx.job, ctx.now, ac,
                                         self.cfg.tenant(ctx.tenant), self._total())
                if not scopes:
                    return None
        usd, total, out = ctx.est = self._estimate(ctx, path)
        r = await self.adm.reserve(scopes, usd, int(total + out), ctx.now, read_at)
        if r.get("ok"):
            if r.get("reservation"):
                ctx.reservation = (r["reservation"], r.get("scopes", []))
                ctx.renewer = asyncio.ensure_future(self._renew_reservation(ctx, *ctx.reservation))
            if not getattr(ctx, "near", None):
                ctx.near = _near_in_flight(scopes, r.get("held"), usd, int(total + out))
            return None
        scope = r.get("scope", "")
        if not (r.get("held_usd") or r.get("held_tokens")):
            # refused by logged usage alone: of every limit it wouldn't fit in, the one that frees up last is named,
            # as the logged-usage check names it (an hour limit "freeing up in 2 minutes" while the day's is full
            # misleads)
            late = [(guard.budget_retry_after(self.store, k, v, usd, int(total + out), ctx.now) or 0, k)
                    for k, v in scopes.items() if guard.describe_budget(k, v, usd, int(total + out)) and
                    ((v.get("tokens") is not None and int(total + out) > v["tokens"])
                     or (v.get("usd") is not None and usd > v["usd"]))]
            if late:
                scope = max(late)[1]
        sc = scopes.get(scope, {})
        where = guard.describe_scope(scope) if scope else "a limit"
        tok = int(total + out)
        if guard.too_big(sc, usd, tok):
            # never fits, however long it waits: say so, and not to retry (initech, Nov 2: a stop-mode budget reserves
            # a request's longest possible answer)
            # the limit itself named too, so the dashboard can say it in plain words (the initech's 0.6.3 check, note a)
            caps = ([f"{sc['cap_tokens']:,} tokens"] if sc.get("cap_tokens") is not None else []) + \
                   ([f"${sc['cap_usd']:.2f}"] if sc.get("cap_usd") is not None else [])
            reason = (f"on its own it could use more than {where} allows ("
                      + (f"limit {' and '.join(caps)}; " if caps else "")
                      + f"this request could use up to {tok:,} tokens, ${usd:.4f}, counting the longest answer it "
                      f"allows, {out:,} tokens). Ask a person to raise the limit, or ask for a shorter answer")
            kind, status, retry = "request_over_limit", 400, None
        else:
            reason = (guard.describe_budget(scope, sc, usd, tok, r.get("held_usd") or 0.0, r.get("held_tokens") or 0)
                      + f", counting the longest answer it allows ({out:,} tokens)")
            kind = "budget_in_flight"
            # a job cap is final, like the logged-usage job check (400); other budgets free up as usage ages out
            # or requests in flight finish
            status = 400 if str(scope).startswith("job:") else 429
            retry = None if status == 400 else guard.budget_retry_after(self.store, scope, sc, usd, tok, ctx.now)
        if "near_limit" in ctx.rules:
            # the logged-usage check said "nearing" before this refusal: the request was stopped, so it's a block
            # only (the Warnings tile, events and fleet view would count it as both)
            ctx.rules.remove("near_limit")
        ctx.rules.append(f"blocked:{kind}")
        # the limit by its own name, and this request's largest possible cost in that limit's unit: the dashboard's
        # Resume (initech, Nov 12) names the limit and offers a raise that covers the request
        over = _limit_kind(scope, sc, usd, tok)
        if over:
            ctx.rules.append(f"over:{over}")
            ctx.rules.append(f"need:{usd:.6f}" if "_usd" in over else f"need:{tok}")
        self._log_limit(ctx, guard.Decision("block", kind, reason), stopped=True)
        self.record(ctx, ctx.orig_model, status, Usage(), baseline_usd=self.avoided(ctx, "block"),
                    error="blocked: " + reason)
        resp = self._error(ctx.fmt, status, "gorilla_warden_limit",
                           f"Gorilla Warden blocked this request: {reason}.{_JOB_STOP if status == 400 else ''}"
                           + _SMALLER_ANSWER, final=status == 400)   # a job cap never frees up, as in the logged-usage job check
        if status == 429 and retry and not (r.get("held_usd") or r.get("held_tokens")):
            resp = self._error(ctx.fmt, status, "gorilla_warden_limit",
                               f"Gorilla Warden blocked this request: {reason}. It frees up in {_wait_words(retry)}."
                               + (" Don't retry before then; if it can't wait, ask a human to raise the limit."
                                  if retry > SDK_MAX_RETRY_AFTER else "") + _SMALLER_ANSWER)
        if status == 429:
            # requests in flight finish within seconds: under 60, which the Anthropic and OpenAI TypeScript SDKs
            # wait; usage that has to age out of the window: its own time, and not to retry before then
            retry = max(retry or 0, 1) if r.get("held_usd") or r.get("held_tokens") else (retry or SDK_MAX_RETRY_AFTER - 1)
            if r.get("held_usd") or r.get("held_tokens"):
                retry = min(retry, SDK_MAX_RETRY_AFTER - 1)
            resp.headers["Retry-After"] = str(retry)
            if retry > SDK_MAX_RETRY_AFTER:
                resp.headers["x-should-retry"] = "false"
        return resp

    @staticmethod
    def _first_tool(resp: dict, fmt: str) -> str | None:
        try:
            calls, _ = providers.get(fmt).calls(resp)
        except (KeyError, TypeError, IndexError):
            return None
        return calls[0][0] if calls else None

    def _follow_chain(self, ctx: Ctx, adapter) -> None:
        """A conversation the provider keeps: the loop stop reads the whole chain, not just the newest turn."""
        try:
            prev, stored = adapter.continues(ctx.orig)
            billed = adapter.billed_from(ctx.orig)
            if not (prev or stored or billed):
                return
            prior, ctx.prior_tokens = self.store.chain_get(ctx.tenant, prev, ctx.now) if prev else (None, 0)
            if billed and billed != prev:      # a compaction: only the size
                ctx.prior_tokens = self.store.chain_get(ctx.tenant, billed, ctx.now)[1]
            stored = stored and self.store.chains_used(ctx.tenant, ctx.now, mark=bool(prev))
            loop_view, chain = rules.chain_view(ctx.view, prior or [], adapter.setup_messages(ctx.orig))
            if prior:
                ctx.loop_view = loop_view
            if stored:
                ctx.chain = chain
        except Exception:   # the chain only adds to the loop stop; it must never fail a request (a busy database)
            ctx.loop_view = ctx.chain = None
            ctx.prior_tokens = 0

    def _chain_store(self, ctx: Ctx, resp: dict, u: Usage) -> None:
        a = providers.get(ctx.fmt)
        rid = resp.get("id")
        if ctx.chain is None or not isinstance(rid, str) or not rid or resp.get("_gw_incomplete") \
                or not a.continuable(resp):
            return
        try:
            # the next turn's input starts with all of this one: its input and its answer, as the provider counted
            # them, less what each request sends again itself (instructions, tools: in the next one's length).
            # Not when the counts were estimated: the error would grow with every turn.
            tokens = 0
            if "usage_estimated" not in ctx.rules:
                again = len(json.dumps([ctx.orig.get("instructions"), ctx.orig.get("tools")])) / CHARS_PER_TOKEN
                tokens = max(0, int(u.total_input + u.output - again))
            chain = (ctx.chain + rules.compact_chain(a.answer_view(resp)))[-rules.CHAIN_KEEP:]
            self.store.chain_put(ctx.tenant, rid, chain, ctx.now, tokens=tokens)
            conv = a.conversation(ctx.orig)
            if conv:    # the next turn names the conversation, not this answer (audit F-014)
                self.store.chain_put(ctx.tenant, conv, chain, ctx.now, tokens=tokens)
        except Exception:   # not kept: the next turn is loop-checked on its own, as before
            pass

    def _cache_store(self, ctx: Ctx, resp: dict, model: str, u: Usage) -> None:
        # only answers the provider finished, only if the stream reader kept everything in them, and only if a
        # streaming client would get all of it too (the cache key ignores `stream`), and only answers with something
        # in them (an empty one is retried)
        a = providers.get(ctx.fmt)
        if ctx.cache_key and a.finished(resp) and not resp.pop("_gw_incomplete", False) and a.replayable(resp) \
                and a.has_answer(resp) and _replays(a, resp):
            self.store.cache_put(ctx.tenant, ctx.cache_key, json.dumps(resp),
                                 self.baseline(ctx, model, u), ctx.now + self.cfg.exact_cache_ttl_s)

    async def _send_full(self, request, ctx: Ctx, resp: dict, headers: dict, events: list | None = None) -> web.StreamResponse:
        headers = {**headers, **ctx.headers}
        if not ctx.stream:
            return web.json_response(resp, headers=headers)
        if events is None:
            events = providers.get(ctx.fmt).sse(resp, ctx.client_include_usage)
        sr = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream",
                                                     "Cache-Control": "no-cache", **headers})
        # recorded already: a hang-up here is only the agent's; one write, with the agent write timeout as in forward()
        try:
            await _to_agent(sr.prepare(request), request)
            await _to_agent(sr.write(b"".join(events)), request)
            await _to_agent(sr.write_eof(), request)
        except AgentGone:
            pass
        return sr

    async def _try_route(self, request, ctx: Ctx, target: str, policy: str):
        """Ask the cheaper model first (buffered). Returns a response, or None
        to fall back to the original model."""
        cheap = {k: v for k, v in ctx.body.items() if k not in ("stream", "stream_options")}
        cheap["model"] = target
        held = await self._admit(request, ctx, target)
        if held is not None:
            return held
        t_up = perf_counter()

        def fall_back(counted: int = 0):
            # the attempt's own ticket is settled with what it used; the original-model request is admitted anew
            if self.adm and ctx.ticket:
                asyncio.ensure_future(self.adm.settle(ctx.ticket, counted, ctx.rl_headers, ctx.account))
            ctx.ticket = 0
            return None
        watch = _watch_agent(request)
        self._begin(ctx)
        try:
            url, data = self._outgoing(request, ctx, cheap)
            async with self.session.post(url, data=data,
                                         headers=self._upstream_headers(request, ctx),
                                         proxy=tls.proxy_for(url, self.cfg.outbound_proxy),
                                         allow_redirects=False) as up:
                self._upstream_event(ctx, up)
                data, status, extra = hide_stored_key(await up.read(), ctx.auth), up.status, self._return_headers(up)
        except aiohttp.ClientError:
            ctx.upstream_s += perf_counter() - t_up
            return fall_back()
        finally:
            watch.cancel()
        ctx.upstream_s += perf_counter() - t_up
        if status != 200:
            return fall_back()
        try:
            resp = json.loads(data)
        except ValueError:
            return fall_back()
        if not isinstance(resp, dict):   # valid JSON but not an answer ([], "overloaded", null)
            ctx.rules.append(f"route_rejected:{target}")
            return fall_back()
        a = providers.get(ctx.fmt)
        try:
            # an odd shape (usage not an object, a count or a tool name that isn't the right type) would otherwise be
            # a 500, or a stream broken after its status line: checked, and the stream built, before anything is sent
            u = whole_counts(a.usage(resp, target))
            served = self._served(ctx, resp, target)
            ok = rules.routed_ok(resp, ctx.body, ctx.fmt, policy)
            events = list(a.sse(resp, ctx.client_include_usage)) if ok and ctx.stream else None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            ctx.rules.append(f"route_rejected:{target}")
            return fall_back()
        if not ok:
            ctx.wasted_usd += cost(served, u, self._standin(ctx))
            ctx.wasted += u
            ctx.rules.append(f"route_rejected:{target}")
            return fall_back(providers.get(ctx.fmt).counted_tokens(u))
        ctx.rules.append(f"routed:{target}")
        if not u.total_input:   # no usable usage (none sent, or counts that aren't numbers): estimated, as when forwarded
            u = self._stream_usage(ctx, resp)
        ctx.tool = self._first_tool(resp, ctx.fmt)
        self._chain_store(ctx, resp, u)
        self._cache_store(ctx, resp, served, u)
        self.record(ctx, served, 200, u)
        return await self._send_full(request, ctx, resp, extra, events)

    async def forward(self, request: web.Request, ctx: Ctx) -> web.StreamResponse:
        body = ctx.body
        if ctx.stream and providers.get(ctx.fmt).force_stream_usage(body):
            ctx.strip_usage_chunk = True   # added only so Gorilla Warden can count; removed before the agent sees it
        model = str(body.get("model"))
        if not ctx.ticket:
            held = await self._admit(request, ctx, model)
            if held is not None:
                return held
        url, data = self._outgoing(request, ctx, body)
        self._begin(ctx)
        t_up = perf_counter()
        sr = None
        watch = _watch_agent(request)
        try:
            async with self.session.post(url, data=data,
                                         headers=self._upstream_headers(request, ctx),
                                         proxy=tls.proxy_for(url, self.cfg.outbound_proxy),
                                         allow_redirects=False) as up:
                self._upstream_event(ctx, up)
                ctype = up.headers.get("Content-Type", "")
                is_sse, first = ctype.startswith("text/event-stream"), b""
                if ctx.stream and up.status == 200 and not is_sse and not ctype.startswith("application/json"):
                    # an event stream with the wrong label (Ollama 0.35's /v1/responses says application/x-ndjson):
                    # recognise it by its first bytes, or the agent would get it all at once at the end, uncounted
                    first = await up.content.readany()
                    is_sse = looks_like_sse(first)
                if not (ctx.stream and up.status == 200 and is_sse):
                    # the stored key hidden in every answer, before it's read, cached or passed on (audit F-004)
                    data = hide_stored_key(first + await up.read(), ctx.auth)
                    ctx.upstream_s += perf_counter() - t_up
                    t_up = None   # counted: an agent hanging up after this must not add the wait again (F1, Nov 9)
                    u, err, served, logged = Usage(), None, model, up.status
                    if up.status == 200:
                        try:
                            full = json.loads(data)
                        except (ValueError, RecursionError):   # nested too deep: passed on as it came, like the rest
                            full, err = None, "unparseable upstream response"
                        # only an answer that is nothing but an error: an empty "error" on a normal answer, or a
                        # failed answer that reports its usage (a Responses object), keeps its usage
                        reason = (providers.get(ctx.fmt).stream_error(full) if isinstance(full, dict) and full.get("error")
                                  and not isinstance(full.get("usage"), dict) else None)
                        if reason is not None:
                            # a 200 that carries only an error ({"error": {...}}: some compatible servers and
                            # gateways): passed on as it came, logged as the error it is, with nothing estimated
                            # as used (it was logged as a 200 that used the request's length in input tokens)
                            full, logged = None, 502   # logged like an error event in a stream
                            err = f"upstream error in a 200 answer: {provider_reason(reason)}"
                        if isinstance(full, dict):
                            # no usage reported (some compatible servers): estimated, as for a stream
                            u = self._stream_usage(ctx, full)
                            served = self._served(ctx, full, model)
                            ctx.tool = self._first_tool(full, ctx.fmt)
                            self._chain_store(ctx, full, u)
                            self._cache_store(ctx, full, served, u)
                        elif err is None:
                            err = "upstream answer is not a JSON object"
                    else:
                        err = f"upstream {up.status}"
                        reason = provider_reason(providers.get(ctx.fmt).error_message(data))
                        if reason:
                            err += f": {reason}"
                    resp = web.Response(body=data, status=up.status,  # labelled as the provider labelled it
                                        headers={"Content-Type": ctype or "application/json",
                                                 **self._return_headers(up), **ctx.headers})
                    self.record(ctx, served, logged, u, error=err)
                    return resp

                sr = web.StreamResponse(status=200, headers={
                    "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                    **self._return_headers(up), **ctx.headers})
                adapter = providers.get(ctx.fmt)
                parser, acc = SSEParser(), adapter.accumulator()
                ctx.acc = acc   # the provider has started: if the agent has already hung up, its input still counts
                # an agent that hung up before the answer started is an agent gone, not a provider 502
                await _to_agent(sr.prepare(request), request)
                proxy_work, stream_err, seen_end = 0.0, None, False
                async def chunks():
                    if first:
                        yield first
                    async for c in up.content.iter_any():
                        yield c
                def events(chunk):
                    try:
                        return parser.feed(chunk)
                    except formats.SSEOverflow as e:   # ended like a dropped stream: error event to the agent, 502
                        raise aiohttp.ClientPayloadError(str(e)) from e

                secrets = stored_secrets(ctx.auth)
                def relay(raw_ev: bytes, data: str) -> bytes | None:
                    """What to pass on to the agent for one event (None: nothing); notes a stream error."""
                    nonlocal stream_err, seen_end
                    # an event is whole here, so a key in it is too: hidden before it's read or passed on (audit F-004)
                    for secret in secrets:
                        if secret in raw_ev:
                            raw_ev = raw_ev.replace(secret, b"[hidden]")
                            data = data.replace(secret.decode(errors="replace"), "[hidden]")
                    try:
                        parsed = acc.add(data)
                    except formats.StreamEventError as e:
                        # valid JSON but not an object (data: "overloaded"): the agent's SDK couldn't read it, so
                        # it gets an error event in its own format instead; logged as an error in the stream
                        if stream_err is None:
                            stream_err = str(e)
                        return adapter.sse_error("api_error", "The provider sent something Gorilla Warden couldn't read in "
                                                 "the middle of its answer, so the answer stopped. Try again.\n"
                                                 f"Advanced: {e}")
                    except json.JSONDecodeError:   # not JSON: nothing in it for the answer
                        parsed = None
                    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
                        # an event the reader can't follow (a delta, usage or block that isn't an object, a block
                        # missing its index or content, JSON nested too deep to read): passed on as it came, and the
                        # answer isn't cached (it lacks that part); before, it ended the stream as a 500 with no usage
                        # logged, and a block that wasn't an object was left out of an answer that was then cached
                        parsed, acc.incomplete = None, True
                    if parsed and stream_err is None:
                        stream_err = adapter.stream_error(parsed)
                    seen_end = seen_end or adapter.stream_end(data, parsed)
                    if ctx.strip_usage_chunk and parsed and parsed.get("usage") and not parsed.get("choices"):
                        return None
                    return raw_ev
                async for chunk in chunks():
                    t_in = perf_counter()
                    # the events that came in one read go out in one write: the same bytes in the same order, one
                    # socket write per read instead of per event (a burst of 600 events: +4.2 ms to the agent before)
                    outs = [out for raw_ev, data in events(chunk) if (out := relay(raw_ev, data)) is not None]
                    if outs:
                        await _to_agent(sr.write(outs[0] if len(outs) == 1 else b"".join(outs)), request)
                    proxy_work += perf_counter() - t_in
                tail = parser.flush()   # a last event the provider ended without a blank line
                if tail:
                    out = relay(*tail)
                    if out is not None:
                        await _to_agent(sr.write(out), request)
                ctx.upstream_s += perf_counter() - t_up - proxy_work
                t_up = None   # Codex hangs up right after the last event, during write_eof: counted once (F1)
                await _to_agent(sr.write_eof(), request)
                if stream_err is not None:
                    # the provider started the answer, then reported an error in the stream (e.g. overloaded):
                    # the agent has the error event; logged like a dropped stream, and the partial answer isn't cached
                    # what the provider had reported (or an estimate) still counts: it may well bill it
                    self.record(ctx, self._stream_model(ctx), 502, self._stream_usage(ctx),
                                error=f"upstream error in stream: {provider_reason(stream_err)}")
                    return sr
                full = acc.result()
                u = self._stream_usage(ctx, full)
                served = self._served(ctx, full, model)
                ctx.tool = self._first_tool(full, ctx.fmt)
                self._chain_store(ctx, full, u)
                self._cache_store(ctx, full, served, u)
                if seen_end or adapter.ended(full):
                    self.record(ctx, served, 200, u)
                else:
                    # the provider closed the stream mid-answer, with no stop reason and no last event: the agent
                    # has what came (nothing added, as before), logged as the provider's failure, not as a full answer
                    self.record(ctx, served, 502, u, error="upstream stream ended before the answer was finished")
                return sr
        except AgentGone as e:
            if t_up is not None:   # not counted yet (else the whole wait counts as Warden's own time, gw/harm.py)
                ctx.upstream_s += perf_counter() - t_up
            self._agent_gone(ctx, str(e))
            return sr
        except asyncio.CancelledError:   # the agent hung up (_watch_agent, or aiohttp's handler cancellation)
            if t_up is not None:   # not counted yet (else the whole wait counts as Warden's own time, gw/harm.py)
                ctx.upstream_s += perf_counter() - t_up
            raise
        except aiohttp.ClientError as e:
            if t_up is not None:   # not counted yet (else the whole wait counts as Warden's own time, gw/harm.py)
                ctx.upstream_s += perf_counter() - t_up
            # cut mid-stream: what the provider had used so far still counts
            self.record(ctx, self._stream_model(ctx) if sr is not None else model, 502,
                        self._stream_usage(ctx) if sr is not None else Usage(),
                        error=f"upstream connection error: {type(e).__name__}")
            if sr is None:
                return self._error(ctx.fmt, 502, "api_error", self._unreachable(ctx, e))
            # the stream had started: end it with an error event so the agent doesn't wait for more
            try:
                await sr.write(providers.get(ctx.fmt).sse_error("api_error", self._unreachable(ctx, e)))
                await sr.write_eof()
            except (ConnectionError, RuntimeError):
                pass   # the agent has gone too
            return sr
        finally:
            watch.cancel()


def deep_health(store: Store, registry: Registry) -> dict:
    """/healthz?deep=1, for the updater's check of a new version before it's kept: what a request needs besides an
    open port. The usage log and the agents can be read, and every stored provider key decrypts (a new version that
    can't reach the master key would otherwise refuse every agent). Keys are decrypted and dropped; only
    true/false goes out, and no provider is contacted."""
    out = {}

    def problem(what: str, e: Exception) -> str:     # to the service's log, so the dashboard's pointer to it helps
        print(f"Health check: {what} ({type(e).__name__}: {str(e)[:200]})", file=sys.stderr, flush=True)
        return type(e).__name__
    try:
        store.db.execute("SELECT 1 FROM requests LIMIT 1").fetchone()
        out["usage_log"] = True
    except Exception as e:
        out["usage_log"] = problem("the usage log can't be read", e)
    try:
        conns = registry.connections()
        registry.db.execute("SELECT 1 FROM agents LIMIT 1").fetchone()
        out["agents"] = True
    except Exception as e:
        out["agents"], conns = problem("the agents can't be read", e), []
    bad = []
    for c in conns:
        if c.has_key:
            try:
                registry.secret(c.id)
            except Exception as e:
                bad.append(c.id)
                problem(f"the stored key of connection {c.id} can't be decrypted", e)   # the id, never the key
    out["keys"] = True if not bad else f"{len(bad)} stored key(s) can't be decrypted"
    return out


# Google's /v1beta/models/{model}:{method}, and a tuned model's /v1beta/tunedModels/{model}:{method} (named
# "tunedModels/{model}", as Google's own reference names it, so a model list must name it to allow it)
def _near_in_flight(scopes: dict, held, usd: float, tokens: int) -> str | None:
    """The caution light's "nearing" for a stopping limit that logged usage alone doesn't put past 80% (guard.NEAR),
    but logged usage and the other requests already in flight (each at its longest possible answer) together do
    (audit F-018: 20 requests at once went from under 80% straight to blocked, with no caution first).
    This request's own share isn't counted, as in the logged-usage check. None if none."""
    if not isinstance(held, dict):
        return None
    for key, sc in scopes.items():
        h = held.get(key)
        if not (isinstance(h, list) and len(h) == 2):
            continue
        for cap, left, mine, add, what in ((sc.get("cap_tokens"), sc.get("tokens"), h[1], tokens, "tokens"),
                                           (sc.get("cap_usd"), sc.get("usd"), h[0], usd, "spend")):
            if not cap or left is None or not mine:
                continue        # nothing else in flight: the logged-usage check (guard) already decided
            used = cap - left + mine
            if guard.NEAR * cap <= used:
                amount = (f"{int(used):,} of {int(cap):,} tokens" if what == "tokens"
                          else f"${used:.4f} of ${cap:.4f}")
                return (f"{guard.describe_scope(key)}: {min(99, int(100 * used / cap))}% used or held by requests "
                        f"in flight ({amount}, each counted at its longest possible answer)")
    return None


def _body_models(v, depth: int = 0, seen: list | None = None) -> list:
    """Every string named "model" anywhere in a request body (a pass-through call's), at most 64, 32 deep."""
    seen = [] if seen is None else seen
    if depth > 32 or len(seen) >= 64:
        return seen
    if isinstance(v, dict):
        for k, x in v.items():
            if k == "model" and isinstance(x, str) and x:
                seen.append(x)
            elif isinstance(x, (dict, list)):
                _body_models(x, depth + 1, seen)
    elif isinstance(v, list):
        for x in v:
            if isinstance(x, (dict, list)):
                _body_models(x, depth + 1, seen)
    return seen


_URL_MODEL = re.compile(r"/(models/|tunedModels/)([^/:?]+):[A-Za-z]+$")


class _PassthroughStream:
    """The usage of a streamed pass-through answer, read as it is passed on: the provider's figures merged from
    its events (OpenAI's last chunk, Anthropic's message_start + message_delta, Responses' response.completed),
    else an estimate from the request's length and the text streamed (rule usage_estimated)."""

    def __init__(self, url_model: str = "-"):
        self.parser, self.usage, self.model, self.chars = SSEParser(), {}, None, 0
        self.google_usage = None   # a Google stream's usageMetadata (each event carries the totals so far)
        self.url_model = url_model if url_model != "-" else None

    def feed(self, chunk: bytes) -> None:
        if self.parser is None:
            return
        try:
            events = self.parser.feed(chunk)
        except Exception:     # never fail the pass-through: what was seen so far still counts
            self.parser = None
            return
        for _raw, data in events:
            try:
                ev = json.loads(data)
            except (ValueError, TypeError):
                continue
            if not isinstance(ev, dict):
                continue
            for part in (ev, ev.get("message"), ev.get("response")):
                if isinstance(part, dict):
                    if isinstance(part.get("usage"), dict):
                        self.usage.update({k: v for k, v in part["usage"].items() if v is not None})
                    if isinstance(part.get("model"), str) and part["model"]:
                        self.model = part["model"]
            if isinstance(ev.get("usageMetadata"), dict):
                self.google_usage = ev["usageMetadata"]
                if isinstance(ev.get("modelVersion"), str) and ev["modelVersion"]:
                    self.model = ev["modelVersion"]
            for c in ev.get("choices") or ():
                if isinstance(c, dict):
                    d = c.get("delta") if isinstance(c.get("delta"), dict) else {}
                    self.chars += len(str(c.get("text") or "")) + len(str(d.get("content") or ""))
            d = ev.get("delta")
            self.chars += len(d) if isinstance(d, str) else len(str(d.get("text") or "")) if isinstance(d, dict) else 0

    def result(self, ctx, fmt: str, body: bytes) -> tuple[str, Usage]:
        model = self.model
        if not model:
            try:
                model = json.loads(body).get("model")
            except (ValueError, UnicodeDecodeError, AttributeError):
                model = None
        model = model if isinstance(model, str) and model else self.url_model or "unknown"
        try:
            u = whole_counts(providers.get(fmt).usage({"usage": self.usage, "model": model})) if self.usage else Usage()
            if self.google_usage is not None and "google" in providers.ADAPTERS and not u.total_input:
                u = whole_counts(providers.ADAPTERS["google"].usage({"usageMetadata": self.google_usage}))
        except (ValueError, KeyError, TypeError, AttributeError):
            u = Usage()
        if not u.total_input:
            u = Usage(input=int(len(body) / CHARS_PER_TOKEN), output=u.output or int(self.chars / CHARS_PER_TOKEN))
            ctx.rules.append("usage_estimated")
        return model, u


def ollama_counts(obj) -> Usage | None:
    """The usage in an answer of Ollama's own API (/api/chat, /api/generate, /api/embed): the whole answer, or a
    stream's last line ("done": true), carries prompt_eval_count (input tokens) and eval_count (output tokens). None otherwise."""
    if not (isinstance(obj, dict) and ("prompt_eval_count" in obj or "eval_count" in obj)
            and (obj.get("done") is True or "embeddings" in obj)):   # /api/embed's answer has no "done"
        return None
    return whole_counts(Usage(input=obj.get("prompt_eval_count") or 0, output=obj.get("eval_count") or 0))


class _NdjsonStream:
    """The usage of a pass-through answer streamed as one JSON object per line (application/x-ndjson, Ollama's own
    API), read as it is passed on: only the part line still waiting for its end is held. A stream cut before its
    last line reported no counts: nothing is counted for it (the model is local, so no cost is missed)."""
    MAX_LINE = 4 << 20   # /api/generate's last line holds the token context: large, but not without end

    def __init__(self):
        self.buf, self.model, self.usage = bytearray(), None, None

    def feed(self, chunk: bytes, last: bool = False) -> None:
        if self.buf is None:
            return
        self.buf += chunk
        end = len(self.buf) if last else self.buf.rfind(b"\n")   # a server may not end its last line
        if end >= 0:
            lines = bytes(self.buf[:end]).split(b"\n")
            del self.buf[:end + 1]   # the part line after the last end of line waits for the next chunk
            for line in lines:
                try:
                    obj = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("model"), str) and obj["model"]:
                    self.model = obj["model"]
                self.usage = ollama_counts(obj) or self.usage
        if len(self.buf) > self.MAX_LINE:   # not line-by-line JSON after all: stop reading, keep passing it on
            self.buf = None

    def result(self, ctx, fmt: str, body: bytes) -> tuple[str, Usage]:
        if self.usage is None and self.buf:
            self.feed(b"", last=True)
        if self.usage is None:
            return "-", Usage()
        return self.model or "unknown", self.usage


_USAGE_KEY = re.compile(r'"(usage|usageMetadata)"\s*:\s*(?=\{)')
_MODEL_KEY = re.compile(r'"(model|modelVersion)"\s*:\s*"([^"\\]{1,200})"')
_OLLAMA_KEY = re.compile(r'"(prompt_eval_count|eval_count)"\s*:\s*(\d{1,15})')


def _usage_from_ends(head: bytes, tail: bytes) -> bytes:
    """A large JSON answer's usage, model and Ollama counts, found in its first and last bytes, as a small JSON
    answer that _passthrough_usage reads. The usage object is the last one in the tail (it is the answer's last
    field in the formats that report one); the model is the last one named in the tail, else the first in the
    head. Nothing found: an empty answer (no usage, as before)."""
    t, h = tail.decode("utf-8", "replace"), head.decode("utf-8", "replace")
    out, dec = {}, json.JSONDecoder()
    found = list(_USAGE_KEY.finditer(t))
    for m in reversed(found):
        try:
            out[m.group(1)] = dec.raw_decode(t, m.end())[0]
            break
        except ValueError:
            continue
    models = list(_MODEL_KEY.finditer(t)) or list(_MODEL_KEY.finditer(h))[:1]
    if models:
        out[models[-1].group(1)] = models[-1].group(2)
    for m in _OLLAMA_KEY.finditer(t):
        out[m.group(1)] = int(m.group(2))
    if re.search(r'"done"\s*:\s*true', t):
        out["done"] = True
    if re.match(r'\s*\{(?:[^{\[]*,)?\s*"embeddings"\s*:', h):   # a top-level "embeddings" (Ollama's /api/embed)
        out["embeddings"] = []
    return json.dumps(out).encode()


async def _sniffed(content, form):
    """An upload's bytes passed on as they arrive, its small form fields noted on the way (unitprices.FormFields)."""
    async for chunk in content.iter_any():
        form.feed(chunk)
        yield chunk


def clean_path(path: str) -> str:
    """A path with repeated and trailing slashes removed, for recognising calls ("//v1/batches/" -> "/v1/batches")."""
    return "/" + "/".join(p for p in path.split("/") if p)


def ollama_error(resp: web.Response) -> web.Response:
    """Gorilla Warden's refusal of a call to Ollama's own API (/api/chat, ...) in that API's error shape,
    {"error": "message"}, which Ollama's clients read the message from (the Python client showed the OpenAI-shaped
    one as a dict, the Go client the whole body)."""
    try:
        err = json.loads(resp.body).get("error")
        msg = err.get("message") if isinstance(err, dict) else None
    except (ValueError, TypeError, AttributeError):
        return resp
    if not isinstance(msg, str):
        return resp
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in ("content-type", "content-length")}
    out = web.json_response({"error": msg}, status=resp.status, headers=headers)
    if resp.keep_alive is False:
        out.force_close()   # e.g. a body that couldn't be read: the rest of it is still on the connection
    return out


def make_app(cfg: config_mod.Config) -> web.Application:
    httpserver.install()
    store = Store(cfg.db)
    registry = Registry(cfg.db, open_vault(cfg))
    engine = Engine(cfg, store, registry)
    app = web.Application(client_max_size=64 * 1024 * 1024)
    httpserver.close_unframed_http10(app)
    app[STORE] = store
    app[REGISTRY] = registry
    app[ENGINE] = engine
    app.on_startup.append(engine.start)
    app.on_cleanup.append(engine.stop)

    def chat_handler(fmt):
        async def h(r):
            return await engine.handle(r, fmt)
        return h

    async def health(r):
        # the deep form only for this machine (the updater): from elsewhere it would tell how many keys fail
        if r.query.get("deep") != "1" or r.remote not in ("127.0.0.1", "::1"):
            return web.json_response({"ok": True})
        checks = deep_health(store, registry)     # a few small reads, only on request
        ok = all(v is True for v in checks.values())
        return web.json_response({"ok": ok, "checks": checks}, status=200 if ok else 503)

    for prefix in ("", "/t/{tenant}/{team}/{agent}", "/a/{tenant}/{agent}"):
        for a in providers.ADAPTERS.values():
            # with a trailing slash too (some SDK base URLs end in "/"): the same chat call, sent on without the slash
            for path in (a.path, a.path + "/", *a.routes):
                app.router.add_post(prefix + path, chat_handler(a.fmt))
    app.router.add_get("/healthz", health)

    chat_paths = {a.path: a.fmt for a in providers.ADAPTERS.values()}
    routed = [a for a in providers.ADAPTERS.values() if a.routes]

    async def other(r):
        # a chat path written with doubled slashes ("//v1/messages" from a base URL ending in "/", "/v1//messages",
        # "/v1/messages//") is still the chat call: loop stop and fair share apply, sent on to the adapter's path
        # So is "/v1/v1/messages", from an agent's base URL ending in "/v1" (OpenAI clients want it, Anthropic's don't):
        # the provider answered a bare 404 and the dashboard kept saying the agent hadn't sent a request yet
        tail = clean_path(r.match_info.get("tail", ""))
        tail = tail[3:] if tail.startswith("/v1/v1/") else tail
        fmt = (chat_paths.get(tail) or next((a.fmt for a in routed if a.matches(tail)), None)
               if r.method == "POST" else None)
        if fmt:
            return await engine.handle(r, fmt)
        resp = await engine.passthrough(r)
        if tail.startswith("/api/") and type(resp) is web.Response and resp.status >= 400:
            resp = ollama_error(resp)   # Gorilla Warden's own refusal (the provider's answers are stream responses)
        return resp

    app.router.add_route("*", "/t/{tenant}/{team}/{agent}/{tail:.*}", other)
    app.router.add_route("*", "/a/{tenant}/{agent}/{tail:.*}", other)
    app.router.add_route("*", "/{tail:.*}", other)
    return app


def main():
    ap = argparse.ArgumentParser(description="Gorilla Warden proxy")
    ap.add_argument("--config")
    ap.add_argument("--port", type=int)
    ap.add_argument("--db")
    ap.add_argument("--reuse-port", action="store_true")
    a = ap.parse_args()
    httpserver.raise_open_file_limit()
    over = {k: v for k, v in (("port", a.port), ("db", a.db)) if v is not None}
    try:
        cfg = config_mod.load(a.config, **over)
    except config_mod.ConfigError as e:
        raise SystemExit(f"Gorilla Warden can't start: {e}")
    print(f"gorilla-warden proxy on {cfg.host}:{cfg.port} db={cfg.db} "
          f"rules: exact_cache={cfg.exact_cache} cache_markers={cfg.cache_markers} "
          f"trim={cfg.trim} loop_detect={cfg.loop_detect} routing={cfg.routing}", flush=True)
    socks = httpserver.inherited_sockets()   # a listening socket shared by several processes (load harness)
    if socks:
        httpserver.run_app_on(make_app(cfg), socks, shutdown_timeout=60.0)
    else:
        web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, reuse_port=a.reuse_port, print=None,
                    access_log=None)


if __name__ == "__main__":
    main()
