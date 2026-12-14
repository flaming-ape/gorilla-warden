# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Licensing prep (gw/limits.py): accurate active counts, one limit-check point, and the guarantee that a
limit can only ever refuse a NEW agent, never a running one. Plus: no outbound network calls in the core."""
import os
import re
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import limits
from gw.proxy import ENGINE, STORE
from tests import test_guard
from tests.test_guard import BODY, KEY

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class NewAgentLimitTest(unittest.IsolatedAsyncioTestCase):
    start, send, asyncTearDown = test_guard.GuardTest.start, test_guard.GuardTest.send, test_guard.GuardTest.asyncTearDown

    async def test_running_agents_are_never_cut_off(self):
        await self.start({})
        self.assertEqual((await self.send(agent="a")).status, 200)
        self.app[STORE].flush()
        self.app[ENGINE].limits = limits.Limits(max_agents=1, max_teams=1)   # now full
        self.assertEqual((await self.send(agent="a", clock=1001)).status, 200)          # running: unaffected
        r = await self.client.post("/t/initech/other-team/a/v1/messages", json=BODY,     # even under a new team tag
                                   headers={"x-api-key": KEY, "anthropic-version": "2023-06-01", "X-Test-Clock": "1002"})
        self.assertEqual(r.status, 200)
        r = await self.send(agent="b", clock=1003)                                       # new agent: refused
        self.assertEqual(r.status, 403)
        self.assertIn("Running agents are not affected", (await r.json())["error"]["message"])
        self.app[STORE].flush()
        self.assertEqual(self.app[STORE].active_counts(1010)[0], 1)                      # the refusal didn't count
        self.app[ENGINE].limits = limits.Limits(max_agents=0)                             # even a limit of zero
        self.assertEqual((await self.send(agent="a", clock=1004)).status, 200)

    async def test_running_agent_survives_restart_under_a_limit(self):
        await self.start({})
        self.assertEqual((await self.send(agent="a")).status, 200)
        self.app[STORE].flush()
        await self.client.close()
        from gw import config
        from gw.proxy import make_app
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": f"http://127.0.0.1:{self.fake.port}",
                                                                   "anthropic": f"http://127.0.0.1:{self.fake.port}"})
        self.app = make_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.app[ENGINE].limits = limits.Limits(max_agents=1)
        self.assertEqual((await self.send(agent="a", clock=1001)).status, 200)          # known from the log
        self.assertEqual((await self.send(agent="b", clock=1002)).status, 403)

    async def test_counts_use_a_30_day_window(self):
        await self.start({})
        st = self.app[STORE]
        now = time.time()
        st.db.execute("INSERT INTO agents_seen VALUES('initech','old','t1',?,?)", (now - 40 * 86400, now - 31 * 86400))
        st.db.execute("INSERT INTO agents_seen VALUES('initech','x','t1',?,?)", (now - 5 * 86400, now - 86400))
        st.db.execute("INSERT INTO agents_seen VALUES('initech','y','t2',?,?)", (now - 5 * 86400, now - 3600))
        self.assertEqual(st.active_counts(now), (2, 2))


class LatestTeamTest(unittest.TestCase):
    def test_an_older_row_written_late_does_not_move_the_agent_back_to_its_old_team(self):
        """Probe round 16: agents_seen took the team of whichever row was written last, so a row logged earlier but
        written later (another worker's batch, or rows held while the disk was full) put an agent that had moved
        to team b back in team a, and the active team count read 2 for one team."""
        import tempfile
        from gw.store import Store
        st = Store(os.path.join(tempfile.mkdtemp(), "s.db"))
        self.addCleanup(st.close)
        now = time.time()
        for ts, team, agent in ((now - 10, "b", "other"), (now - 5, "b", "bot"), (now - 50, "a", "bot")):
            st.log({"ts": ts, "tenant": "initech", "team": team, "agent": agent, "job": "-", "model": "m", "status": 200,
                    "input": 1, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0,
                    "baseline_usd": 0.0, "rules": "", "billing": "api"})
            st.flush()
        self.assertEqual(st.active_counts(now), (2, 1))
        self.assertTrue(st.team_active("initech", "b", now))
        self.assertFalse(st.team_active("initech", "a", now))


class DeletedAgentTest(unittest.TestCase):
    def test_deleting_an_agent_frees_its_place(self):
        import tempfile
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        db = os.path.join(d, "g.db")
        st = Store(db)
        self.addCleanup(st.close)
        reg = Registry(db, Vault(os.path.join(d, "k")))
        aid, _ = reg.add_agent("initech", "t1", "bot", None)
        now = time.time()
        st.db.execute("INSERT INTO agents_seen VALUES('initech','bot','t1',?,?)", (now - 60, now - 30))
        st.db.execute("INSERT INTO agents_seen VALUES('initech','other','t1',?,?)", (now - 60, now - 30))
        self.assertEqual(st.active_counts(now)[0], 2)
        reg.delete_agent(aid)
        self.assertEqual(st.active_counts(now)[0], 1)

    def test_a_deleted_agents_late_rows_dont_bring_it_back(self):
        """Nov 12 self-check (1,000 agents): requests a deleted agent had in flight were written after the delete
        and made it "seen" again, so the Agent Alert System counted 1,004 agents for 1,000. A request sent under
        that name after the delete still counts."""
        import tempfile
        from gw.registry import Registry
        from gw.store import Store
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        db = os.path.join(d, "g.db")
        st = Store(db)
        self.addCleanup(st.close)
        reg = Registry(db, Vault(os.path.join(d, "k")))
        aid, _ = reg.add_agent("initech", "t1", "bot", None)
        started = time.time() - 2
        reg.delete_agent(aid)

        def row(ts):
            st.log({"ts": ts, "tenant": "initech", "team": "t1", "agent": "bot", "job": "-", "model": "m", "status": 200,
                    "input": 1, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0,
                    "baseline_usd": 0.0, "rules": "", "billing": "api"})
            st.flush()
        row(started)                                    # in flight at the delete, written after it
        self.assertEqual(st.active_counts(time.time())[0], 0)
        time.sleep(0.01)
        row(time.time())                                # sent under that name after the delete
        self.assertEqual(st.active_counts(time.time())[0], 1)


# with a limit: adding an agent with none asks for the password again (tests/test_loosen_password)
CAPPED = {"max_usd_per_day": 5, "on_limit": "block"}     # a limit that stops: no password (warn-only asks, initech, Nov 25)


class DashboardAddTest(unittest.IsolatedAsyncioTestCase):
    async def test_blank_or_other_case_team_is_the_existing_team(self):
        """Probe round 10: the dashboard's check compared the team as typed, so a blank team (stored as "default")
        or " Pilot " for an active "pilot" was a new team and could be refused under a team limit."""
        import tempfile
        from gw import config
        from gw.registry import Registry
        from gw.store import Store
        from gw.ui import make_ui_app
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "g.db"))
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        ui = make_ui_app(cfg, reg)["ui"]
        now = time.time()
        ui.db.execute("INSERT INTO agents_seen VALUES('initech','a','default',?,?)", (now - 60, now - 30))
        ui.db.execute("INSERT INTO agents_seen VALUES('initech','b','pilot',?,?)", (now - 60, now - 30))
        ui.limits = limits.Limits(max_teams=2)          # full: only the two active teams
        for i, team in enumerate(("", " Pilot ")):
            with self.subTest(team=team):
                req = type("R", (), {"json": staticmethod(lambda team=team, i=i: _async(
                    {"tenant": "initech", "team": team, "name": f"new{i}", "settings": CAPPED}))})()
                r = await ui.add_agent(req)
                self.assertEqual(r.status, 200)

    async def test_registering_an_agent_already_running_by_its_address_is_never_refused(self):
        """Probe round 16: an agent running unregistered (/a/initech/bot) and then added in the dashboard was checked as
        new, so at the agent limit (counting itself) registering a running agent was refused."""
        import tempfile
        from gw import config
        from gw.registry import Registry
        from gw.store import Store
        from gw.ui import make_ui_app
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "g.db"))
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        ui = make_ui_app(cfg, reg)["ui"]
        now = time.time()
        ui.db.execute("INSERT INTO agents_seen VALUES('initech','bot','t',?,?)", (now - 60, now - 30))
        ui.limits = limits.Limits(max_agents=1)
        req = type("R", (), {"json": staticmethod(lambda: _async({"tenant": "initech", "team": "t", "name": "Bot", "settings": CAPPED}))})()
        self.assertEqual((await ui.add_agent(req)).status, 200)
        req = type("R", (), {"json": staticmethod(lambda: _async({"tenant": "initech", "team": "t", "name": "new", "settings": CAPPED}))})()
        with self.assertRaises(Exception):       # a new one still meets the limit
            await ui.add_agent(req)


async def _async(v):
    return v


class UnlimitedByDefaultTest(unittest.TestCase):
    def test_unlimited(self):
        self.assertTrue(limits.check_new_agent(limits.UNLIMITED, 10**6, 10**6, True).ok)


class NoOutboundCallsTest(unittest.TestCase):
    """The core only ever talks to the providers an agent is configured to use (and to itself on
    loopback), plus the disclosed, download-only daily check (DoD 4 as reworded by the initech on Oct 7), which
    lives in gw/updatecheck.py alone. No telemetry or other destinations."""
    ALLOWED = {"api.anthropic.com", "api.openai.com", "api.x.ai", "generativelanguage.googleapis.com",   # presets
               "127.0.0.1", "localhost", "www.w3.org",
               "schemas.microsoft.com",   # w3.org: SVG namespace; microsoft: the update task's XML namespace
               "address-reset.invalid"}   # gw/sysmove.py RESET_URL: never resolves (RFC 2606); the proxy refuses it
    # only in gw/updatecheck.py; raw.githubusercontent.com: the update-file branch (1.1 #11, audit/NETWORK.md)
    DAILY_CHECK = {"github.com", "raw.githubusercontent.com"}
    # the sign-in page's help link, opened only when the user clicks it; the dashboard itself fetches nothing there
    HELP_LINK = "https://github.com/flaming-ape/gorilla-warden/issues"
    # the "support us" link (initech, Nov 11): opened only when clicked, in index.html (header) and ui.py (the same URL
    # handed to the Savings line); nothing is fetched from it
    SUPPORT_LINK = "https://buymeacoffee.com/flamingapellc"

    def test_no_other_destinations_in_the_core(self):
        found = set()
        for d, _, files in os.walk(os.path.join(ROOT, "gw")):
            for f in files:
                if f.endswith((".py", ".html", ".js")):
                    with open(os.path.join(d, f), encoding="utf-8") as fh:
                        text = fh.read()
                    hosts = set(re.findall(r"https?://([a-zA-Z0-9.\-]+)", text))
                    if f == "updatecheck.py":
                        hosts -= self.DAILY_CHECK
                    if f == "index.html":
                        text = text.replace(f'href="{self.HELP_LINK}"', "").replace(f'href="{self.SUPPORT_LINK}"', "")
                        hosts = set(re.findall(r"https?://([a-zA-Z0-9.\-]+)", text))
                    if f == "ui.py":
                        text = text.replace(f'SUPPORT_URL = "{self.SUPPORT_LINK}"', "")
                        hosts = set(re.findall(r"https?://([a-zA-Z0-9.\-]+)", text))
                    found |= hosts
                    for mod in ("urllib.request", "http.client", "smtplib", "ftplib", "requests"):
                        if f == "alertmail.py" and mod == "smtplib":
                            continue    # email alerts: only to the mail server the user typed in (audit/NETWORK.md)
                        self.assertNotRegex(text, rf"(?m)^\s*(import|from) {re.escape(mod)}\b", f"{f} imports {mod}")
        self.assertEqual(found - self.ALLOWED, set())

    # every file that opens a network client, and where it goes (audit/NETWORK.md lists each): a new one fails
    # here until it is reviewed and listed there
    CLIENTS = {
        "proxy.py": "provider requests",
        "conntest.py": "Test connection, to the connection's provider",
        "updatecheck.py": "the daily check and its downloads",
        "ui.py": "loopback only: the admission process's ping, an agent's test request to this Warden's proxy",
        "service.py": "loopback only: health checks",
        "tray.py": "loopback only: is Warden answering",
        "app.py": "no connection: binds a test socket for the port check",
        "httpserver.py": "no connection: the agents' listening socket the supervisor shares with its proxies (macOS)",
    }

    def test_network_clients_are_known(self):
        pat = re.compile(r"ClientSession\(|\.open_connection\(|create_connection\(|socket\.socket\(|"
                         r"aiohttp\.request\(")
        found = set()
        for d, _, files in os.walk(os.path.join(ROOT, "gw")):
            for f in files:
                if not f.endswith(".py"):
                    continue
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    if pat.search(fh.read()):
                        found.add(os.path.relpath(os.path.join(d, f), os.path.join(ROOT, "gw")).replace(os.sep, "/"))
        self.assertEqual(found - set(self.CLIENTS), set(), "a new network client: review it, list it in "
                         "audit/NETWORK.md and here")


if __name__ == "__main__":
    unittest.main()


class LimitsRememberedTest(unittest.TestCase):
    def test_saved_limits_are_limits_only(self):
        import tempfile
        from gw.store import Store
        st = Store(os.path.join(tempfile.mkdtemp(), "g.db"))
        st.save_limits("acct1", {"anthropic-ratelimit-requests-limit": "1000",
                                 "anthropic-ratelimit-requests-remaining": "3",
                                 "x-ratelimit-limit-tokens": "2000000"})
        (acct, h), = st.load_limits()
        self.assertEqual(acct, "acct1")
        # loaded as neutral limit fields (gw/providers); limits only: the remaining counts are never kept
        self.assertEqual(h, {"gw-req-limit": "1000", "gw-tok-limit": "2000000"})
        st.close()
