# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""harness/release_check.py against a stand-in GitHub on 127.0.0.1: a good release passes; a changed file, a draft,
a missing file, a wrong signature, an http redirect, an installer pointing at another repo each fail; no request
ever carries a credential."""
import base64
import http.server
import json
import os
import shutil
import struct
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

from harness import release_check as rc
from tests.repo_packaging import load

make_manifest, release_files = load("make_manifest"), load("release_files")

REPO, TAG, VER = "flaming-ape/gorilla-warden", "v9.8.7", "9.8.7"


def pe_bytes(signed: bool) -> bytes:
    b = bytearray(1024)
    b[:2] = b"MZ"
    struct.pack_into("<I", b, 0x3C, 0x80)
    b[0x80:0x84] = b"PE\0\0"
    opt = 0x80 + 24
    struct.pack_into("<H", b, opt, 0x20B)
    if signed:
        struct.pack_into("<II", b, opt + 112 + 32, 0x400, 0x200)
    return bytes(b)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        srv = self.server
        srv.seen.append(dict(self.headers))
        if self.path == f"/repos/{REPO}/releases/tags/{TAG}":
            if srv.hidden:
                return self._send(404, b'{"message":"Not Found"}')
            port = srv.server_address[1]
            assets = []
            for n in sorted(os.listdir(srv.folder)):
                url = f"http://127.0.0.1:{port}/download/{TAG}/{n}"
                if n in srv.redirect:
                    url = f"http://127.0.0.1:{port}/redir/{n}"
                assets.append({"name": n, "size": os.path.getsize(os.path.join(srv.folder, n)),
                               "browser_download_url": url})
            return self._send(200, json.dumps({"tag_name": TAG, "name": "Gorilla Warden " + VER, "draft": srv.draft,
                                               "prerelease": True, "assets": assets}).encode())
        if self.path.startswith(f"/download/{TAG}/"):
            p = os.path.join(srv.folder, self.path.rsplit("/", 1)[1])
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    return self._send(200, f.read())
            return self._send(404, b"")
        if self.path.startswith("/redir/"):
            self.send_response(302)
            self.send_header("Location", "http://example.invalid/" + self.path.rsplit("/", 1)[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(404, b"")

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ReleaseCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "gorilla-warden"))
        app = os.path.join(src, "gorilla-warden", "gorilla-warden")
        with open(app, "w", newline="\n") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(app, 0o755)
        tgz = os.path.join(src, f"gorilla-warden-{VER}-linux-x86_64.tar.gz")
        with tarfile.open(tgz, "w:gz") as t:
            t.add(os.path.join(src, "gorilla-warden"), arcname="gorilla-warden")
        exe = os.path.join(src, f"gorilla-warden-{VER}-windows-x86_64-installer.exe")
        with open(exe, "wb") as f:
            f.write(pe_bytes(True))
        deb = os.path.join(src, f"gorilla-warden_{VER}_amd64.deb")
        with open(deb, "wb") as f:
            f.write(b"not really a deb")
        self.rel = os.path.join(self.tmp, "release")
        release_files.lay_out(self.rel, [tgz])       # as release.yml: the list covers the Linux files only
        for f in (exe, deb):                           # publish.yml adds the rest beside it
            shutil.copy2(f, self.rel)
        self.public = f"https://github.com/{REPO}/releases/download/{TAG}"
        self.expect = ["gorilla-warden-{v}-linux-x86_64.tar.gz", "gorilla-warden-{v}-windows-x86_64-installer.exe",
                       "gorilla-warden_{v}_amd64.deb", "install-linux.sh", "SHA256SUMS", "manifest.json"]
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives import serialization as ser
        self.sums_key = Ed25519PrivateKey.generate()
        spki = self.sums_key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
        self.sums_keys = {"test-1": base64.b64encode(spki).decode()}
        self.sign_sums()
        self.man_key = Ed25519PrivateKey.generate()
        self.man_keys = {"t1": make_manifest.public_hex(self.man_key)}
        self.write_manifest()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.folder, srv.seen, srv.hidden, srv.redirect, srv.draft = self.rel, [], False, set(), False
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.srv = srv
        self.api = f"http://127.0.0.1:{srv.server_address[1]}"

    def sign_sums(self, key=None):
        with open(os.path.join(self.rel, "SHA256SUMS"), "rb") as f:
            sig = (key or self.sums_key).sign(f.read())
        with open(os.path.join(self.rel, "SHA256SUMS.sig"), "w", newline="\n") as f:
            f.write(f"test-1 {base64.b64encode(sig).decode()}\n")

    def write_manifest(self):
        downloads = [make_manifest.download(d) for d in make_manifest.assets(self.rel, VER, self.public)]
        raw = make_manifest.build(self.man_key, "t1", VER, downloads, notes="test")
        with open(os.path.join(self.rel, "manifest.json"), "wb") as f:
            f.write(raw)

    def check(self, **kw):
        kw.setdefault("expect", self.expect)
        kw.setdefault("sums_keys", self.sums_keys)
        kw.setdefault("manifest_keys", self.man_keys)
        with mock.patch("builtins.print"):
            return rc.run(kw.pop("repo", REPO), TAG, os.path.join(self.tmp, "work"), api=self.api, **kw)

    def results(self, rep, check):
        return [r["result"] for r in rep.rows if r["check"] == check]

    def test_good_release_passes_and_sends_no_credential(self):
        rep = self.check(require_signed=True)
        self.assertEqual(rep.failed, [], rep.rows)
        for c in ("visible", "files", "downloads", "SHA256SUMS", "SHA256SUMS.sig", "manifest.json", "authenticode",
                  "installer address"):
            self.assertIn("PASS", self.results(rep, c), c)
        self.assertTrue(self.srv.seen)
        for h in self.srv.seen:
            self.assertFalse({k.lower() for k in h} & {"authorization", "cookie"}, h)
        # SHA256SUMS covers the Linux files, the manifest the installer; the note names what neither covers
        notes = " ".join(r["detail"] for r in rep.rows if r["check"] == "coverage")
        self.assertIn(f"gorilla-warden_{VER}_amd64.deb", notes)
        self.assertNotIn("installer.exe", notes)       # the manifest covers it

    def test_changed_file_fails(self):
        with open(os.path.join(self.rel, f"gorilla-warden-{VER}-linux-x86_64.tar.gz"), "ab") as f:
            f.write(b"x")
        rep = self.check()
        self.assertEqual(self.results(rep, "SHA256SUMS"), ["FAIL"])
        self.assertEqual(self.results(rep, "manifest.json"), ["FAIL"])

    def test_draft_or_private_is_invisible(self):
        self.srv.hidden = True
        rep = self.check()
        self.assertEqual([r["check"] for r in rep.rows], ["visible"])
        self.assertEqual(rep.failed[0]["check"], "visible")

    def test_a_draft_fails(self):     # what a signed-in owner's API answer looks like; a stranger gets the 404
        self.srv.draft = True
        rep = self.check()
        self.assertEqual([(r["check"], r["result"]) for r in rep.rows], [("visible", "FAIL")])

    def test_missing_file_fails(self):
        os.remove(os.path.join(self.rel, f"gorilla-warden_{VER}_amd64.deb"))
        rep = self.check()
        self.assertEqual(self.results(rep, "files")[0], "FAIL")
        self.assertIn("amd64.deb", rep.failed[0]["detail"])

    def test_signature_by_another_key_fails(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.sign_sums(Ed25519PrivateKey.generate())
        self.assertEqual(self.results(self.check(), "SHA256SUMS.sig"), ["FAIL"])

    def test_signature_by_an_unknown_key_id_fails(self):
        p = os.path.join(self.rel, "SHA256SUMS.sig")
        with open(p) as f:
            sig = f.read().replace("test-1 ", "zz-9 ")
        with open(p, "w", newline="\n") as f:
            f.write(sig)
        rep = self.check(sums_keys={})
        self.assertEqual(self.results(rep, "SHA256SUMS.sig"), ["FAIL"])
        self.assertIn("doesn't know (zz-9)", rep.failed[0]["detail"])

    def test_unsigned_list_is_a_note_unless_required(self):
        os.remove(os.path.join(self.rel, "SHA256SUMS.sig"))
        self.assertEqual(self.results(self.check(), "SHA256SUMS.sig"), ["NOTE"])
        rep = self.check(require_signed=True)
        self.assertIn("FAIL", self.results(rep, "SHA256SUMS.sig"))
        self.assertEqual(self.results(rep, "files")[0], "FAIL")
        self.assertIn("SHA256SUMS.sig", rep.failed[0]["detail"])

    def test_manifest_by_another_key_fails_and_no_key_is_a_note(self):
        self.assertEqual(self.results(self.check(manifest_keys={"t1": "00" * 32}), "manifest.json"), ["FAIL"])
        self.assertEqual(self.results(self.check(manifest_keys={}), "manifest.json"), ["NOTE"])

    def test_hand_signing_files(self):
        """publish.yml (A9): manifest.payload and the initech's manifest.payload.sig stay on the release; they're checked,
        not reported as unexpected files."""
        with open(os.path.join(self.rel, "manifest.json"), "rb") as f:
            body = base64.b64decode(json.load(f)["payload"])
        with open(os.path.join(self.rel, "manifest.payload"), "wb") as f:
            f.write(body)
        sig = os.path.join(self.rel, "manifest.payload.sig")
        with open(sig, "w", newline="\n") as f:
            f.write(f"t1 {base64.b64encode(self.man_key.sign(body)).decode()}\n")
        rep = self.check(require_signed=True)
        self.assertEqual(rep.failed, [], rep.rows)
        self.assertEqual(self.results(rep, "manifest.payload"), ["PASS"])
        self.assertFalse([r for r in rep.rows if "manifest.payload" in r["detail"] and r["check"] != "manifest.payload"])
        with open(os.path.join(self.rel, "manifest.payload"), "wb") as f:      # re-dated, waiting for attach
            f.write(body.replace(b'"format":1', b'"format":1 '))
        os.remove(sig)
        self.assertEqual(self.results(self.check(), "manifest.payload"), ["NOTE"])
        with open(sig, "w") as f:                                               # a signature that doesn't match
            f.write(f"t1 {base64.b64encode(self.man_key.sign(b'other')).decode()}\n")
        self.assertEqual(self.results(self.check(), "manifest.payload"), ["FAIL"])

    def test_manifest_pointing_at_another_release_fails(self):
        self.public = f"https://github.com/{REPO}/releases/download/v0.0.1"
        self.write_manifest()
        rep = self.check()
        self.assertEqual(self.results(rep, "manifest.json"), ["FAIL"])
        self.assertIn("isn't under", rep.failed[0]["detail"])

    def test_redirect_to_plain_http_elsewhere_is_refused(self):
        self.srv.redirect = {"manifest.json"}
        rep = self.check()
        self.assertEqual(self.results(rep, "downloads"), ["FAIL"])
        self.assertIn("refused address", rep.failed[0]["detail"])

    def test_installer_pointing_at_another_repo_fails(self):
        rep = self.check(repo="someone/else")
        self.assertEqual(self.results(rep, "visible"), ["FAIL"])        # this stand-in only knows REPO
        # the address check itself: same files, another repo name in the script
        p = os.path.join(self.rel, "install-linux.sh")
        with open(p, encoding="utf-8") as f:
            text = f.read()
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text.replace(f'REPO_RELEASES="https://github.com/{REPO}/releases"',
                                 'REPO_RELEASES="https://github.com/other/place/releases"'))
        rep = self.check()
        self.assertEqual(self.results(rep, "installer address"), ["FAIL"])

    def test_installer_keys_and_authenticode(self):
        p = os.path.join(self.tmp, "i.sh")
        with open(p, "w") as f:
            f.write('x\nrelease_key() {\n    case "$1" in\n        gw-1) echo "QUJD" ;;\n'
                    '        gw-2) echo "REVG" ;;\n    esac\n}\n')
        self.assertEqual(rc.installer_keys(p), {"gw-1": "QUJD", "gw-2": "REVG"})
        q = os.path.join(self.tmp, "u.exe")
        with open(q, "wb") as f:
            f.write(pe_bytes(False))
        self.assertFalse(rc.authenticode_present(q))
        with open(q, "wb") as f:
            f.write(pe_bytes(True))
        self.assertTrue(rc.authenticode_present(q))
        self.assertFalse(rc.allowed("http://example.com/x"))
        self.assertFalse(rc.allowed("https://u:p@example.com/x"))
        self.assertTrue(rc.allowed("http://127.0.0.1:9/x"))

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("curl"), "the one-line install is Linux")
    def test_install_from_the_downloaded_script(self):
        with mock.patch.dict(os.environ, {"GW_RELEASE_CHECK_NO_SMOKE": "1"}):
            rep = self.check(install=True)
        self.assertEqual(rep.failed, [], rep.rows)
        self.assertEqual(self.results(rep, "install"), ["PASS"])
        self.assertEqual(self.results(rep, "installed app"), ["PASS"])


if __name__ == "__main__":
    unittest.main()
