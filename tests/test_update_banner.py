# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The update banner (initech, Nov 18, option a): "Version X is available. … Update now · Later". Later hides it for
everyone until the next daily check (POST /api/update-later); Update now shows only where the click can do something
(a system install's password prompt, or an install that updates itself); elsewhere the banner says to download."""
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

import gw.ui as gw_ui
from tests.test_system_programs import UIBase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LaterTest(UIBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.last_ok = 1000.0
        offer = lambda *a, **k: {"available": True, "choice": "notify", "last_ok": self.last_ok,
                                 "offer": {"version": "9.9.9"}}
        p = mock.patch.object(gw_ui.updatecheck, "summary", offer)
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)

    async def updates(self):
        st, got = await self.j("GET", "/api/state")
        self.assertEqual(st, 200)
        return got["updates"]

    async def test_later_until_the_next_daily_check(self):
        self.assertEqual((await self.updates())["later"], 0.0)
        st, got = await self.j("POST", "/api/update-later", {})
        self.assertEqual((st, got["later"]), (200, 1000.0))        # = the check that brought the offer
        self.assertEqual((await self.updates())["later"], 1000.0)  # every browser sees the same answer
        self.last_ok = 2000.0                                      # the next daily check
        u = await self.updates()
        self.assertLess(u["later"], u["last_ok"])                  # the banner comes back

    async def test_signed_in_only(self):
        self.assertEqual((await self.j("POST", "/api/update-later", {}, headers={}))[0], 403)   # not the page
        self.assertEqual((await self.j("POST", "/api/logout", {}))[0], 200)
        self.assertEqual((await self.j("POST", "/api/update-later", {}))[0], 401)
        self.assertEqual(self.reg.get_setting("update_later"), None)

    async def test_a_bad_stored_value_reads_as_no_later(self):
        self.reg.set_setting("update_later", "not a number")
        self.assertEqual((await self.updates())["later"], 0.0)


@unittest.skipUnless(shutil.which("node"), "needs node")
class BandInNode(unittest.TestCase):
    """renderUpdateBand from the page's own code, with a stand-in for the page's elements."""

    def band(self, u):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        i = js.index("function renderUpdateBand")
        src = ("const E = {}; const $ = s => E[s] = E[s] || {hidden: true, innerHTML: '', classList: {"
               "toggle(c, on) { if (c === 'hidden') E[s].hidden = on; }, add(c) { if (c === 'hidden') E[s].hidden = true; }}};"
               "const esc = s => String(s).replace(/</g, '&lt;');"
               + js[i:js.index('$("#ub-later")', i)]
               + f"renderUpdateBand({json.dumps(u)});"
               "console.log(JSON.stringify({band: !$('#update-band').hidden, now: !$('#ub-now').hidden,"
               " text: $('#ub-text').innerHTML}));")
        r = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return json.loads(r.stdout)

    U = {"available": True, "choice": "notify", "last_ok": 1000, "offer": {"version": "9.9.9"}}

    def test_self_updating_install_offers_update_now(self):
        got = self.band({**self.U, "installs": True})
        self.assertEqual((got["band"], got["now"]), (True, True))
        self.assertEqual(got["text"], "<b>Update Available, Restart Required after Update</b>")    # Initech, Nov 19: only this

    def test_system_install_offers_update_now(self):
        self.assertTrue(self.band({**self.U, "system": True})["now"])

    def test_an_install_that_cant_update_itself_says_download(self):
        got = self.band({**self.U, "installs": False, "system": False})
        self.assertEqual((got["band"], got["now"]), (True, False))
        self.assertIn("download the new version", got["text"])
        self.assertTrue(got["text"].startswith("<b>Update Available, Restart Required after Update</b><br>"))
        # "release page" is a link to the newest release's page, opened in a new tab (initech, Nov 19)
        from gw import updatecheck
        got = self.band({**self.U, "installs": False, "system": False, "release_page": updatecheck.RELEASE_PAGE})
        self.assertIn('the <a href="https://github.com/flaming-ape/gorilla-warden/releases/latest" target="_blank" '
                      'rel="noopener noreferrer">release page</a> and install it', got["text"])
        self.assertEqual(updatecheck.summary(mock.Mock(get_setting=lambda *a: None), "w")["release_page"],
                         updatecheck.RELEASE_PAGE)

    def test_later_hides_it_until_the_next_check(self):
        self.assertFalse(self.band({**self.U, "installs": True, "later": 1000})["band"])
        self.assertTrue(self.band({**self.U, "installs": True, "later": 1000, "last_ok": 2000})["band"])

    def test_nothing_on_offer_off_or_failed(self):
        self.assertFalse(self.band({**self.U, "offer": None})["band"])
        self.assertFalse(self.band({**self.U, "choice": "off", "installs": True})["band"])
        self.assertFalse(self.band({**self.U, "installs": True, "offer": {"version": "9.9.9", "failed": True}})["band"])
        self.assertFalse(self.band({**self.U, "available": False})["band"])

    def test_the_offer_text_never_reaches_the_band(self):
        self.assertNotIn("<x>", self.band({**self.U, "installs": True, "offer": {"version": "<x>", "notes": "<x>"}})["text"])


class KnownLimitsUpdateLineTest(unittest.TestCase):
    """Initech, Nov 19: no tip on the banner; one plain Known limits line with the measured downtime
    (harness/update_downtime.py: Linux 0.7-0.9 s, Windows 1.6-1.9 s idle; 8.6-10.2 s with an answer coming in;
    The initech's MacBook, Mac round 2 step 12: 0.6 s, and the initech asked for that number in the line)."""
    # The initech's exact wording (Nov 19, second answer: "seconds" was missing)
    LINE = ("Updates restart Gorilla Warden. It's down for a second or two (in our tests: under 1 on a Mac and on Linux, "
            "about 2 on Windows), or up to 10 seconds if an answer is still coming in. Agents' requests wait or fail "
            "during that time, and an answer still in progress is cut off.")
    # Initech, Nov 19: keep 12 hours for the beta, and say so (ui.SESSION_TTL)
    SIGN_IN = ("A dashboard sign-in lasts 12 hours, even if the browser or the computer restarts. On a shared computer, "
               "click Sign out when you're done.")

    def test_in_the_app_and_the_readme(self):
        import re
        for name in (("gw", "static", "index.html"), ("README.md",)):
            with open(os.path.join(ROOT, *name), encoding="utf-8") as f:
                text = re.sub(r"<[^>]+>|\*\*", "", f.read())
            self.assertIn(self.LINE, text, name)
            self.assertIn(self.SIGN_IN, text, name)

    def test_the_sign_in_line_tells_the_truth(self):
        self.assertEqual(gw_ui.SESSION_TTL, 12 * 3600)


class PageWiringTest(unittest.TestCase):
    def test_a_gap_under_the_band_on_short_screens(self):
        # Initech, Nov 19: at 1366x610 the banner touched the tiles; main's top padding is 6px under 780px high
        with open(os.path.join(ROOT, "gw", "static", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("@media (max-height: 780px) { #update-band:not(.hidden) ~ main, #report-offer:not(.hidden) ~ main "
                      "{ padding-top: 10px; } }", html)
        self.assertLess(html.index("main { padding-top: 6px;"), html.index("#update-band:not(.hidden) ~ main"))

    def test_buttons_post_to_the_server(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        i = js.index('$("#ub-later").addEventListener')
        part = js[i:js.index('$("#update-now").addEventListener', i)]
        self.assertIn('api("POST", "/api/update-later"', part)
        self.assertIn('api("POST", "/api/update-now"', part)
        self.assertNotIn("localStorage", part)       # Later is the same for every browser
