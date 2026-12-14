"""Add an agent: a note when the agent's daily limit is above the total for all agents (initech, Nov 26, 1.1 list #4).

After a normal setup the total is $50 a day; an agent added with $80 a day stops at $50 first. The total is never
raised for the user (initech, Nov 26: "never raise a limit silently"), so the form says so instead. Only for "Stop": an
agent set to "Just warn me" is only warned at the total (gw/guard.py check turns every limit into a warning for it)."""
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name):
    with open(os.path.join(ROOT, "gw", "static", name), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(shutil.which("node"), "needs node")
class NoteInNode(unittest.TestCase):
    """totalNoteText from the page's own code."""

    def note(self, total, form, effective=None):
        js = read("app.js")
        i = js.index("function totalNoteText")
        src = (js[js.index("const fmtCount = "):js.index("const hhmm = ")]
               + f"let STATE = {json.dumps({'limits': {'total': total, **({'total_effective': effective} if effective else {})}})};"
               + js[i:js.index("function watchTotalNote", i)]
               + f"console.log(JSON.stringify(totalNoteText({json.dumps(form)})));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout)

    def test_budget_above_the_total(self):     # The initech's example, word for word
        self.assertEqual(self.note({"max_usd_per_day": 50}, {"max_usd_per_day": "80", "on_limit": "block"}),
                         "Your total for all agents is $50 a day, so this agent will stop at $50. "
                         "Raise it on the Limits tab.")

    def test_no_budget_is_above_any_total(self):
        self.assertIn("will stop at $50.", self.note({"max_usd_per_day": 50}, {"max_usd_per_day": "", "on_limit": "block"}))

    def test_no_note_at_or_under_the_total(self):
        for own in ("20", "50", "49.99", "0"):
            self.assertEqual(self.note({"max_usd_per_day": 50}, {"max_usd_per_day": own, "on_limit": "block"}), "", own)

    def test_no_note_without_a_total(self):
        self.assertEqual(self.note({}, {"max_usd_per_day": "80", "on_limit": "block"}), "")

    def test_no_note_for_just_warn_me(self):    # the total only warns such an agent
        self.assertEqual(self.note({"max_usd_per_day": 50}, {"max_usd_per_day": "80", "on_limit": "warn"}), "")

    def test_the_enforced_total_counts(self):   # the config file's [machine] can be lower than the dashboard's
        self.assertIn("will stop at $30.", self.note({"max_usd_per_day": 50}, {"max_usd_per_day": "40", "on_limit": "block"},
                                                     effective={"max_usd_per_day": 30, "max_tokens_per_day": None}))

    def test_cents_and_tokens(self):
        self.assertIn("is $12.50 a day, so this agent will stop at $12.50.",
                      self.note({"max_usd_per_day": 12.5}, {"max_usd_per_day": "80", "on_limit": "block"}))
        got = self.note({"max_tokens_per_day": 1000000}, {"max_tokens_per_day": "2000000", "on_limit": "block"})
        self.assertEqual(got, "Your total for all agents is 1,000,000 tokens a day, so this agent will stop at "
                              "1,000,000 tokens. Raise it on the Limits tab.")
        # a form without the dollar field (the subscription flow) says nothing about dollars
        self.assertEqual(self.note({"max_usd_per_day": 50}, {"max_tokens_per_day": "5", "on_limit": "block"}), "")


class BothFormsCarryIt(unittest.TestCase):
    def test_simple_flow_and_every_setting_form(self):
        js, html = read("app.js"), read("index.html")
        step4 = js[js.index("ADD.step === 4"):js.index('$("#add-agent-form").addEventListener("submit"')]
        self.assertIn("${TOTAL_NOTE}", step4)
        self.assertIn('watchTotalNote($("#add-agent-form"));', step4)
        form = html[html.index('<form id="agent-form"'):html.index("</form>", html.index('<form id="agent-form"'))]
        self.assertRegex(form, r'<p class="noprice total-note hidden" role="note"></p>')
        self.assertIn('watchTotalNote($("#agent-form"))', js)
        # the note reads the total from the page's state; nothing raises the total from these forms
        self.assertNotRegex(step4, r"/api/limits")
        self.assertEqual(len(re.findall(r"/api/limits", js)), 1)    # only the Limits tab's own form saves it


if __name__ == "__main__":
    unittest.main()
