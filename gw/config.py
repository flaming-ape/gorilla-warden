# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Proxy configuration (TOML). Every savings rule can be switched off
globally; model routing and always-on response caching are opt-in per agent.

Example:
    [server]
    host = "127.0.0.1"           # proxy address; "0.0.0.0" lets other computers (or a container's host) reach it
                                 # (Windows: Windows Firewall blocks both ports from other computers
                                 # until an administrator adds an inbound rule; Warden adds none)
    port = 8790
    db = "gw.db"
    key_path = "/path/master.key"  # master key for stored API keys; keep it outside the data folder
                                 # (default: <db>.key, beside the database; the app writes one outside)
    key_store = "auto"           # auto (OS store on macOS/Windows, file on Linux) | os | file
    public_url = "http://127.0.0.1:8790"  # optional: the address the dashboard tells agents to use
    keep_days = 90               # request history kept; older rows are pruned hourly (0 = keep forever)
    test_mode = false            # honours X-Test-Clock; harness only
    # content_log_dir = "content"  # OFF by default: saves every request body (the conversation text, never
    #                            # headers) to this folder, readable only by this user (on Windows: and SYSTEM
    #                            # and Administrators). A relative folder is inside this file's folder.
    #                            # Numbers only otherwise.
    #                            # Its old name, debug_dump_dir, is still accepted (not both).
    # content_log_days = 30      # content log files older than this are deleted hourly (0 = keep them)
    hang_restart_s = 30          # a part that stops responding this long (seconds) is restarted (0 = never)
    # provider_wait_s = 600      # a provider that sends nothing for this long (seconds) is given up on, and the
    #                            # agent gets an error. 600 = the OpenAI and Anthropic SDKs' own 10 minutes; raise
    #                            # it for a slow local model whose agent waits longer itself (Hermes: 30 minutes)
    # outbound_proxy = "http://<proxy name>:3128"  # a company's web proxy for Warden's own outgoing https
    #                            # (providers, Test connection, the daily check); off by default. Addresses on this
    #                            # computer don't use it; alert email doesn't either. No proxy sign-in (user/password)

    [ui]
    host = "127.0.0.1"           # dashboard; keep it local
    port = 8780
    # allowed_hosts = ["warden.lan"]  # names other than localhost / this machine's name / an IP address
    # tls_handled = true          # needed for any host other than this computer's own (127.0.0.1, ::1,
                                  # localhost): the dashboard has no HTTPS of its own, so its password and
                                  # sign-ins would cross the network as plain text. Set it only when HTTPS is
                                  # handled in front of it (a reverse proxy), or only this computer can reach
                                  # its port (a container published on 127.0.0.1); shown as a warning while on

    [updates]                    # the daily check: one download of a signed file (new versions + prices).
    check = "notify"             # notify (ask first) | auto | off. Nothing is ever sent; the dashboard's choice wins
    # url = "<https address>"    # where the signed file is fetched from (a mirror); https only

    [admission]                  # fair share of provider rate limits between teams
    enabled = true
    max_wait_s = 120             # longest a request queues before a 429 with retry-after
    port = 8781                  # its process, with 2+ proxies (default: ui port + 1)

    [teams."initech/eng"]            # "<tenant>/<team>"
    weight = 2                   # share relative to other teams on the same account (default 1)

    [upstreams]                  # where agents without a connection are sent (default: http://127.0.0.1:8791,
    openai = "http://127.0.0.1:8791"   # the test stand-in, for each format)
    anthropic = "http://127.0.0.1:8791"   # no user name or password in the URL (keys go in headers)
    google = "http://127.0.0.1:8791"   # (a file with allow_nonlocal = true, a real anthropic or openai address
                                       # and no google line gets https://generativelanguage.googleapis.com)
    allow_nonlocal = false       # must be true to reach a real provider

    [subscriptions]
    enabled = false              # route subscription (OAuth login) traffic; off by default; builds without it always refuse it (gw/features.py)
                                 # WARNING: check the provider's terms first: some forbid subscription sign-ins in
                                 # third-party programs and it can put the account at risk; Google-account (Gemini)
                                 # sign-ins are always refused

    [rules]                      # each rule left out is OFF (a hand-written proxy-only config); the config the app
                                 # writes turns on cache_markers, trim and loop_detect (threshold 6)
    exact_cache = true           # Warden's own answer cache (per tenant): temperature-0 requests, or all for
                                 # agents with exact_cache = "always"
    exact_cache_ttl_s = 3600     # seconds a cached answer is kept (default 3600)
    cache_markers = true         # turns on the provider's prompt caching
    trim = true                  # tool output: colour codes, progress redraws, 10+ repeated lines, duplicates
    loop_detect = true           # stops stuck loops
    loop_threshold = 6           # default 6, 2 or more
    routing = true               # master switch; agents still opt in
    route_map = { "model-a" = "model-a-mini" }   # model -> cheaper model, used only by agents that opt in to
                                 # routing; adds to / overrides the built-in map (gw/pricing.py)

    [agents."initech/triage"]        # "<tenant>/<agent>"; "initech/*" and "*/*" are defaults
    routing = "always"           # off | tool_steps | always
    exact_cache = "always"       # deterministic_only | always | off
    route_map = { "model-a" = "model-b" }   # this agent's own choices; checked before [rules] route_map
    loop_threshold = 4           # this agent's loop threshold, 2 or more (default: [rules] loop_threshold)

    # Guardrails (spend and usage limits). All optional; rolling windows.
    billing = "auto"             # auto | api | subscription (auto: OAuth login = subscription)
    savings = true               # lossless bloat trimming + caching (routing is separate, opt-in)
    on_limit = "warn"            # warn (log + X-GW-Warning header, never slows the agent) | block
    allowed_models = ["claude-sonnet-5-5", "claude-haiku-4-5"]
    allowed_paths = ["GET /v1/files", "POST /v1/batches"]   # other API calls this agent may make with the
                                 # stored key, beyond the built-in list (gw/providers/paths.py): "METHOD /prefix",
                                 # "/prefix" (any method) or ["*"] (every call)
    max_tokens_per_hour = 2000000
    max_tokens_per_day = 10000000
    max_usd_per_hour = 5.0       # API-billed dollars only; subscription use counts against token limits
    max_usd_per_day = 20.0
    max_job_tokens = 500000
    max_job_cost_usd = 2.0
    # answer_cap = 4000          # OFF by default: the longest answer for a request that sets no max_tokens. Sent to
                                 # the provider as its max_tokens, and a stop-mode limit reserves this instead of
                                 # 32,768. A longer answer is cut off at it; a max_tokens the agent sets is kept.
                                 # Not applied to subscription traffic, which passes through unchanged

    [tenants."initech"]              # caps across all of a tenant's agents
    max_usd_per_day = 50.0
    max_tokens_per_day = 50000000

    [machine]                    # caps across everything on this Warden (every tenant); same four settings.
    max_usd_per_day = 100.0      # Block or warn follows each agent's on_limit, as for tenant caps.
                                 # The dashboard's "Limits for all agents" total also applies; where both set
                                 # a cap, the lower one counts. Agent names Warden doesn't know also get that
                                 # card's per-name limits, on top of any `*/*` entry here.
"""
import functools
import ipaddress
import math
import os
import tomllib
import unicodedata
from dataclasses import dataclass, field, fields
from urllib.parse import urlparse

# Default "cheaper model" for each model (used only by agents that opt in to routing). Model data lives with the
# price table (gw/pricing.py), outside the provider-neutral engine.
from .pricing import DEFAULT_ROUTE_MAP  # noqa: E402,F401

# Letters from other scripts that look like a Latin letter once lower-cased (Cyrillic, Greek, a few Latin
# variants). Only for matching a name to a configured or registered one (fold_name), never for display.
_LOOKALIKE = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "н": "h", "і": "i", "ї": "i", "ј": "j", "к": "k", "м": "m", "о": "o",
    "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "ѕ": "s", "ԁ": "d", "ӏ": "l", "ԛ": "q", "ԝ": "w", "ь": "b",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "μ": "m", "ν": "v", "ο": "o", "ρ": "p", "τ": "t",
    "υ": "u", "χ": "x", "ζ": "z", "γ": "y", "ı": "i", "ɡ": "g", "ɑ": "a", "ʏ": "y",
})


@functools.lru_cache(maxsize=8192)   # the config's own names on every unmatched request: fold once
def fold_name(s: str) -> str:
    """A tenant or agent name as it is matched (audit F-017): upper/lower case, surrounding spaces, fullwidth and
    other compatibility forms ("ｂｏｔ"), accents and other combining marks ("bot\u0301"), invisible format
    characters ("bot\u200b") and common lookalike letters from other scripts (Cyrillic "bоt") all fold to the
    same name, so a variant can't get past a named agent's or tenant's limit as a fresh allowance. Folding only
    ever joins names, so at worst two agents share one allowance: it counts more, never less."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if unicodedata.category(c) not in ("Mn", "Me", "Cf"))
    return unicodedata.normalize("NFKC", s).casefold().translate(_LOOKALIKE).strip()


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def loopback(host: str) -> bool:
    """host is reachable only from this computer (127.x.x.x, ::1, localhost); "" and 0.0.0.0 / :: are every address."""
    if host in LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def ui_exposed(cfg) -> bool:
    """The dashboard listens where other computers can reach it (audit F-006): it has no HTTPS of its own."""
    return not loopback(cfg.ui_host or "")


def exposure_warning(cfg) -> str | None:
    """Shown at every start, on the dashboard and as an alert while a reachable dashboard runs (only possible with
    [ui] tls_handled = true: gw/app.py exposure_problem refuses it otherwise)."""
    if not ui_exposed(cfg):
        return None
    return ("Warning: other computers can reach this dashboard, and it doesn't lock its own connection. Gorilla Warden "
            "was told something else protects it. If that isn't so, your dashboard password can be read on the "
            "network: ask whoever set it up to make the dashboard reachable from this computer only.\nAdvanced: "
            f"listens on {cfg.ui_host or 'every address'} with no HTTPS of its own; [ui] tls_handled = true in "
            "gorilla-warden.toml says HTTPS is handled in front of it.")



def _formats():
    from .providers import UPSTREAMS
    return UPSTREAMS

@dataclass
class AgentCfg:
    routing: str = "off"
    exact_cache: str = "deterministic_only"
    loop_threshold: int | None = None
    route_map: dict = field(default_factory=dict)
    billing: str = "auto"
    savings: bool = True
    on_limit: str = "warn"
    allowed_models: list | None = None
    # pass-through calls allowed with the stored key beyond the built-in list (gw/providers/paths.py):
    # "METHOD /path-prefix", "/path-prefix" (any method) or "*" (everything)
    allowed_paths: list | None = None
    max_tokens_per_hour: int | None = None   # per hour / per day: rolling windows (last 60 min, last 24 h),
    max_tokens_per_day: int | None = None    # not the clock hour or calendar day
    max_usd_per_hour: float | None = None
    max_usd_per_day: float | None = None
    max_job_tokens: int | None = None
    max_job_cost_usd: float | None = None
    # a model with no price, for an agent whose dollar limit is set to stop (audit F-001, initech, Nov 2): "refuse"
    # it before sending (default; its cost can't be counted), count it at a "standin" price, or "allow" it at $0.
    # Never refused for a subscription-billed request (its dollars don't count toward dollar limits; initech, Nov 3)
    unpriced: str = "refuse"
    standin_usd_per_mtok: list | None = None   # [input, output] dollars per million tokens, for unpriced = "standin"
    # the longest answer, in tokens, for a request that sets no max_tokens (initech, Nov 5, #5 fix 2; off = None): Warden
    # sends it to the provider as that request's max_tokens and a stop-mode budget reserves it instead of 32,768.
    # A longer answer is cut off at it. A max_tokens the agent sets is never changed
    answer_cap: int | None = None


@dataclass
class TenantCfg:
    max_tokens_per_hour: int | None = None
    max_tokens_per_day: int | None = None
    max_usd_per_hour: float | None = None
    max_usd_per_day: float | None = None


CHOICES = {"routing": ("off", "tool_steps", "always"), "exact_cache": ("deterministic_only", "always", "off"),
           "billing": ("auto", "api", "subscription"), "on_limit": ("warn", "block"),
           "unpriced": ("refuse", "standin", "allow")}


def check_settings(raw: dict, where: str) -> dict:
    """An agent's or tenant's settings, checked: a wrong type or a typo must be an error, not a limit that is
    silently ignored (on_limit = "blok" acting as warn) or one that fails every request ("5usd")."""
    for k, v in raw.items():
        if v is None:
            continue
        if k in CHOICES and v not in CHOICES[k]:
            raise ValueError(f"{where}: {k} must be one of {', '.join(CHOICES[k])} (got {v!r})")
        if k.startswith("max_") and (isinstance(v, bool) or not isinstance(v, (int, float)) or not v >= 0
                                     or v == float("inf")      # NaN and Infinity aren't JSON the dashboard can read
                                     or v > 1.7e308):          # a whole number past a float's range (10**400 from
            # the dashboard's JSON): every block-mode request of that agent failed (OverflowError on budget - spent)
            raise ValueError(f"{where}: {k} must be a number, 0 or more (got {v!r})")
        if k == "allowed_models" and not (isinstance(v, list) and all(isinstance(m, str) and m for m in v)):
            raise ValueError(f'{where}: allowed_models must be a list of model names, e.g. ["model-a", "model-b"]')
        if k == "allowed_paths":
            from .providers.paths import check_entry
            why = (None if isinstance(v, list) else "it must be a list") or next(
                (w for w in map(check_entry, v) if w), None)
            if why:
                raise ValueError(f'{where}: allowed_paths: {why} (e.g. ["GET /v1/files", "POST /v1/batches"], '
                                 f'or ["*"] for every call)')
        if k == "savings" and not isinstance(v, bool):
            raise ValueError(f"{where}: savings must be true or false")
        if k == "answer_cap" and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 1_000_000):
            raise ValueError(f"{where}: answer_cap must be a whole number of tokens, 1 to 1,000,000")
        if k == "loop_threshold" and (isinstance(v, bool) or not isinstance(v, int) or v < 2):
            raise ValueError(f"{where}: loop_threshold must be a whole number, 2 or more")
        if k == "standin_usd_per_mtok" and not (
                isinstance(v, list) and len(v) == 2
                and all(not isinstance(x, bool) and isinstance(x, (int, float)) and 0 <= x < 1e6 for x in v)):
            raise ValueError(f"{where}: standin_usd_per_mtok must be [input, output] dollars per million tokens, "
                             "e.g. [15, 75]")
        if k == "route_map" and not (isinstance(v, dict) and all(isinstance(x, str) for x in v.values())):
            raise ValueError(f"{where}: route_map must map model names to model names")
    if raw.get("unpriced") == "standin" and not raw.get("standin_usd_per_mtok"):
        raise ValueError(f'{where}: unpriced = "standin" needs standin_usd_per_mtok = [input, output]')
    return raw


def _build(cls, raw: dict, where: str):
    names = {f.name for f in fields(cls)}
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a section (a table), not a single value")
    unknown = set(raw) - names
    if unknown:
        raise ValueError(f"unknown setting(s) in {where}: {', '.join(sorted(unknown))}")
    return cls(**check_settings(raw, where))


# what each section accepts: a misspelt key is an error, never silently ignored
SECTION_KEYS = {
    "server": {"host", "port", "db", "test_mode", "debug_dump_dir", "key_path", "key_store", "public_url",
               "keep_days", "content_log_dir", "content_log_days", "hang_restart_s", "outbound_proxy",
               "provider_wait_s"},
    "ui": {"host", "port", "allowed_hosts", "tls_handled"},
    "upstreams": {"allow_nonlocal"},   # plus one address per adapter format
    "subscriptions": {"enabled"},
    "rules": {"exact_cache", "exact_cache_ttl_s", "cache_markers", "trim", "loop_detect", "loop_threshold",
              "routing", "route_map"},
    "admission": {"enabled", "max_wait_s", "port"},
    "updates": {"check", "url"},
    "teams": None, "agents": None, "tenants": None, "machine": None,   # [machine]: checked by _build(TenantCfg)
}


def _check_sections(raw: dict) -> None:
    for name, sec in raw.items():
        if name not in SECTION_KEYS:
            raise ValueError(f"unknown section [{name}] (known: {', '.join(sorted(SECTION_KEYS))})")
        if not isinstance(sec, dict):
            raise ValueError(f"[{name}] must be a section (a table), not a single value")
        allowed = SECTION_KEYS[name]
        if name == "upstreams":
            allowed = allowed | set(_formats())
        if allowed is not None and set(sec) - allowed:
            raise ValueError(f"unknown setting(s) in [{name}]: {', '.join(sorted(set(sec) - allowed))}")


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8790
    db: str = "gw.db"
    test_mode: bool = False
    debug_dump_dir: str | None = None   # the content log's folder (request bodies; off when None). Set by
                                        # [server] content_log_dir, or its old name debug_dump_dir
    content_log_days: float = 30.0      # content log files kept (0 = forever); deleted hourly
    key_path: str | None = None         # master key for stored API keys (default: <db>.key)
    key_store: str = "auto"             # auto | os | file (auto: OS secure store on macOS/Windows, file on Linux)
    ui_host: str = "127.0.0.1"
    ui_port: int = 8780
    ui_allowed_hosts: list = field(default_factory=list)  # extra names the dashboard answers to (DNS-rebinding guard)
    ui_tls_handled: bool = False        # [ui] tls_handled: HTTPS is handled in front of a dashboard others can reach
    public_url: str | None = None       # address agents use, shown in the dashboard (e.g. a container's host port)
    keep_days: float = 90.0             # request log history kept (0 = forever); see Store.prune
    hang_restart_s: float = 30.0        # supervisor restarts a part silent this long (0 = off); gw/app.py Watchdog
    outbound_proxy: str | None = None   # web proxy for outgoing https to non-local addresses (gw/tls.py proxy_for)
    provider_wait_s: float | None = None   # provider silent this long = given up on (None: gw/proxy.py's 600 s)
    # where agents without a connection are sent, per adapter format family (gw/providers)
    upstreams: dict = field(default_factory=lambda: {fmt: "http://127.0.0.1:8791" for fmt in _formats()})
    allow_nonlocal: bool = False
    allow_subscriptions: bool = False   # subscription (OAuth) routing: off by default; out of beta builds (gw/features.py)
    exact_cache: bool = False
    exact_cache_ttl_s: float = 3600.0
    cache_markers: bool = False
    trim: bool = False
    loop_detect: bool = False
    loop_threshold: int = 6
    routing: bool = False
    route_map: dict = field(default_factory=lambda: dict(DEFAULT_ROUTE_MAP))
    agents: dict = field(default_factory=dict)
    tenants: dict = field(default_factory=dict)
    machine: TenantCfg = field(default_factory=lambda: TenantCfg())   # caps across every tenant on this Warden
    admission: bool = True              # fair share of provider rate limits + in-flight budget reservations
    # Longest a request waits for its team's share before a 429. The Anthropic SDKs wait 10 minutes for a
    # response by default (Python src/anthropic/_constants.py: DEFAULT_TIMEOUT = Timeout(timeout=10 * 60,
    # connect=5.0); TypeScript src/client.ts: DEFAULT_TIMEOUT = 600000), so 120 s is well inside what agents
    # tolerate and covers a 100-agent fleet's first turn at Anthropic's Start-tier input limit (~80 s).
    admission_max_wait_s: float = 120.0
    admission_port: int | None = None   # supervisor's admission process (default: ui_port + 1)
    team_weights: dict = field(default_factory=dict)   # "tenant/team" -> weight (default 1)
    updates_check: str = "notify"       # the daily check's default (the dashboard's choice wins): notify | auto | off.
                                        # Ask first on every system (initech, Nov 18): nothing installs on its own
    updates_url: str | None = None      # mirror for the signed file (default: GitHub Releases, gw/updatecheck.py)

    def agent(self, tenant: str, agent: str) -> AgentCfg:
        for k in (f"{tenant}/{agent}", f"{tenant}/*", "*/*"):
            if k in self.agents:
                return self.agents[k]
        return AgentCfg()

    def canonical(self, tenant: str, agent: str) -> tuple[str, str]:
        """The configured spelling of a tenant and agent named in another case or with spaces around it, as for
        registered agents: "Bot", "Initech" or a lookalike (fold_name) must not get past a limited "initech/bot" or [tenants."initech"] as an unlimited
        newcomer, nor split its spend into another bucket. Unconfigured names are kept as written."""
        if f"{tenant}/{agent}" in self.agents:
            return tenant, agent
        ft, fa = fold_name(tenant), fold_name(agent)
        for k in self.agents:
            t, _, a = k.partition("/")
            if a != "*" and fold_name(t) == ft and fold_name(a) == fa:
                return t, a
        known = {k.partition("/")[0] for k in self.agents} | set(self.tenants)
        if tenant not in known:
            tenant = next((t for t in sorted(known) if t != "*" and fold_name(t) == ft), tenant)
        return tenant, agent

    def tenant(self, tenant: str) -> TenantCfg:
        return self.tenants.get(tenant) or TenantCfg()

    def check(self) -> None:
        for name in ("port", "ui_port", "admission_port"):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 65535):
                raise ValueError(f"{name.replace('_', ' ')} must be a whole number from 0 to 65535 (got {v!r})")
        if self.keep_days < 0:
            raise ValueError("keep_days must be 0 (keep forever) or more")
        for name, url in self.upstreams.items():
            if "@" in urlparse(url).netloc:   # never echo it: the URL holds a password
                raise ValueError(f"upstream {name} must not contain a user name or password; "
                                 "agents' keys are sent in headers")
        if self.allow_nonlocal:
            return
        for name, url in self.upstreams.items():
            if urlparse(url).hostname not in LOCAL_HOSTS:
                raise ValueError(f"upstream {name}={url} is not local; set "
                                 "[upstreams] allow_nonlocal = true to use a real provider")


class ConfigError(ValueError):
    """A config file that can't be used, in words a person can act on (no traceback)."""


def local_url(host: str, port: int) -> str:
    """The address this machine reaches a server listening on host at: "0.0.0.0" by 127.0.0.1, "::" by [::1]
    (asyncio listens on IPv6 only there), an IPv6 address in brackets."""
    host = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "localhost": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{'[' + host + ']' if ':' in host else host}:{port}"


def load(path: str | None, *, data: bytes | None = None, **overrides) -> Config:
    """`data`: the file's content read earlier (the supervisor's copy for its processes); path names it."""
    try:
        return _load(path, data=data, **overrides)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from None
    except (ValueError, TypeError) as e:
        raise ConfigError(f"{path}: {e}" if path else str(e)) from None


# the type each plain key must have: a typo'd value is an error, not a silent default ("no" is not false)
_BOOL, _INT, _NUM, _STR = (bool,), (int,), (int, float), (str,)
SECTION_TYPES = {
    "server": {"host": _STR, "port": _INT, "db": _STR, "test_mode": _BOOL, "debug_dump_dir": _STR,
               "key_path": _STR, "key_store": _STR, "public_url": _STR, "keep_days": _NUM,
               "content_log_dir": _STR, "content_log_days": _NUM, "hang_restart_s": _NUM,
               "outbound_proxy": _STR, "provider_wait_s": _NUM},
    "ui": {"host": _STR, "port": _INT, "allowed_hosts": (list,), "tls_handled": _BOOL},
    "upstreams": {"allow_nonlocal": _BOOL},
    "subscriptions": {"enabled": _BOOL},
    "rules": {"exact_cache": _BOOL, "exact_cache_ttl_s": _NUM, "cache_markers": _BOOL, "trim": _BOOL,
              "loop_detect": _BOOL, "loop_threshold": _INT, "routing": _BOOL, "route_map": (dict,)},
    "admission": {"enabled": _BOOL, "max_wait_s": _NUM, "port": _INT},
    "updates": {"check": _STR, "url": _STR},
}


def _check_types(raw: dict) -> None:
    for sec, types in SECTION_TYPES.items():
        for k, v in raw.get(sec, {}).items():
            want = types.get(k)
            if want and (not isinstance(v, want) or (isinstance(v, bool) and bool not in want)):
                kind = {_BOOL: "true or false", _INT: "a whole number", _NUM: "a number", _STR: "text in quotes"}.get(
                    want, "a " + want[0].__name__)
                raise ValueError(f"[{sec}] {k} must be {kind}, not {v!r}")
    up = raw.get("updates", {})
    if up.get("check", "notify") not in ("auto", "notify", "off"):
        raise ValueError(f'[updates] check must be "auto", "notify" or "off", not {up["check"]!r}')
    if "url" in up and not (urlparse(up["url"]).scheme == "https" and urlparse(up["url"]).hostname
                            and "@" not in urlparse(up["url"]).netloc):
        raise ValueError('[updates] url must be an https:// address without a user name or password')
    # compared with the name in the Host header, port taken off: a port, scheme or path here never matches
    for h in raw.get("ui", {}).get("allowed_hosts", []):
        if not isinstance(h, str) or not h.strip() or any(ch in h for ch in ":/@ "):
            raise ValueError(f'[ui] allowed_hosts must list host names only, like ["warden.example.com"] '
                             f'(no port, http:// or path), not {h!r}')
    ks = raw.get("server", {}).get("key_store", "auto")
    if ks not in ("auto", "os", "file"):
        raise ValueError(f'[server] key_store must be "auto", "os" or "file", not {ks!r}')
    # TOML allows nan and inf: max_wait_s = nan stopped a proxy's event loop at its first queued request,
    # inf kept cached answers forever, and a negative wait refused every queued request at once
    for sec, k in (("server", "keep_days"), ("server", "content_log_days"), ("server", "hang_restart_s"),
                   ("rules", "exact_cache_ttl_s"), ("admission", "max_wait_s")):
        v = raw.get(sec, {}).get(k)
        if v is not None and not (math.isfinite(v) and v >= 0):
            raise ValueError(f"[{sec}] {k} must be a number, 0 or more (got {v!r})")
    pw = raw.get("server", {}).get("provider_wait_s")
    if pw is not None and not (math.isfinite(pw) and pw >= 1):
        raise ValueError(f"[server] provider_wait_s must be a number of seconds, 1 or more (got {pw!r})")
    px = raw.get("server", {}).get("outbound_proxy")
    if px is not None:
        p = urlparse(px)
        try:
            p.port
        except ValueError:
            p = None
        # never echoed: it may hold a password. aiohttp's https:// proxy support is limited; a proxy sign-in would
        # be a password stored in this file (and NTLM/Kerberos, what most company proxies ask, isn't supported)
        if (p is None or p.scheme != "http" or not p.hostname or "@" in p.netloc or p.path not in ("", "/")
                or any(c in px for c in "?#;")):     # a ?query, #fragment or ;params could carry a token (reviewer, Oct 18)
            raise ValueError('[server] outbound_proxy must be an address like "http://<proxy name>:3128" '
                             '(http://, no user name or password, no path, no ? or #)')
    for sec, k in (("server", "host"), ("server", "db"), ("ui", "host")):
        if raw.get(sec, {}).get(k) == "":     # host "" listens on every network; db "" is a throwaway database
            raise ValueError(f"[{sec}] {k} must not be empty")
    for fmt, url in raw.get("upstreams", {}).items():
        if fmt == "allow_nonlocal":
            continue
        p = urlparse(url) if isinstance(url, str) else None
        if p is None or p.scheme not in ("http", "https") or not p.hostname:
            # the value isn't echoed: it may hold a password, or be a key pasted into the wrong line
            raise ValueError(f'[upstreams] {fmt} must be an address like "http://127.0.0.1:8791"')
    # "<tenant>/<agent>", "<tenant>/*" or "*/*": any other name never matches an agent, so its limits would be
    # silently ignored. The agent part may contain "/": an X-GW-Agent header is free text ("team/bot")
    for name in raw.get("agents", {}):
        t, _, a = name.partition("/")
        if not t or not a or (t == "*" and a != "*"):
            raise ValueError(f'[agents."{name}"]: the name must be "<tenant>/<agent>", "<tenant>/*" or "*/*"')
    # names are matched ignoring case and surrounding spaces (Config.canonical): two entries that differ only in
    # those would be one agent with two sets of limits, the one applied depending on how the agent spells its name
    for sec in ("agents", "tenants"):
        seen = {}
        for name in raw.get(sec, {}):
            parts = name.partition("/")[::2] if sec == "agents" else [name]
            if any(p != p.strip() for p in parts):
                raise ValueError(f'[{sec}."{name}"]: the name has spaces at the start or end of a part')
            other = seen.setdefault(name.casefold(), name)
            if other != name:
                raise ValueError(f'[{sec}."{other}"] and [{sec}."{name}"] differ only in upper/lower case; '
                                 'names are matched ignoring case, so keep one')
    if raw.get("rules", {}).get("route_map") is not None:   # as per agent: a model name maps to a model name
        check_settings({"route_map": raw["rules"]["route_map"]}, "[rules]")
    lt = raw.get("rules", {}).get("loop_threshold", 6)
    if isinstance(lt, int) and lt < 2:
        raise ValueError(f"[rules] loop_threshold must be 2 or more, not {lt}")
    for name, t in raw.get("teams", {}).items():
        if not isinstance(t, dict):
            raise ValueError(f'[teams."{name}"] must be a section')
        unknown = set(t) - {"weight"}
        if unknown:
            raise ValueError(f'unknown setting(s) in [teams."{name}"]: {", ".join(sorted(unknown))} (only weight)')
        w = t.get("weight", 1.0)
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or w <= 0:
            raise ValueError(f'[teams."{name}"] weight must be a number above 0, not {w!r}')


def _load(path: str | None, data: bytes | None = None, **overrides) -> Config:
    raw = {}
    if path:
        if data is None:
            with open(path, "rb") as f:     # a BOM (Notepad before Windows 10 1903 adds one on save) isn't TOML
                data = f.read()
        try:
            text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
        except UnicodeDecodeError as e:     # saved as "ANSI" by an editor: a name like María in a path
            line = data[:e.start].count(b"\n") + 1
            raise ValueError(f"line {line} isn't UTF-8 text; open the file in an editor and save it again with the "
                             "UTF-8 encoding") from None
        raw = tomllib.loads(text)
    _check_sections(raw)
    _check_types(raw)
    c = Config()
    s = raw.get("server", {})
    c.host, c.port = s.get("host", c.host), s.get("port", c.port)
    c.db, c.test_mode = s.get("db", c.db), s.get("test_mode", c.test_mode)
    if "content_log_dir" in s and "debug_dump_dir" in s:
        raise ValueError("[server] has both content_log_dir and debug_dump_dir (its old name): keep one")
    c.debug_dump_dir = s.get("content_log_dir", s.get("debug_dump_dir")) or None
    if c.debug_dump_dir and path and not os.path.isabs(c.debug_dump_dir) and not c.debug_dump_dir.startswith("~"):
        # inside the settings file's folder (the data folder), not wherever Warden was started from: a Windows
        # service starts in C:\Windows\System32 (audit F-007)
        c.debug_dump_dir = os.path.join(os.path.dirname(os.path.abspath(path)), c.debug_dump_dir)
    c.content_log_days = float(s.get("content_log_days", c.content_log_days))
    c.key_path = s.get("key_path")
    c.key_store = s.get("key_store", c.key_store)
    c.public_url = s.get("public_url")
    c.keep_days = float(s.get("keep_days", c.keep_days))
    c.hang_restart_s = float(s.get("hang_restart_s", c.hang_restart_s))
    c.outbound_proxy = s.get("outbound_proxy") or None
    c.provider_wait_s = float(s["provider_wait_s"]) if "provider_wait_s" in s else None
    ui = raw.get("ui", {})
    c.ui_host, c.ui_port = ui.get("host", c.ui_host), ui.get("port", c.ui_port)
    c.ui_allowed_hosts = [str(h).lower() for h in ui.get("allowed_hosts", [])]
    c.ui_tls_handled = bool(ui.get("tls_handled", False))
    u = raw.get("upstreams", {})
    # the request's path (/v1/...) is appended: an address ending in "/" sent every request to //v1/... (a 404)
    c.upstreams = {fmt: u.get(fmt, c.upstreams[fmt]).rstrip("/") for fmt in _formats()}
    c.allow_nonlocal = u.get("allow_nonlocal", False)
    # settings files written before 1.1 have real anthropic/openai addresses and no google line, so Google-format
    # requests without a connection went to the test stand-in's 127.0.0.1:8791 (1.1 #22). A file naming a real
    # provider's own address gets the real address for each such later format it leaves out; a test file whose formats point
    # at a local stand-in keeps the local default, so no test traffic goes to a real provider
    from .providers import LATE_UPSTREAMS, SHIPPED_UPSTREAMS as real
    if c.allow_nonlocal and any(k in u and c.upstreams[k] == real[k] for k in real.keys() - set(LATE_UPSTREAMS)):
        for k in LATE_UPSTREAMS:
            if k not in u:
                c.upstreams[k] = real[k]
    c.allow_subscriptions = bool(raw.get("subscriptions", {}).get("enabled", False))
    r = raw.get("rules", {})
    for k in ("exact_cache", "exact_cache_ttl_s", "cache_markers", "trim", "loop_detect",
              "loop_threshold", "routing"):
        if k in r:
            setattr(c, k, r[k])
    c.route_map.update(r.get("route_map", {}))
    for name, a in raw.get("agents", {}).items():
        c.agents[name] = _build(AgentCfg, a, f'[agents."{name}"]')
    adm = raw.get("admission", {})
    up_raw = raw.get("updates", {})
    c.admission = adm.get("enabled", c.admission)
    c.admission_max_wait_s = float(adm.get("max_wait_s", c.admission_max_wait_s))
    c.admission_port = adm.get("port", c.admission_port)
    c.updates_check = up_raw.get("check", c.updates_check)
    c.updates_url = up_raw.get("url")
    for name, t in raw.get("teams", {}).items():
        c.team_weights[name] = float(t.get("weight", 1.0))
    for name, t in raw.get("tenants", {}).items():
        c.tenants[name] = _build(TenantCfg, t, f'[tenants."{name}"]')
    if "machine" in raw:
        c.machine = _build(TenantCfg, raw["machine"], "[machine]")
    for k, v in overrides.items():
        setattr(c, k, v)
    c.check()
    return c
