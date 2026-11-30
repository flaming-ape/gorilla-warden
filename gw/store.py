# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""SQLite storage: request log (batched, off the request path), per-job
totals, and the tenant-scoped exact-response cache.

The proxy process keeps no state of its own; everything shared lives here
so several proxy processes can run against one database file.
"""
import json
import math
import os
import queue
import sys
import threading
import time
import uuid

try:
    import fcntl     # Linux, macOS: the in-flight journal's lock (Windows: the open file itself)
except ImportError:
    fcntl = None

from . import db as dbm, warden

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests(
  id INTEGER PRIMARY KEY, ts REAL, tenant TEXT, team TEXT, agent TEXT, job TEXT,
  fmt TEXT, stream INT, orig_model TEXT, model TEXT, status INT,
  input INT, cache_read INT, cache_write INT, output INT,
  cost_usd REAL, baseline_usd REAL, wasted_usd REAL, cache_hit INT,
  rules TEXT, overhead_ms REAL, total_ms REAL, priced INT, error TEXT, billing TEXT, warden TEXT, seq INTEGER);
CREATE INDEX IF NOT EXISTS requests_job ON requests(tenant, job);
CREATE INDEX IF NOT EXISTS requests_agent_ts ON requests(tenant, agent, ts);
CREATE INDEX IF NOT EXISTS requests_tenant_ts ON requests(tenant, ts);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS requests_agent_job ON requests(tenant, agent, job);
CREATE INDEX IF NOT EXISTS requests_seq ON requests(seq);
CREATE TABLE IF NOT EXISTS job_totals(
  tenant TEXT, job TEXT, cost_usd REAL, requests INT, PRIMARY KEY(tenant, job));
CREATE TABLE IF NOT EXISTS agent_jobs(
  tenant TEXT, agent TEXT, job TEXT, tokens INTEGER, usd REAL, last_ts REAL, PRIMARY KEY(tenant, agent, job));
CREATE INDEX IF NOT EXISTS agent_jobs_last ON agent_jobs(last_ts);
CREATE TABLE IF NOT EXISTS usage_minute(
  tenant TEXT, agent TEXT, minute INTEGER, tokens INTEGER, usd REAL, PRIMARY KEY(tenant, agent, minute));
CREATE TABLE IF NOT EXISTS tenant_minute(
  tenant TEXT, minute INTEGER, tokens INTEGER, usd REAL, PRIMARY KEY(tenant, minute));
CREATE TABLE IF NOT EXISTS machine_minute(
  minute INTEGER PRIMARY KEY, tokens INTEGER, usd REAL);
CREATE TABLE IF NOT EXISTS agents_seen(
  tenant TEXT, agent TEXT, team TEXT, first_ts REAL, last_ts REAL, PRIMARY KEY(tenant, agent));
CREATE INDEX IF NOT EXISTS agents_seen_last ON agents_seen(last_ts);
CREATE TABLE IF NOT EXISTS agents_deleted(
  tenant TEXT, agent TEXT, ts REAL, connection_id INTEGER, connection TEXT, PRIMARY KEY(tenant, agent));
CREATE TABLE IF NOT EXISTS account_limits(
  account TEXT PRIMARY KEY, headers TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS prefix_seen(
  tenant TEXT, key TEXT, ts REAL, PRIMARY KEY(tenant, key));
CREATE TABLE IF NOT EXISTS response_cache(
  tenant TEXT, key TEXT, body TEXT, baseline_usd REAL, expires REAL, size INTEGER,
  PRIMARY KEY(tenant, key));
CREATE INDEX IF NOT EXISTS response_cache_size ON response_cache(expires, size);
CREATE TABLE IF NOT EXISTS response_chain(
  tenant TEXT, id TEXT, body TEXT, expires REAL, size INTEGER, PRIMARY KEY(tenant, id));
CREATE INDEX IF NOT EXISTS response_chain_size ON response_chain(expires, size);
"""

# The exact cache's disk use. Its TTL alone let it hold an hour of answers: at 10 cacheable requests/s of 20 KB,
# about 700 MB. Over the cap, the answers closest to expiry go first. An answer bigger than CACHE_MAX_BODY isn't
# stored (it would push out hundreds of ordinary ones).
CACHE_MAX_BYTES = 256 * 1024 * 1024
CACHE_MAX_BODY = 4 * 1024 * 1024
# How long a stored conversation's compact copy is kept for the loop stop. A chain continued later than this is
# loop-checked from the continuing turn on.
CHAIN_TTL = 6 * 3600
CHAIN_MAX_BYTES = 64 * 1024 * 1024    # each row holds its whole (compact) chain; the oldest go first over this
CHAIN_CHECK_EVERY = 4 * 1024 * 1024
CHAINS_KEY = "gw-chains"               # prefix_seen entry: this tenant continued a stored conversation lately
CACHE_CHECK_EVERY = 8 * 1024 * 1024   # bytes stored by one process between cap checks


def cache_trim(db, max_bytes: int | None = None, keep: float = 0.9, table: str = "response_cache") -> int:
    """Over max_bytes, remove cached answers, soonest expiry first, until they take at most keep * max_bytes.
    Reads only the (expires, size) index, so it is cheap to call often. Returns the number removed."""
    max_bytes = CACHE_MAX_BYTES if max_bytes is None else max_bytes
    assert table in ("response_cache", "response_chain")
    total = db.execute(f"SELECT COALESCE(SUM(size), 0) FROM {table}").fetchone()[0]
    if total <= max_bytes:
        return 0
    excess, cut = total - int(max_bytes * keep), None
    for expires, size in db.execute(f"SELECT expires, size FROM {table} ORDER BY expires"):
        cut = expires
        excess -= size or 0
        if excess <= 0:
            break
    # everything expiring by the cut-off goes (answers expiring at the very same moment go together)
    return db.execute(f"DELETE FROM {table} WHERE expires <= ?", (cut,)).rowcount if cut is not None else 0

COLS = ("ts", "tenant", "team", "agent", "job", "fmt", "stream", "orig_model", "model",
        "status", "input", "cache_read", "cache_write", "output", "cost_usd", "baseline_usd",
        "wasted_usd", "cache_hit", "rules", "overhead_ms", "total_ms", "priced", "error", "billing")


def private_path(path: str, mode: int = 0o600) -> None:
    """Make a data file or folder readable only by its owner (Linux/macOS). The database holds the admin
    password hash, cached answers (agents' prompts) and usage history. SQLite gives its -wal/-shm files the
    database file's mode. Not ours to change (another owner): left alone."""
    if os.name == "nt" or not path or path == ":memory:":
        return
    try:
        if mode == 0o600 and not os.path.exists(path):
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        for p in (path, path + "-wal", path + "-shm") if mode == 0o600 else (path,):
            if os.path.exists(p) and os.stat(p).st_mode & 0o077:
                os.chmod(p, mode)
    except OSError:
        pass


def _text(v):
    """Text the database can store (a lone surrogate would get the whole row refused); other values as they are."""
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return v.encode("utf-8", "replace").decode("utf-8")
    return v


def _upgrade_columns(c) -> None:
    """Columns added since the first release (SQLite databases written by older versions)."""
    cols = dbm.columns(c, "requests")
    if cols and "billing" not in cols:  # database from before guardrails
        c.execute("ALTER TABLE requests ADD COLUMN billing TEXT")
    for col, kind in (("warden", "TEXT"), ("seq", "INTEGER")):   # from before Warden IDs: its rows are this Warden's
        if cols and col not in cols:     # each on its own: a start stopped between the two must not stick
            c.execute(f"ALTER TABLE requests ADD COLUMN {col} {kind}")
    cols = dbm.columns(c, "response_cache")
    if cols and "size" not in cols:  # database from before the cache size cap
        c.execute("ALTER TABLE response_cache ADD COLUMN size INTEGER")
        c.execute("UPDATE response_cache SET size = length(CAST(body AS BLOB))")
    cols = dbm.columns(c, "agents_deleted")
    for col, kind in (("connection_id", "INTEGER"), ("connection", "TEXT")):   # its provider (initech, Nov 12)
        if cols and col not in cols:
            c.execute(f"ALTER TABLE agents_deleted ADD COLUMN {col} {kind}")


# a job's running total (per agent, read by per-job caps) outlives its request rows: it goes once the job has
# had no request for this many days, or keep_days if longer (a job running longer than keep_days, or keep_days
# below 1, let the prune erase a running job's earlier use: probe round 12)
JOB_IDLE_DAYS = 8


def _upgrade_agent_jobs(c) -> None:
    """A database from before agent_jobs: made in the same transaction as its fill, so it's filled exactly once
    (several processes start at the same moment). Every job with rows left is filled (store doesn't know
    keep_days; the next prune drops the idle ones), so a reused job id counts what it did before the upgrade."""
    if not dbm.columns(c, "requests") or dbm.columns(c, "agent_jobs"):
        return
    dbm.begin_write(c)
    try:
        if not dbm.columns(c, "agent_jobs"):
            c.execute("CREATE TABLE agent_jobs(tenant TEXT, agent TEXT, job TEXT, tokens INTEGER, usd REAL, "
                      "last_ts REAL, PRIMARY KEY(tenant, agent, job))")
            c.execute(f"INSERT INTO agent_jobs SELECT tenant, agent, job, {Store.TOKENS}, COALESCE({Store.BILLED}, 0), "
                      "MAX(ts) FROM requests WHERE job != '-' GROUP BY tenant, agent, job")
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def _schema(c) -> None:
    _upgrade_columns(c)
    _upgrade_agent_jobs(c)
    dbm.script(c, SCHEMA)
    warden.ensure(c)


def _connect(path: str, schema: bool = False):
    private_path(path)
    c = dbm.connect(path)
    try:
        dbm.wal(c, _schema if schema else None)
    except BaseException:
        c.close()       # not a database (a damaged copy): no handle left open, which Windows would hold the file by
        raise
    return c


def prune(path: str, keep_days: float, now: float | None = None, batch: int = 5000) -> dict:
    """Delete what is no longer needed: request rows older than keep_days (0 = keep them) and the totals of jobs
    with no rows left, per-minute totals
    older than 8 days (limit windows look back 24 h at most), expired cached answers (model output) and old
    prefix sightings. In small transactions, so the proxies' log writer never waits long. Freed pages are
    reused, so the file stops growing once history reaches keep_days; it doesn't shrink (no VACUUM)."""
    now = time.time() if now is None else now
    db = _connect(path)
    done = {"requests": 0}
    try:
        if not dbm.columns(db, "requests"):
            return done   # nothing logged yet
        if keep_days > 0:
            cut = now - keep_days * 86400
            while True:
                n = db.execute("DELETE FROM requests WHERE id IN "
                               "(SELECT id FROM requests WHERE ts < ? LIMIT ?)", (cut, batch)).rowcount
                done["requests"] += n
                if n < batch:
                    break
                time.sleep(0.05)
            # a job's running total (read by per-job caps) goes once none of its requests is left: one row per
            # job id otherwise stays forever (1,000 agents starting a job every 5 min: ~290k rows a day)
            done["job_totals"] = 0
            # walked in key order, `batch` totals at a time. Row values, so each step is an index range (an OR of
            # columns made SQLite rescan from the start every batch: 14 s at 800k totals, review 2026-10-07)
            after = None
            while True:
                keys = db.execute("SELECT tenant, job FROM job_totals " +
                                  ("WHERE (tenant, job) > (?, ?) " if after else "") + "ORDER BY tenant, job LIMIT ?",
                                  (*(after or ()), batch)).fetchall()
                if not keys:
                    break
                lo, hi = keys[0], keys[-1]
                done["job_totals"] += db.execute(
                    "DELETE FROM job_totals WHERE (tenant, job) >= (?, ?) AND (tenant, job) <= (?, ?) AND NOT EXISTS "
                    "(SELECT 1 FROM requests r WHERE r.tenant = job_totals.tenant AND r.job = job_totals.job)",
                    (*lo, *hi)).rowcount
                after = hi
            cut = now - max(keep_days, JOB_IDLE_DAYS) * 86400
            # one statement: run hourly, it meets about an hour's worth of jobs
            done["agent_jobs"] = db.execute("DELETE FROM agent_jobs WHERE last_ts < ?", (cut,)).rowcount
        minute = int((now - 8 * 86400) // 60)
        done["usage_minute"] = db.execute("DELETE FROM usage_minute WHERE minute < ?", (minute,)).rowcount
        done["tenant_minute"] = db.execute("DELETE FROM tenant_minute WHERE minute < ?", (minute,)).rowcount
        done["machine_minute"] = db.execute("DELETE FROM machine_minute WHERE minute < ?", (minute,)).rowcount
        done["response_cache"] = db.execute("DELETE FROM response_cache WHERE expires <= ?", (now,)).rowcount
        done["response_chain"] = db.execute("DELETE FROM response_chain WHERE expires <= ?", (now,)).rowcount
        done["prefix_seen"] = db.execute("DELETE FROM prefix_seen WHERE ts < ?", (now - 86400,)).rowcount
        # only the last 30 days of these are read (active agents, remembered rate limits): a row per agent name,
        # and per credential and model (a subscription's sign-in changes every few hours), stayed forever
        done["agents_seen"] = db.execute("DELETE FROM agents_seen WHERE last_ts < ?", (now - 31 * 86400,)).rowcount
        db.execute("DELETE FROM agents_deleted WHERE ts < ?", (now - 31 * 86400,))
        done["account_limits"] = db.execute("DELETE FROM account_limits WHERE ts < ?", (now - 31 * 86400,)).rowcount
        try:
            done["response_cache"] += cache_trim(db)
            done["response_chain"] += cache_trim(db, CHAIN_MAX_BYTES, table="response_chain")
        except dbm.OperationalError:   # no size column yet: added when a proxy next starts
            pass
    finally:
        db.close()
    return done


# what Delete all history keeps: the last 24 h of per-minute totals and running jobs, so limits stay right
HISTORY_KEEP_FOR_LIMITS_S = 86400


def history_copies(path: str) -> list[str]:
    """Other files holding this database's history: a damaged database moved aside at start (<db>.damaged-<time>,
    gw/settingscopy.py) and the copies made before an update switch (<data dir>/backups/updates/before-<ver>.db,
    gw/updater.py). Neither is ever restored automatically; both are whole databases."""
    import glob
    db = os.path.abspath(path)
    found = [f for f in glob.glob(glob.escape(db) + ".damaged-*") if not f.endswith(("-wal", "-shm", "-journal"))]
    found += glob.glob(os.path.join(glob.escape(os.path.dirname(db)), "backups", "updates", "before-*.db"))
    return sorted(found)


def delete_history_copies(path: str, now: float | None = None) -> dict:
    """Delete all history in history_copies(path) too, the same way (their settings stay, so a copy still serves
    to recover settings by hand). A copy that can't be opened or written (a damaged file can be past that) is left
    as it is and named in "left", so the dashboard can say where it is instead of claiming it's gone."""
    cleaned, left = 0, []
    for f in history_copies(path):
        try:
            delete_history(f, now)
            cleaned += 1
        except Exception:
            left.append(f)
    return {"cleaned": cleaned, "left": left}


def _write_kept_rows(path: str) -> None:
    """Rows an earlier shutdown couldn't write (<db>.unwritten-*.jsonl, Store._keep) go into the database first,
    as the next start would write them: else they came back after Delete all history at the next restart, and
    their usage would be missing from the limits' last 24 h if they were simply removed."""
    folder, base = os.path.split(os.path.abspath(path))
    try:
        if not any(n.startswith(base + Store.KEPT) and n.endswith(".jsonl") for n in os.listdir(folder)):
            return
    except OSError:
        return
    s = Store(path)     # takes them at start (_take_kept); close() waits until they're written
    s.flush()
    s.close()


def delete_history(path: str, now: float | None = None, batch: int = 5000) -> dict:
    """The dashboard's *Delete all history now* (initech, Oct 30). Deletes every request row, cached answers and
    conversation fingerprints, remembered rate-limit readings, and the totals of jobs that aren't running. Keeps
    only numbers the limits need, for at most a day: per-minute token and dollar totals of the last 24 h, the
    totals of jobs active in the last 24 h, and which agents were active then (no prompts, answers or models), so
    an agent can't get round a daily or job limit by deleting the history, and a running agent isn't treated as
    new. Then VACUUM, so the file shrinks; skipped if another program holds the database (the space is reused).
    Settings, agents, connections and keys stay."""
    now = time.time() if now is None else now
    keep = now - HISTORY_KEEP_FOR_LIMITS_S
    _write_kept_rows(path)
    db = _connect(path)
    done = {"requests": 0}
    try:
        if dbm.columns(db, "requests"):
            while True:
                n = db.execute("DELETE FROM requests WHERE id IN (SELECT id FROM requests LIMIT ?)", (batch,)).rowcount
                done["requests"] += n
                if n < batch:
                    break
                time.sleep(0.02)        # small transactions: the proxies' log writer never waits long
        minute = int(keep // 60)
        for sql, name in (("DELETE FROM agent_jobs WHERE last_ts < ?", "agent_jobs"),
                          ("DELETE FROM usage_minute WHERE minute < ?", "usage_minute"),
                          ("DELETE FROM tenant_minute WHERE minute < ?", "tenant_minute"),
                          ("DELETE FROM machine_minute WHERE minute < ?", "machine_minute"),
                          ("DELETE FROM agents_seen WHERE last_ts < ?", "agents_seen")):
            if dbm.columns(db, name):
                done[name] = db.execute(sql, (minute if "minute" in name else keep,)).rowcount
        if dbm.columns(db, "job_totals"):
            done["job_totals"] = db.execute(
                "DELETE FROM job_totals WHERE NOT EXISTS (SELECT 1 FROM agent_jobs a WHERE a.tenant = "
                "job_totals.tenant AND a.job = job_totals.job)" if dbm.columns(db, "agent_jobs")
                else "DELETE FROM job_totals").rowcount
        for name in ("response_cache", "response_chain", "prefix_seen", "account_limits"):
            if dbm.columns(db, name):
                done[name] = db.execute(f"DELETE FROM {name}").rowcount
        try:
            db.execute("VACUUM")
            done["vacuum"] = True
        except dbm.OperationalError:     # busy: the freed space is reused instead
            done["vacuum"] = False
    finally:
        db.close()
    return done


def _hi(until: float | None) -> float:
    """Last minute a usage window may count. Rows stamped later were logged before the wall clock went back:
    leaving them out lets agents work (rather than counting hours of "future" use in an hour's window)."""
    return int(until // 60) + 1 if until is not None else float("inf")


def _minute(row, tsi: int, mi: int) -> int:
    """The minute a logged row's usage counts in, for the limit windows: the minute its request ended. A row is
    stamped with its request's start and logged when it ends, so a long answer (a 70-minute stream) landed in a
    minute already out of the hour's window and that limit never saw its tokens."""
    ms = row[mi]
    return int((row[tsi] + (ms / 1000 if isinstance(ms, (int, float)) and 0 < ms < 1e10 else 0)) // 60)


def billed_usd(row, ci: int, bi: int) -> float:
    """The dollars a logged row counts against dollar limits: API-billed spend only. Subscription use has an
    API-equivalent cost in the log (for reports), but nobody pays it per token, so it never fills a dollar cap
    (the initech's Sandbox test, #16: a subscription agent showed $0.60 of a $20 daily budget). Token limits apply to it."""
    return 0.0 if row[bi] == "subscription" else (row[ci] or 0.0)


def window(db, tenant: str | None, agent: str | None, since: float,
           until: float | None = None) -> tuple[int, float, float | None]:
    """Store.window on any connection to the log (the dashboard's meters read the same totals the limits do)."""
    m, hi = int(since // 60), _hi(until)
    if tenant is None:
        r = db.execute("SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(usd),0), MIN(minute) FROM machine_minute "
                       "WHERE minute>=? AND minute<=?", (m, hi)).fetchone()
    elif agent is None:
        r = db.execute("SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(usd),0), MIN(minute) FROM tenant_minute "
                       "WHERE tenant=? AND minute>=? AND minute<=?", (tenant, m, hi)).fetchone()
    else:
        r = db.execute("SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(usd),0), MIN(minute) FROM usage_minute "
                       "WHERE tenant=? AND agent=? AND minute>=? AND minute<=?", (tenant, agent, m, hi)).fetchone()
    return r[0], r[1], (r[2] * 60.0 if r[2] is not None else None)


def _say(msg: str) -> None:
    """A line for the log; never raises: a full disk under the log file must not stop the request log too."""
    try:
        print(msg, file=sys.stderr, flush=True)
    except (OSError, ValueError, AttributeError):
        pass


def storage_problem(path: str, e: Exception) -> str:
    """Why the usage database can't be written, in plain words, for the log and the dashboard."""
    s = str(e).lower()
    if "full" in s:
        why = "the disk is full"
    elif "readonly" in s or "read-only" in s:
        why = "the database file or its folder is read-only"
    elif "malformed" in s or "not a database" in s:
        why = ("the database file is damaged. Agents keep working and limits count what has been sent since "
               "Gorilla Warden started, but earlier usage can't be read and new usage may not be saved: stop Gorilla "
               "Warden and put back a copy from a backup")
    elif "locked" in s or "busy" in s:
        why = "another program is keeping it locked (a backup tool, or a sqlite3 command line left open?)"
    else:
        why = str(e)
    return f"can't write the usage database {path}: {why}"


class Store:
    def __init__(self, path: str, take_kept: bool = True, writer: bool = True):
        """take_kept=False: leave rows an earlier shutdown kept in a file for a proxy to write (the dashboard opens a
        Store only to make the tables; taking them on a locked database held its start for about 10 s).
        writer=False: no writer thread, only the tables (gw/sysmove.py reference_db: its process may start no
        thread or process, RLIMIT_NPROC 0; the initech's VM proof, Nov 18: "can't start new thread")."""
        self.path = path
        self.db = _connect(path, schema=True)
        self._file = self._identity()     # the file opened: one deleted or replaced while running is noticed
        self._old_readers: list = []
        self.warden_id = warden.ensure(self.db)
        self._upgrade_older_rows()    # first: with machine_minute empty, the fill below would count them again
        self._upgrade_buckets()
        self._upgrade_seen()
        # the request path's own writes (cache, prefix sightings, rate limits) are optional: they wait at most this
        # long for a lock, not the 10 s a log write may, as they run on the proxy's event loop (every agent waits).
        # Reads don't wait in WAL mode
        dbm.set_wait(self.db, int(self.QUICK_WAIT_S * 1000))
        self._quick_off = 0.0       # monotonic time until which those writes are skipped (one just failed)
        # rows a storage error keeps out of the database (full disk, read-only file, a long lock): the writer holds
        # them and retries; meanwhile their usage is counted here, so limits still see it
        self._held_lock = threading.Lock()
        self._held_agent: dict = {}     # (tenant, agent, minute) -> [tokens, usd]
        self._held_tenant: dict = {}    # (tenant, minute) -> [tokens, usd]
        self._held_machine: dict = {}   # (minute,) -> [tokens, usd]
        self._held_job: dict = {}       # (tenant, agent, job) -> [tokens, usd]
        self.held = 0
        # usage written since reads of the database began failing (_read): a partly damaged file can take new rows
        # but not give back totals, and limits must still see what this run sends (agent, tenant, machine, job)
        self._unread: tuple = ({}, {}, {}, {})
        self.trouble: str | None = None   # what's wrong, in plain words, while the log can't be written
        self.on_trouble = None            # on_trouble(trouble or None, rows held), from the writer thread
        self._q: queue.Queue = queue.Queue()
        self._closing = threading.Event()     # close() was called: the writer stops waiting for a lock
        self._w = threading.Thread(target=self._writer, daemon=True) if writer else None
        if self._w is not None:
            self._w.start()
        # requests sent upstream and not yet logged (begin/end): a proxy killed hard leaves them in its journal file
        self._j_lock = threading.Lock()
        self._j_fd: int | None = None
        self._j_path: str | None = None
        self._j_head = 0                  # length of the file's first line (the column names)
        self._j_open: dict = {}           # key -> its line, for the requests still in flight
        self._j_n = 0
        self._j_said = False
        try:
            if take_kept:
                self._take_kept()
        except Exception as e:      # a damaged file must never keep Warden from starting
            _say(f"request log: couldn't take the rows kept at an earlier shutdown: {e!r}")
        try:
            if take_kept:
                self._take_unfinished()
        except Exception as e:
            _say(f"request log: couldn't count the requests a stopped proxy left unfinished: {e!r}")

    QUICK_WAIT_S = 0.2
    QUICK_OFF_S = 5.0

    def _identity(self):
        """The database file at self.path, as (device, inode); None if there is none (or ":memory:")."""
        if self.path == ":memory:":
            return None
        try:
            s = os.stat(self.path)
        except OSError:
            return None
        return (s.st_dev, s.st_ino)

    def _moved(self) -> bool:
        """The file at self.path is no longer the one this store opened: deleted (a new one made at the next start)
        or replaced (a backup put back). SQLite would go on writing to the open, vanished file without an error,
        and everything logged from then on would be gone at the next start (usage, so limits too)."""
        if self._file is None:
            return False
        return self._identity() != self._file

    def _reopen(self, db):
        """Switch the writer and the request path's reads to the file now at self.path (made with its tables if it
        was deleted). Returns the writer's new connection."""
        new = _connect(self.path, schema=True)
        try:
            reader = _connect(self.path)
        except BaseException:
            new.close()     # retried on the next batch: don't leave one open each time (Windows keeps the file busy)
            raise
        try:
            dbm.set_wait(reader, int(self.QUICK_WAIT_S * 1000))
            wid = warden.ensure(new)
        except BaseException:
            new.close()
            reader.close()
            raise
        self._file = self._identity()
        self.warden_id = wid
        old, self.db = self.db, reader      # the old reader isn't closed: a read on the event loop may be using it
        try:
            db.close()
        except dbm.Error:
            pass
        self._old_readers.append(old)   # closed with the store
        return new

    def _quick(self, sql: str, args=()) -> bool:
        """An optional write on the request path. False if it couldn't be done (a full disk, a read-only file, a
        lock): the request goes on without it, and such writes are skipped for QUICK_OFF_S."""
        if time.monotonic() < self._quick_off:
            return False
        try:
            self.db.execute(sql, args)
            return True
        except dbm.Error as e:
            if not dbm.storage_error(e):
                raise
            self._quick_off = time.monotonic() + self.QUICK_OFF_S
            return False

    def _read(self, read, default):
        """A read on the request path. If the database can't be read (a damaged file, an I/O error), `default`:
        the request goes on, as it does when the database can't be written, and the dashboard says why."""
        try:
            v = read()
        except dbm.Error as e:
            if not dbm.storage_error(e):
                raise
            now = time.monotonic()
            if now - self._read_fail_at > 60:
                _say(f"request log: can't read the database, going on without it: {e}")
            self._read_fail_at = now
            if not self.trouble:
                self._tell(storage_problem(self.path, e).replace("can't write", "can't read", 1))
            return default
        if self._read_fail_at and time.monotonic() - self._read_fail_at > 60:
            self._read_fail_at = 0.0
            with self._held_lock:
                self._unread = ({}, {}, {}, {})     # readable again: the database has those rows
            if self.trouble and self.trouble.startswith("can't read") and not self.held:
                self._tell(None)
        return v

    _read_fail_at = 0.0

    # ---- request log (async, batched)
    def log(self, row: dict, on_written=None, begun: int | None = None) -> None:
        """Queue a row for the writer. on_written(commit_time) is called from the writer thread once the row
        (and the per-minute totals the limit checks read) are committed, or once it is given up on. If the
        database can't take it yet, on_written(None) comes first, when the row is held (counted by this store's
        limit checks from then on). begun: the request's provisional row (begin()), ended once this one is
        committed, kept in a file at shutdown, or given up on."""
        if begun is not None:
            inner = on_written

            def on_written(t, inner=inner, k=begun):
                if t is not None:
                    self.end(k)
                if inner:
                    inner(t)
        self._q.put((tuple(_text(row.get(k)) for k in COLS), on_written))

    # ---- requests in flight (audit F-012, the initech's Nov 2 decision)
    INFLIGHT = ".inflight-"   # <db>.inflight-<pid>-<random>.jsonl: this process's requests sent and not yet logged
    JOURNAL_MAX = 1 << 20     # bytes: past this, the file is rewritten with only the requests still in flight
    UNFINISHED = ("unfinished: Gorilla Warden stopped before the answer ended (crash, kill or power loss); "
                  "counted at its estimate, as the provider may have billed it")

    def begin(self, row: dict) -> int | None:
        """A provisional row for a request about to be sent upstream, at its estimate: written to this process's
        journal file at once (one write, no fsync: it survives the process being killed, not a power loss).
        The request's real row (log(begun=key)) ends it. If the process dies first, the next start logs the
        provisional row (_take_unfinished), so what the provider may have billed still counts. None: no journal
        (an in-memory database, or the file can't be written; the request goes on)."""
        if self.path == ":memory:":
            return None
        line = (json.dumps({"o": 0, "r": [_text(row.get(k)) for k in COLS]})).encode()
        with self._j_lock:
            try:
                if self._j_fd is None:
                    self._j_start()
                self._j_n += 1
                k = self._j_n
                line = line.replace(b'{"o": 0,', b'{"o": %d,' % k, 1) + b"\n"
                os.write(self._j_fd, line)
                self._j_open[k] = line
                return k
            except (OSError, TypeError, ValueError) as e:
                if not self._j_said:
                    self._j_said = True
                    _say(f"request log: can't write the in-flight journal {self._j_path}; a proxy killed hard "
                         f"loses its requests in flight: {e}")
                return None

    def end(self, key: int) -> None:
        """The request's real row is in (or kept in a file, or given up on): its provisional row is done."""
        with self._j_lock:
            if self._j_open.pop(key, None) is None or self._j_fd is None:
                return
            try:
                if not self._j_open:
                    os.ftruncate(self._j_fd, self._j_head)    # nothing in flight: back to the column names
                elif os.fstat(self._j_fd).st_size > self.JOURNAL_MAX:
                    os.ftruncate(self._j_fd, self._j_head)    # always busy: only what's still in flight, in one write
                    os.write(self._j_fd, b"".join(self._j_open.values()))
                else:
                    os.write(self._j_fd, b'{"c": %d}\n' % key)
            except OSError:
                pass

    def _j_start(self) -> None:
        """Make this process's journal file and hold it: on Linux and macOS with a lock, on Windows by keeping it
        open (another process can't rename it then), so only the files of processes no longer running are taken."""
        path = f"{self.path}{self.INFLIGHT}{os.getpid()}-{uuid.uuid4().hex[:8]}.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            head = (json.dumps({"cols": list(COLS)}) + "\n").encode()
            os.write(fd, head)
        except BaseException:
            os.close(fd)
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        self._j_fd, self._j_path, self._j_head = fd, path, len(head)

    def _j_close(self) -> None:
        """At close: the file goes if nothing is left in flight; otherwise it stays for the next start."""
        with self._j_lock:
            fd, self._j_fd = self._j_fd, None
            if fd is None:
                return
            try:
                os.close(fd)        # Windows: before it can be removed
            except OSError:
                pass
            if not self._j_open:
                try:
                    os.remove(self._j_path)
                except OSError:
                    pass

    def _take_unfinished(self) -> None:
        """Log the provisional rows of requests a stopped process sent and never logged, at their estimate,
        marked unfinished. The request is placed as having ended when its process last wrote to the journal
        (about when it died), not now: a Warden off for days doesn't count that spend in today's limits."""
        folder, base = os.path.split(os.path.abspath(self.path))
        try:
            names = sorted(n for n in os.listdir(folder) if n.startswith(base + self.INFLIGHT)
                           and (n.endswith(".jsonl") or ".jsonl.taking-" in n))
        except OSError:
            return
        for n in names:
            src = os.path.join(folder, n)
            if self._j_path and os.path.abspath(self._j_path) == src:
                continue
            fd = None
            try:
                if not n.endswith(".jsonl"):     # taken by a process killed before it was done: as in _take_kept
                    if time.time() - os.path.getmtime(src) < self.TAKE_STALE_S:
                        continue
                elif fcntl is not None:
                    fd = os.open(src, os.O_RDONLY)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)    # fails while its process runs
                ended = os.path.getmtime(src)
                mine = f"{src.split('.taking-')[0]}.taking-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                os.rename(src, mine)    # Windows: fails while its process has it open
                os.utime(mine)
            except OSError:
                continue
            finally:
                if fd is not None:
                    os.close(fd)
            rows, bad = [], 0
            try:
                with open(mine, encoding="utf-8") as f:
                    cols = json.loads(f.readline())["cols"]
                    if not (isinstance(cols, list) and all(isinstance(c, str) for c in cols)):
                        raise ValueError("no column names")
                    sent: dict = {}
                    for line in f:
                        try:
                            e = json.loads(line)
                            if "c" in e:
                                sent.pop(e["c"], None)
                            else:
                                sent[e["o"]] = dict(zip(cols, e["r"]))
                        except Exception:
                            bad += 1    # a line cut short (killed mid-write): the rest still count
            except Exception as e:
                _say(f"request log: couldn't read the journal {mine}, left there: {e!r}")
                continue
            for r in sent.values():
                if not self._sound(r):
                    bad += 1
                    continue
                r["total_ms"] = max(0.0, ended - r["ts"]) * 1000
                r["overhead_ms"] = 0.0
                r["status"] = 0
                r["error"] = self.UNFINISHED
                r["rules"] = ",".join(x for x in (r.get("rules") or "", "unfinished") if x)
                rows.append(r)
            for r in rows:
                self.log(r)
            try:
                os.remove(mine)
            except OSError:
                pass
            if rows or bad:
                _say(f"request log: {len(rows)} requests a stopped proxy sent and never logged, counted at their "
                     f"estimate ({n})" + (f"; {bad} damaged lines skipped" if bad else ""))

    KEPT = ".unwritten-"    # <db>.unwritten-<time>-<pid>.jsonl: rows a shutdown couldn't write, taken at the next start

    def _keep(self, rows: list) -> str | None:
        """Rows still unwritable at shutdown, into a private file beside the database (works when the database is
        locked or read-only but its folder isn't; on a full disk this fails too). The file's path, or None."""
        if not rows or self.path == ":memory:":
            return None
        final = f"{self.path}{self.KEPT}{time.time_ns()}-{os.getpid()}-{uuid.uuid4().hex[:8]}.jsonl"
        part = final + ".part"     # never taken half-written: the name only ends in .jsonl once it's complete
        try:
            with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                f.write(json.dumps({"cols": list(COLS)}) + "\n")   # by name: a later version may add columns
                for b in rows:
                    f.write(json.dumps(b) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(part, final)
            return final
        except (OSError, TypeError, ValueError) as e:
            _say(f"request log: couldn't keep the rows in {final} either: {e}")
            try:
                os.remove(part)
            except OSError:
                pass
            return None

    def _take_kept(self) -> None:
        """Queue the rows an earlier shutdown kept in a file (_keep). Each file is taken by renaming it first, so
        with several proxies starting on the same database only one of them writes its rows."""
        folder, base = os.path.split(os.path.abspath(self.path))
        try:
            names = sorted(n for n in os.listdir(folder) if n.startswith(base + self.KEPT)
                           and (n.endswith(".jsonl") or ".jsonl.taking-" in n))
        except OSError:
            return
        for n in names:
            src = os.path.join(folder, n)
            if not n.endswith(".jsonl"):
                # taken by a process killed before it was done (a take lasts well under a second; the time is
                # set when taken): take it again, or its rows were never written
                try:
                    if time.time() - os.path.getmtime(src) < self.TAKE_STALE_S:
                        continue
                except OSError:
                    continue
            mine = f"{src.split('.taking-')[0]}.taking-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            try:
                os.rename(src, mine)
                os.utime(mine)
            except OSError:
                continue        # another process took it
            rows, bad = [], 0
            try:
                with open(mine, encoding="utf-8") as f:
                    cols = json.loads(f.readline())["cols"]
                    if not (isinstance(cols, list) and all(isinstance(c, str) for c in cols)):
                        raise ValueError("no column names")
                    for line in f:
                        try:
                            r = dict(zip(cols, json.loads(line)))
                        except Exception:
                            r = None    # a line cut short or damaged: the rest still count
                        if r is not None and self._sound(r):
                            rows.append(r)
                        else:
                            bad += 1
            except Exception as e:
                _say(f"request log: couldn't read the rows kept in {mine}, left there: {e!r}")
                continue
            for r in rows:
                self.log(r)
            try:
                os.remove(mine)
            except OSError:
                pass
            _say(f"request log: writing {len(rows)} rows an earlier shutdown couldn't write ({n})"
                 + (f"; {bad} damaged lines skipped" if bad else ""))

    _NUM = ("input", "cache_read", "cache_write", "output", "cost_usd")
    _TEXT = ("tenant", "team", "agent", "job", "rules", "billing")

    @classmethod
    def _sound(cls, r: dict) -> bool:
        """A kept row the writer and the limit checks can use: a real time, numbers where they add up, text where
        they key. Anything else (another version's file, damage) is skipped rather than stop the writer."""
        def num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        return (num(r.get("ts")) and all(r.get(k) is None or num(r[k]) for k in cls._NUM)
                and all(r.get(k) is None or isinstance(r[k], str) for k in cls._TEXT)
                and all(v is None or isinstance(v, (str, int, float)) for v in r.values()))

    TAKE_STALE_S = 60     # a kept-rows file taken this long ago and still there: its taker died, taken again
    MAX_HELD = 100_000    # rows kept in memory while the database can't be written (~100 MB); the oldest go beyond
    LOCK_WAIT_S = 10      # how long a log write waits for another process's lock (1 s during an outage)
    LOCK_SLICE_S = 0.1    # ... in slices this long: SQLite's own wait can't be cut short (interrupt() doesn't
                          # reach it), so this is how long close() can take to cut a wait already running
    RETRY_MAX_S = 5.0     # longest wait between attempts while the database can't be written

    def _count_held(self, rows: list, sign: int) -> None:
        with self._held_lock:
            self._tally((self._held_agent, self._held_tenant, self._held_machine, self._held_job), rows, sign)
            self.held += len(rows) * sign
            if not self.held:
                self._held_agent, self._held_tenant, self._held_machine, self._held_job = {}, {}, {}, {}

    def _count_unread(self, rows: list) -> None:
        """Rows written while the database's totals can't be read: counted here for the limit checks."""
        with self._held_lock:
            self._tally(self._unread, rows, 1)
            old = int(time.time() // 60) - 2 * 1440     # limits look back a day at most
            for d in self._unread[:3]:
                if len(d) > 50000:
                    for k in [k for k in d if k[-1] < old]:
                        del d[k]

    @staticmethod
    def _tally(dicts: tuple, rows: list, sign: int) -> None:
        ti, ai, ji, ci, tsi = (COLS.index(k) for k in ("tenant", "agent", "job", "cost_usd", "ts"))
        bi, mi = COLS.index("billing"), COLS.index("total_ms")
        tok_i = [COLS.index(k) for k in ("input", "cache_read", "cache_write", "output")]
        for b in rows:
            try:
                m, tok, usd = _minute(b, tsi, mi), sum(b[k] or 0 for k in tok_i) * sign, billed_usd(b, ci, bi) * sign
            except (TypeError, ValueError, OverflowError):
                continue    # a row that can't be counted (the database refuses it too): never stop the writer
            for d, k in zip(dicts, ((b[ti], b[ai], m), (b[ti], m), (m,), (b[ti], b[ai], b[ji]))):
                v = d.setdefault(k, [0, 0.0])
                v[0] += tok; v[1] += usd

    def _held_minutes(self, tenant: str | None, agent: str | None, lo: int, hi: float, unread: bool = False) -> list:
        """Held usage (rows not yet in the database) per minute: [(minute, tokens, usd)]. unread: usage written
        since reads began failing instead."""
        if not (unread or self.held):
            return []
        dicts = self._unread if unread else (self._held_agent, self._held_tenant, self._held_machine)
        with self._held_lock:
            if tenant is None:
                return [(k[0], v[0], v[1]) for k, v in dicts[2].items() if lo <= k[0] <= hi]
            src = dicts[1] if agent is None else dicts[0]
            return [(k[-1], v[0], v[1]) for k, v in src.items()
                    if k[0] == tenant and (agent is None or k[1] == agent) and lo <= k[-1] <= hi]

    def _tell(self, trouble: str | None) -> None:
        self.trouble = trouble
        if self.on_trouble:
            try:
                self.on_trouble(trouble, self.held)
            except Exception:   # a callback must never stop the log writer
                pass

    def _writer(self):
        db = _connect(self.path)
        sql = f"INSERT INTO requests({','.join(COLS)}, warden, seq) VALUES({','.join('?' * (len(COLS) + 2))})"
        wid = self.warden_id
        ti, ji, ci = COLS.index("tenant"), COLS.index("job"), COLS.index("cost_usd")
        ai, tsi, mi = COLS.index("agent"), COLS.index("ts"), COLS.index("total_ms")
        ri, tmi, bi = COLS.index("rules"), COLS.index("team"), COLS.index("billing")
        tok_i = [COLS.index(k) for k in ("input", "cache_read", "cache_write", "output")]

        def write(batch):
            """Waits for another process's lock in LOCK_SLICE_S slices, up to LOCK_WAIT_S (1 s during an outage,
            one slice at shutdown): SQLite's own wait can't be cut short, so a close() during a 10 s wait had to
            wait it out (11-12 s on a macOS runner), and during a 1 s slice it still took over 4 s there."""
            nonlocal cut
            wait = 0 if self._closing.is_set() else 1 if short else self.LOCK_WAIT_S
            end = time.monotonic() + wait - self.LOCK_SLICE_S
            while True:
                t0 = time.monotonic()
                try:
                    return write_once(batch)
                except dbm.OperationalError as e:
                    # a lock error that came at once wasn't waited for (SQLite saw a deadlock): no use retrying
                    if (not dbm.locked(e) or self._closing.is_set() or time.monotonic() >= end
                            or time.monotonic() - t0 < self.LOCK_SLICE_S / 2):
                        cut = cut or (dbm.locked(e) and self._closing.is_set())
                        raise
                    rollback()

        def write_once(batch):
            db.execute("BEGIN")
            first = warden.take_seq(db, len(batch))   # first: takes the write lock
            db.executemany(sql, [(*b, wid, first + i) for i, b in enumerate(batch)])
            db.executemany(
                "INSERT INTO job_totals VALUES(?,?,?,1) ON CONFLICT(tenant, job) DO UPDATE SET "
                "cost_usd = cost_usd + excluded.cost_usd, requests = requests + 1",
                [(b[ti], b[ji], billed_usd(b, ci, bi)) for b in batch])
            # each agent's own job totals (per-job caps); no job ("-") has no cap
            db.executemany(
                "INSERT INTO agent_jobs VALUES(?,?,?,?,?,?) ON CONFLICT(tenant, agent, job) DO UPDATE SET "
                "tokens = tokens + excluded.tokens, usd = usd + excluded.usd, last_ts = CASE WHEN "
                "excluded.last_ts > agent_jobs.last_ts THEN excluded.last_ts ELSE agent_jobs.last_ts END",
                [(b[ti], b[ai], b[ji], sum(b[k] or 0 for k in tok_i), billed_usd(b, ci, bi), b[tsi])
                 for b in batch if b[ji] != "-"])
            # per-minute running totals: limit checks read at most 1,440 of these, however busy it gets
            per_agent: dict = {}
            per_tenant: dict = {}
            # every row: a refused or failed request carries only what was really spent (a stream cut after the
            # provider reported usage, a rejected routing attempt), and that counts against budgets too
            for b in batch:
                m, tok, usd = _minute(b, tsi, mi), sum(b[k] or 0 for k in tok_i), billed_usd(b, ci, bi)
                pa = per_agent.setdefault((b[ti], b[ai], m), [0, 0.0])
                pa[0] += tok; pa[1] += usd
                pt = per_tenant.setdefault((b[ti], m), [0, 0.0])
                pt[0] += tok; pt[1] += usd
            db.executemany("INSERT INTO usage_minute VALUES(?,?,?,?,?) ON CONFLICT(tenant, agent, minute) DO UPDATE "
                           "SET tokens = tokens + excluded.tokens, usd = usd + excluded.usd",
                           [(*k, v[0], v[1]) for k, v in per_agent.items()])
            db.executemany("INSERT INTO tenant_minute VALUES(?,?,?,?) ON CONFLICT(tenant, minute) DO UPDATE "
                           "SET tokens = tokens + excluded.tokens, usd = usd + excluded.usd",
                           [(*k, v[0], v[1]) for k, v in per_tenant.items()])
            per_machine: dict = {}
            for (_, m), v in per_tenant.items():
                pm = per_machine.setdefault(m, [0, 0.0])
                pm[0] += v[0]; pm[1] += v[1]
            db.executemany("INSERT INTO machine_minute VALUES(?,?,?) ON CONFLICT(minute) DO UPDATE "
                           "SET tokens = tokens + excluded.tokens, usd = usd + excluded.usd",
                           [(m, v[0], v[1]) for m, v in per_machine.items()])
            # active agents (licensing prep, gw/limits.py): every request counts except those refused as new
            seen: dict = {}
            for b in batch:
                if "blocked:new_agent" in (b[ri] or ""):
                    continue
                k = (b[ti], b[ai])
                if k not in seen or b[tsi] > seen[k][1]:
                    seen[k] = (b[tmi], b[tsi])
            # a request a deleted agent had in flight, written after the delete, doesn't bring it back as "seen"
            # (Nov 12 self-check: 4 deleted agents came back and the count read 1,004 for 1,000); one sent under
            # that name after the delete does count
            if seen:
                try:
                    gone = dict(((t, a), ts) for t, a, ts in db.execute("SELECT tenant, agent, ts FROM agents_deleted"))
                except dbm.sqlite3.DatabaseError:     # reads failing (a damaged file): the rows are still written
                    gone = {}
                seen = {k: v for k, v in seen.items() if not (k in gone and v[1] <= gone[k])}
            db.executemany("INSERT INTO agents_seen VALUES(?,?,?,?,?) ON CONFLICT(tenant, agent) DO UPDATE SET "
                           # the team of the latest request: an older row written late (another worker, or held
                           # while the disk was full) doesn't move the agent back to the team it had then
                           "team = CASE WHEN excluded.last_ts > agents_seen.last_ts THEN excluded.team "
                           "ELSE agents_seen.team END, last_ts = CASE WHEN excluded.last_ts > agents_seen.last_ts "
                           "THEN excluded.last_ts ELSE agents_seen.last_ts END",
                           [(k[0], k[1], v[0], v[1], v[1]) for k, v in seen.items()])
            db.execute("COMMIT")

        def attempt(rows):
            """Write rows: (written or dropped, the rest, storage error). A storage error (dbm.storage_error: full
            disk, read-only file, lock, a damaged file) leaves the rest to retry. Any other error is a row the database
            refuses: rows are then written one at a time, and only the ones refused are dropped, loudly."""
            try:
                write([b[0] for b in rows])
                return rows, [], None
            except Exception as e:
                rollback()
                if dbm.storage_error(e):
                    return [], rows, e
            for i, b in enumerate(rows):
                try:
                    write([b[0]])
                except Exception as e:
                    rollback()
                    if dbm.storage_error(e):
                        return rows[:i], rows[i:], e
                    _say(f"request log: dropped a row the database refuses: {e}")
            return rows, [], None

        def rollback():
            try:
                db.execute("ROLLBACK")
            except dbm.Error:
                pass

        def hold(rows):
            """Rows the database can't take yet: counted by this store's limit checks from now on (window,
            job_usage). on_written(None) tells the caller, which parks the request's budget hold instead of
            releasing it: other proxies don't see these rows, so the hold must keep counting them there (the
            owner's own checks leave it out; see Admission.park). on_written(commit_time) follows once written."""
            self._count_held([b[0] for b in rows], 1)
            self._done(rows, None, finished=False)
            return rows

        # Rows a storage error keeps out of the database are held (and counted) and retried, with any rows logged
        # since, every 0.2 s to RETRY_MAX_S until the database takes them: the requests went through, so their
        # usage must still count. Every row in `held` is counted while fails > 0.
        held: list = []
        fails, next_try, stop = 0, 0.0, False
        moved_said = False
        dbm.set_wait(db, int(self.LOCK_SLICE_S * 1000))    # one slice of write()'s wait for a lock
        cut = False        # close() cut a lock wait short: the rows go straight to the kept file, not tried again
        short = False      # during an outage, and at shutdown, a write waits 1 s for a lock, not 10 s: retries
                           # come every few seconds anyway, and close() must see the rows kept before it gives up
        while not stop:
            items = []
            try:
                items.append(self._q.get(timeout=max(0.0, next_try - time.monotonic()) if held else None))
                while len(items) < 500:
                    items.append(self._q.get_nowait())
            except queue.Empty:
                pass
            stop = None in items
            new = [b for b in items if b is not None]
            held += hold(new) if fails else new
            if not stop and time.monotonic() < next_try:
                continue       # rows logged while waiting to retry: held, and counted, until then
            if not held:
                continue       # only the stop marker
            if self._moved():
                gone = "replaced" if self._identity() else "deleted"
                try:
                    db, short = self._reopen(db), False
                    dbm.set_wait(db, int(self.LOCK_SLICE_S * 1000))
                    wid = self.warden_id
                    moved_said = False
                    msg = (f"the usage database {self.path} was {gone} while Gorilla Warden was running: usage is "
                           "logged to the file now there, and limits count what that file holds. Restart Gorilla "
                           "Warden so the agents and connections are read from it too")
                    _say(f"request log: {msg}")
                    self._tell(msg)
                except (dbm.Error, OSError) as e:
                    if not moved_said:
                        moved_said = True
                        _say(f"request log: the database file {self.path} was {gone}, and a new one can't be made "
                             f"there ({e}); logging to the file opened at start, which is lost at the next start")
            short = bool(fails or stop)
            if stop and cut:     # the database was locked as close() came: one more try would only add a slice
                done, rest = [], held
            else:
                done, rest, err = attempt(held)
            gave_up = bool(rest and stop)
            if gave_up:
                # shutting down with the database still unwritable: into a file the next start writes, or lost
                kept = self._keep([b[0] for b in rest])
                if kept:
                    _say(f"request log: the database can't be written ({err}); kept {len(rest)} rows in {kept} "
                         "for the next start")
                else:
                    _say(f"request log: dropped {len(rest)} rows at shutdown, the database can't be written: {err}")
                done, rest = held, []
            if fails:
                self._count_held([b[0] for b in done], -1)
            if self._read_fail_at and done and not gave_up:
                self._count_unread([b[0] for b in done])
            self._done(done, time.time())
            if rest:
                if not fails:
                    rest = hold(rest)
                    _say(f"request log: write failed, keeping the rows and retrying: {err}")
                fails += 1
                self._tell(storage_problem(self.path, err))
                if len(rest) > self.MAX_HELD:
                    gone, rest = rest[:len(rest) - self.MAX_HELD], rest[len(rest) - self.MAX_HELD:]
                    self._count_held([b[0] for b in gone], -1)
                    _say(f"request log: dropped the {len(gone)} oldest held rows (over {self.MAX_HELD} held): {err}")
                    self._done(gone, time.time())
                held = rest
                next_try = time.monotonic() + min(self.RETRY_MAX_S, 0.2 * 2 ** (fails - 1))
                continue
            if fails and not gave_up:     # kept in a file or dropped above: not written
                _say(f"request log: written again ({len(done)} rows held meanwhile)")
                if self.trouble:
                    self._tell(None)
            held, fails, next_try = [], 0, 0.0
        self._q.task_done()     # the stop marker
        try:
            db.close()          # Windows keeps an open file locked: release it when the writer ends
        except dbm.Error:
            pass

    def _done(self, items: list, written: float | None, finished: bool = True) -> None:
        for _, cb in items:
            if cb:
                try:
                    cb(written)
                except Exception:   # a callback must never stop the log writer
                    pass
        if finished:
            for _ in items:
                self._q.task_done()

    def flush(self) -> None:
        self._q.join()

    def close(self) -> None:
        """Returns once every row logged is in the database or in a kept file on disk (fsync'd, see _keep), or
        reported dropped (the file can't be made either): it waits for the writer, not a timer. The writer's
        steps after this are each bounded: the lock-wait slice in progress (LOCK_SLICE_S), no further wait, then
        the file. Its share of the stop budget (gw/app.py STOP_WAIT_S) is in the comment there."""
        self._closing.set()
        if self._w is not None:
            self._q.put(None)
            self._w.join()
        self._j_close()
        for c in (*self._old_readers, self.db):
            c.close()

    TOKENS = "COALESCE(SUM(input + cache_read + cache_write + output), 0)"
    BILLED = "SUM(CASE WHEN billing='subscription' THEN 0 ELSE cost_usd END)"     # dollar limits count API-billed spend only, as billed_usd()

    def window(self, tenant: str | None, agent: str | None, since: float,
               until: float | None = None) -> tuple[int, float, float | None]:
        """(tokens, usd, oldest ts) used since `since`, for one agent, the whole tenant (agent None) or this whole
        Warden (tenant None: every tenant on the machine).
        Read from per-minute totals, so the cost does not grow with traffic. The minute
        containing `since` is counted whole, so a window can run up to a minute long:
        limits err towards blocking slightly early, never late. Rows the writer holds (the database can't be
        written) count too."""
        # held first, then the database: a write that lands in between is counted twice for this one check
        # (errs towards blocking), never not at all
        held = self._held_minutes(tenant, agent, int(since // 60), _hi(until))
        tok, usd, oldest = self._read(lambda: window(self.db, tenant, agent, since, until), None) or (0, 0.0, None)
        if self._read_fail_at:    # reads have failed this run: what it wrote since can't be read back
            held = held + self._held_minutes(tenant, agent, int(since // 60), _hi(until), unread=True)
        for m, t, u in held:
            tok, usd, oldest = tok + t, usd + u, min(oldest, m * 60.0) if oldest is not None else m * 60.0
        return tok, usd, oldest

    def window_minutes(self, tenant: str | None, agent: str | None, since: float,
                       until: float | None = None) -> list[tuple[float, int, float]]:
        """The per-minute totals behind window(), oldest first: (minute start ts, tokens, usd). Read only
        when a limit blocks, to work out when usage falls back under it."""
        m, hi = int(since // 60), _hi(until)
        held = self._held_minutes(tenant, agent, m, hi)     # first, as in window()
        if tenant is None:
            sql, args = "SELECT minute, tokens, usd FROM machine_minute WHERE minute>=? AND minute<=? ORDER BY minute", (m, hi)
        elif agent is None:
            sql, args = ("SELECT minute, SUM(tokens), SUM(usd) FROM tenant_minute WHERE tenant=? AND minute>=? "
                         "AND minute<=? GROUP BY minute ORDER BY minute", (tenant, m, hi))
        else:
            sql, args = ("SELECT minute, SUM(tokens), SUM(usd) FROM usage_minute WHERE tenant=? AND agent=? "
                         "AND minute>=? AND minute<=? GROUP BY minute ORDER BY minute", (tenant, agent, m, hi))
        rows = self._read(lambda: self.db.execute(sql, args).fetchall(), [])
        if self._read_fail_at:
            held = held + self._held_minutes(tenant, agent, m, hi, unread=True)
        per = {r[0]: [r[1] or 0, r[2] or 0.0] for r in rows}
        for minute, t, u in held:
            v = per.setdefault(minute, [0, 0.0])
            v[0] += t; v[1] += u
        return [(k * 60.0, v[0], v[1]) for k, v in sorted(per.items())]

    def save_limits(self, account: str, headers: dict) -> None:
        """Remember a provider account's rate limits (the -limit headers only; never a credential: the
        account key is a hash), so a restart doesn't begin with a burst of unknown-limit requests."""
        import json
        lim = {k: v for k, v in headers.items() if k.endswith("-limit") or "-limit-" in k}
        if lim:
            self._quick("INSERT INTO account_limits VALUES(?,?,?) ON CONFLICT(account) DO UPDATE SET "
                        "headers = excluded.headers, ts = excluded.ts", (account, json.dumps(lim), time.time()))

    def load_limits(self, max_age_days: int = 30) -> list:
        import json
        from . import providers
        out = []
        for a, h in self._read(lambda: self.db.execute("SELECT account, headers FROM account_limits WHERE ts > ?",
                                                       (time.time() - max_age_days * 86400,)).fetchall(), []):
            h = json.loads(h)
            # saved before adapters existed: provider header names -> neutral fields
            out.append((a, h if any(k.startswith("gw-") for k in h) else providers.neutral_limits(h)))
        return out

    def active_counts(self, now: float, days: int = 30) -> tuple[int, int]:
        """(agents, teams) with a request in the last `days` days. Team = each agent's latest team."""
        r = self._read(lambda: self.db.execute("SELECT COUNT(*), COUNT(DISTINCT tenant || '/' || team) FROM agents_seen "
                                               "WHERE last_ts > ?", (now - days * 86400,)).fetchone(), (0, 0))
        return r[0], r[1]

    def is_active(self, tenant: str, agent: str, now: float, days: int = 30) -> bool:
        # unreadable: taken as active, so a running agent is never treated as new
        return self._read(lambda: self.db.execute("SELECT 1 FROM agents_seen WHERE tenant=? AND agent=? AND last_ts > ?",
                                                  (tenant, agent, now - days * 86400)).fetchone(), (1,)) is not None

    def team_active(self, tenant: str, team: str, now: float, days: int = 30) -> bool:
        return self._read(lambda: self.db.execute("SELECT 1 FROM agents_seen WHERE tenant=? AND team=? AND last_ts > ? "
                                                  "LIMIT 1", (tenant, team, now - days * 86400)).fetchone(), (1,)) is not None

    def _upgrade_seen(self):
        """A database from before agents_seen: fill it from the last 30 days of requests once."""
        since = time.time() - 30 * 86400
        # checked by reading first: an insert takes the write lock even when it adds nothing, and these run at every
        # start (a database with no traffic yet, or none for days), so another program's lock kept Warden down
        if self.db.execute("SELECT 1 FROM agents_seen LIMIT 1").fetchone() or \
                not self.db.execute("SELECT 1 FROM requests WHERE ts > ? LIMIT 1", (since,)).fetchone():
            return
        self._backfill(["INSERT OR IGNORE INTO agents_seen SELECT tenant, agent, MAX(team), MIN(ts), MAX(ts) "
                        "FROM requests WHERE ts > ? GROUP BY tenant, agent"], (since,))

    def _upgrade_older_rows(self):
        """Rows a release before Warden IDs wrote after this database was upgraded (going back to it, then forward
        again): it keeps none of agent_jobs, machine_minute and agents_seen, and the one-time fills above don't run
        again, so per-job caps and machine limits missed that use. Such rows have no seq and are newer than the
        Warden ID; each is counted once, then given this Warden's ID (rows without one are this Warden's anyway)."""
        mine = "seq IS NULL AND warden IS NULL AND ts > (SELECT created FROM warden WHERE id = 1)"
        if not self.db.execute(f"SELECT 1 FROM requests WHERE {mine} LIMIT 1").fetchone():    # read first, as above
            return
        tok = "input + cache_read + cache_write + output"
        self._backfill([
            f"INSERT INTO agent_jobs SELECT tenant, agent, job, {self.TOKENS}, COALESCE({self.BILLED}, 0), MAX(ts) "
            f"FROM requests WHERE {mine} AND job != '-' GROUP BY tenant, agent, job "
            "ON CONFLICT(tenant, agent, job) DO UPDATE SET tokens = tokens + excluded.tokens, "
            "usd = usd + excluded.usd, last_ts = CASE WHEN excluded.last_ts > agent_jobs.last_ts "
            "THEN excluded.last_ts ELSE agent_jobs.last_ts END",
            f"INSERT INTO machine_minute SELECT CAST(ts/60 AS INT), SUM({tok}), COALESCE({self.BILLED}, 0) "
            f"FROM requests WHERE {mine} GROUP BY 1 "
            "ON CONFLICT(minute) DO UPDATE SET tokens = tokens + excluded.tokens, usd = usd + excluded.usd",
            f"INSERT INTO agents_seen SELECT tenant, agent, MAX(team), MIN(ts), MAX(ts) FROM requests WHERE {mine} "
            "GROUP BY tenant, agent ON CONFLICT(tenant, agent) DO UPDATE SET last_ts = CASE WHEN "
            "excluded.last_ts > agents_seen.last_ts THEN excluded.last_ts ELSE agents_seen.last_ts END",
            f"UPDATE requests SET warden = ? WHERE {mine}"], (self.warden_id,))

    def _backfill(self, statements: list, args=()) -> None:
        """A one-time fill at start, in one transaction. Best effort: with the database locked or read-only it's
        left for the next start, and Warden starts anyway (after 1 s, not the 10 s a log write waits)."""
        dbm.set_wait(self.db, 1000)
        try:
            self.db.execute("BEGIN")
            for sql in statements:
                self.db.execute(sql, args if "?" in sql else ())
            self.db.execute("COMMIT")
        except dbm.OperationalError as e:
            try:
                self.db.execute("ROLLBACK")
            except dbm.Error:
                pass
            _say(f"request log: a one-time fill was left for the next start: {e}")
        finally:
            dbm.set_wait(self.db, 10000)

    def _upgrade_buckets(self):
        """A database from before per-minute totals: build them from the last day of requests once."""
        machine = "INSERT OR IGNORE INTO machine_minute SELECT minute, SUM(tokens), SUM(usd) FROM tenant_minute GROUP BY minute"
        if self.db.execute("SELECT 1 FROM tenant_minute LIMIT 1").fetchone():
            if not self.db.execute("SELECT 1 FROM machine_minute LIMIT 1").fetchone():   # from before machine totals
                self._backfill([machine])
            return
        since = time.time() - 86400 * 2
        if not self.db.execute("SELECT 1 FROM requests WHERE ts>? LIMIT 1", (since,)).fetchone():
            return      # nothing to fill from (idle for days: pruning emptied the totals), so no write at each start
        tok = "input + cache_read + cache_write + output"
        self._backfill([f"INSERT OR IGNORE INTO usage_minute SELECT tenant, agent, CAST(ts/60 AS INT), SUM({tok}), "
                        f"{self.BILLED} FROM requests WHERE ts>? GROUP BY 1, 2, 3",
                        f"INSERT OR IGNORE INTO tenant_minute SELECT tenant, CAST(ts/60 AS INT), SUM({tok}), "
                        f"{self.BILLED} FROM requests WHERE ts>? GROUP BY 1, 2", machine], (since,))

    def job_usage(self, tenant: str, agent: str, job: str) -> tuple[int, float]:
        """One agent's use of one job id: job ids are the agents' own labels, and two agents using the same
        one ("main", a date) must not trip each other's per-job caps. From agent_jobs, which outlives the request
        rows (pruned after keep_days)."""
        q = "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(usd), 0) FROM agent_jobs WHERE tenant=? AND job=? AND agent=?"
        t, u = 0, 0.0
        if self.held:     # held first, as in window()
            with self._held_lock:
                t, u = self._held_job.get((tenant, agent, job), (0, 0.0))
        tok, usd = self._read(lambda: self.db.execute(q, (tenant, job, agent)).fetchone(), (0, 0.0))
        if self._read_fail_at:
            with self._held_lock:
                ut, uu = self._unread[3].get((tenant, agent, job), (0, 0.0))
            tok, usd = tok + ut, usd + uu
        return tok + t, usd + u

    def job_cost(self, tenant: str, job: str) -> float:
        held = 0.0
        if self.held:     # held first, as in window()
            with self._held_lock:
                held = sum(v[1] for k, v in self._held_job.items() if k[0] == tenant and k[2] == job)
        r = self._read(lambda: self.db.execute("SELECT cost_usd FROM job_totals WHERE tenant=? AND job=?",
                                               (tenant, job)).fetchone(), None)
        if self._read_fail_at:
            with self._held_lock:
                held += sum(v[1] for k, v in self._unread[3].items() if k[0] == tenant and k[2] == job)
        return (r[0] if r else 0.0) + held

    # ---- exact-response cache (always keyed by tenant)
    def cache_get(self, tenant: str, key: str, now: float, ttl: float | None = None) -> tuple[str, float] | None:
        """ttl: the longest an entry may live; an entry expiring later was stored before the clock went back."""
        hi = now + ttl if ttl is not None else float("inf")
        r = self._read(lambda: self.db.execute("SELECT body, baseline_usd FROM response_cache WHERE tenant=? AND key=? "
                                               "AND expires>? AND expires<=?", (tenant, key, now, hi)).fetchone(), None)
        return (r[0], r[1]) if r else None

    _cache_put_bytes = 0   # stored by this process since the last cap check

    def cache_put(self, tenant: str, key: str, body: str, baseline_usd: float, expires: float) -> bool:
        size = len(body.encode())
        if size > CACHE_MAX_BODY:
            return False
        if not self._quick("INSERT INTO response_cache(tenant, key, body, baseline_usd, expires, size) "
                           "VALUES(?,?,?,?,?,?) ON CONFLICT(tenant, key) DO UPDATE SET body = excluded.body, "
                           "baseline_usd = excluded.baseline_usd, expires = excluded.expires, size = excluded.size",
                           (tenant, key, body, baseline_usd, expires, size)):
            return False   # not stored (the database can't be written): the agent has its answer anyway
        self._cache_put_bytes += size
        if self._cache_put_bytes >= CACHE_CHECK_EVERY:
            self._cache_put_bytes = 0
            try:
                cache_trim(self.db)
            except dbm.Error:   # busy: the next check or the hourly prune does it
                pass
        return True

    def seen_recently(self, tenant: str, key: str, now: float, window: float) -> bool:
        """True if this prefix was seen for this tenant within `window` seconds; records it."""
        r = self._read(lambda: self.db.execute("SELECT ts FROM prefix_seen WHERE tenant=? AND key=?",
                                               (tenant, key)).fetchone(), None)
        self._quick("INSERT INTO prefix_seen VALUES(?,?,?) ON CONFLICT(tenant, key) DO UPDATE SET ts = excluded.ts",
                    (tenant, key, now))
        return bool(r) and now - r[0] <= window

    # ---- stored conversations, as the loop stop keeps them (rules.compact_chain), by the provider's answer id
    def chain_get(self, tenant: str, rid: str, now: float) -> tuple[list | None, int]:
        """(the kept conversation, its size in tokens as the provider counted it); (None, 0) if not kept."""
        r = self._read(lambda: self.db.execute("SELECT body FROM response_chain WHERE tenant=? AND id=? AND expires>? "
                                               "AND expires<=?", (tenant, rid, now, now + CHAIN_TTL)).fetchone(), None)
        try:
            v = json.loads(r[0]) if r else None
        except ValueError:
            return None, 0
        if isinstance(v, list):    # kept before the size was (Oct 10)
            return v, 0
        if not isinstance(v, dict) or not isinstance(v.get("chain"), list):
            return None, 0
        t = v.get("tokens")
        return v["chain"], t if isinstance(t, int) and not isinstance(t, bool) and t > 0 else 0

    _chain_put_bytes = 0

    def chain_put(self, tenant: str, rid: str, chain: list, now: float, tokens: int = 0) -> bool:
        body = json.dumps({"chain": chain, "tokens": int(tokens)}, separators=(",", ":"))
        size = len(body)
        if not self._quick("INSERT INTO response_chain VALUES(?,?,?,?,?) ON CONFLICT(tenant, id) DO UPDATE SET "
                           "body = excluded.body, expires = excluded.expires, size = excluded.size",
                           (tenant, rid, body, now + CHAIN_TTL, size)):
            return False
        self._chain_put_bytes += size
        if self._chain_put_bytes >= CHAIN_CHECK_EVERY:
            self._chain_put_bytes = 0
            try:
                cache_trim(self.db, CHAIN_MAX_BYTES, table="response_chain")
            except dbm.Error:   # busy: the next check or the hourly prune does it
                pass
        return True

    def chains_used(self, tenant: str, now: float, mark: bool = False) -> bool:
        """Has this tenant continued a stored conversation in the last day? (`mark`: it just did.) Answers are
        kept for the loop stop only then: most agents resend their whole conversation and never continue one."""
        if mark:
            self._quick("INSERT INTO prefix_seen VALUES(?,?,?) ON CONFLICT(tenant, key) DO UPDATE SET "
                        "ts = excluded.ts", (tenant, CHAINS_KEY, now))
            return True
        r = self._read(lambda: self.db.execute("SELECT ts FROM prefix_seen WHERE tenant=? AND key=?",
                                               (tenant, CHAINS_KEY)).fetchone(), None)
        return bool(r) and now - r[0] <= 86400

    def cache_purge(self, now: float | None = None) -> int:
        return self.db.execute("DELETE FROM response_cache WHERE expires<=?",
                               (now if now is not None else time.time(),)).rowcount
