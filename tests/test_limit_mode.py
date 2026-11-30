# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Spend-limit mode (the initech's decision #8, Oct 16): a warning or a block must reach the person, in words, on the
dashboard and in Warden's own log, not only in a response header."""
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config
from gw.proxy import ENGINE, REGISTRY, STORE, make_app as proxy_app
from gw.guard import event_words

BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
KEY = "fake-provider-key-ABCD"


class LimitModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "r.db")
        self.app = proxy_app(config.Config(db=self.db, upstreams={"openai": up, "anthropic": up}))
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        cid = self.app[REGISTRY].add_connection("Claude API", "api", "anthropic", up, api_key=KEY)
        _, self.warn = self.app[REGISTRY].add_agent("initech", "default", "w", cid, {"on_limit": "warn",
                                                                                 "max_tokens_per_hour": 1})
        # room for one request's whole reservation (~128 tokens: its prompt and max_tokens 100), not two: a request
        # that alone may pass a stop-mode limit is refused outright (audit F-001)
        _, self.stop = self.app[REGISTRY].add_agent("initech", "default", "s", cid, {"on_limit": "block",
                                                                                 "max_tokens_per_hour": 150})

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def send(self, token, n=1):
        log = io.StringIO()
        out = []
        with contextlib.redirect_stderr(log):
            for _ in range(n):
                r = await self.client.post("/v1/messages", json=BODY,
                                           headers={"anthropic-version": "2023-06-01", "x-api-key": token})
                await r.read()
                out.append(r.status)
                self.app[STORE].flush()
        return out, [line for line in log.getvalue().splitlines() if line.startswith("Limit: ")]

    def rows(self, agent):
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        return con.execute("SELECT status, rules, error FROM requests WHERE agent=? ORDER BY ts", (agent,)).fetchall()

    async def test_a_warning_is_kept_in_words_and_logged_once_an_hour(self):
        statuses, lines = await self.send(self.warn, 4)
        self.assertEqual(statuses, [200] * 4)
        status, rules, err = self.rows("w")[-1]
        self.assertTrue(err.startswith('warned: "w" (owner "initech") used '), err)
        self.assertEqual(event_words(rules, err), err.removeprefix("warned: ") + "; kept going")
        self.assertRegex(event_words(rules, err), r'^"w" \(owner "initech"\) used [\d,]+ tokens in the last hour \(the limit is 1\); kept going$')
        self.assertEqual(len(lines), 1, lines)          # the first request is under the limit; then one line
        self.assertIn("warned, the agent kept going", lines[0])
        # an hour on, the next one is written with how many weren't
        eng = self.app[ENGINE]
        eng._limit_log = {k: (t - 3601, n) for k, (t, n) in eng._limit_log.items()}
        _, lines = await self.send(self.warn)
        self.assertEqual(len(lines), 1)
        self.assertIn("(2 more like this in the last hour not written)", lines[0])

    async def test_a_block_is_said_in_words_and_logged(self):
        statuses, lines = await self.send(self.stop, 3)
        self.assertEqual(statuses, [200, 429, 429])
        status, rules, err = self.rows("s")[-1]
        # refused before sending, as the next answer could pass the limit: who used how much, the limit, what this
        # request may add (audit F-001: it used to go through and pass it)
        self.assertRegex(event_words(rules, err), r'^"s" \(owner "initech"\) used [\d,]+ tokens in the last hour \(the limit is 150\); '
                                                  r"this request may use up to [\d,]+ more, counting the longest "
                                                  r"answer it allows .*; stopped$")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("stopped the request", lines[0])

    def test_rows_from_before_say_the_limit(self):
        self.assertEqual(event_words("limit_warn:agent_tokens_per_hour", None),
                         "agent tokens per hour limit passed; kept going")
        self.assertEqual(event_words("loop_halt", "halted: the same call 6 times"), "the same call 6 times")
        self.assertEqual(event_words("loop_halt", None), "a runaway loop was stopped")
        # a path the agent chose, in a pass-through rule, isn't a block (it crashed the dashboard's events)
        self.assertEqual(event_words("passthrough:/v1/files/blocked:x", None), "")
        self.assertEqual(event_words("limit_warn:agent_usd_per_day", "agent closed the connection"),
                         "agent usd per day limit passed; kept going (agent closed the connection)")
        self.assertEqual(event_words("blocked:budget_in_flight", None), "budget in flight; stopped")



class DefaultModeInPageTest(unittest.TestCase):
    """#8: "Stop the agent and warn me" is preselected everywhere a mode is chosen, including the Agents tab's form
    for all agents when nothing is saved yet (it showed Warn, and saving it then stored Warn)."""
    def test_stop_preselected(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")
        with open(os.path.join(root, "app.js"), encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(root, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn('f.on_limit.value = u.on_limit || "block";', js)
        self.assertIn('modeOptions("block")', js)
        self.assertIn('<option value="block" selected>Stop the agent and warn me</option>', html)
        # Add an agent's limits step (the old pop-up guide's place, removed Nov 11) starts on Stop too
        self.assertIn('At the limit <select name="on_limit">${modeOptions("block")}</select>', js)

if __name__ == "__main__":
    unittest.main()
