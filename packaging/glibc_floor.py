# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The oldest glibc the standalone Linux app runs on: the highest GLIBC_x.y version any of its ELF files needs.

    python packaging/glibc_floor.py                     # dist/bundle/gorilla-warden
    python packaging/glibc_floor.py DIR --max 2.35      # exit 1 if anything needs a newer glibc than 2.35

Reads each file's "Version References" (`objdump -p`, binutils; PyInstaller needs it on Linux anyway), so only
versions the file *requires* count, not ones a bundled library defines. Prints the floor and the files that set it.
"""
import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF = re.compile(r"\bGLIBC_(\d+)\.(\d+)(?:\.(\d+))?\b")


def is_elf(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def required(path: str) -> set:
    """GLIBC versions this ELF file requires (from its version-needed section)."""
    r = subprocess.run(["objdump", "-p", path], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})      # the section header is translatable
    if r.returncode != 0 or "file format" not in r.stdout:
        raise SystemExit(f"objdump couldn't read {path}: {r.stderr.strip()[:200]}")
    out = r.stdout
    need, inside = set(), False
    for line in out.splitlines():
        if line.startswith("Version References:"):
            inside = True
        elif inside and line and not line[0].isspace():
            break
        elif inside:
            for m in REF.finditer(line):
                need.add(tuple(int(x or 0) for x in m.groups()))
    return need


def floor(base: str) -> tuple:
    """(highest version, {file: its highest}) over every ELF file under base; symlinks skipped."""
    per = {}
    for d, _, files in os.walk(base):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p) or not is_elf(p):
                continue
            need = required(p)
            if need:
                per[os.path.relpath(p, base)] = max(need)
    return (max(per.values()) if per else (0, 0, 0)), per


def fmt(v: tuple) -> str:
    return ".".join(str(x) for x in (v if v[2] else v[:2]))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dir", nargs="?", default=os.path.join(ROOT, "dist", "bundle", "gorilla-warden"))
    ap.add_argument("--max", help="fail if the app needs a newer glibc than this (e.g. 2.35)")
    a = ap.parse_args()
    if not os.path.isdir(a.dir):
        raise SystemExit(f"no such folder: {a.dir}")
    top, per = floor(a.dir)
    if not per:
        raise SystemExit(f"no ELF file with glibc version references under {a.dir}: not a Linux app build?")
    setters = sorted(f for f, v in per.items() if v == top)
    print(f"glibc floor: {fmt(top)} ({len(per)} ELF files; set by {', '.join(setters[:5])}"
          f"{' ...' if len(setters) > 5 else ''})")
    if a.max:
        limit = tuple(int(x) for x in (a.max.split(".") + ["0"])[:3])
        if top > limit:
            over = sorted(f"{f} ({fmt(v)})" for f, v in per.items() if v > limit)
            print(f"FAIL  needs glibc newer than {a.max}: {', '.join(over)}")
            sys.exit(1)
        print(f"PASS  runs on glibc {a.max} or newer")


if __name__ == "__main__":
    main()
