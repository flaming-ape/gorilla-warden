# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The data-flow card at 1,000 agents (probe round 34a): flow_data ran ~5 queries per agent, ~5,000 statements and
6.5 s every 10 s on a busy day. Its work must not grow with the number of agents; the figures stay per agent."""
import os
import shutil
import tempfile
import time
import unittest

from gw import config
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import UI
from gw.vault import Vault


class FlowScaleTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "s.db"))
        self.store = Store(self.cfg.db)
        self.addCleanup(self.store.close)
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        if hasattr(self.reg, "close"):
            self.addCleanup(self.reg.close)
        self.ui = UI(self.cfg, self.reg, EventHub())
        self.addCleanup(self.ui.db.close)
        self.cid = self.reg.add_connection("API", "api", "anthropic", "http://127.0.0.1:9", api_key="fake-key-1")
        self.now = time.time()
        self.n = 0

    def add(self, count):
        for _ in range(count):
            name = f"bot{self.n}"
            self.reg.add_agent("initech", f"team{self.n % 3}", name, self.cid)
            for k, (cost, base, status, rules) in enumerate(((0.01, 0.02, 200, ""), (0.0, 0.5, 429, "blocked:usd/day"))):
                self.store.log({"ts": self.now - 30 + k, "tenant": "initech", "team": "t", "agent": name, "job": "",
                                "model": "claude-sonnet-5-5", "status": status, "input": 100 + self.n, "cache_read": 0,
                                "cache_write": 0, "output": 0, "cost_usd": cost, "baseline_usd": base,
                                "rules": rules, "billing": "api"})
            self.n += 1
        self.store.flush()

    def statements(self):
        seen = []
        self.ui.db.set_trace_callback(seen.append)
        try:
            d = self.ui.flow_data(self.now)
        finally:
            self.ui.db.set_trace_callback(None)
        return len(seen), d

    def test_queries_do_not_grow_with_agents(self):
        self.add(3)
        self.statements()     # the first poll counts today afresh, later ones top up (gw/rollup.py): compare later ones
        few, _ = self.statements()
        self.add(40)
        many, d = self.statements()
        self.assertEqual(many, few)
        self.assertLess(many, 15)
        self.assertEqual(len(d["agents"]), 43)
        # still each agent's own figures (rows within the last minute: today unless the test runs at 00:00)
        if time.localtime(self.now - 60).tm_mday == time.localtime(self.now).tm_mday:
            a = {x["key"]: x for x in d["agents"]}
            self.assertAlmostEqual(a["initech/bot7"]["spend_today"], 0.01)
            self.assertEqual(a["initech/bot7"]["tokens_today"], 2 * 107)
            self.assertEqual(a["initech/bot7"]["problem"], "blocked")
            conn = next(c for c in d["connections"] if c["name"] == "API")
            self.assertEqual(conn["tokens_5h"], sum(2 * (100 + i) for i in range(43)))
            self.assertAlmostEqual(d["warden"]["saved_today"], 43 * 0.01)
            self.assertAlmostEqual(d["warden"]["avoided_today"], 43 * 0.5)

    def test_no_query_reads_the_whole_log(self):
        """Grouped by tenant and agent, SQLite chose the (tenant, agent, ts) index and read every row of the log
        for the last 5 minutes or today (0.2 s and 1.8 s with 4M rows). The plan doesn't depend on the table size."""
        self.add(3)
        seen = []
        self.ui.db.set_trace_callback(seen.append)     # the statements with their values filled in
        try:
            self.ui.live_data(self.now)
            self.ui.flow_data(self.now)
            self.add(2)     # the next polls top up with the new rows, and the 5 h window slides by 20 s
            self.ui.live_data(self.now + 20)
            self.ui.flow_data(self.now + 20)
        finally:
            self.ui.db.set_trace_callback(None)
        reads = [s for s in seen if "FROM requests" in s]
        self.assertGreater(len(reads), 5)
        for sql in reads:
            plan = " / ".join(r[-1] for r in self.ui.db.execute("EXPLAIN QUERY PLAN " + sql))
            self.assertNotIn("SCAN requests", plan, sql)


class MetersRedrawTest(unittest.TestCase):
    def test_only_changed_meter_blocks_are_redrawn(self):
        """The limits list rebuilt all 1,000 agents' blocks (23,000 elements, ~40 ms) at every 2.5 s poll; it is
        rebuilt whole only when the list of agents changes, otherwise only the blocks whose text changed."""
        path = os.path.join(os.path.dirname(__file__), "..", "gw", "static", "app.js")
        with open(path, encoding="utf-8") as f:
            js = f.read()
        body = js[js.index("function renderMeters()"):js.index("function meterHtml(")]
        self.assertIn("box.dataset.keys !== keys", body)
        self.assertIn("if (h !== prev[i]) box.children[i].outerHTML = h", body)
        self.assertEqual(body.count(".innerHTML ="), 2)     # the empty list's line and the rebuild


if __name__ == "__main__":
    unittest.main()
