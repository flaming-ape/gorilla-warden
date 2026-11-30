# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 18 (R2): the README's opening in his words, US spelling; the details it drops stay in docs/WHAT-IT-DOES.md."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class ReadmeOpeningTest(unittest.TestCase):
    def test_kens_text(self):
        r = read("README.md")
        for line in ("Your agents send their requests through Gorilla Warden, which passes them on to the provider "
                     "and does four things:",
                     "1. **Limits:** a daily or hourly budget in dollars or tokens per agent",
                     "2. **Shows what each agent uses:**", "3. **Trims waste:**", "4. **Fair share:**",
                     "**When Disarmed (Watch only),** Gorilla Warden still watches every agent",
                     "Advanced: config-file names for all of this (on_limit, allowed_paths, [admission] max_wait_s"):
            self.assertIn(line, r)
        self.assertNotIn("**Gauge:**", r)
        self.assertIn("## Advanced: run the proxy alone (config file)", r)     # the section the Advanced line names
        self.assertIn("## Known limits", r)

    def test_us_spelling(self):
        for rel in ("README.md", "docs/WHAT-IT-DOES.md"):
            self.assertEqual(re.findall(r"\b(colour|behaviour|recognis|centre|favour|licence)\w*", read(rel), re.I),
                             [], rel)

    def test_dropped_details_kept_in_what_it_does(self):
        w = read("docs/WHAT-IT-DOES.md")
        for d in ("X-GW-Warning", "429 with retry-after", "max_wait_s", "allowed_paths", "32,768", "stand-in price"):
            self.assertIn(d, w)


if __name__ == "__main__":
    unittest.main()
