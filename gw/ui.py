# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Admin UI: connections (API keys, subscriptions), agents (where to aim them,
limits), the on/off switch, and a live dashboard.

Served on its own port (default 127.0.0.1:8780), separate from the proxy.
Protected by an admin password, set on first run through a one-time setup link
(gw/setup.py). Sessions are bearer tokens the page keeps in localStorage and sends
in the Authorization header, never cookies: browsers send cookies to every port
on 127.0.0.1, so any other local program the user opened could have used them
(docs/design-dashboard-signin.md). Every change also needs the X-GW-UI header,
which other sites cannot send (CSRF protection). Stored API keys are never
returned by any endpoint.
"""
import asyncio
import dataclasses
import functools
import hashlib
import hmac
import ipaddress
import math
import itertools
import json
import os
import re
import secrets
import socket
import sys
import sqlite3
import threading
import time

from aiohttp import web
from yarl import URL

from . import config as config_mod, setup as setup_mod
from . import features, httpserver, providers
from . import alerts as alerts_mod, contentlog, db as dbm, settingscopy, updatecheck, updater, updater_win, warden
from . import fieldresets, loosen, stops
from .fieldresets import FieldResets
from .fleetalerts import FleetAlerts
from .rollup import Period, Rollup
from .registry import (BASE_FIELDS, KINDS, LIMIT_FIELDS, PROVIDERS, TOTAL_FIELDS, UNKNOWN_FIELDS, Agent, Registry,
                       RegistryError, total_cfg)
from .guard import event_words, reservation_warnings, rule_kind
from .names import quoted
from .store import window as usage_window
from .vault import check_password, hash_password, password_outdated, token_hash

STATIC = os.path.join(os.path.dirname(__file__), "static")
SESSION_COOKIE = "gw_session"    # the cookie sessions of versions before the bearer token: deleted when seen
SESSION_TTL = 12 * 3600
OPEN = {"/api/session", "/api/setup", "/api/login"}
TICKETED = {"/api/export.csv"}   # plain links (a download): a single-use ticket instead of the header
TICKET_TTL = 60.0
TOK = "input + cache_read + cache_write + output"
# rows the live counts and charts show: model requests, and refused or failed pass-through calls (model '-',
# e.g. a blocked file upload, an unreachable provider), as the events list does; answered pass-through calls
# (model lists, file downloads) are left out
SHOWN = "(model != '-' OR status != 200)"
API_BILLED = "COALESCE(billing,'api')='api'"
# a request the provider or the network failed: not Warden's refusals, the agent hanging up (499) or Warden's 426
PROVIDER_ERR = ("(status >= 400 AND status NOT IN (426, 499) AND COALESCE(rules,'') NOT LIKE '%blocked:%' "
                "AND COALESCE(rules,'') NOT LIKE '%loop_halt%')")
FLEET_VIEW_FROM = 10    # agents: above this many the dashboard shows the fleet view (initech, Nov 1; 10 since his Nov 10 flight note 5)
FLEET_ROWS = 8          # rows per box; the rest is "+N more"
FLEET_SNAPS = 12        # snapshots kept for the groups' lists (the page asks for the one its title counted)
# provider errors that put an agent in the yellow box, and the window they count in: any error in the last 15 minutes,
# until 15 error-free minutes pass (the initech's test-Warden walkthrough, Nov 12, note 12: green means all good, so the green
# line never shows an error count; it was 3 errors in 10 minutes, and a single error stayed green)
REPEATED_ERRORS = 1
ERROR_WINDOW = 900
# "running normally" means working now: a request in flight or one in the last ACTIVE_S seconds; a connected agent
# with nothing that recent is idle (the initech's Nov 12 notes, D: "13 = 3 stopped + 10 running normally" while 0 were busy).
# The same window as the Active AI Agents tab's "active" (app.js ACTIVE_S)
ACTIVE_S = 60


def _db_file(conn) -> str | None:
    """The file behind a database connection (None: in memory, or unknown)."""
    try:
        return conn.execute("PRAGMA database_list").fetchone()[2] or None
    except Exception:
        return None


def fmt_tokens(n: int) -> str:
    """12,345 -> '12.3k', as the dashboard shows tokens."""
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e3 else str(int(n))


def explain_failure(status: int, err: str | None, quote: bool = True) -> str:
    """The log's short error note for a failed request, as a plain-English sentence with what to do."""
    err = err or ""
    if err.startswith(("blocked: ", "halted: ")):
        return "Gorilla Warden " + ("blocked it: " if err.startswith("blocked") else "stopped the job: ") \
            + err.split(": ", 1)[1] + "."
    if err.startswith("unfinished: "):
        return ("Gorilla Warden stopped (a crash, a kill or a power cut) before the answer ended. The request is "
                "counted at its estimate, since the provider may have billed it; the agent saw the connection drop.")
    if err == "agent closed the connection":
        return "the agent hung up before the answer came back."
    if err == "agent closed the connection while held in the queue":
        return ("the agent hung up while Gorilla Warden held the request back to keep within the provider's rate "
                "limit (shared fairly between teams); it wasn't sent. If this happens often, the team needs a larger "
                "share or the account a higher provider limit.")
    if err.startswith("upstream connection error"):
        if "Timeout" in err:
            return "the provider didn't answer in time. Try again; it may be overloaded."
        if "Connector" in err:
            return "Gorilla Warden couldn't connect to the provider. Check the provider's server address (Add/Remove Provider)."
        return "the provider closed the connection before answering. Try again."
    if err.startswith("upstream stream ended before"):
        return ("the provider stopped sending in the middle of the answer, so the agent got only part of it. "
                "Try again; it may be overloaded.")
    said = ""
    if quote and err.startswith("upstream ") and ": " in err:     # "upstream 400: <the provider's own reason>"
        said = f' The provider said: "{err.split(": ", 1)[1]}"'
    return {401: "the provider refused the API key. Check the key under Add/Remove AI Agent, Provider keys.",
            403: "the provider says this key isn't allowed to do that (no access to the model, or no credit).",
            404: "the provider doesn't know that address or model. Check the model name and the provider's server address.",
            429: ("the provider's limit on how much this account may send was reached. Wait a moment, or check the "
                  "account's limits on the provider's website."),
            400: "the provider refused the request as wrong.",
            }.get(status, "the provider returned an error; the agent shows its exact reason." if status >= 500
                  else "the agent shows the exact reason.") \
        + (said or (" The agent shows the provider's exact reason." if status == 400 else ""))

# the logged-usage refusal's words (guard.describe_budget): "a (owner initech) used 445 tokens in the last hour (the limit
# is 700); this request may use up to 600 more" (or "... used $1.20 in the last 24 hours (the limit is $2.00); ... may
# cost up to $0.90"). Before Nov 18 (old rows stay in the database): "agent initech/a ... (limit 700)", "owner initech (all its
# agents)"; now "a", "a (owner initech)", "all of owner initech's agents together"
_Q = r'"[^"]*"'      # a name in quotes (gw/names.py, since Nov 26); older rows have it bare
_NAME = r'(?:' + _Q + r'|[\w.-]+)(?: \(owner (?:' + _Q + r'|[\w.-]+)\))?'      # an agent as gw/guard.py agent_label names it
_BUDGET = re.compile(r"(?P<who>agent \S+|owner \S+ \(all its agents\)|all of owner (?:" + _Q + r"|\S+?)'s agents together|"
                     r"all agents on this computer|job (?:" + _Q + r"|\S+) of (?:agent \S+|" + _NAME + r")|" + _NAME + r") "
                     r"used (?P<used>\$?[\d,.]+)(?P<tok> tokens)?(?: in (?P<span>the last hour|the last 24 hours))? "
                     r"\((?:the limit is|limit) (?P<cap>\$?[\d,.]+)\)"
                     r"(?:; this request may (?:use|cost) up to (?P<req>\$?[\d,.]+))?")
_PER = {"the last hour": " an hour", "the last 24 hours": " a day", None: " for this job"}
# a request bigger than the whole limit (proxy: "on its own it could use more than the 1-hour limit of a (owner initech)
# allows (limit 10 tokens; this request could use up to 128 tokens, $0.0011, counting ..."; before Nov 18: "this
# request alone may cost more than the 1-hour limit of agent initech/a allows (...; this request may use up to ...")
_TOO_BIG = re.compile(r"(?:alone may cost|on its own it could use) more than the (?:(?P<span>1-hour|24-hour) )?limit "
                      r"(?:of|for) (?P<who>.+?) allows \(limit (?P<cap>[^;]+); this request (?:may|could) use up to "
                      r"(?P<tok>[\d,]+) tokens, (?P<usd>\$[\d.]+)")
_SPAN = {"1-hour": "the last hour", "24-hour": "the last 24 hours", None: None}


def _whose(name: str, who: str) -> str:
    if who.startswith("all agents"):
        return "all agents on this computer together"
    name = name if name.startswith('"') else quoted(name)      # inside a sentence (gw/names.py, Nov 26)
    if who.startswith("job "):
        return f"this job of {name}"
    owner = re.fullmatch(r"(?:all of )?owner (" + _Q + r"|\S+?)(?:'s agents together| \(all its agents\))", who)
    if owner:
        return f"owner {owner[1] if owner[1].startswith(chr(34)) else quoted(owner[1])}'s agents together"
    return name


def limit_words(name: str, reason: str) -> str | None:
    """A limit refusal or warning as a person says it: "test1 is limited to 10 tokens an hour (used 0), and this
    request could use up to 42", or None when the reason isn't a usage limit."""
    m = _BUDGET.search(reason or "")
    big = None if m else _TOO_BIG.search(reason or "")
    if big:
        who = big["who"]
        cap = big["cap"].split(" and ")[0]
        req = f"{big['tok']} tokens" if cap.endswith(" tokens") else big["usd"]
        whose = _whose(name, who)
        return (f"{whose} {'are' if whose.endswith('together') else 'is'} limited to {cap}"
                f"{_PER.get(_SPAN[big['span']], '')}, and this request could use up to {req}")
    if not m:
        return None
    unit = " tokens" if m["tok"] else ""
    who = m["who"]
    whose = _whose(name, who)
    verb = "are" if whose.endswith("together") else "is"
    head = f"{whose} {verb} limited to {m['cap']}{unit}{_PER.get(m['span'], '')}"
    if m["req"] is None:      # a warning after the answer: what was used
        return f"{head} and {'have' if verb == 'are' else 'has'} used {m['used']}{unit}"
    used = "" if m["used"].strip("$0.,") == "" else f" (used {m['used']}{unit} so far)"
    return f"{head}{used}, and this request could use up to {m['req']}{unit}"


def check_words(name: str, n: int, model: str, status: int, err: str | None, rules: str) -> tuple[str, str | None]:
    """How to connect's result line (the initech's 0.6.3 install check, note a): plain English, no HTTP status or setting
    names, and which limit it was ("agent": the dialog offers the agent's Settings; "all": Limits for all agents;
    None)."""
    err = err or ""
    reqs = f"{n} request{'s' if n != 1 else ''}"
    where = lambda w: "all" if w.startswith(("all agents", "owner ")) else "agent"
    fix = {"agent": "Settings", "all": "Limits, Limits for all agents"}
    if status == 200:
        warned = limit_words(name, err.removeprefix("warned: ")) if err.startswith("warned: ") else None
        if warned:
            return (f"Connected: {reqs} tracked, last one answered by {model}. Over the limit: {warned}. It is set to "
                    f"warn only, so it kept going. Change it in {fix[where(warned)]}.", where(warned))
        return f"Connected: {reqs} tracked, last one answered by {model}.", None
    if err.startswith(("blocked: ", "halted: ")):
        why = err.split(": ", 1)[1]
        words = limit_words(name, why)
        if words:
            return (f"Blocked: {words}. Raise the limit in {fix[where(words)]} if you meant to allow it.", where(words))
        if err.startswith("halted: "):
            return f"Stopped: Gorilla Warden stopped a job of {quoted(name)}: {why}.", "agent"
        return f"Blocked: Gorilla Warden didn't send the request of {quoted(name)}: {why}.", "agent"
    return (f"{quoted(name)} reached Gorilla Warden, but its last request didn't go through: "
            f"{explain_failure(status, err, quote=False)}", None)


# Programs on this computer, on a Linux/macOS system install (initech, Nov 17); each row says "Connect from the ape icon",
# with the terminal command on its own small line under this (gw/static/app.js trayLinks)
SYSTEM_CONNECT_TEXT = ("On Mac and Linux, Gorilla Warden runs in its own protected account, so programs are connected "
                       "from the ape icon (near the clock, or in the Mac menu bar): click it, choose Connect, then the "
                       "program.")


def console_user(path: str = "/dev/console", getpw=None) -> str:
    """macOS: the user signed in at the screen (the owner of /dev/console), "" when nobody is (root's: the login
    window). Update now's hand-off there: the service can't see who owns a browser's connection on a Mac."""
    import pwd
    try:
        uid = os.stat(path).st_uid
        return "" if uid == 0 else (getpw or pwd.getpwuid)(uid).pw_name
    except (OSError, KeyError):
        return ""


# the shared limit checker (gw/admission.py) down: each proxy keeps to its own share (1/workers) of limits and of what's
# left of budgets, so agents may be stopped early, never let past a limit (initech, Nov 18: S21)
ADMISSION_DOWN = ("Part of Gorilla Warden has stopped answering. Limits still apply, but agents may be stopped a little "
                  "early until it's back. If this lasts more than a few minutes, restart your computer.")

_STORAGE_STEP = {"the disk is full": "Free some disk space.",
                 "the database file or its folder is read-only": "Ask whoever set up this computer to make Gorilla "
                                                                 "Warden's folder writable.",
                 "another program is keeping it locked": "Close any backup or database program using it."}


def storage_words(err: str | None) -> str:
    """The storage alert (gw/store.py storage_problem's "can't write the usage database <path>: <why>"): the cause and
    what to do first, the file's path on the Advanced line (initech, Nov 18: S23; was clipped at 80 characters, so the
    path hid the cause)."""
    head = "Gorilla Warden can't save its usage history"
    tail = "Agents keep working and their limits still apply, but their usage isn't being saved."
    rest = str(err or "").removeprefix("can't write the usage database ")
    path, sep, why = rest.partition(": ")
    if not sep:
        return f"{head}. {tail}" + (f"\nAdvanced: {rest}" if rest else "")
    step = next((v for k, v in _STORAGE_STEP.items() if why.startswith(k)), None)
    if step is None and why.startswith("the database file is damaged"):
        return f"{head}: {why}.\nAdvanced: {path}"
    if step is None:
        return f"{head}. {tail} Try again later; if it keeps happening, use Report a bug.\nAdvanced: {path}: {why}"
    return f"{head}: {why.split(' (')[0]}. {tail} {step}\nAdvanced: {path}"


# a build without subscriptions (release builds): sign-ins wait for the providers (initech, Nov 18)
NO_SUBSCRIPTIONS = "Function Awaiting Providers' Approval. Use an API key for now: add the agent with an API key."

# the page before setup on the macOS system install: the password is chosen in root's dialog (gw/admin.py
# password_dialog), never through a setup link an agent running as the user could read (initech, Nov 18, answer 3a)
MAC_SETUP_HINT = ("Click the ape icon in the menu bar and choose Set dashboard password. It asks for this Mac's "
                  "administrator password first. In Terminal instead: sudo /Library/GorillaWarden/app/gorilla-warden "
                  "admin reset-password --type-password")


def peer_user(port: int, ip: str, proc: str = "/proc/net") -> str | None:
    """Linux: the name of the user whose process holds this side of a loopback TCP connection to us (the tray's
    POST /local/programs), from /proc/net/tcp(6); "" when it isn't there. None where there's no /proc (macOS)."""
    import pwd
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    want = []
    for addr, name in ((a, "tcp6" if a.version == 6 else "tcp"),) + (
            ((ipaddress.IPv6Address("::ffff:" + ip), "tcp6"),) if a.version == 4 else ()):
        b = addr.packed
        want.append((name, "".join(b[i:i + 4][::-1].hex().upper() for i in range(0, len(b), 4)) + f":{port:04X}"))
    seen = False
    for name, local in want:
        try:
            with open(os.path.join(proc, name), encoding="ascii") as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        seen = True
        for row in rows:
            col = row.split()
            if len(col) > 7 and col[1] == local and col[3] == "01":     # 01: established
                try:
                    return pwd.getpwuid(int(col[7])).pw_name
                except (KeyError, ValueError):
                    return ""
    return "" if seen else None


def host_name(hostport: str) -> str:
    """'Host'/'Origin' authority without the port, lower case ('[::1]:8780' -> '::1')."""
    h = hostport.strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def _loopback(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback



def _get_on_limit(cfg):
    return cfg.get("on_limit") if isinstance(cfg, dict) else getattr(cfg, "on_limit", None)


def known_limits_version(items) -> str:
    """The Known limits' version: the first 16 hex digits of the SHA-256 of their items, one per line."""
    return hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()[:16]

class UI:
    def __init__(self, cfg: config_mod.Config, registry: Registry, hub=None):
        self.cfg, self.reg, self.hub = cfg, registry, hub
        self._login_lock = asyncio.Lock()
        self._login_waiting = 0
        self._login_fails: dict[str, list[float]] = {}   # client address -> failed login times (last minute)
        self._tickets: dict[str, tuple[float, str]] = {}    # export ticket hash -> (expires, query)
        self.relay_secret = os.environ.get("GW_RELAY_SECRET", "")
        self._tl = threading.local()      # a worker thread's own connection while it runs dashboard queries
        self._shared: dict = {}           # key -> in-flight off-loop query, shared by tabs asking at once
        self.db = sqlite3.connect(cfg.db, timeout=10, isolation_level=None, check_same_thread=False)
        self._sv_cache = {}
        # the dashboard's totals since midnight and over the last 5 h, kept between polls (gw/rollup.py)
        today = "model != '-'"
        self._roll_billing = Rollup(["tenant", "agent", "COALESCE(billing,'api')"], [("MAX(fmt)", "max"), ("MAX(ts)", "max")],
                                    today)
        self._roll_today = Rollup(["tenant", "agent"], [
            (f"SUM(CASE WHEN {today} AND {API_BILLED} THEN cost_usd END)", "sum"),
            (f"SUM(CASE WHEN {today} THEN {TOK} END)", "sum"), (f"MAX(CASE WHEN {today} THEN ts END)", "max"),
            (f"MAX(CASE WHEN {today} AND status=200 AND priced=0 AND {API_BILLED} THEN 1 END)", "max"),
            ("SUM(CASE WHEN status=200 THEN baseline_usd - cost_usd END)", "sum"),
            ("SUM(CASE WHEN status!=200 AND (rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%') "
             "THEN MAX(baseline_usd - cost_usd, 0) END)", "sum")])
        # Active AI Agents (initech, Nov 12): each agent's model today (the one it asked for last) and today's spend per
        # model, same filters as _roll_today (read-only, from the request log)
        self._roll_models = Rollup(["tenant", "agent", "model"], [
            (f"SUM(CASE WHEN {API_BILLED} THEN cost_usd END)", "sum"), ("MAX(ts)", "max")], today)
        # this month before today, counted once (gw/rollup.py Period); today's part is _roll_today's spend, same filter
        self._roll_month = Period(["tenant", "agent"], [(f"SUM(CASE WHEN {API_BILLED} THEN cost_usd END)", "sum")], today)
        self._roll_hours = Rollup(["CAST(ts / 3600 AS INT)"], [
            (f"SUM(CASE WHEN {API_BILLED} THEN cost_usd END)", "sum"),
            ("SUM(CASE WHEN status=200 THEN baseline_usd - cost_usd END)", "sum")], today)
        self._roll_5h = Rollup(["tenant", "agent"], [(f"SUM({TOK})", "sum"),
                                                     (f"SUM(CASE WHEN {API_BILLED} THEN cost_usd END)", "sum")], today)
        self._roll_tiles = Rollup([], [
            (f"SUM({TOK})", "sum"), (f"SUM(CASE WHEN COALESCE(billing,'api')='api' THEN cost_usd END)", "sum"),
            (f"SUM(CASE WHEN billing='subscription' THEN {TOK} END)", "sum"), ("COUNT(*)", "sum"),
            ("SUM(rules LIKE '%limit_warn:%' OR rules LIKE '%near_limit%')", "sum"), ("SUM(rules LIKE '%blocked:%')", "sum"),
            ("SUM(rules LIKE '%loop_halt%')", "sum"), ("SUM(CASE WHEN status=200 THEN baseline_usd - cost_usd END)", "sum")],
            SHOWN)
        self.db.execute("PRAGMA busy_timeout=10000")
        try:        # read first: creating it needs the write lock, and another program's lock must not stop the start
            self.db.execute("SELECT 1 FROM ui_sessions LIMIT 1").fetchall()
        except sqlite3.OperationalError:
            self.db.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
        if registry.get_setting("sessions") != "bearer":
            # sessions made as cookies may sit in another local program's hands (they were sent to every port):
            # once, at the first start of this version, everyone signs in again
            self.db.execute("DELETE FROM ui_sessions")
            registry.set_setting("sessions", "bearer")
        # shared admission process (supervisor setup): checked every 2 s so the dashboard can warn while it's down
        from . import limits as limits_mod
        self.limits = limits_mod.UNLIMITED
        self.admission_url = os.environ.get("GW_ADMISSION")
        self.admission = {"configured": bool(self.admission_url), "up": True, "since": None}
        from .alertmail import Mailer
        # sender set by gw.app (real runs only, not tests); kept across restarts next to the dashboard's settings
        self.alerts = alerts_mod.AlertBook(registry, db=_db_file(getattr(registry, "db", None)))
        self.alerts.mailer = Mailer(registry, machine=lambda: warden.info(self.db)["machine"])
        self._mail_testing = False
        # Linux/macOS system install: each user's tray's programs list (POST /local/programs), user -> (time, report)
        self._sys_reports: dict[str, tuple[float, dict]] = {}
        # the fleet view's alert list (initech, Nov 2: the Agent Alert System, listed until acknowledged; gw/fleetalerts.py)
        self.fleet_alerts = FleetAlerts(db=_db_file(getattr(registry, "db", None)))
        # the tiles' and flow figures' ↺ resets (initech, Nov 4, round 2): display only (gw/fieldresets.py)
        self.field_resets = FieldResets(registry)
        if hub is not None:
            hub.listeners.append(self.alerts.on_event)
            hub.listeners.append(self.fleet_alerts.on_event)

    @property
    def db(self) -> sqlite3.Connection:
        """The UI's connection; inside _off_loop, the worker thread's own (a long read on the shared one would
        hold SQLite's connection mutex, so the loop's own small queries would wait for it)."""
        return getattr(self._tl, "db", None) or self._db

    @db.setter
    def db(self, c: sqlite3.Connection):
        self._db = c

    def _on_own_conn(self, fn, *args):
        con = dbm.connect(self.cfg.db)
        self._tl.db = con
        try:
            with self.reg.own_conn():     # and the registry's reads too (agents, connections, mode, settings)
                return fn(*args)
        finally:
            self._tl.db = None
            con.close()

    async def _off_loop(self, key: str, fn, *args):
        """Run the dashboard's heavy reads (fn) in a thread on a connection of its own, as the CSV export and
        the savings box do: 1M requests a day take seconds and would stall every other request and live event.
        Callers asking for the same key while one runs share its answer, so many open tabs don't pile up."""
        fut = self._shared.get(key)
        if fut is None:
            fut = asyncio.ensure_future(asyncio.to_thread(self._on_own_conn, fn, *args))
            self._shared[key] = fut
            fut.add_done_callback(lambda f: self._shared.pop(key, None) if self._shared.get(key) is f else None)
        return await asyncio.shield(fut)

    def store_counts(self, now: float | None = None) -> tuple[int, int]:
        """Active agents and teams: a request in the last 30 days (gw/limits.py)."""
        try:
            r = self.db.execute("SELECT COUNT(*), COUNT(DISTINCT tenant || '/' || team) FROM agents_seen "
                                "WHERE last_ts > ?", ((now or time.time()) - 30 * 86400,)).fetchone()
            return r[0], r[1]
        except sqlite3.OperationalError:      # log tables not created yet
            return 0, 0

    def monitored_count(self, since: float) -> int:
        """The agents the Agent Alert System counts (flow_data): every registered agent, plus any other agent that
        sent a request since `since` (local midnight), so the top tile and the AAS header show the same total
        (initech, Nov 5: the tile's 997 "active, last 30 days" read against the header's 1,000)."""
        keys = {(a.tenant, a.name) for a in self.reg.agents()}
        try:
            keys.update(self.db.execute("SELECT tenant, agent FROM agents_seen WHERE last_ts > ?", (since,)).fetchall())
        except sqlite3.OperationalError:      # log tables not created yet
            pass
        return len(keys)

    def agents_seen(self, now: float | None = None) -> dict:
        """(tenant, agent) -> its latest request in the last 30 days."""
        try:
            return {(t, a): ts for t, a, ts in self.db.execute(
                "SELECT tenant, agent, last_ts FROM agents_seen WHERE last_ts > ?", ((now or time.time()) - 30 * 86400,))}
        except sqlite3.OperationalError:      # log tables not created yet
            return {}

    async def watch_admission(self, app):
        if not self.admission_url:
            return
        import aiohttp
        from .admission import AdmissionClient

        async def loop():
            async with aiohttp.ClientSession() as s:
                adm = AdmissionClient(self.admission_url, self.relay_secret, s)
                while True:
                    try:
                        up = await adm.ping()     # signed; only the real admission process's answer counts
                    except Exception:
                        up = False
                    if up != self.admission["up"]:
                        self.admission.update(up=up, since=None if up else time.time())
                    await asyncio.sleep(2.0)
        app["admission_watch"] = asyncio.ensure_future(loop())

    ADMISSION_ALERT_S = 10.0     # a restart takes 0.2 s: alert only for an outage that lasts

    def check_health(self, now: float | None = None) -> None:
        """Warden problems the dashboard warns about, as alerts (once when each starts)."""
        now = now or time.time()
        adm = self.admission
        self.alerts.problem("admission", bool(adm["configured"] and not adm["up"] and adm["since"]
                                              and now - adm["since"] >= self.ADMISSION_ALERT_S),
                            ADMISSION_DOWN)
        warn = config_mod.exposure_warning(self.cfg)
        self.alerts.problem("exposed", bool(warn), (warn or "").removeprefix("Warning: "))   # once per start
        st = self.hub.storage_trouble() if self.hub else None
        self.alerts.problem("storage", bool(st), storage_words(st.get("error") if st else None))

    async def watch_health(self, app):
        async def loop():
            while True:
                await asyncio.sleep(5.0)
                try:
                    self.check_health()
                except Exception:
                    pass
        app["health_watch"] = asyncio.ensure_future(loop())

        async def stop(_app):
            app["health_watch"].cancel()
        app.on_cleanup.append(stop)

    def _alerts(self) -> dict:
        from . import alertmail
        return {"settings": self.alerts.settings(), "kinds": list(alerts_mod.KINDS),
                "email": {**alertmail.load(self.reg), "status": self.alerts.mailer.status},
                "desktop_here": self.alerts.sender is not None, "tray": os.name == "nt",
                "container": bool(os.environ.get("GW_CONTAINER"))}

    async def get_alerts(self, request):
        return web.json_response({**self._alerts(), "recent": self.alerts.recent(50), "boot": self.alerts.boot,
                                  "light": self.light()})

    async def get_alert(self, request):
        """One alert's details (the dashboard's #alert/<id> link); opening it acknowledges up to it."""
        a = self.alerts.get(int(request.match_info["id"]))
        if a is None:
            return web.json_response({"error": "This alert is no longer kept (only the last 100 are)."}, status=404)
        self.alerts.ack(a["id"])
        return web.json_response({"alert": a, "light": self.light()})

    def light(self) -> dict:
        """The caution light: the alert book's (gw/alerts.py), and lit while the Agent Alert System lists entries not
        yet acknowledged (initech, Nov 4): red for STOPPED, yellow for CAUTION, also once their condition is over; it goes
        back to "All clear" when they are acknowledged. "fleet": those counts."""
        v, f = self.alerts.light(), self.fleet_alerts.unacked()
        lvl = "warning" if f["red"] else "caution" if f["yellow"] else "ok"
        if alerts_mod.RANK[lvl] > alerts_mod.RANK[v["level"]]:
            v["level"] = lvl
        v["count"] += f["red"] + f["yellow"]
        v["fleet"] = f
        v["mode"] = self.reg.mode()      # the tray's status line: Armed or Disarmed (the initech's review 8, note 7d)
        v["blink"] = self.alerts.settings().get("blink", True)     # "Blink on new warnings" (note 8)
        return v

    async def ack_fleet(self, request):
        """The fleet view's Acknowledge ({"ids": [entry ids]}) and Acknowledge all ({"all": true})."""
        d = await request.json() if request.can_read_body else {}
        if not isinstance(d, dict):
            raise RegistryError("expected {\"ids\": [...]} or {\"all\": true}")
        if d.get("all") is True:
            ids = None
            # the header light's own alerts too, up to the newest now, so Acknowledge all leaves the light on
            # "All clear" as the boxes read (builder proposal, Nov 11; was: one more click on the light)
            self.alerts.ack()
        elif isinstance(d.get("ids"), list) and d["ids"] and all(type(i) is int for i in d["ids"]):
            ids = set(d["ids"])
        else:
            raise RegistryError("expected {\"ids\": [...]} or {\"all\": true}")
        # the light with it, as Reset: the dashboard draws it at once (an older snapshot in flight is then dropped)
        who = self._ack_who(ids)
        n = self.fleet_alerts.ack(ids)
        if ids is not None and not any(self.fleet_alerts.unacked().values()):
            # the last one acknowledged one by one (the badge's Acknowledge, the initech's review 4 note 3): the light's own
            # alerts about the same stops go with it, as Acknowledge all does, so the light reads "All clear"
            self.alerts.ack()
        self._note_action("ack", n, who, "Acknowledge all" if ids is None else "Acknowledge")
        return web.json_response({"acknowledged": n, "light": self.light()})

    def _ack_who(self, ids) -> set:
        """The agents of the entries an Acknowledge is about to acknowledge (all listed ones when ids is None)."""
        with self.fleet_alerts.lock:
            return {e["agent"] for e in self.fleet_alerts.items.values()
                    if e["acked_ts"] is None and (ids is None or e["id"] in ids)}

    def _note_action(self, action: str, n: int, who: set, how: str) -> None:
        """Acknowledge and Reset All in the Limit events list's "My actions" (initech, Nov 12 evening). One row per
        click: the agent's when it was about one agent, else all agents. Display only: no stop ends here."""
        if action == "ack":
            if not n:
                return                  # nothing was waiting: nothing happened
            text = f"{how}: {n} alert{'' if n == 1 else 's'}"
        else:
            text = "Reset All: cleared every alert from the list, acknowledged or not, and its counts"
        tenant, _, agent = (next(iter(who)).rpartition("/") if len(who) == 1 else ("", "", ""))
        try:
            self.reg.record_action(tenant, agent, action, text)
        except sqlite3.OperationalError:       # busy: the action itself is done; its line in the list is lost
            pass

    async def known_limits(self, request):
        """The Known limits the user last accepted (the initech's review 8, note 2): when, which version and its items, so the
        page can show what changed since."""
        try:
            rec = json.loads(self.reg.get_setting("known_limits_accepted") or "null")
        except ValueError:
            rec = None
        return web.json_response({"accepted": rec if isinstance(rec, dict) else None})

    async def known_limits_accept(self, request):
        """"I understand" on the Known limits shown at sign-in: records when, the version (a hash of the items shown)
        and the items themselves, and the app version. The page sends the items it showed."""
        from .updatecheck import current_version
        d = await request.json() if request.can_read_body else {}
        items = d.get("items") if isinstance(d, dict) else None
        if (not isinstance(items, list) or not 0 < len(items) <= 60
                or not all(isinstance(i, str) and 0 < len(i) <= 4000 for i in items)):
            raise RegistryError("the Known limits weren't sent")
        rec = {"ts": time.time(), "version": known_limits_version(items), "items": items, "app": current_version()}
        self.reg.set_setting("known_limits_accepted", json.dumps(rec))
        return web.json_response({"accepted": rec})

    async def reset_field(self, request):
        """One field's ↺ (initech, Nov 4, round 2; confirmed in the browser first): it counts from now on. Display only:
        no usage row, spend total or limit changes (gw/fieldresets.py)."""
        d = await request.json() if request.can_read_body else {}
        field = d.get("field") if isinstance(d, dict) else None
        if field not in fieldresets.FIELDS:
            raise RegistryError("unknown field")
        if field not in self.field_resets.raw:      # not shown since the start: read it first
            await self._off_loop("live", self.live_data, None, self._live_snap())
            await self._off_loop("flow", self.flow_data, None, self._flow_snap())
        if not self.field_resets.reset(field, time.time()):
            raise RegistryError("that figure isn't known yet; try again in a few seconds")
        return web.json_response({"field": field, "since": time.time()})

    async def reset_fleet(self, request):
        """The Agent Alert System's Reset (initech, Nov 4; confirmed in the browser first): both boxes, their counts and
        Recall emptied. Display only: no usage row, spend total or limit changes, so no agent gets a fresh budget."""
        self.fleet_alerts.reset()
        self._note_action("reset", 0, set(), "Reset All")
        return web.json_response({"reset": True, "light": self.light()})

    # ------------------------------------------------------------ Resume and Release (initech, Nov 12; gw/stops.py)
    @staticmethod
    async def _who(request) -> tuple[dict, str, str]:
        d = await request.json() if request.can_read_body else {}
        if not isinstance(d, dict) or not isinstance(d.get("tenant"), str) or not isinstance(d.get("agent"), str):
            raise RegistryError("expected {\"tenant\": ..., \"agent\": ...}")
        return d, d["tenant"], d["agent"]

    def _stop_now(self, tenant: str, agent: str, now: float | None = None) -> dict | None:
        now = now or time.time()
        stop = stops.latest_stop(self.db, tenant, agent, now)
        return stops.describe(self.db, self.reg, self.cfg, tenant, agent, stop, now) if stop else None

    async def agent_stop(self, request):
        """What stopped an agent, with fresh numbers, for the Resume or Release pop-up: {"stop": {...} or null}."""
        tenant, agent = request.query.get("tenant", ""), request.query.get("agent", "")
        return web.json_response({"stop": await asyncio.to_thread(self._on_own_conn, self._stop_now, tenant, agent)})

    def _acted(self, tenant: str, agent: str, action: str, text: str, kinds: tuple, memory=None) -> None:
        now = time.time()
        self.reg.record_action(tenant, agent, action, text, memory, now=now)
        key = f"{tenant}/{agent}"
        self.fleet_alerts.resolved(key, kinds, now)
        if self.hub is not None:
            self.hub.publish({"type": "user_action", "agent": key, "action": action, "reason": text, "ts": now})
        self._stop_cache = {}

    async def resume_agent(self, request):
        """Resume (initech, Nov 12): raise the limit that stopped the agent to {"value"}; Option A only, it stays
        raised. Worked out again here from the log and the limits as they are now: a value at or below what's
        already used in that window is refused in plain words, and so is a job cap (only that job is stopped)."""
        d, tenant, agent = await self._who(request)
        st = await asyncio.to_thread(self._on_own_conn, self._stop_now, tenant, agent)
        if st is None:
            raise RegistryError("This agent isn't stopped now: nothing to resume.")
        if st.get("action") != "resume":
            raise RegistryError(st.get("why_not") or "This stop can't be resumed by raising a limit.")
        value = stops.check_value(st, d.get("value"))
        lbl = loosen.LABEL.get(st.get("field", ""), "limit")
        whose = {"unknown": f"the {lbl} for new agent names", "machine": f"the {lbl} for all agents together",
                 "tenant": f"the {lbl} for the agents of owner {loosen.quoted(tenant)} together"}.get(st.get("scope"), f"its {lbl}")
        if (no := await self._loosen_check(request, d, ["resume"], [
                f"Resume {self._who_words(tenant, agent)}: raise {whose} to {loosen.amount(st.get('field', ''), value)}."]
                )) is not None:   # Resume raises a limit
            return no
        text = stops.apply_raise(self.reg, st, value)
        self._acted(tenant, agent, "resume", text, ("blocked",))
        return web.json_response({"resumed": True, "text": text, "value": value})

    async def release_agent(self, request):
        """Release (initech, Nov 12): the loop stop lets this agent's stopped run go on, and stops it again after
        loop_threshold more identical results (gw/rules.py loop_check; remembered 24 hours)."""
        d, tenant, agent = await self._who(request)
        stop = await asyncio.to_thread(self._on_own_conn, lambda: stops.latest_stop(self.db, tenant, agent, time.time()))
        if stop is None or "loop_halt" not in (stop.get("rules") or "").split(","):
            raise RegistryError("This agent isn't stopped by the loop stop now: nothing to release.")
        runs = stops.parse(stop["rules"])["runs"]
        if not runs:
            raise RegistryError("This stop is from before Release was added; tell the agent to try something else.")
        if (no := await self._loosen_check(request, d, ["release"],
                                           [f"Release {self._who_words(tenant, agent)} from the loop stop."])) is not None:
            return no
        text = "Released by user after a loop stop"
        self._acted(tenant, agent, "release", text, ("loop",), [list(r) for r in runs])
        return web.json_response({"released": True, "text": text})

    async def fleet_recall(self, request):
        """The fleet view's Recall: entries acknowledged in the last 24 hours, the latest first."""
        # the colours the flow gives them (an agent with none set takes the palette's, in registry order)
        names = {f"{a.tenant}/{a.name}": (self._alert_name(f"{a.tenant}/{a.name}", a.display_name or a.name, a.name),
                                          a.color or self.PALETTE[i % 8])
                 for i, a in enumerate(self.reg.agents())}
        removed = self._removed_agents(names)
        return web.json_response({"rows": [self._fleet_row(e, names, removed) for e in self.fleet_alerts.recall()]})

    async def fleet_list(self, request):
        """Every entry a box lists now (WARNING: ?box=red, CAUTION: ?box=yellow), not only the flow's FLEET_ROWS: the
        box expanded on the Dashboard (the initech's walkthrough notes 7 and 9). Read-only."""
        box = request.query.get("box")
        if box not in ("red", "yellow", "green", "idle", "grey"):
            return web.json_response({"error": "box must be red, yellow, green, idle or grey"}, status=400)
        names = {f"{a.tenant}/{a.name}": (self._alert_name(f"{a.tenant}/{a.name}", a.display_name or a.name, a.name),
                                          a.color or self.PALETTE[i % 8])
                 for i, a in enumerate(self.reg.agents())}
        removed = self._removed_agents(names)
        if box in ("green", "idle", "grey"):
            # the agents in that group at the latest snapshot (the one the page's counts come from), by name; a row
            # per agent: when it last sent, requests in the last minute and API spend today (the initech's review 4, note 7b)
            # the snapshot the page's title counted (?snap=, from the flow), else the latest
            try:
                members = getattr(self, "_fleet_snaps", {}).get(int(request.query.get("snap", "")))
            except ValueError:
                members = None
            if members is None:
                members = getattr(self, "_fleet_members", None) or {}
            rows = [dict(m, name=names.get(m["key"], (m["name"],))[0]) for m in members.get(box, [])]
            rows.sort(key=lambda m: (m["name"].lower(), m["key"]))
            return web.json_response({"rows": rows})
        return web.json_response({"rows": [self._fleet_row(e, names, removed) for e in self.fleet_alerts.since_reset()[box]]})

    async def fleet_unacked(self, request):
        """The entries not yet acknowledged, oldest first (WARNING and CAUTION together): the top bar's badge steps
        through them with Acknowledge and Next (the initech's load review 4, note 3). Each with its full text."""
        names = {f"{a.tenant}/{a.name}": (self._alert_name(f"{a.tenant}/{a.name}", a.display_name or a.name, a.name),
                                          a.color or self.PALETTE[i % 8])
                 for i, a in enumerate(self.reg.agents())}
        removed = self._removed_agents(names)
        every = self.fleet_alerts.since_reset()
        rows = [dict(self._fleet_row(e, names, removed), box=cls) for cls in ("red", "yellow") for e in every[cls]
                if e["acked_ts"] is None]
        rows.sort(key=lambda r: (r["first_ts"] or r["ts"] or 0, r["id"]))
        return web.json_response({"rows": rows, "light": self.light()})

    def events_data(self, agent: str | None, errors: bool, now: float | None = None, mine: bool = False) -> dict:
        """Limit events, last 24 hours, for one agent (tenant/name) and/or with provider errors: the Limit events
        tab opened from an Agent Alert System entry (the initech's walkthrough notes 7 and 13). Read-only, newest first.
        mine: only a person's actions (Resume, Release, Reset All, Acknowledge): the list's "My actions" filter
        (initech, Nov 12 evening: at 1,000 busy agents they left the latest 200 within seconds)."""
        now = now or time.time()
        if mine:
            return {"rows": self._action_events(agent, now)}
        cond = ["(rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%' OR rules LIKE '%limit_warn:%' "
                "OR rules LIKE '%near_limit%')"]
        if errors:
            cond.append(f"(model != '-' AND {PROVIDER_ERR})")
        sql = f"SELECT ts, tenant, agent, job, status, rules, error FROM requests WHERE ts>? AND ({' OR '.join(cond)})"
        args = [now - 86400]
        if agent:
            tenant, _, name = agent.rpartition("/")
            sql += " AND tenant=? AND agent=?"
            args += [tenant, name]
        rows = []
        for ts, tn, ag, job, st, rules, err in self.db.execute(sql + " ORDER BY ts DESC LIMIT 200", args).fetchall():
            kind = rule_kind(rules or "")
            if kind:
                rows.append({"ts": ts, "agent": f"{tn}/{ag}", "job": job, "status": st, "kind": kind,
                             "text": event_words(rules, err)})
            elif errors:
                rows.append({"ts": ts, "agent": f"{tn}/{ag}", "job": job, "status": st, "kind": "error",
                             "text": err or f"status {st}"})
        if not errors or agent:
            rows = sorted(rows + self._action_events(agent, now), key=lambda e: -e["ts"])[:200]
        return {"rows": rows}

    def _action_events(self, agent: str | None, now: float) -> list[dict]:
        """A person's Resume and Release (initech, Nov 12) in the Limit events list, last 24 hours, newest first."""
        sql, args = "SELECT ts, tenant, agent, action, text FROM user_actions WHERE ts>?", [now - 86400]
        if agent:
            tenant, _, name = agent.rpartition("/")
            sql += " AND tenant=? AND agent=?"
            args += [tenant, name]
        try:
            got = self.db.execute(sql + " ORDER BY ts DESC LIMIT 200", args).fetchall()
        except sqlite3.OperationalError:
            return []
        return [{"ts": ts, "agent": f"{t}/{a}" if a else "", "job": "-", "status": 0, "kind": act, "text": text or ""}
                for ts, t, a, act, text in got]

    async def events(self, request):
        agent, errors = request.query.get("agent") or None, request.query.get("errors") == "1"
        mine = request.query.get("mine") == "1"
        return web.json_response(await self._off_loop(f"events:{agent}:{errors}:{mine}", self.events_data, agent,
                                                      errors, None, mine))

    @staticmethod
    def _alert_name(key: str, shown: str, plain: str) -> str:
        """An alert entry's name: the display name when one is set, else the full tenant/name."""
        return shown if shown and shown != plain else key

    def _removed_agents(self, names: dict) -> set:
        """Agents deleted since (agents_deleted) and not added again: their alert entries stay until Reset All,
        marked "agent removed" (initech, Nov 13), so nobody looks for an agent that's gone."""
        # read again after the dashboard deletes an agent (delete_agent clears it) or every 30 s (a delete from
        # elsewhere): not a statement per snapshot (the flow's statements don't grow with use, test_flow_scale.py)
        key, now = None, time.monotonic()
        hit = getattr(self, "_gone_cache", None)
        if hit is None or now - hit[1] > 30:
            try:
                gone = {f"{t}/{a}" for t, a in self.db.execute("SELECT tenant, agent FROM agents_deleted")}
            except sqlite3.OperationalError:
                gone = set()
            self._gone_cache = hit = (key, now, gone)
        return hit[2] - set(names)

    @staticmethod
    def _fleet_row(e: dict, names: dict, removed: set = frozenset()) -> dict:
        name, color = names.get(e["agent"], (e["agent"], None))
        return {"id": e["id"], "key": e["agent"], "name": name, "color": color or "var(--text-2)", "kind": e["kind"],
                "text": e["text"], "ts": e["last_ts"], "first_ts": e["first_ts"], "cleared_ts": e["cleared_ts"],
                "acked_ts": e["acked_ts"], "on": e.get("on", e["cleared_ts"] is None),
                **({"removed": True} if e["agent"] in removed else {})}

    async def ack_alerts(self, request):
        d = await request.json() if request.can_read_body else {}
        self.alerts.ack(d.get("upto"))
        return web.json_response({"light": self.light()})

    async def set_alerts(self, request):
        d = await request.json()
        alerts_mod.save_settings(self.reg, d.get("desktop"), d.get("kinds"), d.get("blink"))
        self.alerts.changed()
        return await self.get_alerts(request)

    async def set_alert_email(self, request):
        from . import alertmail
        d = await request.json()
        try:
            alertmail.save(self.reg, d)
        except ValueError as e:      # the plain-English reason, not "malformed request"
            return web.json_response({"error": str(e)}, status=400)
        return await self.get_alerts(request)

    async def test_alert_email(self, request):
        """Send a test email with the saved settings (blocking SMTP in a thread). Answers with the plain result."""
        if self._mail_testing:
            return web.json_response({"ok": False, "error": "a test email is already being sent"})
        try:
            self.alerts.mailer.prepare_test()
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)})
        self._mail_testing = True
        try:
            err = await asyncio.get_running_loop().run_in_executor(None, self.alerts.mailer.test)
        finally:
            self._mail_testing = False
        return web.json_response({"ok": err is None, "error": err})

    @staticmethod
    def _this_computer(request) -> bool:
        # loopback peer, a loopback Host, and no proxy headers: a reverse proxy or tunnel on this computer
        # (nginx, tailscale serve, ssh -L) also connects from 127.0.0.1, and must not open this to its users
        fwd = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP")
        return ((request.remote or "") in ("127.0.0.1", "::1")
                and host_name(request.host or "") in ("127.0.0.1", "localhost", "::1")
                and not any(h in request.headers for h in fwd))

    async def local_light(self, request):
        """For the tray (gw/tray.py): the caution light, without sign-in, to this computer only (alerts.py)."""
        if not self._this_computer(request):
            return web.json_response({"error": "this computer only"}, status=403)
        return web.json_response(alerts_mod.light_view(self.alerts, self.light()), headers={"Cache-Control": "no-store"})

    async def local_light_ack(self, request):
        """The tray's Acknowledge. X-GW-Tray: a web page can't send a custom header to another site without the
        browser asking first (CORS preflight, never answered here), on top of the Origin check in guard()."""
        if not self._this_computer(request):
            return web.json_response({"error": "this computer only"}, status=403)
        if request.headers.get("X-GW-Tray") != "1":
            return web.json_response({"error": "missing X-GW-Tray header"}, status=403)
        d = await request.json() if request.can_read_body else {}
        self.alerts.ack(d.get("upto"))
        if d.get("fleet") is True:      # the tray's Acknowledge: the Agent Alert System's entries too (initech, Nov 4)
            who = self._ack_who(None)
            self._note_action("ack", self.fleet_alerts.ack(), who, "Acknowledge all (from the tray)")
        return web.json_response(alerts_mod.light_view(self.alerts, self.light()), headers={"Cache-Control": "no-store"})

    async def local_notices(self, request):
        """For the Windows tray (gw/tray.py): new alerts, without sign-in, to this computer only (alerts.py)."""
        if not self._this_computer(request):
            return web.json_response({"error": "this computer only"}, status=403)
        q = request.rel_url.query
        return web.json_response(alerts_mod.notices_since(self.alerts, q.get("after"), q.get("boot")),
                                 headers={"Cache-Control": "no-store"})

    PRUNE_EVERY_S = 3600

    async def housekeeping(self, app):
        """Hourly pruning of old history (gw/store.py prune), content log files and Connect backups
        (gw/connect.py expire_backups). The dashboard runs once per install, in every mode (supervisor, single
        process, Windows), so this is the one place it runs."""
        from .store import prune

        async def loop():
            while True:
                try:
                    done = await asyncio.to_thread(prune, self.cfg.db, self.cfg.keep_days)
                    gone = await asyncio.to_thread(contentlog.prune, self.cfg.debug_dump_dir, self.cfg.content_log_days)
                    if gone:
                        print(f"deleted {gone} content log files older than {self.cfg.content_log_days:g} days",
                              flush=True)
                    if done.get("requests"):
                        print(f"pruned {done['requests']} request rows older than {self.cfg.keep_days:g} days",
                              flush=True)
                    from . import connect
                    old = sum([await asyncio.to_thread(connect.expire_backups, d) for _, d in self._connect_dirs()])
                    if old:
                        print(f"deleted {old} Connect backups older than {connect.BACKUP_DAYS} days", flush=True)
                except Exception as e:   # a locked or busy database: try again next hour
                    print(f"pruning skipped: {e}", flush=True)
                await asyncio.sleep(self.PRUNE_EVERY_S)
        app["housekeeping"] = asyncio.ensure_future(loop())

        async def stop(app):
            app["housekeeping"].cancel()
        app.on_cleanup.append(stop)

    COPY_EVERY_S = 60

    async def settings_copy(self, app):
        """The copy of the settings that a start recovers a damaged database from (gw/settingscopy.py), written
        when they change; and the alert for a recovery made at this start, once."""
        try:
            self.recovered_alert()
        except Exception:
            pass

        async def loop():
            last = None
            while True:
                try:
                    await asyncio.to_thread(settingscopy.save, self.cfg.db)
                    last = None
                except Exception as e:      # locked or damaged: the copy already made stays; said once
                    if str(e) != last:
                        print(f"settings copy not updated: {e}", flush=True)
                    last = str(e)
                await asyncio.sleep(self.COPY_EVERY_S)
        app["settings_copy"] = asyncio.ensure_future(loop())

        async def stop(app):
            app["settings_copy"].cancel()
        app.on_cleanup.append(stop)

    # notices a start turns into one alert each, once: a recovery from the settings copy, and what the move to the
    # system install reset (gw/sysmove.py MOVE_NOTICE_KEY; the move never carries either key from the old install)
    NOTICE_KEYS = (settingscopy.NOTICE_KEY, "system_move_reset")

    def recovered_alert(self) -> dict | None:
        out = None
        for key in self.NOTICE_KEYS:
            raw = self.reg.get_setting(key)
            if not raw:
                continue
            n = json.loads(raw)
            seen = str(n.get("ts"))
            if self.reg.get_setting(key + "_seen") == seen:
                continue
            a = self.alerts.add("warden", None, n.get("short") or n.get("text") or "", key=key,
                                always=key != settingscopy.NOTICE_KEY)     # the move's: kinds off may be planted
            if a is not None:
                self.reg.set_setting(key + "_seen", seen)
                out = out or a
        return out

    # ------------------------------------------------------------ auth
    def _host_ok(self, host: str) -> bool:
        """DNS-rebinding guard: a hostile page re-pointed at 127.0.0.1 still sends its own name as Host.
        An IP address can't be rebound; names must be localhost, this machine's name, or listed in
        [ui] allowed_hosts."""
        h = host_name(host)
        if not h:
            return False
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            pass
        me = socket.gethostname().lower()
        return (h == "localhost" or h.endswith(".localhost") or h in (me, me.split(".")[0], me + ".local")
                or h in self.cfg.ui_allowed_hosts)

    @staticmethod
    def _token(request) -> str:
        """The session token from `Authorization: Bearer ...` (never a cookie: see the module docstring)."""
        kind, _, tok = request.headers.get("Authorization", "").partition(" ")
        return tok.strip() if kind.lower() == "bearer" else ""

    def _session_ok(self, request) -> bool:
        tok = self._token(request)
        if not tok or not tok.isascii():     # ours are ASCII; other bytes (not UTF-8) were a 500
            return False
        r = self.db.execute("SELECT expires FROM ui_sessions WHERE token_hash=?", (token_hash(tok),)).fetchone()
        return bool(r) and r[0] > time.time()

    @staticmethod
    def _over_https(request) -> bool:
        """The browser reached the dashboard over HTTPS: directly, or through a TLS reverse proxy that says so in
        X-Forwarded-Proto (used to match a leftover cookie's Secure flag when deleting it)."""
        fwd = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return request.secure or fwd == "https"

    def _start_session(self) -> web.Response:
        """A new session; its token goes back in the body (the page keeps it), never as a cookie."""
        tok = secrets.token_urlsafe(32)
        self.db.execute("DELETE FROM ui_sessions WHERE expires < ?", (time.time(),))
        self.db.execute("INSERT INTO ui_sessions VALUES(?,?)", (token_hash(tok), time.time() + SESSION_TTL))
        return web.json_response({"ok": True, "token": tok}, headers={"Cache-Control": "no-store"})

    EXPORT_QUERY = ("days", "from", "to", "since", "until", "agent")

    @classmethod
    def _export_query(cls, d) -> str:
        """An export's query (days, dates, agent) in one comparable form; a ticket is good for that query only."""
        return json.dumps(["" if d.get(k) is None else str(d.get(k)) for k in cls.EXPORT_QUERY])

    def _ticket_ok(self, request) -> bool:
        """A single-use export ticket (POST /api/export-ticket) for exactly this query, not expired."""
        now = time.time()
        for k in [k for k, (exp, _) in self._tickets.items() if exp < now]:
            del self._tickets[k]
        t = request.query.get("ticket", "")
        hit = self._tickets.pop(token_hash(t), None) if t else None
        return bool(hit) and hit[1] == self._export_query(request.query)

    async def export_ticket(self, request):
        d = await request.json()
        if not isinstance(d, dict):
            raise RegistryError("send the export's days, from, to and agent as a JSON object")
        query = self._export_query(d)
        if len(self._tickets) > 100:     # held in memory: a signed-in page asking in a loop can't grow it forever
            self._tickets.clear()
        t = secrets.token_urlsafe(24)
        self._tickets[token_hash(t)] = (time.time() + TICKET_TTL, query)
        return web.json_response({"ticket": t}, headers={"Cache-Control": "no-store"})

    def _drop_old_cookie(self, request, resp):
        if SESSION_COOKIE in request.cookies and not resp.prepared:
            # a cookie from an earlier version: it gives no access any more; have the browser drop it (also on the
            # 401 a cookie-only request gets)
            resp.del_cookie(SESSION_COOKIE, path="/", secure=self._over_https(request), httponly=True,
                            samesite="Strict")
        return resp

    @web.middleware
    async def guard(self, request, handler):
        if request.path.startswith("/internal/"):
            return await handler(request)     # checks its own shared secret
        if not self._host_ok(request.host or ""):
            return web.json_response({"error": "This dashboard doesn't answer to that address. Open it at "
                                      f"http://127.0.0.1:{self.cfg.ui_port}/ on the computer Gorilla Warden runs on, "
                                      "or ask whoever set it up to add this name.\nAdvanced: add the name to [ui] "
                                      "allowed_hosts in gorilla-warden.toml."}, status=421)
        origin = request.headers.get("Origin")
        if request.method not in ("GET", "HEAD") and origin and origin != "null":
            try:
                authority = (URL(origin).authority or "").lower()
            except (ValueError, UnicodeError):      # unparseable (bad port, bracket, bytes): was a 500
                authority = None
            if authority != (request.host or "").lower():
                return web.json_response({"error": "cross-site request refused"}, status=403)
        if request.path.startswith("/api/"):
            if request.method not in ("GET", "HEAD") and request.headers.get("X-GW-UI") != "1":
                return web.json_response({"error": "missing X-GW-UI header"}, status=403)
            if request.path not in OPEN and not self._session_ok(request) \
                    and not (request.path in TICKETED and request.method == "GET" and self._ticket_ok(request)):
                return self._drop_old_cookie(request, web.json_response({"error": "not signed in"}, status=401))
        try:
            return self._drop_old_cookie(request, await handler(request))
        except RegistryError as e:
            return web.json_response({"error": str(e)}, status=400)
        except (ValueError, AttributeError, TypeError, OverflowError, RecursionError):
            # malformed JSON, a non-object body, a non-numeric id, an id too large for the database, JSON nested
            # too deep (each was a 500)
            return web.json_response({"error": "Something went wrong sending that to Gorilla Warden. Reload the page "
                                               "and try again."}, status=400)

    @staticmethod
    def setup_by_dialog() -> bool:
        """The macOS system install: the first password is chosen in root's dialog (gw/admin.py password_dialog), so
        the page before setup has no form, only where to do it (initech, Nov 18, answer 3a)."""
        return sys.platform == "darwin" and not os.environ.get("GW_CONTAINER") and UI._system_account()

    @staticmethod
    def setup_hint() -> str:
        """Where to get a setup link, for the page shown before setup without one."""
        if os.environ.get("GW_CONTAINER"):
            return ("Open the setup link shown in the container's log.\nAdvanced: for a new one, run "
                    "`docker exec <container> python -m gw.app setup-link`.")
        if UI.setup_by_dialog():      # Initech, Nov 18 (3a): no setup link on a Mac
            return MAC_SETUP_HINT
        if os.name == "nt":       # the Start menu item's name: packaging/windows/installer.nsi (renamed Nov 18)
            return ("To set your password, you need a one-time setup link. 1. Open the Start menu. 2. Choose "
                    "Gorilla Warden – First-time setup. 3. Click Yes when Windows asks.\nAdvanced: as administrator, "
                    "`gorilla-warden setup-link --open` (a copy started with start.bat from the zip: "
                    "`start.bat setup-link --open` in its folder).")
        return ("To set your password, you need a one-time setup link. Ask whoever installed Gorilla Warden, or make "
                "one in a terminal.\nAdvanced, in a terminal, as the user Gorilla Warden runs as: `gorilla-warden "
                "setup-link --open` (a copy started with start.sh from the zip: `./start.sh setup-link --open` in its "
                "folder).")

    async def session(self, request):
        setup_needed = self.reg.get_setting("admin_password") is None
        return web.json_response({"setup_needed": setup_needed, "signed_in": self._session_ok(request),
                                  **({"setup_hint": self.setup_hint(), "setup_by_dialog": self.setup_by_dialog()}
                                     if setup_needed else {})})

    async def setup(self, request):
        # the body is read before the check, and the password is set only if none is: a setup request held open
        # (or sent at the same moment) can't replace a password set meanwhile
        b = await request.json()
        pw, code = b.get("password", ""), b.get("setup_token", "")
        if self.reg.get_setting("admin_password") is not None:
            return web.json_response({"error": "already set up"}, status=400)
        if not isinstance(pw, str) or not isinstance(code, str):
            return web.json_response({"error": "password and setup code must be text"}, status=400)
        # the setup link's proof: without it any local program (or anyone on the network, with a non-loopback
        # [ui] host) could set the password first. Wrong codes count as failed logins.
        addr = self._login_key(request)
        wait = self._login_wait(addr, time.monotonic())
        if wait:
            return web.json_response({"error": f"too many attempts; try again in {wait} seconds"},
                                     status=429, headers={"Retry-After": str(wait)})
        stored = self.reg.get_setting(setup_mod.KEY)
        if not (code and stored and hmac.compare_digest(token_hash(code), stored)):
            self._attempt(addr)
            return web.json_response({"error": "this setup link isn't valid (a newer one may have been made). "
                                               + self.setup_hint()}, status=403)
        if len(pw) < 8:
            return web.json_response({"error": "use at least 8 characters"}, status=400)
        hashed = await asyncio.get_running_loop().run_in_executor(None, hash_password, pw)
        if self.reg.get_setting(setup_mod.KEY) != stored:      # a newer link was made meanwhile: this one is over
            return web.json_response({"error": "this setup link isn't valid any more (a newer one was made). "
                                               + self.setup_hint()}, status=403)
        if not self.reg.claim_setting("admin_password", hashed):
            return web.json_response({"error": "already set up"}, status=400)
        self.db.execute("DELETE FROM ui_settings WHERE key=?", (setup_mod.KEY,))
        setup_mod.remove_page(self.cfg.db)
        # protected by default from the start (initech, Nov 16): a program connected from the tray, before any agent is
        # added here, already counts against a total for all agents
        self.reg.ensure_all_limits()
        return self._start_session()

    LOGIN_FAILS_PER_ADDRESS = 5    # failed logins per minute from one address before it must wait
    LOGIN_FAILS_TOTAL = 30         # per minute from all other computers together (this computer is exempt)
    LOGIN_MAX_WAITING = 4
    STREAM_CHECK_S = 15.0          # live stream: keep-alive and session re-check interval
    STREAM_WRITE_S = 5.0           # a streamed write that can't go out in this long: the client stopped reading
    STREAM_SLICE = 65536

    async def _write(self, request, resp, data: bytes):
        """A streamed write with a time limit. A client that keeps the connection open but stops reading held
        the handler forever, and dashboard shutdown waited ~2 minutes for it (systemd kills at 90 s)."""
        try:     # in slices, so the limit is per 64 KB: a slow link that is reading still gets a big CSV chunk
            for i in range(0, len(data), self.STREAM_SLICE):
                await asyncio.wait_for(resp.write(data[i:i + self.STREAM_SLICE]), self.STREAM_WRITE_S)
        except asyncio.TimeoutError:
            if request.transport:
                request.transport.abort()
            raise ConnectionResetError("client stopped reading") from None

    def _login_wait(self, addr: str, now: float) -> int:
        """Seconds this address must wait before another login attempt (0 = go ahead). Guessing is bounded
        per address and in total, but an attacker on the network can't lock out a login from this computer,
        and nothing queues: before, the 1 s failure delay was served under one global lock, so 30 parallel
        guesses kept the right password waiting 31 s, and a steady trickle kept the admin out for good."""
        for a in list(self._login_fails):
            self._login_fails[a] = [t for t in self._login_fails[a] if now - t < 60]
            if not self._login_fails[a]:
                del self._login_fails[a]
        mine = self._login_fails.get(addr, [])
        if len(mine) >= self.LOGIN_FAILS_PER_ADDRESS:
            return int(60 - (now - mine[0])) + 1
        if addr != "loopback":
            others = sorted(t for a, ts in self._login_fails.items() if a != "loopback" for t in ts)
            if len(others) >= self.LOGIN_FAILS_TOTAL:
                return int(60 - (now - others[0])) + 1
        return 0

    def _attempt(self, addr: str) -> float:
        """Count a password check as failed until it succeeds: checks already waiting had all passed
        _login_wait, so recording failures only afterwards let about 8 a minute through instead of 5."""
        stamp = time.monotonic()
        self._login_fails.setdefault(addr, []).append(stamp)
        return stamp

    def _succeeded(self, addr: str, stamp: float) -> None:
        mine = self._login_fails.get(addr)
        if mine and stamp in mine:
            mine.remove(stamp)
            if not mine:
                del self._login_fails[addr]

    @staticmethod
    def _login_key(request) -> str:
        # every loopback address (all of 127.0.0.0/8 reaches the dashboard) is one client: rotating through them
        # mustn't reset the per-address count
        addr = request.remote or "?"
        return "loopback" if _loopback(addr) else addr

    async def login(self, request):
        pw = (await request.json()).get("password", "")
        if not isinstance(pw, str):     # before the attempt is counted: a raise would leave it counted as failed
            return web.json_response({"error": "password must be text"}, status=400)
        addr = self._login_key(request)
        wait = self._login_wait(addr, time.monotonic())
        if wait or self._login_waiting >= self.LOGIN_MAX_WAITING:
            return web.json_response({"error": f"too many login attempts; try again in {wait or 5} seconds"},
                                     status=429, headers={"Retry-After": str(wait or 5)})
        stored = self.reg.get_setting("admin_password")
        stamp = self._attempt(addr)
        self._login_waiting += 1
        try:
            async with self._login_lock:  # one check at a time, so parallel guessing isn't faster
                ok = bool(stored) and await asyncio.get_running_loop().run_in_executor(None, check_password, pw, stored)
        finally:
            self._login_waiting -= 1
        if ok and password_outdated(stored):   # made with fewer rounds than now (older version): upgrade while we have it
            upgraded = await asyncio.get_running_loop().run_in_executor(None, hash_password, pw)
            # unchanged meanwhile (never put an old one back): one statement, so a reset-password from another
            # process can't land between a check and the write
            if self.db.execute("UPDATE ui_settings SET value = ? WHERE key='admin_password' AND value = ?",
                               (upgraded, stored)).rowcount == 1:
                stored = upgraded
        while ok and (now := self.reg.get_setting("admin_password")) != stored:
            # changed while this was checked (a password change, or another sign-in's upgrade): check against the
            # new hash, or a sign-in with the old password that was already waiting outlived the change's sign-out
            stored = now
            ok = bool(stored) and await asyncio.get_running_loop().run_in_executor(None, check_password, pw, stored)
        if not ok:
            await asyncio.sleep(1.0)  # slow down guessing (outside the lock: it doesn't hold up anyone else)
            return web.json_response({"error": "wrong password"}, status=401)
        self._succeeded(addr, stamp)
        return self._start_session()

    async def _loosen_check(self, request, d: dict, what: list, change: list | None = None):
        """A change that loosens protection (gw/loosen.py; audit 2, the fixer's Q11, initech, Nov 24) needs the dashboard password
        again in the request ("confirm_password"), checked here like a sign-in (same lock, the same count of wrong
        tries per address, the same pause): a session alone isn't enough, since a program that copied the browser's
        session could otherwise raise its own limits. None = go ahead; else the response to send (nothing saved).
        `change`: plain sentences naming the change, shown in the password window (initech, Nov 26, item 26b)."""
        if not what:
            return None
        pw = d.get("confirm_password") if isinstance(d, dict) else None
        change = change or []
        need = {"password_needed": True, "loosens": what, "change": change, "advanced": "loosens: " + loosen.words(what)}
        if not isinstance(pw, str) or not pw:
            return web.json_response({"error": loosen.ask(change), **need}, status=403)
        addr = self._login_key(request)
        wait = self._login_wait(addr, time.monotonic())
        if wait:
            return web.json_response({"error": f"Too many wrong passwords. Try again in {wait} seconds.",
                                      "advanced": f"error code 429; {need['advanced']}"},
                                     status=429, headers={"Retry-After": str(wait)})
        stored = self.reg.get_setting("admin_password")
        stamp = self._attempt(addr)
        async with self._login_lock:
            ok = bool(stored) and await asyncio.get_running_loop().run_in_executor(None, check_password, pw, stored)
        if not ok:
            await asyncio.sleep(1.0)
            return web.json_response({"error": loosen.wrong(change), **need, "wrong": True}, status=403)
        self._succeeded(addr, stamp)
        return None

    def _agent_loosens(self, a, settings: dict) -> tuple[list, list]:
        """What saving `settings` for registered agent `a` loosens, as they take effect (the config file's floors),
        and the sentences naming it."""
        base = self.cfg.agent(a.tenant, a.name)
        new = dataclasses.replace(a, settings=self.reg._clean_settings(settings))
        old_c, new_c = a.cfg(base), new.cfg(base)
        what = loosen.loosened(old_c, new_c, self.cfg.loop_threshold)
        return what, loosen.describe(what, old_c, new_c, self._agent_words(a), self.cfg.loop_threshold)

    @staticmethod
    def _agent_words(a) -> str:
        """An agent as the password window names it: agent "coder" (its display name if it has one)."""
        return "agent " + loosen.quoted(a.display_name or a.name)

    def _who_words(self, tenant: str, agent: str) -> str:
        a = next((x for x in self.reg.agents() if x.tenant.lower() == tenant.lower() and x.name.lower() == agent.lower()), None)
        return self._agent_words(a) if a is not None else "agent " + loosen.quoted(agent)

    async def change_password(self, request):
        """Signed in, with the current password: set a new one, sign out every other session (a password
        thought to have leaked may have been used already), and continue with a fresh session here. A wrong
        current password counts as a failed login (it's a guess) and is a 403, not 401: this session is valid."""
        b = await request.json()
        cur, new = b.get("current"), b.get("new")
        if not isinstance(cur, str) or not isinstance(new, str):
            return web.json_response({"error": "current and new password are required"}, status=400)
        if len(new) < 8:
            return web.json_response({"error": "use at least 8 characters"}, status=400)
        addr = self._login_key(request)
        wait = self._login_wait(addr, time.monotonic())
        if wait:
            return web.json_response({"error": f"too many wrong passwords; try again in {wait} seconds"},
                                     status=429, headers={"Retry-After": str(wait)})
        stored = self.reg.get_setting("admin_password")
        loop = asyncio.get_running_loop()
        stamp = self._attempt(addr)
        async with self._login_lock:
            ok = bool(stored) and await loop.run_in_executor(None, check_password, cur, stored)
        if not ok:
            await asyncio.sleep(1.0)
            return web.json_response({"error": "the current password is wrong"}, status=403)
        self._succeeded(addr, stamp)
        hashed = await loop.run_in_executor(None, hash_password, new)
        # one transaction on this connection (no await inside): the check that nothing else changed it, the new
        # password and signing every browser out. As separate statements a failed sign-out kept every session with
        # the new password set, and a CLI reset between the check and the write was overwritten.
        try:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                r = self.db.execute("SELECT value FROM ui_settings WHERE key='admin_password'").fetchone()
                if (r[0] if r else None) != stored:     # another change (or a reset) won meanwhile
                    self.db.execute("ROLLBACK")
                    return web.json_response({"error": "the password was just changed elsewhere; sign in again"},
                                             status=409)
                self.db.execute("UPDATE ui_settings SET value = ? WHERE key='admin_password'", (hashed,))
                self.db.execute("DELETE FROM ui_sessions")
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
        except sqlite3.Error as e:
            print(f"password change failed: {type(e).__name__}", flush=True)
            return web.json_response({"error": "the database couldn't be written; the password is not changed. "
                                               "Try again in a moment."}, status=503, headers={"Retry-After": "5"})
        return self._start_session()

    async def logout(self, request):
        tok = self._token(request)
        if tok:
            self.db.execute("DELETE FROM ui_sessions WHERE token_hash=?", (token_hash(tok),))
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ state & edits
    def proxy_url(self) -> str:
        if self.cfg.public_url:
            return self.cfg.public_url.rstrip("/")
        host = self.cfg.host
        if host in ("0.0.0.0", "::"):
            host = socket.gethostname()
        return f"http://{'[' + host + ']' if ':' in host else host}:{self.cfg.port}"     # an IPv6 address

    async def state(self, request):
        subs = await self._off_loop("subscriptions", self._subscriptions)
        if subs.get("available"):    # the switch read now: a shared answer may have started before it was flipped
            subs = {**subs, "on": self.reg.subscriptions(self.cfg.allow_subscriptions)}
        conns = [c.public() for c in self.reg.connections()]
        seen = self.agents_seen()
        return web.json_response({
            "mode": self.reg.mode(), "proxy_url": self.proxy_url(), "connections": conns,
            "exposure": config_mod.exposure_warning(self.cfg),     # audit F-006: a bar on every page
            # "effective": what the proxy enforces, the config file's limits included (Agent.cfg), so the agent's
            # card can't say "warns at limit, no limits" while a config entry makes it block
            # last_ts: its latest request in the last 30 days, for the row's "Connected" (initech, Oct 19)
            "agents": [{**a.public(), "effective": self._effective(a), "last_ts": seen.get((a.tenant, a.name)),
                        "reserve_warnings": self._reserve_warnings(a)}
                       for a in self.reg.agents()],
            "providers": {k: v["label"] for k, v in PROVIDERS.items()}, "limit_fields": LIMIT_FIELDS,
            "provider_urls": {k: v["base_url"] for k, v in PROVIDERS.items()},
            "allow_nonlocal": self.cfg.allow_nonlocal, "subscriptions": subs,
            "warden": warden.info(self.db), "updates": self._updates(), "alerts": self._alerts(), "support": self._support(),
            "version": updatecheck.current_version(),   # shown under the name (initech, Nov 19)
            "report_offer": self._report_offer(), "limits": self._limits(),
            # Windows set to approve administrator rights without asking: shown once (audit 2 item 10, gw/uaccaution.py)
            "uac_caution": self._uac_caution(),
            # which store holds the master key (env | os | file): the installers' CI smoke checks it per OS
            "key_store": {"kind": getattr(self.reg.vault, "store", ""), "where": getattr(self.reg.vault, "where", ""),
                          "label": self.reg.vault.label() if hasattr(self.reg.vault, "label") else ""}})

    def _limits(self) -> dict:
        """Limits for agent names Warden doesn't know, and the total for all agents: as set in the dashboard, and
        what's enforced with the config file's [machine] included."""
        total = total_cfg(self.reg.total_limits(), self.cfg.machine)
        return {"unknown_agents": self.reg.unknown_agents(), "total": self.reg.total_limits(),
                "total_effective": {f: getattr(total, f) for f in TOTAL_FIELDS}}

    async def set_limits(self, request):
        d = await request.json()
        if not isinstance(d, dict):
            raise RegistryError("expected an object")
        what, change = [], []   # checked as they would be saved (unknown keys and bad values are refused first, as before)
        if d.get("unknown_agents") is not None:
            old, new = self.reg.unknown_agents(), self.reg._merged("unknown_agents", d["unknown_agents"], UNKNOWN_FIELDS,
                                                                   "unknown agents")
            w = loosen.loosened(old, new, self.cfg.loop_threshold)
            what += w; change += loosen.describe(w, old, new, "new agent names", self.cfg.loop_threshold)
        if d.get("total") is not None:
            old, new = self.reg.total_limits(), self.reg._merged("total_limits", d["total"], TOTAL_FIELDS, "total")
            w = loosen.loosened(old, new)
            what += ["total: " + f for f in w]; change += loosen.describe(w, old, new, "all agents together")
        if (no := await self._loosen_check(request, d, what, change)) is not None:
            return no
        self.reg.set_limits(d.get("unknown_agents"), d.get("total"))
        return web.json_response(self._limits())

    RESERVE_MODELS_S = 300.0

    def _reserve_warnings(self, a) -> list:
        """Stop-mode limits too small for one request that sets no max_tokens (initech, Nov 5, #5 fix 1), checked
        against the agent's model list, else the models it asked for lately (its last 500 requests in 24 h,
        kept for five minutes; read only for a stop-mode agent with a limit and no model list)."""
        ac = a.cfg(self.cfg.agent(a.tenant, a.name))
        if ac.on_limit != "block" or not any(getattr(ac, k) is not None for k in BASE_FIELDS if k.startswith("max_")):
            return []
        cache = self.__dict__.setdefault("_reserve_models", {})
        hit = cache.get((a.tenant, a.name))
        if hit is None or time.time() - hit[0] > self.RESERVE_MODELS_S:
            try:
                rows = self.db.execute(
                    "SELECT DISTINCT orig_model, fmt FROM (SELECT orig_model, fmt FROM requests WHERE tenant=? AND "
                    "agent=? AND ts>? ORDER BY ts DESC LIMIT 500)", (a.tenant, a.name, time.time() - 86400)).fetchall()
            except sqlite3.OperationalError:      # log tables not created yet
                rows = []
            hit = cache[(a.tenant, a.name)] = (time.time(), [m for m, _ in rows if m], {f for _, f in rows if f})
        models = ac.allowed_models if ac.allowed_models is not None else hit[1]
        # models whose own format always carries an answer length are skipped when the agent's connection speaks
        # such a format and it sent nothing in another one lately (an OpenAI-compatible address leaves it optional)
        conn = self.reg.connection(a.connection_id) if a.connection_id is not None else None
        native_only = (conn is not None and providers.answer_length_required(PROVIDERS.get(conn.provider, {}).get("fmt"))
                       and all(providers.answer_length_required(f) for f in hit[2]))
        return reservation_warnings(ac, models, native_only)

    def _effective(self, a) -> dict:
        ac = a.cfg(self.cfg.agent(a.tenant, a.name))
        return {k: getattr(ac, k) for k in ("on_limit", *BASE_FIELDS)}

    def _subscriptions(self) -> dict:
        """Personal subscription pass-through: whether this build has it, whether it's on, and what used or was
        refused it in the last 24 h (the Connections tab lists it as a connection: the initech's Sandbox test, #12)."""
        if not features.SUBSCRIPTIONS:
            return {"available": False, "on": False}
        day = time.time() - 86400
        agents = [a for a, in self.db.execute(
            "SELECT DISTINCT agent FROM requests WHERE billing='subscription' AND status=200 AND ts>? ORDER BY agent",
            (day,)).fetchall()]
        refused = self.db.execute("SELECT COUNT(*), MAX(ts) FROM requests WHERE rules LIKE '%blocked:subscriptions_off%' "
                                  "AND ts>?", (day,)).fetchone()
        return {"available": True, "on": self.reg.subscriptions(self.cfg.allow_subscriptions), "agents": agents,
                "refused": refused[0] or 0, "refused_last": refused[1]}

    def _updates(self) -> dict:
        u = updatecheck.summary(self.reg, warden.info(self.db)["warden_id"], self.cfg.updates_check)
        u["installs"] = self._installs()
        # Update now through the tray (Linux: pkexec; macOS: the menu-bar item, the system administrator dialog)
        u["system"] = (sys.platform.startswith("linux") or sys.platform == "darwin") and self._system_report_mode()
        u["last_install"] = updater.message(updater.last(self.reg))
        u["install_error"] = updater.install_error(self.reg, (u.get("offer") or {}).get("version")) \
            if u["installs"] else None
        if u.get("offer") and u["offer"]["version"] in updater.failed(self.reg):
            u["offer"]["failed"] = True
        try:      # the banner's Later (initech, Nov 18): hidden for everyone until the next daily check
            u["later"] = float(self.reg.get_setting("update_later") or 0)
        except ValueError:
            u["later"] = 0.0
        return u

    async def update_later(self, request):
        """The update banner's Later (initech, Nov 18, option a): hides the banner until the next daily check, for
        everyone who opens this dashboard (one Warden, one answer). No nagging: the next check brings it back."""
        u = updatecheck.summary(self.reg, warden.info(self.db)["warden_id"], self.cfg.updates_check)
        self.reg.set_setting("update_later", repr(float(u.get("last_ok") or time.time())))
        return web.json_response(self._updates())

    def _installs(self) -> bool:
        if getattr(self, "_installs_cache", None) is None:
            try:
                self._installs_cache = updater.supported()
            except Exception:
                self._installs_cache = False
        return self._installs_cache

    SUPPORT_URL = "https://buymeacoffee.com/flamingapellc"

    def plan(self) -> str:
        """The licence plan: "free", or "team", "business" or "enterprise" once paid licences exist (none yet: the
        header's badge says "Plan: Free"). A paid licence will set it here."""
        return "free"

    def _support(self) -> dict:
        """The quiet "support us" links (initech, Nov 11): the header link and the Savings panel's line. Never a pop-up;
        the page only links out, nothing is sent. Always shown on the Free plan, with no switch (initech, Nov 12, note 16);
        on any other plan they're gone (initech, Nov 12, note 17)."""
        return {"show": self.plan() == "free", "url": self.SUPPORT_URL}

    async def set_updates(self, request):
        """The daily check's choice (plan 9.1): auto, notify ("Tell me") or off ("Don't check")."""
        c = (await request.json()).get("choice")
        if c not in updatecheck.CHOICES:
            return web.json_response({"error": "choice must be auto, notify or off"}, status=400)
        self.reg.set_setting("updates", c)
        self._update_wake.set()
        return web.json_response(self._updates())

    UPDATE_POLL_S = 600
    UPDATE_NOW_TTL_S = 600.0        # Update now on a system install: a click not picked up by a tray by then is dropped

    async def update_now(self, request):
        """Update now on a Linux/macOS system install (initech, Nov 17, answer (c)): the service account can't install
        (the program is root's), so the request goes to the clicking user's tray with its next programs report
        (local_programs, within REPORT_EVERY_S), which asks for the administrator's password and runs the root step
        (gw/tray.py start_update_now, gw/sysupdate.py). Only the version on offer; the root step checks everything
        again itself. On Linux the user is the owner of the browser's connection: never a prompt on someone else's
        screen, and a dashboard opened from another computer is told to use this one. Through an SSH tunnel or a local
        reverse proxy the user is the tunnel's or proxy's account (usually no tray: nothing happens). On macOS (no /proc) the
        request goes to the user at the screen (console_user), for a dashboard opened on this computer only; through
        an SSH tunnel that is still whoever sits at the screen (a real, signed update: a surprise prompt at worst).
        The tray names itself in /local/programs there, so a local program could take the hand-off first and the
        prompt never shows (blocks the update, nothing more)."""
        if os.name == "nt" or not self._system_report_mode():
            return self._install_now()
        u = self._updates()
        offer = u.get("offer") or {}
        if not u.get("available") or not offer.get("version") or offer.get("failed"):
            return web.json_response({"error": "there's no new version to install"}, status=409)
        if sys.platform != "darwin":      # Linux: a switch the guard still has to finish (gw/sysupdate.py run)
            from . import sysupdate
            pending = sysupdate.unfinished()
            if pending:
                return web.json_response({"error": sysupdate.busy_reason(pending)}, status=409)
        peer = request.transport.get_extra_info("peername") if request.transport else None
        user = peer_user(peer[1], peer[0]) if peer else ""
        if user is None:    # macOS (no /proc): the user at the screen, for a dashboard opened on this computer only
            user = console_user() if self._this_computer(request) else ""
        if not user:        # "" (another computer, nobody at the screen): never any user's tray
            return web.json_response({"error": "open the dashboard on the computer Gorilla Warden runs on, signed "
                                               "in as an administrator of that computer, then click Update now"},
                                     status=409)
        self._update_now = {"version": offer["version"], "user": user, "ts": time.time()}
        return web.json_response({"ok": True, "version": offer["version"]})
    def _install_now(self):
        """Update now on an install that updates itself: the Windows installer and the Linux one-line install (the initech,
        Nov 18: updates ask first on every system; the user picks the moment). The dashboard's update loop installs
        the version on offer right away, as Automatic would, but without waiting for a quiet moment: the person
        chose this moment, and the banner says agents are cut off for a few seconds. Other installs (the zip, .deb,
        Docker, a Mac per-user install) can't replace their own program."""
        if not self._installs():
            return web.json_response({"error": "This copy of Gorilla Warden can't update itself. Download the new "
                                               "version from the release page and install it over this one."},
                                     status=409)
        u = self._updates()
        offer = u.get("offer") or {}
        if not u.get("available") or not offer.get("version") or offer.get("failed"):
            return web.json_response({"error": "there's no new version to install"}, status=409)
        if getattr(self, "_install_now_version", None) == offer["version"]:
            return web.json_response({"error": "the update is already being installed"}, status=409)
        self._install_now_version = offer["version"]
        wake = getattr(self, "_update_wake", None)
        if wake is not None:
            wake.set()
        return web.json_response({"ok": True, "version": offer["version"], "installing": True})

    UPDATE_QUIET_S = 120.0           # Automatic installs only after no request has been in flight this long,
    UPDATE_WAIT_MAX_S = 6 * 3600.0   # or after waiting this long for such a moment (agents busy around the clock)
    UPDATE_RECHECK_S = 30.0          # how often a waiting install looks again

    def _quiet_for_update(self, now: float) -> bool:
        """Installing restarts the service, which cuts every request in flight (an agent's long answer stops
        mid-stream after 4-8 s, and new requests are refused until the new version listens). So wait until no
        request has been in flight for UPDATE_QUIET_S, but at most UPDATE_WAIT_MAX_S from the first wait."""
        hub = self.hub
        if hub is None:
            return True
        last = 0.0       # when a request last started or ended (the hub's recent events, newest last)
        for ev in reversed(hub.recent):
            if ev.get("type") in ("start", "done"):
                last = ev.get("ts") or 0.0
                break
        if not hub.live_inflight() and now - last >= self.UPDATE_QUIET_S:
            self._update_waiting = None
            return True
        if not getattr(self, "_update_waiting", None):
            self._update_waiting = now
        if now - self._update_waiting >= self.UPDATE_WAIT_MAX_S:
            # kept (cleared once the install attempt is over): the check again just before the switch must not
            # start a second full wait
            return True
        return False

    async def _wait_quiet(self) -> None:
        """Looked at again just before the switch (gw/updater.py fetch_and_launch): a request may have started
        during the download and unpack."""
        while not self._quiet_for_update(time.time()):
            await asyncio.sleep(self.UPDATE_RECHECK_S)

    async def update_check(self, app):
        """The daily check (gw/updatecheck.py), from the dashboard process only: it runs once per install. Never
        runs in a build without a release key, or while the choice is off."""
        self._update_wake = asyncio.Event()

        def take_result():
            """A switch's outcome (gw/updater.py): written only after this dashboard answered, so looked for
            repeatedly after start, and on every pass."""
            try:
                if self._system_report_mode():      # Update now's root step writes it in root's folder
                    from . import sysupdate
                    res = sysupdate.take_result(self.reg)
                else:
                    if not getattr(self, "_result_dir", None):  # found once, then kept: on Windows it's an sc.exe call
                        self._result_dir = updater.service_data_dir() if self._installs() else None
                    ddir = self._result_dir
                    res = updater.take_result(self.reg, ddir) if ddir else None
                if res:
                    print(f"update: {updater.message(res)}", flush=True)
                    self.alerts.add("update", None, updater.message(res), key=f"installed {res.get('to')}")
            except Exception as e:
                print(f"update result skipped: {e}", flush=True)

        async def results_after_start():
            if not self._installs() and not self._system_report_mode():
                return
            if os.name == "nt":     # a switch cut off whose task was lost (gw/updater_win.py resume_at_start)
                try:
                    ddir = updater.service_data_dir()
                    did = await asyncio.get_running_loop().run_in_executor(
                        None, updater_win.resume_at_start, ddir) if ddir else "none"
                    if did != "none":
                        print(f"update switch resume: {did}", flush=True)
                except Exception as e:
                    print(f"update switch resume skipped: {e}", flush=True)
            span, every = updater.RESULT_POLL_S
            for _ in range(int(span / every)):
                await asyncio.sleep(every)
                take_result()

        async def loop():
            take_result()
            self._update_results = asyncio.ensure_future(results_after_start())
            while True:
                take_result()
                try:
                    if (updatecheck.available() and updatecheck.choice(self.reg, self.cfg.updates_check) != "off"
                            and not updatecheck.test_instance() and updatecheck.due(self.reg, time.time())):
                        st = await updatecheck.check_once(self.reg, self.cfg.updates_url or updatecheck.MANIFEST_URL,
                                                               proxy=self.cfg.outbound_proxy)
                        if st.get("error"):
                            print(f"daily check: {st['error']}", flush=True)
                except Exception as e:     # never takes the dashboard down; tried again next poll
                    print(f"daily check skipped: {e}", flush=True)
                waiting = False
                try:
                    u = self._updates()
                    if u.get("available") and u.get("choice") != "off":
                        self.alerts.update_offer(u.get("offer"))
                    now_ver, self._install_now_version = getattr(self, "_install_now_version", None), None
                    if (now_ver and u.get("available") and u.get("installs") and u.get("offer")
                            and u["offer"]["version"] == now_ver and not u["offer"].get("failed")):
                        # Update now (the person picked the moment): no wait for a quiet moment
                        did = await updater.maybe_install(
                            self.reg, warden.info(self.db)["warden_id"],
                            download=functools.partial(updatecheck.download, proxy=self.cfg.outbound_proxy))
                        if did:
                            print(f"update now: {did}", flush=True)
                        elif not u.get("install_error"):
                            print("update now: nothing to install (tried within the last hour, or already here)",
                                  flush=True)
                    elif (u.get("available") and u.get("choice") == "auto" and u.get("installs") and u.get("offer")
                            and not u["offer"].get("failed") and not self._quiet_for_update(time.time())):
                        waiting = True       # requests in flight: looked at again in UPDATE_RECHECK_S
                    elif u.get("available") and u.get("choice") == "auto" and u.get("installs"):
                        try:
                            did = await updater.maybe_install(
                                self.reg, warden.info(self.db)["warden_id"], wait_quiet=self._wait_quiet,
                                download=functools.partial(updatecheck.download, proxy=self.cfg.outbound_proxy))
                        finally:
                            self._update_waiting = None     # the next offer gets its own wait
                        if did:
                            print(f"update: {did}", flush=True)
                except updater.UpdateError as e:
                    print(f"update not installed: {e}", flush=True)
                except Exception as e:
                    print(f"update skipped: {e}", flush=True)
                try:
                    await asyncio.wait_for(self._update_wake.wait(),
                                           self.UPDATE_RECHECK_S if waiting else self.UPDATE_POLL_S)
                except asyncio.TimeoutError:
                    pass
                self._update_wake.clear()
        app["update_check"] = asyncio.ensure_future(loop())

        async def stop(app):
            app["update_check"].cancel()
            if getattr(self, "_update_results", None) is not None:
                self._update_results.cancel()
        app.on_cleanup.append(stop)

    async def problem_report(self, request):
        """Report a problem (plan 10, gw/bugreport.py): built here and returned for the user to read, edit, save or
        email. Nothing is sent anywhere."""
        from . import bugreport
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        what, email = body.get("what"), body.get("email")
        ddir = self._ddir()
        lines = await asyncio.to_thread(bugreport.log_lines, ddir)      # journalctl / a file: off the loop
        rep = bugreport.build(what if isinstance(what, str) else "", email if isinstance(email, str) else "",
                              ddir, self.reg, self.alerts, lines=lines,
                              blocked=bugreport.blocked_lines(self.db, time.time()),
                              settings=bugreport.settings_lines(self.cfg, self.reg))
        return web.json_response(rep)

    def _ddir(self) -> str:
        return os.path.dirname(os.path.abspath(self.cfg.db))

    def _report_offer(self) -> dict | None:
        from . import bugreport
        try:
            return bugreport.offer(self.reg, self._ddir())
        except Exception:       # never in the way of the dashboard
            return None

    async def report_offer_seen(self, request):
        """The user answered "Want to send us a report?" (made one or said no): not asked again for those events."""
        from . import bugreport
        bugreport.dismiss(self.reg, self._ddir())
        return web.json_response({"report_offer": self._report_offer()})

    def _uac_caution(self) -> dict | None:
        from . import uaccaution
        try:
            return uaccaution.caution(self.reg)
        except Exception:       # never in the way of the dashboard
            return None

    async def uac_caution_seen(self, request):
        """The user said "Got it" to the Windows administrator-prompt caution: not shown again for that setting."""
        from . import uaccaution
        uaccaution.seen(self.reg)
        return web.json_response({"uac_caution": self._uac_caution()})

    async def set_subscriptions(self, request):
        d = await request.json()
        on = d.get("on") if isinstance(d, dict) else None
        if not isinstance(on, bool):    # "false" or [0] was truthy: a request to switch it off switched it on
            raise RegistryError("on must be true or false")
        if on and (no := await self._loosen_check(request, d, ["subscriptions"], ["Turn on subscription pass-through."])
                   ) is not None:   # Initech, Nov 25 (26 d)
            return no
        self.reg.set_subscriptions(on)
        return web.json_response(await asyncio.to_thread(self._on_own_conn, self._subscriptions))

    EXPORT_COLS = ("ts", "tenant", "team", "agent", "job", "model", "billing", "status", "input", "cache_read",
                   "cache_write", "output", "cost_usd", "baseline_usd", "cache_hit", "rules", "overhead_ms",
                   "total_ms", "seq")

    async def export_csv(self, request):
        """Usage for one machine as CSV (plan D7, free core): one line per request, numbers only (no prompts,
        answers or error texts), streamed in batches from a connection of its own.
        ?days=N (default 30), or ?from=YYYY-MM-DD and/or ?to=YYYY-MM-DD (UTC days, both included), or ?since=T
        and/or ?until=T (Unix seconds: the dashboard sends its own computer's midnights, the initech's Nov 10 flight note 13);
        ?agent=owner/name keeps one agent's lines. time_local is this computer's clock time, as a spreadsheet reads
        a date ("2026-10-19 09:31:31", no zone), beside time_utc (the initech's Oct 19 test)."""
        import calendar
        import csv
        import io
        q = request.query
        until = None

        def day(d):     # start of a UTC day, as in the CSV's time_utc column
            return calendar.timegm(time.strptime(d, "%Y-%m-%d"))
        if q.get("since") or q.get("until"):
            try:
                since = float(q["since"]) if q.get("since") else 0.0
                until = float(q["until"]) if q.get("until") else None
                if not all(math.isfinite(v) for v in (since, until or 0.0)):
                    raise ValueError
            except ValueError:
                return web.json_response({"error": "since and until must be times in seconds"}, status=400)
            if until is not None and until <= since:
                return web.json_response({"error": "the from date is after the to date"}, status=400)
        elif q.get("from") or q.get("to"):
            try:
                since = day(q["from"]) if q.get("from") else 0.0
                until = day(q["to"]) + 86400 if q.get("to") else None
            except ValueError:
                return web.json_response({"error": "from and to must be dates like 2026-10-19"}, status=400)
            if until is not None and until <= since:
                return web.json_response({"error": "the from date is after the to date"}, status=400)
        else:
            try:
                days = float(q.get("days", "30"))
            except ValueError:
                days = float("nan")
            if not (0 < days <= 3650):
                return web.json_response({"error": "days must be a number from 1 to 3650"}, status=400)
            since = time.time() - days * 86400
        where, args = "ts >= ?", [since]
        if until is not None:
            where, args = where + " AND ts < ?", args + [until]
        if q.get("agent"):
            tenant, _, name = q["agent"].partition("/")
            if not tenant or not name:
                return web.json_response({"error": "agent must be owner/name, for example initech/coder"}, status=400)
            where, args = where + " AND tenant = ? AND agent = ?", args + [tenant, name]
        w = warden.info(self.db)
        cols = dbm.columns(self.db, "requests")
        sel = ", ".join(c if c in cols else "NULL" for c in self.EXPORT_COLS)
        resp = web.StreamResponse(headers={
            "Content-Type": "text/csv; charset=utf-8", "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="gorilla-warden-usage-{time.strftime("%Y%m%d")}.csv"'})
        await resp.prepare(request)
        con = dbm.connect(self.cfg.db)
        try:
            cur = con.execute(f"SELECT {sel} FROM requests WHERE {where} ORDER BY ts", args)

            def text(v):
                # a spreadsheet runs a cell starting with = + - @ as a formula: agent and job names come from agents
                return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") and v != "-" else v
            head = ["time_utc", "time_local", "machine", "warden_id", *self.EXPORT_COLS[1:]]
            first = True
            while True:
                rows = await asyncio.to_thread(cur.fetchmany, 5000)
                if not rows and not first:
                    break
                buf = io.StringIO()
                out = csv.writer(buf, lineterminator="\r\n")
                if first:
                    out.writerow(head)
                    first = False
                for r in rows:
                    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r[0])) if r[0] is not None else ""
                    lt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[0])) if r[0] is not None else ""
                    out.writerow([ts, lt, text(w["machine"]), w["warden_id"], *(text(v) for v in r[1:])])
                await self._write(request, resp, buf.getvalue().encode())
                if not rows:
                    break
        except ConnectionResetError:    # the client went away or stopped reading: nothing more to send
            return resp
        finally:
            con.close()
        await resp.write_eof()
        return resp

    async def set_warden(self, request):
        """Rename this machine (blank: the OS's name again). Its name shows as "agent @ machine" in team views."""
        try:
            return web.json_response(warden.set_machine(self.db, (await request.json()).get("machine")))
        except ValueError as e:
            raise RegistryError(str(e))

    async def set_mode(self, request):
        d = await request.json()
        if not isinstance(d, dict):
            raise RegistryError("expected an object")
        # Disarm (Watch only) loosens; arming doesn't (an unknown mode is refused by set_mode as before)
        if d.get("mode") == "off" and self.reg.mode() != "off":
            if (no := await self._loosen_check(request, d, ["disarm"], [
                    "Disarm Gorilla Warden: it keeps watching but stops no agent."])) is not None:
                return no
        self.reg.set_mode(d.get("mode"))
        return web.json_response({"mode": self.reg.mode()})

    async def add_connection(self, request):
        d = await request.json()
        if d.get("kind") not in KINDS:
            raise RegistryError("choose API key or subscription")
        if d["kind"] == "subscription" and not self.reg.subscriptions(self.cfg.allow_subscriptions):
            raise RegistryError("subscription pass-through is switched off: switch it on above first"
                                if features.SUBSCRIPTIONS else NO_SUBSCRIPTIONS)
        # a new key is on someone's bill, and an agent pointed at it sends there: the same password as replacing a
        # key (third review, the fixer's F-001; an assistant, Nov 28). A key-less one (a subscription, a local provider) doesn't ask.
        key = d.get("api_key")
        what = ["key"] if isinstance(key, str) and key else []
        change = [f"Add provider key {loosen.quoted(str(d.get('name', '')))} with an API key."] if what else []
        if (no := await self._loosen_check(request, d, what, change)) is not None:
            return no
        cid = self.reg.add_connection(d.get("name", ""), d["kind"], d.get("provider", ""), d.get("base_url", ""),
                                      d.get("api_key", ""), d.get("plan", ""), d.get("notes", ""))
        return web.json_response({"id": cid})

    async def edit_connection(self, request):
        d = await request.json()
        if not isinstance(d, dict):
            raise RegistryError("expected an object")
        c = self.reg.connection(int(request.match_info["id"]))
        # a new address or key (initech, Nov 25, item 26 e): where an agent's requests go, and on whose bill
        what = (["address"] if c is not None and "base_url" in d and d["base_url"] != c.base_url else []) + \
               (["key"] if c is not None and d.get("api_key") else [])
        change = ([f"Send the requests of provider key {loosen.quoted(c.name)} to a new address: {d.get('base_url')}."] if "address" in what else []) + \
                 ([f"Replace the API key of provider key {loosen.quoted(c.name)}."] if "key" in what else [])
        if (no := await self._loosen_check(request, d, what, change)) is not None:
            return no
        self.reg.update_connection(int(request.match_info["id"]), **{k: d[k] for k in
                                   ("name", "base_url", "api_key", "plan", "notes", "monthly_budget") if k in d})
        return web.json_response({"ok": True})

    async def delete_connection(self, request):
        self.reg.delete_connection(int(request.match_info["id"]))
        return web.json_response({"ok": True})

    async def test_connection(self, request):
        from . import conntest
        c = self.reg.connection(int(request.match_info["id"]))
        if not c:
            raise RegistryError("no such connection")
        return web.json_response(await conntest.check(c, self.reg.secret(c.id), self.cfg.allow_nonlocal,
                                                     proxy=self.cfg.outbound_proxy))

    async def check_agent(self, request):
        """Has this agent reached Gorilla Warden yet? The wizard polls this after showing the connect snippet."""
        a = self.reg.agent(int(request.match_info["id"]))
        if not a:
            raise RegistryError("no such agent")
        try:
            since = float(request.query.get("since") or 0)
        except ValueError:
            raise RegistryError("since must be a number (seconds since 1970)")
        rows = self.db.execute("SELECT ts, model, status, error, COALESCE(billing,'api'), COALESCE(rules,'') FROM "
                               "requests WHERE tenant=? AND agent=? AND ts>? AND model != '-' ORDER BY ts DESC LIMIT 1",
                               (a.tenant, a.name, since)).fetchall()
        if not rows:
            return web.json_response({"seen": False, "now": time.time(), "message": "No request from this agent yet. Start it (or send "
                                      "one prompt) with the settings above; this updates by itself."})
        ts, model, status, err, billing, rules = rows[0]
        n = self.db.execute("SELECT COUNT(*) FROM requests WHERE tenant=? AND agent=? AND ts>? AND model != '-'",
                            (a.tenant, a.name, since)).fetchone()[0]
        ok = status == 200
        # in plain English, with no status codes or setting names (the initech's 0.6.3 install check, note a)
        msg, limit = check_words(a.name, n, model, status, err, rules)
        return web.json_response({"seen": True, "now": time.time(), "ok": ok, "requests": n, "last_ts": ts, "model": model,
                                  "status": status, "billing": billing, "message": msg, "limit": limit})

    async def probe_agent(self, request):
        """'Test the address' for an agent without a stored key (the wizard's skip path, the initech's Sandbox test #5):
        a free token-count request through this agent's own address, with no key. It shows the route works
        (agent address -> Gorilla Warden -> provider) without spending anything; the provider asking for a key is
        the expected answer, since the agent brings its own sign-in."""
        import aiohttp
        a = self.reg.agent(int(request.match_info["id"]))
        if not a:
            raise RegistryError("no such agent")
        # the connection's format; an agent on its own sign-in: the first format that has a free test call
        c = self.reg.connection(a.connection_id) if a.connection_id else None
        fmts = [PROVIDERS.get(c.provider, {}).get("fmt")] if c else list(providers.ADAPTERS)
        probe = next((p for p in (providers.get(f).address_probe() for f in fmts if f) if p), None)
        if probe is None:
            return web.json_response({"ok": None, "message": "This provider has no free test call. Start your "
                                      "agent; this page turns green on its first request."})
        path, body, headers = probe
        url = f"http://127.0.0.1:{self.cfg.port}/a/{a.tenant}/{a.name}{path}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.post(url, json=body, headers=headers) as r:
                    status = r.status
                    data = await r.json(content_type=None) if r.content_type.endswith("json") else {}
        except Exception as e:
            return web.json_response({"ok": False, "message": "The test didn't reach Gorilla Warden, so it may have "
                                      "stopped. Restart Gorilla Warden, then test again.\nAdvanced: "
                                      f"127.0.0.1:{self.cfg.port}, {type(e).__name__}"})
        msg = ((data.get("error") or {}).get("message") or "") if isinstance(data, dict) else ""
        if status in (401, 403) and "Gorilla Warden" not in msg:     # the provider's refusal, not ours
            return web.json_response({"ok": True, "message": "The address works: Gorilla Warden received the test "
                                      "and passed it to the provider, which asked for a sign-in or key, as expected. "
                                      "Now start your agent with its own sign-in; this page turns green on its first "
                                      "request."})
        if status == 200:
            return web.json_response({"ok": True, "message": "The address works: the test went through Gorilla Warden "
                                      "to the provider and back. Start your agent; this page turns green on its "
                                      "first request."})
        return web.json_response({"ok": False, "message": "The test reached Gorilla Warden, but the answer was an "
                                  f"error: {msg[:300] or 'no details'}\nAdvanced: HTTP {status}"})

    async def add_agent(self, request):
        d = await request.json()
        if not all(isinstance(d.get(k, ""), str) for k in ("tenant", "team")):   # was a 500 from the query below
            raise RegistryError("tenant and team must be text")
        from . import limits as limits_mod   # the single limit-check point; unlimited for now
        store = self.store_counts()
        # as the registry will store them: a blank team is "default"; and in any case, like names
        tenant, team = (d.get("tenant") or "").strip(), (d.get("team") or "default").strip()
        team_new = not self.db.execute("SELECT 1 FROM agents_seen WHERE tenant=? COLLATE NOCASE AND team=? COLLATE "
                                       "NOCASE AND last_ts > ? LIMIT 1", (tenant, team, time.time() - 30 * 86400)).fetchone()
        # an agent already running under this name (by its /a/<tenant>/<agent> address) isn't new: registering it
        # must never be refused, as its requests aren't
        name = d.get("name") if isinstance(d.get("name"), str) else ""
        running = self.db.execute("SELECT 1 FROM agents_seen WHERE tenant=? COLLATE NOCASE AND agent=? COLLATE NOCASE "
                                  "AND last_ts > ? LIMIT 1", (tenant, name.strip(), time.time() - 30 * 86400)).fetchone()
        dec = limits_mod.Decision(True) if running else limits_mod.check_new_agent(self.limits, store[0], store[1], team_new)
        if not dec.ok:
            raise RegistryError("Can't add this agent: " + dec.reason)
        # refused as before if the input isn't valid (a 400 before any password is asked for)
        t, tm, nm, _, _, settings, _ = self.reg.new_agent_input(d.get("tenant", ""), d.get("team", ""), d.get("name", ""),
                                                               d.get("connection_id"), d.get("settings") or {},
                                                               d.get("notes", ""))
        base = self.cfg.agent(t, nm)
        new = Agent(0, t, tm, nm, None, None, True, settings, None).cfg(base)
        floors = loosen.loosened(base, new, self.cfg.loop_threshold)
        what = ([] if loosen.has_limit(new) else ["no limit"]) + floors
        if loosen.has_limit(new) and (_get_on_limit(new) or "warn") != "block":
            what.append("warn only")          # Initech, Nov 25 (item 26 g): a limit that never stops it
        change = ([f"Add agent {loosen.quoted(nm)} with no limit."] if "no limit" in what else []) + \
                 ([f"Add agent {loosen.quoted(nm)} with a limit that only warns, so it isn't stopped."] if "warn only" in what else []) + \
                 loosen.describe(floors, base, new, "agent " + loosen.quoted(nm), self.cfg.loop_threshold)
        if (no := await self._loosen_check(request, d, what, change)) is not None:
            return no
        aid, token = self.reg.add_agent(d.get("tenant", ""), d.get("team", ""), d.get("name", ""),
                                        d.get("connection_id"), d.get("settings") or {}, d.get("notes", ""))
        a = self.reg.agent(aid)
        # always covered by a limit (initech, Nov 16): the Limits for all agents, filled in where none is set
        seeded = self.reg.ensure_all_limits(a.settings if a else None)
        return web.json_response({"id": aid, "token": token, "all_limits": seeded})

    async def edit_agent(self, request):
        d = await request.json()
        aid = int(request.match_info["id"])
        if not isinstance(d, dict):
            raise RegistryError("expected an object")
        a = self.reg.agent(aid)
        if a is not None:
            what, change = self._agent_loosens(a, d["settings"]) if d.get("settings") is not None else ([], [])
            if d.get("enabled") is True and not a.enabled:
                what.append("reconnect")       # Initech, Nov 25 (item 26 a): a disconnected agent let through again
                change.append(f"Reconnect {self._agent_words(a)}.")
            if d.get("connection_id") is not None and d["connection_id"] != a.connection_id:
                # another provider key: where its requests go and on whose bill (third review, the fixer's F-001; an assistant,
                # Nov 28). Checked first, so a wrong id is refused before any password is asked for.
                c = self.reg.connection(self.reg._conn_id(d["connection_id"]))
                if c is None:
                    raise RegistryError("connection not found")
                what.append("connection")
                change.append(f"Switch {self._agent_words(a)} to provider key {loosen.quoted(c.name)}.")
            if (no := await self._loosen_check(request, d, what, change)) is not None:
                return no
        self.reg.update_agent(aid, **{k: d[k] for k in
                              ("team", "connection_id", "settings", "enabled", "notes", "color", "display_name", "job_label")
                              if k in d})
        a = self.reg.agent(aid)
        # saved either way: a limit too small for one request is a warning, never refused (initech, Nov 5)
        return web.json_response({"ok": True, "warnings": self._reserve_warnings(a) if a else []})

    async def delete_history(self, request):
        """*Delete all history now* (initech, Oct 30; gw/store.py delete_history): the request history, cached answers,
        fingerprints, rate-limit readings, the content log's files and the kept alerts. The limits' last-24-h
        totals stay (numbers only), so it can't reset a limit. The user types DELETE to confirm."""
        d = await request.json()
        if not isinstance(d, dict) or d.get("confirm") != "DELETE":
            raise RegistryError("type DELETE to confirm")
        from .store import delete_history, delete_history_copies
        done = await asyncio.to_thread(delete_history, self.cfg.db)
        copies = await asyncio.to_thread(delete_history_copies, self.cfg.db)
        files = await asyncio.to_thread(contentlog.prune, self.cfg.debug_dump_dir, 0, None, True)
        self.alerts.clear()
        self.fleet_alerts.clear()
        self.reg.clear_actions()     # Resume and Release rows, and with them what the loop stop remembers of a Release
        for v in vars(self).values():     # the cached totals: counted afresh from what's left
            if isinstance(v, Rollup):
                with v.lock:
                    v.state = None
        self._sv_cache = {}
        print(f"history deleted from the dashboard: {done['requests']} request rows, {files} content log files"
              + ("" if done.get("vacuum") else "; the file didn't shrink (another program was using it): its space is reused")
              + (f"; also from {copies['cleaned']} older copies of the database" if copies["cleaned"] else "")
              + (f"; could not open, so left as they are: {', '.join(copies['left'])}" if copies["left"] else ""),
              flush=True)
        return web.json_response({"requests": done["requests"], "content_log_files": files,
                                  "shrunk": bool(done.get("vacuum")), "copies": copies["cleaned"],
                                  "copies_left": copies["left"]})

    async def _body(self, request) -> dict:
        """A JSON object body, or {} when there is none (a request with no body still gets its password check)."""
        if not request.can_read_body:
            return {}
        try:
            d = await request.json()
        except ValueError:
            raise RegistryError("expected an object")
        return d if isinstance(d, dict) else {}

    def _agent_or_none(self, request):
        try:
            return self.reg.agent(int(request.match_info["id"]))
        except (ValueError, OverflowError):
            return None          # the registry's own call answers it as before (400), no password asked first

    async def rotate(self, request):
        # Initech, Nov 25 (item 26 f): a new token is a new way in for whoever gets it
        if (a := self._agent_or_none(request)) is not None and (no := await self._loosen_check(
                request, await self._body(request), ["new token"], [f"Make a new token for {self._agent_words(a)}."])) is not None:
            return no
        return web.json_response({"token": self.reg.rotate_token(int(request.match_info["id"]))})

    async def delete_agent(self, request):
        # Initech, Nov 25 (item 26 b): its name then gets the limits for unknown agents, which can be looser
        if (a := self._agent_or_none(request)) is not None and (no := await self._loosen_check(
                request, await self._body(request), ["delete"], [f"Delete {self._agent_words(a)}."])) is not None:
            return no
        self.reg.delete_agent(int(request.match_info["id"]))
        self._gone_cache = None     # its alerts say "agent removed" at once (_removed_agents)
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ onboarding: connect programs on this computer
    SYS_REPORT_MAX = 64 * 1024       # one tray's list: a few hundred bytes per program
    SYS_REPORT_USERS = 64            # users kept (each new one past this drops the oldest)

    async def local_programs(self, request):
        """Linux/macOS system install (initech, Nov 17): the user's tray sends its programs list here (gw/tray.py
        system_report), what the Windows tray leaves in its programs.json, so Programs on this computer shows the
        same rows and statuses. This computer only, with the tray's header, only on the system account. Only kinds,
        yes/no and "subscription"/"key" are kept; on Linux the user is the one whose process holds the connection."""
        from . import connect
        if not self._this_computer(request):
            return web.json_response({"error": "this computer only"}, status=403)
        if request.headers.get("X-GW-Tray") != "1":
            return web.json_response({"error": "missing X-GW-Tray header"}, status=403)
        if os.name == "nt" or not self._system_account():
            return web.json_response({"error": "not a system install"}, status=404)
        if (request.content_length or 0) > self.SYS_REPORT_MAX:
            return web.json_response({"error": "too large"}, status=413)
        raw = b""       # read() gives only what has arrived so far, not the whole body: read to the end (Dec 6)
        while chunk := await request.content.read(16 * 1024):
            raw += chunk
            if len(raw) > self.SYS_REPORT_MAX:
                return web.json_response({"error": "too large"}, status=413)
        try:
            d = json.loads(raw)
        except ValueError:
            return web.json_response({"error": "not JSON"}, status=400)
        if not isinstance(d, dict) or not isinstance(d.get("programs"), dict) or not isinstance(d.get("agents", {}), dict):
            return web.json_response({"error": "not a programs list"}, status=400)
        peer = request.transport.get_extra_info("peername") if request.transport else None
        user = peer_user(peer[1], peer[0]) if peer else None
        if user is None:        # macOS (no /proc): the name the tray gives
            user = d.get("user")
        if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._@-]{0,63}", user):
            return web.json_response({"error": "no user"}, status=400)
        progs, agents = {}, {}
        for k, v in d["programs"].items():
            if k in connect.AGENTS and isinstance(v, dict):
                progs[k] = {"found": v.get("found") is True, "connected": v.get("connected") is True,
                            "signin": v.get("signin") if v.get("signin") in ("subscription", "key") else None}
        for k, v in d.get("agents", {}).items():
            if (k in connect.AGENTS and isinstance(v, dict) and isinstance(v.get("agent"), str)
                    and isinstance(v.get("tenant", "default"), str) and isinstance(v.get("ts"), (int, float))
                    and len(v["agent"]) <= 128 and len(v.get("tenant", "default")) <= 128):
                agents[k] = {"tenant": v.get("tenant", "default"), "agent": v["agent"], "ts": float(v["ts"])}
        self._sys_reports.pop(user, None)
        while len(self._sys_reports) >= self.SYS_REPORT_USERS:
            self._sys_reports.pop(min(self._sys_reports, key=lambda u: self._sys_reports[u][0]))
        self._sys_reports[user] = (time.time(), {"programs": progs, "agents": agents})
        out = {"ok": True}
        want = getattr(self, "_update_now", None)
        if want and time.time() - want["ts"] < self.UPDATE_NOW_TTL_S and want["user"] == user:
            out["update_now"] = want["version"]      # handed out once: this user's tray asks for the password
            self._update_now = None
        return web.json_response(out)

    def onboard_blocked(self) -> str | None:
        """Why this dashboard can't change settings files here (None = it can). The service must run as the user
        whose programs it connects: true for the Linux/macOS user service and a hand-started app, not for the
        Windows service (SYSTEM; the tray does it there) or a container (its home isn't the user's)."""
        if os.environ.get("GW_CONTAINER") or os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
            return ("Gorilla Warden runs in a container here, so it can't change settings on the computers your "
                    "agents run on. Use the lines on each agent's connect page.")
        if os.name == "nt":
            import getpass
            if getpass.getuser().upper().rstrip("$") in ("SYSTEM", os.environ.get("COMPUTERNAME", "").upper()):
                return ("On Windows, connect programs from the Gorilla Warden tray icon: right-click the "
                        "ape icon near the clock (Windows 11 may keep it under the ^ arrow) and choose Connect "
                        "and the program's name.")
        elif self._system_account():
            return SYSTEM_CONNECT_TEXT
        return None

    @staticmethod
    def _system_account(user: str | None = None) -> bool:
        """The Linux/macOS system service (its own account, docs/system-account-design.md): it can't see anyone's
        home folder (ProtectHome), so each user's tray connects that user's programs, as on Windows."""
        from .service import MAC_SYS_USER, SYS_USER
        if user is None:
            try:
                import pwd
                user = pwd.getpwuid(os.geteuid()).pw_name
            except (ImportError, KeyError, AttributeError):
                return False
        return user in (SYS_USER, MAC_SYS_USER)

    def _onboard_env(self):
        from . import connect
        return connect.Env(), os.path.dirname(os.path.abspath(self.cfg.db))

    def connected_progress(self, state: dict | None = None) -> list[dict]:
        """Each program connected from here, and whether it has sent through Gorilla Warden since ("Waiting for
        your agents...", then a green check on its first answered request). Reads the list of connections and
        the request log only, so the dashboard can ask every few seconds."""
        from . import connect
        lists = [(None, state)] if state is not None else self._connection_lists()
        out = []
        for user, st in lists:
            out += self._progress_of(st, user)
        return out

    def user_lists_root(self) -> str | None:
        """On Windows the service (LocalSystem) doesn't connect programs; each user's tray does, and keeps its list
        in that user's %APPDATA%\\GorillaWarden. The dashboard reads those lists (only to show progress)."""
        if os.name == "nt" and self.onboard_blocked():
            return os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "Users")
        return None

    def tray_links(self) -> list[dict]:
        """Windows service: a gorilla-warden:// Connect and Disconnect link per program (not forwarded ones). The
        browser hands the link to the signed-in user's tray program (the installer registers it), which asks first
        and changes that user's settings; the service itself never does. Empty everywhere else."""
        from . import connect
        from .tray import LINK_SCHEME
        system = self._system_report_mode()
        if not self.user_lists_root() and not system:
            return []
        found = self._tray_reports()
        out = []
        for k, spec in connect.AGENTS.items():
            if spec.get("forward"):
                continue
            # how it signs in, as each user's tray found it (gw/tray.py programs_report): one answer only when every
            # user who has it set up agrees; the service can't tell which user is looking
            seen = {r[k].get("signin") for r in found if isinstance(r.get(k), dict) and r[k].get("found")}
            row = {"kind": k, "label": spec["label"], "signin": seen.pop() if len(seen) == 1 and None not in seen else None}
            if not system:      # Linux/macOS system install: no link; Connect is in the ape icon's menu (initech, Nov 17)
                row.update({"connect": f"{LINK_SCHEME}://connect/{k}", "disconnect": f"{LINK_SCHEME}://disconnect/{k}"})
            out.append(row)
        return out

    def _system_report_mode(self) -> bool:
        """The Linux/macOS system service (not a container's): the users' trays send their lists (local_programs)."""
        return (os.name != "nt" and self._system_account()
                and not (os.environ.get("GW_CONTAINER") or os.path.exists("/.dockerenv")
                         or os.path.exists("/run/.containerenv")))

    def _tray_reports(self) -> list[dict]:
        """Each Windows user's programs.json, as their tray last wrote it (gw/tray.py programs_report): the programs
        part only. A file that can't be read or isn't what the tray writes counts as no report."""
        from .tray import PROGRAMS_REPORT
        out = [rep["programs"] for _, rep in getattr(self, "_sys_reports", {}).values()]     # Linux/macOS system install
        for user, d in self._connect_dirs():
            if user is None:
                continue
            try:
                with open(os.path.join(d, PROGRAMS_REPORT), encoding="utf-8") as f:
                    rep = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(rep, dict) and isinstance(rep.get("programs"), dict):
                out.append(rep["programs"])
        return out

    def _connect_dirs(self) -> list[tuple[str | None, str]]:
        """Where Connect keeps its list and backups: the data folder, and on Windows each user's own folder."""
        import glob
        dirs = [(None, os.path.dirname(os.path.abspath(self.cfg.db)))]
        root = self.user_lists_root()
        if root:
            dirs += [(os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(d)))), d) for d in
                     sorted(glob.glob(os.path.join(root, "*", "AppData", "Roaming", "GorillaWarden")))]
        return dirs

    def _connection_lists(self) -> list[tuple[str | None, dict]]:
        from . import connect
        out = []
        for user, d in self._connect_dirs():
            try:
                out.append((user, connect.load_state(d)))
            except (connect.ConnectError, OSError):
                pass
        # Linux/macOS system install: what each user's tray says it connected (local_programs)
        out += [(user, {"agents": rep["agents"]}) for user, (_, rep) in sorted(getattr(self, "_sys_reports", {}).items())]
        return out

    def _progress_of(self, state: dict, user: str | None) -> list[dict]:
        from . import connect
        out = []
        for kind, rec in state.get("agents", {}).items():
            if not isinstance(rec, dict) or rec.get("pending") or kind not in connect.AGENTS \
                    or not isinstance(rec.get("agent"), str):     # a hand-edited list must not stop /api/live
                continue
            since = connect.connected_since(rec)
            key = (rec.get("tenant", "default"), rec["agent"], since)
            ok = self.db.execute("SELECT ts, model FROM requests WHERE tenant=? AND agent=? AND ts>=? AND model != '-' "
                                 "AND status=200 ORDER BY ts LIMIT 1", key).fetchone()
            last = None if ok else self.db.execute(
                "SELECT ts, status, error FROM requests WHERE tenant=? AND agent=? AND ts>=? AND model != '-' "
                "ORDER BY ts DESC LIMIT 1", key).fetchone()
            out.append({"kind": kind, "label": connect.AGENTS[kind]["label"], "agent": f"{key[0]}/{key[1]}", "user": user,
                        "since": since, "restart": connect.AGENTS[kind]["restart"], "restart_how": connect.restart_how(),
                        "ok_ts": ok[0] if ok else None, "model": ok[1] if ok else None,
                        "failed_ts": last[0] if last else None,
                        "problem": explain_failure(last[1], last[2]) if last else None})
        return out

    async def onboard(self, request):
        from . import connect
        why = self.onboard_blocked()
        if why:
            links = self.tray_links()
            return web.json_response({"available": False, "reason": why, "programs": [], "links": links,
                                      "progress": self.connected_progress() if links else [],
                                      "system": self._system_report_mode()})
        env, sdir = self._onboard_env()
        try:
            state = connect.load_state(sdir)
        except connect.ConnectError as e:
            return web.json_response({"available": False, "reason": str(e), "programs": [], "progress": []})
        programs = await asyncio.to_thread(connect.detect, env, self.cfg.port, state)
        return web.json_response({"available": True, "reason": None, "programs": programs,
                                  "progress": self.connected_progress(state), "changed": connect.changed_list(state)})

    async def onboard_connect(self, request):
        from . import connect
        why = self.onboard_blocked()
        if why:
            raise RegistryError(why)
        d = await request.json()
        kind = d.get("kind")
        if kind not in connect.AGENTS:
            raise RegistryError("unknown program")
        env, sdir = self._onboard_env()
        target = None
        if connect.AGENTS[kind].get("forward"):
            a, target = await self._onboard_forward(kind, env, sdir)
        elif d.get("agent_id") is not None:
            a = self.reg.agent(int(d["agent_id"]))
            if a is None:
                raise RegistryError("no such agent")
            conn = self.reg.connection(a.connection_id) if a.connection_id else None
            if conn is not None and conn.kind != "subscription":
                raise RegistryError("Only an agent on its own sign-in can be connected this way: an API-key agent "
                                    "needs its token in the program's settings. Use the lines on its connect page.")
        else:
            # one agent per program, made on first connect: own sign-in (no connection), warn-only like the wizard
            found = self.reg.by_name("default", kind)
            if found:
                a = found[0]
            else:
                self.reg.add_agent("default", "default", kind, None, {"on_limit": "warn"}, "connected from setup")
                a = self.reg.by_name("default", kind)[0]
                self.reg.ensure_all_limits(a.settings)       # always covered by a limit (initech, Nov 16)
        try:
            rec = await asyncio.to_thread(connect.connect, kind, env, sdir, self.cfg.port, a.name, a.tenant,
                                          target)
        except connect.ConnectError as e:
            raise RegistryError(str(e))
        self._set_unlinked([f"{a.tenant}/{a.name}"], False)
        return web.json_response({"ok": True, "agent_id": a.id, "address": rec["address"],
                                  "restart": connect.AGENTS[kind]["restart"], "restart_how": connect.restart_how(env.plat),
                                  "changed": [connect.describe(c) for c in rec["changes"]], "backup": rec["backup"]})

    async def _onboard_forward(self, kind, env, sdir):
        """A program that sends to its own endpoint (Hermes on a local Ollama): agent default/<kind> forwards there
        through a keyless OpenAI-compatible connection (made once, reused), and the program's own key passes
        through. Set up before the program's file is changed, so its first request already works."""
        from . import connect
        from urllib.parse import urlsplit
        label = connect.AGENTS[kind]["label"]
        try:
            if kind in (await asyncio.to_thread(connect.load_state, sdir))["agents"]:
                raise connect.ConnectError(f"{label} is already connected.")
            target = await asyncio.to_thread(connect.forward_target, kind, env, self.cfg.port)
        except connect.ConnectError as e:
            raise RegistryError(str(e))
        mine = f"made when {label} was connected"
        host = urlsplit(target).hostname
        if not self.cfg.allow_nonlocal and host not in config_mod.LOCAL_HOSTS:
            raise RegistryError(f"{label} sends to an outside provider, and this Gorilla Warden is set to send only to "
                                "providers on this computer, so it wasn't connected.\nAdvanced: "
                                f"{target}; allow_nonlocal = false under [upstreams].")
        conn = next((c for c in self.reg.connections() if c.provider == connect.AGENTS[kind]["forward"]["connection"] and c.kind == "api"
                     and not c.has_key and c.base_url == target and c.notes == mine), None)
        found = self.reg.by_name("default", kind)
        if found:
            cur = self.reg.connection(found[0].connection_id) if found[0].connection_id else None
            # only an agent this connect made (on a connection it made) is re-pointed; anything else is the user's
            if found[0].name != kind or cur is None or cur.notes != mine or cur.has_key:
                raise RegistryError(f"An agent named {found[0].name} already exists, so Gorilla Warden left it alone. "
                                    "Either: 1. Rename that agent on the Active AI Agents tab, then click Connect "
                                    f"again; or 2. Set that agent's provider to {label}'s address yourself.\n"
                                    f"Advanced: {target}")
        if conn is None:
            names = {c.name for c in self.reg.connections()}
            name = base = f"{label}'s provider ({host})"
            n = 2
            while name in names:
                name, n = f"{base} {n}", n + 1
            cid = self.reg.add_connection(name, "api", connect.AGENTS[kind]["forward"]["connection"], target, "", notes=mine)
        else:
            cid = conn.id
        if not found:
            self.reg.add_agent("default", "default", kind, cid, {"on_limit": "warn"}, "connected from setup")
        elif found[0].connection_id != cid:
            self.reg.update_agent(found[0].id, connection_id=cid)    # its endpoint moved since the last connect
        return self.reg.by_name("default", kind)[0], target

    async def onboard_disconnect(self, request):
        from . import connect
        why = self.onboard_blocked()
        if why:
            raise RegistryError(why)
        d = await request.json()
        env, sdir = self._onboard_env()
        try:
            before = (await asyncio.to_thread(connect.load_state, sdir)).get("agents", {})
            if d.get("all"):
                out = await asyncio.to_thread(connect.disconnect_all, env, sdir)
            else:
                out = [await asyncio.to_thread(connect.disconnect, d.get("kind"), env, sdir)]
            after = (await asyncio.to_thread(connect.load_state, sdir)).get("agents", {})
        except connect.ConnectError as e:
            raise RegistryError(str(e))
        # the agent stays on the list, "Not connected" (gray), with its history (the initech's review 8, note 4); only Remove
        # an agent deletes it
        self._set_unlinked([f"{r['tenant']}/{r['agent']}" for k, r in before.items()
                            if k not in after and isinstance(r, dict) and "agent" in r], True)
        return web.json_response({"ok": True, "results": out})

    def _unlinked(self) -> dict:
        """Agents whose program was disconnected under Programs on this computer: {"tenant/agent": when}."""
        try:
            d = json.loads(self.reg.get_setting("unlinked") or "{}")
        except ValueError:
            d = {}
        return d if isinstance(d, dict) else {}

    def _set_unlinked(self, keys, on: bool, now: float | None = None):
        if not keys:
            return
        d = self._unlinked()
        for k in keys:
            if on:
                d[k] = now or time.time()
            else:
                d.pop(k, None)
        self.reg.set_setting("unlinked", json.dumps(d))

    # ------------------------------------------------------------ live data
    def _live_snap(self) -> dict:
        """What live_data reads from in-memory state the loop changes: taken on the loop."""
        return {"plan": self.plan_summary(), "alerts": self.alerts.recent(8), "alerts_boot": self.alerts.boot,
                "light": self.light(), "boxes": self.fleet_alerts.on_now()}

    def live_data(self, now: float | None = None, snap: dict | None = None) -> dict:
        now = now or time.time()
        snap = snap if snap is not None else self._live_snap()
        q = lambda sql, *a: self.db.execute(sql, a).fetchall()
        # the tiles count since local midnight, like the agent cards: they used to count the last 24 h, so the top
        # card could show twice an agent card's tokens on the same day (the initech's Sandbox test, #14)
        lt = time.localtime(now)
        day = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        t = self._roll_tiles.totals(self.db, day, now, self.cfg.keep_days).get((), [None] * 8)
        t = [v or 0 for v in t]
        # bloat removed counts answered requests only (as gw.report does): the spend a block or loop stop avoided
        # is an estimate of requests that never ran, not trimming or caching
        active = self.store_counts(now)
        tiles = {"monitored_agents": self.monitored_count(day), "active_agents": active[0], "active_teams": active[1],
                 "tokens": t[0], "api_usd": t[1], "sub_tokens": t[2], "plan": snap["plan"],
                 "subscriptions": features.SUBSCRIPTIONS,     # a build without pass-through shows no plan tile
                 "requests": t[3], "warnings": t[4] or 0,
                 "blocks": t[5] or 0, "loops": t[6] or 0, "saved_usd": max(0.0, t[7] or 0.0),
                 "saved_note": self.savings_note(day, max(0.0, t[7] or 0.0), short=True)}
        # a tile reset shows the count from then on: the figure minus its value at the reset, display only
        shown, since = self.field_resets.shown({f"tile.{k}": tiles[k] for k in ("tokens", "api_usd", "sub_tokens",
                                                "requests", "warnings", "blocks", "loops", "saved_usd")}, day)
        tiles.update({k.split(".", 1)[1]: v for k, v in shown.items()})
        tiles["since"] = {k.split(".", 1)[1]: v for k, v in since.items()}
        m0 = int(now // 60) - 59
        minutes = [(m0 + i) * 60 for i in range(60)]
        per = {}
        # rows stamped after this minute (logged before the wall clock went back) are left out of the charts
        for m, agent, tok in q(f"""SELECT CAST(ts/60 AS INT), tenant || '/' || agent, SUM({TOK}) FROM requests
                                   WHERE ts>? AND ts<? AND {SHOWN} GROUP BY 1, 2""", m0 * 60, (m0 + 60) * 60):
            per.setdefault(agent, [0] * 60)[int(m) - m0] = tok
        ranked = sorted(per, key=lambda a: -sum(per[a]))
        # the Agent Alert System's view of the same tokens (initech, Nov 4, round 2 #9): three totals, by the box each
        # agent is in now (WARNING, CAUTION, running normally), each charted on its own scale
        boxes = snap.get("boxes") or {}
        groups = {"red": [0] * 60, "yellow": [0] * 60, "green": [0] * 60}
        for a, vals in per.items():
            g = groups[boxes.get(a, "green")]
            for i, v in enumerate(vals):
                g[i] += v or 0
        series = [{"agent": a, "tokens": per[a]} for a in ranked[:7]]
        if len(ranked) > 7:
            other = [sum(per[a][i] for a in ranked[7:]) for i in range(60)]
            series.append({"agent": "Other", "tokens": other})
        # blocked = refused by Gorilla Warden (a limit, a loop stop); failed = the provider or the network said no
        # (a refused key, an unknown model, unreachable): shown apart, so a bad key doesn't read as a limit
        ok, blocked, failed = [0] * 60, [0] * 60, [0] * 60
        for m, kind, n in q(f"""SELECT CAST(ts/60 AS INT), CASE WHEN status=200 THEN 0
                                    WHEN rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%' THEN 1 ELSE 2 END,
                                    COUNT(*) FROM requests WHERE ts>? AND ts<? AND {SHOWN} GROUP BY 1, 2""",
                            m0 * 60, (m0 + 60) * 60):
            (ok, blocked, failed)[kind][int(m) - m0] += n
        # data flow: agents -> Gorilla Warden -> connections, last 5 minutes
        agents_reg = {(a.tenant, a.name): a for a in self.reg.agents()}
        conns = {c.id: c for c in self.reg.connections()}
        flows = []
        # GROUP BY +tenant: grouped by the (tenant, agent, ts) index, SQLite read the whole log for 5 minutes of it
        # (0.2 s of every 2.5 s poll with 4M rows, probe round 34a); this way it reads the last 5 minutes by ts
        for tenant, agent, billing, tok, n, last in q(f"""
                SELECT tenant, agent, COALESCE(billing,'api'), SUM({TOK}), COUNT(*), MAX(ts) FROM requests
                WHERE ts>? AND {SHOWN} GROUP BY +tenant, +agent ORDER BY SUM({TOK}) DESC LIMIT 12""", now - 300):
            a = agents_reg.get((tenant, agent))
            c = conns.get(a.connection_id) if a else None
            flows.append({"agent": f"{tenant}/{agent}", "connection": c.name if c else
                          ("Subscription login" if billing == "subscription" else "Default upstream"),
                          "kind": c.kind if c else billing, "tokens": tok, "requests": n, "age": now - last})
        meters = []
        # each agent's spend and tokens since midnight, read with its meters: the page adds what Today has grown by
        # since (recheck 6, watch only at 1,000: Today, read a few seconds before the meters, left Used up to 3.8% ahead)
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        day = {(t, g): (tk, u) for t, g, tk, u in self.db.execute(
            "SELECT tenant, agent, SUM(tokens), SUM(usd) FROM usage_minute WHERE minute >= ? GROUP BY tenant, agent",
            (int(midnight // 60),))}
        for a in self.reg.agents():
            ac = a.cfg(self.cfg.agent(a.tenant, a.name))
            lims = []
            for span, label in ((3600, "hour"), (86400, "day")):
                # the very totals the limit check reads (whole minutes), so a meter can't read low while it blocks
                tok, usd, _ = usage_window(self.db, a.tenant, a.name, now - span, now)
                for lim, used, unit in ((getattr(ac, f"max_tokens_per_{label}"), tok, "tokens"),
                                        (getattr(ac, f"max_usd_per_{label}"), usd, "usd")):
                    if lim is not None:   # 0 is a limit too: it stops (or warns on) every request
                        lims.append({"label": f"{unit}/{label}", "used": used, "limit": lim,
                                     "pct": used / lim * 100 if lim else 100.0})
            tk, u = day.get((a.tenant, a.name), (0, 0.0))
            meters.append({"agent": f"{a.tenant}/{a.name}", "enabled": a.enabled, "mode": ac.on_limit, "limits": lims,
                           "today": {"tokens": tk or 0, "usd": u or 0.0}})
        total, lims = total_cfg(self.reg.total_limits(), self.cfg.machine), []
        for span, label in ((3600, "hour"), (86400, "day")):
            if getattr(total, f"max_tokens_per_{label}") is None and getattr(total, f"max_usd_per_{label}") is None:
                continue
            tok, usd, _ = usage_window(self.db, None, None, now - span, now)
            for lim, used, unit in ((getattr(total, f"max_tokens_per_{label}"), tok, "tokens"),
                                    (getattr(total, f"max_usd_per_{label}"), usd, "usd")):
                if lim is not None:
                    lims.append({"label": f"{unit}/{label}", "used": used, "limit": lim,
                                 "pct": used / lim * 100 if lim else 100.0})
        if lims:   # block or warn follows each agent's own mode, so the card names no mode of its own
            meters.insert(0, {"agent": "All agents (total)", "total": True, "enabled": True, "mode": None, "limits": lims})
        # the last 24 h, as the card says and as the day limits count: since midnight (it followed the tiles' switch
        # to today), a block at 23:50 that still held vanished from the list at 00:00 (probe round 32a)
        events = [{"ts": ts, "agent": f"{tn}/{ag}", "job": job, "status": st, "kind": rule_kind(rules),
                   "text": event_words(rules, err)}
                  for ts, tn, ag, job, st, rules, err in q(
                      """SELECT ts, tenant, agent, job, status, rules, error FROM requests
                         WHERE ts>? AND (rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%' OR rules LIKE '%limit_warn:%'
                                         OR rules LIKE '%near_limit%')
                         ORDER BY ts DESC LIMIT 25""", now - 86400) if rule_kind(rules)]
        events = sorted(events + self._action_events(None, now), key=lambda e: -e["ts"])[:25]
        return {"now": now, "mode": self.reg.mode(), "tiles": tiles, "minutes": minutes, "series": series, "groups": groups,
                "alerts": snap["alerts"], "alerts_boot": snap["alerts_boot"], "light": snap["light"],
                "requests": {"ok": ok, "blocked": blocked, "failed": failed}, "flows": flows, "meters": meters, "events": events,
                "connected": self.connected_progress()}

    def plan_summary(self) -> dict | None:
        """Subscription traffic is shown as use of the plan's limits (the initech), not dollars: the fullest window
        any subscription connection reported, as the provider reports it."""
        best = None
        for conn, lim in (self.hub.conn_limits.items() if self.hub else []):
            for w in providers.plan_windows_any(lim):
                if best is None or w["used"] > best["used"]:
                    best = {**w, "connection": conn, "as_of": lim.get("ts")}
        return best

    def usage_agents_data(self, boxes: dict, now: float | None = None) -> dict:
        """Every agent's tokens in the last 60 minutes (the charts' minutes) and the last 60 seconds, busiest first, with the Agent Alert
        System box it is in now (the Usage tab's "Show as table" in that view; round 2 #9)."""
        now = now or time.time()
        m0 = int(now // 60) * 60
        names = {f"{a.tenant}/{a.name}": a.display_name or a.name for a in self.reg.agents()}
        rows = self.db.execute(f"""SELECT tenant || '/' || agent, SUM({TOK}), SUM(CASE WHEN ts>=? THEN {TOK} ELSE 0 END)
                                   FROM requests WHERE ts>? AND ts<? AND {SHOWN} GROUP BY +tenant, +agent""",
                               (now - 60, m0 - 3540, m0 + 60)).fetchall()
        out = [{"key": k, "name": names.get(k, k.split("/", 1)[-1]), "tokens_60m": int(t or 0),
                "last_min": int(t1 or 0), "box": boxes.get(k, "green")} for k, t, t1 in rows]
        out.sort(key=lambda r: (-r["tokens_60m"], r["key"]))
        return {"rows": out}

    async def usage_agents(self, request):
        return web.json_response(await self._off_loop("usage_agents", self.usage_agents_data, self.fleet_alerts.on_now()))

    async def live(self, request):
        # the report offer too: a part that crashes while the dashboard is open shows up without a reload
        d = await self._off_loop("live", self.live_data, None, self._live_snap())
        return web.json_response({**d, "report_offer": self._report_offer()})

    # ------------------------------------------------------------ data-flow window
    # an agent's own colour when none is set: blue, pink, cyan, violet, slate, magenta, navy, indigo. Never red,
    # amber/orange/yellow or green, so an agent's dot can't read as a status light (initech, Nov 12, colour dot option a);
    # no brown either: it sits next to the warning ink (#8a5a00). The first seven are index.html's --s1..--s7
    PALETTE = ["#2a78d6", "#e761a4", "#0e9bb0", "#ab79f5", "#5b646f", "#bb3b87", "#1f3f8a", "#4a3aa7"]

    def _flow_snap(self) -> dict:
        """What flow_data reads from the event hub and other in-memory state the loop changes: taken on the loop
        (live_inflight also drops silent workers' requests)."""
        hub = self.hub
        if not hub:
            return {"inflight": [], "agent_state": {}, "conn_limits": {}, "storage": None,
                    "admission": dict(self.admission), "light": self.light()}
        return {"inflight": hub.live_inflight(), "agent_state": {k: dict(v) for k, v in hub.agent_state.items()},
                "log": self.flow_log(list(hub.recent)),
                "conn_limits": dict(hub.conn_limits), "storage": hub.storage_trouble(),
                "admission": dict(self.admission), "light": self.light()}

    LOG_KEPT = 8

    @classmethod
    def flow_log(cls, events) -> list[dict]:
        """The data flow's event log: the latest refusals, failures, warnings and queued requests, oldest first; a
        run of the same kind for the same agent is one line with a count (a burst queued is one line, not 50)."""
        out = []
        for e in events:
            t, kind = e.get("type"), e.get("outcome")
            if t == "queued":
                kind = "queued"
            elif t == "user_action":
                kind = e.get("action")     # a person's Resume or Release (initech, Nov 12)
                if kind not in ("resume", "release"):
                    continue
            elif t == "done" and kind == "ok" and e.get("near"):
                kind = "near"    # past 80% of a limit set to stop: listed with the warnings
            elif t != "done" or kind not in ("warn", "watch", "blocked", "loop", "error"):
                continue
            last = out[-1] if out else None
            if last and last["kind"] == kind and last["agent"] == e.get("agent"):
                last.update(ts=e.get("ts"), n=last["n"] + 1)
                continue
            out.append({"ts": e.get("ts"), "kind": kind, "agent": e.get("agent"), "n": 1,
                        "connection": e.get("connection"), "reason": e.get("near") if kind == "near" else e.get("reason")})
        return out[-cls.LOG_KEPT:]

    STOP_CACHE_S = 5.0
    STOP_PRUNE_AT = 1000     # agents' cached lines kept before old ones are dropped

    def _stop_line(self, tenant: str, agent: str, problem_ts, now: float, stop: dict | None = None,
                   usage=None) -> dict | None:
        """A stopped agent's stop for its line and the Agent Alert System (gw/stops.py), kept STOP_CACHE_S per agent.
        Every stopped agent gets its line (the initech's review 5b, note 5: at 1,000 agents some stopped rows had no reason
        line or button: the cache was keyed by the stop's time, a looping agent is stopped again at each request, and
        past 200 entries in 5 s the rest got none). A repeat of the same stop reuses the line for STOP_CACHE_S."""
        cache = self.__dict__.setdefault("_stop_cache", {})
        k = (tenant, agent)
        same = (stop or {}).get("rules") if stop is not None else ("held", problem_ts)
        hit = cache.get(k)
        if hit is not None and now - hit[0] < self.STOP_CACHE_S and hit[1] == same:
            return hit[2]
        if len(cache) > 4 * self.STOP_PRUNE_AT:
            self._stop_cache = cache = {kk: v for kk, v in cache.items() if now - v[0] < self.STOP_CACHE_S}
        try:
            if stop is None:      # stopped longer ago than the snapshot's own rows reach (held by the event hub)
                stop = stops.latest_stop(self.db, tenant, agent, now)
            d = stops.describe(self.db, self.reg, self.cfg, tenant, agent, stop, now, usage) if stop else None
        except (sqlite3.Error, RegistryError, ValueError):
            d = None
        if d is not None:      # the pop-up asks again with fresh numbers; the line needs only these
            d = {k2: d.get(k2) for k2 in ("tenant", "agent", "kind", "line", "action", "shared", "why_not", "ts")}
        cache[k] = (now, same, d)
        return d

    def fleet_summary(self, agents: dict, ids: dict, recent: dict, now: float, mode: str) -> dict:
        """The fleet view (initech, Nov 1; shown above FLEET_VIEW_FROM agents): each agent counted in exactly one box, the
        worst that applies. RED: blocked or loop-stopped (held until its next request that goes through). YELLOW:
        passed a warn-only limit, at 80% or more of a limit set to stop, or REPEATED_ERRORS or more provider errors in
        the last ERROR_WINDOW. GREY: not connected (the initech's walkthrough note 11): registered and never seen in the last 30
        days (agents_seen), or disconnected. IDLE: connected, nothing in flight and no request in the last ACTIVE_S.
        GREEN: the rest (working now, not stopped, not in caution), summed: requests in the last minute and API spend
        today; the five counts add up to the total. RED and YELLOW list their alert entries until acknowledged
        (initech, Nov 2, the Agent Alert System; gw/fleetalerts.py), newest first, FLEET_ROWS rows per box. recent: (tenant,
        agent) -> (requests in the last minute, provider errors in the last ERROR_WINDOW, the latest one's time or
        None)."""
        seen = self.agents_seen(now)
        red, yellow, grey, idle, green = [], [], [], [], {"n": 0, "req_per_min": 0, "spend_today": 0.0}
        # the agents of the green, idle and grey groups, for their boxes' lists (the initech's load review 4, note 7b)
        members = {"green": [], "idle": [], "grey": []}
        for key, a in agents.items():
            k = ids[key]
            n1, errs10, err_ts = recent.get(k, (0, 0, None))
            mem = {"key": key, "name": a["name"], "color": a["color"], "last_ts": a.get("last_ts"),
                   "req_per_min": n1, "spend_today": a.get("spend_today") or 0.0, "enabled": a.get("enabled", True),
                   "registered": bool(a.get("registered"))}
            p = a.get("problem")
            row = {"key": key, "name": a["name"], "color": a["color"], "kind": p, "text": a.get("problem_text"),
                   "ts": a.get("problem_ts")}
            if p in ("blocked", "loop"):
                red.append(row)
            elif p in ("warn", "watch", "near"):
                yellow.append(row)
            elif errs10 >= REPEATED_ERRORS:
                # dated by the latest provider error (row's own time is its problem's: none once a request went
                # through), so the box stays newest first
                yellow.append({**row, "kind": "errors", "ts": err_ts or row["ts"],
                               "text": f"{errs10} provider error{'' if errs10 == 1 else 's'} in the last "
                                       f"{ERROR_WINDOW // 60} minutes"
                               + (f"; latest: {a['problem_text']}" if a.get("problem_text") else "")})
            elif a.get("registered") and (not a.get("enabled") or a.get("unlinked") or not a.get("last_ts") and k not in seen):
                grey.append(key)    # never connected (30 days), disconnected, or its program disconnected: not "running normally"
                members["grey"].append(mem)
            elif not a.get("inflight") and not (a.get("last_ts") and now - a["last_ts"] < ACTIVE_S):
                idle.append(key)    # connected, not working now
                members["idle"].append(mem)
            else:
                members["green"].append(mem)
                green["n"] += 1
                green["req_per_min"] += n1
                green["spend_today"] += a.get("spend_today") or 0.0
        # the boxes' counts are the agents in each state now (they add up to the total); the rows are the alert
        # entries not yet acknowledged, also those whose condition is over (initech, Nov 2, the Agent Alert System)
        self.fleet_alerts.reconcile({r["key"]: (r["kind"], r["ts"], r["text"]) for r in red + yellow}, now)
        every = self.fleet_alerts.since_reset()
        totals = self.fleet_alerts.counts()
        # full names (note 10: "cap" twice was aider/cap and grok/cap): tenant/name, or the display name when one is set
        names = {k: (self._alert_name(k, a["name"], ids[k][1]), a["color"]) for k, a in agents.items()}
        removed = self._removed_agents(names)
        out = {}
        for cls, state in (("red", red), ("yellow", yellow)):
            rows = every[cls]
            # The initech's load review (Nov 12, note 17): a box lists every entry since the last Reset All, acknowledged or
            # not, and its number is how many rows that is. "n": the agents in this state now (they add up to the
            # total with the green line); "listed": the entries not yet acknowledged
            out[cls] = {"n": len(state), "total": len(rows), "count": len(rows),
                        "listed": sum(1 for e in rows if e["acked_ts"] is None),
                        "rows": [self._fleet_row(e, names, removed) for e in rows[:FLEET_ROWS]],
                        # a box's preview (the initech's review 5b, note 8): the newest entries not yet acknowledged, never an
                        # old acknowledged one; both boxes alike
                        "preview": [self._fleet_row(e, names, removed) for e in
                                    itertools.islice((e for e in rows if e["acked_ts"] is None), FLEET_ROWS)],
                        "acked": 0,
                        # for "+N more" (the Agents tab shows only those): the box's agents and the listed ones
                        "keys": sorted({r["key"] for r in state} | {e["agent"] for e in rows}),
                        # each agent's reason now (the Active AI Agents list's status words)
                        "kinds": {r["key"]: r["kind"] for r in state}}
            # an agent the box still lists whose condition is over keeps its colour until Reset All; its newest entry
            # says why on its row's line (self-check 6: such Caution rows had no reason line)
            earlier = out[cls]["earlier"] = {}
            for e in (rows if cls == "yellow" else ()):     # a stopped one has its stop line
                if e["agent"] not in out[cls]["kinds"] and e["agent"] not in earlier:
                    earlier[e["agent"]] = [e["kind"], e["text"]]
        # every count the page shows about agents and alerts, from this one reading (the initech's load review, note 12):
        # the tiles, the summary lines, the box headers, the Gorilla Warden box and the Active AI Agents strip
        counts = {"agents": len(agents), "stopped": len(red), "caution": len(yellow), "running": green["n"],
                  "idle": len(idle), "not_connected": len(grey), "warnings": out["red"]["count"],
                  "cautions": out["yellow"]["count"], "to_acknowledge": out["red"]["listed"] + out["yellow"]["listed"],
                  "registered": sum(1 for a in agents.values() if a.get("registered"))}
        self._fleet_members = members
        # each snapshot's groups, kept a little while: a list opened from a box is the one its title counted (self-check
        # 6 at 1,000 agents: 614 listed under "617 Agents Running", the list from a snapshot a few seconds later)
        self._fleet_snap = snap = getattr(self, "_fleet_snap", 0) + 1
        snaps = self.__dict__.setdefault("_fleet_snaps", {})
        snaps[snap] = members
        for old in [k for k in snaps if k <= snap - FLEET_SNAPS]:
            del snaps[old]
        green["keys"] = sorted(m["key"] for m in members["green"])
        return {"total": len(agents), "show": len(agents) > FLEET_VIEW_FROM, "mode": mode, **out,
                "grey": {"n": len(grey), "keys": sorted(grey)}, "idle": {"n": len(idle), "keys": sorted(idle)},
                "green": green, "counts": counts, "snap": snap,
                "since": totals["since"] or None}

    def _deleted_on_cards(self, per: dict, agents: dict, kinds: dict, conns: dict, cards: dict) -> dict:
        """card name -> the (tenant, agent) keys of today's rows whose agent is gone (deleted: not registered, not seen
        since), each on the card of the provider it used when it was deleted. A provider that has been removed too
        keeps a card for that spend (marked removed); an agent deleted before Warden remembered providers goes on
        the implicit card its billing kind gives, as an unregistered agent does."""
        gone = [tk for tk, v in per.items() if f"{tk[0]}/{tk[1]}" not in agents and (v[0] or v[4] or v[5])]
        if not gone:
            return {}
        try:
            remembered = {(t, ag): (cid, cname) for t, ag, cid, cname in self.db.execute(
                "SELECT tenant, agent, connection_id, connection FROM agents_deleted")}
        except sqlite3.OperationalError:      # a log without the table (or its provider columns) yet
            remembered = {}
        billing = {}
        for (t, ag, b), _ in kinds.items():
            billing.setdefault((t, ag), b)
        out = {}
        for tk in gone:
            cid, cname = remembered.get(tk, (None, None))
            if cid in conns:
                name = conns[cid].name                 # renamed since: its name now
            elif cname:
                name = cname
                if name not in cards:
                    cards[name] = {"name": name, "kind": None, "provider": "", "local": False, "removed": True}
            else:
                name = "Subscription login" if billing.get(tk) == "subscription" else "Default upstream"
                if name not in cards:
                    cards[name] = {"name": name, "kind": billing.get(tk) or "api", "provider": "", "local": False}
            out.setdefault(name, []).append(tk)
        return out

    def flow_data(self, now: float | None = None, snap: dict | None = None, models: bool = False) -> dict:
        now = now or time.time()
        snap = snap if snap is not None else self._flow_snap()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        q = lambda sql, *a: self.db.execute(sql, a).fetchall()
        conns = {c.id: c for c in self.reg.connections()}
        reg_agents = self.reg.agents()
        inflight = snap["inflight"]
        agents, order = {}, 0
        ids = {}    # key -> (tenant, agent): a tenant sent in X-GW-Tenant may itself contain "/"
        for a in reg_agents:
            key = f"{a.tenant}/{a.name}"
            ids[key] = (a.tenant, a.name)
            c = conns.get(a.connection_id)
            agents[key] = {"key": key, "name": a.display_name or a.name, "color": a.color or self.PALETTE[order % 8],
                           "job": a.job_label,
                           "enabled": a.enabled, "connection": c.name if c else None, "kind": c.kind if c else None,
                           "registered": True}
            order += 1
        billed_at = {}
        # in (tenant, agent) order, as the GROUP BY gave them: an unregistered agent's first billing kind wins below
        kinds = self._roll_billing.totals(self.db, midnight, now, self.cfg.keep_days)
        # an agent not registered counts only while it is one: seen today (agents_seen). A deleted agent's rows stay
        # in the log (its spend still counts in the totals), but it isn't an agent, a row or a card member any more
        # (the initech's load review, Nov 12, note 10: 106 deleted agents made the header 1,106 against the tile's 1,000)
        try:
            seen_today = set(q("SELECT tenant, agent FROM agents_seen WHERE last_ts > ?", midnight))
        except sqlite3.OperationalError:
            seen_today = None
        for (tenant, agent, billing), (fmt, last) in sorted(kinds.items(), key=lambda kv: kv[0]):
            key = f"{tenant}/{agent}"
            a = agents.get(key)
            if a and a["registered"] and (a["connection"] is None or a.get("own_login")) and last > billed_at.get(key, 0):
                # registered with no connection: it uses its own login (e.g. Claude Code on a subscription), so
                # it is billed as its latest request was, and a subscription shows as plan use, not dollars
                a["kind"], billed_at[key] = billing, last
                # ...and its traffic goes through an implicit connection, shown like any other (#12)
                a["connection"] = "Subscription login" if billing == "subscription" else "Default upstream"
                a["own_login"] = True
            if key not in agents and (seen_today is None or (tenant, agent) in seen_today):
                ids[key] = (tenant, agent)
                agents[key] = {"key": key, "name": agent, "color": self.PALETTE[order % 8], "enabled": True,
                               "connection": "Subscription login" if billing == "subscription" else "Default upstream",
                               "kind": billing, "registered": False, "fmt": fmt}
                order += 1
        local = {c.name for c in conns.values() if PROVIDERS.get(c.provider, {}).get("key_optional")
                 and ("127.0.0.1" in c.base_url or "localhost" in c.base_url)}
        # every agent's figures since midnight, the connections' 5 h totals and the savings, grouped per agent, not
        # ~5 queries per agent: with 1,000 agents and a busy day those were ~5,000 statements taking 6.5 s, every
        # 10 s (probe round 34a). Kept between polls and topped up with the rows logged since (gw/rollup.py): the
        # one pass over today's rows was still 2.4 s of every poll at 1M requests a day.
        # spend: API-billed requests only; subscription use is API-equivalent dollars nobody pays per token.
        # saved: trimming and caching on answered requests; avoided: what refused requests (a block, a loop stop)
        # would have cost, an estimate of requests that never ran. Shown apart (as gw.report does); a refusal
        # only: an interrupted or failed request's trimming isn't spend avoided
        five = now - 5 * 3600
        t5 = self._roll_5h.totals(self.db, five, now, self.cfg.keep_days)
        per = {k: (v[0] or 0, v[1] or 0, v[2], v[3], *(t5.pop(k, None) or (0, 0)), v[4], v[5])
               for k, v in self._roll_today.totals(self.db, midnight, now, self.cfg.keep_days).items()}
        for k, (tok5, usd5) in t5.items():      # before 5 am: the 5 h reach back into yesterday
            per[k] = (0, 0, None, None, tok5, usd5, None, None)
        per = {k: (*v[:4], v[4] or 0, v[5] or 0, *v[6:]) for k, v in per.items()}
        # a bare column next to MAX(ts) comes from the row with that MAX (SQLite), as ORDER BY ts DESC LIMIT 1 did
        prob_of = {(t, ag): (r, e, ts, job) for t, ag, r, e, ts, job in q(
            "SELECT tenant, agent, rules, error, MAX(ts), job FROM requests WHERE ts>? AND (rules LIKE '%blocked:%' "
            "OR rules LIKE '%loop_halt%' OR rules LIKE '%limit_warn:%' OR rules LIKE '%near_limit%') GROUP BY +tenant, +agent",
            now - 600)}
        # a person's Resume or Release (initech, Nov 12): a stop before it is over
        try:
            acted = {(t, ag): ts for t, ag, ts in q("SELECT tenant, agent, MAX(ts) FROM user_actions WHERE ts>? "
                                                   "AND action IN ('resume', 'release') "
                                                   "GROUP BY tenant, agent", now - 86400)}
        except sqlite3.OperationalError:      # a log without the registry's tables
            acted = {}
        # ...with the fleet view's counts: requests in the last minute, provider errors in the last 10 minutes
        recent, last_of = {}, {}
        for t, ag, s, e, ts, n1, e10 in q(
                f"SELECT tenant, agent, status, error, MAX(ts), SUM(ts > ?), SUM({PROVIDER_ERR}) FROM requests "
                "WHERE ts>? AND model != '-' GROUP BY +tenant, +agent", now - 60, now - ERROR_WINDOW):
            last_of[(t, ag)], recent[(t, ag)] = (s, e, ts), (n1 or 0, e10 or 0, None)
        if any(v[1] >= REPEATED_ERRORS for v in recent.values()):
            # the latest provider error's time, to date those agents' rows in the yellow box (newest first). Its
            # own statement: a second MAX in the query above would break its bare status/error columns, which
            # SQLite takes from the MAX(ts) row only when the query has exactly one MIN or MAX
            for t, ag, e_ts in q(f"SELECT tenant, agent, MAX(ts) FROM requests WHERE ts>? AND model != '-' "
                                 f"AND {PROVIDER_ERR} GROUP BY +tenant, +agent", now - ERROR_WINDOW):
                if (t, ag) in recent:
                    recent[(t, ag)] = (*recent[(t, ag)][:2], e_ts)
        usage = None      # the stopped agents' window totals, read together (gw/stops.py BatchedUsage)
        unlinked = self._unlinked()     # disconnected under Programs on this computer (the initech's review 8, note 4)
        for key, a in agents.items():
            tenant, name = ids[key]
            spend, tok, last, any_unpriced = per.get((tenant, name), (0, 0, None, None))[:4]
            # models with no known price count as $0, so dollar amounts and dollar budgets leave them out
            unpriced = [] if a["connection"] in local or not any_unpriced else [m for m, in q(
                "SELECT DISTINCT model FROM requests WHERE tenant=? AND agent=? AND ts>? AND status=200 AND priced=0 "
                "AND model != '-' AND COALESCE(billing,'api')='api' LIMIT 3", tenant, name, midnight)]
            prob = [prob_of[(tenant, name)]] if (tenant, name) in prob_of else []
            last_req = [last_of[(tenant, name)]] if (tenant, name) in last_of else []
            st = snap["agent_state"].get(key) or {}
            if prob and last_req and last_req[0][2] > prob[0][2] and last_req[0][0] == 200:
                prob = []           # a later request went through: the problem is over (held until then)
            problem = text = problem_ts = None
            kind = rule_kind(prob[0][0]) if prob else None   # the LIKE also matches a pass-through path
            held = st.get("stopped")
            if kind:
                rules, err, problem_ts = prob[0][:3]
                problem = "blocked" if kind == "block" else kind
                text = event_words(rules, err)
            elif held and not (last_req and last_req[0][0] == 200 and last_req[0][2] > held["ts"]):
                # stopped more than 10 minutes ago and nothing went through since (the dashboard saw it live)
                problem, problem_ts = held["kind"], held["ts"]
                text = held["reason"] + ("; stopped" if held["kind"] == "blocked" else "")
            else:
                # the provider or the network refused the agent's latest request (a bad key, an unknown model,
                # unreachable): say so on the agent's row, until a later request gets through
                if last_req and last_req[0][0] not in (200, 499):
                    problem, problem_ts = "failed", last_req[0][2]
                    text = (last_req[0][1] or f"status {last_req[0][0]}")
                    text = (text.replace("upstream stream ended", "the provider's stream ended", 1)
                            .replace("upstream error in", "the provider reported an error in", 1)
                            .replace("upstream ", "the provider answered ", 1))
            if problem in ("blocked", "loop") and acted.get((tenant, name), -1) >= (problem_ts or 0):
                problem = text = problem_ts = None
            if problem in ("blocked", "loop"):
                if usage is None:
                    usage = stops.BatchedUsage(self.db, now)
                a["stop"] = self._stop_line(tenant, name, problem_ts, now,
                                            {"ts": problem_ts, "rules": prob[0][0], "error": prob[0][1],
                                             "job": prob[0][3]} if kind else None, usage)
            seen_ts = st.get("last_ts") or last
            # until it connects again or a request comes through after all
            a["unlinked"] = key in unlinked and not (seen_ts and seen_ts > unlinked[key])
            a.update(spend_today=spend, tokens_today=tok, last_ts=seen_ts,
                     last_tool=st.get("last_tool"), last_tokens=st.get("last_tokens"),
                     inflight=sum(1 for f in inflight if f["agent"] == key), problem=problem, problem_text=text,
                     problem_ts=problem_ts, unpriced=unpriced)
        # models=True (the Active AI Agents tab, not the Dashboard's polls): each agent's model today (its latest)
        # and, per model, the agents that used it today and their spend
        per_model, model_ts = {}, {}
        for (tenant, name, model), (usd, last) in (self._roll_models.totals(self.db, midnight, now, self.cfg.keep_days)
                                                   if models else {}).items():
            key = f"{tenant}/{name}"
            if key not in agents:
                continue
            m = per_model.setdefault(model, {"model": model, "agents": 0, "spend_today": 0.0})
            m["agents"] += 1
            m["spend_today"] += usd or 0.0
            if (last or 0) >= model_ts.get(key, 0):
                agents[key]["model"], model_ts[key] = model, last or 0
        # connections: every registered connection plus implicit ones seen today
        cards = {c.name: {"name": c.name, "kind": c.kind, "provider": c.provider,
                          # a local model server: a keyless-capable preset pointing at this machine
                          "local": c.name in local, "monthly_budget": c.monthly_budget}
                 for c in conns.values()}
        for a in agents.values():
            if a["connection"] and a["connection"] not in cards:
                cards[a["connection"]] = {"name": a["connection"], "kind": a["kind"],
                                          "provider": a.get("fmt") or "", "local": False}
        # a deleted agent's spend today stays on the card of the provider it used (initech, Nov 12: the cards must add
        # up to API spend today; at 1,000 they read $72.15 against $86.60). It isn't an agent there any more
        gone_on = self._deleted_on_cards(per, agents, kinds, conns, cards)
        month = None
        for name, card in cards.items():
            members = [k for k, a in agents.items() if a["connection"] == name]
            tok5 = usd5 = spend = 0.0
            for k in members:
                t5, u5 = per.get(ids[k], (0,) * 6)[4:6]
                tok5 += t5; usd5 += u5
                spend += agents[k]["spend_today"]
            for tk in gone_on.get(name, ()):
                v = per[tk]
                tok5 += v[4]; usd5 += v[5]; spend += v[0] or 0.0
            card.update(tokens_5h=tok5, usd_5h=usd5, spend_today=spend, agents=len(members),
                        inflight=sum(1 for f in inflight if f["connection"] == name),
                        limits=snap["conn_limits"].get(name),
                        plan=providers.plan_windows_any(snap["conn_limits"].get(name)),
                        rate=providers.rate_windows_any(snap["conn_limits"].get(name)))
            if card["local"] and hasattr(os, "getloadavg"):
                card["cpu_load"] = min(1.0, os.getloadavg()[0] / (os.cpu_count() or 1))
            if card.get("monthly_budget"):
                # $ left this month and the runway at the last 5 hours' rate (initech, Oct 19: a budget the user sets;
                # Warden can't read the account's balance). The month's spend of the agents on this connection now
                if month is None:     # the days before today; today's spend is the agents' spend_today
                    month = self._roll_month.totals(self.db, time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)),
                                                    midnight, now)
                used = sum(((month.get(ids[k]) or [0])[0] or 0.0) + (agents[k]["spend_today"] or 0.0) for k in members)
                used += sum(((month.get(tk) or [0])[0] or 0.0) + (per[tk][0] or 0.0) for tk in gone_on.get(name, ()))
                left = card["monthly_budget"] - used
                rate = usd5 / 5
                card.update(month_spend=used, budget_left=left,
                            runway_h=(max(left, 0.0) / rate) if rate > 0 else None)
        rpm, answered = q("SELECT COUNT(*), COALESCE(SUM(status < 400), 0) FROM requests WHERE ts>? AND model != '-'",
                          now - 60)[0]
        # saved is added up signed (a first cache write costs a little more), then shown as at least 0: the same
        # count as the top tile and the savings box
        saved = max(sum(r[6] or 0.0 for r in per.values()), 0.0)
        avoided = sum(r[7] or 0.0 for r in per.values())
        note = self.savings_note(midnight, saved)
        # the last 24 hours, spend and saved per clock hour (the current one last), for the bars under the flow
        h0 = int(now // 3600) - 23
        hrs = self._roll_hours.totals(self.db, h0 * 3600, now, self.cfg.keep_days)
        hours = [{"t": h * 3600, "spent": (hrs.get((h,)) or [0, 0])[0] or 0.0,
                  "saved": max((hrs.get((h,)) or [0, 0])[1] or 0.0, 0.0)} for h in range(h0, h0 + 24)]
        rank = {"blocked": 0, "loop": 0, "failed": 1, "warn": 1, "watch": 1, "near": 1, None: 2}
        ordered = sorted(agents.values(), key=lambda a: (rank[a["problem"]], -(a["last_ts"] or 0)))
        mode = self.reg.mode()
        # every API-billed request today, a deleted agent's too (as the API spend tile counts it)
        spent = sum(v[0] or 0.0 for v in per.values())
        shown, since = self.field_resets.shown({"flow.spent": spent, "flow.saved": saved, "flow.avoided": avoided},
                                               midnight)
        # the caution light with the boxes, from the same moment: the dashboard refreshes both together after a stop
        return {"now": now, "mode": mode, "admission": snap["admission"], "light": snap.get("light"),
                "storage": snap["storage"], "agents": ordered,
                "fleet": self.fleet_summary(agents, ids, recent, now, mode),
                "connections": list(cards.values()), "hours": hours,
                **({"models": sorted(per_model.values(), key=lambda m: (-m["spend_today"], -m["agents"], str(m["model"])))}
                   if models else {}), "log": snap.get("log", []),
                "warden": {"req_per_min": rpm, "answered_per_min": answered, "inflight": len(inflight),
                           "saved_today": shown["flow.saved"], "avoided_today": shown["flow.avoided"],
                           "spent_today": shown["flow.spent"], "saved_note": note,
                           "since": {k.split(".", 1)[1]: v for k, v in since.items()}}}

    SHORT_NOTES = {"none": "no requests yet today", "off": "disarmed (watch only)", "sub": "subscription: not modified",
                   "disabled": "trimming and caching off", "lean": "nothing to trim yet"}

    # the savings box (plan D, #18): where the estimate comes from, by source, with the counts behind it
    SAVINGS_SOURCES = (
        ("cache", "Answered from Gorilla Warden's cache",
         "An identical request from the same owner got the stored answer; the provider wasn't called, so the "
         "whole list price of that request counts."),
        ("trim", "Smaller requests (trimming, cache markers)",
         "The list price of the request as the agent sent it, minus what the provider billed for the version "
         "Gorilla Warden sent. Cache markers make the first request of a conversation cost a little more (cache "
         "write) and later ones much less (cache read); both are counted, so this can be below zero early on."),
        ("route", "Routed to a cheaper model (opt-in)",
         "The original model's list price for the request, minus what the cheaper model cost (a routed request that "
         "was also trimmed counts here in full; a cheaper answer that was rejected and retried counts its cost "
         "here). Only agents with routing turned on."),
        ("other", "Nothing taken off",
         "Answered requests Gorilla Warden left as they were (nothing to trim, no cache hit), so list price and "
         "billed are the same."),
    )

    def savings_data(self, days: float, now: float | None = None, db=None) -> dict:
        """One pass over the period's rows (a 30-day box on a busy machine reads millions of them)."""
        now = now or time.time()
        db = db or self.db
        since = now - days * 86400
        # routed = the proxy's routed: tag (the served model alone can differ for a dated snapshot or a fallback);
        # a failed routing attempt's cost (route_rejected) belongs to routing too, not to trimming
        src = """CASE WHEN cache_hit=1 THEN 'cache' WHEN rules LIKE '%routed:%' OR rules LIKE '%route_rejected:%' THEN 'route'
                      WHEN rules LIKE '%trim:%' OR rules LIKE '%markers:%' THEN 'trim' ELSE 'other' END"""
        sub = f"billing='subscription' AND {SHOWN}"
        out = db.execute(
            f"""SELECT CASE WHEN status=200 AND model != '-' AND {API_BILLED} THEN {src} END, COUNT(*),
                       COALESCE(SUM(COALESCE(baseline_usd, cost_usd)), 0), COALESCE(SUM(cost_usd), 0),
                       COALESCE(SUM(status != 200 AND rules LIKE '%loop_halt%'), 0),
                       COALESCE(SUM(status != 200 AND rules LIKE '%blocked:%'), 0),
                       COALESCE(SUM(CASE WHEN status != 200 AND (rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%')
                                         THEN MAX(baseline_usd - cost_usd, 0) END), 0),
                       COALESCE(SUM({sub}), 0), COALESCE(SUM(CASE WHEN {sub} THEN {TOK} END), 0),
                       COALESCE(SUM({sub} AND rules LIKE '%loop_halt%'), 0),
                       COALESCE(SUM({sub} AND rules LIKE '%blocked:%'), 0)
                FROM requests WHERE ts>? AND ts<=? GROUP BY 1""", (since, now)).fetchall()
        rows = {r[0]: r[1:4] for r in out if r[0] is not None}
        tot = [sum(r[i] for r in out) for i in range(4, 11)]
        sources = []
        for key, label, how in self.SAVINGS_SOURCES:
            n, base, cost = rows.get(key, (0, 0.0, 0.0))
            if n:
                sources.append({"key": key, "label": label, "how": how, "requests": n, "list_usd": round(base, 6),
                                "billed_usd": round(cost, 6), "saved_usd": round(base - cost, 6)})
        api_n = sum(r[0] for r in rows.values())
        list_usd, billed = sum(r[1] for r in rows.values()), sum(r[2] for r in rows.values())
        return {"days": days, "since": since,
                "api": {"requests": api_n, "list_usd": round(list_usd, 6), "billed_usd": round(billed, 6),
                        "saved_usd": round(list_usd - billed, 6),
                        "pct": round(100 * (list_usd - billed) / list_usd, 1) if list_usd > 0 else None,
                        "sources": sources},
                "avoided": {"loops": tot[0], "blocks": tot[1], "usd": round(tot[2], 6),
                            "how": "Estimate, counted apart from savings, as on the data-flow card"
                                   + (" (subscription traffic included, at API-equivalent prices)"
                                      if features.SUBSCRIPTIONS else "") + ": a stopped loop counts up to 10 times "
                                   "the agent's last request (no more than its job budget had left); a blocked "
                                   "request counts once. These requests never ran, so nobody can know their real "
                                   "cost."},
                "subscription": {"requests": tot[3], "tokens": tot[4], "loops": tot[5], "blocks": tot[6],
                                 "how": "Subscription traffic is passed through unchanged: monitored and guarded "
                                        "(usage, loop stops, limits), never trimmed or cached, so it saves no money "
                                        "here; its value is the loops and runaways stopped." if features.SUBSCRIPTIONS
                                        else ""},
                "how": ["Savings are counted only for answered requests billed to an API key.",
                        "List price = what the request as the agent sent it would have cost at the prices in Gorilla "
                        "Warden's price table; billed = what the provider reported for what was actually sent, "
                        "priced the same way.",
                        "Saved = list price minus billed, added up over the requests (a request that cost a little "
                        "more, like a first cache write, counts against the total). Percent = saved / list price.",
                        "Each request counts under one source: Warden's cache first, then routing, then trimming.",
                        "All dollar amounts are estimates from the price table, not the provider's invoice."]}

    def _savings_fresh(self, days: float) -> dict:
        """For the endpoint: on a connection of its own (runs in a thread), kept briefly so open tabs share it."""
        hit = self._sv_cache.get(days)
        if hit and time.time() - hit[0] < (20 if days <= 1 else 300):
            return hit[1]
        con = dbm.connect(self.cfg.db)
        try:
            d = self.savings_data(days, db=con)
        finally:
            con.close()
        self._sv_cache[days] = (time.time(), d)
        return d

    async def savings(self, request):
        try:
            days = float(request.query.get("days", "1"))
        except ValueError:
            days = float("nan")
        if not (0 < days <= 3650):
            return web.json_response({"error": "days must be more than 0 and at most 3650"}, status=400)
        return web.json_response(await asyncio.to_thread(self._savings_fresh, days))

    def savings_note(self, since: float, saved: float, short: bool = False) -> str | None:
        """See _savings_note; short=True: a few words for a dashboard tile (the flow card has the full sentence)."""
        r = self._savings_note(since, saved)
        return None if r is None else (self.SHORT_NOTES[r[0]] if short else r[1])

    def _savings_note(self, since: float, saved: float) -> tuple[str, str] | None:
        """Why little or nothing was saved since `since`, in plain words; None when savings speak for themselves.
        A bare "$0.00 saved" looked broken (the initech's Sandbox test, #17). Subscription traffic is passed through
        unchanged on purpose (initech, Oct 7), so for it the point is what was monitored and guarded."""
        if saved >= 0.005:
            return None
        api, sub, loops = self.db.execute(
            f"SELECT COALESCE(SUM(status=200 AND {API_BILLED}),0), COALESCE(SUM(status=200 AND billing='subscription'),0), "
            "COALESCE(SUM(rules LIKE '%loop_halt%'),0) FROM requests WHERE ts>? AND model != '-'", (since,)).fetchone()
        if not api and not sub:
            return "none", "No answered requests yet today."
        if self.reg.mode() == "off":
            return "off", "Gorilla Warden is disarmed (watch only): requests pass through unchanged and nothing is trimmed or stopped; limits and loops are still flagged."
        loop_txt = f", {loops} loop{'s' if loops != 1 else ''} stopped" if loops else ""
        if sub and not api:
            tok = self.db.execute(f"SELECT COALESCE(SUM({TOK}),0) FROM requests WHERE ts>? AND status=200 AND "
                                  "billing='subscription'", (since,)).fetchone()[0]
            return "sub", (f"Subscription traffic: monitored and guarded, not modified ({sub} requests, "
                    f"{fmt_tokens(tok)} tokens{loop_txt}).")
        if not (self.cfg.trim or self.cfg.cache_markers or self.cfg.exact_cache):
            return "disabled", "Trimming and caching are switched off in the settings."
        return "lean", ("Nothing to trim so far: the API requests were already lean, or the agent caches its own prompts"
                + (f". Subscription traffic is passed through unchanged" if sub else "") + f"{loop_txt}.")

    async def relay_in(self, request):
        """Events from proxy worker processes (multi-process setup). Local, secret-protected."""
        from .events import relay_token
        if not self.relay_secret or not hmac.compare_digest(
                request.headers.get("X-GW-Relay", "").encode("utf-8", "surrogateescape"),
                relay_token(self.relay_secret).encode()):
            return web.json_response({"error": "forbidden"}, status=403)
        if self.hub:
            for ev in await request.json():
                self.hub.publish(ev)
        return web.json_response({"ok": True})

    async def flow(self, request):
        # ?models=1: with each agent's model and today's spend per model (the Active AI Agents tab)
        models = request.query.get("models") == "1"
        return web.json_response(await self._off_loop("flow+models" if models else "flow", self.flow_data, None,
                                                      self._flow_snap(), models))

    async def flow_stream(self, request):
        """Server-Sent Events: live request events for the data-flow window."""
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        if not self.hub:
            try:
                await self._write(request, resp, b"event: unavailable\ndata: {}\n\n")
            except ConnectionResetError:
                pass
            return resp
        queue = self.hub.subscribe()
        try:
            await self._write(request, resp, b"event: hello\ndata: {}\n\n")
            checked = time.monotonic()
            while True:
                if time.monotonic() - checked > self.STREAM_CHECK_S:   # signed out or expired since it opened: stop sending
                    if not self._session_ok(request):
                        break
                    checked = time.monotonic()
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=self.STREAM_CHECK_S)
                    if ev is None:      # shutting down
                        break
                    await self._write(request, resp, f"data: {json.dumps(ev)}\n\n".encode())
                except asyncio.TimeoutError:
                    if not self._session_ok(request):
                        break
                    checked = time.monotonic()
                    await self._write(request, resp, b": keep-alive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.hub.unsubscribe(queue)
        return resp

    async def index(self, request):
        return web.FileResponse(os.path.join(STATIC, "index.html"),
                                headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                         "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                                    "script-src 'self'; frame-ancestors 'none'"})

    async def script(self, request):
        # the page's script is a file, not inline, so the CSP can forbid inline script: injected markup that slips
        # past esc() (an onerror= attribute, a <script>) doesn't run
        return web.FileResponse(os.path.join(STATIC, "app.js"),
                                headers={"Cache-Control": "no-store", "Content-Type": "text/javascript; charset=utf-8",
                                         "X-Content-Type-Options": "nosniff"})


def make_ui_app(cfg: config_mod.Config, registry: Registry, hub=None) -> web.Application:
    httpserver.install()
    ui = UI(cfg, registry, hub)
    seeded = registry.seed_all_limits_once()       # an install from before the fix, once (initech, Nov 16)
    if seeded:
        print(f"Limits for all agents filled in (none was set): {json.dumps(seeded)}. Change them on the Limits tab.",
              flush=True)
    app = web.Application(middlewares=[ui.guard])
    httpserver.close_unframed_http10(app)

    async def close_db(_app):        # Windows keeps open database files locked after shutdown otherwise
        await asyncio.to_thread(ui.alerts.close)      # its last writes first
        await asyncio.to_thread(ui.fleet_alerts.close)
        for c in (ui.db, getattr(registry, "db", None)):
            try:
                if c is not None:
                    c.close()
            except sqlite3.Error:
                pass
    app.on_cleanup.append(close_db)
    app.on_startup.append(ui.watch_admission)
    app.on_startup.append(ui.watch_health)
    app.on_startup.append(ui.housekeeping)
    app.on_startup.append(ui.settings_copy)
    app.on_startup.append(ui.update_check)
    if hub:
        async def end_streams(app):
            hub.close()
        app.on_shutdown.append(end_streams)
    r = app.router
    r.add_get("/", ui.index)
    r.add_get("/app.js", ui.script)
    r.add_get("/flaming-ape-head.png", lambda request: web.FileResponse(os.path.join(STATIC, "flaming-ape-head.png"),
                                                                         headers={"Cache-Control": "max-age=86400"}))
    r.add_get("/favicon.ico", lambda request: web.FileResponse(os.path.join(STATIC, "gorilla-warden.ico"),
                                                               headers={"Cache-Control": "max-age=86400"}))
    r.add_get("/api/session", ui.session)
    r.add_post("/api/setup", ui.setup)
    r.add_post("/api/login", ui.login)
    r.add_post("/api/logout", ui.logout)
    r.add_post("/api/password", ui.change_password)
    r.add_get("/api/state", ui.state)
    r.add_get("/api/live", ui.live)
    r.add_get("/api/usage/agents", ui.usage_agents)
    r.add_get("/api/flow", ui.flow)
    r.add_get("/api/flow/stream", ui.flow_stream)
    r.add_post("/internal/events", ui.relay_in)
    r.add_post("/api/mode", ui.set_mode)
    r.add_post("/api/limits", ui.set_limits)
    r.add_post("/api/warden", ui.set_warden)
    r.add_get("/api/export.csv", ui.export_csv)
    r.add_post("/api/export-ticket", ui.export_ticket)
    r.add_get("/api/savings", ui.savings)
    r.add_post("/api/subscriptions", ui.set_subscriptions)
    r.add_post("/api/updates", ui.set_updates)
    r.add_post("/api/update-now", ui.update_now)
    r.add_post("/api/update-later", ui.update_later)
    r.add_post("/api/report", ui.problem_report)
    r.add_post("/api/report/offer-seen", ui.report_offer_seen)
    r.add_post("/api/uac-caution/seen", ui.uac_caution_seen)
    r.add_get("/api/alerts", ui.get_alerts)
    r.add_post("/api/alerts", ui.set_alerts)
    r.add_post("/api/alerts/email", ui.set_alert_email)
    r.add_post("/api/alerts/email/test", ui.test_alert_email)
    r.add_get(r"/api/alerts/{id:\d+}", ui.get_alert)
    r.add_post("/api/alerts/ack", ui.ack_alerts)
    r.add_post("/api/fleet/ack", ui.ack_fleet)
    r.add_get("/api/fleet/recall", ui.fleet_recall)
    r.add_get("/api/fleet/list", ui.fleet_list)
    r.add_get("/api/fleet/unacked", ui.fleet_unacked)
    r.add_get("/api/events", ui.events)
    r.add_post("/api/fleet/reset", ui.reset_fleet)
    r.add_get("/api/agents/stop", ui.agent_stop)
    r.add_post("/api/agents/resume", ui.resume_agent)
    r.add_post("/api/agents/release", ui.release_agent)
    r.add_post("/api/field-reset", ui.reset_field)
    r.add_get("/api/known-limits", ui.known_limits)
    r.add_post("/api/known-limits/accept", ui.known_limits_accept)
    r.add_get("/local/notices", ui.local_notices)
    r.add_get("/local/light", ui.local_light)
    r.add_post("/local/light/ack", ui.local_light_ack)
    r.add_post("/local/programs", ui.local_programs)
    r.add_post("/api/connections", ui.add_connection)
    r.add_patch("/api/connections/{id}", ui.edit_connection)
    r.add_delete("/api/connections/{id}", ui.delete_connection)
    r.add_post("/api/connections/{id}/test", ui.test_connection)
    r.add_post("/api/agents", ui.add_agent)
    r.add_get("/api/onboard", ui.onboard)
    r.add_post("/api/onboard/connect", ui.onboard_connect)
    r.add_post("/api/onboard/disconnect", ui.onboard_disconnect)
    r.add_get("/api/agents/{id}/check", ui.check_agent)
    r.add_post("/api/agents/{id}/probe", ui.probe_agent)
    r.add_patch("/api/agents/{id}", ui.edit_agent)
    r.add_post("/api/agents/{id}/rotate", ui.rotate)
    r.add_post("/api/history/delete", ui.delete_history)
    r.add_delete("/api/agents/{id}", ui.delete_agent)
    app["ui"] = ui
    return app
