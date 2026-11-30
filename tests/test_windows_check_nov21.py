# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's Windows check of the test installer, Nov 21.

1. The Start menu showed "Gorilla Warden â€“ First-time setup": installer.nsi is UTF-8, but without a byte-order mark
   makensis on Windows reads it as Windows-1252 (on Linux as UTF-8, so local builds looked right). The file now starts
   with the mark; the installer also removes the two garbled shortcuts an earlier build left.
2. "Forgot your password?" on the sign-in page closed by itself: after Sign out, the 15-second alerts check got a
   refusal, which drew the sign-in screen again and closed the fold-out. Now that check stops while signed out, and
   drawing the screen it's already on keeps what the user opened or typed.
(3, the update check's "404", is in tests/test_updatecheck.py.)"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NSI = os.path.join(ROOT, "packaging", "windows", "installer.nsi")
BOM = b"\xef\xbb\xbf"


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8-sig") as f:
        return f.read()


class StartMenuNamesTest(unittest.TestCase):
    def setUp(self):
        with open(NSI, "rb") as f:
            self.raw = f.read()
        self.nsi = self.raw.decode("utf-8-sig")

    def test_the_script_says_it_is_utf8(self):
        self.assertTrue(self.raw.startswith(BOM), "makensis on Windows reads a file without the mark as Windows-1252")
        self.assertIn("Unicode true", self.nsi)

    def test_every_file_makensis_reads_with_non_ascii_has_the_mark(self):
        for name in os.listdir(os.path.dirname(NSI)):
            if name.endswith((".nsi", ".nsh")):
                with open(os.path.join(os.path.dirname(NSI), name), "rb") as f:
                    raw = f.read()
                if any(b > 127 for b in raw):
                    self.assertTrue(raw.startswith(BOM), name)

    def test_names_match_the_forgot_password_steps(self):
        self.assertIn('CreateShortCut "$SMPROGRAMS\\${APP}\\${APP} – First-time setup.lnk"', self.nsi)
        self.assertIn('CreateShortCut "$SMPROGRAMS\\${APP}\\${APP} – Reset password.lnk"', self.nsi)
        self.assertIn("<b>Gorilla Warden – Reset password</b>", read("gw", "static", "index.html"))

    def test_the_garbled_ones_are_removed_on_install_and_both_names_on_uninstall(self):
        garbled = "–".encode("utf-8").decode("cp1252")
        self.assertEqual(garbled, "â€“")
        install = self.nsi[:self.nsi.index('Section "un.${APP}"')]
        for what in ("First-time setup", "Reset password"):
            gone = f'Delete "$SMPROGRAMS\\${{APP}}\\${{APP}} {garbled} {what}.lnk"'
            self.assertLess(install.index(gone), install.index(f'CreateShortCut "$SMPROGRAMS\\${{APP}}\\${{APP}} – {what}.lnk"'))
            self.assertIn(f'Delete "$SMPROGRAMS\\${{APP}}\\${{APP}} – {what}.lnk"', self.nsi[self.nsi.index('Section "un.${APP}"'):])

    def test_no_other_non_ascii_text_in_the_installer(self):
        """Every other screen, message box and uninstaller line is plain ASCII, so nothing else can be misread."""
        garbled = "–".encode("utf-8").decode("cp1252")
        odd = [ln for ln in self.nsi.splitlines() if re.search(r"[^\x00-\x7f]", ln)
               and not ln.lstrip().startswith(";") and "First-time setup" not in ln and "Reset password" not in ln]
        self.assertEqual(odd, [])
        self.assertEqual(sum(ln.count(garbled) for ln in self.nsi.splitlines() if not ln.lstrip().startswith(";")), 2)


class ForgotFoldOutTest(unittest.TestCase):
    def setUp(self):
        self.js = read("gw", "static", "app.js")
        self.auth = self.js[self.js.index("function showAuth("):]
        self.auth = self.auth[:self.auth.index("\n}\n")]

    def test_drawing_the_same_screen_again_keeps_it_as_it_is(self):
        self.assertIn('const again = !$("#auth").classList.contains("hidden") && setupMode === setup;', self.auth)
        self.assertLess(self.auth.index("const again"), self.auth.index("setupMode = setup;"))
        self.assertIn('if (!again) $("#auth-forgot").open = false;', self.auth)
        self.assertIn('if (!again) { $("#auth-show").checked = false; showPw(false); }', self.auth)
        self.assertIn("if (!dialog && !again)", self.auth)
        self.assertEqual(self.auth.count('$("#auth-forgot").open = false'), 1)

    def test_the_alerts_check_stops_while_signed_out(self):
        tick = self.js[self.js.index('const d = await api("GET", "/api/alerts")') - 400:]
        self.assertIn("!getToken()", tick[:tick.index('api("GET", "/api/alerts")')])


if __name__ == "__main__":
    unittest.main()
