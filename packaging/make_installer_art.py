# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The Windows installer's side panel (Welcome and Finish pages) from the official full Flaming Ape logo
(initech, Nov 12: a private folder, the only place the full logo goes).

    python packaging/make_installer_art.py <full logo .jpg> [packaging/windows/welcome.bmp]

The logo is wide (1792x1008) and the panel is tall (164x314), so its parts are stacked: the head, "Flaming Ape LLC",
then the two tagline lines, on its own black. Drawn at 2x (328x628): the installer is DPI-aware and NSIS fits the
picture to the panel, so it stays sharp at 200-225% Windows scaling. Run once when the logo changes; needs Pillow
(not a build requirement: the .bmp is committed).
"""
import os
import sys

from PIL import Image, ImageDraw

SCALE = 2
# boxes in the 1792x1008 original: (left, top, right, bottom) and the width each gets on the 2x panel
HEAD, HEAD_W = (690, 30, 1100, 556), 200
TITLE, TITLE_W = (325, 556, 1485, 845), 304           # "Flaming Ape", "LLC" and the scrolls
LINE1, LINE1_W = (600, 786, 1210, 872), 262           # "We don't create AI."
LINE2, LINE2_W = (480, 868, 1340, 962), 304           # "We help you interface with it."
GAPS = (0, 6, 4, 2)


def panel(src: str) -> Image.Image:
    im = Image.open(src).convert("RGB")
    if im.size != (1792, 1008):
        sys.exit(f"{src}: expected the 1792x1008 official logo, got {im.size[0]}x{im.size[1]}")
    title = im.crop(TITLE)
    # the first tagline line sits between the scrolls: blank it here, it is drawn larger on its own
    ImageDraw.Draw(title).rectangle((560 - TITLE[0], 786 - TITLE[1], 1230 - TITLE[0], TITLE[3] - TITLE[1]), fill=(0, 0, 0))
    parts = [(im.crop(HEAD), HEAD_W), (title, TITLE_W), (im.crop(LINE1), LINE1_W), (im.crop(LINE2), LINE2_W)]
    scaled = [p.resize((w, round(p.height * w / p.width)), Image.LANCZOS) for p, w in parts]
    w, h = 164 * SCALE, 314 * SCALE
    out = Image.new("RGB", (w, h), (0, 0, 0))
    y = (h - sum(s.height for s in scaled) - sum(GAPS)) * 2 // 5        # a little above the middle
    for s, g in zip(scaled, GAPS):
        y += g
        out.paste(s, ((w - s.width) // 2, y))
        y += s.height
    return out


def main(argv: list[str]) -> int:
    if not argv:
        sys.exit(__doc__)
    dest = argv[1] if len(argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows", "welcome.bmp")
    panel(argv[0]).save(dest, "BMP")
    print(dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
