"""The one-time dashboard caution when Windows approves administrator rights without asking (audit 2 item 10)."""
import os
import re
import tempfile
import unittest
from unittest import mock

from gw import uaccaution
from tests.test_ui import UITest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ReasonTest(unittest.TestCase):
    def test_windows_settings(self):
        r = lambda v: uaccaution.reason(lambda: v, platform="win32")
        self.assertEqual(r({"EnableLUA": 0, "ConsentPromptBehaviorAdmin": 5}), "off")
        self.assertEqual(r({"EnableLUA": 0}), "off")
        self.assertEqual(r({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 0}), "no_prompt")   # The initech's workstation
        for asks in (1, 2, 3, 4, 5):
            self.assertIsNone(r({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": asks}))
        self.assertIsNone(r({}))                     # values missing: Windows' defaults ask

    def test_never_a_guess(self):
        def broken():
            raise OSError("access denied")
        self.assertIsNone(uaccaution.reason(broken, platform="win32"))
        for other in ("linux", "darwin"):            # no such prompt there: nothing to read, nothing shown
            self.assertIsNone(uaccaution.reason(lambda: {"EnableLUA": 0}, platform=other))

    @unittest.skipUnless(os.name == "nt", "Windows registry")
    def test_reads_this_computer(self):
        v = uaccaution._read_policy()                # read only; whatever this machine has
        self.assertTrue(set(v) <= {"EnableLUA", "ConsentPromptBehaviorAdmin"})


class SeenTest(unittest.TestCase):
    def setUp(self):
        from gw.registry import Registry
        from gw.vault import Vault
        self.d = tempfile.mkdtemp()
        self.reg = Registry(os.path.join(self.d, "u.db"), Vault(os.path.join(self.d, "k")))
        self.addCleanup(self.reg.close)

    def test_shown_until_got_it_and_again_for_the_other_reason(self):
        self.assertIsNone(uaccaution.caution(self.reg, why=""))
        self.assertEqual(uaccaution.caution(self.reg, why="no_prompt"), {"reason": "no_prompt"})
        uaccaution.seen(self.reg, why="no_prompt")
        self.assertIsNone(uaccaution.caution(self.reg, why="no_prompt"))
        self.assertEqual(uaccaution.caution(self.reg, why="off"), {"reason": "off"})
        uaccaution.seen(self.reg, why="")            # nothing to say "Got it" to: nothing stored
        self.assertEqual(self.reg.get_setting(uaccaution.SEEN_SETTING), "no_prompt")


class UacCautionUITest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp, asyncTearDown, j = UITest.asyncSetUp, UITest.asyncTearDown, UITest.j

    async def test_state_and_got_it(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        with mock.patch.object(uaccaution, "_cached_reason", return_value=None):
            self.assertIsNone((await self.j("GET", "/api/state"))[1]["uac_caution"])
        with mock.patch.object(uaccaution, "_cached_reason", return_value="no_prompt"):
            self.assertEqual((await self.j("GET", "/api/state"))[1]["uac_caution"], {"reason": "no_prompt"})
            self.assertEqual((await self.j("POST", "/api/uac-caution/seen", {}, headers={}))[0], 403)   # CSRF
            self.assertEqual(await self.j("POST", "/api/uac-caution/seen", {}), (200, {"uac_caution": None}))
            self.assertIsNone((await self.j("GET", "/api/state"))[1]["uac_caution"])
        with mock.patch.object(uaccaution, "_cached_reason", return_value="off"):
            self.assertEqual((await self.j("GET", "/api/state"))[1]["uac_caution"], {"reason": "off"})


class PageTest(unittest.TestCase):
    def test_band_and_steps_in_plain_words(self):
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        band = re.search(r'<div id="uac-caution".*?</div>', html, re.S).group(0)
        self.assertIn('class="hidden"', band)        # only when the dashboard says so
        self.assertIn("without asking", band)
        for jargon in ("UAC", "EnableLUA", "ConsentPromptBehaviorAdmin", "registry"):
            self.assertNotIn(jargon, band)           # plain words on the main line (initech, Nov 18)
        self.assertIn("renderUacCaution(STATE.uac_caution)", js)
        self.assertIn('"/api/uac-caution/seen"', js)
        self.assertIn("Advanced: ${adv}", js)        # the setting's name only on the Advanced line

    def test_a_gap_under_the_band_on_short_screens(self):
        # as the update band's (initech, Nov 19): main's top padding is 6px under 780px high
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("@media (max-height: 780px) { #uac-caution:not(.hidden) ~ main { padding-top: 10px; } }", html)
