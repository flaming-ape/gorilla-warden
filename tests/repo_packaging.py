# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Load a script from this repository's packaging/ folder by its path (audit 2, F-005).

`from packaging import make_manifest` finds the repo's folder only while no installed package is named
"packaging": PyPI's `packaging` (pulled in by many tools) wins the import, and the release-signing tests then
couldn't load at all. Loading by path can't pick up anything else; a missing file is a loud error, never a skip."""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name: str):
    key = f"gw_repo_packaging_{name}"
    if key in sys.modules:
        return sys.modules[key]
    path = os.path.join(ROOT, "packaging", name + ".py")
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or not os.path.isfile(path):
        raise ImportError(f"packaging/{name}.py not found at {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod
