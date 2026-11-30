# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's answers to the promise audit and his 0.6.3 install check (Nov 16).

- Helper agents with no limits (audit): "Protected by default is the whole promise. Adding an agent must set 'Limits
  for all agents' automatically (a sensible machine total if none exists), and the Limits tab shows it so the initech can
  change it. Add a test that a newly added agent is always covered by a limit."
- Note a: How to connect's result in plain English with a Settings button; no "HTTP 400" or "max_tokens" on screen;
  the dialog in two steps with a Windows | macOS / Linux choice and every Copy on the right beside its box.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, guard
from gw import connect as c
from gw.proxy import REGISTRY, STORE, make_app as proxy_app
from gw.registry import DEFAULT_TOTAL_USD_PER_DAY, Registry, total_cfg, unknown_cfg
from gw.store import Store
from gw.ui import check_words, make_ui_app
from gw.vault import Vault
from tests import uiauth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = "fake-provider-key-ABCD"
BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
CAPS = ("max_tokens_per_hour", "max_tokens_per_day", "max_usd_per_hour", "max_usd_per_day")


def covered(reg, cfg, tenant, name) -> list[str]:
    """The limits that count a request from this agent name, as the proxy applies them: its own (registered, or the
    limits for unknown agent names) and the total for all agents. [] = none: not covered."""
    hit = reg.by_name(tenant, name)
    own = hit[0].cfg(cfg.agent(tenant, name)) if hit else unknown_cfg(reg.unknown_agents(), cfg.agent(tenant, name))
    tot = total_cfg(reg.total_limits(), cfg.machine)
    return ([f"own {k}" for k in CAPS if getattr(own, k) is not None]
            + [f"total {k}" for k in CAPS if getattr(tot, k) is not None])


class AlwaysCovered(unittest.IsolatedAsyncioTestCase):
    """Through the dashboard's own Add an agent and the proxy's own checks."""
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        d = tempfile.mkdtemp(prefix="gw-r10-")
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "r.db"), upstreams={"openai": up, "anthropic": up})
        self.app = proxy_app(self.cfg)
        self.reg: Registry = self.app[REGISTRY]
        self.proxy = TestClient(TestServer(self.app))
        await self.proxy.start_server()
        self.ui = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.ui.start_server()
        self.cid = self.reg.add_connection("Claude API", "api", "anthropic", up, api_key=KEY)

    async def asyncTearDown(self):
        await self.ui.close()
        await self.proxy.close()
        await self.fake.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.ui, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    async def status(self, name):
        r = await self.proxy.post(f"/a/default/{name}/v1/messages", json=BODY,
                                  headers={"anthropic-version": "2023-06-01", "x-api-key": KEY})
        await r.read()
        self.app[STORE].flush()
        return r.status

    async def test_set_up_then_first_agent_then_its_helpers(self):
        self.assertEqual(self.reg.total_limits(), {})
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        # from the start: a program connected from the tray, before any agent is added, counts against a total
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        self.assertEqual(covered(self.reg, self.cfg, "default", "from-the-tray"), ["total max_usd_per_day"])
        st, r = await self.j("POST", "/api/agents", {"tenant": "default", "name": "first", "connection_id": self.cid,
                                                     "settings": {"on_limit": "block", "max_tokens_per_day": 150}})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["all_limits"], {"unknown_agents": {"on_limit": "block", "max_tokens_per_day": 150}})
        # the Limits tab (Limits for all agents) shows both, to change
        st, state = await self.j("GET", "/api/state")
        self.assertEqual(state["limits"]["unknown_agents"], {"on_limit": "block", "max_tokens_per_day": 150})
        self.assertEqual(state["limits"]["total"], {"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        meters = (await self.j("GET", "/api/live"))[1]["meters"]
        self.assertEqual(meters[0]["agent"], "All agents (total)")
        # a helper agent under a name Warden doesn't know gets the first agent's limit (it was unlimited)
        self.assertEqual([await self.status("helper-1") for _ in range(2)], [200, 429])
        self.assertEqual(await self.status("helper-2"), 200)          # its own allowance, the same size
        # changed on the Limits tab: kept, never filled in again over it
        await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": 7}, "unknown_agents": {"max_tokens_per_day": 9000}})
        await self.j("POST", "/api/agents", {"tenant": "default", "name": "second", "connection_id": self.cid,
                                             "settings": {"max_usd_per_day": 900}})
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_day": 7})
        self.assertEqual(self.reg.unknown_agents()["max_tokens_per_day"], 9000)

    async def test_the_dialogs_result_for_a_real_refusal(self):
        """The initech's step: test1 at 10 tokens an hour, one test request; the result line as the dialog shows it."""
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, r = await self.j("POST", "/api/agents", {"tenant": "default", "name": "test1", "connection_id": self.cid,
                                                     "settings": {"on_limit": "block", "max_tokens_per_hour": 10}})
        resp = await self.proxy.post("/v1/messages", json=BODY,
                                     headers={"anthropic-version": "2023-06-01", "x-api-key": r["token"]})
        await resp.read()
        self.app[STORE].flush()
        self.assertNotEqual(resp.status, 200)
        st, chk = await self.j("GET", f"/api/agents/{r['id']}/check?since=0")
        self.assertEqual((chk["seen"], chk["ok"], chk["limit"]), (True, False, "agent"), chk)
        self.assertTrue(chk["message"].startswith('Blocked: "test1" is limited to 10 tokens an hour, and this request '
                                                  "could use up to "), chk["message"])
        self.assertTrue(chk["message"].endswith(" tokens. Raise the limit in Settings if you meant to allow it."))
        for word in ("HTTP", "max_tokens", str(resp.status)):
            self.assertNotIn(word, chk["message"])

    async def test_a_newly_added_agent_is_always_covered(self):
        """Whatever its own settings, and whatever was set before: right after Add an agent, the agent and any
        helper it starts under a new name are counted by at least one limit."""
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        cases = [{}, {"on_limit": "warn"}, {"on_limit": "block"}, {"max_tokens_per_hour": 10},
                 {"max_usd_per_day": 500}, {"max_job_tokens": 1000}, {"allowed_models": ["claude-haiku-4-5"]}]
        for i, settings in enumerate(cases):
            # as an install from before the fix: nothing for all agents
            self.reg.set_limits({k: None for k in ("on_limit", *CAPS, "max_job_tokens", "max_job_cost_usd")},
                                {k: None for k in CAPS})
            self.assertEqual((self.reg.total_limits(), self.reg.unknown_agents()), ({}, {}))
            name = f"agent-{i}"
            st, r = await self.j("POST", "/api/agents", {"tenant": "default", "name": name, "connection_id": self.cid,
                                                         "settings": settings})
            self.assertEqual(st, 200, r)
            self.assertTrue(covered(self.reg, self.cfg, "default", name), (settings, "the agent"))
            self.assertTrue(covered(self.reg, self.cfg, "default", f"{name}-helper"), (settings, "a helper"))
            # never a total below the agent's own daily dollar limit (it would stop the agent first)
            own = settings.get("max_usd_per_day") or 0
            self.assertEqual(self.reg.total_limits()["max_usd_per_day"], max(DEFAULT_TOTAL_USD_PER_DAY, own))


class HelperStoppedByTheTotal(AlwaysCovered):
    """The initech's 0.6.4 check (Nov 17): "'Unknown agent names' limits were empty on my upgraded install (only the $50
    total was set). Confirm whether that's intended for upgrades, and that a helper agent is still stopped by the
    total." Empty on an upgrade was intended (no agent to copy from), but an agent's limits warn by default and the
    total follows each agent's on_limit, so a helper agent was only warned at the total. Now unknown names stop."""
    async def test_an_older_install_upgraded(self):
        self.reg.add_agent("default", "default", "test1", self.cid, {"on_limit": "warn", "max_tokens_per_hour": 10})
        make_ui_app(self.cfg, self.reg)                                  # the first start of this version
        self.assertEqual(self.reg.total_limits(), {"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        self.assertEqual(self.reg.unknown_agents(), {"on_limit": "block"})
        await self.over_the_total()

    async def test_a_064_install_upgraded(self):
        """0.6.4 already filled in the total (all_limits_seeded set): the next version's first start, once."""
        self.reg.add_agent("default", "default", "test1", self.cid, {"on_limit": "warn", "max_tokens_per_hour": 10})
        self.reg.set_limits(total={"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        self.reg.set_setting("all_limits_seeded", "1")
        self.assertEqual(self.reg.seed_all_limits_once(), {"unknown_agents": {"on_limit": "block"}})
        await self.over_the_total()
        # set to warn on the Limits tab: kept at later starts
        self.reg.set_limits(unknown_agents={"on_limit": "warn"})
        self.assertEqual(self.reg.seed_all_limits_once(), {})
        self.assertEqual(self.reg.unknown_agents(), {"on_limit": "warn"})

    async def test_a_new_install(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        self.assertEqual(self.reg.unknown_agents(), {"on_limit": "block"})
        await self.over_the_total()

    async def over_the_total(self):
        """The total lowered on the Limits tab so one request reaches it: the next helper request is refused (429),
        and a registered agent set to Just warn me is only warned, as before."""
        self.reg.set_limits(total={"max_tokens_per_day": 150})
        self.assertEqual([await self.status("helper-1") for _ in range(2)], [200, 429])
        self.assertEqual(await self.status("helper-2"), 429)               # the total counts all of them
        if self.reg.by_name("default", "test1"):
            self.assertEqual(await self.status("test1"), 200)              # Just warn me: warned, never slowed


class ConnectFromProgramsCovered(unittest.IsolatedAsyncioTestCase):
    """Programs on this computer's Connect makes its agent too (own sign-in, warn only): covered the same way."""
    async def asyncSetUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-r10-ob-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.cfg = config.Config(db=os.path.join(self.d, "data", "u.db"))
        os.makedirs(os.path.dirname(self.cfg.db))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(self.d, "k")))
        self.addCleanup(self.reg.close)
        real = c.Env
        p = mock.patch.object(c, "Env", lambda: real(home=self.home, environ={"PATH": ""}, plat="linux"))
        p.start()
        self.addCleanup(p.stop)
        self.cl = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.cl.start_server()
        await uiauth.call(self.cl, self.cfg.db, "POST", "/api/setup", {"password": "long-enough-1"}, {"X-GW-UI": "1"})

    async def asyncTearDown(self):
        await self.cl.close()

    async def test_connect(self):
        self.reg.set_limits(None, {"max_usd_per_day": None})        # as before the fix
        st, r = await uiauth.call(self.cl, self.cfg.db, "POST", "/api/onboard/connect", {"kind": "claude-code"},
                                  {"X-GW-UI": "1"})
        self.assertEqual(st, 200, r)
        self.assertEqual(covered(self.reg, self.cfg, "default", "claude-code"), ["total max_usd_per_day"])


class OnceForAnOlderInstall(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="gw-r10-once-")
        self.addCleanup(shutil.rmtree, d, True)
        self.db = os.path.join(d, "u.db")
        Store(self.db).close()
        self.vault = os.path.join(d, "k")

    def reg(self):
        r = Registry(self.db, Vault(self.vault))
        self.addCleanup(r.close)
        return r

    def test_filled_in_once_at_the_first_start(self):
        r = self.reg()
        self.assertEqual(r.seed_all_limits_once(), {})            # no agents: nothing to protect yet
        r.add_agent("default", "default", "test1", None, {"on_limit": "warn", "max_tokens_per_hour": 10})
        got = r.seed_all_limits_once()
        self.assertEqual(got["total"], {"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        r.set_limits(None, {"max_usd_per_day": None})              # removed on purpose on the Limits tab
        self.assertEqual(self.reg().seed_all_limits_once(), {})   # the next start leaves it removed
        self.assertEqual(self.reg().total_limits(), {})

    def test_the_dashboard_start_does_it(self):
        r = self.reg()
        r.add_agent("default", "default", "test1", None, {})
        cfg = config.Config(db=self.db)
        with mock.patch("builtins.print") as said:
            make_ui_app(cfg, r)
        self.assertEqual(r.total_limits(), {"max_usd_per_day": DEFAULT_TOTAL_USD_PER_DAY})
        self.assertIn("Change them on the Limits tab", said.call_args[0][0])


class PlainResult(unittest.TestCase):
    """How to connect's result line (note a)."""
    def no_codes(self, text):
        for word in ("HTTP", "max_tokens", "429", "400", "agent default/"):
            self.assertNotIn(word, text)

    def test_blocked_at_the_agents_hour_limit(self):
        why = guard.describe_budget("agent:default:test1:hour", {"cap_tokens": 10, "tokens": 10}, 0.0, 42)
        text, where = check_words("test1", 1, "claude-haiku-4-5", 429, "blocked: " + why, "blocked:budget")
        self.assertEqual(text, 'Blocked: "test1" is limited to 10 tokens an hour, and this request could use up to 42 '
                               "tokens. Raise the limit in Settings if you meant to allow it.")
        self.assertEqual(where, "agent")
        self.no_codes(text)

    def test_used_some_already_and_dollars(self):
        why = guard.describe_budget("agent:default:test1:day", {"cap_usd": 2.0, "usd": 0.5}, 0.9, 0)
        text, _ = check_words("test1", 3, "m", 429, "blocked: " + why, "")
        self.assertIn('"test1" is limited to $2.00 a day (used $1.50 so far), and this request could use up to $0.90',
                      text)

    def test_warned_and_total(self):
        text, where = check_words("test1", 2, "claude-haiku-4-5", 200,
                                  "warned: agent default/test1 used 25 tokens in the last hour (limit 10)", "")
        self.assertEqual(where, "agent")
        self.assertIn('Over the limit: "test1" is limited to 10 tokens an hour and has used 25 tokens. It is set to '
                      "warn only, so it kept going. Change it in Settings.", text)
        why = guard.describe_budget("machine:::day", {"cap_usd": 50.0, "usd": 0.0}, 0.9, 0)
        text, where = check_words("test1", 1, "m", 429, "blocked: " + why, "")
        self.assertEqual(where, "all")
        self.assertIn("all agents on this computer together are limited to $50.00 a day", text)
        self.assertIn("Limits, Limits for all agents", text)

    def test_provider_errors_without_codes(self):
        for status, err in ((400, "upstream 400: max_tokens: 99999999 > 64000, which is the maximum"),
                            (401, "invalid x"), (429, "upstream 429: rate limited"), (502, "upstream connection error: x")):
            text, where = check_words("test1", 1, "m", status, err, "")
            self.assertIsNone(where)
            self.assertTrue(text.startswith('"test1" reached Gorilla Warden, but its last request didn\'t go through: '))
            self.no_codes(text)
        self.assertEqual(check_words("test1", 2, "m", 200, None, "")[0],
                         "Connected: 2 requests tracked, last one answered by m.")


@unittest.skipUnless(shutil.which("node"), "needs node")
class DialogInNode(unittest.TestCase):
    """The page's own connectSteps() and resultBlock() (note a), run in node with a minimal page."""
    def render(self, conn, platform, token="gw-TOKENTOKENTOKENTOKEN"):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        pick = lambda a, b: js[js.index(a):js.index(b, js.index(a))]
        src = (f"const navigator = {{platform: {json.dumps(platform)}}}; const document = {{addEventListener() {{}}}};"
               f"let STATE = {{proxy_url: 'http://127.0.0.1:8790', connections: [{json.dumps(conn)}]}};"
               + pick("const esc", "const SERIES")
               + pick("function snippets(a, token)", "function showConnect(a, token)")
               + pick("const HERE_OS", "document.addEventListener(\"click\", (e) => {\n  const o")
               + "const a = {id: 7, tenant: 'default', name: 'test1', connection_id: 1, settings: {}};"
               + f"const s = snippets(a, {json.dumps(token)});"
               + "console.log(JSON.stringify({html: connectSteps(s, false) + resultBlock(a, 'agent-check'),"
               + " tags: s.blocks.map(b => b[2])}));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout)

    def test_two_steps_one_box_per_system(self):
        got = self.render({"id": 1, "provider": "anthropic", "kind": "api"}, "Win32")
        h = got["html"]
        self.assertEqual(got["tags"], ["win", "unix", "test-win", "test-unix"])
        self.assertLess(h.index("Step 1: Point your agent at Gorilla Warden"), h.index("Step 2: Send a test request (optional)"))
        self.assertIn('data-os-now="win"', h)                        # this computer's system preselected
        self.assertEqual(h.count('data-os="win" aria-pressed="true"'), 2)          # one choice in each step
        for tag in ("win", "unix", "test-win", "test-unix"):
            self.assertEqual(h.count(f'data-os-box="{tag}"'), 1)
        # every Copy after its box, inside the box's row (the page lays the row out left to right: Copy on the right)
        boxes = h.split('<div class="codebox"')[1:]
        self.assertEqual(len(boxes), 4)
        for b in boxes:
            self.assertLess(b.index("<pre>"), b.index("data-copy="), b[:200])
        self.assertIn('class="btn primary sm check-fix" type="button" data-fix-agent="7" hidden>Settings', h)
        self.assertNotIn("Aim ", h)
        self.assertIn('data-os-now="unix"', self.render({"id": 1, "provider": "anthropic", "kind": "api"}, "Linux x86_64")["html"])

    def test_no_token_shown_new_token_not_copy(self):
        """The initech's 0.6.4 check (Nov 17), fix 1: with the token not shown, Copy copied "<this agent's token…>", which
        broke PowerShell. A box with no token gets a New token button in place of Copy; the others keep Copy."""
        h = self.render({"id": 1, "provider": "anthropic", "kind": "api"}, "Win32", None)["html"]
        boxes = h.split('<div class="codebox"')[1:]
        with_placeholder = [b for b in boxes if "this agent&#39;s token" in b or "this agent's token" in b]
        self.assertTrue(with_placeholder)
        self.assertIn('data-os-box="win"', "".join(with_placeholder))           # Step 1, this computer's box
        for b in with_placeholder:
            self.assertIn("data-new-token", b)
            self.assertNotIn("data-copy=", b)
            self.assertLess(b.index("<pre>"), b.index("data-new-token"))          # on the right, as Copy was
        self.assertNotIn("token - use", "".join(b.split("<pre>")[1].split("</pre>")[1] for b in boxes))
        # with the token shown: Copy everywhere, no New token
        h = self.render({"id": 1, "provider": "anthropic", "kind": "api"}, "Win32")["html"]
        self.assertNotIn("data-new-token", h)

    def test_menu_delete_in_line(self):
        """Fix 2: Delete's margin set apart in the agents table's old row of links, not in the ⋯ menu's column."""
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            css = f.read()
        rule = css[css.index(".alist details.rowmenu .menu .lnk {"):]
        self.assertIn("margin-left: 0;", rule[:rule.index("}")])

    def test_page_hides_the_other_system_and_title(self):
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            css = f.read()
        for now, hidden in (("win", "unix"), ("win", "test-unix"), ("unix", "win"), ("unix", "test-win")):
            self.assertIn(f'.connect-steps[data-os-now="{now}"] [data-os-box="{hidden}"]', css)
        self.assertIn(".codebox { display: flex;", css)
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("<h2>Connect ${esc(qn(a.name))} to Gorilla Warden</h2>", js)
        self.assertNotIn("<h2>Aim ", js)


class ShortPopups(unittest.TestCase):
    """Note b: the pop-up's line is short (Windows cuts off a long one); the full reason stays on the dashboard."""
    def test_lines(self):
        from gw.alerts import popup_text
        why = guard.describe_budget("agent:default:test1:hour", {"cap_tokens": 10, "tokens": 10}, 0.0, 42)
        a = {"kind": "blocked", "agent": "default/test1", "text": f"default/test1: {why}"}
        self.assertEqual(popup_text(a), '"test1" stopped: over its 1-hour limit. Click Open to review.')
        day = guard.describe_budget("machine:::day", {"cap_usd": 50.0, "usd": 0.0}, 0.9, 0)
        self.assertEqual(popup_text({"kind": "blocked", "agent": "initech/x", "text": f"initech/x: {day}"}),
                         '"x" (owner "initech") stopped: over the limit for all agents. Click Open to review.')
        self.assertEqual(popup_text({"kind": "loop", "agent": "default/test1", "text": "..."}),
                         '"test1" stopped: it was repeating the same request. Click Open to review.')
        self.assertEqual(popup_text({"kind": "limit", "agent": "default/test1",
                                     "text": "default/test1: agent default/test1 used 25 tokens in the last hour (limit 10)"}),
                         '"test1" is over its 1-hour limit (warning only). Click Open to review.')
        for kind in ("blocked", "loop", "limit", "nearing", "price", "repeating"):
            self.assertLessEqual(len(popup_text({"kind": kind, "agent": "default/a-long-agent-name", "text": why})), 90)


if __name__ == "__main__":
    unittest.main()
