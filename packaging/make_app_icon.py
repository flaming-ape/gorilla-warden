# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The app icon and the notification icon (initech, Nov 17, approved from the real-size preview "Icon preview 2026-11-17
v2 (no box)"): the initech's neon gorilla head exactly as in `Flaming Ape LLC/Logos and Pics/GW Program Logo.png` (file share),
black inside the head's outline, transparent outside it (no box), the logo's neon outlines and features on top, its
glow kept see-through outside the outline; centred, proportions kept, never stretched. Every size, 16-256 px (the
solid-orange small head read like a little man). Used for the Windows program and installer (and so Start menu,
taskbar, desktop, Apps & Features), the notification's icons (toast-icon.png) and the dashboard's browser tab.

    python packaging/make_app_icon.py "<GW Program Logo.png>" [gw/static/gorilla-warden.ico]
                                          (also gw/static/tray-*.ico and toast-icon.png beside it)

32-bit BMP entries (16-256 px): Windows, NSIS and the trays' reader (gw/tray_linux.py ico_pixmaps) all take them.
Needs Pillow (not a build requirement: the files are committed); run again only when the art changes.

The tray icons (the initech's review 8, note 8; he picked style A, two-tone, Nov 15): the same head in the state's colour,
a lighter face, dark features, 16-64 px (Windows picks the size by display scaling): Armed, all clear: green, happy;
Armed with a warning not acknowledged: red, angry (the tray blinks it a few seconds when a new one comes); Disarmed
(Watch only): yellow, calm, with an eye mark so it isn't colour alone and a thin dark outline so it shows on a light
taskbar; Gorilla Warden not running: grey.
"""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORANGE = (255, 140, 26)
BG = (20, 20, 20)
INK = BG
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
TRAY_SIZES = (16, 20, 24, 32, 40, 48, 64)
TOAST_SIZE = 128
HEADER_SIZE = 96      # the dashboard header's head (flaming-ape-head.png): 1.5em of 17px, sharp at 3x (initech, Nov 17)
TRAY = {"armed": ((46, 204, 64), "happy", False), "warning": ((230, 40, 40), "angry", False),
        "watch": ((245, 200, 0), "calm", True), "off": ((150, 150, 150), "calm", False)}
# the slow blink's other turn (the initech's 0.6.2 install test, note 3): red until acknowledged, taking turns with this
TRAY_DIM = {"warning-dim": ("warning", 0.3)}


def head_mask(d, fill):
    # skull with the tuft, cheeks, jaw (as in the logo's outline: tall crown, wide cheeks, rounded jaw)
    d.polygon([(256, 18), (300, 60), (330, 52), (345, 95), (380, 110), (395, 170), (150, 170), (160, 110),
               (190, 80), (205, 45), (230, 55)], fill=fill)
    d.ellipse((128, 60, 384, 330), fill=fill)
    d.ellipse((58, 175, 454, 410), fill=fill)
    d.ellipse((120, 230, 392, 500), fill=fill)


def features(d, mood, ink, w):
    if mood == "angry":
        d.line((172, 192, 248, 236), fill=ink, width=w)            # brows down to the middle
        d.line((340, 192, 264, 236), fill=ink, width=w)
        d.ellipse((196, 238, 228, 262), fill=ink); d.ellipse((284, 238, 316, 262), fill=ink)
        d.arc((190, 380, 322, 470), 200, 340, fill=ink, width=w)   # frown
    elif mood == "happy":
        d.arc((170, 180, 250, 250), 200, 340, fill=ink, width=w)   # raised brows
        d.arc((262, 180, 342, 250), 200, 340, fill=ink, width=w)
        d.ellipse((194, 232, 230, 268), fill=ink); d.ellipse((282, 232, 318, 268), fill=ink)
        d.arc((180, 330, 332, 450), 20, 160, fill=ink, width=w)    # smile
    else:   # calm: level brows, straight mouth
        d.line((176, 212, 246, 212), fill=ink, width=w); d.line((266, 212, 336, 212), fill=ink, width=w)
        d.ellipse((196, 234, 228, 262), fill=ink); d.ellipse((284, 234, 316, 262), fill=ink)
        d.line((205, 410, 307, 410), fill=ink, width=w)
    d.ellipse((222, 308, 250, 336), fill=ink); d.ellipse((262, 308, 290, 336), fill=ink)   # nostrils


def neon_head(logo_path, close=11):
    """The approved cut-out (see the docstring), as a square RGBA image the size of the head with its glow."""
    logo = Image.open(logo_path).convert("RGB")
    x0, y0, x1, y1 = logo.convert("L").point(lambda v: 255 if v > 8 else 0).getbbox()    # the head with its glow
    w, h = x1 - x0, y1 - y0
    side, pad, m = int(max(w, h) / 0.94), 20, 12
    big = Image.new("RGB", (side + 2 * pad, side + 2 * pad), (0, 0, 0))
    big.paste(logo.crop((x0 - m, y0 - m, x1 + m, y1 + m)), (pad + (side - w) // 2 - m, pad + (side - h) // 2 - m))
    lum = big.convert("L")
    line = lum.point(lambda v: 255 if v > 40 else 0)
    core = lum.point(lambda v: 255 if v > 150 else 0)          # the neon tube's bright core
    W, H = core.size

    def component(seed):
        c = core.copy()
        ImageDraw.floodfill(c, seed, 77)
        return c.point(lambda v: 255 if v == 77 else 0).load()
    cp = core.load()
    pts = [(x, y) for y in range(H) for x in range(W) if cp[x, y]]
    top, bottom = min(pts, key=lambda p: p[1]), max(pts, key=lambda p: p[1])
    outer, chin = component(top), component(bottom)
    op = [p for p in pts if outer[p]]
    ch = [p for p in pts if chin[p]]
    # the outline ends in two cheek tails short of the chin: join each tip to the nearest point of the chin, so the
    # black follows the head's shape there (no flat shelf), and nothing is black below the join
    cuts = []
    for half in ([p for p in op if p[0] < bottom[0]], [p for p in op if p[0] > bottom[0]]):
        tip = max(half, key=lambda p: p[1])
        near = min(ch, key=lambda q: (q[0] - tip[0]) ** 2 + (q[1] - tip[1]) ** 2)
        ImageDraw.Draw(line).line([tip, near], fill=255, width=3)
        cuts.append((tip, near))
    fill = line.filter(ImageFilter.MaxFilter(close))            # close the small gaps in the outline
    ImageDraw.floodfill(fill, (0, 0), 128)
    inside = fill.point(lambda v: 0 if v == 128 else 255).filter(ImageFilter.MinFilter(close + 4))
    for tip, near in cuts:
        ImageDraw.Draw(inside).polygon([tip, near, (near[0], H), (tip[0], H)], fill=0)
    inside = ImageChops.lighter(inside, core).filter(ImageFilter.GaussianBlur(0.6))
    # outside the head: the glow as see-through orange (its brightness as opacity, its colour undarkened)
    r, g, b = big.split()
    glow = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 0 if v < 14 else min(255, int((v - 14) * 1.06)))
    alpha = ImageChops.lighter(inside, glow)
    px, ap, ins = big.load(), alpha.load(), inside.load()
    out = Image.new("RGBA", big.size, (0, 0, 0, 0))
    op_ = out.load()
    for y in range(H):
        for x in range(W):
            a = ap[x, y]
            if not a:
                continue
            cr, cg, cb = px[x, y]
            i = ins[x, y] / 255
            k = i + (1 - i) * (255 / max(cr, cg, cb, 1))
            op_[x, y] = (min(255, int(cr * k)), min(255, int(cg * k)), min(255, int(cb * k)), a)
    return out.crop((pad, pad, pad + side, pad + side))


def eye_badge(img, color):
    """Watch only's extra mark: an open eye in a dark disc, bottom right (so it isn't colour alone)."""
    d = ImageDraw.Draw(img)
    d.ellipse((322, 322, 512, 512), fill=INK)
    d.ellipse((344, 380, 490, 454), fill=color)
    d.ellipse((392, 392, 442, 442), fill=INK)


def tray_head(color, mood, badge):
    """Style A at 512 px: the head in the state colour, the face lighter, the features dark; the Watch-only icon
    with its eye mark and a thin dark outline (the initech: so it shows on a light taskbar)."""
    from PIL import ImageFilter
    s = 512
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    if badge:      # the outline: the head's shape grown by a few pixels, in dark, under the head
        m = Image.new("L", (s, s), 0)
        head_mask(ImageDraw.Draw(m), 255)
        img.paste(Image.new("RGBA", (s, s), INK + (255,)), (0, 0), m.filter(ImageFilter.MaxFilter(25)))
    d = ImageDraw.Draw(img)
    head_mask(d, color + (255,))
    light = tuple(min(255, int(c + (255 - c) * 0.45)) for c in color)
    face(d, light + (255,))
    features(d, mood, INK + (255,), 30)
    if badge:
        eye_badge(img, color + (255,))
    return img


def face(d, fill):
    d.ellipse((150, 150, 362, 285), fill=fill)          # brow ridge / eye area
    d.ellipse((160, 245, 352, 478), fill=fill)          # muzzle


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, "gw", "static", "gorilla-warden.ico")
    head = neon_head(sys.argv[1])
    imgs = [head.resize((n, n), Image.LANCZOS) for n in SIZES]
    imgs[-1].save(out, format="ICO", bitmap_format="bmp", sizes=[(n, n) for n in SIZES], append_images=imgs[:-1])
    print("written", out)
    for name, (color, mood, badge) in TRAY.items():
        big = tray_head(color, mood, badge)
        ims = [big.resize((n, n), Image.LANCZOS) for n in TRAY_SIZES]
        path = os.path.join(os.path.dirname(out), f"tray-{name}.ico")
        ims[-1].save(path, format="ICO", bitmap_format="bmp", sizes=[(n, n) for n in TRAY_SIZES], append_images=ims[:-1])
        print("written", path)
    # Windows notifications (the initech's 0.6.2 install test, note 4): a PNG, which toasts show (an .ico gave the generic one)
    toast = os.path.join(os.path.dirname(out), "toast-icon.png")
    head.resize((TOAST_SIZE, TOAST_SIZE), Image.LANCZOS).save(toast)
    print("written", toast)
    # the dashboard header's head, the same neon head as the app icon (initech, Nov 17)
    brand = os.path.join(os.path.dirname(out), "flaming-ape-head.png")
    head.resize((HEADER_SIZE, HEADER_SIZE), Image.LANCZOS).save(brand, optimize=True)
    print("written", brand)
    for name, (base, alpha) in TRAY_DIM.items():
        color, mood, badge = TRAY[base]
        big = faded(tray_head(color, mood, badge), alpha)
        ims = [big.resize((n, n), Image.LANCZOS) for n in TRAY_SIZES]
        path = os.path.join(os.path.dirname(out), f"tray-{name}.ico")
        ims[-1].save(path, format="ICO", bitmap_format="bmp", sizes=[(n, n) for n in TRAY_SIZES], append_images=ims[:-1])
        print("written", path)


def faded(img, alpha):
    """The same icon, see-through: the slow blink's off turn keeps the tray's slot (an empty icon would let the row
    jump)."""
    a = img.getchannel("A").point(lambda v: int(v * alpha))
    out = img.copy()
    out.putalpha(a)
    return out


if __name__ == "__main__":
    main()
