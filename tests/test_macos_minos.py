# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 18: his Mac runs macOS Tahoe 26.6; GitHub's macos-latest is newer (26.7.2 on the 0.6.4 release run). The
release run checks that every Mach-O file the .pkg installs names a minimum macOS no newer than 26.6
(packaging/check_macos_minos.py). Built here from hand-made Mach-O headers."""
import os
import shutil
import struct
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import check_macos_minos as cm  # noqa: E402
sys.path.pop(0)


def ver(a, b=0, c=0):
    return (a << 16) | (b << 8) | c


def macho(minos=None, old_min=None, platform=1):
    cmds = b""
    n = 0
    if minos is not None:
        cmds += struct.pack("<IIIIII", cm.LC_BUILD_VERSION, 24, platform, ver(*minos), ver(26), 0)
        n += 1
    if old_min is not None:
        cmds += struct.pack("<IIII", cm.LC_VERSION_MIN_MACOSX, 16, ver(*old_min), ver(*old_min))
        n += 1
    cmds += struct.pack("<II", 0x19, 8)     # another load command (LC_SEGMENT_64, cut short) to step over
    n += 1
    head = struct.pack("<IiiIIIII", cm.MH_MAGIC_64, 0x0100000C, 0, 2, n, len(cmds), 0, 0)
    return head + cmds


def fat(*slices):
    off, table, body = 4096, b"", b""
    for s in slices:
        table += struct.pack(">IIIII", 0x0100000C, 0, off + len(body), len(s), 12)
        body += s + b"\0" * (-len(s) % 4096)
    head = struct.pack(">II", cm.FAT_MAGIC, len(slices)) + table
    return head + b"\0" * (off - len(head)) + body


class MinosTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-minos-")
        self.addCleanup(shutil.rmtree, self.d, True)

    def put(self, rel, data):
        p = os.path.join(self.d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_reads_each_kind(self):
        self.assertEqual(cm.minimums(self.put("a", macho(minos=(11, 0)))), [(11, 0, 0)])
        self.assertEqual(cm.minimums(self.put("b", macho(old_min=(10, 13)))), [(10, 13, 0)])
        self.assertEqual(cm.minimums(self.put("c", fat(macho(minos=(11, 0)), macho(minos=(26, 7))))),
                         [(11, 0, 0), (26, 7, 0)])
        self.assertEqual(cm.minimums(self.put("d", macho(minos=(17, 0), platform=2))), [])   # iOS: not macOS
        self.assertIsNone(cm.minimums(self.put("e.py", b"print('hi')\n")))
        self.assertIsNone(cm.minimums(self.put("f.class", struct.pack(">II", cm.FAT_MAGIC, 0x34) + b"\0" * 64)))

    def test_passes_on_26_6_and_names_a_file_that_needs_newer(self):
        self.put("app/gorilla-warden", macho(minos=(11, 0)))
        self.put("app/_internal/libpython3.14.dylib", macho(minos=(10, 13)))
        self.put("app/_internal/aiohttp/_http_parser.so", fat(macho(minos=(11, 0)), macho(minos=(26, 6))))
        self.put("app/_internal/base_library.zip", b"PK\x03\x04")
        self.assertEqual(cm.main(["--max", "26.6", os.path.join(self.d, "app")]), 0)
        bad = self.put("app/_internal/new.so", macho(minos=(26, 7)))
        self.assertEqual(cm.main(["--max", "26.6", os.path.join(self.d, "app")]), 1)
        self.assertIn(os.path.normpath(bad), {os.path.normpath(p) for p, m in cm.scan([os.path.join(self.d, "app")]).items()
                                              if max(m) > (26, 6, 0)})

    def test_nothing_found_fails(self):
        self.put("app/readme.txt", b"hello")
        self.assertEqual(cm.main(["--max", "26.6", os.path.join(self.d, "app")]), 1)

    def test_release_run_checks_the_installed_app(self):
        with open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8") as f:
            wf = f.read()
        i = wf.index("- name: .pkg (build, install the system service, smoke it, uninstall, purge)")
        step = wf[i:wf.index("- uses: actions/upload-artifact", i)]
        self.assertIn("python packaging/check_macos_minos.py --max 26.6 /Library/GorillaWarden/app", step)
        self.assertLess(step.index("check_macos_minos"), step.index("sudo /Library/GorillaWarden/app/uninstall.sh"))


if __name__ == "__main__":
    unittest.main()
