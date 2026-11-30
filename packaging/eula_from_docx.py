# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""EULA.txt from the approved EULA (a .docx), word for word (audit HAL-012; initech, Nov 7: no approved sentence dropped
or changed without a new review).

    python packaging/eula_from_docx.py <EULA.docx> [--out EULA.txt]     writes EULA.txt
    python packaging/eula_from_docx.py <EULA.docx> --check               exit 1 unless EULA.txt has the same words
    ... --final                       initech, Nov 12: the Nov 1 text is final; leave out the line DRAFT_LINE (only it)
    ... --final --effective "<date>"  at release time: "Effective [DATE]" gets the beta launch date the initech sets

One paragraph per line (the Windows licence page and text editors wrap them), a blank line between paragraphs,
"- " before a bulleted one, the headings as they are. Only the layout is added: --check compares the words of every
paragraph in order, so a changed, dropped or added word fails. Standard library only."""
import argparse
import os
import sys
import zipfile
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRAFT_LINE = "DRAFT FOR REVIEW. NOT IN EFFECT."       # in the approved .docx; out of the final text (initech, Nov 12)
DATE_SLOT = "Effective [DATE]"                        # filled in at release time, never before (release checklist)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def paragraphs(docx: str) -> list[tuple[str, str]]:
    """(style, text) of every non-empty paragraph of the document's body, in order."""
    with zipfile.ZipFile(docx) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    out = []
    for p in root.iter(W + "p"):
        style = p.find(f"{W}pPr/{W}pStyle")
        text = ""
        for el in p.iter():
            if el.tag == W + "t":
                text += el.text or ""
            elif el.tag == W + "tab":
                text += " "
            elif el.tag == W + "br":
                text += " "
            elif el.tag == W + "noBreakHyphen":
                text += "-"
        if text.strip():
            out.append((style.get(W + "val") if style is not None else "", " ".join(text.split())))
    return out


def final(paras: list[tuple[str, str]], effective: str | None) -> list[tuple[str, str]]:
    """The approved paragraphs with the initech's two release-time changes and nothing else: the draft line left out, and the
    date put in its slot when it is given. Each must be found exactly once, so a changed .docx can't slip through."""
    if [t for _, t in paras].count(DRAFT_LINE) != 1 or [t for _, t in paras].count(DATE_SLOT) != 1:
        sys.exit(f"the .docx should have the lines {DRAFT_LINE!r} and {DATE_SLOT!r} once each")
    out = [(s, t) for s, t in paras if t != DRAFT_LINE]
    if effective:
        if "[" in effective or not effective.strip():
            sys.exit(f"--effective: a date, not {effective!r}")
        out = [(s, f"Effective {effective.strip()}" if t == DATE_SLOT else t) for s, t in out]
    return out


def render(paras: list[tuple[str, str]]) -> str:
    """The title block (title, company, date: the first three paragraphs) and runs of bullets stay together; a blank
    line before anything else."""
    lines, prev_bullet = [], False
    for i, (style, text) in enumerate(paras):
        bullet = style.startswith("List")
        if i >= 3 and not (bullet and prev_bullet):
            lines.append("")
        lines.append(("- " if bullet else "") + text)
        prev_bullet = bullet
    return "\n".join(lines) + "\n"


def words(text_paras) -> list[list[str]]:
    return [t.split() for t in text_paras]


def check(docx: str, eula: str, is_final: bool = False, effective: str | None = None) -> list[str]:
    """Differences between the .docx's paragraphs and EULA.txt's (empty = the same words in the same order)."""
    paras = paragraphs(docx)
    want = [t for _, t in (final(paras, effective) if is_final else paras)]
    with open(eula, encoding="utf-8") as f:
        got = [ln[2:] if ln.startswith("- ") else ln for ln in f.read().splitlines() if ln.strip()]
    errs = [f"{len(want)} paragraphs in the .docx, {len(got)} in {os.path.basename(eula)}"] if len(want) != len(got) else []
    for i, (a, b) in enumerate(zip(words(want), words(got))):
        if a != b:
            errs.append(f"paragraph {i + 1}: {' '.join(a)[:80]!r} vs {' '.join(b)[:80]!r}")
    return errs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("docx")
    ap.add_argument("--out", default=os.path.join(ROOT, "EULA.txt"))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--final", action="store_true", help=f"leave out {DRAFT_LINE!r} (initech, Nov 12)")
    ap.add_argument("--effective", help=f"with --final: the date for {DATE_SLOT!r} (release time only)")
    a = ap.parse_args()
    if a.effective and not a.final:
        sys.exit("--effective goes with --final")
    if a.check:
        errs = check(a.docx, a.out, a.final, a.effective)
        print("\n".join(errs) or f"{a.out}: same words as {a.docx}")
        sys.exit(1 if errs else 0)
    paras = paragraphs(a.docx)
    text = render(final(paras, a.effective) if a.final else paras)
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    errs = check(a.docx, a.out, a.final, a.effective)
    if errs:
        sys.exit("\n".join(errs))
    print(f"wrote {a.out} ({len(text.splitlines())} lines)")


if __name__ == "__main__":
    main()
