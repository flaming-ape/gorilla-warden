# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The storage layer's database primitives (plan F1, docs/plan-onboarding-and-hub.md 5.1). The storage modules
(store, registry, warden, outbox) reach the database through these and write their SQL in the subset SQLite and
PostgreSQL both accept (upserts as ON CONFLICT, no rowid, no INSERT OR ..., no PRAGMA); tests/test_storage_sql.py
checks that. A Warden always uses SQLite (no database server on developer machines); the hub will use Postgres:
its implementation of these functions comes with the hub (Nov), together with CI runs against both.

What stays SQLite-only on purpose: opening and tuning the file (connect), and upgrades of databases written by
older SQLite-only versions (functions named _upgrade*), which a Postgres database never needs.
"""
import random
import sqlite3
import time

DIALECT = "sqlite"
# errors a caller can catch without knowing the backend
OperationalError = sqlite3.OperationalError   # can't write now: full disk, read-only, locked
IntegrityError = sqlite3.IntegrityError       # a unique key or other constraint refused the row
Error = sqlite3.Error


def storage_error(e: BaseException) -> bool:
    """The database can't be used right now, as opposed to refusing one row or statement: can't write (full disk,
    read-only, locked; OperationalError, which also covers I/O errors), or the file is damaged ("database disk image
    is malformed", "file is not a database": SQLite's CORRUPT and NOTADB, which Python raises as plain DatabaseError)."""
    return isinstance(e, OperationalError) or type(e) is sqlite3.DatabaseError


# the WAL file is cut back to this size whenever it's checkpointed back to the start. Without it, it stays as big as
# it ever got until Warden stops: a reader left open for hours (a sqlite3 shell in a transaction, a backup tool)
# stops checkpoints from restarting it, and 30,000 requests meanwhile left a 45 MB WAL for the rest of the run
JOURNAL_LIMIT = 16 * 1024 * 1024


def connect(path: str, busy_ms: int = 10000) -> sqlite3.Connection:
    """A connection in autocommit mode (transactions are explicit), shared between threads by the caller's own
    locking, WAL journal so readers never wait for the writer."""
    c = sqlite3.connect(path, timeout=busy_ms / 1000, isolation_level=None, check_same_thread=False)
    c.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    c.execute(f"PRAGMA journal_size_limit={int(JOURNAL_LIMIT)}")
    return c


def wal(c, then=None) -> None:
    """Switch to WAL (and run `then(c)`, e.g. creating tables). Either can answer "database is locked" without
    waiting when several processes start at the same moment: retried for a few seconds."""
    for attempt in range(50):
        try:
            c.execute("PRAGMA journal_mode=WAL")
            if then:
                then(c)
            break
        except sqlite3.OperationalError:
            if attempt == 49:
                raise
            time.sleep(0.05 + random.random() * 0.1)
    c.execute("PRAGMA synchronous=NORMAL")


def locked(e: BaseException) -> bool:
    """Another connection holds the lock (SQLITE_BUSY / LOCKED), as opposed to a full disk or a damaged file."""
    return isinstance(e, OperationalError) and ("locked" in str(e) or "busy" in str(e))


def set_wait(c, ms: int) -> None:
    """How long a statement waits for another process's write lock before failing."""
    c.execute(f"PRAGMA busy_timeout={int(ms)}")


def script(c, sql: str) -> None:
    """Several statements (schema)."""
    c.executescript(sql)


def begin_write(c) -> None:
    """Start a transaction that holds the write lock from its first statement, so a read-then-write inside it
    can't be overtaken by another process (Postgres: BEGIN plus a row or advisory lock)."""
    c.execute("BEGIN IMMEDIATE")


def columns(c, table: str) -> set[str]:
    """The table's column names; empty if it doesn't exist."""
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def insert_id(c, sql: str, args=()) -> int:
    """Run an INSERT into a table with an integer id and return the new row's id."""
    return c.execute(sql, args).lastrowid
