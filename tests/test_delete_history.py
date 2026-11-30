# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Delete all history now, and backup expiry (initech, Oct 30: both in the beta).

History: every request row and what holds content (cached answers, fingerprints, rate-limit readings, the content
log's files, the kept alerts) goes; the limits' last-24-h numbers stay, so deleting can't reset a limit; the file
shrinks. Backups: Connect backups older than 90 days go, except a still-connected program's and a Disconnect's that
didn't put everything back."""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import alerts as alerts_mod, config, connect, contentlog
from gw.registry import Registry
from gw.store import COLS, Store, delete_history, delete_history_copies, history_copies
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.test_storage import DAY, row

H = {"X-GW-UI": "1"}


def count(db, table):
    c = sqlite3.connect(db)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


class DeleteHistoryStoreTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.db = os.path.join(d, "gw.db")
        self.store = Store(self.db)
        self.addCleanup(lambda: self.store.close())
        self.now = time.time()

    def test_rows_go_limits_stay(self):
        for age, job in ((3 * DAY, "old-job"), (2 * 3600, "running"), (60, "running")):
            self.store.log(row(self.now - age, job=job, cost=0.25))
        self.store.flush()
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO response_cache(tenant, key, body, baseline_usd, expires, size) "
                  "VALUES('initech', 'k', 'an answer', 0, ?, 9)", (self.now + 3600,))
        c.execute("INSERT INTO prefix_seen VALUES('initech', 'p', ?)", (self.now,))
        c.commit()
        c.close()
        before = self.store.window("initech", "a", self.now - DAY)[:2]
        done = delete_history(self.db, now=self.now)
        self.assertEqual(done["requests"], 3)
        self.assertTrue(done["vacuum"])
        for t in ("requests", "response_cache", "prefix_seen"):
            self.assertEqual(count(self.db, t), 0, t)
        # the last 24 h still count against the limits, and the running job against its cap
        self.assertEqual(self.store.window("initech", "a", self.now - DAY)[:2], before)
        self.assertEqual(self.store.job_usage("initech", "a", "running")[1], 0.5)
        self.assertEqual(self.store.job_usage("initech", "a", "old-job")[1], 0)
        self.assertTrue(self.store.is_active("initech", "a", self.now))

    def test_rows_a_shutdown_kept_dont_come_back(self):
        """Rows a shutdown couldn't write wait in <db>.unwritten-*.jsonl for the next start. Deleting the history
        writes them in first: they don't reappear after a restart, and their last-24-h usage still counts."""
        kept = self.store._keep([tuple(row(self.now - 3600, job="j", cost=0.25).get(k) for k in COLS)])
        self.assertTrue(kept and os.path.exists(kept))
        done = delete_history(self.db, now=self.now)
        self.assertFalse(os.path.exists(kept))
        self.assertEqual(done["requests"], 1)
        self.store.close()
        self.store = Store(self.db)       # the next start: nothing left to take
        self.store.flush()
        self.assertEqual(count(self.db, "requests"), 0)
        self.assertEqual(self.store.window("initech", "a", self.now - DAY)[1], 0.25)

    def test_nothing_logged_yet(self):
        self.store.close()
        os.remove(self.db)
        sqlite3.connect(self.db).close()
        self.assertEqual(delete_history(self.db, now=self.now)["requests"], 0)

    def test_content_log_files_all_go(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        name = "initech-a-1761840000.123.json"
        self.assertTrue(contentlog.NAME.match(name), "the test's file name must be the content log's own form")
        for n in (name, "notes.txt"):
            with open(os.path.join(d, n), "w") as f:
                f.write("{}")
        self.assertEqual(contentlog.prune(d, 0, everything=True), 1)
        self.assertEqual(os.listdir(d), ["notes.txt"])       # only the log's own files
        self.assertEqual(contentlog.prune(d, 0), 0)           # 0 days without everything: keep them


    def test_older_copies_cleaned_settings_kept(self):
        """A damaged database moved aside and an update's copy are whole databases: their history goes too."""
        self.store.log(row(self.now - 3 * DAY))
        self.store.flush()
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE agents(name TEXT)")
        c.execute("INSERT INTO agents VALUES('initech/a')")
        c.commit()
        c.close()
        d = os.path.dirname(self.db)
        upd = os.path.join(d, "backups", "updates")
        os.makedirs(upd)
        damaged, before = self.db + ".damaged-20261031-0500", os.path.join(upd, "before-0.6.1.db")
        for dst in (damaged, before):
            src, out = sqlite3.connect(self.db), sqlite3.connect(dst)
            src.backup(out)
            out.close()
            src.close()
        broken = self.db + ".damaged-20261031-0600"
        with open(broken, "wb") as f:
            f.write(b"not a database at all, " * 300)
        self.assertEqual(history_copies(self.db), sorted([damaged, broken, before]))
        done = delete_history_copies(self.db, now=self.now)
        self.assertEqual(done, {"cleaned": 2, "left": [broken]})
        for f in (damaged, before):
            self.assertEqual(count(f, "requests"), 0, f)
            self.assertEqual(count(f, "agents"), 1, f)       # settings stay: a copy still recovers them by hand
        self.assertTrue(os.path.exists(broken))              # never deleted; named instead


class AlertClearTest(unittest.TestCase):
    def test_cleared_ids_keep_growing(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        book = alerts_mod.AlertBook(db=os.path.join(d, "a.db"))
        self.addCleanup(book.close)
        first = book.add("loop", "a", "a was repeating the same request")
        book.clear()
        book.flush()
        self.assertEqual(list(book.items), [])
        self.assertEqual(book.light()["level"], "ok")
        self.assertEqual(count(os.path.join(d, "a.db"), "alerts"), 0)
        self.assertGreater(book.add("blocked", "b", "b: limit")["id"], first["id"])


class DeleteHistoryUITest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        st = Store(self.cfg.db)
        st.log(row(time.time() - 3 * DAY))
        st.flush()
        st.close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)

    async def test_needs_typed_confirmation_and_csrf(self):
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.assertEqual((await self.j("POST", "/api/history/delete", {"confirm": "yes"}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/history/delete", {"confirm": "DELETE"}, headers={}))[0], 403)
        self.assertEqual(count(self.cfg.db, "requests"), 1)
        st, body = await self.j("POST", "/api/history/delete", {"confirm": "DELETE"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["requests"], 1)
        self.assertEqual(count(self.cfg.db, "requests"), 0)
        self.assertEqual(count(self.cfg.db, "agents"), 0)     # settings untouched (none made here, none lost)


class BackupExpiryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.now = time.time()

    def backup(self, name, manifest, age_days):
        d = os.path.join(self.dir, "backups", name)
        os.makedirs(d)
        man = os.path.join(d, "manifest.json")
        with open(man, "w") as f:
            json.dump(manifest, f)
        t = self.now - age_days * DAY
        os.utime(man, (t, t))
        return d

    def test_rules(self):
        live = self.backup("1-live", {"action": "connect", "agent": "claude-code"}, 200)
        with open(os.path.join(self.dir, "connected.json"), "w") as f:
            json.dump({"agents": {"claude-code": {"backup": live, "changes": []}}}, f)
        old = self.backup("2-old", {"action": "connect", "agent": "codex"}, 100)
        done = self.backup("3-done", {"action": "disconnect", "agent": "codex", "results": ["restored"]}, 100)
        partly = self.backup("4-partly", {"action": "disconnect", "agent": "x", "results": ["restored", "partly"]},
                             100)
        unknown = self.backup("5-unknown", {"action": "disconnect", "agent": "y"}, 100)
        recent = self.backup("6-recent", {"action": "connect", "agent": "z"}, 10)
        os.makedirs(os.path.join(self.dir, "backups", "updates"))         # the update copies: not ours here
        self.assertEqual(connect.expire_backups(self.dir, now=self.now), 2)
        left = set(os.listdir(os.path.join(self.dir, "backups")))
        self.assertEqual(left, {os.path.basename(p) for p in (live, partly, unknown, recent)} | {"updates"})
        self.assertFalse(os.path.exists(old) or os.path.exists(done))

    def test_connect_backup_of_a_partly_undone_disconnect_is_kept(self):
        # Disconnect undoes from its record, so the program's original files are only in the Connect backup
        orig = self.backup("1-conn", {"action": "connect", "agent": "codex", "time": "1"}, 200)
        part = self.backup("2-disc", {"action": "disconnect", "agent": "codex", "connected_at": "1",
                                      "results": ["changed"]}, 100)
        other = self.backup("3-conn", {"action": "connect", "agent": "codex", "time": "3"}, 200)
        done = self.backup("4-disc", {"action": "disconnect", "agent": "codex", "connected_at": "3",
                                      "results": ["restored"]}, 100)
        with open(os.path.join(self.dir, "connected.json"), "w") as f:
            json.dump({"agents": {}}, f)
        self.assertEqual(connect.expire_backups(self.dir, now=self.now), 2)
        self.assertTrue(os.path.exists(orig) and os.path.exists(part))
        self.assertFalse(os.path.exists(other) or os.path.exists(done))

    def test_connect_backup_counts_from_its_disconnect(self):
        # connected 200 days ago, disconnected (everything put back) 5 days ago: kept for 85 more days
        orig = self.backup("1-conn", {"action": "connect", "agent": "codex", "time": "1"}, 200)
        disc = self.backup("2-disc", {"action": "disconnect", "agent": "codex", "connected_at": "1",
                                      "results": ["restored"]}, 5)
        with open(os.path.join(self.dir, "connected.json"), "w") as f:
            json.dump({"agents": {}}, f)
        self.assertEqual(connect.expire_backups(self.dir, now=self.now), 0)
        self.assertTrue(os.path.exists(orig) and os.path.exists(disc))
        self.assertEqual(connect.expire_backups(self.dir, now=self.now + 86 * DAY), 2)

    def test_unreadable_list_deletes_nothing(self):
        self.backup("1-old", {"action": "connect"}, 200)
        with open(os.path.join(self.dir, "connected.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(connect.expire_backups(self.dir, now=self.now), 0)


if __name__ == "__main__":
    unittest.main()
