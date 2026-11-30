# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Warden's database can't be written (a full disk, a read-only file, another program holding a lock, a log file
on a full disk): agents still get their answers, the usage of those requests still counts (limits see it, and it
is written once the database can be), and the dashboard says what's wrong.

Before: every request that recorded a prefix sighting or cached an answer got a 500 (after a 10 s stall of the
whole proxy when the database was locked); the request log dropped its rows after ~60 s, so block-mode limits
stopped seeing that spend; a print to a full log disk killed the log writer for good (nothing logged again, flush
hung); and the dashboard showed nothing."""
import asyncio
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, store as store_mod
from gw.proxy import ENGINE, STORE, make_app as proxy_app
from tests.waits import async_until

KEY = "fake-storage-failure-key"
WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "COMMIT")


class Failing:
    """A connection whose writes fail with `error` while it is set (a full disk, a read-only file)."""
    error = None

    def __init__(self, c):
        self._c = c

    def _check(self, sql):
        if Failing.error and sql.lstrip().split()[0].upper() in WRITES:
            raise sqlite3.OperationalError(Failing.error)

    def execute(self, sql, *a):
        self._check(sql)
        return self._c.execute(sql, *a)

    def executemany(self, sql, *a):
        self._check(sql)
        return self._c.executemany(sql, *a)

    def __getattr__(self, name):
        return getattr(self._c, name)


def failing_connections(test):
    Failing.error = None
    real = store_mod._connect
    p = mock.patch.object(store_mod, "_connect", lambda path, schema=False: Failing(real(path, schema)))
    p.start()
    test.addCleanup(p.stop)
    test.addCleanup(setattr, Failing, "error", None)


def flushed(st, timeout=15.0) -> bool:
    t = threading.Thread(target=st.flush, daemon=True)
    t.start()
    t.join(timeout)
    return not t.is_alive()


class ProxyStorageBase(unittest.IsolatedAsyncioTestCase):
    async def start(self, **kw):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "t.db")
        opts = dict(exact_cache=True, exact_cache_ttl_s=60, cache_markers=True)
        opts.update(kw)
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": up, "anthropic": up}, **opts)
        cfg.agents = {"initech/a": config.AgentCfg(exact_cache="always"),
                      "initech/b": config.AgentCfg(on_limit="block", max_tokens_per_hour=1000)}
        self.app = proxy_app(cfg)
        self.st = self.app[STORE]
        self.st.RETRY_MAX_S = 0.2
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.fake.close)
        self.addAsyncCleanup(self.client.close)

    async def ask(self, agent="a", i=0, stream=False):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 50, "stream": stream,
                "system": "You are a helpful assistant. " * 200,
                "messages": [{"role": "user", "content": f"question {i} " + "x" * 2000}]}
        r = await self.client.post(f"/t/initech/team/{agent}/v1/messages", json=body, headers={"x-api-key": KEY})
        return r.status, await r.read()

    def rows(self, sql):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            return c.execute(sql).fetchall()

    async def wait_held(self, n):
        for _ in range(400):
            if getattr(self.st, "held", 0) >= n:
                return
            await asyncio.sleep(0.05)


class ProxyStorageTest(ProxyStorageBase):
    async def test_disk_full_requests_answered_usage_counted_and_written_later(self):
        failing_connections(self)
        await self.start()
        self.assertEqual((await self.ask(i=0))[0], 200)
        self.assertTrue(flushed(self.st))
        Failing.error = "database or disk is full"
        for i, stream in ((1, False), (2, True), (3, False)):
            status, body = await self.ask(i=i, stream=stream)
            self.assertEqual(status, 200, body[:200])
        await self.wait_held(3)
        self.assertEqual(self.st.held, 3)
        tokens, _, _ = self.st.window("initech", "a", time.time() - 3600, time.time())   # held usage counted
        logged = sum(t for t, in self.rows("SELECT tokens FROM usage_minute WHERE agent='a'"))
        self.assertGreater(tokens, logged * 3)
        self.assertIn("disk is full", self.st.trouble)
        hub = self.app[ENGINE].hub
        # the event is published on the loop
        await async_until(lambda: "disk is full" in (hub.storage_trouble() or {}).get("error", ""))
        self.assertIn("disk is full", hub.storage_trouble()["error"])
        Failing.error = None                  # space is back
        self.assertTrue(flushed(self.st), "the held rows were never written")
        self.assertEqual(self.rows("SELECT COUNT(*), SUM(status = 200) FROM requests WHERE agent='a'"), [(4, 4)])
        self.assertEqual(self.st.held, 0)
        self.assertEqual(self.st.window("initech", "a", time.time() - 3600, time.time())[0], tokens)
        await async_until(lambda: hub.storage_trouble() is None)
        self.assertIsNone(hub.storage_trouble())
        self.assertIsNone(self.st.trouble)

    async def test_read_only_database_answers_like_going_direct(self):
        failing_connections(self)
        await self.start()
        Failing.error = "attempt to write a readonly database"
        for i in range(3):
            self.assertEqual((await self.ask(i=i))[0], 200)
        await self.wait_held(3)
        self.assertIn("read-only", self.st.trouble)
        Failing.error = None
        self.assertTrue(flushed(self.st))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests"), [(3,)])

    async def test_block_limit_still_holds_on_usage_not_yet_written(self):
        # no admission (its in-flight holds would block too): the logged-usage check alone must see the held rows
        failing_connections(self)
        await self.start(admission=False, cache_markers=False, exact_cache=False)
        Failing.error = "database or disk is full"
        self.assertEqual((await self.ask("b", 0))[0], 200)       # ~2,300 tokens: over the 1,000 an hour
        await self.wait_held(1)
        await asyncio.sleep(0.3)
        status, body = await self.ask("b", 1)
        self.assertEqual(status, 429, body[:200])
        self.assertIn(b'\\"b\\" (owner \\"initech\\") used', body)
        Failing.error = None
        self.assertTrue(flushed(self.st))
        self.assertEqual((await self.ask("b", 2))[0], 429)        # and once written, from the database

    async def test_long_lock_neither_stalls_nor_fails_requests(self):
        await self.start()
        self.assertEqual((await self.ask(i=0))[0], 200)
        self.assertTrue(flushed(self.st))
        holder = sqlite3.connect(self.db, isolation_level=None, timeout=1)
        holder.execute("BEGIN EXCLUSIVE")     # e.g. the sqlite3 command line left in a transaction
        try:
            t0 = time.monotonic()
            for i in range(1, 4):
                status, body = await self.ask(i=i)
                self.assertEqual(status, 200, body[:200])
            self.assertLess(time.monotonic() - t0, 3.0)    # was 10 s per request (the whole proxy waiting)
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        self.assertTrue(flushed(self.st))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests"), [(4,)])


class TwoProxiesOutageTest(unittest.IsolatedAsyncioTestCase):
    """Two proxies share one admission process; the database can't be written (Oct 11). Before, a request whose row
    was held released its budget hold at once, so the other proxy, which reads only the database, never saw that
    spend: each proxy could spend a block budget in full. The hold is now parked with the actual cost and renewed
    until the row is written; the owning proxy, whose held rows already count it, leaves it out."""

    async def asyncSetUp(self):
        from gw import admission
        failing_connections(self)
        self.adm = admission.Admission()
        self.asrv = TestServer(admission.make_admission_app(self.adm, "x"))
        await self.asrv.start_server()
        self.addAsyncCleanup(self.asrv.close)
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        self.addAsyncCleanup(self.fake.close)
        up = f"http://127.0.0.1:{self.fake.port}"
        db = os.path.join(tempfile.mkdtemp(), "t.db")
        env = {"GW_ADMISSION": f"http://127.0.0.1:{self.asrv.port}", "GW_RELAY_SECRET": "x", "GW_WORKERS": "1"}
        self.proxies = []
        with mock.patch.dict(os.environ, env):
            for _ in range(2):
                cfg = config.Config(db=db, test_mode=True, upstreams={"openai": up, "anthropic": up},
                                    exact_cache=False, cache_markers=False)
                # ~2,300 tokens a request: 2 fit under 6,000; a 3rd's whole estimate wouldn't (audit F-001:
                # it used to be let through to reach it), so it's refused
                cfg.agents = {f"initech/{a}": config.AgentCfg(on_limit="block", max_tokens_per_hour=6000) for a in "bc"}
                app = proxy_app(cfg)
                app[STORE].RETRY_MAX_S = 0.2
                client = TestClient(TestServer(app))
                await client.start_server()
                self.addAsyncCleanup(client.close)
                self.proxies.append((client, app[STORE]))

    async def ask(self, proxy, agent, i):
        client = self.proxies[proxy][0]
        body = {"model": "claude-sonnet-5-5", "max_tokens": 50, "system": "You are a helpful assistant. " * 200,
                "messages": [{"role": "user", "content": f"question {i} " + "x" * 2000}]}
        r = await client.post(f"/t/initech/team/{agent}/v1/messages", json=body, headers={"x-api-key": KEY})
        await r.read()
        await asyncio.sleep(0.3)       # its row held (or written) and its hold parked (or released)
        return r.status

    async def until_refused(self, proxy, agent):
        for i in range(10):
            if await self.ask(proxy, agent, i) == 429:
                return i
        return 10

    async def test_the_other_proxy_sees_held_spend_and_the_owner_counts_it_once(self):
        from gw import admission
        working = await self.until_refused(0, "c")          # database working: how many fit
        self.assertEqual(working, 2)
        Failing.error = "database or disk is full"
        with mock.patch.object(admission, "RESERVATION_TTL_S", 1.5), \
                mock.patch.object(admission, "RESERVATION_RENEW_S", 0.3):
            self.assertEqual(await self.until_refused(0, "b"), working)    # counted once by its own proxy
            await asyncio.sleep(2.5)                                       # past the hold's lifetime: renewed
            self.assertEqual(await self.ask(1, "b", 20), 429)             # the other proxy sees it
            self.assertEqual(self.proxies[0][1].held, 3)                 # 2 answered + 1 refused
        Failing.error = None
        self.assertTrue(flushed(self.proxies[0][1]))
        await asyncio.sleep(0.5)
        self.assertEqual(self.adm.inflight.get(f"agent:initech:b:hour", {}), {})   # released once written
        self.assertEqual(await self.ask(1, "b", 21), 429)                      # now from the database


class Damaged(Failing):
    """A connection on a damaged file: reads fail too, as SQLite raises them (plain DatabaseError)."""
    on = False
    reads_only = False      # the damage is in old pages: new rows still go in, totals can't be read back

    def _check(self, sql):
        select = sql.lstrip().upper().startswith("SELECT") and "warden" not in sql    # not the writer's own read
        if Damaged.on and (select or not Damaged.reads_only):
            raise sqlite3.DatabaseError("database disk image is malformed")


class DamagedDatabaseTest(ProxyStorageBase):
    """A damaged database file (Oct 11): every request was a 500, even for agents without limits (the exact-cache
    lookup), and each request's usage was dropped as "a row the database refuses" with nothing on the dashboard."""

    async def test_agents_keep_working_usage_held_limits_still_count(self):
        real = store_mod._connect
        p = mock.patch.object(store_mod, "_connect", lambda path, schema=False: Damaged(real(path, schema)))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(setattr, Damaged, "on", False)
        await self.start()
        # room for one ~2,300-token request, not two: a stop-mode budget now reserves a request's whole estimate,
        # so one over 1,000 would be refused outright (audit F-001)
        self.app[ENGINE].cfg.agents["initech/b"].max_tokens_per_hour = 3000
        self.assertEqual((await self.ask("a", 0))[0], 200)
        self.assertTrue(flushed(self.st))
        Damaged.on = True
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            for i, stream in ((1, False), (2, True), (3, False)):
                status, body = await self.ask("a", i, stream=stream)
                self.assertEqual(status, 200, body[:200])
            status, body = await self.ask("b", 1)            # 3,000 tokens an hour, block: under it so far
            self.assertEqual(status, 200, body[:200])
            await self.wait_held(4)
            self.assertEqual(self.st.held, 4)
            self.assertIn("damaged", self.st.trouble)
            status, body = await self.ask("b", 2)            # its held usage still counts
            self.assertEqual(status, 429, body[:200])
            Damaged.on = False                               # put back from a backup, say
            self.assertTrue(flushed(self.st), "the held rows were never written")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests WHERE agent='a'"), [(4,)])
        self.assertEqual(self.st.held, 0)

    async def test_reads_fail_but_writes_work_limits_still_count(self):
        # review: falling back to held usage alone turned block limits off, as nothing was held
        real = store_mod._connect
        p = mock.patch.object(store_mod, "_connect", lambda path, schema=False: Damaged(real(path, schema)))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(setattr, Damaged, "on", False)
        self.addCleanup(setattr, Damaged, "reads_only", False)
        await self.start()
        self.app[ENGINE].cfg.agents["initech/b"].max_tokens_per_hour = 3000   # one request fits, not two (as above)
        Damaged.on = Damaged.reads_only = True
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            self.assertEqual((await self.ask("b", 1))[0], 200)
            self.assertTrue(flushed(self.st))
            self.assertEqual(self.st.held, 0)                # written, not held
            status, body = await self.ask("b", 2)
        self.assertEqual(status, 429, body[:200])
        self.assertIn("damaged", self.st.trouble)
        Damaged.on = False
        self.assertTrue(flushed(self.st))                    # the refused request's row too
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests WHERE agent='b'"), [(2,)])

    def test_registry_keeps_what_it_knows_when_its_file_cant_be_read(self):
        from gw.registry import Registry
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        reg = Registry(os.path.join(d, "r.db"), Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        reg.add_agent("initech", "t", "bot", None)
        reg.set_mode("off")
        self.assertIsNotNone(reg.by_name("initech", "bot"))
        self.assertEqual(reg.mode(), "off")
        reg.db = Damaged(reg.db)
        Damaged.on = True
        self.addCleanup(setattr, Damaged, "on", False)
        reg._checked = reg._mode_t = 0.0
        self.assertEqual(reg.mode(), "off")
        self.assertIsNotNone(reg.by_name("initech", "bot"))

    def test_what_counts_as_the_database_being_unusable(self):
        from gw import db as dbm
        self.assertTrue(dbm.storage_error(sqlite3.OperationalError("database is locked")))
        self.assertTrue(dbm.storage_error(sqlite3.DatabaseError("database disk image is malformed")))
        self.assertFalse(dbm.storage_error(sqlite3.IntegrityError("UNIQUE constraint failed")))
        self.assertFalse(dbm.storage_error(sqlite3.ProgrammingError("Error binding parameter")))
        path = os.path.join(tempfile.mkdtemp(), "junk.db")
        with open(path, "wb") as f:
            f.write(os.urandom(8192))
        with self.assertRaises(sqlite3.DatabaseError) as cm:
            sqlite3.connect(path).execute("SELECT 1 FROM sqlite_master").fetchall()
        self.assertTrue(dbm.storage_error(cm.exception))      # "file is not a database"
        self.assertIn("damaged", store_mod.storage_problem(path, cm.exception))


class HeldRowsTest(unittest.TestCase):
    """Fresh review of c66d123: held rows and the budget holds that wait on them; a row the database refuses."""

    def setUp(self):
        failing_connections(self)
        self.st = store_mod.Store(os.path.join(tempfile.mkdtemp(), "h.db"))
        self.st.RETRY_MAX_S = 0.2
        self.addCleanup(self.st.close)

    def test_caller_told_when_the_row_is_held_then_when_written(self):
        # the caller parks the request's budget hold when told the row is held (None): its own checks count the
        # held row instead (Admission.park), the other proxies the parked hold; it releases it once written
        from tests.test_store_writer import row
        Failing.error = "database or disk is full"
        released = []
        self.st.log(row("a"), on_written=released.append)
        for _ in range(1000):
            if released:
                break
            time.sleep(0.02)
        self.assertEqual(released, [None], "told only once the write fails")
        self.assertEqual(self.st.held, 1)
        self.assertEqual(self.st.window("initech", "a", time.time() - 60)[0], 11)    # counted here instead
        Failing.error = None
        self.assertTrue(flushed(self.st))
        self.assertEqual(self.st.held, 0)
        self.assertEqual(len(released), 2)
        self.assertIsInstance(released[1], float)                                # then written
        self.assertEqual(self.st.window("initech", "a", time.time() - 60)[0], 11)

    def test_a_row_the_database_refuses_takes_no_good_rows_with_it(self):
        from tests.test_store_writer import row
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            self.st.log(row("bad", input=2 ** 70))             # too big for SQLite: OverflowError, not storage
            for i in range(5):
                self.st.log(row(f"good{i}"))
            self.assertTrue(flushed(self.st, 5.0))
        with contextlib.closing(sqlite3.connect(self.st.path)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 5)
        self.assertEqual(self.st.held, 0)
        self.assertEqual(self.st.window("initech", "bad", time.time() - 60)[0], 0)  # never counted as held


@unittest.skipIf(os.name == "nt", "Windows doesn't let an open database file be deleted or replaced")
class FileGoneWhileRunningTest(unittest.TestCase):
    """The database file deleted, or replaced by a backup, while a proxy runs: SQLite went on writing to the open,
    vanished file without an error, so everything logged from then on was gone at the next start (usage, so limits
    too), with no log line and no warning."""

    def setUp(self):
        import shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.path = os.path.join(d, "g.db")
        self.st = store_mod.Store(self.path)
        self.addCleanup(self.st.close)      # before the folder goes
        self.told = []
        self.st.on_trouble = lambda trouble, held: self.told.append(trouble)

    def logged(self, agent):
        from tests.test_store_writer import row
        self.st.log(row(agent))
        self.assertTrue(flushed(self.st))

    def agents(self):
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            return [a for a, in c.execute("SELECT agent FROM requests ORDER BY agent")]

    def gone(self, how):
        self.logged("before")
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.remove(self.path + suffix)
        if how == "replaced":
            with contextlib.closing(sqlite3.connect(self.path)) as c:
                c.execute("CREATE TABLE restored(x)")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.logged("after")
        self.assertIn(f"was {how} while Gorilla Warden was running", err.getvalue())
        self.assertIn(f"was {how}", self.told[-1])
        self.assertEqual(self.agents(), ["after"], "logged to the file now at the path")
        self.assertEqual(self.st.window("initech", "after", time.time() - 60)[0], 11)   # limits read that file
        self.logged("later")
        self.assertEqual(self.agents(), ["after", "later"])

    def test_deleted(self):
        self.gone("deleted")

    def test_replaced_by_a_backup(self):
        self.gone("replaced")
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            self.assertTrue(c.execute("SELECT 1 FROM sqlite_master WHERE name='restored'").fetchone())

    def test_unchanged_file_says_nothing(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.logged("a")
            self.logged("b")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(self.told, [])


class WalAfterLongReaderTest(unittest.TestCase):
    def test_wal_cut_back_once_a_long_reader_goes(self):
        # a reader left open (a sqlite3 shell in a transaction) keeps checkpoints from restarting the WAL; once it
        # goes, the WAL used to stay as big as it got until Warden stopped (45 MB after 30,000 requests)
        import shutil
        from gw import db as dbm
        from tests.test_store_writer import row
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "w.db")
        patch = mock.patch.object(dbm, "JOURNAL_LIMIT", 64 * 1024)
        patch.start()
        self.addCleanup(patch.stop)
        st = store_mod.Store(path)
        self.addCleanup(st.close)
        reader = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM requests").fetchone()
        for i in range(12000):     # past the 1,000-page autocheckpoint
            st.log(row(f"a{i % 20}"))
        self.assertTrue(flushed(st))
        self.assertGreater(os.path.getsize(path + "-wal"), 5 * 1024 * 1024)
        reader.execute("COMMIT")
        for _ in range(2):      # the first write after the reader goes checkpoints, the next restarts the WAL
            st.log(row("b"))
            self.assertTrue(flushed(st))
        self.assertLess(os.path.getsize(path + "-wal"), 1024 * 1024)   # the limit plus the last write


class KeptAtShutdownTest(unittest.TestCase):
    """Rows still unwritable when Warden stops (a locked or read-only database) are kept in a file beside it and
    written at the next start; before, they were dropped."""

    def setUp(self):
        failing_connections(self)
        self.path = os.path.join(tempfile.mkdtemp(), "k.db")

    def kept(self):
        return sorted(n for n in os.listdir(os.path.dirname(self.path)) if ".unwritten-" in n)

    def requests(self):
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            return c.execute("SELECT agent, input, ts FROM requests ORDER BY agent").fetchall()

    def test_rows_unwritable_at_shutdown_are_written_at_the_next_start(self):
        from tests.test_store_writer import row
        st = store_mod.Store(self.path)
        st.RETRY_MAX_S = 0.2
        Failing.error = "database is locked"
        for i in range(3):
            st.log(row(f"a{i}", ts=1000.0 + i))
        for _ in range(2000):
            if st.held == 3:
                break
            time.sleep(0.01)
        self.assertEqual(st.held, 3)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            st.close()
        self.assertEqual(self.requests(), [])
        self.assertIn("kept 3 rows", said.getvalue())
        self.assertNotIn("written again", said.getvalue())     # kept in a file, not written
        names = self.kept()
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].endswith(".jsonl"))
        if os.name != "nt":
            self.assertEqual(os.stat(os.path.join(os.path.dirname(self.path), names[0])).st_mode & 0o077, 0)
        Failing.error = None
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            again = store_mod.Store(self.path)
            self.assertTrue(flushed(again))
            again.close()
            store_mod.Store(self.path).close()          # a second start finds nothing left to write
        self.assertEqual(self.requests(), [(f"a{i}", 10, 1000.0 + i) for i in range(3)])
        self.assertEqual(self.kept(), [])

    def test_a_file_whose_taker_died_is_taken_again(self):
        # probe round 26: a proxy killed while taking a kept file left it renamed .taking-<pid>, never read again
        cols = list(store_mod.COLS)
        vals = {"ts": 5.0, "tenant": "initech", "team": "t", "agent": "old", "job": "-", "model": "m", "input": 4,
                "output": 1, "status": 200}
        base = f"{self.path}.unwritten-1-2.jsonl"
        for name, age in ((f"{base}.taking-999-dead", 120), (f"{base}.taking-998-busy", 0)):
            with open(name, "w") as f:
                f.write(json.dumps({"cols": cols}) + "\n" + json.dumps([vals.get(c) for c in cols]) + "\n")
            os.utime(name, (time.time() - age, time.time() - age))
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            store_mod.Store(self.path).close()
        self.assertEqual(self.requests(), [("old", 4, 5.0)])      # once: the busy one is another start's
        self.assertEqual(self.kept(), [os.path.basename(base) + ".taking-998-busy"])

    def test_a_kept_file_is_read_by_column_name(self):
        # a newer version may add columns, an older one lack some: matched by name, unknown ones ignored
        cols = [c for c in store_mod.COLS if c != "billing"] + ["future"]
        vals = {"ts": 5.0, "tenant": "initech", "team": "t", "agent": "old", "job": "-", "model": "m", "input": 4,
                "output": 1, "status": 200, "future": "x"}
        with open(f"{self.path}.unwritten-1-2.jsonl", "w") as f:
            f.write(json.dumps({"cols": cols}) + "\n" + json.dumps([vals.get(c) for c in cols]) + "\n" + "[cut sh")
        open(f"{self.path}.unwritten-3-4.jsonl.part", "w").close()      # half-written: left alone
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            store_mod.Store(self.path).close()
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT agent, input, output FROM requests").fetchall(), [("old", 4, 1)])
        self.assertEqual(self.kept(), [os.path.basename(self.path) + ".unwritten-3-4.jsonl.part"])


    def test_the_dashboards_store_leaves_kept_rows_to_a_proxy(self):
        # the dashboard opens a Store only to make the tables; taking the rows on a locked database held its start
        cols = list(store_mod.COLS)
        vals = {"ts": 5.0, "tenant": "initech", "team": "t", "agent": "old", "job": "-", "model": "m", "input": 4,
                "output": 1, "status": 200}
        name = os.path.basename(self.path) + ".unwritten-1-2.jsonl"
        with open(f"{self.path}.unwritten-1-2.jsonl", "w") as f:
            f.write(json.dumps({"cols": cols}) + "\n" + json.dumps([vals.get(c) for c in cols]) + "\n")
        store_mod.Store(self.path, take_kept=False).close()
        self.assertEqual(self.kept(), [name])
        self.assertEqual(self.requests(), [])
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            store_mod.Store(self.path).close()
        self.assertEqual(self.requests(), [("old", 4, 5.0)])
        import inspect
        from gw import app
        self.assertIn("Store(cfg.db, take_kept=False)", inspect.getsource(app.run_ui))

    def test_a_real_lock_at_shutdown_keeps_the_rows_before_close_gives_up(self):
        # review: the writer waited 10 s per attempt for the lock, close() only 10 s in all: rows lost, no message
        from tests.test_store_writer import row
        st = store_mod.Store(self.path)
        lock = sqlite3.connect(self.path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        self.addCleanup(lock.close)
        st.log(row("a"))
        t0 = time.monotonic()
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            st.close()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertFalse(st._w.is_alive())
        self.assertEqual(len(self.kept()), 1)

    def test_a_real_lock_at_shutdown_loses_nothing_after_a_restart(self):
        # The initech (Oct 13): rows that miss the shutdown deadline must be on disk, not only in memory, and count at the
        # next start. Another program holds a real lock through the stop; Warden starts again once it lets go
        from tests.test_store_writer import row
        now = time.time()
        st = store_mod.Store(self.path)
        lock = sqlite3.connect(self.path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        self.addCleanup(lock.close)
        for i in range(3):
            st.log(row(f"a{i}", ts=now - 60 + i))
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            st.close()
        self.assertFalse(st._w.is_alive())
        self.assertEqual(len(self.kept()), 1)               # on disk when the stop ended
        del st                                              # nothing in memory carries over to the next start
        lock.rollback()
        lock.close()
        self.assertEqual(self.requests(), [])               # not in the database yet
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            again = store_mod.Store(self.path)
            self.addCleanup(again.close)
            self.assertTrue(flushed(again))
        self.assertEqual([r[:2] for r in self.requests()], [(f"a{i}", 10) for i in range(3)])
        self.assertEqual(self.kept(), [])
        for i in range(3):                                  # and the limits count them: 10 in + 1 out, $0.01 each
            tok, usd, _ = again.window("initech", f"a{i}", now - 3600)
            self.assertEqual((tok, round(usd, 6)), (11, 0.01))
        tok, usd, _ = again.window("initech", None, now - 3600)
        self.assertEqual((tok, round(usd, 6)), (33, 0.03))

    def test_close_cuts_short_a_lock_wait_already_running(self):
        # gate Oct 13 (macOS): the writer had taken the row and begun its 10 s lock wait before close(), which
        # SQLite can't cut short: close took 11.2 s here, 12.0 s on the runner (over its 12 s join, writer still
        # running). The wait is now in 1 s slices that stop at close()
        from tests.test_store_writer import row
        st = store_mod.Store(self.path)
        lock = sqlite3.connect(self.path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        self.addCleanup(lock.close)
        st.log(row("a"))
        for _ in range(2000):
            if st._q.empty():
                break
            time.sleep(0.01)
        time.sleep(0.2)         # the writer is inside its wait
        t0 = time.monotonic()
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            st.close()
        # gate Oct 13 18:07 (macOS): the 1 s slice, a second 1 s try and the file took over close()'s 4 s join.
        # Now one 0.1 s slice and the file: 0.10 s here, at most 0.11 s with every core busy (twice over); the old
        # 1 s slice and second try take 1.8 s, so 1 s still tells them apart with ~9x room for a slow runner.
        # The rows being on disk doesn't depend on this time: close() waits for them (the test below)
        self.assertLess(time.monotonic() - t0, 1)
        self.assertFalse(st._w.is_alive())
        self.assertEqual(len(self.kept()), 1)

    def test_close_returns_only_once_the_rows_are_in_the_file(self):
        # Initech, Oct 13: a stop must not return before the rows are on disk, however slow saving them is (it used to
        # give up on the writer after 4 s, which a slow disk or runner could pass: rows lost at the process exit)
        from tests.test_store_writer import row
        st = store_mod.Store(self.path)
        lock = sqlite3.connect(self.path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        self.addCleanup(lock.close)
        keep = st._keep

        def slow_keep(rows):
            time.sleep(4.5)     # past the old 4 s join
            return keep(rows)
        st._keep = slow_keep
        st.log(row("a"))
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            st.close()
        self.assertFalse(st._w.is_alive())
        self.assertEqual(len(self.kept()), 1)
        self.assertTrue(self.kept()[0].endswith(".jsonl"))      # complete, not a .part

    def test_a_short_lock_while_running_is_still_waited_out(self):
        # the slices add up to the same 10 s: a lock of a few seconds (a backup tool) is no outage, no rows held
        from tests.test_store_writer import row
        st = store_mod.Store(self.path)
        self.addCleanup(st.close)
        lock = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        t = threading.Timer(2.5, lambda: lock.execute("COMMIT"))
        t.start()
        self.addCleanup(t.cancel)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            st.log(row("a"))
            for _ in range(150):
                if st._q.unfinished_tasks == 0 or st.held:
                    break
                time.sleep(0.1)
        self.assertEqual(st.held, 0)
        self.assertNotIn("write failed", err.getvalue())
        self.assertEqual([r[0] for r in self.requests()], ["a"])

    def test_two_stores_closing_together_keep_both_files(self):
        from tests.test_store_writer import row
        stores = [store_mod.Store(self.path) for _ in range(2)]
        Failing.error = "database is locked"
        for i, st in enumerate(stores):
            st.log(row(f"a{i}"))
        for st in stores:
            for _ in range(2000):
                if st.held:
                    break
                time.sleep(0.01)
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            for st in stores:
                st.close()
        self.assertEqual(len(self.kept()), 2)

    def test_damaged_kept_rows_never_stop_the_writer_or_the_start(self):
        # review: a row without a usable time killed the writer when the database was still unwritable (flush hung);
        # a deeply nested line made Store() raise
        cols = list(store_mod.COLS)
        good = {"ts": 7.0, "tenant": "initech", "team": "t", "agent": "ok", "job": "-", "input": 1, "output": 1}
        lines = [json.dumps({"cols": cols})] + [json.dumps([r.get(c) for c in cols]) for r in (
            good, {**good, "ts": None}, {**good, "ts": "x"}, {**good, "input": "9"}, {**good, "tenant": ["x"]})]
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            with open(f"{self.path}.unwritten-0-0.jsonl", "w") as f:
                f.write(json.dumps({"cols": cols}) + "\n" + "[" * 100000 + "\n")
            st = store_mod.Store(self.path)         # starts, the damaged line skipped
            self.addCleanup(st.close)
            st.RETRY_MAX_S = 0.2
            with open(f"{self.path}.unwritten-1-1.jsonl", "w") as f:
                f.write("\n".join(lines) + "\n")
            Failing.error = "database is locked"     # as at a start right after the outage that kept them
            st._take_kept()
            for _ in range(2000):
                if st.held:
                    break
                time.sleep(0.01)
            self.assertEqual(st.held, 1)
            self.assertTrue(st._w.is_alive())
            Failing.error = None
            self.assertTrue(flushed(st))
            st.close()
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT agent FROM requests").fetchall(), [("ok",)])


class LockedAtStartTest(unittest.TestCase):
    """Another program holding the write lock when Warden starts (a backup tool, a database browser with a write
    open): an existing database is only read at start, so the proxy and dashboard come up (they didn't: the
    registry's schema script waited 10 s for the lock and failed, and the app retried every 5 s)."""

    def test_store_and_registry_start_on_a_locked_database(self):
        from gw.registry import Registry
        from gw.vault import Vault
        from tests.test_store_writer import row
        d = tempfile.mkdtemp()
        path, vault = os.path.join(d, "l.db"), Vault(os.path.join(d, "k"))
        st = store_mod.Store(path)
        st.log(row("a", ts=time.time()))
        st.close()
        reg = Registry(path, vault)
        reg.add_agent("initech", "t", "bot", None)
        reg.close()
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            t = time.monotonic()
            reg = Registry(path, vault)
            names = [a.name for a in reg.agents()]
            reg.close()
            store_mod.Store(path).close()
            self.assertLess(time.monotonic() - t, 3)
            lock.execute("ROLLBACK")
        self.assertEqual(names, ["bot"])

    def test_no_traffic_yet_or_idle_for_days_starts_on_a_locked_database(self):
        # the one-time fills (agents_seen, per-minute totals) wrote at every start when there was nothing to fill
        from tests.test_store_writer import row
        for case in ("no traffic", "idle"):
            path = os.path.join(tempfile.mkdtemp(), "i.db")
            st = store_mod.Store(path)
            if case == "idle":      # a request 10 days ago; pruning has emptied the totals since
                st.log(row("a", ts=time.time() - 10 * 86400))
                st.close()
                with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as c:
                    c.execute("DELETE FROM tenant_minute"); c.execute("DELETE FROM usage_minute")
                    c.execute("DELETE FROM machine_minute")
            else:
                st.close()
            with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                t = time.monotonic()
                store_mod.Store(path).close()
                self.assertLess(time.monotonic() - t, 3, case)
                lock.execute("ROLLBACK")

    def test_a_fill_the_lock_stops_is_left_for_the_next_start(self):
        from tests.test_store_writer import row
        path = os.path.join(tempfile.mkdtemp(), "f.db")
        st = store_mod.Store(path)
        st.log(row("a", ts=time.time()))
        st.close()
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as c:
            c.execute("DELETE FROM agents_seen")
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            t = time.monotonic()
            with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
                store_mod.Store(path).close()
            self.assertLess(time.monotonic() - t, 6)       # waits 1 s for the lock, not 10 (3 s was too tight: macOS runner 3.06 s, verify 2026-11-15)
            lock.execute("ROLLBACK")
        store_mod.Store(path).close()
        with contextlib.closing(sqlite3.connect(path)) as c:
            self.assertEqual(c.execute("SELECT agent FROM agents_seen").fetchall(), [("a",)])

    def test_a_new_database_still_gets_its_tables(self):
        from gw.registry import Registry
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        reg = Registry(os.path.join(d, "n.db"), Vault(os.path.join(d, "k")))
        self.assertEqual(reg.db.execute("SELECT v FROM registry_version").fetchall(), [(0,)])
        reg.close()


class FullLogDiskTest(unittest.TestCase):
    def test_writer_survives_a_log_it_cannot_write(self):
        failing_connections(self)
        st = store_mod.Store(os.path.join(tempfile.mkdtemp(), "w.db"))
        self.addCleanup(st.close)
        st.RETRY_MAX_S = 0.2

        class FullDisk:
            def write(self, s):
                raise OSError(28, "No space left on device")

            def flush(self):
                raise OSError(28, "No space left on device")

        released = []
        with contextlib.redirect_stderr(FullDisk()):
            Failing.error = "database or disk is full"
            st.log({"ts": time.time(), "tenant": "initech", "agent": "a", "input": 10, "output": 1, "cost_usd": 0.01},
                   on_written=released.append)
            time.sleep(0.5)
            Failing.error = None
            self.assertTrue(flushed(st), "the log writer died")
        self.assertEqual([w is None for w in released], [True, False])     # held, then written
        with contextlib.closing(sqlite3.connect(st.path)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM requests").fetchone(), (1,))

    def test_app_output_never_raises(self):
        from gw.app import NeverRaise

        class FullDisk:
            def write(self, s):
                raise OSError(28, "No space left on device")

            def flush(self):
                raise OSError(28, "No space left on device")

        print("restarting", file=NeverRaise(FullDisk()), flush=True)    # no OSError


class DashboardTest(unittest.TestCase):
    def test_worker_report_reaches_dashboard_and_expires(self):
        from gw.events import EventHub
        worker, dash = EventHub(), EventHub()
        worker.forward = lambda ev: dash.publish({**ev, "worker": "w1"})
        worker.publish({"type": "storage", "error": "can't write the usage database x: the disk is full", "held": 3})
        self.assertEqual(dash.storage_trouble()["held"], 3)
        worker.publish({"type": "storage", "error": None, "held": 0})
        self.assertIsNone(dash.storage_trouble())
        dash.publish({"type": "storage", "error": "old", "ts": time.time() - 120, "worker": "gone"})
        self.assertIsNone(dash.storage_trouble())     # a worker that stopped reporting (died) drops out


if __name__ == "__main__":
    unittest.main()
