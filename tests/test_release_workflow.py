# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Release builds leave subscription pass-through out unless the run asks for it (initech, Oct 30)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ReleaseWorkflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8") as f:
            self.text = f.read()

    def test_macos_pkg_step_checks_the_system_install(self):
        # The initech's OK, Nov 18 (docs/proposed-release-macos-step.md): the .pkg installs the system service
        i = self.text.index("- name: .pkg (build, install the system service, smoke it, uninstall, purge)")
        step = self.text[i:self.text.index("- uses: actions/upload-artifact", i)]
        for line in ('echo "no setup link in the Installer log"', 'echo "daemon running"', 'echo "data closed to the user"',
                     'echo "user can\'t stop it"', "sudo /Library/GorillaWarden/app/uninstall.sh\n",
                     'echo "daemon removed"', 'echo "settings kept"', "removed with --purge: data and account deleted",
                     # Initech, Nov 19: the two checks Mac round 1 needed a person for
                     'echo "addresses published for the menu bar"', 'echo "Terminal reset-password works"'):
            self.assertIn(line, step)
        self.assertNotIn("/usr/local/lib/gorilla-warden", step)       # the per-user layout is gone
        self.assertNotIn("harness.first_agent", step)
        # both before the uninstall, while the service runs; the addresses read as the user (no sudo)
        u = step.index("sudo /Library/GorillaWarden/app/uninstall.sh\n")
        self.assertLess(step.index('echo "addresses published for the menu bar"'), u)
        self.assertLess(step.index('echo "Terminal reset-password works"'), u)
        line = next(x for x in step.splitlines() if "GorillaWarden Public/addresses.json" in x)
        self.assertNotIn("sudo", line)

    def test_input_defaults_to_off(self):
        m = re.search(r"\n      subscriptions:\n(?:        .*\n)*?        default: (\w+)\n", self.text)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "false")

    def test_every_build_drops_it_by_default(self):
        bundles = re.findall(r"run: python packaging/build_bundle\.py(?! --zip-only)(.*)", self.text)
        self.assertEqual(len(bundles), 2)      # Linux/Windows bundle job and the macOS one
        for rest in bundles:
            self.assertIn("!inputs.subscriptions && '--no-subscriptions'", rest)
        dockers = re.findall(r"run: docker (?:buildx )?build (.*)", self.text)
        self.assertEqual(len(dockers), 2)      # amd64 and arm64
        for rest in dockers:
            self.assertIn("GW_NO_SUBSCRIPTIONS=${{ !inputs.subscriptions && '1' || '' }}", rest)


if __name__ == "__main__":
    unittest.main()
