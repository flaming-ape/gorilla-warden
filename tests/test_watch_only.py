# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Watch only (Warden disarmed) flags but takes no action (initech, Nov 13: "in watch only why does GW not flag issues? It
should flag but take no action"). Before, switched off was a plain pass-through that checked nothing: in his 1,000-agent
run the loops and runaways spent on with no warning, caution or alert. Now every limit and the loop stop are checked;
what an armed Warden would have stopped goes through unchanged and is flagged: the request's row, its live event
(outcome "watch"), the amber Caution box of the Agent Alert System and the alert light."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, guard
from gw import alerts
from gw.fleetalerts import BOX
from gw.proxy import ENGINE, REGISTRY, make_app as proxy_app
from tests.test_resume_release import FAIL
from tests.test_alerts import FakeReg, done
from tests.test_rules import anth_loop

BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
KEY = "fake-provider-key-ABCD"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class WatchOnlyProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "w.db")
        cfg = config.Config(db=self.db, upstreams={"openai": "http://127.0.0.1:1", "anthropic": "http://127.0.0.1:1"},
                            trim=True, loop_detect=True)
        self.app = proxy_app(cfg)
        self.reg = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        cid = self.reg.add_connection("Claude API", "api", "anthropic", up, api_key=KEY)
        # a tiny token limit set to stop: the second request is past it
        self.aid, self.token = self.reg.add_agent("initech", "eng", "bot", cid,
                                                  {"on_limit": "block", "max_tokens_per_hour": 10, "loop_threshold": 4})
        self.q = self.app[ENGINE].hub.subscribe()

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def post(self, body=BODY):
        r = await self.client.post("/v1/messages", json=body,
                                   headers={"anthropic-version": "2023-06-01", "x-api-key": self.token})
        out = json.loads(await r.read())
        self.app[ENGINE].store.flush()
        return r, out

    async def outcomes(self):
        out = []
        while True:
            try:
                ev = await asyncio.wait_for(self.q.get(), 0.2)
            except asyncio.TimeoutError:
                return out
            if ev.get("type") == "done":
                out.append(ev)

    def rows(self):
        import sqlite3
        con = sqlite3.connect(self.db)
        try:
            return con.execute("SELECT status, rules, error FROM requests ORDER BY id").fetchall()
        finally:
            con.close()

    async def test_watch_only_flags_what_armed_stops(self):
        # a request that alone can't fit in the limit: armed refuses it before sending, watch only flags it
        r, _ = await self.post()
        self.assertEqual(r.status, 400)                               # armed: stopped (100-token answer > 10)
        armed_kind = [x for x in self.rows()[-1][1].split(",") if x.startswith("blocked:")]
        self.assertEqual(armed_kind, ["blocked:request_over_limit"])
        self.reg.set_mode("off")
        r, out = await self.post()
        self.assertEqual(r.status, 200, out)                          # watch only: went through
        self.assertNotIn("X-GW-Warning", r.headers)                   # and the agent heard nothing
        status, rules, error = self.rows()[-1]
        self.assertIn("watch_stop:request_over_limit", rules.split(","))
        self.assertIn("limit_warn:request_over_limit", rules.split(","))   # counted and listed as a passed limit
        self.assertEqual(guard.rule_kind(rules), "watch")
        words = guard.event_words(rules, error)
        self.assertIn("watch only: not stopped", words)
        self.assertIn("the limit is 10", words)
        # and past the limit by what it has spent (the logged-usage check), with a small answer
        self.reg.update_agent(self.aid, settings={"on_limit": "block", "max_tokens_per_hour": 40})
        small = {**BODY, "max_tokens": 5}
        for _ in range(4):
            r, out = await self.post(small)
            self.assertEqual(r.status, 200, out)
        rules = self.rows()[-1][1].split(",")
        self.assertIn("watch_stop:agent_tokens_per_hour", rules)
        self.reg.set_mode("on")
        r, _ = await self.post(small)
        self.assertEqual(r.status, 429)
        self.assertIn("blocked:agent_tokens_per_hour", self.rows()[-1][1].split(","))
        evs = [e["outcome"] for e in await self.outcomes()]
        self.assertEqual((evs[0], evs[1], evs[-2], evs[-1]), ("blocked", "watch", "watch", "blocked"))

    async def test_a_loop_is_flagged_not_stopped(self):
        self.reg.update_agent(self.aid, settings={"loop_threshold": 4})
        self.reg.set_mode("off")
        r, out = await self.post(anth_loop([FAIL] * 6))
        self.assertEqual(r.status, 200, out)
        rules = self.rows()[-1][1].split(",")
        self.assertIn("watch_loop", rules)
        self.assertNotIn("loop_halt", rules)
        self.assertEqual((await self.outcomes())[-1]["outcome"], "watch")
        self.reg.set_mode("on")                                       # armed again: the same loop is stopped
        r, _ = await self.post(anth_loop([FAIL] * 6))
        self.assertEqual(r.status, 400)

    async def test_nothing_is_changed_or_trimmed(self):
        self.reg.update_agent(self.aid, settings={})
        self.reg.set_mode("off")
        noisy = anth_loop([("run", {"x": 1}, "\x1b[32mok\x1b[0m " + "progress 50%\r" * 50 + "done")])
        r, _ = await self.post(noisy)
        self.assertEqual(r.status, 200)
        rules = self.rows()[-1][1].split(",")
        self.assertEqual([x for x in rules if x.startswith(("trim", "markers", "answer_cap", "cache"))], [])


class WatchOnlyFlagsTest(unittest.TestCase):
    def test_the_caution_box_and_the_light(self):
        self.assertEqual(BOX["watch"], "yellow")
        book = alerts.AlertBook(FakeReg(), clock=lambda: 1000.0)
        a = book.on_event(done(agent="initech/bot", outcome="watch", reason="bot (owner initech) used 20 tokens"))
        self.assertEqual((a["kind"], alerts.LEVELS[a["kind"]]), ("limit", "caution"))     # caution, not a stop
        self.assertIn("Watch only: not stopped", a["text"])

    def test_the_dashboard_says_would_stop(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("return `Would have stopped: ${why} · watch only`;", js)
        self.assertIn('a.problem === "watch" ? `<span class="wico" aria-hidden="true">⚠</span> ${esc(watchLine(a.problem_text))}`', js)
        self.assertIn('r.kind === "watch" ? watchLine(r.text)', js)
        self.assertIn('watch: "Would have stopped (watch only)"', js)
        self.assertIn("Disarmed: Gorilla Warden keeps watching, counting and alerting, but stops nothing.", js)
        self.assertIn('["warn", "watch", "blocked", "loop", "error"].includes(ev.outcome)', js)
        # the provider cards follow each answer, as the agent rows do (review 5: 10 s behind API spend today)
        self.assertIn('pc.spend_today = (pc.spend_today || 0) + (ev.cost || 0);', js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_would_have_stopped_reason(self):
        # the real reasons of self-check 5's watch-only runs: a loop read "Would have stopped: limit" (no "loop" in it)
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        src = js[js.index("function watchLine(text) {"):]
        src = src[:src.index("\n}\n") + 3]
        cases = {
            "the same view_file call(s) returned identical results 6 times in a row (6 tool steps)": "loop",
            "the bridge tool returned the same result 9 times in a row while the agent changed its arguments": "loop",
            "the agent acknowledged 12 automatic notifications in a row without doing anything": "loop",
            "agent acme/x used $0.033 in the last 24 hours (limit $0.02)": "spend limit",
            "agent acme/x used $0.0519 in the last 24 hours (limit $0.0537); this request may cost up to $0.003 more": "spend limit",
            "agent acme/x used 20 tokens in the last hour (limit 10)": "token limit",
            "model gpt-9 is not allowed for this agent": "model not allowed",
        }
        out = subprocess.run(["node", "-e", src + "\nfor (const t of " + json.dumps(list(cases)) + ") console.log(watchLine(t));"],
                             capture_output=True, text=True, encoding="utf-8", check=True).stdout.splitlines()
        self.assertEqual(out, [f"Would have stopped: {w} · watch only" for w in cases.values()])


if __name__ == "__main__":
    unittest.main()
