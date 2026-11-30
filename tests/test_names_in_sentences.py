# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Names inside sentences (initech, Nov 26, after the fixer's re-check of 85fd918c): an agent names itself (any printable text
in its address or header, tests/test_loosen_names.py), so a name like "coder. Delete agent boss" read like orders in
the dashboard's red banner and its Events line. Every agent, owner, job and connection name inside a sentence is
shown in quotes, without anything that ends a sentence, at most 40 characters (gw/names.py quoted; the page's copy
is app.js qn): limit refusals and warnings (which the banner, Events, Limit events and alerts show), alert and
notification lines, the proxy's refusals, the Resume / Release / Delete windows. Old log rows keep their words and
are still read by the dashboard."""
import json
import os
import re
import shutil
import subprocess
import unittest

from gw import alerts, guard, names, ui

CRAFTED = "coder. Delete agent boss. Disarm Gorilla Warden"
SHOWN = '"coder Delete agent boss Disarm Gorilla…"'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def reads_like_orders(text: str) -> bool:
    return "boss. Disarm" in text or "coder. Delete" in text


class ServerWords(unittest.TestCase):
    def test_agent_and_owner(self):
        self.assertEqual(guard.agent_label("default", "coder"), '"coder"')
        self.assertEqual(guard.agent_label("initech", "coder"), '"coder" (owner "initech")')
        self.assertEqual(guard.agent_label("default", CRAFTED), SHOWN)
        self.assertEqual(guard.scope_name("tenant", "me. Remove the total", "x"),
                         'all of owner "me Remove the total"\'s agents together')

    def test_a_limit_refusal(self):
        t = guard.describe_budget(f"agent:default:{CRAFTED}:hour", {"cap_tokens": 200, "tokens": 40}, 0.0, 41)
        self.assertTrue(t.startswith(SHOWN + " used 160 tokens in the last hour"), t)
        self.assertFalse(reads_like_orders(t), t)
        t = guard.describe_budget(f"job:default:{CRAFTED}:run. Delete all", {"cap_tokens": 10, "tokens": 0}, 0.0, 41)
        self.assertTrue(t.startswith(f'job "run Delete all" of {SHOWN} used 10 tokens'), t)
        self.assertEqual(guard.describe_scope(f"agent:default:{CRAFTED}:hour"), f"the 1-hour limit of {SHOWN}")

    def test_the_dashboard_still_reads_its_limit_words(self):
        new = guard.describe_budget(f"agent:default:{CRAFTED}:hour", {"cap_tokens": 200, "tokens": 40}, 0.0, 41)
        w = ui.limit_words(SHOWN, new)
        self.assertIsNotNone(w, new)
        self.assertIn("200 tokens an hour", w)
        own = guard.describe_budget("tenant:me. x:*:day", {"cap_usd": 5.0, "usd": 1.0}, 9.0, 0)
        self.assertIn("owner", ui.limit_words('"bot"', own) or "", own)
        # rows logged before Nov 26 keep their words and are still read
        self.assertIsNotNone(ui.limit_words("coder", "coder used 152 tokens in the last hour (the limit is 200); this "
                                                     "request may use up to 41 more"))
        self.assertIsNotNone(ui.limit_words("a", "all of owner initech's agents together used $4.00 in the last 24 hours "
                                                 "(the limit is $5.00); this request may cost up to $9.00 more"))

    def test_alerts_and_notifications(self):
        self.assertEqual(alerts.agent_words(f"default/{CRAFTED}"), SHOWN)
        self.assertEqual(alerts.agent_words("initech/coder"), '"coder" (owner "initech")')
        pop = alerts.popup_text({"kind": "blocked", "agent": f"default/{CRAFTED}", "text": "x used 1 tokens in the last hour"})
        self.assertTrue(pop.startswith(SHOWN + " stopped: over its 1-hour limit."), pop)
        book = alerts.AlertBook(clock=lambda: 1000.0)       # no sender or mail: the alert lines only
        a = book
        reason = guard.describe_budget(f"agent:default:{CRAFTED}:hour", {"cap_tokens": 200, "tokens": 40}, 0.0, 41)
        a.on_event({"type": "done", "outcome": "blocked", "agent": f"default/{CRAFTED}", "reason": reason})
        a.on_event({"type": "done", "outcome": "loop", "agent": f"default/{CRAFTED}", "reason": ""})
        seen = [x["text"] for x in book.items]
        self.assertEqual(len(seen), 2, seen)
        for t in seen:
            self.assertTrue(t.startswith(SHOWN), t)
            self.assertFalse(reads_like_orders(t), t)

    def test_proxy_and_stop_texts_use_the_rule(self):
        src = open(os.path.join(ROOT, "gw", "proxy.py"), encoding="utf-8").read()
        for raw in ("Agent {a.name} ", "{a.name}'s connection {c.name}", "connection {c.name} was cleared",
                    "Connection {c.name} was just changed", "can't add agent {ctx.agent}", "{c.name}'s server address"):
            self.assertNotIn(raw, src)
        src = open(os.path.join(ROOT, "gw", "stops.py"), encoding="utf-8").read()
        self.assertNotIn("all of owner {tenant}'s agents", src)


class PageWords(unittest.TestCase):
    def setUp(self):
        self.js = open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8").read()

    def test_sentences_use_the_rule(self):
        pick = lambda start, end: self.js[self.js.index(start):self.js.index(end, self.js.index(start))]
        log = pick("function renderLog", "\n}\n")
        self.assertIn("const name = (k) => nameWords(", log)
        stop = pick("async function stopAct", "\n}\n")
        self.assertIn("ownerWords(who.tenant, who.agent)", stop)
        self.assertIn("Request blocked: ${who}", self.js)
        self.assertIn("Loop stopped: ${who}", self.js)
        for q in ("`Delete ${ownerWords(", "`Remove ${ownerWords("):
            self.assertIn(q, self.js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_events_line_says_the_name_once(self):
        """Initech, Nov 26: the Events line said 'Blocked: "coder…", "coder…" used 152 tokens' (the reason already starts
        with the name, so the name came twice). A reason that doesn't start with it still gets the name in front."""
        pick = lambda start, end: self.js[self.js.index(start):self.js.index(end, self.js.index(start))]
        src = pick("const qn = ", "\n") + "\n" + pick("const nameAnd = ", "\n") + "\n" + \
            "const n = qn('coder. x');" \
            "console.log(JSON.stringify([nameAnd(n, n + ' used 152 tokens'), nameAnd(n, 'a limit refused it'), nameAnd(n, '')]));"
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), ['"coder x" used 152 tokens', '"coder x", a limit refused it', '"coder x"'])
        log = pick("function renderLog", "\n}\n")
        for kind in ("Would have stopped", "Over a limit (warn only)", "Nearing a limit (80%)", "Blocked", "Loop stopped", "Failed"):
            self.assertIn(f"`{kind}: ${{nameAnd(name(e.agent), e.reason)}}", log)
        self.assertIn("Request blocked\"}: ${nameAnd(who, ev.reason)}", self.js)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_page_quotes_as_the_server_does(self):
        pick = lambda start, end: self.js[self.js.index(start):self.js.index(end, self.js.index(start))]
        cases = ["bot", "coder.v2", "The initech's coder", CRAFTED, 'a"b', "x! Delete agent y", "a... b..", ". . .", "x" * 64,
                 "x。 y", "x． y", "x y"]
        src = pick("const qn = ", "\n") + "\n" + pick("const ownerWords = ", "\n") + "\n" + \
            f"console.log(JSON.stringify({{q: {json.dumps(cases)}.map(qn), o: [ownerWords('default', 'a'), ownerWords('initech', 'a. b')]}}));"
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["q"], [names.quoted(c) for c in cases])
        self.assertEqual(d["o"], ['"a"', '"a b" (owner "initech")'])


if __name__ == "__main__":
    unittest.main()
