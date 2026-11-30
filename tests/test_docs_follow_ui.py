# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""README, docs/WHAT-IT-DOES.md, packaging/INSTALL.md (in the zip) and the texts Warden shows name only dashboard tabs that exist (the initech's Nov 10 flight
notes renamed Agents/Connections and moved settings; a few places still sent people to the old tabs), and the docs
give the agent count where the dashboard switches to the Agent Alert System as gw/ui.py has it."""
import ast
import pathlib
import re
import unittest

from gw.ui import FLEET_VIEW_FROM

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = ("README.md", "docs/WHAT-IT-DOES.md", "packaging/INSTALL.md")
# tab names the dashboard had before the Nov 10 paint, as a user-visible text would put them
OLD = re.compile(r"(?<!AI )\b(?:Connections|Agents)\*{0,2} (?:tab|page)\b|\b(?:in|under) Connections\b")


def tab_labels() -> set[str]:
    html = (ROOT / "gw/static/index.html").read_text(encoding="utf-8")
    return {m.strip().replace("&amp;", "&")
            for m in re.findall(r'<button[^>]*(?:data-view|role="tab")[^>]*>([^<]+)<', html)}


def shown_strings(path: pathlib.Path):
    """String constants in a module that aren't docstrings (comments are dropped by the parser already)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            yield node.lineno, node.value


class DocsFollowUI(unittest.TestCase):
    def test_tabs_named_in_docs_exist(self):
        labels = tab_labels()
        self.assertIn("Active AI Agents", labels)       # the parser still finds the menu
        for name in DOCS:
            text = (ROOT / name).read_text(encoding="utf-8")
            for m in re.finditer(r"(?:the |dashboard's )\**([A-Z][\w/ ]{2,30}?)\** tab\b", text):
                self.assertIn(m.group(1).replace("&amp;", "&"), labels, f"{name}: {m.group(0)!r}")
            self.assertIsNone(OLD.search(text), f"{name}: old tab name")

    def test_texts_shown_name_no_old_tab(self):
        for path in sorted((ROOT / "gw").rglob("*.py")):
            for line, s in shown_strings(path):
                self.assertIsNone(OLD.search(s), f"{path.relative_to(ROOT)}:{line}: {s[:80]!r}")

    def test_fleet_view_count_in_docs(self):
        for name in DOCS[:2]:       # INSTALL.md doesn't describe the fleet view
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertRegex(text, rf"(?i)above {FLEET_VIEW_FROM} agents", name)
            self.assertNotRegex(text, r"(?i)(above|with) 25 agents|25 or fewer", name)


if __name__ == "__main__":
    unittest.main()
