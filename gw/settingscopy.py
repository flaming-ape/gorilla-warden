# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A copy of this Warden's settings, and recovery from it when the database's settings tables are damaged.

The settings (connections with their encrypted API keys, agents with their token hashes, the dashboard's settings
and the Warden's identity) are a few small tables in the database, next to the request history. A damaged page in
one of them used to stop the start ("connections"), give a traceback ("registry_version"), or start a Warden that
refused every agent ("agents"). Usage history can be lost without stopping anyone; the settings can't.

  save()     the dashboard writes <data>/backups/<db name>.settings.db whenever the settings change (checked every
             minute; the previous copy is kept as .prev). Read from a healthy file only: a read that fails never
             replaces a good copy. API keys stay encrypted with the master key, which is never in the copy.
  recover()  at start, before any process opens the database: if a settings table is damaged and a copy exists,
             the damaged file (with its -wal/-shm) is renamed <db>.damaged-<time>, never deleted, and a new
             database is made from the copy. Request history starts empty; the dashboard says what happened.
             Without a copy, or if the file can't be moved, start stops with a plain message, as before.

SQLite only (a Warden's database); the hub's Postgres has its own backups.
"""
import json
import os
import sqlite3
import time

from .store import private_path

TABLES = ("connections", "agents", "ui_settings", "registry_version", "warden")
SEQ_JUMP = 10 ** 12     # a restored Warden's record numbers start far past any the damaged file may have used
NOTICE_KEY = "settings_recovered"


def copy_path(db: str) -> str:
    d, name = os.path.split(os.path.abspath(db))
    return os.path.join(d, "backups", name + ".settings.db")


def _connect(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=2.0, isolation_level=None)


def _problem(c: sqlite3.Connection) -> str | None:
    """Why the settings tables are damaged, or None (also None when it can't tell: locked, missing tables)."""
    try:
        have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in TABLES:
            if t in have:
                try:
                    rows = c.execute(f"PRAGMA quick_check({t})").fetchall()
                except sqlite3.DatabaseError as e:
                    if isinstance(e, sqlite3.OperationalError):
                        raise
                    return f"table {t}: {e}"
                if rows != [("ok",)]:
                    return f"table {t}: {rows[0][0] if rows else 'no answer from the check'}"
    except sqlite3.OperationalError:     # locked, read-only, I/O: not damage (the store reports those)
        return None
    except sqlite3.DatabaseError as e:   # CORRUPT / NOTADB
        return str(e)
    return None


def damaged(db: str) -> str | None:
    """Why the settings tables of the database at `db` are damaged, or None. Changes no rows, but closing the
    connection folds a WAL left by a crashed process into the file (SQLite does that on the last close)."""
    if not os.path.exists(db):
        return None
    try:
        c = _connect(db)
    except sqlite3.Error:
        return None
    try:
        return _problem(c)
    finally:
        c.close()


def _snapshot(c: sqlite3.Connection) -> dict:
    """{table: (create sql, [index sql], column names, rows)} for the settings tables present. Raises on damage."""
    out = {}
    for t in TABLES:
        r = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
        if not r:
            continue
        idx = [x[0] for x in c.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? "
                                       "AND sql IS NOT NULL ORDER BY name", (t,))]
        cur = c.execute(f"SELECT * FROM {t} ORDER BY rowid")
        out[t] = (r[0], idx, [d[0] for d in cur.description], cur.fetchall())
    return out


def _same(a: dict, b: dict) -> bool:
    """Equal settings; the Warden's record counter (it moves with every request) doesn't count as a change."""
    def norm(s):
        s = dict(s)
        if "warden" in s:
            sql, idx, cols, rows = s["warden"]
            if "seq" in cols:
                i = cols.index("seq")
                rows = [r[:i] + (None,) + r[i + 1:] for r in rows]
            s["warden"] = (sql, idx, cols, rows)
        return s
    return norm(a) == norm(b)


def _read_copy(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        c = _connect(path)
        try:
            if _problem(c):
                return None
            return _snapshot(c)
        finally:
            c.close()
    except sqlite3.Error:
        return None


def save(db: str) -> bool:
    """Write the copy if the settings changed since the last one. True if written. Never from a damaged read."""
    c = _connect(db)
    try:
        if _problem(c):
            return False
        c.execute("BEGIN")      # one read: an agent never points at a connection the copy doesn't have
        try:
            snap = _snapshot(c)
        finally:
            c.execute("COMMIT")
    finally:
        c.close()
    if "connections" not in snap or "agents" not in snap:
        return False            # not set up yet (the dashboard makes these at its start)
    if not snap["connections"][3] and not snap["agents"][3]:
        return False            # nothing to recover: a missing or replaced file must never push a good copy out
    dst = copy_path(db)
    old = _read_copy(dst)
    if old is not None and _same(old, snap):
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    private_path(os.path.dirname(dst), 0o700)
    tmp = f"{dst}.tmp-{os.getpid()}"
    if os.path.exists(tmp):
        os.remove(tmp)
    private_path(tmp)
    try:
        out = _connect(tmp)
        try:
            out.execute("BEGIN")
            for t, (sql, idx, cols, rows) in snap.items():
                out.execute(sql)
                for s in idx:
                    out.execute(s)
                out.executemany(f"INSERT INTO {t}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", rows)
            out.execute("COMMIT")
        finally:
            out.close()
    except (sqlite3.Error, OSError):   # a full disk: the half-made file goes (it was left, one per process id)
        for f in (tmp, tmp + "-journal"):
            if os.path.exists(f):
                os.remove(f)
        raise
    if old is not None:
        os.replace(dst, dst[:-3] + ".prev.db")
    os.replace(tmp, dst)
    return True


def _best_copy(db: str) -> tuple[str, dict] | None:
    for p in (copy_path(db), copy_path(db)[:-3] + ".prev.db"):
        snap = _read_copy(p)
        if snap and "connections" in snap and "agents" in snap:
            return p, snap
    return None


def _move_aside(db: str, stamp: str) -> str:
    """Rename the database and its -wal/-shm together (the WAL belongs to that file: left behind, a new database
    would read it). All or nothing."""
    dst, n = f"{db}.damaged-{stamp}", 1
    while any(os.path.exists(dst + suffix) for suffix in ("", "-wal", "-shm")):   # never over an earlier one
        n += 1
        dst = f"{db}.damaged-{stamp}-{n}"
    done = []
    try:
        for suffix in ("-wal", "-shm", ""):
            if os.path.exists(db + suffix):
                os.replace(db + suffix, dst + suffix)
                done.append(suffix)
    except OSError:
        for suffix in reversed(done):
            try:
                os.replace(dst + suffix, db + suffix)
            except OSError:
                pass
        raise
    return dst


def _restore(snap: dict, db: str, notice: tuple | None = None) -> None:
    """Build the new database beside it and move it in whole: a start cut off half-way must not leave an empty
    file that the next start takes as healthy."""
    tmp = db + ".restoring"
    for suffix in ("", "-journal"):
        if os.path.exists(tmp + suffix):
            os.remove(tmp + suffix)
    private_path(tmp)
    c = _connect(tmp)
    try:
        c.execute("BEGIN")
        for t, (sql, idx, cols, rows) in snap.items():
            c.execute(sql)
            for s in idx:
                c.execute(s)
            if t == "warden" and "seq" in cols:
                i = cols.index("seq")
                rows = [r[:i] + ((r[i] or 0) + SEQ_JUMP,) + r[i + 1:] for r in rows]
            c.executemany(f"INSERT INTO {t}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", rows)
        if notice and "ui_settings" in snap:
            c.execute("INSERT INTO ui_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET "
                      "value = excluded.value", notice)
        c.execute("COMMIT")
    finally:
        c.close()
    os.replace(tmp, db)


def recover(db: str, clock=time.time) -> tuple[str | None, str | None]:
    """At start, before any process opens the database. Returns (problem, note): a problem stops the start (plain
    words); a note is printed and shown on the dashboard. (None, None) = nothing wrong."""
    cut_off = not os.path.exists(db) and os.path.exists(db + ".restoring")    # the last start stopped mid-way
    why = "an earlier recovery was cut off" if cut_off else damaged(db)
    if why is None:
        return None, None
    best = _best_copy(db)
    if best is None:
        return (f"The database {db} is damaged ({why}) and there is no copy of its settings yet. Move it aside to "
                f"start fresh (its settings and history are lost), or restore a backup."), None
    src, snap = best
    now = clock()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    try:
        moved = _move_aside(db, stamp) if not cut_off else "a .damaged file beside it (an earlier start)"
    except OSError as e:
        return (f"The database {db} is damaged ({why}). Gorilla Warden has a copy of its settings but couldn't move "
                f"the damaged file aside ({e.strerror or e}): close any program using it and start again."), None
    copied = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(src)))
    n_conn, n_agents = len(snap["connections"][3]), len(snap["agents"][3])
    note = (f"The database was damaged ({why}). Gorilla Warden moved it to {moved} and started a new one with the "
            f"settings saved {copied}: {n_conn} connection(s) and {n_agents} agent(s). Request history and usage "
            f"totals start again from now. Changes made after {copied} need to be made again.")
    short = (f"The database was damaged: moved aside, settings restored from the copy of {copied} ({n_conn} "
             f"connections, {n_agents} agents). Usage history starts again.")
    try:
        _restore(snap, db, (NOTICE_KEY, json.dumps({"ts": now, "text": note, "short": short})))
    except (sqlite3.Error, OSError) as e:
        if cut_off:
            return f"Restoring the settings of {db} from {src} failed ({e}).", None
        try:        # the half-made new file out of the way, the damaged one back: the next start says so again
            for suffix in ("-wal", "-shm", ""):
                if os.path.exists(db + suffix):
                    os.replace(db + suffix, f"{moved}.restore-failed{suffix}")
            for suffix in ("-wal", "-shm", ""):
                if os.path.exists(moved + suffix):
                    os.replace(moved + suffix, db + suffix)
        except OSError:
            pass
        return f"The database {db} is damaged ({why}) and restoring its settings from {src} failed ({e}).", None
    return None, note
