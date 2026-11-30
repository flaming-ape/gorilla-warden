# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Connections (where requests go, with which credential) and agents (who is
calling, with which limits), edited from the UI and read by the proxy.

Connection kinds:
  api           Gorilla Warden holds the provider key (encrypted) and injects
                it. Agents authenticate to Gorilla Warden with their own
                revocable "gw-..." token and never see the real key.
  subscription  The agent keeps its own login (e.g. Claude Code signed in with
                Pro/Max); Gorilla Warden passes it through untouched. Only
                account details are stored, never the login.
"""
import contextlib
import json
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, fields, replace
from urllib.parse import urlparse

from . import db as dbm, features
from .config import AgentCfg, TenantCfg, check_settings, fold_name
from .store import private_path
from .vault import Vault, hint, new_agent_token, token_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, provider TEXT NOT NULL,
  base_url TEXT NOT NULL, secret BLOB, key_hint TEXT, plan TEXT, notes TEXT, created REAL);
CREATE TABLE IF NOT EXISTS agents(
  id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, team TEXT NOT NULL, name TEXT NOT NULL,
  connection_id INTEGER REFERENCES connections(id), token_hash TEXT, token_hint TEXT,
  enabled INTEGER NOT NULL DEFAULT 1, settings TEXT NOT NULL DEFAULT '{}', notes TEXT, created REAL,
  UNIQUE(tenant, name));
CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS registry_version(id INTEGER PRIMARY KEY CHECK (id = 1), v INTEGER);
CREATE TABLE IF NOT EXISTS user_actions(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, tenant TEXT NOT NULL, agent TEXT NOT NULL, action TEXT NOT NULL,
  text TEXT, memory TEXT);
INSERT INTO registry_version VALUES(1, 0) ON CONFLICT DO NOTHING;
"""

from .providers.catalog import CATALOG as PROVIDERS  # noqa: E402  (connection presets live with the adapters)
KINDS = ("api", "subscription")
STOP_ACTIONS = ("resume", "release")     # the user actions that end a stop (an acknowledge or a Reset All doesn't)
LIMIT_FIELDS = [f.name for f in fields(AgentCfg) if f.name != "route_map"]
# the config file's guards a registered agent keeps unless the dashboard sets its own (Agent.cfg)
BASE_FIELDS = [f for f in LIMIT_FIELDS if f.startswith("max_")] + ["allowed_models", "allowed_paths", "loop_threshold",
                                                                    "unpriced", "standin_usd_per_mtok", "answer_cap"]
# the dashboard's limits for agent names Warden doesn't know (child agents, a renamed copy: the initech's baseline test 4b)
UNKNOWN_FIELDS = ["on_limit", *BASE_FIELDS]
# the dashboard's total for all agents on this Warden, as the config file's [machine]
TOTAL_FIELDS = [f.name for f in fields(TenantCfg)]
# a Release (initech, Nov 12) is remembered this long: the released run is then counted from scratch again
RELEASE_KEEP_S = 24 * 3600
# the total for all agents filled in when none is set (initech, Nov 16; the old setup guide's default, Nov 11)
DEFAULT_TOTAL_USD_PER_DAY = 50.0
# a new agent's limits that agent names Warden doesn't know get when none is set (its rolling and per-job caps)
UNKNOWN_SEED_FIELDS = ["max_tokens_per_hour", "max_tokens_per_day", "max_usd_per_hour", "max_usd_per_day",
                       "max_job_tokens", "max_job_cost_usd"]
RELEASES_PER_AGENT = 20          # the latest releases of one agent the loop stop reads
ACTIONS_KEEP_S = 7 * 86400       # Resume and Release rows kept (the Limit events list shows the last 24 hours)


def unknown_cfg(settings: dict, base: AgentCfg) -> AgentCfg:
    """An agent name Warden doesn't know: the config file's entry for it (`<tenant>/*`, `*/*` or the built-in
    default) with the dashboard's limits for unknown agents on top. As for a registered agent (Agent.cfg), the
    dashboard's value counts where it sets one, the config's is kept where it doesn't, and block stays block."""
    if not settings:
        return base
    known = {k: v for k, v in settings.items() if k in UNKNOWN_FIELDS and v is not None}
    if base.on_limit == "block":
        known["on_limit"] = "block"
    return replace(base, **known)


def total_cfg(settings: dict, base: TenantCfg) -> TenantCfg:
    """The caps across every agent on this Warden: the config file's [machine] and the dashboard's total both
    apply, so where both set one the lower counts (neither can loosen the other)."""
    out = {}
    for k in TOTAL_FIELDS:
        vals = [v for v in (getattr(base, k), settings.get(k)) if v is not None]
        out[k] = min(vals) if vals else None
    return TenantCfg(**out)


@dataclass
class Connection:
    id: int
    name: str
    kind: str
    provider: str
    base_url: str
    key_hint: str | None
    plan: str | None
    notes: str | None
    has_key: bool
    monthly_budget: float | None = None   # what the user means to spend on it a month (USD): the card's $ left and runway

    def public(self) -> dict:
        return asdict(self)


@dataclass
class Agent:
    id: int
    tenant: str
    team: str
    name: str
    connection_id: int | None
    token_hint: str | None
    enabled: bool
    settings: dict
    notes: str | None
    color: str | None = None
    display_name: str | None = None
    job_label: str | None = None    # what the agent does, set by the user (e.g. "coding"): shown in the data flow

    def cfg(self, base: AgentCfg | None = None) -> AgentCfg:
        """The agent's settings from the dashboard. With `base` (the config file's entry for this agent, or its
        `<tenant>/*` / `*/*` default), the config's limits are kept where the dashboard sets none, and a config
        `on_limit = "block"` stays block: registering an agent must never silently drop a limit."""
        known = {k: v for k, v in self.settings.items() if k in LIMIT_FIELDS}
        if base is not None:
            for k in BASE_FIELDS:
                if known.get(k) is None and getattr(base, k) is not None:
                    known[k] = getattr(base, k)
            if base.on_limit == "block":
                known["on_limit"] = "block"
        return AgentCfg(**known)

    def public(self) -> dict:
        return asdict(self)


class RegistryError(ValueError):
    pass


NAME_MAX = 64     # tenant, team and agent names: part of the agent's address
JOB_LABEL_MAX = 30   # an agent's job name in the data flow ("coding", "reviewing PRs"): one short phrase
CONN_NAME_MAX = 100   # connection names: shown on the dashboard's cards and lists (5000 characters was saved)


def _origin(url: str) -> tuple:
    u = urlparse(url or "")
    return (u.scheme.lower(), (u.hostname or "").lower(), u.port)


def check_key(key: str):
    """A key pasted across a line wrap keeps its inner line break: no provider key has one, and it can't go into a
    request header (every request through the connection would fail before it is sent)."""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in key):
        raise RegistryError("the API key contains a line break, space or tab: paste it again on one line")


# a setting the dashboard's form sent that can't be saved (the form normally prevents it): plain words first, the
# field's own name on the Advanced line (initech, Nov 18: S44)
SETTING_NOT_VALID = "One of these settings isn't valid, so nothing was saved. Check the values you entered and save again."
SETTINGS_NOT_SAVED = "These settings couldn't be saved. Reload the page and try again."


def check_base_url(url: str) -> None:
    if not url.strip().lower().startswith(("http://", "https://")):     # "HTTP://" too (caps lock, a phone)
        raise RegistryError("The server address must start with http:// or https://")
    if "@" in urlparse(url.strip()).netloc:
        # Gorilla Warden sends the key in a header; a name or password in the URL can't be combined with it
        raise RegistryError("The server address must not contain a user name or password; put the key in the API key field")
    u = urlparse(url.strip())
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "?#" for c in url.strip()):
        # the proxy appends the request's path to this address: after a ?query or #fragment it lands in the
        # query or is dropped, and a space inside breaks the URL; every request through it failed
        raise RegistryError("The server address must be a plain address without spaces, ? or #, e.g. http://127.0.0.1:11434")
    try:
        u.port     # a port out of range was stored, then failed every request and blocked editing the address
    except ValueError:
        raise RegistryError("The number after the colon in the server address must be 1 to 65535")
    if not u.hostname:
        raise RegistryError("The server address needs a computer name, e.g. http://127.0.0.1:11434")


def _clean_base(url: str) -> str:
    """The address as stored: the proxy appends the request's path (/v1/...) to it, so a trailing /v1 (how OpenRouter,
    Groq and others document their base URLs) sent every request to /v1/v1/... (a 404)."""
    url = url.strip().rstrip("/")
    if url.lower().startswith(("http://", "https://")):      # the scheme in small letters, as compared elsewhere
        scheme, rest = url.split(":", 1)
        url = scheme.lower() + ":" + rest
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def _fold(tenant: str, name: str) -> tuple[str, str]:
    return fold_name(tenant), fold_name(name)


class Registry:
    def __init__(self, db_path: str, vault: Vault):
        private_path(db_path)
        self.path = db_path
        self._tl = threading.local()
        self.db = dbm.connect(db_path)
        if not self._has_schema():      # its INSERT takes the write lock: skipped, so a locked database still starts
            dbm.script(self.db, SCHEMA)
        self._upgrade_columns()
        self.vault = vault
        self._cache_v = -1
        self._checked = 0.0
        self._by_token: dict[str, tuple[Agent, Connection | None]] = {}
        self._by_name: dict[tuple[str, str], tuple[Agent, Connection | None]] = {}
        self._by_folded: dict[tuple[str, str], tuple[Agent, Connection | None]] = {}
        self._releases: dict[tuple[str, str], list[tuple[float, tuple]]] = {}

    # ------------------------------------------------------------ reads


    def _has_schema(self) -> bool:
        """Every table SCHEMA makes, and its version row, already there (reads only: they never wait for a lock)."""
        try:
            for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA):
                self.db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchall()
            return self.db.execute("SELECT 1 FROM registry_version WHERE id=1").fetchone() is not None
        except dbm.OperationalError:
            return False

    def _upgrade_columns(self) -> None:
        """Columns added since the first release (SQLite databases written by older versions)."""
        cols = dbm.columns(self.db, "agents")
        for col in ("color", "display_name", "job_label"):
            if col not in cols:
                try:
                    self.db.execute(f"ALTER TABLE agents ADD COLUMN {col} TEXT")
                except dbm.OperationalError as e:      # another process starting at the same moment added it
                    if "duplicate column" not in str(e):
                        raise
        if "monthly_budget" not in dbm.columns(self.db, "connections"):
            try:
                self.db.execute("ALTER TABLE connections ADD COLUMN monthly_budget REAL")
            except dbm.OperationalError as e:
                if "duplicate column" not in str(e):
                    raise

    @property
    def db(self) -> sqlite3.Connection:
        """The shared connection, or the current thread's own one inside own_conn(): one connection used by two
        threads at once fails ("bad parameter or other API misuse"), and the dashboard reads in worker threads."""
        return getattr(self._tl, "db", None) or self._db

    @db.setter
    def db(self, c: sqlite3.Connection):
        self._db = c

    @contextlib.contextmanager
    def own_conn(self):
        """Registry reads in this thread go to a connection of their own until the block ends."""
        con = dbm.connect(self.path)
        self._tl.db = con
        try:
            yield
        finally:
            self._tl.db = None
            con.close()

    def close(self) -> None:
        try:
            self._db.close()
        except dbm.Error:
            pass
    def _conn_row(self, r) -> Connection:
        return Connection(r[0], r[1], r[2], r[3], r[4], r[6], r[7], r[8], r[5] is not None, r[9])

    def connections(self) -> list[Connection]:
        return [self._conn_row(r) for r in self.db.execute(
            "SELECT id, name, kind, provider, base_url, secret, key_hint, plan, notes, monthly_budget FROM connections ORDER BY name")]

    def connection(self, cid: int) -> Connection | None:
        r = self.db.execute("SELECT id, name, kind, provider, base_url, secret, key_hint, plan, notes, monthly_budget "
                            "FROM connections WHERE id=?", (cid,)).fetchone()
        return self._conn_row(r) if r else None

    def secret(self, cid: int) -> str | None:
        r = self.db.execute("SELECT secret FROM connections WHERE id=?", (cid,)).fetchone()
        return self.vault.decrypt(r[0]) if r and r[0] is not None else None

    def secret_for(self, cid: int, base_url: str) -> tuple[bool, str | None]:
        """The key, only if the connection still sends to base_url (the proxy's cached address, up to 1 s old).
        Address and key are read together, so a key entered with a new address never goes to the old one.
        Returns (still the same connection, key or None for a keyless one)."""
        r = self.db.execute("SELECT secret FROM connections WHERE id=? AND base_url=?", (cid, base_url)).fetchone()
        if not r:
            return False, None
        return True, (self.vault.decrypt(r[0]) if r[0] is not None else None)

    def check_secrets(self) -> int:
        """Decrypt every stored key (raises ValueError if the master key doesn't fit). Returns how many."""
        n = 0
        for (blob,) in self.db.execute("SELECT secret FROM connections WHERE secret IS NOT NULL"):
            self.vault.decrypt(blob)
            n += 1
        return n

    def _agent_row(self, r) -> Agent:
        return Agent(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), json.loads(r[7] or "{}"), r[8], r[9], r[10], r[11])

    AGENT_COLS = "id, tenant, team, name, connection_id, token_hint, enabled, settings, notes, color, display_name, job_label"

    def agents(self) -> list[Agent]:
        return [self._agent_row(r) for r in self.db.execute(
            f"SELECT {self.AGENT_COLS} FROM agents ORDER BY tenant, name")]

    def agent(self, aid: int) -> Agent | None:
        r = self.db.execute(f"SELECT {self.AGENT_COLS} FROM agents WHERE id=?", (aid,)).fetchone()
        return self._agent_row(r) if r else None

    # ------------------------------------------------------------ proxy lookups (cached, multi-process safe)
    def _refresh(self):
        now = time.monotonic()
        if now - self._checked < 1.0:
            return
        self._checked = now
        try:
            self._reload()
        except dbm.Error as e:      # a damaged or unreadable file: keep the agents already known (the store says why)
            if not dbm.storage_error(e):
                raise

    def _reload(self):
        v = self.db.execute("SELECT v FROM registry_version WHERE id=1").fetchone()[0]
        if v == self._cache_v:
            return
        conns = {c.id: c for c in self.connections()}
        by_token, by_name, by_folded = {}, {}, {}
        for r in self.db.execute(f"SELECT {self.AGENT_COLS}, token_hash FROM agents"):
            a = self._agent_row(r)
            pair = (a, conns.get(a.connection_id))
            by_name[(a.tenant, a.name)] = pair
            by_folded.setdefault(_fold(a.tenant, a.name), pair)
            if r[-1]:
                by_token[r[-1]] = pair
        releases: dict = {}
        try:
            for ts, tenant, agent, memory in self.db.execute(
                    "SELECT ts, tenant, agent, memory FROM user_actions WHERE action='release' AND ts>? ORDER BY ts",
                    (time.time() - RELEASE_KEEP_S,)):
                for m in json.loads(memory or "[]"):
                    if isinstance(m, list) and len(m) == 4:
                        releases.setdefault((tenant, agent), []).append((ts, tuple(m)))
        except (dbm.OperationalError, ValueError):     # a registry without the table yet (being created)
            releases = {}
        self._by_token, self._by_name, self._by_folded, self._cache_v = by_token, by_name, by_folded, v
        self._releases = releases

    def by_token(self, token: str) -> tuple[Agent, Connection | None] | None:
        self._refresh()
        return self._by_token.get(token_hash(token))

    def by_name(self, tenant: str, name: str) -> tuple[Agent, Connection | None] | None:
        self._refresh()
        # exact first; then the same name in other case or with spaces around it, so "/a/initech/Bot" or "bot%20"
        # can't get past a disabled or limited registered agent "bot" as a new, unlimited one
        return self._by_name.get((tenant, name)) or self._by_folded.get(_fold(tenant, name))

    def loop_releases(self, tenant: str, agent: str, now: float | None = None) -> list[tuple]:
        """What a person released of this agent's loop stops in the last RELEASE_KEEP_S (initech, Nov 12, Release):
        [(rule, sig, run, anchor)], the loop stop's memory (gw/rules.py loop_check). Shared by every proxy
        process through the registry's version, as the agents are (reloaded within a second)."""
        self._refresh()
        got = self._releases.get((tenant, agent))
        if not got:
            return []
        since = (now or time.time()) - RELEASE_KEEP_S
        return [m for ts, m in got[-RELEASES_PER_AGENT:] if ts > since]

    def record_action(self, tenant: str, agent: str, action: str, text: str, memory: list | None = None,
                      now: float | None = None) -> int:
        """A person's Resume or Release (initech, Nov 12): one row for the Limit events list, and for a Release the
        loop stop's memory. The version bump makes every proxy process reload it. Rows older than ACTIONS_KEEP_S go.
        Reset All ("reset") and Acknowledge ("ack") are kept too, for the list's "My actions" (initech, Nov 12 evening);
        only resume and release end a stop (STOP_ACTIONS). agent "" is all agents."""
        if action not in ("resume", "release", "reset", "ack"):
            raise RegistryError("unknown action")
        now = now or time.time()
        with self._change():
            self.db.execute("DELETE FROM user_actions WHERE ts<?", (now - ACTIONS_KEEP_S,))
            return dbm.insert_id(self.db, "INSERT INTO user_actions(ts, tenant, agent, action, text, memory) "
                                          "VALUES(?,?,?,?,?,?)",
                                 (now, tenant, agent, action, text, json.dumps(memory) if memory is not None else None))

    def clear_actions(self) -> None:
        """Delete all history now: these rows go with the request log."""
        with self._change():
            self.db.execute("DELETE FROM user_actions")

    # ------------------------------------------------------------ writes
    @staticmethod
    def _text(v, what: str) -> str:
        """A name from the dashboard's JSON must be text; a number there was a 500 (AttributeError on strip)."""
        if not isinstance(v, str):
            raise RegistryError(f"{what} must be text")
        return v

    @staticmethod
    def _opt_text(v, what: str):
        """Optional text (plan, notes): a list or an object there was a 500 (sqlite can't store it)."""
        if v is not None and not isinstance(v, str):
            raise RegistryError(f"{what} must be text")
        return v

    @staticmethod
    def _conn_id(v):
        """A connection id from the dashboard's JSON: a whole number (a list was a 500, a huge one an overflow)."""
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 2 ** 63):
            raise RegistryError("connection_id must be a connection's id")
        return v

    @contextlib.contextmanager
    def _change(self):
        """A change and the version bump that makes other processes (the proxy) reload, in one transaction. As
        two commits, a bump refused after the change was saved (locked past the busy timeout, full disk) left
        the proxy on its old copy for good: a disabled agent kept working, a rotated token's old value was
        still accepted, while the dashboard showed the change."""
        dbm.begin_write(self.db)
        try:
            yield
            self.db.execute("UPDATE registry_version SET v = v + 1 WHERE id=1")
            self.db.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(dbm.Error):     # SQLite may have rolled back already (full disk, I/O)
                self.db.execute("ROLLBACK")
            raise
        self._checked = 0.0

    def add_connection(self, name: str, kind: str, provider: str, base_url: str = "", api_key: str = "",
                       plan: str = "", notes: str = "") -> int:
        name, base_url = self._text(name, "name").strip(), _clean_base(base_url or "")
        plan, notes = self._opt_text(plan, "plan"), self._opt_text(notes, "notes")
        if not name:
            raise RegistryError("name is required")
        if len(name) > CONN_NAME_MAX:
            raise RegistryError(f"name is at most {CONN_NAME_MAX} characters")
        if kind not in KINDS:
            raise RegistryError("kind must be api or subscription")
        if provider not in PROVIDERS:
            raise RegistryError("unknown provider")
        base_url = base_url or PROVIDERS[provider]["base_url"]
        check_base_url(base_url)
        secret = key_hint = None
        if kind == "api":
            if api_key.strip():
                check_key(api_key.strip())
                secret, key_hint = self.vault.encrypt(api_key.strip()), hint(api_key.strip())
            elif not PROVIDERS[provider].get("key_optional"):
                raise RegistryError("an API connection needs an API key")
        try:
            with self._change():
                cid = self._next_id("connections")
                self.db.execute("INSERT INTO connections(id, name, kind, provider, base_url, secret, "
                                "key_hint, plan, notes, created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                (cid, name, kind, provider, base_url, secret, key_hint, plan or None, notes or None,
                                 time.time()))
        except dbm.IntegrityError:
            raise RegistryError(f"a connection named {name!r} already exists")
        return cid

    def update_connection(self, cid: int, *, name=None, base_url=None, api_key=None, plan=None, notes=None,
                          monthly_budget=None):
        c = self.connection(cid)
        if not c:
            raise RegistryError("connection not found")
        sets, vals = [], []
        plan, notes = self._opt_text(plan, "plan"), self._opt_text(notes, "notes")
        if api_key is not None:     # blank (spaces) is no new key, not an empty key that replaces the stored one
            api_key = self._text(api_key, "API key").strip()
        if name is not None:
            if not self._text(name, "name").strip():
                raise RegistryError("name is required")
            if len(name.strip()) > CONN_NAME_MAX:
                raise RegistryError(f"name is at most {CONN_NAME_MAX} characters")
            sets.append("name=?"); vals.append(name.strip())
        if base_url is not None:
            check_base_url(base_url)
            base_url = _clean_base(base_url)
            if c.has_key and not api_key and _origin(base_url) != _origin(c.base_url):
                # the stored key must never follow a changed address to another host (it would be sent there)
                raise RegistryError("changing the address to another host needs the API key entered again")
            sets.append("base_url=?"); vals.append(base_url)
        if api_key:
            if c.kind != "api":
                raise RegistryError("subscription connections do not store keys")
            check_key(api_key)
            sets += ["secret=?", "key_hint=?"]; vals += [self.vault.encrypt(api_key.strip()), hint(api_key.strip())]
        if plan is not None:
            sets.append("plan=?"); vals.append(plan or None)
        if notes is not None:
            sets.append("notes=?"); vals.append(notes or None)
        if monthly_budget is not None:      # "" clears it
            if monthly_budget == "":
                sets.append("monthly_budget=?"); vals.append(None)
            else:
                try:
                    b = float(monthly_budget)
                except (TypeError, ValueError):
                    raise RegistryError("monthly budget must be a number of dollars") from None
                if isinstance(monthly_budget, bool) or not (0 < b < 1e9):
                    raise RegistryError("monthly budget must be more than $0 (leave it empty for none)")
                sets.append("monthly_budget=?"); vals.append(b)
        if sets:
            try:
                with self._change():
                    # checked again under the write lock: a key saved by another admin (or a deletion) between the
                    # check above and this write let the stored key follow an address change to another host
                    now = self.connection(cid)
                    if not now:
                        raise RegistryError("connection not found (it was just deleted)")
                    if (base_url is not None and now.has_key and not api_key
                            and _origin(base_url) != _origin(now.base_url)):
                        raise RegistryError("changing the address to another host needs the API key entered again")
                    self.db.execute(f"UPDATE connections SET {', '.join(sets)} WHERE id=?", (*vals, cid))
            except dbm.IntegrityError:   # renamed to another connection's name (was a 500 in the dashboard)
                raise RegistryError(f"a connection named {name.strip()!r} already exists")

    def delete_connection(self, cid: int):
        with self._change():
            n = self.db.execute("SELECT COUNT(*) FROM agents WHERE connection_id=?", (cid,)).fetchone()[0]
            if n:
                raise RegistryError(f"{n} agent(s) still use this connection; move or delete them first")
            self.db.execute("DELETE FROM connections WHERE id=?", (cid,))

    def _clean_settings(self, settings: dict) -> dict:
        out = {}
        for k, v in (settings or {}).items():
            if k not in LIMIT_FIELDS:
                raise RegistryError(f"{SETTINGS_NOT_SAVED}\nAdvanced: unknown setting {k}")
            if v in ("", None):
                continue
            out[k] = v
        try:
            AgentCfg(**out)
        except TypeError as e:
            raise RegistryError(f"{SETTINGS_NOT_SAVED}\nAdvanced: {e}")
        try:
            check_settings(out, "settings")
        except ValueError as e:
            raise RegistryError(f"{SETTING_NOT_VALID}\nAdvanced: {e}")
        return out

    def add_agent(self, tenant: str, team: str, name: str, connection_id: int | None,
                  settings: dict | None = None, notes: str = "") -> tuple[int, str | None]:
        """Returns (agent id, token). The token is shown once (API connections only)."""
        tenant, team, name, connection_id, conn, clean, notes = self.new_agent_input(tenant, team, name, connection_id,
                                                                                    settings, notes)
        token = new_agent_token() if conn and conn.kind == "api" else None
        try:
            with self._change():
                self._conn_still_there(connection_id)
                aid = self._next_id("agents")
                self.db.execute(
                    "INSERT INTO agents(id, tenant, team, name, connection_id, token_hash, token_hint, settings, notes, "
                    "created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (aid, tenant, team, name, connection_id, token_hash(token) if token else None,
                     hint(token) if token else None, json.dumps(clean), notes or None, time.time()))
        except dbm.IntegrityError:
            raise RegistryError(f"agent {tenant}/{name} already exists")
        return aid, token

    def new_agent_input(self, tenant, team, name, connection_id, settings=None, notes=""):
        """add_agent's checks, before anything is saved (the dashboard asks for the password only for input that would
        be saved: a typo is still a plain 400 first). Returns (tenant, team, name, connection id, connection, settings,
        notes) as they'd be stored."""
        tenant, team, name = (self._text(tenant, "owner").strip(), self._text(team or "default", "team").strip(),
                              self._text(name, "agent name").strip())
        for v, what in ((tenant, "owner"), (name, "agent name"), (team, "team")):     # "owner": the form's label
            if not v or not all(ch.isalnum() or ch in "-_." for ch in v):
                raise RegistryError(f"{what} may only contain letters, digits, - _ and .")
            if not v.strip("."):    # "." or "..": a path segment every HTTP client removes, so /a/<tenant>/.. never arrives
                raise RegistryError(f"{what} must contain a letter or digit")
            if len(v) > NAME_MAX:   # 9000 characters was saved, but its address /a/<tenant>/<name> never reached the proxy
                raise RegistryError(f"{what} is at most {NAME_MAX} characters")
        notes, connection_id = self._opt_text(notes, "notes"), self._conn_id(connection_id)
        conn = self.connection(connection_id) if connection_id else None
        if connection_id and not conn:
            raise RegistryError("connection not found")
        clean = self._clean_settings(settings or {})
        if self.db.execute("SELECT 1 FROM agents WHERE tenant=? AND name=?", (tenant, name)).fetchone():
            raise RegistryError(f"agent {tenant}/{name} already exists")
        return tenant, team, name, connection_id, conn, clean, notes

    def _next_id(self, table: str) -> int:
        """The number for a new row of agents or connections, inside the caller's write transaction. Never one
        given before, even if that row was deleted: SQLite hands a freed highest id out again, and a second
        dashboard still showing the deleted row then acted on the new one (New token, Turn off, Delete). The
        highest number ever given is kept in ui_settings; a folder from before this keeps counting from its
        highest in use."""
        key = f"last_id_{table}"
        r = self.db.execute("SELECT value FROM ui_settings WHERE key=?", (key,)).fetchone()
        top = self.db.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0] or 0
        try:
            top = max(top, int(r[0])) if r else top
        except (TypeError, ValueError):
            pass
        self.db.execute("INSERT INTO ui_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET "
                        "value = excluded.value", (key, str(top + 1)))
        return top + 1

    def _conn_still_there(self, cid) -> None:
        """Inside a write: the connection checked before it still exists. Deleted by another admin in between,
        the agent was saved pointing at no connection (delete_connection's "still used" check had passed)."""
        if cid and not self.db.execute("SELECT 1 FROM connections WHERE id=?", (cid,)).fetchone():
            raise RegistryError("connection not found (it was just deleted)")

    def update_agent(self, aid: int, *, team=None, connection_id=None, settings=None, enabled=None, notes=None,
                     color=None, display_name=None, job_label=None):
        a = self.agent(aid)
        if not a:
            raise RegistryError("agent not found")
        sets, vals = [], []
        if team is not None:
            team = team.strip() or "default"
            if not all(ch.isalnum() or ch in "-_." for ch in team):
                raise RegistryError("team may only contain letters, digits, '-', '_' and '.'")
            if not team.strip("."):
                raise RegistryError("team must contain a letter or digit")
            if len(team) > NAME_MAX:
                raise RegistryError(f"team is at most {NAME_MAX} characters")
            sets.append("team=?"); vals.append(team)
        notes = self._opt_text(notes, "notes")
        if enabled is not None and not isinstance(enabled, bool):
            # "false" or [0] was truthy, so a request to disable an agent enabled it
            raise RegistryError("enabled must be true or false")
        if connection_id is not None:
            conn = self.connection(self._conn_id(connection_id))
            if not conn:
                raise RegistryError("connection not found")
            sets.append("connection_id=?"); vals.append(connection_id)
        if settings is not None:
            sets.append("settings=?"); vals.append(json.dumps(self._clean_settings(settings)))
        if enabled is not None:
            sets.append("enabled=?"); vals.append(1 if enabled else 0)
        if notes is not None:
            sets.append("notes=?"); vals.append(notes or None)
        if color is not None:
            if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                raise RegistryError("color must look like #3a7bd5")
            sets.append("color=?"); vals.append(color or None)
        if display_name is not None:
            if len(self._text(display_name, "display name")) > 40:
                raise RegistryError("display name is at most 40 characters")
            sets.append("display_name=?"); vals.append(display_name.strip() or None)
        if job_label is not None:
            if len(self._text(job_label, "job name")) > JOB_LABEL_MAX:
                raise RegistryError(f"job name is at most {JOB_LABEL_MAX} characters")
            sets.append("job_label=?"); vals.append(" ".join(job_label.split()) or None)
        if sets:
            with self._change():
                self._conn_still_there(connection_id)
                self.db.execute(f"UPDATE agents SET {', '.join(sets)} WHERE id=?", (*vals, aid))

    def rotate_token(self, aid: int) -> str:
        a = self.agent(aid)
        if not a:
            raise RegistryError("agent not found")
        token = new_agent_token()
        with self._change():
            self.db.execute("UPDATE agents SET token_hash=?, token_hint=? WHERE id=?",
                            (token_hash(token), hint(token), aid))
        return token

    def delete_agent(self, aid: int):
        a = self.agent(aid)
        with self._change():
            self.db.execute("DELETE FROM agents WHERE id=?", (aid,))
            if a:   # a deleted agent no longer counts as active (licensing prep, gw/limits.py)
                try:
                    self.db.execute("DELETE FROM agents_seen WHERE tenant=? AND agent=?", (a.tenant, a.name))
                    # requests it had in flight are written later: they mustn't make it "seen" again (gw/store.py)
                    # ...and its provider: the provider cards keep counting its spend today (initech, Nov 12)
                    c = self.connection(a.connection_id) if a.connection_id else None
                    self.db.execute("INSERT INTO agents_deleted(tenant, agent, ts, connection_id, connection) "
                                    "VALUES(?,?,?,?,?) ON CONFLICT(tenant, agent) DO UPDATE SET ts = excluded.ts, "
                                    "connection_id = excluded.connection_id, connection = excluded.connection",
                                    (a.tenant, a.name, time.time(), a.connection_id, c.name if c else None))
                except dbm.OperationalError as e:
                    if "no such table" not in str(e):   # a registry without the proxy's tables
                        raise

    def mode(self) -> str:
        """'on' (guardrails + trimming) or 'off' (plain pass-through, still logged). Cached ~1 s."""
        now = time.monotonic()
        if now - getattr(self, "_mode_t", 0.0) > 1.0:
            self._mode, self._mode_t = self._setting("mode", getattr(self, "_mode", "on")) or "on", now
        return self._mode

    def _setting(self, key: str, keep):
        """A setting read on every request: `keep` (the last value) if the file can't be read just now."""
        try:
            return self.get_setting(key)
        except dbm.Error as e:
            if not dbm.storage_error(e):
                raise
            return keep

    def set_mode(self, mode: str):
        if mode not in ("on", "off"):
            raise RegistryError("mode must be on or off")
        self.set_setting("mode", mode)
        self._mode_t = 0.0

    def subscriptions(self, default: bool) -> bool:
        """Personal subscription pass-through: the dashboard's switch, else the config file's
        `[subscriptions] enabled` (`default`). Never on in a build without the feature. Cached ~1 s."""
        if not features.SUBSCRIPTIONS:
            return False
        now = time.monotonic()
        if now - getattr(self, "_subs_t", 0.0) > 1.0:
            self._subs, self._subs_t = self._setting("subscriptions", getattr(self, "_subs", None)), now
        return default if self._subs is None else self._subs == "on"

    def set_subscriptions(self, on: bool):
        if not features.SUBSCRIPTIONS:
            raise RegistryError("Function Awaiting Providers' Approval. Use an API key for now.")
        self.set_setting("subscriptions", "on" if on else "off")
        self._subs_t = 0.0

    # -------------------------------------------- unknown agents and the total for all agents
    def _json_setting(self, key: str) -> dict:
        """A JSON setting read on every request, cached ~1 s (the proxies are separate processes; the dashboard
        changes it in the shared database)."""
        now = time.monotonic()
        t, v = getattr(self, "_js", {}).get(key, (0.0, {}))
        if now - t > 1.0:
            raw = self._setting(key, self)     # the file unreadable just now: the last value stays
            if raw is not self:
                try:
                    v = json.loads(raw) if raw else {}
                except ValueError:
                    v = {}
                if not isinstance(v, dict):
                    v = {}
                try:     # checked when saved; a hand-edited value must not fail every request (min() of a string)
                    check_settings(v, key)
                except ValueError:
                    v = {}
            self.__dict__.setdefault("_js", {})[key] = (now, v)
        return v

    def unknown_agents(self) -> dict:
        """Limits for agent names Warden doesn't know ({} = none: the config file's alone, as before)."""
        return self._json_setting("unknown_agents")

    def total_limits(self) -> dict:
        """The dashboard's total for all agents on this Warden ({} = none)."""
        return self._json_setting("total_limits")

    def _merged(self, key: str, given, allowed: list, what: str) -> dict:
        """The stored settings with `given` on top (a field given as null or "" is cleared, one not given is kept:
        a form that shows some of them must not wipe the rest), checked."""
        if not isinstance(given, dict):
            raise RegistryError(f"{what} must be an object")
        bad = set(given) - set(allowed)
        if bad:
            raise RegistryError(f"{SETTINGS_NOT_SAVED}\nAdvanced: unknown setting {sorted(bad)[0]}")
        out = {**self._json_setting(key), **given}
        out = {k: v for k, v in out.items() if v not in ("", None)}
        try:
            check_settings(out, what)
            if key == "unknown_agents":
                AgentCfg(**out)
        except (TypeError, ValueError) as e:
            raise RegistryError(f"{SETTING_NOT_VALID}\nAdvanced: {e}")
        return out

    def set_limits(self, unknown_agents: dict | None = None, total: dict | None = None) -> None:
        """Both checked before either is saved, so a refused request changes nothing."""
        self.__dict__["_js"] = {}          # merged with what's stored now, not a copy up to a second old
        new = {}
        if unknown_agents is not None:
            new["unknown_agents"] = self._merged("unknown_agents", unknown_agents, UNKNOWN_FIELDS, "unknown agents")
        if total is not None:
            new["total_limits"] = self._merged("total_limits", total, TOTAL_FIELDS, "total")
        with self._change():
            for k, v in new.items():
                self.set_setting(k, json.dumps(v))
        for k in new:
            self.__dict__.setdefault("_js", {}).pop(k, None)

    def ensure_all_limits(self, agent_settings: dict | None = None) -> dict:
        """Protected by default (initech, Nov 16: "a newly added agent is always covered by a limit"): when an agent is
        added (or the dashboard is set up), the Limits for all agents get filled in where none is set:
          - the total for all agents on this computer: DEFAULT_TOTAL_USD_PER_DAY a day, or the new agent's own daily
            dollar limit when that's higher (a total below an agent's own limit would stop it first);
          - agent names Warden doesn't know (helper agents a program starts, a copy under a new name): the new agent's
            own limits and what it does at them, as the old setup guide did for the first agent (README, Helper agents).
        A limit already set is never changed, and both show on the Limits tab (Limits for all agents) to change.
        Returns what was set ({} = nothing)."""
        lim = {k: v for k, v in (agent_settings or {}).items() if v is not None}
        done = {}
        if not any(v is not None for k, v in self.total_limits().items() if k.startswith("max_")):
            own = lim.get("max_usd_per_day")
            usd = DEFAULT_TOTAL_USD_PER_DAY
            if isinstance(own, (int, float)) and not isinstance(own, bool) and own > usd:
                usd = float(own)
            done["total"] = {"max_usd_per_day": usd}
        caps = {k: lim[k] for k in UNKNOWN_SEED_FIELDS if k in lim}
        unknown = self.unknown_agents()
        if caps and not any(v is not None for k, v in unknown.items() if k.startswith("max_")):
            done["unknown_agents"] = {"on_limit": lim.get("on_limit") or "block", **caps}
        elif unknown.get("on_limit") is None and not any(v is not None for k, v in unknown.items()):
            # nothing to copy (set-up, an upgrade): unknown names still stop at the total, not only warn there (an
            # agent's limits warn by default, and the total follows each agent's on_limit). The initech's 0.6.4 check, Nov 17
            done["unknown_agents"] = {"on_limit": "block"}
        if done:
            self.set_limits(**done)
        self.set_setting("all_limits_seeded", str(int(time.time())))
        self.set_setting("unknown_stop_seeded", "1")
        return done

    def seed_all_limits_once(self) -> dict:
        """An install from before the fix (agents added after the setup guide went, Nov 11, got no limits for all
        agents): filled in once, at the first start of this version, if it has agents. Never again after that, so a
        total the user removes on purpose stays removed (adding an agent fills it in again)."""
        if not self.db.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
            return {}
        if self.get_setting("all_limits_seeded") is None:
            return self.ensure_all_limits()
        if self.get_setting("unknown_stop_seeded") is None:
            # 0.6.4 filled in the total only, so a helper agent was warned at it, not stopped (the initech's 0.6.4 check,
            # Nov 17): once, unknown names stop at their limits where nothing at all is set for them
            self.set_setting("unknown_stop_seeded", "1")
            if not any(v is not None for v in self.unknown_agents().values()):
                self.set_limits(unknown_agents={"on_limit": "block"})
                return {"unknown_agents": {"on_limit": "block"}}
        return {}

    def set_unknown_agents(self, settings: dict) -> dict:
        self.set_limits(unknown_agents=settings)
        return self.unknown_agents()

    def set_total_limits(self, limits: dict) -> dict:
        self.set_limits(total=limits)
        return self.total_limits()

    # ------------------------------------------------------------ ui settings
    def get_setting(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM ui_settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def set_setting(self, key: str, value: str):
        self.db.execute("INSERT INTO ui_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value))

    def claim_setting(self, key: str, value: str) -> bool:
        """Set it only if it isn't set yet, in one statement (first-run setup). True if this call set it."""
        return self.db.execute("INSERT INTO ui_settings VALUES(?,?) ON CONFLICT DO NOTHING", (key, value)).rowcount == 1
