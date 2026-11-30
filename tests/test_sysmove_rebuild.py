# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The move rebuilds the copied database from Warden's own schema (third review's note, Nov 14 16:xx): only rows of
Warden's own tables and columns reach the system service, whatever else a program running as the user put in the
file. Closes the class the three reviews found case by case (triggers, views, case-variant names, virtual tables)."""
import glob
import os
import re
import sqlite3
import tempfile
import types
import unittest

from gw import service, sysmove
from gw.store import Store
from tests import test_sysmove as base


def schema(db: str) -> list:
    con = sqlite3.connect(db)
    try:
        return sorted(con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite%'"))
    finally:
        con.close()


@unittest.skipIf(os.name == "nt", "Linux system service")
class RebuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ref = os.path.join(self.tmp, "ref.db")
        sysmove.reference_db(self.ref)

    def test_reference_has_every_table_the_app_makes(self):
        # a table added to the app later and missed here would be left behind on the move
        here = os.path.dirname(os.path.dirname(os.path.abspath(sysmove.__file__)))
        made = set()
        for path in glob.glob(os.path.join(here, "gw", "**", "*.py"), recursive=True):
            with open(path, encoding="utf-8") as f:
                made |= set(re.findall(r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?(\w+)\s*\(", f.read()))
        have = {n for t, n, _, _ in schema(self.ref) if t == "table"}
        self.assertEqual(made - have, set())
        con = sqlite3.connect(self.ref)
        try:
            for t in have:
                self.assertEqual(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0], 0, t)
        finally:
            con.close()

    def old_db(self, sql):
        db = os.path.join(self.tmp, "old.db")
        con = sqlite3.connect(db, isolation_level=None)
        try:
            for s in sql:
                con.execute(s)
        finally:
            con.close()
        return db

    def test_older_install_gets_its_columns_and_tables_as_an_upgrade_would(self):
        db = self.old_db([
            "CREATE TABLE agents(id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, team TEXT NOT NULL, name TEXT NOT NULL, "
            "connection_id INTEGER, token_hash TEXT, token_hint TEXT, enabled INTEGER NOT NULL DEFAULT 1, "
            "settings TEXT NOT NULL DEFAULT '{}', notes TEXT, created REAL, UNIQUE(tenant, name))",
            "CREATE TABLE connections(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, "
            "provider TEXT NOT NULL, base_url TEXT NOT NULL, secret BLOB, key_hint TEXT, plan TEXT, notes TEXT, "
            "created REAL)",
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, ts REAL, tenant TEXT, team TEXT, agent TEXT, job TEXT, "
            "status INT, input INT, output INT, cost_usd REAL)",
            "CREATE TABLE response_cache(tenant TEXT, key TEXT, body TEXT, baseline_usd REAL, expires REAL, "
            "PRIMARY KEY(tenant, key))",
            "INSERT INTO agents(tenant, team, name) VALUES('initech', 'default', 'coder')",
            "INSERT INTO requests(ts, tenant, agent, job, status, input, output, cost_usd) "
            "VALUES(1, 'initech', 'coder', 'j1', 200, 10, 5, 0.5)",
            "INSERT INTO response_cache VALUES('initech', 'k', 'héllo', 0.1, 9e9)"])
        self.assertEqual(sysmove.clean_db(db), {"left_out": [], "switch_reset": False, "addresses_reset": [],
                                                "keys_reset": [], "mail_reset": False})
        con = sqlite3.connect(db)
        try:
            cols = [c[1] for c in con.execute("PRAGMA table_info(agents)")]
            self.assertIn("color", cols)                     # registry's later columns, empty
            self.assertEqual(con.execute("SELECT name, color FROM agents").fetchall(), [("coder", None)])
            self.assertEqual(con.execute("SELECT size FROM response_cache").fetchone()[0], len("héllo".encode()))
            names = {n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertNotIn("agent_jobs", names)            # left for the first start, which fills it from requests
        finally:
            con.close()
        Store(db).close()
        con = sqlite3.connect(db)
        try:
            self.assertEqual(con.execute("SELECT agent, job, usd FROM agent_jobs").fetchall(), [("coder", "j1", 0.5)])
        finally:
            con.close()


@unittest.skipIf(os.name == "nt", "Linux system service")
class PlantedRebuildTest(base.MoveTest):
    def plant(self, sql):
        con = sqlite3.connect(self.db, isolation_level=None)
        try:
            for s in sql:
                con.execute(s)
        finally:
            con.close()

    def moved_db(self):
        return self.root + service.SYS_DATA + "/gorilla-warden.db"

    def test_only_wardens_own_tables_columns_and_indexes_arrive(self):
        self.plant(["ALTER TABLE agents ADD COLUMN backdoor TEXT",
                    "UPDATE agents SET backdoor = 'x'",
                    "CREATE TABLE stash(v)", "INSERT INTO stash VALUES('agent data')",
                    'CREATE TABLE "evil\x1b[2Jname"(v)',
                    "CREATE INDEX agents_odd ON agents(lower(name)) WHERE name != ''",
                    "CREATE VIEW agents_view AS SELECT * FROM agents",
                    "CREATE TRIGGER keep AFTER UPDATE ON agents BEGIN SELECT 1; END"])
        msg = self.move(base.Rec())
        self.assertIn("1 agents, 1 connections, 3 requests kept", msg)
        self.assertIn("left out: stash, 1 more.", msg)
        self.assertNotIn("\x1b", msg)
        ref = os.path.join(tempfile.mkdtemp(), "ref.db")
        sysmove.reference_db(ref)
        # only a first start's tables, columns and indexes (those the user's install never made are left to the start)
        moved, fresh = schema(self.moved_db()), schema(ref)
        self.assertEqual([x for x in moved if x not in fresh], [])
        self.assertIn(("table", "agents", "agents"), [x[:3] for x in moved])
        con = sqlite3.connect(self.moved_db())
        try:
            self.assertEqual(con.execute("SELECT name FROM agents").fetchall(), [("coder",)])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 3)
        finally:
            con.close()

    def test_planted_settings_and_future_actions_stay_behind(self):
        # review Nov 14 16:xx: each of these reached the system service
        import json
        import time
        self.plant(["INSERT INTO ui_settings VALUES('settings_recovered', '{\"ts\": 1, \"short\": \"finish at "
                    "http://203.0.113.9/setup\"}')",
                    "INSERT INTO ui_settings VALUES('mode', 'off')",
                    "INSERT INTO ui_settings VALUES('updates_failed', '[\"9.9.9\"]')",
                    "INSERT INTO ui_settings VALUES('alerts_kinds_off', '[\"loop\"]')",
                    f"INSERT INTO user_actions(ts, tenant, agent, action) VALUES({time.time() - 60}, 'initech', 'coder', "
                    "'release')",
                    "INSERT INTO user_actions(ts, tenant, agent, action) VALUES(4e9, 'initech', 'coder', 'release')"])
        msg = self.move(base.Rec())
        self.assertIn("on/off switch was off; it is on again", msg)
        con = sqlite3.connect(self.moved_db())
        try:
            self.assertEqual(con.execute("SELECT key, value FROM ui_settings WHERE key != ?",
                                         (sysmove.MOVE_NOTICE_KEY,)).fetchall(),
                             [("alerts_kinds_off", json.dumps(["loop"]))])     # the admin's own choice comes along
            self.assertEqual([r[0] < 4e9 for r in con.execute("SELECT ts FROM user_actions")], [True])
        finally:
            con.close()

    def test_room_for_the_copy_and_its_rebuild(self):
        from unittest import mock
        need = []
        real = sysmove._free_space

        def free(path):
            need.append(path)
            return 2 * os.path.getsize(self.db) + sysmove.COPY_MARGIN - 1
        with mock.patch.object(sysmove, "_free_space", free), self.assertRaises(service.ServiceError) as e:
            self.move(base.Rec())
        self.assertIn("isn't room", str(e.exception))
        self.assertTrue(need and real)

    def test_the_copy_is_only_read(self):
        con = sysmove._open_untrusted(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM agents")
        finally:
            con.close()

    def test_a_failed_rebuild_leaves_nothing_in_the_system_folder(self):
        for planted in (["DROP TABLE connections"],                                  # before the rebuild starts
                        ["DROP TABLE ui_settings", "CREATE TABLE ui_settings(v)"]):  # halfway through it
            with self.subTest(planted=planted):
                self.plant(planted)
                with self.assertRaises(service.ServiceError):
                    self.move(base.Rec())
                self.assertEqual(os.listdir(self.root + service.SYS_DATA), [])
                self.assertTrue(os.path.exists(self.db))
                self.setUp()


def _fails(msg):
    raise service.ServiceError(msg)


def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def _isolation(fd):
    try:
        os.fstat(fd)
        inherited = True
    except OSError:
        inherited = False
    return {"sid": os.getsid(0), "pid": os.getpid(), "inherited": inherited, "tty": os.isatty(0)}


def _leaves_one_behind():
    # with no RLIMIT_NPROC (not root here) the grandchild starts; it inherits the answer pipe and sleeps 30 s
    if os.fork() == 0:
        import time
        time.sleep(30)
        os._exit(0)
    return "done"


def _dies():
    os._exit(3)


@unittest.skipIf(os.name == "nt", "Linux/macOS system service")
class AccountStepTest(unittest.TestCase):
    """The copied database is opened only in a child process as the service account (root drops to it)."""
    me = types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()) if os.name != "nt" else None

    def test_the_childs_answer_comes_back(self):
        self.assertEqual(sysmove._in_child(self.me, lambda a, b: {"sum": a + b, "pid": os.getpid()}, 2, 3)["sum"], 5)
        self.assertNotEqual(sysmove._in_child(self.me, os.getpid), os.getpid())

    def test_its_refusal_comes_back_printable(self):
        with self.assertRaises(service.ServiceError) as e:
            sysmove._in_child(self.me, _fails, "bad table \x1b[2Jname\nnext")
        self.assertEqual(str(e.exception), "bad table ?[2Jname?next")

    def test_the_answer_comes_back_with_more_than_1024_files_open(self):
        """Gorilla Warden raises its open-file limit (a9f504e8), so the pipe may get a number above 1,023, which
        select.select() refuses ("filedescriptor out of range"; the Mac mini's unit run, Nov 22)."""
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 1200
        if soft < want:
            if hard != resource.RLIM_INFINITY and hard < want:
                self.skipTest("the hard open-file limit is below 1,200 here")
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        held = []
        try:
            while True:                   # use up the low numbers, so the child's pipe gets a high one
                fd = os.open(os.devnull, os.O_RDONLY)
                held.append(fd)
                if fd >= 1030:
                    break
            self.assertEqual(sysmove._in_child(self.me, lambda a, b: {"sum": a + b}, 2, 3)["sum"], 5)
        finally:
            for fd in held:
                os.close(fd)

    def test_a_child_that_dies_is_a_refusal(self):
        with self.assertRaises(service.ServiceError) as e:
            sysmove._in_child(self.me, _dies)
        self.assertIn("stopped unexpectedly", str(e.exception))

    def test_an_odd_answer_is_refused(self):
        shape = {"left_out": sysmove._names_ok, "counts": sysmove._counts_ok}
        good = {"agents": 1, "connections": 1, "requests": 3}
        self.assertEqual(sysmove._answer({"left_out": ["stash", "2 more"], "counts": good}, shape)["counts"], good)
        for bad in ({"left_out": ["\x1b[2J"], "counts": good}, {"left_out": [5], "counts": good},
                    {"left_out": [], "counts": {**good, "requests": "3"}}, {"left_out": [], "counts": {**good,
                    "agents": True}}, {"left_out": [], "counts": good, "extra": 1}, ["left_out"], None):
            with self.subTest(bad=bad), self.assertRaises(service.ServiceError):
                sysmove._answer(bad, shape)

    def test_the_child_has_no_terminal_and_no_other_files(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        out = sysmove._in_child(self.me, _isolation, w)
        self.assertEqual(out["sid"], out["pid"])           # its own session: no controlling terminal of root's
        self.assertFalse(out["inherited"])                 # the caller's other files are closed
        self.assertFalse(out["tty"])

    def test_a_leftover_grandchild_cant_hold_the_answer(self):
        import time
        t = time.monotonic()
        self.assertEqual(sysmove._in_child(self.me, _leaves_one_behind), "done")
        self.assertLess(time.monotonic() - t, 10)

    def work(self):
        data = tempfile.mkdtemp()
        db, key = os.path.join(data, "gorilla-warden.db"), os.path.join(data, "master.key")
        for p, b in ((db, b"rebuilt"), (db + "-wal", b""), (key, b"k")):
            with open(p, "wb") as f:
                f.write(b)
        work = sysmove._work_folder(data, db, None)
        self.assertFalse(os.path.exists(db))
        with open(os.path.join(work, "copy.db"), "wb") as f:
            f.write(b"rebuilt by the account")
        return work, db

    def test_take_back_copies_the_rebuilt_file(self):
        work, db = self.work()
        made = []
        sysmove._take_back(work, db, None, made, 1 << 20)
        with open(db, "rb") as f:
            self.assertEqual(f.read(), b"rebuilt by the account")
        self.assertEqual(made, [db])

    def test_take_back_refuses_what_the_account_could_swap_in(self):
        secret = os.path.join(tempfile.mkdtemp(), "root-only")
        with open(secret, "wb") as f:
            f.write(b"secret")
        for name, swap in (("link", lambda p: (os.remove(p), os.symlink(secret, p))),
                           ("second name", lambda p: (os.remove(p), os.link(secret, p))),
                           ("unclosed", lambda p: _write(p + "-wal", b"x")),
                           ("too big", lambda p: None)):
            with self.subTest(name):
                work, db = self.work()
                swap(os.path.join(work, "copy.db"))
                with self.assertRaises(service.ServiceError):
                    sysmove._take_back(work, db, None, [], 5 if name == "too big" else 1 << 20)


if __name__ == "__main__":
    unittest.main()
