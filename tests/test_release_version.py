# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The release's version number (packaging/make_zip.py VERSION) must be one the installed versions understand.

Found Nov 29 (R5 pre-check): every released version's daily check (gw/updatecheck.py, the same rule since 0.6.0;
0.6.4 = 1734cff) accepts only plain numbers like 0.7.0. One version with a suffix ("0.7.0-beta", "1.0.0b1") in the
update file makes 0.6.4 refuse the WHOLE file, so no 0.6.x install would ever be offered the beta; and a beta
carrying such a number reads its own version as unknown, so it is never offered a later fix either. publish ->
draft refuses such a file too, but only after the release run (about 40 min plus Windows signing). This test
stops it at the gate, before any release run.
"""
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))

from gw import updatecheck  # noqa: E402

# 0.6.4's own rule, copied from its gw/updatecheck.py (1734cff): what every install out there checks.
RELEASED_RULE = re.compile(r"^\d{1,4}(\.\d{1,4}){1,3}$")
LAST_RELEASE = "0.6.4"


class ReleaseVersionTest(unittest.TestCase):
    def setUp(self):
        import make_zip
        self.v = make_zip.VERSION

    def test_plain_number_the_installed_versions_accept(self):
        self.assertRegex(self.v, RELEASED_RULE,
                         f"VERSION {self.v!r}: 0.6.x installs refuse an update file with this number; "
                         "use plain numbers like 0.7.0")
        self.assertTrue(updatecheck._VERSION.fullmatch(self.v),
                        f"VERSION {self.v!r}: this build couldn't recognise its own version")

    def test_not_older_than_the_last_release(self):
        self.assertGreaterEqual(updatecheck._vt(self.v), updatecheck._vt(LAST_RELEASE),
                                f"VERSION {self.v!r} is older than {LAST_RELEASE}: installs would never be offered it")

    def test_rule_unchanged_since_0_6_4(self):
        """If this build's rule ever widens, released installs still use the old one: this test keeps both in view."""
        for v in ("0.7.0", "1.0", "0.6.4.1"):
            self.assertTrue(RELEASED_RULE.fullmatch(v) and updatecheck._VERSION.fullmatch(v), v)
        for v in ("0.7.0-beta", "1.0.0b1", "0.7.0+u1", "v0.7.0"):
            self.assertIsNone(RELEASED_RULE.fullmatch(v), v)


if __name__ == "__main__":
    unittest.main()
