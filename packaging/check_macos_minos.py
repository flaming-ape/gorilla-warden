# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Will the macOS build start on an older macOS than the runner's? (initech, Nov 18: his Mac runs macOS Tahoe 26.6;
GitHub's macos-latest ran 26.7.2.) Every Mach-O file under the given folders (the program, Python, each library
and extension module) names the oldest macOS it runs on (LC_BUILD_VERSION, or LC_VERSION_MIN_MACOSX in older
files); macOS refuses to load one whose minimum is newer than itself. This reads those numbers straight from the
files, so it runs anywhere (also in the unit tests on Linux).

    python packaging/check_macos_minos.py --max 26.6 <folder or file>...

Prints the highest minimum found and the files that need a newer macOS than --max; exits 1 if any does, or if no
Mach-O file was found at all."""
import os
import struct
import sys

MH_MAGIC_64, MH_MAGIC = 0xFEEDFACF, 0xFEEDFACE
FAT_MAGIC, FAT_MAGIC_64 = 0xCAFEBABE, 0xCAFEBABF
LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX = 0x32, 0x24
PLATFORM_MACOS = 1


def _version(v: int) -> tuple[int, int, int]:
    return (v >> 16, (v >> 8) & 0xFF, v & 0xFF)


def _thin(data: bytes, off: int) -> list[tuple[int, int, int]]:
    magic = struct.unpack_from("<I", data, off)[0]
    if magic not in (MH_MAGIC_64, MH_MAGIC):
        return []
    ncmds = struct.unpack_from("<I", data, off + 16)[0]
    p = off + (32 if magic == MH_MAGIC_64 else 28)
    out = []
    for _ in range(ncmds):
        if p + 8 > len(data):
            break
        cmd, size = struct.unpack_from("<II", data, p)
        if cmd == LC_BUILD_VERSION:
            platform, minos = struct.unpack_from("<II", data, p + 8)
            if platform == PLATFORM_MACOS:
                out.append(_version(minos))
        elif cmd == LC_VERSION_MIN_MACOSX:
            out.append(_version(struct.unpack_from("<I", data, p + 8)[0]))
        if size < 8:
            break
        p += size
    return out


def minimums(path: str) -> list[tuple[int, int, int]] | None:
    """The macOS minimums a file names (one per architecture slice); None if it isn't a Mach-O file."""
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            if len(head) < 4:
                return None
            if struct.unpack("<I", head)[0] not in (MH_MAGIC_64, MH_MAGIC) and \
                    struct.unpack(">I", head)[0] not in (FAT_MAGIC, FAT_MAGIC_64):
                return None
            data = head + f.read()
    except OSError:
        return None
    big = struct.unpack_from(">I", data, 0)[0]
    if big in (FAT_MAGIC, FAT_MAGIC_64):
        n = struct.unpack_from(">I", data, 4)[0]
        # Java class files share 0xCAFEBABE (then their version, 45 and up); a real fat file has a few slices
        if not 0 < n <= 20 or len(data) < 8 + n * (20 if big == FAT_MAGIC else 32):
            return None
        out = []
        for i in range(n):
            if big == FAT_MAGIC:
                off = struct.unpack_from(">I", data, 8 + i * 20 + 8)[0]
            else:
                off = struct.unpack_from(">Q", data, 8 + i * 32 + 8)[0]
            if off < len(data):
                out += _thin(data, off)
        return out
    return _thin(data, 0)


def scan(paths) -> dict[str, list[tuple[int, int, int]]]:
    found = {}
    for top in paths:
        walk = [(top, [], [os.path.basename(top)])] if os.path.isfile(top) else os.walk(top)
        for d, _, files in walk:
            for name in files:
                p = top if os.path.isfile(top) else os.path.join(d, name)
                if os.path.islink(p):
                    continue
                m = minimums(p)
                if m is not None:
                    found[p] = m
    return found


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 3 or argv[0] != "--max":
        print(__doc__)
        return 2
    limit = tuple(int(x) for x in argv[1].split(".")) + (0, 0)
    limit = limit[:3]
    found = scan(argv[2:])
    if not found:
        print("FAIL  no Mach-O files found")
        return 1
    too_new = {p: m for p, m in found.items() if any(v > limit for v in m)}
    top = max((v for m in found.values() for v in m), default=None)
    print(f"{len(found)} Mach-O files; highest minimum macOS: {'.'.join(map(str, top)) if top else 'none named'}")
    for p, m in sorted(too_new.items()):
        print(f"FAIL  needs macOS {'.'.join(map(str, max(m)))}: {p}")
    if too_new:
        return 1
    print(f"PASS  every file runs on macOS {argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
