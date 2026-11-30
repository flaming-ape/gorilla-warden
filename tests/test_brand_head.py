# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's re-flight note 6 (Nov 11): the header carries the Flaming Ape gorilla head only (no company name, tagline
or ornaments), about the height of "Gorilla Warden", left of it; the full logo is only in the installer, and the tray
and the browser tab keep the green gauge. Served by the dashboard itself (the page's CSP allows only 'self')."""
import os
import re
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


class BrandHeadTest(unittest.TestCase):
    def test_head_left_of_the_name_and_decorative(self):
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertRegex(html, r'<h1><img class="brand" src="/flaming-ape-head\.png" alt="" width="22" height="22">Gorilla Warden ')
        self.assertRegex(html, r"header h1 \.brand \{ height: 1\.5em;")       # tracks the name's font size
        # the app icon's neon head, black inside (initech, Nov 17): no filter in either theme
        self.assertNotIn("--brand-filter", html)
        self.assertIsNone(re.search(r"header h1 \.brand \{[^}]*filter", html))

    def test_file_is_a_small_png_and_tab_icon_unchanged(self):
        with open(os.path.join(STATIC, "flaming-ape-head.png"), "rb") as f:
            head = f.read()
        self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(head[25], 6)                 # RGBA: a transparent background for both themes
        self.assertLess(len(head), 64 * 1024)

    def test_same_neon_head_as_the_app_icon(self):
        # Initech, Nov 17: the header's head matches the app icon (transparent outside, black inside the head)
        import struct
        import zlib
        with open(os.path.join(STATIC, "flaming-ape-head.png"), "rb") as f:
            head = f.read()
        self.assertEqual(struct.unpack(">II", head[16:24]), (96, 96))
        # decode the PNG (8-bit RGBA, any filter) to look at two pixels
        pos, idat = 8, b""
        while pos < len(head):
            n, kind = struct.unpack(">I4s", head[pos:pos + 8])
            if kind == b"IDAT":
                idat += head[pos + 8:pos + 8 + n]
            pos += 12 + n
        raw, w, bpp, rows, prev = zlib.decompress(idat), 96, 4, [], bytearray(96 * 4)
        for y in range(96):
            ft, line = raw[y * (w * bpp + 1)], bytearray(raw[y * (w * bpp + 1) + 1:(y + 1) * (w * bpp + 1)])
            for i in range(len(line)):
                a = line[i - bpp] if i >= bpp else 0
                b, c = prev[i], prev[i - bpp] if i >= bpp else 0
                if ft == 1:
                    line[i] = (line[i] + a) & 255
                elif ft == 2:
                    line[i] = (line[i] + b) & 255
                elif ft == 3:
                    line[i] = (line[i] + (a + b) // 2) & 255
                elif ft == 4:
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            rows.append(line)
            prev = line
        px = lambda x, y: tuple(rows[y][x * 4:x * 4 + 4])
        self.assertEqual(px(0, 0)[3], 0)                              # transparent outside the head
        r, g, b, a = px(48, 96 * 35 // 100)                           # the forehead: black, solid
        self.assertEqual(a, 255)
        self.assertLess(max(r, g, b), 60)

    def test_route(self):
        from aiohttp.test_utils import AioHTTPTestCase  # noqa: F401  (aiohttp is required)
        with open(os.path.join(os.path.dirname(STATIC), "ui.py"), encoding="utf-8") as f:
            ui = f.read()
        self.assertIn('r.add_get("/flaming-ape-head.png"', ui)
        self.assertIn('r.add_get("/favicon.ico", lambda request: web.FileResponse(os.path.join(STATIC, "gorilla-warden.ico")', ui)


if __name__ == "__main__":
    unittest.main()
