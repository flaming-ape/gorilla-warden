# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Build the installable zip: dist/gorilla-warden-<version>.zip

    .venv/bin/python packaging/make_zip.py

Contains only what is needed to run Gorilla Warden (no tests, harness or
fake provider), plus install/start scripts for Windows, macOS and Linux.
"""
import os
import sys
import subprocess
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION = "0.7.0"


def git_rev() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True).stdout.strip()
    except OSError:
        return "unknown"


BUILD_FLAGS_NO_SUBS = "# written by the build (--no-subscriptions): see gw/features.py\nSUBSCRIPTIONS = False\n"


def main():
    name = f"gorilla-warden-{VERSION}"
    os.makedirs(os.path.join(ROOT, "dist"), exist_ok=True)
    out = os.path.join(ROOT, "dist", name + ".zip")
    if os.path.exists(out) and "--force" not in sys.argv:
        # a released zip is an artifact others may have (file share, live install); never replace it silently
        sys.exit(f"{os.path.relpath(out, ROOT)} already exists. Bump VERSION, or pass --force to rebuild it.")
    n = write_zip(out, name, "--no-subscriptions" in sys.argv)
    print(f"{os.path.relpath(out, ROOT)}: {os.path.getsize(out) // 1024} KB, {n} files")


def add_file(z: zipfile.ZipFile, src: str, arcname: str, mode: int = 0o644):
    """src as arcname with a fixed mode: not the build machine's (a umask of 002 made the code group-writable)."""
    info = zipfile.ZipInfo(arcname, date_time=time.localtime(os.path.getmtime(src))[:6])
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = mode << 16
    with open(src, "rb") as f:
        z.writestr(info, f.read())


TOP_FILES = ("LICENSE", "NOTICE", "EULA.txt")      # files from the top of the checkout (harness/vm_boot.py links these)


def write_zip(out: str, name: str, no_subscriptions: bool = False) -> int:
    files = []
    for d, _, fs in os.walk(os.path.join(ROOT, "gw")):
        if "__pycache__" in d:
            continue
        files += [os.path.join(d, f) for f in fs if f.endswith((".py", ".html", ".js", ".ico"))]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            add_file(z, f, f"{name}/{os.path.relpath(f, ROOT)}")
        for f in ("INSTALL.md", "requirements.txt", "install.bat", "start.bat", "install.sh", "start.sh"):
            add_file(z, os.path.join(ROOT, "packaging", f), f"{name}/{f}", 0o755 if f.endswith(".sh") else 0o644)
        for f in TOP_FILES:   # Apache-2.0 requires LICENSE and NOTICE to travel with the code
            add_file(z, os.path.join(ROOT, f), f"{name}/{f}")
        if no_subscriptions:    # a build without personal subscription pass-through (gw/features.py)
            z.writestr(f"{name}/gw/_build_flags.py", BUILD_FLAGS_NO_SUBS)
        info = zipfile.ZipInfo(f"{name}/VERSION", date_time=time.localtime()[:6])
        info.external_attr = 0o644 << 16
        z.writestr(info, f"{VERSION} ({git_rev()})\n")
        return len(z.namelist())


if __name__ == "__main__":
    main()
