# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Behaviour that had no unit test: the admission fallback's budget holds, the shared admission process's HTTP
endpoints, ticket bookkeeping, registry edits, key storage, the log writer, and config checks."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.admission import Admission, AdmissionClient, make_admission_app
from gw.registry import Registry, RegistryError
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault, check_password, hash_password
from tests import uiauth
from tests.waits import async_until

H = {"X-GW-UI": "1"}
SECRET = {"X-GW-Admission": "x"}   # the raw secret: no longer accepted (calls are signed, see signed())


def signed(method, path, body=None):
    """Headers and body of a call signed like AdmissionClient's, for the secret "x"."""
    from gw.admission import channel_key, sign_call
    data = b"" if body is None else json.dumps(body).encode()
    h = {"X-GW-Admission": sign_call(channel_key("x", "admission"), method, path, data)[0]}
    if body is not None:
        h["Content-Type"] = "application/json"
    return h, data


class AdmissionGapsTest(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_budget_holds_reserve_release_renew(self):
        """While the shared process is down, budget holds work per proxy: a negative id, refused once the share of
        what's left is held, freed by its release, renewed locally."""
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient("http://127.0.0.1:9", "x", s, share=0.5)     # nothing listens on port 9
            scopes = {"agent:initech:a:day": {"usd": 0.10, "tokens": None}}       # share: $0.05
            self.assertFalse((await c.reserve(scopes, 0.06, 10))["ok"])     # doesn't fit in the $0.05 share
            r1 = await c.reserve(scopes, 0.04, 10)
            self.assertTrue(r1["ok"])
            self.assertLess(r1["reservation"], 0)
            self.assertTrue(c.down)
            self.assertFalse((await c.reserve(scopes, 0.02, 10))["ok"])     # $0.04 held + $0.02 > $0.05
            self.assertIs(await c.renew(r1["reservation"], r1["scopes"]), True)
            await c.release(r1["reservation"], r1["scopes"], 0.0, 0)          # finished, cost nothing
            self.assertEqual(dict(c.local.inflight), {})
            self.assertIs(await c.renew(r1["reservation"], r1["scopes"]), False)
            self.assertTrue((await c.reserve(scopes, 0.01, 10))["ok"])

    async def test_settle_and_limits_reach_the_shared_process(self):
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        h = {"gw-req-limit": "100", "gw-req-left": "40"}
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s, share=0.5)
            r = await c.admit("acct", "A", 100)
            self.assertGreater(r["ticket"], 0)
            self.assertIn(r["ticket"], adm.tickets)
            await c.note_limits("acct", h)
            self.assertEqual(adm.accounts["acct"].rpm, 100)
            self.assertEqual(c.local.accounts["acct"].rpm, 50)               # the fallback learns its share too
            await c.settle(r["ticket"], 80, h, "acct")
            # sent at the end of this loop tick, or with the next admit (test_settles_ride_on_the_next_admit)
            self.assertTrue(await async_until(lambda: r["ticket"] not in adm.tickets))   # settled in the shared process
            self.assertAlmostEqual(c.local.accounts["acct"].req, 20, delta=0.5)   # fallback in step: half of 40
            self.assertEqual(c.last_seen["acct"], h)
            self.assertFalse(c.down)

    async def test_settles_ride_on_the_next_admit(self):
        """One call per request (S01, Oct 22): a settle goes with an admit sent in the same loop tick,
        applied before that admit is decided; with no admit in that tick they go together in one call."""
        adm = Admission()
        app = make_admission_app(adm, "x")
        calls = []

        @web.middleware
        async def count(request, handler):
            if request.path != "/hello":        # "this proxy is there", sent when it has nothing else to send
                calls.append(request.path)
            return await handler(request)
        app.middlewares.append(count)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
            tickets = [(await c.admit("acct", "A", 100))["ticket"] for _ in range(3)]
            calls.clear()
            for t in tickets[:2]:
                await c.settle(t, 50)
            seen = []
            real_settle = adm.settle
            adm.settle = lambda *x, **k: (seen.append(x[0]), real_settle(*x, **k))[1]
            real_admit = adm.admit

            async def admit(*x, **k):
                seen.append("admit")
                return await real_admit(*x, **k)
            adm.admit = admit
            t4 = (await c.admit("acct", "A", 100))["ticket"]
            self.assertEqual(calls, ["/admit"])                              # both settles went with it
            self.assertEqual(seen, [tickets[0], tickets[1], "admit"])        # in order, before the admit
            calls.clear()
            await c.settle(tickets[2], 50)
            await c.settle(t4, 50)
            self.assertTrue(await async_until(lambda: not adm.tickets))
            self.assertEqual(calls, ["/settle"])                             # no admit came: one call for both

    async def test_settles_carried_by_a_failed_admit_are_sent_again(self):
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
            t = (await c.admit("acct", "A", 100))["ticket"]
            await c.settle(t, 50)
            real = c._call

            async def broken(method, path, body, timeout):
                if path == "/admit":
                    raise aiohttp.ClientConnectionError("gone")
                return await real(method, path, body, timeout)
            c._call = broken
            r = await c.admit("acct", "A", 100)                             # the fallback admits it
            self.assertLess(r["ticket"], 0)
            self.assertTrue(c.down)
            self.assertIn(t, adm.tickets)                                    # not applied...
            self.assertEqual([p for p, _ in c._unsent], ["/settle"])         # ...kept for when it answers
            c._call = real
            self.assertTrue(await async_until(lambda: not c.down, timeout=10))
            self.assertNotIn(t, adm.tickets)
            c.close()

    async def test_restarted_process_gets_the_latest_limits_and_queued_settles(self):
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
            t = (await c.admit("acct", "A", 100))["ticket"]
            c._mark_down()
            await c.settle(t, 50, {"gw-req-limit": "120", "gw-req-left": "100"}, "acct")
            self.assertIn(t, adm.tickets)                                    # not sent yet
            for _ in range(100):
                if not c.down:
                    break
                await asyncio.sleep(0.1)
            self.assertFalse(c.down)
            self.assertEqual(adm.accounts["acct"].rpm, 120)                 # /limits re-sent on reconnect
            self.assertNotIn(t, adm.tickets)                                # the queued settle was delivered
            self.assertEqual(len(c._unsent), 0)

    async def test_endpoints_need_the_secret_and_stats_show_queues(self):
        adm = Admission(max_wait_s=5)
        adm.note_limits("acct", {"gw-req-limit": "60"})
        adm.accounts["acct"].req = 0.0
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        base = f"http://127.0.0.1:{srv.port}"
        async with aiohttp.ClientSession() as s:
            for path in ("/admit", "/settle", "/limits", "/reserve", "/release", "/renew"):
                async with s.post(base + path, json={}, headers={"X-GW-Admission": "wrong"}) as r:
                    self.assertEqual(r.status, 403, path)
            async with s.get(base + "/stats", headers={"X-GW-Admission": "wrong"}) as r:
                self.assertEqual(r.status, 403)
            waiting = asyncio.ensure_future(adm.admit("acct", "B", 10))
            self.assertTrue(await async_until(lambda: len(adm.accounts["acct"].queues.get("B") or ()) == 1))
            async with s.get(base + "/stats", headers=signed("GET", "/stats")[0]) as r:
                st = (await r.json())["acct"]
            self.assertEqual(st["rpm"], 60)
            self.assertEqual(st["queued"], {"B": 1})
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting

    async def test_proxy_hanging_up_gives_up_its_place_in_the_queue(self):
        """A queued /admit whose proxy went away must not keep its place (or later take a slot nobody uses)."""
        adm = Admission(max_wait_s=30)
        adm.note_limits("acct", {"gw-req-limit": "60"})
        adm.accounts["acct"].req = 0.0
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            async def call():
                h, data = signed("POST", "/admit", {"account": "acct", "team": "A", "tokens": 10})
                async with s.post(f"http://127.0.0.1:{srv.port}/admit", headers=h, data=data) as r:
                    await r.read()
            task = asyncio.ensure_future(call())
            await asyncio.sleep(0.8)                       # queued, heartbeats not yet due
            q = adm.accounts["acct"].queues.get("A")
            self.assertEqual(len(q), 1)
            self.assertFalse(q[0][0].done())
            task.cancel()                                  # the proxy goes away
            with self.assertRaises(asyncio.CancelledError):
                await task
        for _ in range(100):
            q = adm.accounts["acct"].queues.get("A")
            if not q or all(f.done() for f, _, _ in q):
                break
            await asyncio.sleep(0.1)
        q = adm.accounts["acct"].queues.get("A")
        self.assertTrue(not q or all(f.cancelled() for f, _, _ in q))
        self.assertEqual(adm.accounts["acct"].admitted_by_team.get("A", 0), 0)

    async def test_settle_twice_credits_once_and_unknown_ticket_is_ignored(self):
        adm = Admission()
        adm.note_limits("x", {"gw-tok-limit": "100000"})
        acc = adm.accounts["x"]
        t = (await adm.admit("x", "A", 1000))["ticket"]
        before = acc.tok
        adm.settle(t, 400)
        self.assertAlmostEqual(acc.tok, before + 600, delta=50)
        adm.settle(t, 0)                                   # a replayed settle: no second credit
        adm.settle(123, 0)                                 # a ticket this process never gave
        self.assertAlmostEqual(acc.tok, before + 600, delta=50)
        self.assertEqual(acc.pending_tok, 0)

    async def test_lost_replies_dont_grow_the_ticket_map(self):
        adm = Admission(window=0.001)
        adm.accounts["x"].no_limits = True                 # never gated: every admit is immediate
        for _ in range(6000):
            await adm.admit("x", "A", 1)                   # never settled (replies lost)
        self.assertLessEqual(len(adm.tickets), 4096 + 1024 + 1)


class RegistryGapsTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.reg = Registry(os.path.join(self.d, "r.db"), Vault(os.path.join(self.d, "k")))

    # where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
    # since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_check_secrets_detects_a_wrong_master_key(self):
        self.reg.add_connection("one", "api", "openai", "http://127.0.0.1:9", "fake-key-123456")
        self.reg.add_connection("sub", "subscription", "openai", "http://127.0.0.1:9")
        self.assertEqual(self.reg.check_secrets(), 1)
        other = Registry(os.path.join(self.d, "r.db"), Vault(os.path.join(self.d, "other-key")))
        with self.assertRaises(ValueError):
            other.check_secrets()

    def test_renaming_a_connection_to_a_taken_or_empty_name_is_refused(self):
        a = self.reg.add_connection("one", "subscription", "openai", "http://127.0.0.1:9")
        self.reg.add_connection("two", "subscription", "openai", "http://127.0.0.1:9")
        with self.assertRaises(RegistryError):
            self.reg.update_connection(a, name="two")
        with self.assertRaises(RegistryError):
            self.reg.update_connection(a, name="  ")
        self.reg.update_connection(a, name="uno", plan="max", notes="n")
        c = self.reg.connection(a)
        self.assertEqual((c.name, c.plan, c.notes), ("uno", "max", "n"))
        self.reg.update_connection(a, plan="", notes="")
        self.assertEqual((self.reg.connection(a).plan, self.reg.connection(a).notes), (None, None))

    def test_key_cannot_be_stored_on_a_subscription_and_unknown_connection(self):
        a = self.reg.add_connection("sub", "subscription", "openai", "http://127.0.0.1:9")
        with self.assertRaises(RegistryError):
            self.reg.update_connection(a, api_key="fake-key-123456")
        self.assertIsNone(self.reg.secret(a))
        with self.assertRaises(RegistryError):
            self.reg.update_connection(999, name="x")

    def test_delete_unused_connection(self):
        a = self.reg.add_connection("one", "subscription", "openai", "http://127.0.0.1:9")
        self.reg.delete_connection(a)
        self.assertIsNone(self.reg.connection(a))

    def test_agent_edits_are_checked_and_seen_by_the_proxy_lookup(self):
        c1 = self.reg.add_connection("one", "api", "openai", "http://127.0.0.1:9", "fake-key-123456")
        c2 = self.reg.add_connection("two", "api", "openai", "http://127.0.0.1:8", "fake-key-654321")
        aid, tok = self.reg.add_agent("initech", "t1", "bot", c1, {"max_usd_per_day": 5})
        self.assertEqual(self.reg.by_token(tok)[1].id, c1)
        for bad in ({"connection_id": 999}, {"color": "red"}, {"display_name": "x" * 41}, {"job_label": "x" * 31}, {"job_label": 3}, {"team": "a b"},
                    {"settings": {"max_usd_per_dya": 1}}, {"settings": {"max_usd_per_day": "5usd"}}):
            with self.assertRaises(RegistryError, msg=bad):
                self.reg.update_agent(aid, **bad)
        with self.assertRaises(RegistryError):
            self.reg.update_agent(999, notes="x")
        with self.assertRaises(RegistryError):
            self.reg.rotate_token(999)
        self.reg.update_agent(aid, team="", connection_id=c2, color="#3a7bd5", display_name=" Bot ",
                              notes="hi", settings={"max_usd_per_day": "", "max_tokens_per_day": 1000})
        a, c = self.reg.by_token(tok)                       # the proxy's cached lookup sees it at once
        self.assertEqual((a.team, c.id, a.color, a.display_name, a.notes), ("default", c2, "#3a7bd5", "Bot", "hi"))
        self.assertEqual(a.settings, {"max_tokens_per_day": 1000})        # a blank value clears the limit
        self.reg.update_agent(aid, color="", notes="")
        self.assertEqual((self.reg.agent(aid).color, self.reg.agent(aid).notes), (None, None))

    def test_add_agent_checks(self):
        with self.assertRaises(RegistryError):
            self.reg.add_agent("initech", "t", "bot", 999)
        self.reg.add_agent("initech", "t", "bot", None)
        with self.assertRaises(RegistryError):
            self.reg.add_agent("initech", "t", "bot", None)
        with self.assertRaises(RegistryError):
            self.reg.set_mode("maybe")
        for bad in (("", "api", "openai"), ("n", "lease", "openai"), ("n", "api", "nope")):
            with self.assertRaises(RegistryError):
                self.reg.add_connection(*bad, "http://127.0.0.1:9", "fake-key-123456")
        with self.assertRaises(RegistryError):
            self.reg.add_connection("n", "api", "openai", "ftp://127.0.0.1:9", "fake-key-123456")


class VaultGapsTest(unittest.TestCase):
    def test_env_master_key_wins_and_missing_key_is_not_replaced(self):
        from cryptography.fernet import Fernet
        d = tempfile.mkdtemp()
        key = Fernet.generate_key().decode()
        with mock.patch.dict(os.environ, {"GW_MASTER_KEY": key}):
            v = Vault(os.path.join(d, "k"))
            self.assertEqual(v.store, "env")
            blob = v.encrypt("fake-secret")
            self.assertFalse(os.path.exists(os.path.join(d, "k")))     # no key file written
        self.assertEqual(Fernet(key.encode()).decrypt(blob), b"fake-secret")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GW_MASTER_KEY", None)
            with self.assertRaises(RuntimeError):
                Vault(os.path.join(d, "missing"), create=False)    # a tool must not make a new, wrong key
            self.assertFalse(os.path.exists(os.path.join(d, "missing")))

    def test_malformed_password_hash_is_a_no(self):
        self.assertTrue(check_password("pw-123456", hash_password("pw-123456")))
        for stored in ("", "pbkdf2$x$y", "pbkdf2$abc$!!$!!"):
            self.assertFalse(check_password("pw-123456", stored))


class StoreGapsTest(unittest.TestCase):
    def test_failing_callback_doesnt_stop_the_log_writer(self):
        """The written-callback releases budget holds; one that raises must not stop later rows or callbacks."""
        s = Store(os.path.join(tempfile.mkdtemp(), "s.db"))
        got = []

        def bad(_):
            raise RuntimeError("boom")
        row = {"ts": time.time(), "tenant": "initech", "team": "t", "agent": "a", "job": "j", "model": "m",
               "status": 200, "input": 10, "output": 5, "cost_usd": 0.01}
        s.log(row, bad)
        s.flush()
        s.log(dict(row, job="j2"), got.append)
        s.flush()
        self.assertEqual(len(got), 1)
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)
        s.close()

    def test_cache_purge_and_prefix_sightings(self):
        s = Store(os.path.join(tempfile.mkdtemp(), "s.db"))
        s.cache_put("initech", "k1", "old", 0.1, 100.0)
        s.cache_put("initech", "k2", "new", 0.1, 300.0)
        self.assertEqual(s.cache_purge(200.0), 1)
        self.assertIsNone(s.cache_get("initech", "k1", 50.0))
        self.assertEqual(s.cache_get("initech", "k2", 200.0), ("new", 0.1))
        self.assertIsNone(s.cache_get("other", "k2", 200.0))                 # per tenant
        self.assertFalse(s.seen_recently("initech", "p", 1000.0, 60))
        self.assertTrue(s.seen_recently("initech", "p", 1030.0, 60))
        self.assertFalse(s.seen_recently("bob", "p", 1030.0, 60))
        self.assertFalse(s.seen_recently("initech", "p", 1200.0, 60))
        s.close()

    def test_old_database_gets_per_minute_totals(self):
        """Upgrading from before per-minute totals: limit windows must include the last day's spend."""
        path = os.path.join(tempfile.mkdtemp(), "s.db")
        s = Store(path)
        now = time.time()
        s.log({"ts": now - 600, "tenant": "initech", "team": "t", "agent": "a", "job": "j", "model": "m",
               "status": 200, "input": 100, "cache_read": 0, "cache_write": 0, "output": 50,
               "cost_usd": 0.5})
        s.flush()
        s.db.execute("DELETE FROM usage_minute")
        s.db.execute("DELETE FROM tenant_minute")
        s.close()
        s = Store(path)
        self.assertEqual(s.db.execute("SELECT SUM(tokens), SUM(usd) FROM tenant_minute").fetchone(), (150, 0.5))
        self.assertEqual(s.db.execute("SELECT SUM(tokens) FROM usage_minute WHERE agent='a'").fetchone()[0], 150)
        s.close()


class ConfigGapsTest(unittest.TestCase):
    def load(self, text):
        p = os.path.join(tempfile.mkdtemp(), "c.toml")
        with open(p, "w") as f:
            f.write(text)
        return config.load(p)

    def test_team_weights_and_admission_settings(self):
        c = self.load('[teams."ops"]\nweight = 3\n[admission]\nmax_wait_s = 5\n')
        self.assertEqual(c.team_weights.get("ops"), 3.0)
        self.assertEqual(c.admission_max_wait_s, 5.0)

    def test_bad_values_are_errors(self):
        for text in ('[teams."ops"]\nweight = 0\n', '[teams]\nops = 2\n', '[server]\nkeep_days = -1\n',
                     '[server]\nport = 70000\n', '[agents."a"]\nmax_usd_per_dya = 1\n', '[agents]\na = 1\n',
                     '[rules.route_map]\nbig = 3\n', 'server = 1\n'):
            with self.assertRaises(ValueError, msg=text):
                self.load(text)


class UIGapsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        await uiauth.sign_up(self.c, self.cfg.db)

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, H)

    async def test_connection_rename_clash_is_a_clear_error(self):
        st, a = await self.j("POST", "/api/connections", {"name": "one", "kind": "api", "provider": "openai",
                                                         "base_url": "http://127.0.0.1:9", "api_key": "fake-k-123456"})
        self.assertEqual(st, 200)
        await self.j("POST", "/api/connections", {"name": "two", "kind": "api", "provider": "openai",
                                                  "base_url": "http://127.0.0.1:9", "api_key": "fake-k-654321"})
        st, body = await self.j("PATCH", f"/api/connections/{a['id']}", {"name": "two"})
        self.assertEqual(st, 400)                                      # was a 500
        self.assertIn("already exists", body["error"])
        self.assertEqual((await self.j("DELETE", f"/api/connections/{a['id']}"))[0], 200)

    async def test_subscriptions_switched_off_are_refused(self):
        self.cfg.allow_subscriptions = False
        st, body = await self.j("POST", "/api/connections", {"name": "s", "kind": "subscription",
                                                             "provider": "anthropic"})
        self.assertEqual(st, 400)
        self.assertIn("switched off", body["error"])
        self.assertEqual((await self.j("POST", "/api/connections", {"name": "s", "kind": "lease"}))[0], 400)

    async def test_agent_edit_rotate_delete(self):
        _, c = await self.j("POST", "/api/connections", {"name": "one", "kind": "api", "provider": "openai",
                                                         "base_url": "http://127.0.0.1:9", "api_key": "fake-k-123456"})
        _, a = await self.j("POST", "/api/agents", {"tenant": "initech", "team": "t", "name": "bot",
                                                    "connection_id": c["id"]})
        self.assertEqual((await self.j("PATCH", f"/api/agents/{a['id']}", {"enabled": False}))[0], 200)
        self.assertFalse(self.reg.agent(a["id"]).enabled)
        st, r = await self.j("POST", f"/api/agents/{a['id']}/rotate", {})
        self.assertEqual(st, 200)
        self.assertNotEqual(r["token"], a["token"])
        self.assertIsNone(self.reg.by_token(a["token"]))               # the old token stops working
        self.assertEqual((await self.j("DELETE", f"/api/agents/{a['id']}", {}))[0], 200)
        self.assertIsNone(self.reg.agent(a["id"]))
        self.assertEqual((await self.j("GET", f"/api/agents/{a['id']}/check"))[0], 400)

    async def test_wrong_current_password_is_throttled(self):
        from gw.ui import UI
        with mock.patch.object(UI, "LOGIN_FAILS_PER_ADDRESS", 2):
            for _ in range(2):
                st, _ = await self.j("POST", "/api/password", {"current": "nope-nope", "new": "brand-new-1"})
                self.assertEqual(st, 403)
            st, _ = await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "brand-new-1"})
        self.assertEqual(st, 429)                                      # even the right one waits now
        self.assertEqual((await self.j("POST", "/api/password", {"current": 1, "new": "x"}))[0], 400)


if __name__ == "__main__":
    unittest.main()


class NonTextAndNonFiniteTest(unittest.TestCase):
    """Review of the 12:54 shift: a number where a name belongs was a 500; NaN/Infinity limits were stored and
    made the agent list unreadable JSON for the dashboard."""

    def setUp(self):
        import tempfile as _t
        from gw.vault import Vault as _V
        d = _t.mkdtemp()
        self.reg = Registry(os.path.join(d, "r.db"), _V(os.path.join(d, "k")))

    def test_non_text_names_are_registry_errors(self):
        from gw.registry import RegistryError as RE
        with self.assertRaises(RE):
            self.reg.add_connection(5, "api", "anthropic", "http://127.0.0.1:9", "fake-k")
        cid = self.reg.add_connection("one", "api", "anthropic", "http://127.0.0.1:9", "fake-k")
        with self.assertRaises(RE):
            self.reg.update_connection(cid, name=5)
        with self.assertRaises(RE):
            self.reg.add_agent("t", "team", 7, cid)
        aid, _ = self.reg.add_agent("t", "team", "a", cid)
        with self.assertRaises(RE):
            self.reg.update_agent(aid, display_name=["x"])

    def test_non_finite_limits_refused(self):
        for v in (float("inf"), float("nan"), -1, 10 ** 400):   # 10**400: OverflowError in guard.remaining
            with self.subTest(v=v), self.assertRaises(ValueError):
                config.check_settings({"max_tokens_per_day": v}, "agent")
        self.assertEqual(config.check_settings({"max_tokens_per_day": 1e9}, "agent")["max_tokens_per_day"], 1e9)
