# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit HAL-012: the EULA (section 1) says a copy is kept as EULA.txt next to LICENSE and that the installer has an
"I Agree" step; neither existed. EULA.txt is made from the approved .docx by packaging/eula_from_docx.py, word for
word, and every package that carries LICENSE carries it too."""
import os
import re
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import eula_from_docx  # noqa: E402


def read(*parts) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class EulaFile(unittest.TestCase):
    def test_the_text_and_its_promises(self):
        text = read("EULA.txt")
        self.assertTrue(text.startswith("Gorilla Warden End User License Agreement (Beta)\n"))
        heads = re.findall(r"(?m)^(\d+)\. [A-Z]", text)
        self.assertEqual(heads, [str(i) for i in range(1, 18)])          # sections 1-17, in order
        self.assertIn("A copy of this agreement is kept as EULA.txt in the program folder, next to the LICENSE file.",
                      text)
        self.assertIn('clicking "I Agree"', text)
        self.assertNotIn("\r", text)                                     # LF here; the Windows bundle gets CRLF
        # §9: the delete-history button is where the dashboard has it (Settings → Usage history; audit Nov 16)
        self.assertIn('On the dashboard\'s Settings tab, under "Usage history", a button deletes your history.', text)
        self.assertNotIn("Connections tab", text)
        index = read("gw/static/index.html")
        card = index.index('<h2 style="margin:0">Usage history</h2>')
        section = index[index.rfind("<section ", 0, card):card]
        self.assertTrue(section.startswith('<section id="v-settings"'), section[:40])

    def test_every_package_carries_it(self):
        self.assertIn('"LICENSE", "NOTICE", "EULA.txt"', read("packaging", "make_zip.py"))
        self.assertIn('"LICENSE", "NOTICE", "EULA.txt"', read("packaging", "make_deb.py"))
        self.assertIn("COPY LICENSE NOTICE EULA.txt /app/", read("Dockerfile"))
        self.assertIn("!EULA.txt", read(".dockerignore").splitlines())
        from gw import service
        self.assertIn("EULA.txt", service.WIN_BUNDLE_NAMES)

    def test_the_bundle_gets_the_whole_text(self):
        from unittest import mock
        import build_bundle
        import third_party_licenses
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(third_party_licenses, "write", lambda folder: None):
            build_bundle.write_licenses(d)
        with open(os.path.join(d, "EULA.txt"), "rb") as f:
            got = f.read().replace(b"\r\n", b"\n")
        self.assertEqual(got, read("EULA.txt").encode("utf-8"))

    def test_windows_installer_asks_before_installing(self):
        nsi = read("packaging", "windows", "installer.nsi")
        pages = re.findall(r"(?m)^!insertmacro (MUI_PAGE_\w+)", nsi)
        self.assertEqual(pages[:3], ["MUI_PAGE_WELCOME", "MUI_PAGE_LICENSE", "MUI_PAGE_DIRECTORY"])
        self.assertIn('!insertmacro MUI_PAGE_LICENSE "${SRC}\\EULA.txt"', nsi)
        self.assertIn('Delete "$INSTDIR\\EULA.txt"', nsi)


def _docx(path: str, paras: list[tuple[str, str]]):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = ""
    for style, text in paras:
        ppr = '<w:pPr><w:pStyle w:val="%s"/></w:pPr>' % style if style else ""
        body += '<w:p>%s<w:r><w:t xml:space="preserve">%s</w:t></w:r></w:p>' % (ppr, text)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document xmlns:w="{w}"><w:body>{body}'
                                        f'<w:p/></w:body></w:document>')


class Converter(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_round_trip_and_a_changed_word_fails(self):
        paras = [("Title", "Agreement"), ("", "Flaming Ape LLC"), ("", "Effective [DATE]"), ("", "Read this."),
                 ("Heading1", "1. WHO"), ("", "You accept by:"), ("ListBullet", "clicking;"),
                 ("ListBullet", "using  it."), ("", "Done.")]
        docx = os.path.join(self.d, "e.docx")
        out = os.path.join(self.d, "EULA.txt")
        _docx(docx, paras)
        with open(out, "w", encoding="utf-8") as f:
            f.write(eula_from_docx.render(eula_from_docx.paragraphs(docx)))
        self.assertEqual(read(out), "Agreement\nFlaming Ape LLC\nEffective [DATE]\n\nRead this.\n\n1. WHO\n\n"
                                    "You accept by:\n\n- clicking;\n- using it.\n\nDone.\n")
        self.assertEqual(eula_from_docx.check(docx, out), [])
        for old, new in (("using it.", "using it today."), ("Read this.\n\n", ""), ("Done.", "Done!")):
            with open(out, "w", encoding="utf-8") as f:
                f.write(eula_from_docx.render(eula_from_docx.paragraphs(docx)).replace(old, new))
            self.assertTrue(eula_from_docx.check(docx, out), old)

    def test_final_drops_only_the_draft_line_and_dates_only_at_release(self):   # Initech, Nov 12
        paras = [("Title", "Agreement"), ("", "Flaming Ape LLC"), ("", "Effective [DATE]"),
                 ("", "DRAFT FOR REVIEW. NOT IN EFFECT."), ("", "Read this."), ("", "Done.")]
        docx, out = os.path.join(self.d, "e.docx"), os.path.join(self.d, "EULA.txt")
        _docx(docx, paras)
        fin = eula_from_docx.final(eula_from_docx.paragraphs(docx), None)
        with open(out, "w", encoding="utf-8") as f:
            f.write(eula_from_docx.render(fin))
        self.assertEqual(read(out), "Agreement\nFlaming Ape LLC\nEffective [DATE]\n\nRead this.\n\nDone.\n")
        self.assertEqual(eula_from_docx.check(docx, out, True), [])
        self.assertTrue(eula_from_docx.check(docx, out))                 # not the approved draft any more
        dated = eula_from_docx.final(eula_from_docx.paragraphs(docx), "December 1, 2026")
        self.assertEqual(dated[2], ("", "Effective December 1, 2026"))
        for bad in ("[DATE]", " "):
            with self.assertRaises(SystemExit):
                eula_from_docx.final(eula_from_docx.paragraphs(docx), bad)
        _docx(docx, [p for p in paras if p[1] != "DRAFT FOR REVIEW. NOT IN EFFECT."])    # a changed .docx
        with self.assertRaises(SystemExit):
            eula_from_docx.final(eula_from_docx.paragraphs(docx), None)

    def test_shipped_eula_is_the_final_text(self):
        text = read("EULA.txt")
        self.assertNotIn("DRAFT FOR REVIEW", text)
        self.assertNotIn("NOT IN EFFECT", text)
        # the date the initech set (Nov 16, Punch List #29); a later change to the text takes the date it is final
        self.assertIn("\nEffective November 29, 2026\n", text)
        self.assertNotIn("[DATE]", text)


if __name__ == "__main__":
    unittest.main()
