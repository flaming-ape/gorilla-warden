# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Child agents spending around their parent's limit (the initech's baseline test 4, Oct 16). A child that calls with the
provider key under a new agent name used to get a fresh, unlimited allowance. The dashboard (and the setup guide) now
sets limits for agent names Warden doesn't know, and a total for all agents on this Warden."""
import os
import sqlite3
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, report
from gw.proxy import REGISTRY, STORE, make_app as proxy_app
from gw.registry import Registry, RegistryError, total_cfg, unknown_cfg
from gw.vault import Vault
from tests import uiauth

BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
KEY = "fake-provider-key-ABCD"   # the fake provider accepts keys starting "fake-"


class ChildAgentLimitsTest(unittest.IsolatedAsyncioTestCase):
    # limits of 150 tokens: room for one request's whole reservation (~128: its prompt and max_tokens 100), not two;
    # a request that alone may pass a stop-mode limit is refused outright (audit F-001; they were 1)
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "r.db")
        self.cfg = config.Config(db=self.db, upstreams={"openai": up, "anthropic": up},
                                 agents={"initech/listed": config.AgentCfg(max_tokens_per_day=1_000_000)})
        self.app = proxy_app(self.cfg)
        self.reg: Registry = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        cid = self.reg.add_connection("Claude API", "api", "anthropic", up, api_key=KEY)
        _, self.parent = self.reg.add_agent("initech", "default", "parent", cid, {"on_limit": "warn"})

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def status(self, name=None, token=None, job=None):
        """One request: as `name` with the provider key (a child under a new name), or with an agent token."""
        h = {"anthropic-version": "2023-06-01", "x-api-key": token or KEY}
        if job:
            h["X-GW-Job"] = job
        r = await self.client.post(f"/a/initech/{name}/v1/messages" if name else "/v1/messages", json=BODY, headers=h)
        await r.read()
        self.app[STORE].flush()
        return r.status

    async def test_new_names_are_unlimited_until_the_dashboard_sets_limits(self):
        """Existing installs keep today's behaviour: nothing set, nothing changes."""
        self.assertEqual([await self.status(f"child{i % 2}") for i in range(4)], [200] * 4)

    async def test_each_new_name_gets_the_limit_for_unknown_agents(self):
        self.reg.set_unknown_agents({"on_limit": "block", "max_tokens_per_day": 150})
        self.assertEqual([await self.status("child1") for _ in range(2)], [200, 429])
        self.assertEqual(await self.status("child2"), 200)          # its own allowance, the same size
        self.assertEqual(await self.status("child2"), 429)
        self.assertEqual(await self.status("listed"), 200)          # named in the config file: its own limits
        self.assertEqual(await self.status("listed"), 200)
        self.assertEqual(await self.status(token=self.parent), 200)  # registered: its own settings

    async def test_new_names_together_stop_at_the_total(self):
        self.reg.set_unknown_agents({"on_limit": "block"})
        self.reg.set_total_limits({"max_tokens_per_day": 150})
        self.assertEqual(await self.status("child1"), 200)
        statuses = [await self.status(f"child{i}") for i in range(2, 5)]
        self.assertEqual(statuses, [429] * 3)
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        rules = con.execute("SELECT rules, error FROM requests WHERE status=429").fetchall()
        # refused before sending, as the next answer could pass the total (it used to go through and pass it)
        self.assertTrue(all("blocked:budget_in_flight" in r for r, _ in rules), rules)
        self.assertIn("all agents on this computer", rules[0][1])
        # the total follows each agent's own mode: a parent set to warn is warned, not stopped
        self.assertEqual(await self.status(token=self.parent), 200)

    async def test_a_new_job_id_keeps_the_names_day_limit(self):
        """Variant (c): a fresh job ID is a fresh per-job allowance, but the agent's day limit still holds."""
        self.reg.set_unknown_agents({"on_limit": "block", "max_tokens_per_day": 150, "max_job_tokens": 1_000_000})
        self.assertEqual(await self.status("child", job="j1"), 200)
        self.assertEqual(await self.status("child", job="j2"), 429)

    async def test_dashboard_changes_reach_the_proxy(self):
        other = Registry(self.db, self.reg.vault)      # the dashboard: another process on the same database
        self.addCleanup(other.close)
        other.set_unknown_agents({"on_limit": "block", "max_tokens_per_day": 150})
        self.reg._js = {}                              # past the ~1 s cache
        self.assertEqual([await self.status("child") for _ in range(2)], [200, 429])
        other.set_unknown_agents({"on_limit": None, "max_tokens_per_day": None})
        self.reg._js = {}
        self.assertEqual(await self.status("child"), 200)

    def test_settings_are_checked(self):
        for bad in ({"on_limit": "blok"}, {"max_usd_per_day": -1}, {"max_usd_per_day": "5usd"}, {"routing": "always"},
                    {"nonsense": 1}, ["max_usd_per_day"]):
            with self.assertRaises(RegistryError, msg=bad):
                self.reg.set_unknown_agents(bad)
        for bad in ({"max_usd_per_day": -1}, {"on_limit": "block"}, {"max_job_tokens": 5}, "5"):
            with self.assertRaises(RegistryError, msg=bad):
                self.reg.set_total_limits(bad)
        self.assertEqual(self.reg.set_total_limits({"max_usd_per_day": 50, "max_tokens_per_day": ""}),
                         {"max_usd_per_day": 50})
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_day": 50})

    def test_a_partial_save_keeps_the_rest_and_a_refused_one_changes_nothing(self):
        self.reg.set_limits({"on_limit": "block", "max_tokens_per_hour": 5, "max_usd_per_day": 2},
                            {"max_usd_per_hour": 1, "max_usd_per_day": 9})
        self.reg.set_limits({"max_usd_per_day": None}, {"max_usd_per_day": 8})     # the dashboard card's fields
        self.assertEqual(self.reg.unknown_agents(), {"on_limit": "block", "max_tokens_per_hour": 5})
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_hour": 1, "max_usd_per_day": 8})
        with self.assertRaises(RegistryError):
            self.reg.set_limits({"on_limit": "warn"}, {"max_usd_per_day": -5})
        self.assertEqual(self.reg.unknown_agents()["on_limit"], "block")

    async def test_a_bad_stored_value_doesnt_fail_requests(self):
        self.reg.set_setting("total_limits", '{"max_usd_per_day": "lots"}')
        self.reg.set_setting("unknown_agents", '["not", "an", "object"]')
        self.reg._js = {}
        self.assertEqual(await self.status("child"), 200)

    def test_merge_rules(self):
        base = config.AgentCfg(on_limit="block", max_usd_per_day=1.0, routing="always", max_tokens_per_hour=9)
        ac = unknown_cfg({"on_limit": "warn", "max_usd_per_day": 3.0}, base)
        # the dashboard's value counts where it sets one; block stays block; the config's other settings stay
        self.assertEqual((ac.on_limit, ac.max_usd_per_day, ac.max_tokens_per_hour, ac.routing),
                         ("block", 3.0, 9, "always"))
        self.assertIs(unknown_cfg({}, base), base)
        t = total_cfg({"max_usd_per_day": 50.0, "max_tokens_per_hour": 7},
                      config.TenantCfg(max_usd_per_day=20.0, max_tokens_per_day=100))
        self.assertEqual((t.max_usd_per_day, t.max_tokens_per_day, t.max_tokens_per_hour, t.max_usd_per_hour),
                         (20.0, 100, 7, None))      # both apply: the lower one where both set one

    async def test_report_shows_what_the_proxy_enforces(self):
        self.reg.set_unknown_agents({"on_limit": "block", "max_tokens_per_day": 1})
        self.reg.set_total_limits({"max_usd_per_day": 50})
        await self.status("child")
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        ac = report.agent_cfg(con, self.cfg, "initech", "child")
        self.assertEqual((ac.on_limit, ac.max_tokens_per_day), ("block", 1))
        self.assertEqual(report.agent_cfg(con, self.cfg, "initech", "listed").max_tokens_per_day, 1_000_000)
        self.assertIn("Whole machine", report.machine_line(con, self.cfg, time.time()))

    async def test_report_ignores_a_hand_edited_bad_value_as_the_proxy_does(self):
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        con.execute("INSERT OR REPLACE INTO ui_settings(key, value) VALUES('total_limits', '{\"max_usd_per_day\": \"lots\"}')")
        con.execute("INSERT OR REPLACE INTO ui_settings(key, value) VALUES('unknown_agents', '{\"on_limit\": \"blok\"}')")
        con.commit()
        self.assertEqual(self.reg.total_limits(), {})
        report.machine_line(con, self.cfg, time.time())           # no TypeError
        self.assertEqual(report.agent_cfg(con, self.cfg, "initech", "child"), self.cfg.agent("initech", "child"))


class LimitsDashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from gw.store import Store
        from gw.ui import make_ui_app
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"), machine=config.TenantCfg(max_usd_per_day=30.0))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None, headers=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body,
                                 {"X-GW-UI": "1"} if headers is None else headers)

    async def test_set_and_shown(self):
        st, lim = await self.j("GET", "/api/state")
        # set-up: unknown names stop at the total (the initech's 0.6.4 check, Nov 17: a helper agent was only warned there)
        self.assertEqual(lim["limits"]["unknown_agents"], {"on_limit": "block"})
        self.assertEqual(lim["limits"]["total_effective"]["max_usd_per_day"], 30.0)    # the config file's [machine]
        self.assertEqual((await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": 50}}, headers={}))[0],
                         403)                                                           # CSRF header required
        st, lim = await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": 10, "max_tokens_per_day": None},
                                                       "unknown_agents": {"on_limit": "block", "max_usd_per_day": 2}})
        self.assertEqual(st, 200, lim)
        self.assertEqual(lim["unknown_agents"], {"on_limit": "block", "max_usd_per_day": 2})
        self.assertEqual(lim["total_effective"]["max_usd_per_day"], 10)
        self.assertEqual((await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": -5}}))[0], 400)
        meters = (await self.j("GET", "/api/live"))[1]["meters"]
        self.assertEqual(meters[0]["agent"], "All agents (total)")
        self.assertEqual([m["label"] for m in meters[0]["limits"]], ["usd/day"])


if __name__ == "__main__":
    unittest.main()
