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
        self.assertIn('SIGN=(--sign "$APP_ID" --timestamp --keychain "$KC")', t)
        self.assertIn('INSTALLER_SIGN=(--sign "$PKG_ID" --timestamp --keychain "$KC")', t)

    def test_library_check_exception_only_in_the_trial(self):
        t = _text()
        self.assertEqual(t.count("disable-library-validation"), 1)
        trial = t[t.index('if [ "$TRIAL" = 1 ]; then\n  # An ad-hoc'):t.index('elif [ "$REHEARSAL" = 1 ]; then\n  make_signing_keychain')]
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
        for word in ("--password", "app-specific", "always allow", "-p8", "--key "):
            if word == "always allow":
                self.assertIn("not always allow", t)       # the instruction says plain Allow
                continue
            self.assertNotIn(word, t)
        # no key file at all: the copy goes from memory into the temporary keychain (the initech's condition, Nov 28)
        self.assertNotIn(".p12", t)
        self.assertNotIn("security import", t)
        self.assertNotIn("p12pass", t)
        self.assertNotIn("echo \"$kcpass", t)
        raw = _text()
        helper = raw[raw.index("<<'SWIFT'"):raw.index("\nSWIFT\n")]
        for word in ("FileHandle(fileDescriptor", "O_CREAT", "write(to", "createFile", "URLSession", "NWConnection",
                     "socket(", "print("):
            self.assertNotIn(word, helper)                 # writes no file, no network, prints nothing


class FewPasswordWindowsTest(unittest.TestCase):
    """Initech, Nov 27: signing straight from the login keychain asked once per signature (about 20 windows). The two
    identities are copied once into a temporary keychain that codesign and pkgbuild may use; the login keychain is
    never changed; the copy is removed whatever happens."""

    def test_signing_uses_only_the_temporary_keychain(self):
        t = _text()
        signing = [ln for ln in t.splitlines() if re.match(r"\s*(SIGN|INSTALLER_SIGN)=\(--sign \"\$(APP|PKG)_ID", ln)]
        self.assertEqual(len(signing), 3)                  # real codesign, rehearsal codesign, real installer
        for ln in signing:
            self.assertIn('--keychain "$KC"', ln)

    def test_exactly_the_two_identities_are_copied_once(self):
        t = _text()
        self.assertNotRegex(t, r"(?m)^\s*security export\b")     # it would copy every identity, one window per key
        calls = [ln for ln in t.splitlines() if ln.lstrip().startswith('"$WORK/gw-copy-ids"')]
        self.assertEqual(calls, ['  "$WORK/gw-copy-ids" "$SRC_KC" "$KC" "$APP_ID" "$PKG_ID" '
                                 '|| fail "the two keys couldn\'t be copied (see the line above)"'])   # these two only
        self.assertIn("guard hits.count == 1", t)
        self.assertEqual(t.count("make_signing_keychain\n"), 2)   # real and rehearsal; the trial has no keys

    def test_access_only_on_the_temporary_keychain(self):
        t = _text()
        self.assertIn('for path in ["/usr/bin/codesign", "/usr/bin/pkgbuild"] {', t)   # the only apps allowed
        self.assertIn("inp.accessRef = Unmanaged.passUnretained(acc)", t)
        for ln in t.splitlines():
            if "set-key-partition-list" in ln and not ln.lstrip().startswith("#"):
                self.assertIn('"$KC"', ln)
        for cmd in ("set-key-partition-list", "add-trusted-cert", "set-keychain-settings", "delete-keychain",
                    "list-keychains", "default-keychain", "unlock-keychain"):
            for ln in t.splitlines():
                if cmd in ln and not ln.lstrip().startswith("#"):
                    self.assertNotIn("login", ln.replace("login.keychain*) fail", ""), ln)
                    self.assertNotIn("SRC_KC", ln, ln)
        # Dec 1 (macOS 26: codesign --keychain finds nothing outside the search list): the search list is touched
        # only to put the temporary keychain in front while signing, and put back exactly (saved list) after
        lk = [ln.strip() for ln in t.splitlines() if "list-keychains" in ln and not ln.lstrip().startswith("#")]
        self.assertEqual(len(lk), 3, lk)                   # read it, add $KC in front, put it back
        self.assertTrue(all("-d user" in ln for ln in lk), lk)
        self.assertIn('security list-keychains -d user -s "$KC" ${ORIG_LIST[@]+"${ORIG_LIST[@]}"}', t)
        self.assertIn('security list-keychains -d user -s ${ORIG_LIST[@]+"${ORIG_LIST[@]}"}', t)
        self.assertNotIn("default-keychain", t)
        self.assertIn('KC="$WORK/signing.keychain-db"', t)

    def test_clean_up_on_every_exit(self):
        t = _text()
        self.assertIn("trap cleanup EXIT", t)
        self.assertIn("trap 'exit 130' INT TERM HUP", t)
        body = t[t.index("cleanup() {"):t.index("trap cleanup EXIT")]
        self.assertIn('security delete-keychain "$KC"', body)
        self.assertIn('rm -rf "$WORK"', body)
        self.assertLess(body.index("restore_search_list"), body.index("delete-keychain"))   # list first, on every exit
        self.assertLess(t.index("restore_search_list                "), t.index('security delete-keychain "$KC"; KC=""'))
        # the key copies go as soon as the installer is built, before the comparison and Apple's notary step
        self.assertLess(t.index('security delete-keychain "$KC"; KC=""'), t.index("# 5. nothing but"))

    def test_rehearsal_never_signs_a_release(self):
        t = _text()
        self.assertIn('*/login.keychain*) fail "--rehearsal is for a test keychain', t)
        self.assertIn('if [ "$TRIAL" = 1 ] || [ "$REHEARSAL" = 1 ]; then\n  INSTALLER_SIGN=()', t)
        self.assertIn('if [ "$TRIAL" = 1 ] || [ "$REHEARSAL" = 1 ]; then\n  cp "$WORK/out.pkg" "$OUT"', t)
        real = t[t.index("else\n  SRC_KC=\"$(security login-keychain"):t.index('WORK="$(mktemp')]
        self.assertIn("find-identity -v", real)            # a real run uses only valid (trusted) identities

    def test_no_codesign_display_piped_into_grep_q(self):
        """Dec 1, the initech's MacBook: `codesign -dvv | grep -q` under pipefail failed on a real, time-stamped signature
        (grep stops reading, codesign's next write fails). codesign's answer is read in full first."""
        for ln in _text().splitlines():
            if ln.lstrip().startswith("#"):
                continue
            if "codesign -d" in ln:
                self.assertNotRegex(ln, r"codesign -dv+ [^|]*\|\s*grep", ln)
            # under pipefail, `cmd | grep -q` fails whenever cmd is still writing when grep stops (SIGPIPE, 141);
            # the Mac mini (macOS 27) shows it 100 of 100 times for codesign -dvv
            self.assertNotRegex(ln, r"\|\s*grep\s+-[A-Za-z]*q", ln)
        self.assertIn('codesign --verify --strict -R "$REQ"', _text())

    def test_helper_falls_back_to_an_sdk_this_swift_can_read(self):
        """Dec 1, the initech's MacBook: the Command Line Tools defaulted to SDK 27, their Swift 6.3.3 couldn't read it."""
        t = _text()
        self.assertIn('SDKROOT="$sdk" xcrun swiftc', t)
        self.assertIn('MacOSX"$major"*.sdk', t)          # this Mac's own version first
        self.assertLess(t.index('if ! xcrun swiftc'), t.index('SDKROOT="$sdk" xcrun swiftc'))

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
