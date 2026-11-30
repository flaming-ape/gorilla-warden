# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A bundled install knows its version (Nov 9: no release bundle had a VERSION file, so the dashboard never
offered an update, a problem report said "development copy", and Windows' installer copy compared offers with
its folder name "base")."""
import importlib
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from gw import bugreport, updatecheck

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"))


def manifest(*versions):
    return {"versions": [{"version": v, "rollout": 100} for v in versions]}


class Frozen(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def frozen(self):
        return mock.patch.multiple(sys, create=True, frozen=True, _MEIPASS=self.d)

    def test_bundle_reads_its_own_folder(self):
        with open(os.path.join(self.d, "VERSION"), "w") as f:
            f.write("0.6.1 (817d2cf)\n")
        with self.frozen():
            self.assertEqual(os.path.realpath(updatecheck.version_path()),
                             os.path.realpath(os.path.join(self.d, "VERSION")))
            self.assertEqual(updatecheck.current_version(), "0.6.1")
            self.assertEqual(bugreport.version(), "0.6.1 (817d2cf)")
            self.assertEqual(updatecheck.offer(manifest("0.6.1", "0.7.0"), updatecheck.current_version(), "w1"),
                             {"version": "0.7.0", "urgency": "normal", "notes": ""})

    def test_bundle_without_file(self):   # an old bundle (0.6.0): unknown, never a crash
        with self.frozen():
            self.assertIsNone(updatecheck.current_version())
            self.assertIn("no VERSION file", bugreport.version())

    def test_source_checkout_unchanged(self):   # not frozen: the top of the unpacked zip / checkout
        top = os.path.dirname(os.path.dirname(os.path.abspath(updatecheck.__file__)))
        self.assertEqual(updatecheck.version_path(), os.path.join(top, "VERSION"))


class OfferNeedsAVersion(unittest.TestCase):
    def test_folder_name_is_no_offer_and_no_crash(self):
        p = manifest("0.6.1", "0.7.0")
        for cur in ("base", "", None, "0.6.x", "v0.6.1"):
            self.assertIsNone(updatecheck.offer(p, cur, "w1"), cur)
        self.assertEqual(updatecheck.offer(p, "0.6.1", "w1")["version"], "0.7.0")
        self.assertIsNone(updatecheck.offer(p, "0.7.0", "w1"))


class BuildPutsVersionInBundle(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_version_data(self):
        bb = importlib.import_module("build_bundle")
        with mock.patch.object(bb, "git_rev", return_value="abc1234"):
            args = bb.version_data(os.path.join(self.d, "v"))
        self.assertEqual(args[0], "--add-data")
        src, dest = args[1].rsplit(os.pathsep, 1)
        self.assertEqual(dest, ".")            # sys._MEIPASS itself
        with open(src) as f:
            self.assertEqual(f.read(), f"{bb.VERSION} (abc1234)\n")
        self.assertNotIn(os.path.join("build", "pyinstaller"), src)   # --clean empties PyInstaller's work folder

    def test_main_passes_it_to_pyinstaller(self):
        bb = importlib.import_module("build_bundle")
        seen = []

        def run(a):
            seen.extend(a)
            raise RuntimeError("stop")      # (only the arguments matter here)
        pkg, entry = types.ModuleType("PyInstaller"), types.ModuleType("PyInstaller.__main__")
        entry.run, pkg.__main__ = run, entry
        with mock.patch.dict(sys.modules, {"PyInstaller": pkg, "PyInstaller.__main__": entry}), \
                mock.patch.object(bb, "version_data", return_value=["--add-data", "V" + os.pathsep + "."]), \
                mock.patch.object(bb.shutil, "rmtree"), mock.patch.object(sys, "argv", ["build_bundle.py"]):
            with self.assertRaises(RuntimeError):
                bb.main()
        self.assertIn("V" + os.pathsep + ".", seen)


if __name__ == "__main__":
    unittest.main()
