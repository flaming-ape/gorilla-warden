# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The engine is provider-neutral (initech, 2026-10-04: "adding a provider means one adapter, never touching the
engine"). Provider specifics live in gw/providers/ (adapters, catalog) and the format codecs in gw/formats.py;
price data is in gw/pricing.py and gw/unitprices.py. Any provider name, header or field in engine *code* fails this test.
Comments and docstrings may cite provider documentation; they aren't checked."""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROVIDER_LAYER = {"formats.py", "pricing.py", "unitprices.py"}               # plus everything in gw/providers/
TEMPLATE_STRINGS = {("app.py", "DEFAULT_CONFIG")}             # the example config written for new installs
SPECIFIC = re.compile(r"anthropic|openai|cache_control|x-ratelimit|x-api-key|oauth|claude|gpt-|gemini|grok",
                      re.IGNORECASE)


def docstrings(tree) -> set:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant):
                out.add(id(first.value))
    return out


class NeutralEngineTest(unittest.TestCase):
    def test_engine_has_no_provider_specifics(self):
        found = []
        gw = os.path.join(ROOT, "gw")
        for name in sorted(os.listdir(gw)):
            if not name.endswith(".py") or name in PROVIDER_LAYER:
                continue
            tree = ast.parse(open(os.path.join(gw, name), encoding="utf-8").read())
            skip = docstrings(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and (name, t.id) in TEMPLATE_STRINGS
                                                        for t in node.targets):
                    skip.add(id(node.value))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                    if SPECIFIC.search(node.value):
                        found.append(f"{name}:{node.lineno}: string {node.value[:60]!r}")
                elif isinstance(node, (ast.Name, ast.Attribute)):
                    ident = node.id if isinstance(node, ast.Name) else node.attr
                    if ident in ("ANTHROPIC", "OPENAI"):
                        found.append(f"{name}:{node.lineno}: name {ident}")
                elif isinstance(node, ast.alias) and node.name in ("ANTHROPIC", "OPENAI"):
                    found.append(f"{name}: imports {node.name}")
        self.assertEqual(found, [], "provider specifics outside gw/providers/:\n" + "\n".join(found))


if __name__ == "__main__":
    unittest.main()
