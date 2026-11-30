# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""THIRD-PARTY-LICENSES.txt (packaging/third_party_licenses.py): every pinned package's licence text, or no build."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"))
import third_party_licenses as tpl  # noqa: E402


class ThirdPartyLicenses(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def req(self, text: str) -> str:
        p = os.path.join(self.tmp.name, "requirements.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_markers_pick_this_os_only(self):
        p = self.req('# comment\naiohttp==3.14.3\npywin32==312; sys_platform == "win32"\n'
                     'jeepney==0.9.0; sys_platform == "linux"\njaraco.classes==3.4.0  # note\n')
        self.assertEqual(tpl.pinned(p, "win32"), ["aiohttp", "pywin32", "jaraco.classes"])
        self.assertEqual(tpl.pinned(p, "linux"), ["aiohttp", "jeepney", "jaraco.classes"])
        self.assertEqual(tpl.pinned(p, "darwin"), ["aiohttp", "jaraco.classes"])

    def test_unknown_marker_stops_the_build(self):
        with self.assertRaises(SystemExit):
            tpl.pinned(self.req('x==1; python_version < "3.13"\n'), "linux")

    def test_texts_python_and_bootloader_are_in(self):
        out = tpl.write(self.tmp.name, ["aiohttp"])
        with open(out, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("aiohttp ", text)
        self.assertIn("Apache License", text)
        self.assertIn("PYTHON SOFTWARE FOUNDATION LICENSE", text)
        self.assertIn("bootloader exception", text)

    def test_missing_package_stops_the_build(self):
        with self.assertRaises(SystemExit) as e:
            tpl.render(["aiohttp", "no-such-package-gw"])
        self.assertIn("no-such-package-gw", str(e.exception))

    def test_every_pinned_package_here_has_a_text(self):
        """The real requirements.txt on this OS: what a release build would write."""
        self.assertIn("cryptography", tpl.render(tpl.pinned()))

    def test_package_without_metadata_text_gets_the_shipped_one(self):
        """pyobjc-core's wheel lists no licence file (macOS gate, Oct 31): its upstream text from licenses/ is used."""
        class Dist:
            files = []
            version = "12.2.2"
            metadata = {"Name": "pyobjc-core", "License": "MIT"}
        real = tpl.md.distribution
        self.addCleanup(setattr, tpl.md, "distribution", real)
        tpl.md.distribution = lambda n: Dist() if n == "pyobjc-core" else real(n)
        text = tpl.render(["pyobjc-core"])
        self.assertIn("pyobjc-core 12.2.2 (MIT)", text)
        self.assertIn("Ronald Oussoren", text)
        with self.assertRaises(SystemExit):        # a package with no text anywhere still stops the build
            tpl.md.distribution = lambda n: Dist()
            tpl.render(["another-package"])

    def bundle(self, *names) -> str:
        d = os.path.join(self.tmp.name, "bundle", "_internal")
        os.makedirs(d, exist_ok=True)
        for n in names:
            open(os.path.join(d, n), "w").close()
        return os.path.dirname(d)

    def test_native_libraries_get_their_texts(self):
        b = self.bundle("libssl.so.3", "libcrypto.3.dylib", "libgcc_s.so.1", "VCRUNTIME140.dll",
                        "api-ms-win-crt-heap-l1-1-0.dll", "libpython3.14.so.1.0",
                        "_ssl.cpython-314-x86_64-linux-gnu.so", "_rust.abi3.so")
        text = tpl.render_native(b)
        self.assertIn("OpenSSL (libcrypto.3.dylib, libssl.so.3)", text)
        self.assertIn("Apache License", text)
        self.assertIn("GCC RUNTIME LIBRARY EXCEPTION", text)
        self.assertIn("Microsoft Corporation", text)
        self.assertNotIn("_ssl.cpython", text)

    def test_unknown_library_stops_the_build(self):
        with self.assertRaises(SystemExit) as e:
            tpl.render_native(self.bundle("libssl.so.3", "libmystery.so.2"))
        self.assertIn("libmystery.so.2", str(e.exception))

    def test_readline_stops_the_build(self):
        with self.assertRaises(SystemExit) as e:
            tpl.render_native(self.bundle("libreadline.so.8"))
        self.assertIn("GPL-3", str(e.exception))

    def test_every_listed_text_exists(self):
        for _, _, texts in tpl.NATIVE + [(None, None, v) for v in tpl.SHIPPED.values()]:
            for name in texts:
                self.assertTrue(os.path.getsize(os.path.join(tpl.LICENSES, name)) > 100, name)


if __name__ == "__main__":
    unittest.main()
