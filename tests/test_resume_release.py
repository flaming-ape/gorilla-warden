# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Resume and Release (initech, Nov 12): a stopped agent's line names the limit that stopped it with its numbers; Resume
raises that limit (Option A only, through the registry, so every proxy process reloads it) and Release lets a
loop-stopped agent go on, stopping it again after loop_threshold more identical results (gw/stops.py, gw/rules.py
loop_check). Both are rows of the Limit events list. The loop stop's memory at the rule level, then through two
proxy processes and the dashboard's endpoints; the page's texts and buttons from the source."""
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, rules, stops
from gw.events import EventHub
from gw.formats import ANTHROPIC
from gw.proxy import REGISTRY, STORE, make_app as proxy_app
from gw.registry import RELEASE_KEEP_S, Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.test_rules import anth_loop

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = "fake-resume-release"
BODY = {"model": "claude-sonnet-5-5", "max_tokens": 200, "messages": [{"role": "user", "content": "hello " * 200}]}
FAIL = ("run", {"x": 1}, "Error: the build failed in step 3 (exit status 2)")


def released(body, threshold=6):
    return [(h.rule, h.sig, h.run, h.anchor) for h in rules.loop_check(body, ANTHROPIC, threshold, every=True)]


class LoopMemoryTest(unittest.TestCase):
    def test_the_released_run_goes_six_more_then_stops(self):
        six = anth_loop([FAIL] * 6)
        hit = rules.loop_check(six, ANTHROPIC, 6)
        self.assertEqual((hit.rule, hit.run), ("c", 6))
        mem = released(six)
        self.assertIsNone(rules.loop_check(six, ANTHROPIC, 6, mem))         # the same history passes
        for n in range(7, 12):                                               # 5 more: still going
            self.assertIsNone(rules.loop_check(anth_loop([FAIL] * n), ANTHROPIC, 6, mem), n)
        again = rules.loop_check(anth_loop([FAIL] * 12), ANTHROPIC, 6, mem)  # the 6th more: stopped again
        self.assertIsNotNone(again)
        self.assertEqual(again.run, 12)
        # a release at another threshold counts that threshold more
        self.assertIsNone(rules.loop_check(anth_loop([FAIL] * 13), ANTHROPIC, 8, released(anth_loop([FAIL] * 8), 8)))
        self.assertIsNotNone(rules.loop_check(anth_loop([FAIL] * 16), ANTHROPIC, 8, released(anth_loop([FAIL] * 8), 8)))

    def test_another_call_or_a_new_run_is_caught_as_usual(self):
        mem = released(anth_loop([FAIL] * 6))
        other = ("check", {"y": 2}, "Error: no such file or directory: ./build/out.txt")
        self.assertIsNotNone(rules.loop_check(anth_loop([other] * 6), ANTHROPIC, 6, mem))
        # the same repeat again later, after the agent did something else: a new run, stopped at 6 as before
        later = anth_loop([FAIL] * 6 + [("edit", {"f": "a.py"}, "edited a.py, 3 lines changed")] + [FAIL] * 6)
        self.assertIsNotNone(rules.loop_check(later, ANTHROPIC, 6, mem))
        self.assertIsNotNone(rules.loop_check(anth_loop([FAIL] * 6), ANTHROPIC, 6, ()))   # nothing released

    def test_a_period_two_loop_is_one_run_wherever_it_is_cut(self):
        a, b = ("run", {"x": 1}, "Error: tests failed (2 failures)"), ("check", {"p": "log"}, "Error: see log above")
        mem = released(anth_loop([a, b] * 3))
        self.assertTrue(mem)
        for seq in ([a, b] * 3, [a, b] * 3 + [a], [a, b] * 5 + [a]):
            self.assertIsNone(rules.loop_check(anth_loop(seq), ANTHROPIC, 6, mem), len(seq))
        self.assertIsNotNone(rules.loop_check(anth_loop([a, b] * 6), ANTHROPIC, 6, mem))

    def test_entries_round_trip_and_carry_no_text(self):
        hits = rules.loop_check(anth_loop([FAIL] * 6), ANTHROPIC, 6, every=True)
        line = ",".join(["loop_halt"] + [h.entry() for h in hits])
        self.assertNotIn("build", line)
        self.assertNotIn(",", hits[0].entry())
        self.assertEqual(rules.parse_loop_runs(line), [(h.rule, h.sig, h.run, h.anchor) for h in hits])
        self.assertEqual(stops.parse(line)["type"], "loop")

    def test_prefill_rounding(self):
        self.assertEqual(stops.nice_up(0.1234, "usd"), 0.13)
        self.assertEqual(stops.nice_up(123456, "tokens"), 130000)
        self.assertEqual(stops.usd_text(0.5201, up=True), "$0.53")


class ResumeReleaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        self.up = f"http://127.0.0.1:{self.fake.port}"
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.db = os.path.join(d, "rr.db")
        self.cfg = config.Config(db=self.db, upstreams={"openai": self.up, "anthropic": self.up}, loop_detect=True,
                                 key_path=os.path.join(d, "master.key"), key_store="file")   # macOS: not the Keychain
        # two proxy processes on one data folder (as gw.app runs them), and the dashboard with its own registry
        self.apps, self.proxies = [], []
        for _ in range(2):
            app = proxy_app(self.cfg)
            c = TestClient(TestServer(app))
            await c.start_server()
            self.apps.append(app)
            self.proxies.append(c)
        self.reg = Registry(self.db, Vault(os.path.join(d, "master.key")))
        self.hub = EventHub()
        self.ui = TestClient(TestServer(make_ui_app(self.cfg, self.reg, self.hub)))
        await self.ui.start_server()
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)

    async def asyncTearDown(self):
        for c in self.proxies + [self.ui]:
            await c.close()
        await self.fake.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.ui, self.db, method, path, body, {"X-GW-UI": "1"})

    def reload(self):
        for app in self.apps:          # each proxy reads the registry again within a second; now, for the test
            app[REGISTRY]._checked = 0.0
            app[REGISTRY].__dict__["_js"] = {}
        self.reg._checked = 0.0
        self.reg.__dict__["_js"] = {}

    async def send(self, body=BODY, agent="bot", token=None, proxy=0, job="j1"):
        h = {"anthropic-version": "2023-06-01", "X-GW-Job": job}
        if token:
            h["x-api-key"] = token
            path = "/v1/messages"
        else:
            h["x-api-key"] = KEY
            path = f"/t/initech/team/{agent}/v1/messages"
        r = await self.proxies[proxy].post(path, json=body, headers=h)
        data = await r.read()
        for app in self.apps:
            app[STORE].flush()
        return r.status, data

    async def agent_flow(self, key):
        st, flow = await self.j("GET", "/api/flow")
        self.assertEqual(st, 200)
        return next((a for a in flow["agents"] if a["key"] == key), {})

    async def events(self, agent):
        st, ev = await self.j("GET", f"/api/events?agent={agent}")
        self.assertEqual(st, 200)
        return [(e["kind"], e["text"]) for e in ev["rows"]]

    # ------------------------------------------------------------ Release
    async def test_release_lets_the_loop_go_six_more_in_every_process(self):
        six = anth_loop([FAIL] * 6)
        self.assertEqual((await self.send(six))[0], 400)
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        (rules_col,), = con.execute("SELECT rules FROM requests WHERE status=400").fetchall()
        self.assertTrue(rules.parse_loop_runs(rules_col))
        a = await self.agent_flow("initech/bot")
        self.assertEqual(a["problem"], "loop")
        self.assertEqual(a["stop"]["line"], "Stopped: loop. The same tool call returned identical results 6 times.")
        self.assertEqual(a["stop"]["action"], "release")
        # Resume isn't for a loop stop
        self.assertEqual((await self.j("POST", "/api/agents/resume", {"tenant": "initech", "agent": "bot", "value": 5}))[0], 400)
        st, body = await self.j("POST", "/api/agents/release", {"tenant": "initech", "agent": "bot"})
        self.assertEqual((st, body["text"]), (200, "Released by user after a loop stop"))
        self.assertIn(("release", "Released by user after a loop stop"), await self.events("initech/bot"))
        a = await self.agent_flow("initech/bot")
        self.assertIsNone(a["problem"])                       # not shown as stopped any more
        self.assertNotIn("stop", a)
        self.reload()
        # the same history passes, in both proxy processes
        self.assertEqual((await self.send(six, proxy=0))[0], 200)
        self.assertEqual((await self.send(six, proxy=1))[0], 200)
        # another agent with the same history isn't released
        self.assertEqual((await self.send(six, agent="other"))[0], 400)
        # nor is another repeated call of this agent
        other = ("check", {"y": 2}, "Error: no such file or directory: ./build/out.txt")
        self.assertEqual((await self.send(anth_loop([other] * 6)))[0], 400)
        for n in range(7, 12):
            self.assertEqual((await self.send(anth_loop([FAIL] * n), proxy=n % 2))[0], 200, n)
        st, data = await self.send(anth_loop([FAIL] * 12), proxy=1)   # 6 more identical results: stopped again
        self.assertEqual(st, 400)
        self.assertIn("gorilla_warden_loop_detected", data.decode())
        a = await self.agent_flow("initech/bot")
        self.assertEqual(a["problem"], "loop")                # a new stop: listed again
        # a second Release reaches 6 past the new stop too
        self.assertEqual((await self.j("POST", "/api/agents/release", {"tenant": "initech", "agent": "bot"}))[0], 200)
        self.reload()
        self.assertEqual((await self.send(anth_loop([FAIL] * 17)))[0], 200)
        self.assertEqual((await self.send(anth_loop([FAIL] * 18)))[0], 400)

    async def test_release_memory_expires_and_is_per_agent(self):
        self.assertEqual((await self.send(anth_loop([FAIL] * 6)))[0], 400)
        self.assertEqual((await self.j("POST", "/api/agents/release", {"tenant": "initech", "agent": "bot"}))[0], 200)
        self.reload()
        reg = self.apps[0][REGISTRY]
        self.assertTrue(reg.loop_releases("initech", "bot"))
        self.assertEqual(reg.loop_releases("initech", "other"), [])
        self.assertEqual(reg.loop_releases("initech", "bot", now=time.time() + RELEASE_KEEP_S + 1), [])   # 24 h: gone
        # nothing to release now (not stopped), and an unknown agent: refused in words
        st, body = await self.j("POST", "/api/agents/release", {"tenant": "initech", "agent": "bot"})
        self.assertEqual(st, 400)
        self.assertIn("isn't stopped by the loop stop", body["error"])
        self.assertEqual((await self.j("POST", "/api/agents/release", {"tenant": "initech"}))[0], 400)

    # ------------------------------------------------------------ Resume
    def registered(self, settings=None):
        cid = self.reg.add_connection("Claude API", "api", "anthropic", self.up, api_key="fake-provider-key-RR")
        aid, token = self.reg.add_agent("initech", "eng", "coder", cid, {"on_limit": "block", **(settings or {})})
        self.reload()
        return aid, token

    def set_limits(self, aid, **kw):
        a = self.reg.agent(aid)
        self.reg.update_agent(aid, settings={**a.settings, **kw})
        self.reload()

    async def stop_of(self, agent="coder"):
        st, body = await self.j("GET", f"/api/agents/stop?tenant=initech&agent={agent}")
        self.assertEqual(st, 200)
        return body["stop"]

    async def resume(self, value, agent="coder"):
        return await self.j("POST", "/api/agents/resume", {"tenant": "initech", "agent": agent, "value": value})

    async def test_hourly_token_limit_raised_and_value_at_or_below_used_refused(self):
        aid, token = self.registered()
        self.assertEqual((await self.send(token=token))[0], 200)
        self.set_limits(aid, max_tokens_per_hour=100)
        self.assertEqual((await self.send(token=token))[0], 429)
        s = await self.stop_of()
        used = s["used"]
        self.assertGreater(used, 100)
        self.assertEqual((s["action"], s["field"], s["scope"], s["window"]), ("resume", "max_tokens_per_hour", "agent", "hour"))
        self.assertEqual(s["line"], f"Stopped: token limit ({used:,} of 100 tokens in the last hour)")
        self.assertEqual(s["popup"], f"This agent reached its limit: {used:,} of 100 tokens in the last hour.")
        self.assertGreater(s["prefill"], used)       # double the limit is below what's used: more than that
        a = await self.agent_flow("initech/coder")
        self.assertEqual(a["stop"]["line"], s["line"])
        for bad in (used, used - 1, 100):            # at or below what's used: refused in plain words
            st, body = await self.resume(bad)
            self.assertEqual(st, 400, bad)
            self.assertEqual(body["error"], f"This agent has already used {used:,} tokens in the last hour, so a "
                                            f"limit of {bad:,} tokens would stop it again right away. Enter more "
                                            f"than {used:,} tokens.")
        for bad, words in (("abc", "Enter a number of tokens"), (-5, "Enter an amount above 0"), ("", "Enter a number")):
            st, body = await self.resume(bad)
            self.assertEqual(st, 400)
            self.assertIn(words, body["error"])
        self.assertEqual(self.reg.agent(aid).settings["max_tokens_per_hour"], 100)    # nothing changed yet
        st, body = await self.resume(5000)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["text"], "Resumed by user: token limit (last hour) raised to 5,000 tokens")
        self.assertEqual(self.reg.agent(aid).settings["max_tokens_per_hour"], 5000)
        self.assertEqual(self.reg.agent(aid).settings["on_limit"], "block")          # the rest kept
        self.assertIn(("resume", body["text"]), await self.events("initech/coder"))
        self.assertIsNone((await self.agent_flow("initech/coder"))["problem"])
        self.reload()
        self.assertEqual((await self.send(token=token, proxy=1))[0], 200)            # the next request goes through
        self.assertIsNone(await self.stop_of())
        self.assertEqual((await self.resume(9000))[0], 400)                          # nothing to resume now

    async def test_day_dollar_limit(self):
        aid, token = self.registered()
        self.assertEqual((await self.send(token=token))[0], 200)
        self.set_limits(aid, max_usd_per_day=0.0001)
        self.assertEqual((await self.send(token=token))[0], 429)
        s = await self.stop_of()
        self.assertEqual((s["field"], s["unit"], s["window"]), ("max_usd_per_day", "usd", "day"))
        self.assertRegex(s["line"], r"^Stopped: spend limit \(\$[0-9.]+ of \$0\.0001 in the last 24 hours\)$")
        self.assertNotIn("today", s["line"] + s["popup"])
        st, body = await self.resume(0.00005)
        self.assertEqual(st, 400)
        self.assertRegex(body["error"], r"^This agent has already spent \$[0-9.]+ in the last 24 hours, so a limit of "
                                        r"\$0\.0001 would stop it again right away\. Enter more than \$[0-9.]+\.$")
        # the prefill leaves room for the refused request's largest cost (kept with the stop): the next one fits
        self.assertIsNotNone(s["need"])
        self.assertGreaterEqual(s["prefill"], s["used"] + s["need"])
        st, body = await self.resume(s["prefill"])
        self.assertEqual(st, 200, body)
        self.assertRegex(body["text"], r"^Resumed by user: spend limit \(last 24 hours\) raised to \$[0-9.]+$")
        self.reload()
        self.assertEqual((await self.send(token=token))[0], 200)

    async def test_my_actions_lists_only_what_a_person_did_and_an_acknowledge_ends_no_stop(self):
        """Initech, Nov 12 evening: at 1,000 busy agents a Resume or Release left the latest 200 Limit events within
        seconds. "My actions" lists only Resume, Release, Reset All and Acknowledge (not pinned in the main list);
        an Acknowledge or a Reset All is display only and must not end the stop as a Resume does."""
        aid, token = self.registered()
        self.assertEqual((await self.send(token=token))[0], 200)
        self.set_limits(aid, max_usd_per_day=0.0001)
        self.assertEqual((await self.send(token=token))[0], 429)
        self.hub.publish({"type": "done", "id": "r1", "agent": "initech/coder", "outcome": "blocked", "ts": time.time(),
                          "reason": "spend limit"})
        st, red = await self.j("GET", "/api/fleet/list?box=red")
        self.assertEqual(st, 200)
        ids = [r["id"] for r in red["rows"] if r["key"] == "initech/coder"]
        self.assertTrue(ids)
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"ids": ids}))[0], 200)
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"all": True}))[0], 200)    # nothing left: no row
        self.assertEqual((await self.j("POST", "/api/fleet/reset", {}))[0], 200)
        self.assertIsNotNone(await self.stop_of())          # still stopped after Acknowledge and Reset All
        self.assertEqual((await self.send(token=token))[0], 429)
        s = await self.stop_of()
        self.assertEqual((await self.resume(s["prefill"]))[0], 200)
        st, ev = await self.j("GET", "/api/events?mine=1")
        self.assertEqual(st, 200)
        got = [(e["kind"], e["agent"], e["text"]) for e in ev["rows"]]
        self.assertEqual([g[0] for g in got], ["resume", "reset", "ack"])                  # newest first
        self.assertEqual(got[2][1:], ("initech/coder", "Acknowledge: 1 alert"))
        self.assertEqual(got[1][1], "")                                                     # all agents
        self.assertTrue(got[1][2].startswith("Reset All: cleared every alert"))
        # the main list still has the block (not only actions); "My actions" for one agent leaves Reset All out
        st, all_ev = await self.j("GET", "/api/events?agent=initech/coder")
        self.assertIn("block", [e["kind"] for e in all_ev["rows"]])
        st, one = await self.j("GET", "/api/events?mine=1&agent=initech/coder")
        self.assertEqual([e["kind"] for e in one["rows"]], ["resume", "ack"])

    async def test_job_cap_has_no_resume(self):
        aid, token = self.registered()
        self.assertEqual((await self.send(token=token))[0], 200)
        self.set_limits(aid, max_job_tokens=600)      # 445 used: the next request's 570 doesn't fit, a new job's does
        self.assertEqual((await self.send(token=token))[0], 400)
        s = await self.stop_of()
        self.assertIsNone(s["action"])
        self.assertTrue(s["line"].startswith("Stopped: job token limit ("), s["line"])
        self.assertIn("Only this job is stopped; a new job runs anyway.", s["line"])
        self.assertIsNone((await self.agent_flow("initech/coder"))["stop"]["action"])
        st, body = await self.resume(100000)
        self.assertEqual(st, 400)
        self.assertIn("a new job runs anyway", body["error"])
        self.assertEqual(self.reg.agent(aid).settings["max_job_tokens"], 600)
        self.assertEqual((await self.send(token=token, job="j2"))[0], 200)           # a new job runs anyway

    async def test_shared_limit_raises_the_total(self):
        aid, token = self.registered()
        self.assertEqual((await self.send(token=token))[0], 200)
        self.reg.set_limits(total={"max_tokens_per_hour": 100})
        self.reload()
        self.assertEqual((await self.send(token=token))[0], 429)
        s = await self.stop_of()
        self.assertEqual((s["scope"], s["field"], s["shared"]), ("machine", "max_tokens_per_hour",
                                                                 "This raises it for all agents."))
        self.assertTrue(s["line"].startswith("Stopped: token limit for all agents ("), s["line"])
        self.assertTrue(s["popup"].startswith("Your agents reached the limit for all agents: "), s["popup"])
        st, body = await self.resume(s["used"])
        self.assertEqual(st, 400)
        self.assertTrue(body["error"].startswith("All agents have already used "), body["error"])
        st, body = await self.resume(50000)
        self.assertEqual(st, 200, body)
        self.assertEqual(self.reg.total_limits()["max_tokens_per_hour"], 50000)
        self.assertNotIn("max_tokens_per_hour", self.reg.agent(aid).settings)       # the agent's own: untouched
        self.assertEqual(body["text"], "Resumed by user: token limit for all agents (last hour) raised to 50,000 tokens")
        self.reload()
        self.assertEqual((await self.send(token=token))[0], 200)

    async def test_config_file_limits_have_no_resume(self):
        self.cfg.machine = config.TenantCfg(max_tokens_per_hour=1000)     # one request fits, two don't
        self.cfg.agents = {"initech/*": config.AgentCfg(on_limit="block")}
        self.assertEqual((await self.send(agent="cfgbot"))[0], 200)
        self.assertEqual((await self.send(agent="cfgbot"))[0], 429)
        s = await self.stop_of("cfgbot")
        # refused before sending, under the limit: the line says the next request would pass it
        self.assertEqual(s["line"], "Stopped: token limit for all agents (445 of 1,000 tokens in the last hour, and the "
                                    "next request could use up to 570 tokens more)")
        self.assertIsNone(s["action"])
        self.assertIn("config file", s["why_not"])
        self.assertEqual((await self.resume(1e6, "cfgbot"))[0], 400)

    async def test_unknown_agents_limit_is_shared(self):
        self.cfg.agents = {"initech/*": config.AgentCfg(on_limit="block")}
        self.assertEqual((await self.send(agent="child"))[0], 200)
        self.reg.set_limits(unknown_agents={"max_tokens_per_day": 100})
        self.reload()
        self.assertEqual((await self.send(agent="child"))[0], 429)
        s = await self.stop_of("child")
        self.assertEqual((s["scope"], s["action"]), ("unknown", "resume"))
        self.assertEqual(s["shared"], "This raises it for every agent Gorilla Warden doesn't know by name.")
        self.assertEqual((await self.resume(100000, "child"))[0], 200)
        self.assertEqual(self.reg.unknown_agents()["max_tokens_per_day"], 100000)
        self.reload()
        self.assertEqual((await self.send(agent="child"))[0], 200)

    async def test_one_request_over_the_whole_limit(self):
        aid, token = self.registered({"max_usd_per_day": 0.0001})
        st, data = await self.send(token=token)
        self.assertEqual(st, 400)
        self.assertIn("on its own it could use more", data.decode())
        s = await self.stop_of()
        self.assertTrue(s["oversized"])
        self.assertRegex(s["line"], r"^Stopped: one request could cost more than the whole limit \(up to \$[0-9.]+\)$")
        self.assertIn("The new limit must cover that one request", s["popup"])
        self.assertGreaterEqual(s["prefill"], s["used"] + s["need"])                 # the prefill covers it
        st, body = await self.resume(s["need"] / 2)
        self.assertEqual(st, 400)
        self.assertIn("Enter at least", body["error"])
        st, body = await self.resume(s["prefill"])
        self.assertEqual(st, 200, body)
        self.reload()
        self.assertEqual((await self.send(token=token))[0], 200)


class PageTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            self.js = f.read()
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            self.html = f.read()

    def test_reset_tip_in_kens_words(self):
        # Reset All since the initech's load review (note 18), with his confirmation
        self.assertIn('data-fleet-reset title="Reset All: clears every warning and caution from the list, acknowledged '
                      'or not, and its counts. It doesn\'t change any agent.">Reset All</button>', self.js)
        self.assertIn('confirmDlg("Reset All", "Clear all warnings and cautions from the list? This doesn\'t change any '
                      'agent.", "Reset All")', self.js)

    def test_my_actions_button(self):
        html = open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8").read()
        js = open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8").read()
        self.assertIn('id="events-mine"', html)
        self.assertIn(">My actions</button>", html)
        self.assertIn('reset: ["↺ Reset All", "user"], ack: ["✓ Acknowledged", "user"]', js)     # neutral (review 5b, note 6)
        self.assertIn('...(f.mine ? {mine: "1"} : {})', js)

    def test_release_warning_exact(self):
        self.assertIn('const RELEASE_WARNING = "Your agent got stuck repeating itself. Check what it was doing before '
                      'you release it. Releasing this stop doesn\'t fix your agent. It only lets it keep working. If it '
                      'loops again, Gorilla Warden will stop it again.";', self.js)
        self.assertIn('confirmDlg(`Release ${name}?`, RELEASE_WARNING + " " + LOOSEN_TEXT, "Release")', self.js)
        self.assertEqual(stops.RELEASE_WARNING, re.search(r'const RELEASE_WARNING = "([^"]+)"', self.js).group(1))

    def test_resume_popup(self):
        dlg = self.html[self.html.index('<dialog id="resume-dlg"'):self.html.index("</dialog>", self.html.index('<dialog id="resume-dlg"'))]
        self.assertIn("If your agent already ended its run, tell it to continue.", dlg)
        self.assertIn('Raise its limit to</label> <span id="resume-pre"></span><input id="resume-value"', dlg)
        self.assertIn("This stays raised.", dlg)
        self.assertIn('id="resume-limits">Open Limits page</a>', dlg)
        self.assertLess(dlg.index('id="resume-cancel">Cancel'), dlg.index('id="resume-ok">Resume'))
        self.assertNotIn("today", dlg.lower())
        fn = self.js[self.js.index("async function stopAct"):self.js.index("async function stopDone")]
        self.assertNotIn("today", fn)
        self.assertIn('" in any hour" : " in any 24 hours"', fn)
        self.assertNotIn("Option B", self.js)

    def test_buttons_on_the_line_and_the_warning_list(self):
        row = self.js[self.js.index("function fleetRow"):self.js.index("function stopOf")]
        # on an entry still on, beside Acknowledge (or beside "acknowledged")
        self.assertIn('const st = !r.cleared_ts && (r.kind === "blocked" || r.kind === "loop") ? stopOf(r.key, r.kind) : null;', row)
        self.assertIn('const right = (st ? stopBtn(st, r.name) : "") + (acked ?', row)
        self.assertIn('${esc(st ? shortStop(st.line) : r.kind === "watch" ? watchLine(r.text) : FLEET_WHAT[r.kind] || r.kind)}', row)   # whole, short (review 4, note 8)
        self.assertIn("${esc(st ? st.line : r.text || FLEET_WHAT[r.kind] || r.kind)} (show", row)     # the full line on hover
        line = self.js[self.js.index("function agentLine"):self.js.index("function agentsSummary")]
        self.assertIn('<tr class="stopln', line)
        self.assertIn("${esc(r.stop.line)}</span>${stopBtn(r.stop, r.name)}", line)
        btn = self.js[self.js.index("function stopBtn"):self.js.index("const RELEASE_WARNING")]
        self.assertIn('if (!s || !s.action) return "";', btn)        # a job cap: no button
        self.assertIn('s.action === "resume" ? "Resume" : "Release"', btn)
        self.assertIn('resume: ["▶ Resumed", "user"], release: ["▶ Released", "user"]', self.js)

    def test_no_today_in_the_stop_words(self):
        with open(os.path.join(ROOT, "gw", "stops.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("today", src.lower())
        self.assertIn('"day": "in the last 24 hours"', src)
        self.assertIn('"hour": "in the last hour"', src)


if __name__ == "__main__":
    unittest.main()
