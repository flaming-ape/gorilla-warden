# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Build the standalone app for this OS (no Python needed on the target): PyInstaller, one folder.

    python packaging/build_bundle.py        -> dist/bundle/gorilla-warden/ and dist/gorilla-warden-<ver>-<os>-<arch>.zip
                                               (Linux also .tar.gz, for packaging/install-linux.sh)
    python packaging/build_bundle.py --zip-only   the archives again from dist/bundle/gorilla-warden/ as it is now
                                               (release.yml: after the Windows executables are signed)

Needs `pip install pyinstaller` (CI pins the version). PyInstaller can't cross-compile, so each OS builds its
own (GitHub Actions runners for Windows and macOS; DECISIONS.md). The app inside is the same code as the zip
install; child processes and the service start the bundled executable itself (gw/service.py self_cmd).
"""
import os
import platform
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
# `--collect-submodules gw` is worked out while PyInstaller reads its options, before `--paths ROOT` applies; without
# ROOT here it found no `gw` and collected nothing, so modules no other module imports (gw/harm.py, gw/outbox.py,
# gw/report.py) were left out of every bundle up to 0.6.1 (harness/bundle_match.py found it, Nov 9).
sys.path.insert(1, ROOT)
from make_zip import VERSION, git_rev  # noqa: E402


def version_data(folder: str) -> list[str]:
    """PyInstaller arguments that put a VERSION file ("0.6.1 (abc1234)", as in the source zip) at the bundle's
    own folder (sys._MEIPASS), where gw/updatecheck.py version_path() reads it. Without it a bundle doesn't know
    its version: no update offer on the dashboard, "development copy" in a problem report, and Windows'
    installer copy had only its folder name ("base") to compare offers with."""
    os.makedirs(folder, exist_ok=True)      # (not PyInstaller's work folder: --clean empties that first)
    path = os.path.join(folder, "VERSION")
    with open(path, "w", newline="\n") as f:
        f.write(f"{VERSION} ({git_rev() or 'unknown'})\n")
    return ["--add-data", f"{path}{os.pathsep}."]


def main():
    if "--zip-only" in sys.argv:
        return write_archives()
    import PyInstaller.__main__
    dist, work = os.path.join(ROOT, "dist", "bundle"), os.path.join(ROOT, "build", "pyinstaller")
    shutil.rmtree(os.path.join(dist, "gorilla-warden"), ignore_errors=True)
    args = [os.path.join(ROOT, "packaging", "entry.py"), "--name", "gorilla-warden", "--onedir", "--noconfirm",
            "--clean", "--distpath", dist, "--workpath", work, "--specpath", work,
            "--paths", ROOT, "--collect-submodules", "gw",
            "--exclude-module", "readline",     # GNU Readline is GPL-3 and Warden never reads a terminal line
            "--add-data", f"{os.path.join(ROOT, 'gw', 'static')}{os.pathsep}gw/static"]
    args += version_data(os.path.join(ROOT, "build", "bundle-version"))
    if os.name == "nt":      # the Windows Service host (gw/winservice.py); the app icon (macOS would need .icns)
        args += ["--icon", os.path.join(ROOT, "gw", "static", "gorilla-warden.ico"),
                 "--hidden-import", "servicemanager", "--hidden-import", "win32timezone",
                 "--hidden-import", "win32serviceutil", "--hidden-import", "gw.winservice",
                 "--hidden-import", "win32gui", "--hidden-import", "win32job"]
    flags = os.path.join(ROOT, "gw", "_build_flags.py")
    if "--no-subscriptions" in sys.argv:    # a build without personal subscription pass-through (gw/features.py)
        from make_zip import BUILD_FLAGS_NO_SUBS
        with open(flags, "w") as f:
            f.write(BUILD_FLAGS_NO_SUBS)
    try:
        PyInstaller.__main__.run(args)
        if os.name == "nt":     # inside the try: the tray gets the same build flags (the initech's 0.6.2 install test, note 1)
            build_tray_exe(dist)
    finally:
        if os.path.exists(flags):
            os.remove(flags)
    if os.name == "nt":
        check_same_flags(os.path.join(dist, "gorilla-warden"), "--no-subscriptions" in sys.argv)
    if os.name == "nt":      # zip + minimal tray (Oct 18 fallback): install/uninstall scripts next to the app
        for f in ("install.bat", "uninstall.bat"):
            with open(os.path.join(ROOT, "packaging", "windows", f), encoding="utf-8") as src:
                text = src.read().replace("\r\n", "\n").replace("\n", "\r\n")
            with open(os.path.join(dist, "gorilla-warden", f), "w", encoding="utf-8", newline="") as dst:
                dst.write(text)
    write_licenses(os.path.join(dist, "gorilla-warden"))
    write_archives()


def write_licenses(bundle: str):
    """LICENSE, NOTICE, THIRD-PARTY-LICENSES.txt and EULA.txt in the bundle folder, so the Windows installer, the
    macOS package, the .deb and the zips all carry them (Apache-2.0 needs the first two; MIT and BSD need their texts;
    Initech, Oct 30; the EULA says it's kept as EULA.txt next to LICENSE, audit HAL-012). On Windows EULA.txt gets CRLF:
    the installer's licence page shows it."""
    import third_party_licenses
    for name in ("LICENSE", "NOTICE"):
        shutil.copy(os.path.join(ROOT, name), bundle)
    with open(os.path.join(ROOT, "EULA.txt"), encoding="utf-8") as src:
        eula = src.read()
    with open(os.path.join(bundle, "EULA.txt"), "w", encoding="utf-8", newline="\r\n" if os.name == "nt" else "\n") as f:
        f.write(eula)
    third_party_licenses.write(bundle)


def write_archives():
    """The zip (and on Linux the .tar.gz) of dist/bundle/gorilla-warden/."""
    dist = os.path.join(ROOT, "dist", "bundle")
    osname = {"nt": "windows"}.get(os.name, "macos" if sys.platform == "darwin" else "linux")
    arch = platform.machine().lower().replace("amd64", "x86_64").replace("aarch64", "arm64")
    out = os.path.join(ROOT, "dist", f"gorilla-warden-{VERSION}-{osname}-{arch}.zip")
    base = os.path.join(dist, "gorilla-warden")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for d, _, fs in os.walk(base):
            for f in fs:
                p = os.path.join(d, f)
                z.write(p, os.path.join("gorilla-warden", os.path.relpath(p, base)))
    print("built", os.path.relpath(out, ROOT), f"({os.path.getsize(out) // 1024} KB)")
    if osname == "linux":     # the one-line install's download (packaging/install-linux.sh): tar keeps file modes
        tgz = out[:-len(".zip")] + ".tar.gz"
        write_tgz(base, tgz)
        print("built", os.path.relpath(tgz, ROOT), f"({os.path.getsize(tgz) // 1024} KB)")


def write_tgz(base: str, out: str):
    """base/ as gorilla-warden/ in a .tar.gz: owner and times normalised, symlinks kept as links."""
    import tarfile

    def clean(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        return ti
    with tarfile.open(out, "w:gz") as t:
        t.add(base, arcname="gorilla-warden", filter=clean)


def build_tray_exe(dist: str):
    """Windows: gorilla-warden-tray.exe, a windowed (no console) build of the tray icon, put next to
    gorilla-warden.exe. The main exe is a console program, so starting the tray with it showed a console window
    at every sign-in until it was hidden. Both builds come from the same Python and PyInstaller, so the tray's
    support files are the main build's; any it has that the main build lacks are copied in."""
    tray_dist, work = os.path.join(ROOT, "dist", "bundle-tray"), os.path.join(ROOT, "build", "pyinstaller-tray")
    shutil.rmtree(os.path.join(tray_dist, "gorilla-warden-tray"), ignore_errors=True)
    import subprocess       # its own PyInstaller run: PyInstaller keeps global state between runs in one process
    subprocess.run([sys.executable, "-m", "PyInstaller", os.path.join(ROOT, "packaging", "tray_entry.py"),
                    "--name", "gorilla-warden-tray", "--onedir", "--windowed", "--noconfirm", "--clean",
                    "--distpath", tray_dist, "--workpath", work, "--specpath", work, "--paths", ROOT,
                    "--icon", os.path.join(ROOT, "gw", "static", "gorilla-warden.ico"),
                    "--add-data", f"{os.path.join(ROOT, 'gw', 'static')}{os.pathsep}gw/static",
                    "--hidden-import", "win32gui", "--hidden-import", "win32event", "--hidden-import", "winerror",
                    "--hidden-import", "gw.features"]
                   + (["--hidden-import", "gw._build_flags"]
                      if os.path.exists(os.path.join(ROOT, "gw", "_build_flags.py")) else []),
                   check=True)
    merge_tray(os.path.join(tray_dist, "gorilla-warden-tray"), os.path.join(dist, "gorilla-warden"))


FLAGS_MODULE = b"gw._build_flags"


def check_same_flags(app: str, no_subscriptions: bool):
    """Both Windows programs carry the build's flags (gw/_build_flags.py) or neither does. 0.6.2's tray was built
    after the flags file was removed: the service refused subscriptions while the tray offered Connect for a
    program signed in with one (the initech's install test, Nov 16, note 1). Stops the build instead."""
    has = {}
    for exe in ("gorilla-warden.exe", "gorilla-warden-tray.exe"):
        with open(os.path.join(app, exe), "rb") as f:
            has[exe] = FLAGS_MODULE in f.read()
    if set(has.values()) != {no_subscriptions}:
        raise SystemExit(f"build flags not in every program (expected {'in' if no_subscriptions else 'none'}): "
                         + ", ".join(f"{k}: {'in' if v else 'missing'}" for k, v in has.items()))
    print(f"build flags: {'in both programs' if no_subscriptions else 'none (subscriptions built in)'}")


def merge_tray(src: str, dst: str):
    """Copy the tray build into the app folder: its exe, and support files the app folder doesn't have yet."""
    added = 0
    for d, _, fs in os.walk(src):
        for f in fs:
            rel = os.path.relpath(os.path.join(d, f), src)
            target = os.path.join(dst, rel)
            if rel == "gorilla-warden-tray.exe" or not os.path.exists(target):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(os.path.join(d, f), target)
                added += 1
    print(f"tray: gorilla-warden-tray.exe + {added - 1} support file(s) added")


if __name__ == "__main__":
    main()
