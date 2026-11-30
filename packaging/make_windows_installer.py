# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Build the Windows installer (one .exe) from the standalone app: NSIS, packaging/windows/installer.nsi.

    python packaging/build_bundle.py               # on Windows: dist/bundle/gorilla-warden/
    python packaging/make_windows_installer.py     -> dist/gorilla-warden-<ver>-windows-x86_64-installer.exe

Needs makensis (NSIS 3) on PATH or in its usual Program Files folder. makensis also runs on Linux, so the
script itself can be checked there (--check builds from a stand-in folder). To sign, set GW_SIGN_CMD to a command
with %1 for the file (e.g. signtool sign /fd sha256 /tr <timestamp url> /td sha256 /f <cert> "%1"); unset = unsigned.

When the signing is a separate step (release.yml's Trusted Signing action), sign the uninstaller in between:
    python packaging/make_windows_installer.py --uninstaller-only dist/uninst    # Windows: -> dist/uninst/uninstall.exe
    (sign dist/uninst/uninstall.exe)
    python packaging/make_windows_installer.py --uninstaller dist/uninst/uninstall.exe
    (sign the installer)
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
from make_zip import VERSION  # noqa: E402

NSI = os.path.join(ROOT, "packaging", "windows", "installer.nsi")


def makensis() -> str:
    found = shutil.which("makensis")
    for d in ("ProgramFiles(x86)", "ProgramFiles"):
        p = os.path.join(os.environ.get(d, ""), "NSIS", "makensis.exe")
        if not found and os.path.exists(p):
            found = p
    if not found:
        sys.exit("makensis not found: install NSIS 3 (https://nsis.sourceforge.io) or put it on PATH")
    return found


def build(src: str, out: str, defines=()) -> str:
    icon = os.path.join(ROOT, "gw", "static", "gorilla-warden.ico")
    args = [makensis(), "-V2", f"-DVERSION={VERSION}", f"-DSRC={src}", f"-DOUT={out}", f"-DICON={icon}"]
    args += [f"-D{d}" for d in defines]
    if os.environ.get("GW_SIGN_CMD"):
        args.append(f"-DSIGN_CMD={os.environ['GW_SIGN_CMD']}")
    subprocess.run(args + [NSI], check=True)
    return out


def stub(src: str, stub_out: str, uninst: str) -> str:
    """Build the stub that writes only the uninstaller (installer.nsi, UNINST_STUB) to `uninst` when run."""
    return build(src, stub_out, ["UNINST_STUB", f"UNINST_OUT={uninst}"])


def write_uninstaller(src: str, folder: str) -> str:
    """Windows: build the stub, run it, return the uninstaller it wrote (folder/uninstall.exe; nothing else there)."""
    if os.name != "nt":
        sys.exit("--uninstaller-only runs the stub it builds, so it needs Windows")
    os.makedirs(folder, exist_ok=True)
    uninst = os.path.abspath(os.path.join(folder, "uninstall.exe"))
    if os.path.exists(uninst):
        os.remove(uninst)
    with tempfile.TemporaryDirectory() as d:
        exe = stub(src, os.path.join(d, "write-uninstaller.exe"), uninst)
        subprocess.run([exe], check=False, timeout=120)    # it quits with a non-zero code by design
    if not os.path.isfile(uninst) or os.path.getsize(uninst) == 0:
        sys.exit(f"the stub didn't write {uninst}")
    with open(uninst, "rb") as f:     # the uninstaller has the stub's manifest; it must ask for an administrator
        if b'level="requireAdministrator"' not in f.read():
            sys.exit(f"{uninst} doesn't ask for administrator rights (installer.nsi RequestExecutionLevel)")
    return uninst


def arg(name: str):
    if name not in sys.argv:
        return None
    i = sys.argv.index(name)
    if i + 1 >= len(sys.argv):
        sys.exit(f"{name} needs a path")
    return sys.argv[i + 1]


def main():
    os.makedirs(os.path.join(ROOT, "dist"), exist_ok=True)
    if "--check" in sys.argv:       # compile against a stand-in app folder (any OS); output thrown away
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "gorilla-warden")
            os.makedirs(os.path.join(src, "_internal"))
            open(os.path.join(src, "gorilla-warden.exe"), "wb").close()
            with open(os.path.join(src, "EULA.txt"), "w", encoding="utf-8") as f:    # the license page (HAL-012)
                f.write("stand-in EULA\n")
            build(src, os.path.join(d, "gorilla-warden-installer.exe"))
            # the two-step signing variants: the stub, and an installer that takes a given uninstall.exe
            stub(src, os.path.join(d, "write-uninstaller.exe"), os.path.join(d, "uninstall.exe"))
            given = os.path.join(d, "given-uninstall.exe")
            open(given, "wb").close()
            build(src, os.path.join(d, "gorilla-warden-installer-2.exe"), [f"SIGNED_UNINST={given}"])
        print("installer script compiles (all three variants)")
        return
    src = os.path.join(ROOT, "dist", "bundle", "gorilla-warden")
    if not os.path.exists(os.path.join(src, "gorilla-warden.exe")):
        sys.exit("build the Windows app first: python packaging/build_bundle.py (on Windows)")
    only = arg("--uninstaller-only")
    if only:
        uninst = write_uninstaller(src, only)
        print("wrote", uninst, f"({os.path.getsize(uninst) // 1024} KB); sign it, then build with --uninstaller")
        return
    defines = []
    given = arg("--uninstaller")
    if given:
        if not os.path.isfile(given):
            sys.exit(f"--uninstaller: no such file {given}")
        defines.append(f"SIGNED_UNINST={os.path.abspath(given)}")
    out = build(src, os.path.join(ROOT, "dist", f"gorilla-warden-{VERSION}-windows-x86_64-installer.exe"), defines)
    print("built", os.path.relpath(out, ROOT), f"({os.path.getsize(out) // 1024} KB)")


if __name__ == "__main__":
    main()
