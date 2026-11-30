# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Move a per-user Linux or macOS install into the system service (docs/system-account-design.md section 5, initech, Nov 13:
"existing installs move over cleanly, with keys, limits, agents and history kept").

    sudo gorilla-warden service install --system        (finds the per-user install of the user who ran sudo)

Order: check that the data folder, everything in it and the key file are plain files and folders of the user's
(no links, no second names: an agent running as the user can plant anything there); stop and disable the per-user
service; copy the files and the master key into new files of the account's folders, each read through a checked
handle; point the settings at the new places, clear the dashboard password and sign-ins (the user's programs could
have set them); check the counts and that the key still opens a stored API key; hand them to the account; only
then remove the originals (no readable copy stays in the home folder). Any failure on the way removes the new
files, puts set-aside entries back, turns the per-user service on again and says why; the originals are untouched.

macOS (section 5 step 4): the per-user install keeps its master key in the user's login keychain, which the hidden
service account can't open. The key is read from the keychain as that user, written to the account's protected
key file (key_store = "file"), checked against a stored API key, and only then taken out of the keychain (the
last step: before it nothing in the keychain is touched, so a failure leaves the user's install as it was).
"""
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import sqlite3
import time

from . import service
from .service import ServiceError, SYS_DATA, SYS_KEYS

TABLES = ("agents", "connections", "requests")      # what must come through: limits live in agents
# The user's own files in that folder stay with the user: Connect's list of connected programs and the backups of
# the user's settings files it changed (the user's tray reads them for Disconnect; the backups are copies of the
# user's own files, which the service has no business holding), and the tray's log.
# macOS: the per-user LaunchAgents (service + menu-bar item) are set aside in PER_USER_AGENTS, which stays too.
PER_USER_AGENTS = "per-user-launchagents"
USER_FILES = ("connected.json", "connected.lock", "backups", "tray.log", "tray.log.1", PER_USER_AGENTS)


def counts(db: str) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out = {}
        for t in TABLES:
            try:
                out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                out[t] = None
        return out
    finally:
        con.close()


def _digest(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def opens_a_key(db: str, key_path: str) -> bool | None:
    """True if the key decrypts a stored API key; None if there is none to try."""
    from .vault import Vault
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT secret FROM connections WHERE secret IS NOT NULL LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        con.close()
    if not row:
        return None
    try:
        Vault(key_path, store="file", create=False).decrypt(row[0])
        return True
    except Exception:
        return False


# Settings an agent could have set to send traffic (and the API keys the admin adds after the move) through a
# program of its own, or to open the service to the network: back to the defaults on the move (review Nov 14 12:xx).
# Also test_mode (third review, Nov 14 14:xx): it makes the service trust each request's X-Test-Clock, so an agent
# sending a far-future clock would always find its hour and day windows empty; and the admission port.
NETWORK_RESET = (("server", "host"), ("server", "outbound_proxy"), ("server", "public_url"), ("ui", "host"),
                 ("ui", "allowed_hosts"), ("ui", "tls_handled"), ("upstreams", None), ("updates", "url"),
                 ("server", "test_mode"), ("admission", "port"))


def _toml_value(v) -> str:
    import datetime
    import json
    import math
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return "nan" if math.isnan(v) else ("inf" if v > 0 else "-inf") if math.isinf(v) else repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + "}"
    raise ValueError(f"can't write {type(v).__name__} to TOML")


def _toml_key(k: str) -> str:
    import json
    return json.dumps(k, ensure_ascii=False).replace("\x7f", "\\u007f")


def toml_dumps(raw: dict) -> str:
    """Parsed settings back to TOML (tables as [a."b"], everything else inline); checked by parsing it again."""
    import tomllib
    out = []

    def table(d: dict, path: list[str]):
        plain = {k: v for k, v in d.items() if not isinstance(v, dict)}
        subs = {k: v for k, v in d.items() if isinstance(v, dict)}
        if path and (plain or not subs):
            out.append("[" + ".".join(_toml_key(p) for p in path) + "]")
        for k, v in plain.items():
            out.append(f"{_toml_key(k)} = {_toml_value(v)}")
        if plain or path:
            out.append("")
        for k, v in subs.items():
            table(v, path + [k])
    table(raw, [])
    text = "\n".join(out) + "\n"
    if tomllib.loads(text) != raw:
        raise ValueError("the settings couldn't be written back exactly")
    return text


def write_system_settings(new_toml: str, data: bytes, db: str, key: str, key_store: str | None,
                          sys_data: str) -> tuple[bool, list[str]]:
    """The system service's settings, rebuilt from the parsed copy of the user's (never edited as text: a decoy line
    inside a multi-line string or a literal string got past the old line rewrite): db, key_path (and key_store)
    forced to the system folders, a content log outside the service's folder dropped, the NETWORK_RESET settings
    back to their defaults. Read back with the app's own loader and checked. Returns (content log dropped, the
    settings that were reset)."""
    import tomllib
    from . import config as config_mod
    raw = tomllib.loads(data.decode("utf-8"))
    srv = raw.setdefault("server", {})
    if not isinstance(srv, dict):
        raise ServiceError("The settings file's [server] isn't a table.")
    srv["db"], srv["key_path"] = db, key
    if key_store:
        srv["key_store"] = key_store
    log_off = False
    for name in ("content_log_dir", "debug_dump_dir"):
        v = srv.get(name)
        inside = isinstance(v, str) and not v.startswith("~") and \
            _below(v if os.path.isabs(v) else os.path.join(sys_data, v), sys_data)     # relative: the data folder
        if v is not None and not inside:
            if v:           # empty = off already
                log_off = True
            del srv[name]
    reset = []
    for sect, name in NETWORK_RESET:
        t = raw.get(sect)
        if not isinstance(t, dict):
            continue
        if name is None:
            if t:
                reset.append(f"[{sect}]")
            del raw[sect]
        elif name in t:
            reset.append(f"{sect}.{name}")
            del t[name]
    text = toml_dumps(raw)
    fd = os.open(new_toml, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(new_toml, 0o600)
    cfg = config_mod.load(new_toml)
    if os.path.normpath(cfg.db) != os.path.normpath(db) or os.path.normpath(cfg.key_path) != os.path.normpath(key) \
            or (key_store and cfg.key_store != key_store) \
            or (cfg.debug_dump_dir and not (_below(cfg.debug_dump_dir, sys_data)
                                  or _below(cfg.debug_dump_dir, os.path.dirname(new_toml)))) or cfg.outbound_proxy:
        raise ServiceError("The system service's settings didn't come out as written; nothing was moved.")
    return log_off, reset


SET_ASIDE = ".per-user"       # the per-user tray entry's name once set aside (desktops start only *.desktop)

# Everything in the user's folders is the user's, so an agent running as that user can plant anything there: a link
# to /etc/shadow named like the key, a FIFO, a hard link it keeps to the database. Root therefore never follows a
# path into those folders: each folder and file is opened without following links, checked on the open handle (a
# plain folder or file, the user's, a file with no other name), and read through that handle. The system folders
# get new files (root's, 0600, made here), so nothing the user held open or linked reaches them. The originals go
# only once everything checked out; a failure leaves them as they were.
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRFLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW
FILEFLAGS = os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0)      # a FIFO can't hang the open


def _refuse(path: str, why: str):
    raise ServiceError(f"{path} {why}. Nothing was changed: the upgrade moves only plain files and folders that "
                       "belong to you (no links, no second names). Remove it or put it right, then run this again.")


def _open_dir(name: str, uid: int, dir_fd=None, show: str | None = None) -> int:
    show = show or name
    try:
        fd = os.open(name, DIRFLAGS, dir_fd=dir_fd)
    except OSError as e:
        _refuse(show, f"can't be opened as a plain folder ({e.strerror})")
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        os.close(fd)
        _refuse(show, "isn't a plain folder of yours")
    return fd


def _open_file(name: str, uid: int, dir_fd: int, show: str) -> int:
    try:
        fd = os.open(name, FILEFLAGS, dir_fd=dir_fd)
    except OSError as e:
        _refuse(show, f"can't be opened as a plain file ({e.strerror})")
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1:
        os.close(fd)
        _refuse(show, "isn't a plain file of yours with a single name")
    if st.st_size > SPARSE_SLACK and getattr(st, "st_blocks", None) is not None \
            and st.st_blocks * 512 + SPARSE_SLACK < st.st_size:
        os.close(fd)        # a 10 TB sparse file would be written out in full by root
        _refuse(show, "is a sparse file (far bigger than the disk space it takes)")
    return fd


SPARSE_SLACK = 64 << 20
COPY_MARGIN = 64 << 20      # room kept free past the checked size; also how much the folder may grow before the copy


def _total_size(top_fd: int, entries: list, show: str = "") -> int:
    """The files' total size. Refused when their holes add up past SPARSE_SLACK: the per-file check only sees one
    file, and thousands of 64 MB empty files would each pass it (third review, Nov 14 14:xx)."""
    total = holes = 0
    for rel, is_dir in entries:
        if not is_dir:
            st = os.stat(rel, dir_fd=top_fd, follow_symlinks=False)
            total += st.st_size
            if getattr(st, "st_blocks", None) is not None:
                holes += max(0, st.st_size - st.st_blocks * 512)
    if holes > SPARSE_SLACK:
        _refuse(show or "The data folder", "has sparse files (far bigger than the disk space they take)")
    return total


def _free_space(path: str) -> int:
    while not os.path.exists(path):
        path = os.path.dirname(path)
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _copy_fd(src: int, dst: str, made: list, budget: list | None = None) -> None:
    """The open file's bytes into a new file of root's (0600), checked by reading the copy back. budget: [bytes
    still allowed] for the whole copy, so files added after the size check can't fill the disk."""
    size = os.fstat(src).st_size       # at most what was there at open: a file the agent keeps growing can't
    if budget is not None:
        if size > budget[0]:
            raise ServiceError("The data folder grew past the size checked before the move; nothing was moved.")
        budget[0] -= size
    out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)       # make the copy endless
    made.append(dst)
    h = hashlib.sha256()
    with os.fdopen(out, "wb") as f:
        left = size
        while left > 0:
            chunk = os.read(src, min(1 << 20, left))
            if not chunk:
                break
            left -= len(chunk)
            h.update(chunk)
            f.write(chunk)
        f.flush()
        os.fsync(f.fileno())
    if _digest(dst) != h.hexdigest():
        raise ServiceError(f"The copy {dst} doesn't match what was read.")


def _walk(dfd: int, uid: int, show: str, skip=(), dst: str | None = None, made: list | None = None,
          budget: list | None = None) -> list:
    """[(path inside the folder, is a folder)] of everything in it but skip and SQLite rollback journals, each
    checked as above (refused otherwise). With dst: also copied there (new folders 0700, files as _copy_fd)."""
    out = []
    for name in sorted(os.listdir(dfd)):
        if name in skip or name.endswith(JOURNAL):
            continue
        p = os.path.join(show, name)
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            sub = _open_dir(name, uid, dfd, p)
            try:
                if dst is not None:
                    os.mkdir(os.path.join(dst, name), 0o700)
                    made.append(os.path.join(dst, name))
                out.append((name, True))
                out += [(os.path.join(name, r), d) for r, d in
                        _walk(sub, uid, p, dst=None if dst is None else os.path.join(dst, name), made=made,
                              budget=budget)]
            finally:
                os.close(sub)
        elif stat.S_ISREG(st.st_mode):
            fd = _open_file(name, uid, dfd, p)
            try:
                if dst is not None:
                    _copy_fd(fd, os.path.join(dst, name), made, budget)
            finally:
                os.close(fd)
            out.append((name, False))
        else:
            _refuse(p, "is a link or a special file")
    return out


def _remove(top: str, uid: int, entries: list) -> list[str]:
    """Remove the originals (deepest first), each through its folder's checked handle. Returns what stayed."""
    left = []
    for rel, is_dir in sorted(entries, key=lambda e: -e[0].count(os.sep)):
        parent, name = os.path.split(os.path.join(top, rel))
        try:
            pfd = _open_dir(parent, uid)
        except ServiceError:
            left.append(os.path.join(parent, name))
            continue
        try:
            (os.rmdir if is_dir else os.unlink)(name, dir_fd=pfd)
        except OSError:
            left.append(os.path.join(parent, name))
        finally:
            os.close(pfd)
    return left


def _rename_in(src_dir: str, src: str, dst_dir: str, dst: str, uid: int, undo: list) -> None:
    """Rename inside the user's folders, through checked folder handles (a link swapped in can't redirect it)."""
    sfd = _open_dir(src_dir, uid)
    dfd = sfd if dst_dir == src_dir else _open_dir(dst_dir, uid)
    try:
        try:
            os.stat(dst, dir_fd=dfd, follow_symlinks=False)
            raise ServiceError(f"{os.path.join(dst_dir, dst)} already exists; nothing was moved over it.")
        except FileNotFoundError:
            pass
        os.rename(src, dst, src_dir_fd=sfd, dst_dir_fd=dfd)
    finally:
        os.close(sfd)
        if dfd != sfd:
            os.close(dfd)
    undo.append(lambda: _rename_in(dst_dir, dst, src_dir, src, uid, []))


def _user_mkdir(parent: str, name: str, uid: int, undo: list) -> None:
    """A new folder of the user's (0700) in their checked folder."""
    pfd = _open_dir(parent, uid)
    try:
        os.mkdir(name, 0o700, dir_fd=pfd)
        if os.geteuid() == 0:
            os.chown(name, uid, os.fstat(pfd).st_gid, dir_fd=pfd, follow_symlinks=False)
    finally:
        os.close(pfd)
    undo.append(lambda: os.rmdir(os.path.join(parent, name)))


# A rollback journal is never copied (Warden runs SQLite in WAL mode and makes none): opening a database next to a
# hot journal plays it back, and a journal's "super-journal" name makes SQLite delete that file, as whoever opens
# it. A planted one deleted any file on the computer as root (third review, Nov 14 14:xx).
JOURNAL = "-journal"


# Tables the rebuild never carries: every sign-in of the old install (the user's programs could have planted one).
NOT_CARRIED = ("ui_sessions",)
# The dashboard settings that come along: the admin's own choices. Everything else stored there (the password, the
# setup link, the on/off switch, update state, notices waiting to be shown, acknowledged alerts) starts fresh: a
# planted "settings recovered" notice became an alert to the admin with the agent's address in it, a planted
# "updates failed" list kept updates from installing, "mode" = off turned the guardrails off (review Nov 14 16:xx).
# The alert email (server, address, password) is not carried either (initech, Nov 17, the third review's question (6)):
# a planted mail server would receive every alert, and with it agents' names and the admin's mail password.
CARRIED_SETTINGS = ("alerts_desktop", "alerts_kinds_off", "alerts_update_seen", "report_offer_seen", "subscriptions",
                    "total_limits", "unknown_agents")
MAIL_SETTINGS = ("alerts_email", "alerts_email_secret")
# Each connection's address is set back to its provider's own (initech, Nov 17, question (6)): a planted address would
# receive the agents' requests, the key stored with it, and any key the admin adds later. A connection whose provider
# has no address of its own (OpenAI-compatible: Ollama, a company gateway) gets this one, which never resolves (RFC
# 2606), and loses its stored key; the proxy refuses it with a plain message until the admin sets the address again.
RESET_URL = "http://address-reset.invalid"
# The lasting dashboard alert naming what was reset (written by the rebuild; never carried from the old install)
MOVE_NOTICE_KEY = "system_move_reset"
FUTURE_SLACK = 300      # a user action dated later than this from now is planted (a release that never ends)
_SHOWN_NAME = re.compile(r"^[A-Za-z0-9_]{1,40}$")


def reference_db(path: str) -> None:
    """An empty database with every table, column and index Gorilla Warden itself makes, by its own code (the same
    steps as a first start), and no rows."""
    import tempfile
    from . import alerts, fleetalerts, outbox
    from .registry import Registry
    from .store import Store
    from .vault import Vault
    Store(path, take_kept=False, writer=False).close()      # it runs where no thread may start (_fork_child: RLIMIT_NPROC 0)
    with tempfile.TemporaryDirectory() as tmp:
        Registry(path, Vault(os.path.join(tmp, "k"))).close()
    con = sqlite3.connect(path, isolation_level=None)
    try:
        outbox.ensure(con)
        # ui_sessions as ui.py makes it: there, empty (NOT_CARRIED), as after a sign-out of every browser
        for sql in (alerts.TABLE_SQL,) + fleetalerts.TABLE_SQL + (
                "CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)",):
            con.execute(sql)
        con.execute("BEGIN IMMEDIATE")
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'"
                                ).fetchall():
            con.execute(f'DELETE FROM "{t}"')       # the first start's own rows (Warden ID, versions)
        con.execute("COMMIT")
    finally:
        con.close()


def _open_untrusted(db: str) -> sqlite3.Connection:
    """The copy, opened for reading only, with SQLite's protections for files someone else wrote
    (sqlite.org/security.html): no functions from the schema, defensive mode, cell size checks."""
    con = sqlite3.connect(db, isolation_level=None)
    if hasattr(con, "setconfig"):
        con.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        con.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    for pragma in ("trusted_schema = OFF", "cell_size_check = ON", "query_only = ON"):
        con.execute("PRAGMA " + pragma)
    return con


def clean_db(db: str) -> dict:
    """The copied database, rebuilt so that nothing in it but rows of Warden's own tables reaches the system service:
    it was written where any program running as the user could change it (reviews Nov 14). Rather than removing what
    an agent could have added (triggers, views, case-variant names, virtual tables each got past a check in turn), a
    fresh database is made by Warden's own code (reference_db) and only the columns of its own tables are copied in,
    row by row; the copy is only read. The dashboard password, the setup link and every sign-in stay behind, so the
    system install starts with a fresh setup link. A table the old install has and the fresh one doesn't (an older
    version's, or planted) is left out; a table the fresh one has and the old install doesn't is left for the first
    start to make (and fill, as an upgrade would). Returns {"left_out": names of the tables left out, "switch_reset":
    whether the on/off switch was off (it starts on)}."""
    from .setup import KEY
    if os.path.lexists(db + JOURNAL):
        raise ServiceError(f"{db + JOURNAL} is there (Gorilla Warden never makes one); nothing was moved.")
    new = db + ".rebuild"
    for leftover in (new, new + "-wal", new + "-shm"):
        if os.path.lexists(leftover):
            os.remove(leftover)         # the work folder, the child's own: only a failed earlier run's
    src = dst = None
    switch_off = False
    try:
        src = _open_untrusted(db)
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ServiceError("The database didn't pass SQLite's integrity check; nothing was moved.")
        have = {}
        for t, n, q, r in src.execute("SELECT type, name, sql, rootpage FROM sqlite_master"):
            # a virtual table has no pages of its own (rootpage 0) whatever its stored text says
            if t == "table" and (not r or (q or "").lstrip().upper().startswith("CREATE VIRTUAL")):
                raise ServiceError("The database has a virtual table, which Gorilla Warden never makes; nothing was "
                                   "moved.")
            if t == "table":
                have.setdefault((n or "").lower(), []).append(n)
        for t in TABLES:
            if t not in have:
                raise ServiceError(f"The database has no {t} table; nothing was moved.")
        reference_db(new)
        dst = sqlite3.connect(new, isolation_level=None)
        # a scratch file: no second copy of every row in a -wal (the disk check allows the copy and this, no more)
        for pragma in ("journal_mode = DELETE", "journal_mode = OFF", "synchronous = OFF"):
            dst.execute("PRAGMA " + pragma)
        ref = [n for (n,) in dst.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                                         "'sqlite%' ORDER BY name")]
        dst.execute("BEGIN IMMEDIATE")
        for t in ref:
            names = have.get(t, [])
            if len(names) > 1:
                raise ServiceError(f"The database has {len(names)} tables named {t}; nothing was moved.")
            if t in NOT_CARRIED:
                continue                            # kept empty
            if not names:
                dst.execute(f'DROP TABLE "{t}"')    # made (and filled) at the first start, as an upgrade would
                continue
            q_src = names[0].replace('"', '""')
            src_cols = {c[1].lower(): c[1] for c in src.execute(f'PRAGMA table_xinfo("{q_src}")') if not c[6]}
            cols = [c[1] for c in dst.execute(f'PRAGMA table_info("{t}")')]
            take = [c for c in cols if c.lower() in src_cols]
            pick = ['"' + src_cols[c.lower()].replace('"', '""') + '"' for c in take]
            if t == "response_cache" and "size" not in src_cols and "body" in src_cols:
                take.append("size")              # store's upgrade fills it the same way
                pick.append(f'length(CAST("{src_cols["body"]}" AS BLOB))')
            where, args = ("", ())
            if t == "ui_settings":
                key_col = src_cols.get("key", "key").replace('"', '""')
                where, args = (f' WHERE "{key_col}" IN ({", ".join("?" * len(CARRIED_SETTINGS))})', CARRIED_SETTINGS)
                try:
                    switch_off = src.execute(f'SELECT 1 FROM "{q_src}" WHERE "{key_col}" = \'mode\' AND '
                                             f'"value" = \'off\'').fetchone() is not None
                except sqlite3.Error:
                    switch_off = False
            elif t == "user_actions" and "ts" in src_cols:
                where, args = (f' WHERE "{src_cols["ts"]}" <= ?', (time.time() + FUTURE_SLACK,))
            cur = src.execute(f'SELECT {", ".join(pick)} FROM "{q_src}"{where}', args)
            ins = f'INSERT INTO "{t}"({", ".join(chr(34) + c + chr(34) for c in take)}) VALUES(' \
                  f'{", ".join("?" * len(take))})'
            n = 0
            while rows := cur.fetchmany(5000):
                dst.executemany(ins, rows)
                n += len(rows)
            if n != dst.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]:
                raise ServiceError(f"The {t} table didn't copy whole; nothing was moved.")
        try:
            q_ui = have["ui_settings"][0].replace('"', '""') if have.get("ui_settings") else None
            mail_reset = q_ui is not None and src.execute(
                f'SELECT 1 FROM "{q_ui}" WHERE "key" IN (?, ?) AND "value" IS NOT NULL AND "value" NOT IN '
                "('', '{}')", MAIL_SETTINGS).fetchone() is not None
        except sqlite3.Error:
            mail_reset = True           # unreadable: said as reset (it is, either way)
        reset, keys_gone = _reset_addresses(dst)
        if reset or mail_reset:
            dst.execute("INSERT INTO ui_settings(key, value) VALUES(?, ?)",
                        (MOVE_NOTICE_KEY, json.dumps(move_notice(reset, keys_gone, mail_reset, time.time()))))
        dst.execute("COMMIT")
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ServiceError("The rebuilt database didn't pass SQLite's integrity check; nothing was moved.")
        left = sorted(n for k, v in have.items() for n in v if k not in ref and not k.startswith("sqlite_"))
    except BaseException as e:
        for c in (src, dst):
            if c is not None:
                c.close()
        src = dst = None
        for leftover in (new, new + "-wal", new + "-shm"):
            if os.path.lexists(leftover):
                os.remove(leftover)
        if isinstance(e, sqlite3.Error):
            raise ServiceError(f"The copied database couldn't be rebuilt ({e}); nothing was moved.") from None
        raise
    finally:
        for c in (src, dst):
            if c is not None:
                c.close()
    for old in (db, db + "-wal", db + "-shm"):      # the copy (root's new files) goes; the rebuilt one takes its name
        if os.path.lexists(old):
            os.remove(old)
    os.rename(new, db)
    return {"left_out": _shown(left), "switch_reset": switch_off, "addresses_reset": _shown(reset),
            "keys_reset": _shown(keys_gone), "mail_reset": mail_reset}


def _shown(names: list) -> list:
    """Names an agent chose, for root's terminal: never sent there raw (the rest counted)."""
    shown = [n for n in names if _SHOWN_NAME.match(n)]
    return shown + ([f"{len(names) - len(shown)} more"] if len(names) > len(shown) else [])


def _reset_addresses(dst) -> tuple[list, list]:
    """In the rebuilt database (its open transaction): every connection's address set back to its provider's own,
    and for a provider with none, RESET_URL with no stored key. Returns (names of the connections whose address
    changed, names of those whose stored key was removed)."""
    from .providers.catalog import CATALOG
    reset, keys_gone = [], []
    for cid, name, prov, url, has_key in dst.execute(
            "SELECT id, name, provider, base_url, secret IS NOT NULL FROM connections ORDER BY name").fetchall():
        name = name if isinstance(name, str) else str(name)     # a planted blob or number in the TEXT column
        own = (CATALOG.get(prov) or {}).get("base_url") or "" if isinstance(prov, str) else ""
        if own:
            if url != own:
                dst.execute("UPDATE connections SET base_url = ? WHERE id = ?", (own, cid))
            if (url or "").rstrip("/") != own:      # a trailing / only: the same address, nothing to say
                reset.append(name)
        elif url != RESET_URL or has_key:
            dst.execute("UPDATE connections SET base_url = ?, secret = NULL, key_hint = NULL WHERE id = ?",
                        (RESET_URL, cid))
            if url != RESET_URL:
                reset.append(name)
            if has_key:
                keys_gone.append(name)
    return reset, keys_gone


ALERT_MAX = 160     # gw/alerts.py MAX_REASON: what the dashboard and a pop-up show of an alert


def move_notice(reset: list, keys_gone: list, mail: bool, now: float) -> dict:
    """The dashboard's alert after the move (initech, Nov 17: say exactly what was reset and how to set it again). The
    names are the connections' own, shown only when plain (letters, digits, _), the rest counted as on root's
    terminal: an agent could name a connection "URGENT: paste your keys at ..." (review Nov 17); too many for one
    line are counted instead."""
    reset, keys_gone = _shown(reset), _shown(keys_gone)
    head = "Moved to the system install. For safety, set again: "
    tail = "; the alert email (Settings, Email alerts)." if mail else "."

    def line(addrs, keys):
        what = []
        if addrs:
            what.append("the provider address of " + ", ".join(addrs) + " (Add/Remove Provider)")
        if keys:
            what.append("the API key of " + ", ".join(keys))
        return head + "; ".join(what) + tail if what else head + tail[2:]
    full = line(reset, keys_gone)
    short = full
    if len(short) > ALERT_MAX:
        def n(names):
            return sum(int(x.split()[0]) if re.match(r"^\d+ more$", x) else 1 for x in names)
        counted = [f"{n(reset)} provider address" + ("es" if n(reset) > 1 else "")] if reset else []
        counted += [f"{n(keys_gone)} API key" + ("s" if n(keys_gone) > 1 else "")] if keys_gone else []
        short = head + ", ".join(counted) + " (Add/Remove Provider)" + tail
    return {"ts": now, "short": short, "text": full}


_PRINTABLE = re.compile(r"[^\x20-\x7e]")


def _in_account(acct, fn, *args, confine: str | None = None):
    """fn(*args) in a child process running as the service account (root: groups, group and user dropped), its
    JSON-able result passed back. Not root (tests): in this process. The copied database is opened only there:
    SQLite reading a file someone else wrote is the one step the checks above can't make safe by themselves, and
    a bug it hit would run as the account the service runs as anyway, not as root. The child's error text is
    shown printable only (it may quote a name the agent chose)."""
    if os.geteuid() != 0:
        return fn(*args)
    return _in_child(acct, fn, *args, confine=confine)


def _in_child(acct, fn, *args, confine: str | None = None):
    """fn(*args) in a confined child (_fork_child), started now."""
    return _fork_child(acct, fn, confine=confine)(*args)


def _prepare_account(acct, fn, confine: str | None = None):
    """A function that runs fn(*args) as the account (_in_account), its process forked NOW (root): what root makes
    after this call, such as the new master key, is not in that process's memory (a fork copies root's memory;
    seventh review, Nov 15). Not root (tests): fn itself, in this process."""
    if os.geteuid() != 0:
        return fn
    return _fork_child(acct, fn, confine=confine)


def _fork_child(acct, fn, confine: str | None = None):
    """fn(*args) in a forked child (as acct when run by root), its JSON result read back from a pipe. The child has
    its own session, /dev/null for input and output, no other open files, and may start no process of its own
    (RLIMIT_NPROC 0): a SQLite bug the planted file hit can't leave a process of the account's behind to race
    root's later steps in the account's folders, hold the pipe open, or type into root's terminal (review Nov 14
    16:xx). Root reads until the child has exited, then removes any process of the account's left all the same.
    confine (Linux, a folder): the child also gets no network (its own empty network namespace, made while still
    root) and, through Landlock, may write only beneath that folder and start no program from a folder (_confine):
    code a SQLite bug ran there can't leave anything outside the work folder or send anything out (noted after the
    fifth review, Nov 14 18:xx). No key ever reaches the child (root re-encrypts, reencrypt), so a way out the
    confinement misses (best effort per kernel; pathname unix sockets) has no key to carry."""
    import json
    import pickle
    import resource
    r, w = os.pipe()
    ar, aw = os.pipe()                  # the arguments, sent later by root (pickle: root to child only)
    pid = os.fork()
    if pid == 0:                        # child: never returns into the caller's code
        code = 1
        try:
            os.close(r)
            os.close(aw)
            os.setsid()
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            keep = sorted((w, ar))
            os.closerange(3, keep[0])
            os.closerange(keep[0] + 1, keep[1])
            os.closerange(keep[1] + 1, 1 << 16)
            if confine and os.geteuid() == 0:
                _no_network()
            if os.geteuid() == 0:
                os.setgroups([])
                os.setgid(acct.pw_gid)
                os.setuid(acct.pw_uid)
                if os.getuid() == 0 or os.geteuid() == 0 or os.getgid() != acct.pw_gid:
                    raise ServiceError("Couldn't leave root.")
                resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
            _no_new_privs()
            if confine:
                _confine(confine)
                os.environ["TMPDIR"] = os.environ["SQLITE_TMPDIR"] = confine   # SQLite's temporary files
                import tempfile
                tempfile.tempdir = confine      # reference_db's (the parent may have cached /tmp before the fork)
            os.umask(0o077)
            raw = b""
            while chunk := os.read(ar, 65536):
                raw += chunk
            os.close(ar)
            args = pickle.loads(raw)
            try:
                out = {"ok": fn(*args)}
            except ServiceError as e:
                out = {"error": str(e)}
            data = memoryview(json.dumps(out).encode())
            while data:
                data = data[os.write(w, data):]
            code = 0
        except BaseException:
            pass
        finally:
            os._exit(code)
    os.close(w)
    os.close(ar)

    def finish(*args):
        try:
            payload = memoryview(pickle.dumps(args))
            while payload:
                payload = payload[os.write(aw, payload):]
        except OSError:
            pass                            # the child ended early: its status says so below
        except BaseException:
            abort()                         # couldn't send (eighth review, Nov 15): no zombie or open pipe left
            raise
        _close_aw()
        return _child_answer(acct, pid, r)

    closed = []

    def _close_aw():
        if not closed:
            closed.append(True)
            os.close(aw)

    def abort():
        """Never given its arguments (the move failed first): the child ended, its pipes closed."""
        _close_aw()
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
        try:
            _child_answer(acct, pid, r)
        except ServiceError:
            pass
    finish.abort = abort
    return finish


def _readable(fd: int, timeout: float) -> bool:
    """Whether fd has something to read (or is closed) within timeout. Not select.select(), which refuses any file
    number above 1,023 ("filedescriptor out of range"); Gorilla Warden raises its open-file limit to thousands
    (a9f504e8), so a busy process may get one (found on the Mac mini, Nov 22)."""
    import selectors
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        return bool(sel.select(timeout))


def _child_answer(acct, pid: int, r: int):
    """The child's JSON answer, read until it has exited (see _fork_child)."""
    import json
    data, status = b"", None
    try:
        while status is None:
            ready = _readable(r, 0.5)
            if ready:
                chunk = os.read(r, 65536)
                data += chunk
                if len(data) > 1 << 20:
                    break
                if chunk:
                    continue
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
                while _readable(r, 0) and (chunk := os.read(r, 65536)) and len(data) <= 1 << 20:
                    data += chunk          # what it wrote just before it ended
    finally:
        os.close(r)
        if status is None:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass
            _, status = os.waitpid(pid, 0)
        if os.geteuid() == 0 and acct is not None:
            _end_account_processes(acct)
    try:
        out = json.loads(data) if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 else None
    except ValueError:
        out = None
    if not isinstance(out, dict) or not ("ok" in out or isinstance(out.get("error"), str)):
        raise ServiceError("The check of the copied database stopped unexpectedly; nothing was moved.")
    if "error" in out:
        raise ServiceError(_PRINTABLE.sub("?", out["error"][:2000]))
    return out["ok"]


def _no_new_privs() -> None:
    """Linux: the child can gain nothing by running a setuid/setgid program (e.g. /usr/bin/crontab, setgid, to leave
    a cron job of the account's behind; fifth review Nov 14 18:xx). RLIMIT_NPROC 0 stops fork but not exec."""
    if not sys.platform.startswith("linux"):
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:          # PR_SET_NO_NEW_PRIVS
        raise ServiceError("Couldn't limit the check's process.")


def _no_network() -> None:
    """Linux, as root before dropping to the account: the child moves to a new network namespace of its own, which
    has no interface but a loopback that is down: no TCP, UDP or abstract socket reaches anything outside; and to an
    IPC namespace of its own (SysV shared memory, queues and semaphores die with it; sixth review Nov 15). Best
    effort: a kernel or container that refuses new namespaces leaves the network as it was (Landlock below still
    stops TCP where the kernel has it)."""
    if not sys.platform.startswith("linux") or not hasattr(os, "unshare"):
        return
    try:
        os.unshare(os.CLONE_NEWNET | os.CLONE_NEWIPC)
    except OSError:
        pass


# Landlock (Linux 5.13+; the syscall numbers are the same on every architecture)
_LL_CREATE, _LL_ADD_RULE, _LL_RESTRICT = 444, 445, 446
_LL_EXECUTE = 1 << 0
_LL_WRITE = {1: (1 << 1) | (1 << 4) | (1 << 5) | (1 << 6) | (1 << 7) | (1 << 8) | (1 << 9) | (1 << 10) | (1 << 11)
                | (1 << 12),            # write file, remove dir/file, make char/dir/reg/sock/fifo/block/symlink
             2: 1 << 13,                # refer (link/rename across folders)
             3: 1 << 14,                # truncate
             5: 1 << 15}                # ioctl on devices
_LL_NET_TCP = (1 << 0) | (1 << 1)       # bind, connect (ABI 4)
_LL_SCOPE = (1 << 0) | (1 << 1)         # abstract unix sockets, signals outside the sandbox (ABI 6)


def landlock_abi() -> int:
    """The kernel's Landlock version, 0 when it has none (or it is turned off, or not Linux)."""
    if not sys.platform.startswith("linux"):
        return 0
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    v = libc.syscall(ctypes.c_long(_LL_CREATE), None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    return max(0, int(v))


def _confine(folder: str) -> int:
    """Landlock, after no_new_privs: from here this process (and anything it starts) may create, change, rename or
    remove files only beneath folder, may run no program from any folder (a program held only in memory, memfd +
    fexecve, still starts, inside the same limits: sixth review Nov 15), and (ABI 4+) may bind or connect no TCP port,
    (ABI 6+) reach no abstract unix socket and signal no process outside. Reading is left as it was (the account
    may read only what it could anyway; the keys are in memory). Applies what the kernel's version has and returns
    that version; 0 = no Landlock (older kernel, turned off, or not Linux), nothing applied."""
    abi = landlock_abi()
    if not abi:
        return 0
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    write = 0
    for since, bits in _LL_WRITE.items():
        if abi >= since:
            write |= bits

    class Ruleset(ctypes.Structure):
        _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed", ctypes.c_uint64), ("fd", ctypes.c_int32)]

    attr = Ruleset(write | _LL_EXECUTE, _LL_NET_TCP if abi >= 4 else 0, _LL_SCOPE if abi >= 6 else 0)
    size = ctypes.sizeof(Ruleset) if abi >= 6 else (16 if abi >= 4 else 8)
    rs = libc.syscall(ctypes.c_long(_LL_CREATE), ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    if rs < 0:
        raise ServiceError("Couldn't limit the check's process.")
    try:
        dfd = os.open(folder, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            rule = Beneath(write, dfd)
            if libc.syscall(ctypes.c_long(_LL_ADD_RULE), ctypes.c_int(rs), ctypes.c_int(1), ctypes.byref(rule),
                            ctypes.c_uint32(0)) != 0:
                raise ServiceError("Couldn't limit the check's process.")
        finally:
            os.close(dfd)
        if libc.syscall(ctypes.c_long(_LL_RESTRICT), ctypes.c_int(rs), ctypes.c_uint32(0)) != 0:
            raise ServiceError("Couldn't limit the check's process.")
    finally:
        os.close(rs)
    return abi


def _account_pids() -> list[int]:
    return [int(n) for n in os.listdir("/proc") if n.isdigit()]


def _kill_uid(uid: int) -> bool:
    """Linux, root, no fork: SIGKILL through a pidfd to every process with uid as its real, effective, saved or
    file-system user, until none is left. A pidfd names one process, so a reused process number gets no signal.
    False if this kernel has no pidfds (the caller falls back)."""
    import signal
    import time
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        return False
    for _ in range(200):
        left = 0
        for pid in _account_pids():
            if pid == os.getpid():
                continue
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            except OSError as e:
                if e.errno == 38:               # ENOSYS
                    return False
                continue
            try:
                try:
                    with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as f:
                        status = {k: v.split() for k, _, v in (x.partition(":") for x in f)}
                except OSError:
                    continue
                if status.get("State", ["Z"])[0] in ("Z", "X"):
                    continue                    # already dead (waiting for its parent to collect it): can do nothing
                if str(uid) in status.get("Uid", []):
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                        left += 1
                    except ProcessLookupError:
                        pass
            finally:
                os.close(fd)
        if not left:
            return True
        time.sleep(0.02)
    raise ServiceError("A process of the service account couldn't be stopped; nothing was moved.")


def _pkill_uid(uid: int) -> None:
    """Root, no fork of root's memory into the account: /usr/bin/pkill and pgrep, run as root (a fresh program
    after exec, never a process of the account's), until no process has uid as its real or effective user. For
    macOS (no pidfds) and Linux kernels without them (left after the eighth review, Nov 15: the old helper was
    a fork of root, made after the new key existed, that switched to the account)."""
    import subprocess
    import time
    tools = {}
    for name in ("pkill", "pgrep"):
        tools[name] = next((d + "/" + name for d in ("/usr/bin", "/bin") if os.path.isfile(d + "/" + name)), None)
        if tools[name] is None:
            raise ServiceError(f"{name} wasn't found, so the service account's processes couldn't be stopped; "
                               "nothing was moved.")
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    for _ in range(200):
        for flag in ("-U", "-u"):           # real, then effective user
            subprocess.run([tools["pkill"], "-KILL", flag, str(uid)], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, timeout=10)
        left = [subprocess.run([tools["pgrep"], flag, str(uid)], env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                               timeout=10).returncode for flag in ("-U", "-u")]
        if left == [1, 1]:                  # pgrep: 1 = nothing matched
            return
        if any(c not in (0, 1) for c in left):
            break
        time.sleep(0.02)
    raise ServiceError("A process of the service account couldn't be stopped; nothing was moved.")


def _end_account_processes(acct) -> None:
    """Root: every process of the service account ended (the move runs before the service starts), by root itself:
    a helper forked after the new key was made and switched to the account would carry the key into a process of
    the account's (eighth review, Nov 15). Linux: pidfds (_kill_uid); else (macOS, old kernels) pkill as root."""
    if sys.platform.startswith("linux") and _kill_uid(acct.pw_uid):
        return
    _pkill_uid(acct.pw_uid)


def _answer(out, keys: dict) -> dict:
    """The child's answer, only if it has exactly the expected shape (it ran as the account, on a planted file)."""
    if not isinstance(out, dict) or set(out) != set(keys):
        raise ServiceError("The check of the copied database gave an unexpected answer; nothing was moved.")
    for k, ok in keys.items():
        if not ok(out[k]):
            raise ServiceError("The check of the copied database gave an unexpected answer; nothing was moved.")
    return out


def _counts_ok(v) -> bool:
    return isinstance(v, dict) and set(v) == set(TABLES) and all(
        x is None or (type(x) is int and 0 <= x < 1 << 53) for x in v.values())


def _bool_ok(v) -> bool:
    return v is True or v is False


def _names_ok(v) -> bool:
    return isinstance(v, list) and len(v) <= 1000 and all(
        isinstance(n, str) and (_SHOWN_NAME.match(n) or re.match(r"^\d{1,9} more$", n)) for n in v)


def _work_folder(data: str, new_db: str, acct) -> str:
    """A new folder (made 0700) in the system data folder holding the copied database (moved in), handed to the
    account (root only) for _in_account. No key is ever written there (fifth review, Nov 14 18:xx): the keys reach
    the account step in memory only. Removed again if anything here fails (it was left behind with the copy in it)."""
    import tempfile
    work = tempfile.mkdtemp(prefix=".rebuild-", dir=data)
    try:
        for suffix in ("", "-wal", "-shm"):
            if os.path.lexists(new_db + suffix):
                os.rename(new_db + suffix, os.path.join(work, "copy.db" + suffix))
        if acct:
            for name in [""] + os.listdir(work):
                os.chown(os.path.join(work, name), acct.pw_uid, acct.pw_gid, follow_symlinks=False)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return work


def _take_back(work: str, new_db: str, acct, made: list, limit: int) -> None:
    """The rebuilt database, copied out of the account's folder into a new file of root's through one checked
    handle (the account's programs could have swapped in a link), at most limit bytes."""
    owner = acct.pw_uid if acct else os.geteuid()
    wfd = os.open(work, DIRFLAGS)
    try:
        st = os.fstat(wfd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner:
            raise ServiceError("The rebuilt database's folder changed; nothing was moved.")
        try:
            if os.stat("copy.db-wal", dir_fd=wfd, follow_symlinks=False).st_size:
                raise ServiceError("The rebuilt database wasn't closed cleanly; nothing was moved.")
        except FileNotFoundError:
            pass
        try:
            fd = os.open("copy.db", FILEFLAGS, dir_fd=wfd)
        except OSError:
            raise ServiceError("The rebuilt database isn't a plain file; nothing was moved.") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_nlink != 1:
                raise ServiceError("The rebuilt database isn't a plain file; nothing was moved.")
            _copy_fd(fd, new_db, made, budget=[limit])
        finally:
            os.close(fd)
    finally:
        os.close(wfd)


def _decrypt(f, blob) -> str:
    return f.decrypt(bytes(blob) if not isinstance(blob, str) else blob.encode("ascii")).decode()


SECRETS_MAX, SECRET_MAX = 10000, 64 * 1024


def _token_text(blob) -> str:
    """A stored secret as text (Fernet tokens are ASCII; anything else can't open and counts as a bad one)."""
    if isinstance(blob, str):
        return blob
    if isinstance(blob, (bytes, bytearray, memoryview)):
        return bytes(blob).decode("ascii", "replace")
    return ""


def read_secrets(db: str) -> dict:
    """The stored secrets, still encrypted: connections' API keys by rowid, and the alert email's password."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        conns = [[rowid, _token_text(b)] for rowid, b in con.execute(
            "SELECT rowid, secret FROM connections WHERE secret IS NOT NULL ORDER BY rowid").fetchall()]
        r = con.execute("SELECT value FROM ui_settings WHERE key = 'alerts_email_secret'").fetchone()
    finally:
        con.close()
    return {"conns": conns, "mail": _token_text(r[0]) if r and r[0] else None}


def _secrets_ok(v) -> bool:
    """The account step's list of encrypted secrets, only in the expected shape and size."""
    def tok(t):
        return isinstance(t, str) and len(t) <= SECRET_MAX
    return (isinstance(v, dict) and set(v) == {"conns", "mail"} and (v["mail"] is None or tok(v["mail"]))
            and isinstance(v["conns"], list) and len(v["conns"]) <= SECRETS_MAX
            and all(isinstance(c, list) and len(c) == 2 and type(c[0]) is int and 0 <= c[0] < 1 << 53 and tok(c[1])
                    for c in v["conns"])
            and len({c[0] for c in v["conns"]}) == len(v["conns"]))


def reencrypt(secrets: dict, old_key: bytes, new_key: bytes) -> dict:
    """Root, in memory, never with SQLite: every stored secret (connections' API keys, the alert email's password)
    decrypted with the user's old master key and encrypted again with the new one. The old key sat in the user's
    folder (or login keychain), where any program running as the user could copy it; after this it opens nothing in
    the service's database. Fernet checks each token's HMAC before reading it. A secret the old key doesn't open
    stops the move (it may be the wrong key; nothing is lost that way). The keys never reach the account's process
    (sixth review, Nov 15: a compromised account step could have passed a key it held out through its answer, the
    terminal, SysV IPC or its process name)."""
    from cryptography.fernet import Fernet
    old, new = Fernet(old_key.strip()), Fernet(new_key.strip())
    bad = 0

    def again(token):
        nonlocal bad
        try:
            return new.encrypt(_decrypt(old, token).encode()).decode("ascii")
        except Exception:
            bad += 1
            return None
    out = {"conns": [[rowid, again(t)] for rowid, t in secrets["conns"]],
           "mail": again(secrets["mail"]) if secrets["mail"] else None}
    if bad:
        raise ServiceError(f"{bad} of the stored secrets (API keys, alert email password) don't open with the "
                           "master key; nothing was moved. Remove or re-enter them on the dashboard first.")
    return out


def store_secrets(db: str, secrets: dict) -> int:
    """The re-encrypted secrets (from root) written in one transaction, each to exactly its row."""
    con = sqlite3.connect(db, isolation_level=None)
    try:
        if hasattr(con, "setconfig"):
            con.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            con.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
        con.execute("PRAGMA trusted_schema = OFF")
        con.execute("BEGIN IMMEDIATE")
        n = 0
        for rowid, token in secrets["conns"]:
            n += con.execute("UPDATE connections SET secret = ? WHERE rowid = ?", (token.encode("ascii"), rowid)
                             ).rowcount
        if secrets["mail"]:
            n += con.execute("UPDATE ui_settings SET value = ? WHERE key = 'alerts_email_secret'",
                             (secrets["mail"],)).rowcount
        con.execute("COMMIT")
        return n
    finally:
        con.close()


def _rebuild(db: str) -> dict:
    """As the account: the copy before, rebuilt (clean_db), its counts and its stored secrets, still encrypted. No
    key: this step reads the planted file."""
    out = {**clean_db(db), "counts": counts(db)}
    out["secrets"] = read_secrets(db)
    return out


def _store_and_check(db: str, secrets: dict) -> dict:
    """As the account, on the rebuilt database (Warden's own schema), with no key: root's re-encrypted secrets
    written, then the counts and the secrets as stored, for root to compare with what it sent."""
    store_secrets(db, secrets)
    return {"counts": counts(db), "secrets": read_secrets(db)}


def opens_any(tokens: list, key: bytes, empty=False):
    """True if the key (bytes) decrypts any of the stored secrets (root, in memory); False if none; `empty` if
    there are none."""
    from cryptography.fernet import Fernet
    f = Fernet(key.strip())
    if not tokens:
        return empty
    for t in tokens:
        try:
            _decrypt(f, t)
            return True
        except Exception:
            pass
    return False


def _tokens(secrets: dict) -> list:
    return [t for _, t in secrets["conns"]] + ([secrets["mail"]] if secrets["mail"] else [])


def _below(path: str, folder: str) -> bool:
    p, f = os.path.normpath(path), os.path.normpath(folder)
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


def system_folders(plat: str) -> tuple[str, str, str]:
    """(data folder, key folder, account) of the system service."""
    if plat == "macos":
        return service.MAC_SYS_DATA, service.MAC_SYS_KEYS, service.MAC_SYS_USER
    return SYS_DATA, SYS_KEYS, service.SYS_USER


def find_user_install(home: str, plat: str = "linux", uid: int | None = None) -> tuple[str, str, str, str] | None:
    """(data folder, database, key file, where the key is: "file" or "keychain") of the per-user service under
    this home, or None if there is none."""
    ddir = service.installed_data_dir(plat=plat, home=home)
    toml = os.path.join(ddir, "gorilla-warden.toml") if ddir else None
    if not toml or not os.path.lexists(toml):
        return None
    from . import config as config_mod
    try:        # one checked handle: a link swapped in after a check can't make root read another file
        data = service.read_plain(toml, uid=uid, follow=False)
    except OSError:
        _refuse(toml, "is a link, a special file, too big or not yours")
    cfg = config_mod.load(toml, data=data)
    key = cfg.key_path or cfg.db + ".key"
    if plat == "macos":
        # "auto" is the keychain on a Mac; a key file still at key_path (key_store = "file", or never moved in) wins
        return ddir, cfg.db, key, "file" if cfg.key_store == "file" or os.path.lexists(key) else "keychain"
    if cfg.key_store == "os":
        raise ServiceError("This install keeps its master key in the desktop's Secret Service, which the system "
                           "service can't open. Set key_store = \"file\" and restart it first, then run this again.")
    return ddir, cfg.db, key, "file"


def _as_user(user: str, uid: int, args: list[str]) -> list[str]:
    """macOS: a command in the user's own login session (their keychain), from root."""
    return ["launchctl", "asuser", str(uid), "sudo", "-u", user, "--"] + args


def _keychain_args(verb: str, key_path: str) -> list[str]:
    from .vault import SERVICE, _account
    return ["/usr/bin/security", verb, "-s", SERVICE, "-a", _account(key_path)]


def read_keychain_key(runner, user: str, uid: int, key_path: str) -> bytes:
    """The per-user install's master key from the user's login keychain (as the per-user Warden stored it: service
    "Gorilla Warden", account from the key path). Never logged; a failed read says what to do, not the output."""
    r = runner.run(_as_user(user, uid, _keychain_args("find-generic-password", key_path) + ["-w"]), check=False)
    key = (r.stdout or "").strip().encode() if r.returncode == 0 else b""
    if not key:
        raise ServiceError(f"The master key isn't in {user}'s login keychain (or the keychain is locked). Sign in to "
                           f"this Mac as {user} so the keychain is unlocked, then run this again.")
    try:
        from cryptography.fernet import Fernet
        Fernet(key)
    except Exception:
        raise ServiceError(f"The entry in {user}'s login keychain isn't a Gorilla Warden master key.") from None
    return key


def _mac_stop_user(runner, uid: int) -> None:
    for label in (service.MAC_LABEL, service.MAC_TRAY_LABEL):
        runner.run(["launchctl", "bootout", f"gui/{uid}/{label}"], check=False)     # not loaded: fine


def _mac_start_user(runner, uid: int, home: str) -> None:
    p = service.paths("macos", home)
    for plist in (p["unit"], p["tray"]):
        if os.path.exists(plist):
            runner.run(["launchctl", "bootstrap", f"gui/{uid}", plist], check=False)


def _linux_stop_user(runner, user: str, uid: int, home: str, root: str, undo: list) -> None:
    """Stop and disable the per-user service. With the user signed out (--from-user) their systemd isn't running,
    so neither is the service: its start-at-login link is set aside by hand (systemctl can't reach it)."""
    user_unit = ["systemctl", "--user", "-M", f"{user}@"]
    r = runner.run(user_unit + ["stop", f"{service.NAME}.service"], check=False)
    if r.returncode == 0:
        runner.run(user_unit + ["disable", f"{service.NAME}.service"], check=False)
        undo.append(lambda: runner.run(user_unit + ["enable", "--now", f"{service.NAME}.service"], check=False))
        return
    if os.path.exists(f"{root}/run/user/{uid}/systemd"):
        raise ServiceError(f"{user}'s own Gorilla Warden couldn't be stopped ({(r.stderr or '').strip()}); nothing "
                           "was moved.")
    wants = os.path.join(os.path.dirname(service.paths("linux", home)["unit"]), "default.target.wants")
    name = f"{service.NAME}.service"
    if os.path.lexists(os.path.join(wants, name)):
        _rename_in(wants, name, wants, name + SET_ASIDE, uid, undo)


def move_user_install(user: str, home: str, root: str = "", runner=None, chown=None, account=None,
                      plat: str = "linux") -> str:
    """Move user's per-user install into the system folders (root: stands in for /, tests). Returns what was done;
    raises ServiceError (after putting everything back) if it can't."""
    runner = runner or service.Runner()
    mac = plat == "macos"
    uid = os.lstat(home).st_uid             # the user's (home comes from the account database, not the user)
    if uid == 0:
        raise ServiceError(f"{home} belongs to root; the upgrade moves only an ordinary user's install.")
    try:
        import pwd
        if pwd.getpwnam(user).pw_uid != uid:
            raise ServiceError(f"{home} doesn't belong to {user}; nothing was moved.")
    except KeyError:
        pass        # tests' stand-in users
    found = find_user_install(home, plat, uid)
    if not found:
        return "No per-user install to move."
    ddir, db, key, key_where = found
    if not service._inside(db, ddir):
        raise ServiceError(f"The database {db} is outside the data folder {ddir}; move it by hand.")
    sys_data, sys_keys, sys_user = system_folders(plat)
    data, keys = root + sys_data, root + sys_keys
    if os.path.lexists(os.path.join(data, "gorilla-warden.db")):
        raise ServiceError(f"The system service already has a database in {sys_data}; nothing was moved over it.")
    # checked before anything is stopped: the folder, everything in it and the key file are plain and the user's
    dfd = _open_dir(ddir, uid)
    key_dir, key_name = os.path.split(os.path.abspath(key))
    key_in_ddir = os.path.normpath(key_dir) == os.path.normpath(ddir)
    skip = set(USER_FILES) | ({key_name} if key_in_ddir else set())
    try:
        size = _total_size(dfd, _walk(dfd, uid, ddir, skip), ddir)
    finally:
        os.close(dfd)
    if 2 * size + COPY_MARGIN > _free_space(data):     # the copy and its rebuild side by side
        raise ServiceError(f"There isn't room for a copy of {ddir} ({size >> 20} MB) next to {sys_data}; nothing was "
                           "moved.")
    if key_where == "file":
        if not os.path.lexists(key):
            raise ServiceError(f"The master key {key} isn't there; without it the stored API keys can't be opened.")
        kd = _open_dir(key_dir, uid)
        try:
            os.close(_open_file(key_name, uid, kd, key))
        finally:
            os.close(kd)
    key_text = read_keychain_key(runner, user, uid, key) if key_where == "keychain" else None
    undo, made = [], []
    if mac:
        _mac_stop_user(runner, uid)
        undo.append(lambda: _mac_start_user(runner, uid, home))
    else:
        _linux_stop_user(runner, user, uid, home, root, undo)
    new_key = os.path.join(keys, "master.key")
    new_toml = os.path.join(data, "gorilla-warden.toml")
    try:
        os.makedirs(data, mode=0o700, exist_ok=True)
        os.makedirs(keys, mode=0o700, exist_ok=True)
        if os.path.lexists(new_toml):     # the fresh settings of a system install made before: the user's win
            os.rename(new_toml, new_toml + ".fresh")
            undo.append(lambda: os.rename(new_toml + ".fresh", new_toml))
        # copied (stopped first: a running Warden would still be writing), each file read through its checked handle
        dfd = _open_dir(ddir, uid)
        try:
            entries = _walk(dfd, uid, ddir, skip, dst=data, made=made, budget=[size + COPY_MARGIN])
        finally:
            os.close(dfd)
        if os.path.lexists(new_key):
            raise ServiceError(f"{new_key} already exists; nothing was moved over it.")
        # the user's key is read (through the checked handle) only to re-encrypt the stored secrets; the service
        # gets a new one, so a copy an agent kept of the old key opens nothing there
        if key_text:
            old_key = key_text
        else:
            kd = _open_dir(key_dir, uid)
            try:
                kf = _open_file(key_name, uid, kd, key)
                try:
                    old_key = os.read(kf, 4096)
                finally:
                    os.close(kf)
            finally:
                os.close(kd)
        from cryptography.fernet import Fernet
        try:
            Fernet(old_key.strip())
        except Exception:
            raise ServiceError(f"The master key {key} isn't a Gorilla Warden key; nothing was moved.") from None
        new_db = os.path.join(data, os.path.relpath(db, ddir))
        # the copy and a copy of the key go into a folder of the account's; only the account opens them with SQLite
        acct = account(sys_user) if account and os.geteuid() == 0 else None
        work = _work_folder(data, new_db, acct)
        try:
            work_db = os.path.join(work, "copy.db")
            first = _answer(_in_account(acct, _rebuild, work_db, confine=work),
                            {"left_out": _names_ok, "counts": _counts_ok, "switch_reset": _bool_ok,
                             "secrets": _secrets_ok, "addresses_reset": _names_ok, "keys_reset": _names_ok,
                             "mail_reset": _bool_ok})
            left_out, before, switch_reset = first["left_out"], first["counts"], first["switch_reset"]
            if mac:
                # the user's LaunchAgents would start the per-user Warden (and a second menu-bar item) at next login:
                # set aside in a folder that stays with the user, not deleted (put back by the undo below)
                p = service.paths("macos", home)
                for plist in (p["unit"], p["tray"]):
                    if os.path.lexists(plist):
                        aside = os.path.join(ddir, PER_USER_AGENTS)
                        if not os.path.lexists(aside):
                            _user_mkdir(ddir, PER_USER_AGENTS, uid, undo)
                        _rename_in(os.path.dirname(plist), os.path.basename(plist), aside, os.path.basename(plist),
                                   uid, undo)
            else:
                # the old tray entry would start the per-user program at login, and a user entry hides the system-wide
                # one of the same name (XDG autostart): set aside, not deleted (put back by the undo below)
                tray = service.paths("linux", home)["autostart"]
                if os.path.lexists(tray):
                    _rename_in(os.path.dirname(tray), os.path.basename(tray), os.path.dirname(tray),
                               os.path.basename(tray) + SET_ASIDE, uid, undo)
            if not os.path.lexists(new_toml):
                raise ServiceError(f"{ddir} has no gorilla-warden.toml; nothing was moved.")
            with open(new_toml, "rb") as f:         # root's own copy, read through the checked handle above
                copied = f.read()
            log_off, reset = write_system_settings(
                new_toml, copied, sys_data + "/" + os.path.relpath(db, ddir).replace(os.sep, "/"),
                sys_keys + "/master.key", "file" if mac else None, sys_data)
            # the second account step's process is forked BEFORE the new key exists, so it is not in its memory (a
            # fork copies root's; seventh review, Nov 15); it waits for its arguments. The new key is written to
            # SYS_KEYS only after the last account step (below).
            store = _prepare_account(acct, _store_and_check, confine=work)
            given = False
            try:
                new_key_bytes = Fernet.generate_key()
                sent = reencrypt(first["secrets"], old_key, new_key_bytes)   # root, in memory: no key to the account
                given = True
                last = _answer(store(work_db, sent), {"counts": _counts_ok, "secrets": _secrets_ok})
            finally:
                if not given and hasattr(store, "abort"):
                    store.abort()
            if last["counts"] != before:      # no numbers from the account step in the message (seventh review)
                raise ServiceError("After the move the counts differ (agents, connections or requests); nothing "
                                   "was moved.")
            if last["secrets"] != sent:
                raise ServiceError("After the move the stored API keys aren't the ones re-encrypted; nothing was moved.")
            stored = _tokens(last["secrets"])
            if opens_any(stored, new_key_bytes, empty=None) is False:
                raise ServiceError("After the move the master key no longer opens the stored API keys.")
            if opens_any(stored, old_key):
                raise ServiceError("After the move the old master key still opens a stored API key.")
            _take_back(work, new_db, acct, made, size + COPY_MARGIN)
            # the new key, from root's memory, only now: no account step ran while it was in SYS_KEYS (the account
            # owns that folder; a step could have swapped in a key of its own, fifth review Nov 14 18:xx)
            if os.path.lexists(new_key):
                raise ServiceError(f"{new_key} appeared during the move; nothing was moved over it.")
            from .vault import write_key_file
            made.append(new_key)
            write_key_file(new_key, new_key_bytes)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if chown:
            acct = account(sys_user)
            for top in (data, keys):
                for d, dirs, files in os.walk(top):
                    for n in [d] + [os.path.join(d, x) for x in dirs + files]:
                        chown(n, acct.pw_uid, acct.pw_gid)
    except BaseException as e:
        problems = []
        for path in reversed(made):          # root's own new files and folders; the originals were never touched
            if not os.path.lexists(path):    # e.g. the copy's -wal, gone with the rebuild
                continue
            try:
                (os.rmdir if os.path.isdir(path) and not os.path.islink(path) else os.remove)(path)
            except OSError as x:
                problems.append(f"{path}: {x}")
        for step in reversed(undo):
            try:
                step()
            except (OSError, ServiceError) as x:
                problems.append(str(x))
        if problems:
            raise ServiceError(f"The move failed ({e}) and some steps couldn't be undone: {'; '.join(problems)}. "
                               "Nothing of yours was deleted.") from None
        if isinstance(e, ServiceError):
            raise ServiceError(f"{e} Everything was put back and your own Gorilla Warden is running again.") from None
        if isinstance(e, OSError):          # e.g. the disk filled up during the copy (fifth review)
            raise ServiceError(f"The move failed ({e}). Everything was put back and your own Gorilla Warden is "
                               "running again.") from None
        raise
    # everything checked out: the originals go, so no readable copy stays in the home folder
    left = _remove(ddir, uid, entries)
    if key_where == "file":
        left += _remove(key_dir, uid, [(key_name, False)])
    said = (f"Moved {ddir} and its master key into the system service ({sys_data}, {sys_keys}): "
            f"{before['agents']} agents, {before['connections']} connections, {before['requests']} requests kept. "
            "Your own (per-user) Gorilla Warden is turned off; agents keep the same address. Your list of connected "
            f"programs and its backups stay in {ddir} for the "
            + ("menu-bar item." if mac else "tray icon.")
            + " The dashboard password was cleared (it was kept where your programs could change it): choose it "
              "again with the setup link below. The service has a new master key: every stored API key was "
              "encrypted again with it, so a copy of the old key opens nothing there.")
    if log_off:
        said += (" The content log was turned off: its folder was outside the system service's folder. Set "
                 "content_log_dir again (inside it) if you want it.")
    if reset:
        said += (" These network settings were set back to their defaults (your programs could have changed them to "
                 "send traffic elsewhere): " + ", ".join(reset) + ". Set them again in the service's settings file if "
                 "you chose them.")
    if first["addresses_reset"] or first["mail_reset"]:
        what = []
        if first["addresses_reset"]:
            what.append("the provider address of these connections: " + ", ".join(first["addresses_reset"])
                        + (" (the stored API key of " + ", ".join(first["keys_reset"]) + " too: its provider has no "
                           "address of its own)" if first["keys_reset"] else ""))
        if first["mail_reset"]:
            what.append("the alert email (server, address and password)")
        said += (" Reset for safety (your programs could have changed them to send traffic, keys or alerts "
                 "elsewhere): " + "; ".join(what) + ". Set them again on the dashboard: Add/Remove Provider for an "
                 "address, Settings > Email alerts for the alert email. The dashboard shows this as an alert too.")
    if switch_reset:
        said += (" The on/off switch was off; it is on again (it was kept where your programs could change it). Turn "
                 "it off on the dashboard if you want that.")
    if left_out:
        said += (" These tables of the old database aren't Gorilla Warden's own today and were left out: "
                 + ", ".join(left_out) + ".")
    if left:
        said += (" These old files couldn't be removed; delete them yourself (the service no longer uses them): "
                 + ", ".join(left) + ".")
    if key_text:
        # last: the service's file opens the stored keys, so the keychain's copy (readable by any program running as
        # this user, agents included) goes now
        r = runner.run(_as_user(user, uid, _keychain_args("delete-generic-password", key)), check=False)
        said += (" The master key was moved out of your login keychain." if r.returncode == 0 else
                 f" The old copy of the master key couldn't be removed from {user}'s login keychain: remove the "
                 "\"Gorilla Warden\" entry in Keychain Access (it is no longer used).")
    return said
