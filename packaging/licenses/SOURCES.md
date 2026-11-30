# Where these licence texts come from

Downloaded Oct 30, 2026 from each project's own repository, unchanged. `packaging/third_party_licenses.py` puts the
ones for the libraries actually in a bundle into its THIRD-PARTY-LICENSES.txt.

| File | Library (bundle file names) | Source |
|---|---|---|
| openssl.txt | OpenSSL (libssl, libcrypto) | github.com/openssl/openssl LICENSE.txt |
| libffi.txt | libffi | github.com/libffi/libffi LICENSE |
| zlib.txt | zlib (libz) | github.com/madler/zlib LICENSE |
| zstd.txt | Zstandard (libzstd) | github.com/facebook/zstd LICENSE |
| bzip2.txt | bzip2 (libbz2) | gitlab.com/bzip2/bzip2 COPYING |
| xz.txt, xz-0bsd.txt | XZ Utils (liblzma) | github.com/tukaani-project/xz COPYING, COPYING.0BSD |
| sqlite.txt | SQLite (libsqlite3, sqlite3.dll) | github.com/sqlite/sqlite LICENSE.md |
| expat.txt | Expat (libexpat) | github.com/libexpat/libexpat expat/COPYING |
| ncurses.txt | ncurses (libtinfo) | github.com/mirror/ncurses COPYING |
| libuuid.txt | libuuid (util-linux) | github.com/util-linux/util-linux libuuid/COPYING, Documentation/licenses/COPYING.BSD-3-Clause; copyright line from libuuid/src/gen_uuid.c |
| gcc-runtime-exception.txt, gpl-3.0.txt | GCC runtime (libgcc_s, libstdc++) | github.com/gcc-mirror/gcc COPYING.RUNTIME, COPYING3 |
| pyobjc-core.txt | PyObjC core (Python package, macOS; its wheel has no licence file), downloaded Oct 31, 2026 | github.com/ronaldoussoren/pyobjc tag v12.2.2, pyobjc-core/License.txt |
| microsoft-runtime.txt | Microsoft C runtime (Windows) | written here: a note, Microsoft publishes no text to ship |

GNU Readline (GPL-3) is deliberately not bundled: `build_bundle.py` excludes Python's readline module, and the
licence step stops a build that contains libreadline.
