# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""publish -> mac (the initech's OK, Nov 25; built Nov 29): make_manifest.py mac-swap remakes the draft's SHA256SUMS and
manifest.payload for the initech's signed Mac installer. Only the .pkg's SHA-256 may change, and only when both lists name
the release run's unsigned file."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
import unittest

from gw import updatecheck
from tests.repo_packaging import load

mm = load("make_manifest")
V = "9.1.0"
PKG = f"gorilla-warden-{V}-macos-arm64.pkg"
EXE = f"gorilla-warden-{V}-windows-x86_64-installer.exe"
BASE = f"https://github.com/flaming-ape/gorilla-warden/releases/download/v{V}"


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class MacSwapTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "u"))
        os.makedirs(os.path.join(self.d, "s"))
        self.u = os.path.join(self.d, "u", PKG)
        self.s = os.path.join(self.d, "s", PKG)
        with open(self.u, "wb") as f:
            f.write(b"unsigned pkg")
        with open(self.s, "wb") as f:
            f.write(b"signed pkg, longer")
        exe = os.path.join(self.d, "u", EXE)
        with open(exe, "wb") as f:
            f.write(b"windows")
        self.sums = (f"{sha(b'windows')}  {EXE}\n{sha(b'unsigned pkg')}  {PKG}\n"
                     f"{sha(b'tar')}  gorilla-warden-{V}-linux-x86_64.tar.gz\n")
        p = mm.build_payload(V, [mm.download(f"windows={exe}@{BASE}/{EXE}"), mm.download(f"macos={self.u}@{BASE}/{PKG}")],
                             notes="Notes.", rollout=10, now=time.time(), fixed=["cs-1001"])
        self.payload = mm.payload_bytes(p)

    def swap(self, payload=None, sums=None, u=None, s=None):
        return mm.mac_swap(self.payload if payload is None else payload, self.sums if sums is None else sums,
                           u or self.u, s or self.s)

    def refused(self, text, **kw):
        with self.assertRaises(SystemExit) as cm:
            self.swap(**kw)
        self.assertIn(text, str(cm.exception))

    def test_only_the_pkg_hash_changes(self):
        sums, body = self.swap()
        old, new = self.sums.splitlines(), sums.splitlines()
        self.assertEqual(new[0], old[0])
        self.assertEqual(new[2], old[2])
        self.assertEqual(new[1], f"{sha(b'signed pkg, longer')}  {PKG}")
        self.assertTrue(sums.endswith("\n"))
        a, b = json.loads(self.payload), json.loads(body)
        self.assertEqual(b["versions"][0]["downloads"][1]["sha256"], sha(b"signed pkg, longer"))
        b["versions"][0]["downloads"][1]["sha256"] = sha(b"unsigned pkg")
        self.assertEqual(a, b)                             # dates, rollout, notes, tickets, prices, urls: unchanged
        self.assertEqual(body, mm.payload_bytes(json.loads(body)))      # canonical bytes, accepted as installs do
        updatecheck._check(json.loads(body))

    def test_refusals(self):
        self.refused("same file", s=self.u)
        other = os.path.join(self.d, "s", f"gorilla-warden-{V}-macos-x86_64.pkg")
        with open(other, "wb") as f:
            f.write(b"x")
        self.refused("same gorilla-warden-<version>-macos-arm64.pkg name", s=other)
        self.refused("SHA256SUMS lists", sums=self.sums.replace(sha(b"unsigned pkg"), sha(b"something else")))
        self.refused("has 0 lines", sums=self.sums.replace(PKG, "x.pkg"))
        self.refused("has 2 lines", sums=self.sums + f"{sha(b'unsigned pkg')}  {PKG}\n")
        bad = json.loads(self.payload)
        bad["versions"][0]["downloads"][1]["sha256"] = sha(b"something else")
        self.refused("the payload lists", payload=mm.payload_bytes(bad))
        bad = json.loads(self.payload)
        bad["versions"][0]["downloads"].pop(1)
        self.refused("exactly one macos download", payload=mm.payload_bytes(bad))
        bad = json.loads(self.payload)
        bad["versions"][0]["version"] = "9.1.1"
        self.refused("exactly version 9.1.0", payload=mm.payload_bytes(bad))

    def test_command_writes_both_files(self):
        for name, data in (("manifest.payload", self.payload), ("SHA256SUMS", self.sums.encode())):
            with open(os.path.join(self.d, name), "wb") as f:
                f.write(data)
        out = os.path.join(self.d, "out")
        with contextlib.redirect_stdout(io.StringIO()) as o:
            rc = mm.main(["mac-swap", "--payload", os.path.join(self.d, "manifest.payload"), "--sums",
                          os.path.join(self.d, "SHA256SUMS"), "--unsigned", self.u, "--signed", self.s, "--out-dir", out])
        self.assertEqual(rc, 0)
        self.assertIn(f"{sha(b'unsigned pkg')} -> {sha(b'signed pkg, longer')}", o.getvalue())
        want_sums, want_body = self.swap()
        with open(os.path.join(out, "SHA256SUMS"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), want_sums)
        with open(os.path.join(out, "manifest.payload"), "rb") as f:
            self.assertEqual(f.read(), want_body)


if __name__ == "__main__":
    unittest.main()
