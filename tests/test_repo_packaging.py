# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit 2, F-005: the release-signing tests load the repo's packaging/ scripts even when an installed package
named "packaging" (PyPI's) comes first, so they can't quietly fail to run."""
import os
import re
import subprocess
import sys
import tempfile
import unittest

from tests.repo_packaging import ROOT, load


class RepoPackagingTest(unittest.TestCase):
    def setUp(self):
        # a stand-in for PyPI's "packaging", first on the path, as on a machine where it is installed
        self.fake = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.fake, "packaging"))
        with open(os.path.join(self.fake, "packaging", "__init__.py"), "w") as f:
            f.write("__version__ = '99.0'  # PyPI's packaging stand-in\n")
        self.env = dict(os.environ, PYTHONPATH=self.fake)

    def run_py(self, *args):
        return subprocess.run([sys.executable, *args], cwd=ROOT, env=self.env, capture_output=True, text=True,
                              timeout=600)

    def test_the_stand_in_really_wins_the_old_import(self):
        r = self.run_py("-c", "from packaging import make_manifest")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ImportError", r.stderr)

    def test_release_signing_tests_still_load_and_run(self):
        for mod, least in (("tests.test_make_manifest", 10), ("tests.test_release_check", 10),
                           ("tests.test_publish_workflow", 3)):
            r = self.run_py("-m", "unittest", mod)
            ran = re.search(r"Ran (\d+) test", r.stderr)
            self.assertEqual(r.returncode, 0, mod + "\n" + r.stderr[-2000:])
            self.assertIsNotNone(ran, mod)
            self.assertGreaterEqual(int(ran.group(1)), least, mod)

    def test_load_gives_the_repo_file(self):
        mm = load("make_manifest")
        self.assertEqual(os.path.abspath(mm.__file__), os.path.join(ROOT, "packaging", "make_manifest.py"))
        with self.assertRaises(ImportError):
            load("no_such_script")
