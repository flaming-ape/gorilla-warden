"""The dashboard after the initech's Nov 11 simulation (re-flight note 9, findings 2-5 and 8): source checks, plus the slot
order and the count format run in node when it is there. The layout itself was checked in a browser."""
import json
import os
import re
import shutil
import subprocess
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


def read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


class SimulationFixesTest(unittest.TestCase):
    def setUp(self):
        self.js, self.html = read("app.js"), read("index.html")

    def test_callout_takes_no_room(self):                      # finding 2: rows jumped 54 px on each block
        head = self.html[self.html.index('<div class="flow-head">'):self.html.index('<div class="fheads"')]
        self.assertLess(head.index('id="f-callout"'), head.index('class="flegend"'))    # on the header line
        self.assertEqual(self.html.count('id="f-callout"'), 1)
        rule = re.search(r"\.flow-head \.fcallout \{([^}]*)\}", self.html).group(1)
        for prop in ("white-space: nowrap", "text-overflow: ellipsis", "min-width: 0"):
            self.assertIn(prop, rule)
        self.assertIn(".flow-head:has(> .fcallout:not([hidden])) > .flegend { display: none; }", self.html)
        self.assertIn("el.title = (full || text)", self.js)                                     # the whole text on hover

    def test_rows_keep_their_slot(self):                       # finding 3
        self.assertIn("d.agents.length <= FLOW_SLOTS ? d.agents.slice().sort(bySlot)", self.js)

    def test_one_pop_at_a_time(self):                          # finding 4
        body = self.js[self.js.index("function popSaved"):self.js.index("function callout")]
        self.assertLess(body.index('w.querySelector(".pop")'), body.index("appendChild"))
        self.assertRegex(body, r"if \(cur\) \{[^}]*return; \}")

    def test_counts_with_separators(self):                     # finding 5
        # "Total Agents" and the Warning/Caution Summary since the initech's Nov 12 notes A and B (the summary: its own tile)
        for tile in ("Requests", "Blocked", "Loops stopped"):      # no Total Agents tile since the load review (note 14)
            self.assertRegex(self.js, rf'\["{tile}", fmtCount\(')
        self.assertIn('<span class="value">${f ? fmtCount(w + c) : "…"}</span>', self.js)
        self.assertIn('Watching <span data-count="agents">${fmtCount(k.agents)}</span> agent', self.js)
        self.assertNotRegex(self.js, r'\["(Requests|Warnings|Blocked|Loops stopped)", String\(')

    def test_bloat_label_fits(self):                           # finding 8: "(est.)" moved to the note
        self.assertIn('["Bloat removed", fmtUsdFine(t.saved_usd)', self.js)
        self.assertNotIn('"Bloat removed (est.)"', self.js)
        self.assertIn('+ " (est.)", "saved_usd"', self.js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_slot_order_and_counts_in_node(self):
        pick = lambda start, end: self.js[self.js.index(start):self.js.index(end, self.js.index(start))]
        src = (pick("const SLOT_RANK", "function renderFlowWindow") + pick("const fmtCount", "const fmtTok") +
               "const a = [{name:'zeta',key:'t/zeta',problem:null},{name:'alpha',key:'t/alpha',problem:null},"
               "{name:'mid',key:'t/mid',problem:'warn'},{name:'beta',key:'t/beta',problem:'blocked'}];"
               "const b = a.slice().reverse();"
               "console.log(JSON.stringify([a.sort(bySlot).map(x=>x.name), b.sort(bySlot).map(x=>x.name),"
               " fmtCount(1000), fmtCount(undefined)]));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        order, again, thousand, none = json.loads(r.stdout)
        self.assertEqual(order, ["beta", "mid", "alpha", "zeta"])       # stopped, then caution, then by name
        self.assertEqual(again, order)                                   # whatever order the poll sent
        self.assertEqual(thousand.replace(" ", ",").replace(".", ","), "1,000")
        self.assertEqual(none, "0")


if __name__ == "__main__":
    unittest.main()
