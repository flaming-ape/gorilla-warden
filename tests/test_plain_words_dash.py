# Copyright 2026 Flaming Ape LLC. SPDX-License-Identifier: Apache-2.0
"""The initech's standing order (Nov 18): every word a user sees on the dashboard is for a non-technical person; technical
details only on a small Advanced line. The approved rewrites D1-D38 (plain-words audit), pinned where the old wording
was not already pinned elsewhere."""
import os
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as f:
        return f.read()


class PlainWordsDashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js, cls.html = read("gw", "static", "app.js"), read("gw", "static", "index.html")

    def test_error_lines_keep_the_code_off_the_main_words(self):         # D3
        self.assertIn("Gorilla Warden ran into a problem. Try again. If it keeps happening, use Report a bug.\\n"
                      "Advanced: error code ${r.status}.", self.js)
        # the "Advanced:" part of a message goes on its own line under it
        self.assertIn(".err, .check { white-space: pre-line; }", read("gw", "static", "index.html"))
        self.assertIn("That didn't work. Try again, or reload the page.\\nAdvanced: error code ${r.status}.", self.js)
        self.assertNotIn(': "HTTP " + r.status));', self.js)        # (the live stream's own error is never shown)
        self.assertIn("(data.advanced ? `\\nAdvanced: ${data.advanced}` : \"\")", self.js)    # a server's own details

    def test_part_down_says_agents_are_stopped_early_not_passed(self):  # D4, as gw/admission.py does
        self.assertIn("\"⚠ Part of Gorilla Warden isn't answering\"", self.js)
        self.assertIn("Limits still apply, but agents may be stopped a little early until it's back.", self.js)
        self.assertIn("Advanced: the admission process is down; each proxy worker keeps to its own share of the limits.",
                      self.js)
        self.assertNotIn("Fair share degraded", self.js)

    def test_cannot_save_names_the_file_only_on_advanced(self):          # D5
        self.assertIn("⚠ Gorilla Warden can't save usage right now. Agents keep working", self.js)
        self.assertIn("Advanced: Gorilla Warden ${esc(s.error)}; held in memory until the database is writable.", self.js)

    def test_advanced_lines_are_small_and_muted(self):
        rule = self.html[self.html.index(".adv-line {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("font-size: 12px", rule)
        self.assertIn("color: var(--muted)", rule)
        # a check line shows a result's Advanced part under it (Connect's changed list, a server's details)
        self.assertIn('s.className = "adv-line"; s.style.display = "block"; s.textContent = adv;', self.js)
        self.assertIn('const advanced = r.changed && r.changed.length ? "changed " + r.changed.join("; ") : "";', self.js)

    def test_no_jargon_left_on_main_lines(self):
        for old in (")} req/min", "in flight`", "default upstream", "Kept by Reset", "API-billed requests",
                    "no-price models at", "extra API calls:", "no release key", "signed table",
                    "notify-send and a desktop session). Use this browser", "Delete this connection?",
                    "Owner (tenant", "max_tokens, so a stop-mode limit"):
            self.assertNotIn(old, self.js + self.html, old)

    def test_owner_shown_only_when_not_default(self):                     # D31
        self.assertIn('const ownerName = (tenant, name) => tenant === "default" ? name : `${name} (owner: ${tenant})`;',
                      self.js)
        self.assertNotIn('confirmDlg(`Delete ${a.tenant}/${a.name}?`', self.js)
        self.assertNotIn('<h2>Settings for ${esc(a.tenant + "/" + a.name)}</h2>', self.js)

    def test_subscription_agent_in_a_build_without_pass_through(self):   # Initech, Nov 18
        self.assertIn('if (c && c.kind === "subscription" && !subsOn()) return {intro: AWAITING + ". Use an API key for now.", '
                      'blocks: []};', self.js)
        self.assertIn('const AWAITING = "Function Awaiting Providers\' Approval";', self.js)

    def test_connect_steps_are_numbered_per_system(self):                 # D21, D22
        self.assertIn("Open <b>PowerShell</b> (Start menu, type PowerShell).", self.js)
        self.assertIn("This tells the agent to send its requests through Gorilla Warden. It lasts until you close that window.",
                      self.js)
        self.assertIn('["Codex CLI, Windows (PowerShell)", `$env:GW_TOKEN = "${tok}"\\ncodex`, "codex-win"]', self.js)
        self.assertIn('.connect-steps[data-os-now="win"] [data-os-steps="unix"]', self.html)

    def test_mac_first_run_page_unchanged(self):                          # approved word for word (Nov 18)
        self.assertIn('const MAC_SETUP_CMD = "sudo /Library/GorillaWarden/app/gorilla-warden admin reset-password '
                      '--type-password";', self.js)
        self.assertIn("On a Mac, the password is set outside the browser, so no other program can set it before you.",
                      self.js)


if __name__ == "__main__":
    unittest.main()
