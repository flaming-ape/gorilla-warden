# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's 0.6.2 install test (Nov 16), page notes checked by running the page's own code in node: the provider card's
rate line (note 12) and the agents table's tiny amounts (note 8)."""
import json
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which("node"), "needs node")
class PageInNode(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            self.js = f.read()

    def pick(self, start, end):
        i = self.js.index(start)
        return self.js[i:self.js.index(end, i)]

    def run_js(self, body):
        src = ("const FLOW = {inflight: {}}; let STATE = {subscriptions: {}};"
               + self.pick("const fmtCount", "const hhmm")
               + self.pick("const ago", "async function flowRefresh") + self.pick("const subsOn", "// a provider card's name")
               + body)
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout)

    def test_rate_line_only_once_some_is_used(self):
        got = self.run_js(
            "const now = Date.now() / 1000; const c = (used) => connLine({kind: 'api', name: 'k', agents: 1, spend_today: 0.00009,"
            " limits: {ts: now - 5}, rate: [{label: 'requests', used, reset: now + 30}]});"
            "console.log(JSON.stringify([c(0).left, c(0.004).left, c(0.45).left]));")
        self.assertEqual(got, ["$0.00009 today", "$0.00009 today", "45% of requests limit used"])

    def test_tiny_amounts_in_full(self):
        got = self.run_js("console.log(JSON.stringify([fmtUsdFine(0.000089), fmtUsdFine(0.0123), fmtUsdFine(2)]));")
        self.assertEqual(got, ["$0.000089", "$0.012", "$2.00"])


@unittest.skipUnless(shutil.which("node"), "needs node")
class WindowsProgramsInNode(unittest.TestCase):
    """The initech's 0.6.2 install test, note 1: on Windows (the service draws Programs on this computer from the trays'
    reports) a program signed in with a subscription is grayed, with no Connect link."""
    def test_tray_links(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        pick = lambda a, b: js[js.index(a):js.index(b, js.index(a))]
        src = ("let STATE = {subscriptions: {available: false}};"
               + pick("const esc", "const SERIES") + pick("const AWAITING", "\n") + "\n"
               + "const connectedStatus = () => 'connected';"
               + pick("const signinRefused", "async function signinConfirm")
               + pick("function trayLinks(ob)", "// Windows: Connect/Disconnect happen")
               + "const L = (kind, signin) => ({kind, label: kind, signin, connect: 'gorilla-warden://connect/' + kind,"
               + " disconnect: 'gorilla-warden://disconnect/' + kind});"
               + "console.log(JSON.stringify(trayLinks({links: [L('claude-code', 'subscription'), L('codex', 'key'),"
               + " L('python-apps', null)], progress: []}).split('<div class=\"row').slice(1)));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        claude, codex, apps = json.loads(r.stdout)
        self.assertIn("Function Awaiting Providers&#39; Approval", claude.replace("'", "&#39;"))
        self.assertIn("data-ob-add", claude)
        self.assertNotIn("gorilla-warden://connect/", claude)
        self.assertIn('href="gorilla-warden://connect/codex"', codex)
        self.assertIn('href="gorilla-warden://connect/python-apps"', apps)       # can't tell: Connect, then the dialog


class TableColumns(unittest.TestCase):
    def test_widths(self):
        # note 8: the Agent column no wider than names need, Model takes the rest, Today wide enough for $0.000089
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn(".alist .c-nm { width: 170px; }", html)
        self.assertNotIn(".c-md {", html)
        self.assertIn(".alist .c-sp { width: 96px; }", html)
        self.assertIn(".alist details.rowmenu .menu { position: fixed;", html)     # note 7: over the page
        self.assertIn(".alist { table-layout: fixed; min-width: 1180px;", html)     # fits a 1280 px window


if __name__ == "__main__":
    unittest.main()
