"""Active AI Agents and Add/Remove AI Agent (the initech's Nov 10 flight notes 14-19, his 15:42 approval with two changes):
the Agents and Connections tabs become one place to see every agent and one place to add or remove one, with the key
step built in. The guided flow runs in a real browser in harness/ui_walkthrough.py; these check the page's source."""
import os
import re
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


def read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


def section(html, sid):
    i = html.index(f'<section id="{sid}"')
    return html[i:html.index("</section>", i)]


class AddRemoveTabsTest(unittest.TestCase):
    def setUp(self):
        self.html, self.js = read("index.html"), read("app.js")
        self.nav = self.html[self.html.index("<nav>"):self.html.index("</nav>")]

    def test_menu_names(self):
        self.assertEqual(re.findall(r"<button data-view=\"\w+\"[^>]*>([^<]+)</button>", self.nav),
                         ["Dashboard", "Usage", "Limits", "Limit events", "Active AI Agents", "Add/Remove Provider",
                          "Add/Remove AI Agent", "Settings", "Paid Tier Tools (In Development)"])      # Provider: the initech's no-load review, Nov 12

    def test_add_remove_sub_tabs(self):
        sec = section(self.html, "v-connections")
        self.assertEqual(re.findall(r'data-add-tab="(\w+)"[^>]*>([^<]+)<', sec),
                         [("add", "Add an agent"),       # Provider keys: their own tab now (initech, Nov 12)
                          ("programs", "Programs on this computer"), ("remove", "Remove an agent")])
        self.assertIn('id="conn-form"', section(self.html, "v-providers"))
        for sub, el in (("add", 'id="add-flow"'), ("programs", 'id="onboard"'),
                        ("remove", 'id="remove-list"')):
            i = sec.index(f'data-add="{sub}"')
            j = sec.find('data-add="', i + 1)
            self.assertIn(el, sec[i:j if j > 0 else None], sub)

    def test_active_agents_is_the_list_only(self):
        # The initech's change: no "Limits for all agents" sub-tab here; whole-machine limits live on the Limits tab
        sec = section(self.html, "v-agents")
        self.assertIn('id="agents"', sec)
        for gone in ("all-limits-form", "agent-form", "onboard", "subtabs"):
            self.assertNotIn(gone, sec)
        lim = section(self.html, "v-limits")
        self.assertIn('id="all-limits-form"', lim)
        self.assertIn('data-limits-tab="all">Limits for all agents<', lim)

    def test_stop_is_the_default_at_step_4(self):
        # The initech's change: add-agent step 4 defaults to "Stop the agent and warn me" (Gate 1 safety default)
        i = self.js.index("} else if (ADD.step === 4) {")
        step4 = self.js[i:self.js.index("} else {", i)]
        self.assertIn('<select name="on_limit">${modeOptions("block")}</select>', step4)
        self.assertNotIn('modeOptions("warn")', step4)

    def test_a_new_key_at_step_3_is_the_one_the_agent_gets(self):
        # "Add a new key..." while saved keys exist: the list was drawn before the key existed, so setting it chose
        # nothing and the agent was made with no key (connection_id NaN -> null). The new key is added to the list
        # first, and Next refuses a missing key. In a browser: harness/ui_walkthrough.py (saved key and new key).
        i = self.js.index("} else if (ADD.step === 3) {")
        step3 = self.js[i:self.js.index("} else if (ADD.step === 4) {", i)]
        self.assertIn("sel.insertBefore(new Option(name, String(ADD.conn)), sel.querySelector('option[value=\"new\"]'));", step3)
        self.assertIn('if (!Number.isInteger(ADD.conn)) { checkLine($("#add-check"), {ok: false, message: "Choose a provider key first."}); return; }', step3)

    def test_plain_english_first(self):
        # note 19: no tenant or base URL in plain view; they're behind Show details
        add = section(self.html, "v-connections")
        i = add.index('id="agent-adv"')
        self.assertLess(add.index("<details", i - 40), add.index("Owner (agents with the same owner share its limits)"))
        self.assertNotIn("tenant:", add)        # The initech's standing order (Nov 18): no "tenant" on screen
        self.assertIn('<details class="f wide" id="conn-adv"><summary>Show details</summary><label class="f">Server address (base URL)',
                      section(self.html, "v-providers"))
        flow = self.js[self.js.index("function addFlow(step)"):self.js.index("function renderRemove()")]
        for word in ("tenant", "upstream", "base URL"):
            self.assertNotIn(word, re.sub(r"tenant: \"default\"", "", flow), word)

    def test_explainer_and_key_help(self):
        flow = self.js[self.js.index("function addFlow(step)"):self.js.index("function renderRemove()")]
        self.assertIn("is a fixed monthly price", flow)                       # note 16
        self.assertIn("pay as you go, with the actual numbers", flow)
        self.assertIn("Prepay a small amount and turn auto-recharge off", flow)  # note 17
        self.assertIn("AWAITING", flow)        # note 18, builds without pass-through (the initech's review 7, note 2: grayed, the amber line)
        self.assertIn("SUBS_RISK", flow)                                       # note 20, wherever it can be turned on
        self.assertIn('const AWAITING = "Function Awaiting Providers\' Approval";', self.js)

    def test_connect_warns_about_a_refused_sign_in(self):
        # note 15: Connect under Programs keeps the program's own sign-in; without pass-through it's refused. The initech,
        # Nov 15: asked in GW's own dialog (Cancel the default), and only when GW can't tell it uses an API key
        i = self.js.index('el.querySelectorAll("[data-ob]").forEach(b => b.onclick = async () => {')
        handler = self.js[i:self.js.index("onboardAct(b.dataset.ob, b.dataset.kind);", i)]
        self.assertIn('b.dataset.ob === "connect"', handler)
        self.assertIn("signinWarned(p) && !await signinConfirm(p.label)) return;", handler)
        self.assertIn("const signinRefused = () => { const sb = STATE.subscriptions || {}; return !(sb.available && sb.on); };", self.js)
        self.assertIn('return confirmDlg(`Connect ${label} anyway?`, signinWarning(label, STATE.subscriptions || {}), "Connect anyway");', self.js)
        self.assertIn("Gorilla Warden will refuse its requests", self.js)
        self.assertNotIn("confirm(signinWarning", self.js)

    def test_windows_connect_link_warns_too(self):
        # note 15 on Windows: Connect is a gorilla-warden:// link handed to the tray, so the warning is asked on the
        # link's click (GW's own dialog), and the link opens only after Connect anyway
        i = self.js.index('#onboard a[href^="gorilla-warden://connect/"]')
        handler = self.js[i:self.js.index("\n});", i)]
        self.assertIn("if (!(sb.available && sb.on) && !(l && l.signin === \"key\")) {", handler)   # known key: no warning (0.6.2 test, note 1)
        self.assertIn("ev.preventDefault();", handler)
        self.assertIn('signinConfirm(l ? l.label : "This program").then(ok => { if (ok) location.href = a.href; });', handler)

    def test_subscriptions_sub_tab_only_where_it_can_be_on(self):
        sec = section(self.html, "v-settings")
        self.assertIn('data-settings-tab="subs" class="hidden" id="subs-tab">Subscriptions<', sec)
        self.assertIn('id="subs-card" data-settings="subs"', sec)
        self.assertIn('$("#subs-tab").classList.toggle("hidden", !sb.available);', self.js)
        self.assertNotIn('$("#subs-card").classList.remove("hidden")', self.js)

    def test_one_click_connect_status_stays_in_its_own_view(self):
        # Add an agent step 5 offers one-click Connect; its status line is the tab's own (the old pop-up guide, which
        # shared the id, is gone: initech, Nov 11)
        self.assertIn("function autoConnect(a, outId) {", self.js)
        self.assertIn('role="status" id="${outId}"></div>', self.js)
        self.assertIn('auto = autoConnect(a, "add-auto-out");', self.js)
        self.assertIn('b.dataset.auto, a.id, $("#add-auto-out")));', self.js)

    def test_old_popup_guide_removed(self):
        # Initech, Nov 11 18:4x: the pop-up guide's code goes after the re-flight (unreachable since dccaef2)
        self.assertNotIn("function wizard(", self.js)
        self.assertNotIn("wz-", self.js + self.html)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(os.path.dirname(STATIC)), "harness", "wizard_walkthrough.py")))

    def test_daily_check_disclosed_in_setup(self):
        # Initech, Oct 7: the daily check is disclosed in setup with an off switch. The old guide's last step carried it;
        # Add an agent's last step does now, for the first agent (the Settings tab's card has it always)
        # The initech's 0.6.2 install test, note 11: only in a build that checks; one that doesn't has nothing to disclose, and
        # Settings says "Not in this build" (never "Automatic" beside "never checks")
        self.assertIn('(STATE.agents.length === 1 && (STATE.updates || {}).available ? updatesChoice() : "")', self.js)
        self.assertNotIn("this version never checks", self.js)
        self.assertIn('$("#updates-choice").value = u.available ? u.choice || "notify" : "none";', self.js)
        self.assertIn('<option value="none" hidden>Not in this build</option>', self.html)
        self.assertIn("It only downloads: nothing about you, your agents or your usage is ever sent.", self.js)
        self.assertIn('<select id="add-updates"', self.js)
        self.assertIn('$("#add-updates").onchange = async (e) => {', self.js)
        self.assertIn('api("POST", "/api/updates", {choice: e.target.value}); renderUpdates();', self.js)

    def test_no_old_tab_names_left(self):
        code = "\n".join(l for l in self.js.splitlines() if not l.lstrip().startswith("//"))
        for old in ("Agents tab", "Connections tab", "under Connections", "Recent limit events"):
            self.assertNotIn(old, code + self.html.replace("<!-- RECENT LIMIT EVENTS -->", ""), old)

    def test_delete_confirm_names_the_disconnect_button(self):
        # the agent card's button says Disconnect/Reconnect; the Delete confirm pointed to a "Disable" that isn't there
        self.assertIn('"Disconnect" : "Reconnect"', self.js)
        self.assertIn('DELETE_TEXT + "To stop it instead, use Disconnect.", "Delete")', self.js)
        self.assertNotIn("(Disable stops it instead)", self.js)

    def test_one_onboarding_path(self):
        # Initech, Nov 11 18:14: the first run opens a tab, not the old dialog; no "Setup guide" button in the header
        # (the initech's review 8, note 1: the empty Dashboard's Step 1 / Step 2 guides). The initech's 0.6.2 install test, note 5:
        # that tab is Add/Remove Provider (Step 1), not Add an agent
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
            self.assertNotIn('id="wizard"', f.read())
        self.assertNotIn('$("#wizard")', self.js)
        first = re.search(r"else if \(!STATE\.connections\.length && !STATE\.agents\.length && !want\) ([^;]+);", self.js)
        self.assertEqual(first.group(1), 'go("providers")')


if __name__ == "__main__":
    unittest.main()
