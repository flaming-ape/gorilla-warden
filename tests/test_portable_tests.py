# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Tests that only pass on Linux: caught here, on Linux, before a gate finds them on Windows or macOS.

Mistakes this can see in the source (the gate of Oct 12 went red on the first two):
  - a folder path put into a TOML settings file inside double quotes, unescaped: a Windows path's
    backslashes ("C:\\Users\\...") are escape sequences in TOML, so the file isn't valid there. Use
    json.dumps(path), path.replace("\\\\", "/"), or a test that is skipped on Windows;
  - a test file that deletes its temporary folder (TemporaryDirectory, rmtree) and opens a database
    (Registry, Store, sqlite3.connect) but never closes one: Windows can't delete an open file;
  - a file or folder name Windows refuses (<>:"|?*, a trailing space or dot, CON, NUL, ...) written as a
    literal in a path call: "da#ta ?x %41" failed on Windows only (verify of Oct 16, WinError 123).
macOS's linked temp folder (/var -> /private/var) is reproduced for every run in tests/__init__.py. Registry
state left by another test (HKLM on a Windows runner) needs a person reading the test: see the checklist in
STANDING-ORDERS.md.
"""
import ast
import glob
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
QUOTED_FIELD = re.compile(r'=\s*"$')                   # 'key = "' right before an {interpolation}
SAFE_CALLS = {"dumps", "replace", "q", "repr"}
PATH_CALLS = {"os.path.join", "os.mkdir", "os.makedirs", "open", "Path", "pathlib.Path", "os.rename", "os.replace",
              "shutil.copy", "shutil.copyfile", "shutil.copytree", "tempfile.mkdtemp", "tempfile.mkstemp",
              "tempfile.TemporaryDirectory", "tempfile.NamedTemporaryFile"}
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
NOT_A_PATH = re.compile(r"port|url|addr|host|name|model|agent|kind|token|\bi\b|\bn\b", re.I)


def windows_skip(node) -> bool:
    """A class or test skipped on Windows (skipIf os.name == "nt", skipUnless linux, ...)."""
    return any(re.search(r"\bnt\b|win32|posix|linux", ast.unparse(d), re.I) for d in getattr(node, "decorator_list", []))


def unescaped_paths(tree: ast.Module, name: str) -> list[str]:
    """f-strings written straight to a file with a folder path in double quotes after '= ', on a test that
    runs on Windows. A name made Windows-safe in the file (x = ....replace("\\", "/")) is fine."""
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    safe = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
            and getattr(n.value.func, "attr", "") in SAFE_CALLS for t in n.targets if isinstance(t, ast.Name)}

    def runs_on_windows(node) -> bool:
        while node in parents:
            node = parents[node]
            if windows_skip(node):
                return False
        return True

    found = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "write" and call.args
                and isinstance(call.args[0], ast.JoinedStr)):
            continue
        parts = call.args[0].values
        for before, value in zip(parts, parts[1:]):
            if not (isinstance(before, ast.Constant) and isinstance(value, ast.FormattedValue)
                    and QUOTED_FIELD.search(before.value)) or value.conversion == ord("r"):
                continue
            v, text = value.value, ast.unparse(value.value)
            if isinstance(v, ast.Call) and getattr(v.func, "attr", getattr(v.func, "id", "")) in SAFE_CALLS:
                continue
            if (isinstance(v, ast.Name) and v.id in safe) or NOT_A_PATH.search(text):
                continue
            if runs_on_windows(call):
                found.append(f"{name}:{call.lineno}: {{{text}}} in double quotes")
    return found


def windows_bad_part(s: str) -> str | None:
    """The part of a path Windows won't take as a file or folder name, or None."""
    for i, part in enumerate(re.split(r"[\\/]", s)):
        if i == 0 and re.fullmatch(r"[A-Za-z]:", part):     # a drive
            continue
        if re.search(r'[<>:"|?*\x00-\x1f]', part):
            return part
        if part not in ("", ".", "..") and (part.endswith((" ", ".")) or part.split(".")[0].upper() in RESERVED):
            return part
    return None


def windows_bad_names(tree: ast.Module, name: str) -> list[str]:
    """Literal names in path calls (os.path.join, os.mkdir, open, Path, tempfile's prefix/suffix) that Windows
    refuses, on a test that runs there. A pattern handed to glob is fine."""
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def runs_on_windows(node) -> bool:
        while node in parents:
            node = parents[node]
            if windows_skip(node):
                return False
        return True

    found = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or ast.unparse(call.func) not in PATH_CALLS:
            continue
        up = parents.get(call)
        if isinstance(up, ast.Call) and "glob" in ast.unparse(up.func):
            continue
        f = ast.unparse(call.func)
        args = [] if f.startswith("tempfile.") else call.args[:1] if f == "open" else call.args
        args = args + [k.value for k in call.keywords if k.arg in ("prefix", "suffix", "dir")]
        for a in args:
            if (isinstance(a, ast.Constant) and isinstance(a.value, str) and windows_bad_part(a.value)
                    and runs_on_windows(call)):
                found.append(f"{name}:{call.lineno}: {a.value!r}")
    return found

class PortableTestsTest(unittest.TestCase):
    def files(self):
        for path in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
            with open(path, encoding="utf-8") as f:
                yield os.path.basename(path), f.read()

    def test_no_unescaped_paths_in_toml(self):
        found = []
        for name, text in self.files():
            found += unescaped_paths(ast.parse(text), name)
        self.assertEqual(found, [], "a Windows path in a TOML string needs json.dumps(path) or "
                                    'path.replace("\\\\", "/") (or a skip on Windows)')

    def test_databases_closed_before_their_folder_is_deleted(self):
        found = [name for name, text in self.files()
                 if re.search(r"TemporaryDirectory\(|rmtree\(", text)
                 and re.search(r"\b(?:Registry|Store)\(|sqlite3\.connect\(", text)
                 and ".close" not in text]
        self.assertEqual(found, [], "these open a database and delete its folder but never close it")

    def test_no_names_windows_refuses(self):
        found = []
        for name, text in self.files():
            found += windows_bad_names(ast.parse(text), name)
        self.assertEqual(found, [], 'Windows refuses these names (<>:"|?*, a trailing space or dot, CON, NUL): '
                                    "use another name on Windows, or skip the test there")

    def test_the_name_check_sees_the_oct_16_case(self):
        tree = ast.parse('def t(self):\n    odd = os.path.join(d, "da#ta ?x %41")\n    os.mkdir(odd)\n'
                         'def u(self):\n    glob.glob(os.path.join(d, "*.py")); open("C:/x/NUL.txt"); Path(d, "a ")\n'
                         'def v(self):\n    os.path.join("C:\\\\", "ok", "a.b"); tempfile.mkdtemp(prefix="gw-x-")\n')
        self.assertEqual(windows_bad_names(tree, "t"), ["t:2: 'da#ta ?x %41'", "t:5: 'C:/x/NUL.txt'", "t:5: 'a '"])


if __name__ == "__main__":
    unittest.main()
