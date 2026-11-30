# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import json
import os
from unittest import mock
import sys
import sqlite3
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config
from gw.proxy import REGISTRY, STORE, make_app as proxy_app
from gw.registry import Registry, RegistryError
from gw.vault import Vault, check_password, hash_password

BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
REAL_KEY = "fake-provider-key-ABCD"   # the fake provider accepts keys starting "fake-"


class VaultTest(unittest.TestCase):
    # where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
    # since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_label_is_plain_english(self):
        v = Vault(os.path.join(tempfile.mkdtemp(), "k"))
        self.assertIn("a file only this account can read", v.label())
        v.store = "os"
        for plat, name in (("win32", "Windows Credential Manager"), ("darwin", "the macOS Keychain"),
                           ("linux", "the Secret Service keyring")):
            with mock.patch.object(sys, "platform", plat):
                self.assertEqual(v.label(), name)

    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_encryption_and_password(self):
        d = tempfile.mkdtemp()
        v = Vault(os.path.join(d, "k"))
        blob = v.encrypt("sk-secret")
        self.assertNotIn(b"sk-secret", blob)
        self.assertEqual(Vault(os.path.join(d, "k")).decrypt(blob), "sk-secret")
        with self.assertRaises(ValueError):
            Vault(os.path.join(d, "other")).decrypt(blob)
        if os.name == "posix":
            self.assertEqual(os.stat(os.path.join(d, "k")).st_mode & 0o777, 0o600)
        h = hash_password("hunter2!")
        self.assertTrue(check_password("hunter2!", h))
        self.assertFalse(check_password("hunter3!", h))


class RegistryProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        self.up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "r.db")
        cfg = config.Config(db=self.db, upstreams={"openai": "http://127.0.0.1:1", "anthropic": "http://127.0.0.1:1"},
                            trim=True, loop_detect=True)
        cfg.allow_subscriptions = True   # these tests exercise subscription connections
        self.app = proxy_app(cfg)
        self.reg: Registry = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        cid = self.reg.add_connection("Claude API", "api", "anthropic", self.up, api_key=REAL_KEY)
        self.aid, self.token = self.reg.add_agent("initech", "eng", "bot", cid, {"max_tokens_per_hour": 10_000})
        sid = self.reg.add_connection("Claude Max", "subscription", "anthropic", self.up, plan="Max")
        self.sub_aid, sub_token = self.reg.add_agent("initech", "eng", "cc", sid)
        self.assertIsNone(sub_token)

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def post(self, path="/v1/messages", key=None, body=BODY, extra=None):
        h = {"anthropic-version": "2023-06-01", **(extra or {})}
        if key:
            h["x-api-key"] = key
        r = await self.client.post(path, json=body, headers=h)
        return r, json.loads(await r.read())

    def rows(self, sql):
        self.app[STORE].flush()
        return sqlite3.connect(self.db).execute(sql).fetchall()

    async def test_token_agent_gets_real_key_injected(self):
        r, data = await self.post(key=self.token)
        self.assertEqual(r.status, 200, data)   # fake rejects anything not starting "fake-": the gw token never got there
        (tenant, team, agent, billing), = self.rows("SELECT tenant, team, agent, billing FROM requests")
        self.assertEqual((tenant, team, agent, billing), ("initech", "eng", "bot", "api"))
        with open(self.db, "rb") as f:
            raw = f.read()
        self.assertNotIn(REAL_KEY.encode(), raw)      # stored encrypted
        self.assertNotIn(self.token.encode(), raw)    # only its hash is stored

    async def test_path_route_never_gets_the_stored_key(self):
        # naming a registered agent in the path (no token) must not borrow its stored provider key
        for key in (None, "not-a-gw-token"):
            r, data = await self.post("/a/initech/bot/v1/messages", key=key)
            self.assertEqual(r.status, 401, data)    # the fake refused: no stored key was injected

    async def test_revoke_and_disable(self):
        new = self.reg.rotate_token(self.aid)
        r, _ = await self.post(key=self.token)
        self.assertEqual(r.status, 401)
        self.assertEqual((await self.post(key=new))[0].status, 200)
        self.reg.update_agent(self.aid, enabled=False)
        self.assertEqual((await self.post(key=new))[0].status, 403)

    async def test_final_identity_refusals_say_dont_retry(self):
        # Claude Code (2.1.295) retried an unknown-token 401 ten times over three minutes without this header
        r, _ = await self.post(key="gw-not-a-real-token")
        self.assertEqual((r.status, r.headers.get("x-should-retry")), (401, "false"))
        self.reg.update_agent(self.aid, enabled=False)
        r, _ = await self.post(key=self.token)
        self.assertEqual((r.status, r.headers.get("x-should-retry")), (403, "false"))

    async def test_agent_limits_come_from_registry(self):
        self.reg.update_agent(self.aid, settings={"on_limit": "block", "allowed_models": ["claude-haiku-4-5"]})
        self.assertEqual((await self.post(key=self.token))[0].status, 403)

    async def test_subscription_switch_is_live_and_refusals_say_how(self):
        """The dashboard switch turns pass-through off and on without a restart; a refusal is logged with its
        reason and tells the user where to switch it on (the initech's Sandbox test, #15 and #20g)."""
        cc = {"User-Agent": "claude-cli/2.1.286 (external, sdk-cli)", "x-app": "cli"}
        self.reg.set_subscriptions(False)
        r, data = await self.post("/a/initech/cc/v1/messages", key="fake-users-own-login", extra=cc)
        self.assertEqual(r.status, 403, data)
        self.assertIn("Subscription pass-through", data["error"]["message"])
        self.assertIn("/#connections", data["error"]["message"])
        (rules, err), = self.rows("SELECT rules, error FROM requests")
        self.assertIn("blocked:subscriptions_off", rules)
        self.assertIn("pass-through is off", err)
        self.reg.set_subscriptions(True)
        r, data = await self.post("/a/initech/cc/v1/messages", key="fake-users-own-login", extra=cc)
        self.assertEqual(r.status, 200, data)

    async def test_build_without_subscriptions_refuses_them(self):
        from gw import features
        cc = {"User-Agent": "claude-cli/2.1.286 (external, sdk-cli)", "x-app": "cli"}
        features.SUBSCRIPTIONS = False
        try:
            r, data = await self.post("/a/initech/cc/v1/messages", key="fake-users-own-login", extra=cc)
            self.assertEqual(r.status, 403, data)
            self.assertIn("Function Awaiting Providers' Approval. Use an API key for now", data["error"]["message"])
            with self.assertRaises(RegistryError):
                self.reg.set_subscriptions(True)
        finally:
            features.SUBSCRIPTIONS = True

    async def test_subscription_agent_keeps_own_login(self):
        r, data = await self.post("/a/initech/cc/v1/messages", key="fake-users-own-login")
        self.assertEqual(r.status, 403, data)          # sign-in logins: Claude Code only (the initech's beta rule)
        r, data = await self.post("/a/initech/cc/v1/messages", key="fake-users-own-login",
                                  extra={"User-Agent": "claude-cli/2.1.286 (external, sdk-cli)", "x-app": "cli"})
        self.assertEqual(r.status, 200, data)
        (agent, billing, status, rules), (_, _, ok, _) = self.rows("SELECT agent, billing, status, rules FROM requests ORDER BY id")
        self.assertEqual((agent, billing, status, ok), ("cc", "subscription", 403, 200))
        self.assertIn("blocked:subscription_client", rules)      # the refusal is logged with its reason
        r, data = await self.post("/a/initech/cc/v1/messages", key=self.reg.rotate_token(self.sub_aid))
        self.assertEqual(r.status, 400)
        self.assertIn("subscription", data["error"]["message"])

    async def test_wrong_format_for_connection(self):
        r, data = await self.post("/v1/chat/completions", body={"model": "gpt-5", "messages": []},
                                  extra={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(r.status, 400)

    async def test_mode_off_is_plain_passthrough(self):
        # watch only (initech, Nov 13): never refused, but what an armed Warden would have refused is flagged
        self.reg.update_agent(self.aid, settings={"on_limit": "block", "allowed_models": ["nothing"]})
        self.reg.set_mode("off")
        r, _ = await self.post(key=self.token)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.rows("SELECT rules FROM requests"),
                         [("mode_off,watch_stop:model_not_allowed,limit_warn:model_not_allowed",)])

    def test_validation(self):
        with self.assertRaises(RegistryError):
            self.reg.add_connection("x", "api", "anthropic", self.up)          # no key
        with self.assertRaises(RegistryError):
            self.reg.add_agent("initech", "eng", "bad name", None)
        with self.assertRaises(RegistryError):
            self.reg.add_agent("initech", "eng", "x", None, {"on_limit": "explode"})
        with self.assertRaises(RegistryError):
            self.reg.delete_connection(self.reg.connections()[0].id)          # still used


if __name__ == "__main__":
    unittest.main()


class ConfigLimitsKeptTest(unittest.IsolatedAsyncioTestCase):
    """Registering an agent in the dashboard must not silently drop the config file's limits for it
    (dashboard write API review, 2026-10-07): before, the registered agent's settings replaced them."""

    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "r.db")
        cfg = config.Config(db=self.db, upstreams={"openai": "http://127.0.0.1:1", "anthropic": "http://127.0.0.1:1"},
                            # one request's whole reservation (~128 tokens) fits, two don't: one that alone may
                            # pass a stop-mode limit is refused outright (audit F-001)
                            agents={"initech/*": config.AgentCfg(on_limit="block", max_tokens_per_hour=150)})
        self.app = proxy_app(cfg)
        self.reg: Registry = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.cid = self.reg.add_connection("Claude API", "api", "anthropic", up, api_key=REAL_KEY)

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def statuses(self, token, n=2):
        out = []
        for _ in range(n):
            r = await self.client.post("/v1/messages", json=BODY,
                                       headers={"anthropic-version": "2023-06-01", "x-api-key": token})
            await r.read()
            out.append(r.status)
            self.app[STORE].flush()
        return out

    async def test_config_limit_applies_to_a_registered_agent(self):
        _, token = self.reg.add_agent("initech", "default", "unattended", self.cid, {"on_limit": "warn"})
        self.assertEqual(await self.statuses(token), [200, 429])   # config's block + 150 tokens/h kept

    async def test_dashboard_value_wins_where_it_sets_one(self):
        _, token = self.reg.add_agent("initech", "default", "big", self.cid, {"max_tokens_per_hour": 1_000_000})
        self.assertEqual(await self.statuses(token), [200, 200])

    def test_merge_rules(self):
        base = config.AgentCfg(on_limit="block", max_usd_per_day=1.0, routing="always", loop_threshold=4)
        aid, _ = self.reg.add_agent("initech", "default", "m", self.cid, {"max_usd_per_day": 3.0})
        ac = self.reg.agent(aid).cfg(base)
        self.assertEqual((ac.on_limit, ac.max_usd_per_day, ac.loop_threshold), ("block", 3.0, 4))
        self.assertEqual(ac.routing, "off")   # routing stays opt-in per agent in the dashboard
        self.assertIsNone(self.reg.agent(aid).cfg().max_tokens_per_hour)


class ChangeAndVersionTogetherTest(unittest.TestCase):
    """Other processes (the proxy) reload agents only when registry_version moves. The change and the bump were
    two commits: a bump refused after the change was saved (database locked past the busy timeout, full disk)
    left the proxy with its old copy for good: a disabled agent kept working, a rotated token's old value kept
    being accepted, while the dashboard showed the change."""

    class FailingBump:
        def __init__(self, c):
            self.c, self.fail = c, True

        def execute(self, sql, *a):
            if self.fail and sql.startswith("UPDATE registry_version"):
                raise sqlite3.OperationalError("database is locked")
            return self.c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self.c, name)

    def test_failed_bump_saves_nothing(self):
        d = tempfile.mkdtemp()
        path, v = os.path.join(d, "gw.db"), Vault(os.path.join(d, "k"))
        dash, proxy = Registry(path, v), Registry(path, v)
        cid = dash.add_connection("c", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        aid, token = dash.add_agent("t", "default", "bot", cid)
        self.assertTrue(proxy.by_token(token)[0].enabled)
        dash.db = self.FailingBump(dash.db)
        with self.assertRaises(sqlite3.OperationalError):
            dash.update_agent(aid, enabled=False)
        with self.assertRaises(sqlite3.OperationalError):
            dash.rotate_token(aid)
        with self.assertRaises(sqlite3.OperationalError):
            dash.update_connection(cid, api_key="fake-other-key-1234")
        dash.db.fail = False
        # what the dashboard shows is what the proxy uses: nothing was saved
        self.assertTrue(dash.agent(aid).enabled)
        self.assertEqual(dash.secret(cid), REAL_KEY)
        proxy._checked = 0.0
        self.assertTrue(proxy.by_token(token)[0].enabled)
        dash.update_agent(aid, enabled=False)
        proxy._checked = 0.0
        self.assertFalse(proxy.by_token(token)[0].enabled)


class TwoAdminsTest(unittest.TestCase):
    """Two dashboard sessions (or the dashboard and gw.admin) at once: a check made before the write lock was
    taken could be undone by the other session in between (probe round 34b)."""

    def setUp(self):
        d = tempfile.mkdtemp()
        path, v = os.path.join(d, "gw.db"), Vault(os.path.join(d, "k"))
        self.a, self.b = Registry(path, v), Registry(path, v)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)

    def between(self, other_admin):
        """Run other_admin() right after self.a's first connection() lookup (its check), before its write."""
        real, done = self.a.connection, []

        def connection(cid):
            c = real(cid)
            if not done:
                done.append(1)
                other_admin()
            return c
        return mock.patch.object(self.a, "connection", side_effect=connection)

    def test_agent_never_saved_on_a_just_deleted_connection(self):
        keep = self.a.add_connection("keep", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        gone = self.a.add_connection("gone", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        aid, _ = self.a.add_agent("t", "default", "bot", keep)
        with self.between(lambda: self.b.delete_connection(gone)):
            with self.assertRaisesRegex(RegistryError, "just deleted"):
                self.a.update_agent(aid, connection_id=gone)
        self.assertEqual(self.a.agent(aid).connection_id, keep)
        spare = self.a.add_connection("spare", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        with self.between(lambda: self.b.delete_connection(spare)):
            with self.assertRaisesRegex(RegistryError, "just deleted"):
                self.a.add_agent("t", "default", "bot2", spare)
        self.assertEqual([a.name for a in self.a.agents()], ["bot"])

    def test_key_saved_meanwhile_never_follows_an_address_change(self):
        cid = self.a.add_connection("c", "api", "openai_compatible", "http://127.0.0.1:9")    # no key yet
        with self.between(lambda: self.b.update_connection(cid, api_key=REAL_KEY)):
            with self.assertRaisesRegex(RegistryError, "API key entered again"):
                self.a.update_connection(cid, base_url="http://10.0.0.5:9")
        c = self.a.connection(cid)
        self.assertEqual((c.base_url, c.has_key), ("http://127.0.0.1:9", True))


class NumbersNeverReusedTest(unittest.TestCase):
    """A deleted agent's or connection's number is never given to a new one. With reuse, a second dashboard (another
    tab or computer) still showing the deleted agent acted on the new one under the old row: its New token, Turn
    off or Delete reached an agent the person never picked (SQLite gives a freed highest id out again)."""

    def setUp(self):
        d = tempfile.mkdtemp()
        path, v = os.path.join(d, "gw.db"), Vault(os.path.join(d, "k"))
        self.a, self.b = Registry(path, v), Registry(path, v)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        self.path, self.v = path, v

    def test_agent_number_not_reused_after_delete(self):
        first, _ = self.a.add_agent("initech", "t", "first", None)
        old, _ = self.a.add_agent("initech", "t", "old", None)
        stale = old                                         # what the other tab still shows
        self.a.delete_agent(old)
        new, _ = self.a.add_agent("initech", "t", "new", None)
        self.assertNotEqual(new, old)
        self.assertGreater(new, old)
        self.assertIsNone(self.b.agent(stale))              # the stale row's actions find nothing
        with self.assertRaises(Exception):
            self.b.rotate_token(stale)
        self.assertEqual(self.b.agent(new).name, "new")
        self.assertEqual(self.b.agent(first).name, "first")

    def test_every_number_ever_given_stays_used(self):
        ids = [self.a.add_agent("initech", "t", f"a{i}", None)[0] for i in range(3)]
        for i in ids:
            self.a.delete_agent(i)                          # an empty table: SQLite would start at 1 again
        again, _ = self.b.add_agent("initech", "t", "again", None)    # the other dashboard, its own connection
        self.assertGreater(again, max(ids))
        self.a.close()
        r = Registry(self.path, self.v)                     # and after a restart
        self.addCleanup(r.close)
        r.delete_agent(again)
        self.assertGreater(r.add_agent("initech", "t", "later", None)[0], again)

    def test_connection_number_not_reused_after_delete(self):
        c1 = self.a.add_connection("c1", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        c2 = self.a.add_connection("c2", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        self.a.delete_connection(c2)
        c3 = self.b.add_connection("c3", "api", "anthropic", "http://127.0.0.1:9", api_key=REAL_KEY)
        self.assertGreater(c3, c2)
        self.assertIsNone(self.a.connection(c2))
        self.assertEqual(self.a.connection(c1).name, "c1")

    def test_old_data_folder_keeps_counting_from_its_highest(self):
        """A folder from before this change has no remembered number: the next one follows the highest in use."""
        x, _ = self.a.add_agent("initech", "t", "x", None)
        self.a.db.execute("DELETE FROM ui_settings WHERE key LIKE 'last_id_%'")
        y, _ = self.a.add_agent("initech", "t", "y", None)
        self.assertEqual(y, x + 1)
