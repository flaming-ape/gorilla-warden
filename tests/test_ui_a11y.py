# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Accessibility of the admin UI, checked in the shipped files (no browser): every control has a name, messages
are read out, and text colours meet WCAG AA (4.5:1) on every surface in the light and dark themes.

Reads gw/static only; nothing is started, written or opened beyond the two files."""
import os
import re
import unittest

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gw", "static")


def read(name: str) -> str:
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        return f.read()


def luminance(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def theme_vars(css: str) -> dict:
    """{"light": {...}, "dark": {...}}: the light :root values, with the forced dark theme's on top."""
    light = dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", css.split(":root {", 1)[1].split("}", 1)[0]))
    dark_block = css.split(':root[data-theme="dark"] {', 1)[1].split("}", 1)[0]
    return {"light": light, "dark": {**light, **dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", dark_block))}}


class Markup(unittest.TestCase):
    """index.html and the HTML that app.js writes (template strings) are both checked."""

    def setUp(self):
        self.html, self.js = read("index.html"), read("app.js")

    def sources(self):
        return (("index.html", self.html), ("app.js", self.js))

    def test_page_language_and_title(self):
        self.assertRegex(self.html, r'<html lang="[a-z]{2}')
        self.assertRegex(self.html, r"<title>[^<]+</title>")

    def test_every_button_has_a_name(self):
        for name, src in self.sources():
            for m in re.finditer(r"<button\b([^>]*)>(.*?)</button>", src, re.S):
                attrs, inner = m.groups()
                text = re.sub(r"<[^>]+>", "", inner).strip()
                with self.subTest(file=name, button=m.group(0)[:100]):
                    self.assertTrue(text or "aria-label" in attrs, "a button with no text needs an aria-label")

    def test_every_field_has_a_label(self):
        for name, src in self.sources():
            for m in re.finditer(r"<(input|select|textarea)\b([^>]*)>", src):
                if 'type="hidden"' in m.group(2):
                    continue
                before = src[:m.start()]
                inside_label = before.rfind("<label") > before.rfind("</label>")
                with self.subTest(file=name, field=m.group(0)[:100]):
                    self.assertTrue(inside_label or "aria-label" in m.group(2),
                                    "a field needs a <label> around it or an aria-label (a placeholder isn't a name)")

    def test_switches_have_a_name_that_is_not_their_state(self):
        for m in re.finditer(r'<button class="switch"([^>]*)>(.*?)</button>', self.html, re.S):
            with self.subTest(switch=m.group(0)[:80]):
                self.assertIn('role="switch"', m.group(1))
                self.assertIn("aria-checked", m.group(1))
                label = re.sub(r"<[^>]+>", "", m.group(2)).strip()
                self.assertTrue("aria-label" in m.group(1) or label not in ("", "On", "Off"),
                                "a switch whose only text is On/Off says nothing about what it switches")

    def test_messages_are_read_out(self):
        """Error lines are alerts, result lines are status: not only red or green text."""
        for name, src in self.sources():
            for m in re.finditer(r'<div class="(err|check)"([^>]*)>', src):
                if "data-wait" in m.group(2):      # dashboard lines: checkLine gives them a role
                    continue
                with self.subTest(file=name, el=m.group(0)):
                    self.assertIn('role="alert"' if m.group(1) == "err" else 'role="status"', m.group(2))
        self.assertIn('el.setAttribute("role"', self.js)    # checkLine: lines made elsewhere get one too

    def test_dialog_is_named_and_opened_one_way(self):
        self.assertIn('<dialog id="dlg" aria-labelledby="dlg-title">', self.html)
        self.assertNotIn('$("#dlg").showModal()', self.js.replace("d.showModal()", ""),
                         "open the dialog with openDlg(): it names the dialog and keeps the focus inside")

    def test_focus_is_visible(self):
        self.assertRegex(self.html, r":focus-visible\s*\{[^}]*outline:\s*2px solid")
        self.assertNotRegex(self.html, r"outline:\s*(none|0)\b")

    def test_svg_and_images_have_alternatives(self):
        for name, src in self.sources():
            for m in re.finditer(r"<(svg|img)\b([^>]*)>", src):
                with self.subTest(file=name, el=m.group(0)[:80]):
                    a = m.group(2)
                    self.assertTrue("aria-hidden" in a or "aria-label" in a or "alt=" in a)


class Contrast(unittest.TestCase):
    TEXT = ("--text", "--text-2", "--muted", "--good-ink", "--critical-ink", "--warning-ink")
    SURFACES = ("--page", "--surface", "--surface-2")

    def test_text_colours_meet_aa_in_both_themes(self):
        for theme, v in theme_vars(read("index.html")).items():
            for t in self.TEXT:
                for s in self.SURFACES:
                    with self.subTest(theme=theme, text=t, on=s):
                        self.assertGreaterEqual(round(contrast(v[t], v[s]), 2), 4.5)
            with self.subTest(theme=theme, text="--accent-ink", on="--accent"):   # primary buttons
                self.assertGreaterEqual(round(contrast(v["--accent-ink"], v["--accent"]), 2), 4.5)

    def test_text_uses_the_ink_colours(self):
        """--critical and --warning are for bars, borders and fills; text in them is too faint."""
        css = read("index.html")
        self.assertNotRegex(css, r"(?<![-\w])color:\s*var\(--(critical|warning)\)")

    def test_dark_values_match_both_ways_of_choosing_dark(self):
        """The system dark theme and the forced one (Theme button) set the same colours."""
        css = read("index.html")
        system = css.split(":root:where(:not([data-theme=\"light\"])) {", 1)[1].split("}", 1)[0]
        forced = css.split(':root[data-theme="dark"] {', 1)[1].split("}", 1)[0]
        pairs = lambda b: dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", b))
        self.assertEqual(pairs(system), pairs(forced))


if __name__ == "__main__":
    unittest.main()
