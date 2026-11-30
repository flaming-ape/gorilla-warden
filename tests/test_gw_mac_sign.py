# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""packaging/gw-mac-sign.sh (the initech's MacBook signs and notarizes the Mac installer): it must rebuild the .pkg with the
same identity and install place as packaging/make_macos_pkg.py, use only Flaming Ape LLC's Developer ID, and keep
the trial's library-check exception out of real signatures. The script itself runs only on macOS (trial on the Mac
mini, Nov 24); these checks read it."""
import os
import re
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "packaging", "gw-mac-sign.sh")
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import make_macos_pkg  # noqa: E402


def _text():
    with open(SCRIPT, encoding="utf-8") as f:
        return f.read()


def _var(text, name):
    m = re.search(rf'^{name}="([^"]*)"', text, re.M)
    return m and m.group(1)


class GwMacSignTest(unittest.TestCase):
    def test_same_package_identity_and_place_as_the_builder(self):
        t = _text()
        self.assertEqual(_var(t, "IDENT"), make_macos_pkg.IDENT)
        self.assertEqual("/" + _var(t, "APP_DIR"), make_macos_pkg.APP)

    def test_flaming_ape_developer_id_only(self):
        t = _text()
        self.assertEqual(_var(t, "TEAM"), "3M7SZDD3AJ")
        self.assertEqual(_var(t, "APP_ID"), "Developer ID Application: Flaming Ape LLC ($TEAM)")
        self.assertEqual(_var(t, "PKG_ID"), "Developer ID Installer: Flaming Ape LLC ($TEAM)")
        self.assertEqual(_var(t, "NOTARY_PROFILE"), "gw-notary")

    def test_hardened_runtime_and_timestamp_on_real_signatures(self):
        t = _text()
        self.assertIn("codesign --force --options runtime", t)
        self.assertIn('SIGN=(--sign "$APP_ID" --timestamp)', t)
        self.assertIn('--sign "$PKG_ID" --timestamp', t)

    def test_library_check_exception_only_in_the_trial(self):
        t = _text()
        self.assertEqual(t.count("disable-library-validation"), 1)
        trial = t[t.index('if [ "$TRIAL" = 1 ]; then\n  # An ad-hoc'):t.index('SIGN=(--sign "$APP_ID" --timestamp)')]
        self.assertIn("disable-library-validation", trial)
        self.assertIn("--sign -", trial)

    def test_same_package_format_as_the_builder(self):
        """An assistant, Nov 27: the release run makes a plain package (pkgbuild alone, no Distribution file); the signed one
        is the same format, and step 5 compares its settings and refuses a Distribution file or any bundle."""
        t = _text()
        self.assertNotRegex(t, r"(?m)^\s*productbuild\b")      # the command; the word is in a comment
        self.assertIn('pkgbuild --root "$ROOT"', t)
        with open(os.path.join(ROOT, "packaging", "make_macos_pkg.py"), encoding="utf-8") as f:
            builder = f.read()
        self.assertNotIn("productbuild", builder)
        self.assertIn("PackageInfo", t)
        self.assertIn("Distribution", t)
        for b in ("*.app", "*.framework", "*.bundle", "Info.plist"):
            self.assertIn(b, t)

    def test_relocation_pinned_as_in_the_builder(self):
        self.assertIn("BundleIsRelocatable false", _text())
        with open(make_macos_pkg.__file__, encoding="utf-8") as f:
            self.assertIn('c["BundleIsRelocatable"] = False', f.read())

    def test_no_secret_handling(self):
        t = _text().lower()
        for word in ("--password", "app-specific", "always allow", "-p8", ".p12", "--key "):
            if word == "always allow":
                self.assertIn("not always allow", t)       # the instruction says plain Allow
                continue
            self.assertNotIn(word, t)

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
