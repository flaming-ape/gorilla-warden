# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The installer's side panel (initech, Nov 12: the full Flaming Ape logo, the only place it goes): a 24-bit BMP at twice
the 164x314 panel (sharp at 200-225% scaling), named on the Welcome/Finish pages."""
import os
import struct
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class InstallerArtTest(unittest.TestCase):
    def test_panel_bitmap(self):
        with open(os.path.join(ROOT, "packaging", "windows", "welcome.bmp"), "rb") as f:
            head = f.read(30)
        self.assertEqual(head[:2], b"BM")
        w, h, _, bits = struct.unpack("<iiHH", head[18:30])
        self.assertEqual((w, abs(h), bits), (328, 628, 24))

    def test_installer_uses_it(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        self.assertIn('!define MUI_WELCOMEFINISHPAGE_BITMAP "${__FILEDIR__}\\welcome.bmp"', nsi)
        self.assertLess(nsi.index("MUI_WELCOMEFINISHPAGE_BITMAP"), nsi.index("!insertmacro MUI_PAGE_WELCOME"))


if __name__ == "__main__":
    unittest.main()
