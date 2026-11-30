# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The source zip installs exactly the tested packages, hash-checked (audit F-009; packaging/pin_requirements.py)."""
import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import pin_requirements as pr  # noqa: E402


def read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class PinnedRequirements(unittest.TestCase):
    def test_zip_list_matches_the_tested_pins(self):
        """Fails after a requirements.txt change until pin_requirements.py is run again."""
        self.assertEqual(pr.check(), [])

    def test_every_tested_pin_is_in_the_zip_list(self):
        have = {(pr._norm(n), v) for n, v, _ in pr.pins(pr.OUT)}
        for n, v, _ in pr.pins(pr.TOP):
            self.assertIn((pr._norm(n), v), have, n)

    def test_check_catches_a_drift_and_a_missing_hash(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "requirements.txt")
            good = pr.render([(n, v, m, ["0" * 64]) for n, v, m in pr.wanted()])
            with open(p, "w", encoding="utf-8") as f:
                f.write(good)
            self.assertEqual(pr.check(p), [])
            with open(p, "w", encoding="utf-8") as f:
                f.write(good.replace("aiohttp==", "aiohttp==0", 1))
            self.assertTrue(pr.check(p))
            with open(p, "w", encoding="utf-8") as f:
                f.write(good + "extra-package==1.0\n")
            self.assertTrue(pr.check(p))

    def test_platform_pin_markers_cover_every_machine_once(self):
        from pip._vendor.packaging.markers import Marker
        for name, _, there, elsewhere in pr.PLATFORM_PINS:
            for sp in ("linux", "win32", "darwin"):
                for machine in ("x86_64", "arm64", "aarch64", "AMD64"):
                    env = {"sys_platform": sp, "platform_machine": machine}
                    self.assertNotEqual(Marker(there).evaluate(env), Marker(elsewhere).evaluate(env), (name, env))

    def test_python_311_extras_are_listed(self):
        """keyring, jaraco.context, aiohttp and aiosignal need these below 3.12/3.13; hash mode needs them listed."""
        names = {pr._norm(n) for n, _, _ in pr.pins(pr.OUT)}
        for n in ("importlib-metadata", "zipp", "backports-tarfile", "typing-extensions"):
            self.assertIn(n, names)

    def test_install_scripts_check_hashes_and_never_upgrade_pip_unpinned(self):
        for rel in ("packaging/install.sh", "packaging/install.bat"):
            s = read(rel)
            self.assertIn("--require-hashes", s, rel)
            self.assertIn("--only-binary=:all:", s, rel)
            self.assertNotIn("--upgrade pip", s, rel)
            self.assertNotIn("get-pip.py", s, rel)

    def test_install_sh_pip_wheel_is_hash_checked(self):
        s = read("packaging/install.sh")
        url = re.search(r"https://files\.pythonhosted\.org/\S+/(pip-[0-9.]+-py3-none-any\.whl)", s)
        self.assertIsNotNone(url)
        self.assertIn(f".venv/{url.group(1)}", s)
        self.assertRegex(s, r'"\$PIP_WHL" [0-9a-f]{64}')


if __name__ == "__main__":
    unittest.main()
