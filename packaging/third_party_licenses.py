# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""THIRD-PARTY-LICENSES.txt: the licence texts of everything the bundle ships besides Gorilla Warden's own code.

    python packaging/third_party_licenses.py <folder>    writes <folder>/THIRD-PARTY-LICENSES.txt

Called by build_bundle.py, so the Windows installer, the macOS package, the .deb and the bundle zips all carry it
(they package dist/bundle/gorilla-warden/). Several of these licences (MIT, BSD) require their text to travel with
the program (initech, Oct 30).

What it covers: the packages pinned in requirements.txt that apply to this OS (their markers), as installed in the
build's Python, with every licence file their metadata lists; the Python runtime PyInstaller bundles (its
LICENSE.txt); the native libraries in the bundle (OpenSSL, libffi, SQLite..., texts in packaging/licenses/); a line
for PyInstaller's bootloader. A pinned
package that isn't installed, a package or library with no licence text, or GNU Readline (GPL-3) stops the build:
a file missing a licence is worse than no build.
"""
import importlib.metadata as md
import os
import re
import sys
import sysconfig

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "THIRD-PARTY-LICENSES.txt"
_LICENSE_FILE = re.compile(r"^(LICEN[CS]E|COPYING|NOTICE|AUTHORS)", re.I)
_MARKER = re.compile(r'^sys_platform\s*==\s*"([^"]+)"$')
BOOTLOADER = ("PyInstaller bootloader\n\nThe small program that starts Gorilla Warden from this folder is "
              "PyInstaller's bootloader, under the GNU GPL 2.0 with the PyInstaller bootloader exception, which "
              "allows it to be used and distributed with any program. "
              "https://github.com/pyinstaller/pyinstaller/blob/develop/COPYING.txt\n")


def pinned(path: str = os.path.join(ROOT, "requirements.txt"), platform: str = sys.platform) -> list[str]:
    """The package names in requirements.txt that apply on `platform`."""
    names = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            spec, _, marker = line.partition(";")
            marker = marker.strip()
            if marker:
                m = _MARKER.match(marker)
                if not m:       # only the markers this file uses: anything else must be added here, not guessed
                    raise SystemExit(f"{NAME}: can't read the marker in requirements.txt: {line}")
                if m.group(1) != platform:
                    continue
            names.append(re.split(r"[<>=!~\[ ]", spec.strip(), maxsplit=1)[0])
    return names


def licence_texts(dist) -> list[tuple[str, str]]:
    """(file name, text) for every licence-like file in the package's metadata."""
    out = []
    for f in dist.files or []:
        if _LICENSE_FILE.match(os.path.basename(str(f))) and (".dist-info" in str(f) or ".egg-info" in str(f)):
            try:
                text = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if text and text.strip():
                out.append((str(f).split("/")[-1], text.strip()))
    return sorted(out)


def python_licence() -> str | None:
    for p in (os.path.join(sys.base_prefix, "LICENSE.txt"),
              os.path.join(sysconfig.get_paths()["stdlib"], "LICENSE.txt")):
        if os.path.isfile(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read().strip()
    return None


# packages whose wheel carries no licence file in its metadata: the upstream text, from packaging/licenses/
# (sources in licenses/SOURCES.md), used only when the metadata has none
SHIPPED = {"pyobjc-core": ("pyobjc-core.txt",)}


def shipped_texts(name: str) -> list[tuple[str, str]]:
    out = []
    for fn in SHIPPED.get(name.lower(), ()):
        with open(os.path.join(LICENSES, fn), encoding="utf-8") as f:
            out.append((fn, f.read().strip()))
    return out


def render(names: list[str]) -> str:
    rule = "=" * 78
    parts = ["Third-party software in Gorilla Warden\n\nGorilla Warden itself is under the Apache License 2.0 "
             "(LICENSE, NOTICE). It includes the software below, each under its own licence, reproduced here in "
             "full.\n"]
    missing = []
    for name in names:
        try:
            dist = md.distribution(name)
        except md.PackageNotFoundError:
            missing.append(f"{name} (not installed)")
            continue
        texts = licence_texts(dist) or shipped_texts(name)
        if not texts:
            missing.append(f"{name} (no licence file in its metadata)")
            continue
        lic = dist.metadata.get("License-Expression") or (dist.metadata.get("License") or "").splitlines()[0:1]
        lic = lic if isinstance(lic, str) else (lic[0] if lic else "")
        head = f"{dist.metadata['Name']} {dist.version}" + (f" ({lic})" if lic and len(lic) < 80 else "")
        parts.append(f"{rule}\n{head}\n{rule}\n" + "\n\n".join(f"--- {fn} ---\n{t}" for fn, t in texts) + "\n")
    if missing:
        raise SystemExit(f"{NAME}: no licence text for " + ", ".join(missing))
    py = python_licence()
    if py is None:
        raise SystemExit(f"{NAME}: the Python runtime's LICENSE.txt wasn't found next to {sys.base_prefix}")
    version = sys.version.split()[0]
    parts.append(f"{rule}\nPython {version} (the runtime)\n{rule}\n{py}\n")
    parts.append(f"{rule}\n{BOOTLOADER}")
    return "\n".join(parts)


LICENSES = os.path.join(ROOT, "packaging", "licenses")      # upstream texts, sources in licenses/SOURCES.md
# native libraries PyInstaller copies in (from Python's build or the OS): file name -> (library, its texts)
NATIVE = [
    (r"^lib(ssl|crypto)[-.]", "OpenSSL", ["openssl.txt"]),
    (r"^libffi[-.]", "libffi", ["libffi.txt"]),
    (r"^(libz\.|zlib1?\.dll)", "zlib", ["zlib.txt"]),
    (r"^libzstd\.", "Zstandard", ["zstd.txt"]),
    (r"^libbz2\.", "bzip2", ["bzip2.txt"]),
    (r"^liblzma\.", "XZ Utils (liblzma)", ["xz.txt", "xz-0bsd.txt"]),
    (r"^(libsqlite3\.|sqlite3\.dll$)", "SQLite", ["sqlite.txt"]),
    (r"^libexpat\.", "Expat", ["expat.txt"]),
    (r"^lib(tinfo|ncursesw?)\.", "ncurses", ["ncurses.txt"]),
    (r"^libuuid\.", "libuuid (util-linux)", ["libuuid.txt"]),
    (r"^lib(gcc_s|stdc\+\+)\.", "GCC runtime libraries (GPL 3.0 with the GCC Runtime Library Exception)",
     ["gcc-runtime-exception.txt", "gpl-3.0.txt"]),
    (r"^(vcruntime140(_1)?|msvcp140[_\w]*|ucrtbase|api-ms-win-[\w-]+)\.dll$", "Microsoft C runtime",
     ["microsoft-runtime.txt"]),
]
COVERED = r"^(libpython3|python3\d*\.dll$|pywintypes3|pythoncom3)"     # the Python section; pywin32's own texts
# GNU Readline is GPL-3: never shipped (build_bundle.py excludes Python's readline module)
REFUSED = r"^libreadline\."
_NATIVE_FILE = re.compile(r"\.(so(\.\d+)*|dylib|dll)$", re.I)


def native_libraries(bundle: str) -> list[str]:
    """The bundle's native library files (not Python's own extension modules, which belong to their package)."""
    out = set()
    for d, _, fs in os.walk(bundle):
        for f in fs:
            if _NATIVE_FILE.search(f) and ".cpython-" not in f and not f.endswith(".abi3.so"):
                out.add(f)
    return sorted(out)


def render_native(bundle: str) -> str:
    """One section per library found in the bundle. One that isn't listed in NATIVE (or is refused) stops the
    build: shipping a library without its licence must never happen silently."""
    used, unknown = {}, []
    for f in native_libraries(bundle):
        if re.match(REFUSED, f):
            raise SystemExit(f"{NAME}: {f} (GNU Readline, GPL-3) must not be in the bundle")
        if re.match(COVERED, f, re.I):
            continue
        hit = next((n for n in NATIVE if re.match(n[0], f, re.I)), None)
        if hit is None:
            unknown.append(f)
        else:
            used.setdefault(hit[1], (hit[2], []))[1].append(f)
    if unknown:
        raise SystemExit(f"{NAME}: no licence listed for these bundled libraries (add them to NATIVE): "
                         + ", ".join(unknown))
    rule, parts = "=" * 78, []
    for title, (texts, files) in sorted(used.items()):
        body = []
        for t in texts:
            with open(os.path.join(LICENSES, t), encoding="utf-8") as fh:
                body.append(f"--- {t} ---\n{fh.read().strip()}")
        parts.append(f"{rule}\n{title} ({', '.join(files)})\n{rule}\n" + "\n\n".join(body) + "\n")
    return "\n".join(parts)


def write(folder: str, names: list[str] | None = None) -> str:
    """`folder` is the bundle: its native libraries are found there."""
    text = render(pinned() if names is None else names)
    native = render_native(folder)
    out = os.path.join(folder, NAME)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text + ("\n" + native if native else ""))
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.split("\n\n")[1])
    print(write(sys.argv[1]))
