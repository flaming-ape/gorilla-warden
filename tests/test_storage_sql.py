# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The storage modules write SQL that SQLite and PostgreSQL both accept (plan F1: the hub will run the same storage
code on Postgres). SQLite-only spellings and calls are allowed only in gw/db.py and in _upgrade* functions (upgrades
of databases written by older, SQLite-only versions)."""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = ("gw/store.py", "gw/registry.py", "gw/warden.py", "gw/outbox.py")

SQLITE_ONLY = [
    (re.compile(r"\bOR\s+(IGNORE|REPLACE)\b", re.I), "INSERT OR ...: use ON CONFLICT"),
    (re.compile(r"\browid\b", re.I), "rowid: use the primary key"),
    (re.compile(r"\bPRAGMA\b", re.I), "PRAGMA: gw/db.py"),
    (re.compile(r"sqlite_master", re.I), "sqlite_master: db.columns()"),
    (re.compile(r"\bBEGIN\s+IMMEDIATE\b", re.I), "BEGIN IMMEDIATE: db.begin_write()"),
    (re.compile(r"\b(MAX|MIN)\(\s*[^()]+,[^()]+\)", re.I), "scalar MAX(a, b)/MIN(a, b): use CASE"),
    (re.compile(r"\bAUTOINCREMENT\b|\bIFNULL\(|\bGLOB\b|\bstrftime\(|\bdatetime\(", re.I), "SQLite-only function"),
    (re.compile(r"CAST\([^()]*\bAS\s+INT(EGER)?\s*\)", re.I), "CAST(x AS INT) truncates in SQLite, rounds in Postgres"),
]
SQLITE_CALLS = {"executescript": "db.script()", "lastrowid": "db.insert_id()"}


def exempt_ranges(tree) -> list[tuple[int, int]]:
    return [(n.lineno, n.end_lineno) for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("_upgrade")]


def problems(path: str) -> list[str]:
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    skip = exempt_ranges(tree)
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    out = []
    for n in ast.walk(tree):
        line = getattr(n, "lineno", 0)
        if any(a <= line <= b for a, b in skip):
            continue
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            for rx, why in SQLITE_ONLY:
                if rx.search(n.value):
                    out.append(f"{path}:{line}: {why}: {n.value[:80]!r}")
        if isinstance(n, ast.Attribute) and n.attr in SQLITE_CALLS:
            out.append(f"{path}:{line}: .{n.attr}: use {SQLITE_CALLS[n.attr]}")
        if isinstance(n, ast.Attribute) and n.attr == "connect" and getattr(n.value, "id", "") == "sqlite3":
            out.append(f"{path}:{line}: sqlite3.connect: use db.connect()")
    return out


class StorageSqlTest(unittest.TestCase):
    def test_storage_sql_is_portable(self):
        found = [p for m in MODULES for p in problems(m)]
        self.assertEqual(found, [], "\n".join(found))

    def test_the_check_catches_sqlite_only_sql(self):
        # the check itself: each pattern fires on a known SQLite-only spelling
        for sql in ("INSERT OR IGNORE INTO t VALUES(1)", "SELECT rowid FROM t", "PRAGMA table_info(t)",
                    "BEGIN IMMEDIATE", "UPDATE t SET a = MAX(a, excluded.a)", "SELECT CAST(ts/60 AS INT) FROM t"):
            self.assertTrue(any(rx.search(sql) for rx, _ in SQLITE_ONLY), sql)
        for sql in ("SELECT MAX(ts) FROM t", "INSERT INTO t VALUES(1) ON CONFLICT DO NOTHING",
                    "SELECT 1 WHERE a > ? OR (a = ? AND b > ?)"):
            self.assertFalse(any(rx.search(sql) for rx, _ in SQLITE_ONLY), sql)


if __name__ == "__main__":
    unittest.main()
