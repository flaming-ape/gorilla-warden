# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""packaging/install-linux.sh (the one-line Linux install) against a stand-in release on a local web server.

The app in the stand-in release is a small shell script that records how it was called, so these tests check the
installer's own steps (download, hash check, layout, update, going-back copy, uninstall); the real app through the
same script is run by harness/vm_boot.py --oneline on a fresh Ubuntu VM.
"""
import functools
import http.server
import io
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import release_files  # noqa: E402

SCRIPT = os.path.join(ROOT, "packaging", "install-linux.sh")
ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())

# The initech's release keys (PROGRESS, Nov 2): the installer must carry exactly these public halves.
RELEASE_KEYS = {"gw-1": "c1cc25c6743ac8074655fe91b0865cf4d05fea638850dd836519269fc1af27fc",
                "gw-2": "22c321a684d7a82d5a1c96465f88ea7ec4672ae47205bf4932f0e7b779d28c00"}
TEST_KEY = Ed25519PrivateKey.generate()
TEST_PUB = base64.b64encode(TEST_KEY.public_key().public_bytes(
    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()


def sign(path: str, key_id: str = "test-1", key=None) -> None:
    """SHA256SUMS.sig next to SHA256SUMS, as gw-release-sign.py writes it."""
    with open(path, "rb") as f:
        sig = (key or TEST_KEY).sign(f.read())
    with open(path + ".sig", "w", encoding="ascii", newline="\r\n") as f:     # The initech signs on Windows
        f.write(f"{key_id} {base64.b64encode(sig).decode()}\n")


FAKE_APP = """#!/bin/sh
echo "$(basename "$(cd "$(dirname "$0")" && pwd -P)") $*" >> "$GW_FAKE_LOG"
[ "$1" = --help ] && [ -n "${GW_FAKE_BROKEN:-}" ] && { echo "GLIBC_2.99 not found" >&2; exit 1; }
[ "$1" = service ] && [ "$2" = uninstall ] && [ -n "${GW_FAKE_DECLINE:-}" ] && exit 2
[ "$1" = service ] && [ "$2" = install ] && [ -n "${GW_FAKE_SVC_FAIL:-}" ] && exit 1
exit 0
"""


def make_tgz(path: str, app: str = FAKE_APP, extra: dict | None = None):
    with tarfile.open(path, "w:gz") as t:
        for name, text, mode in [("gorilla-warden/gorilla-warden", app, 0o755),
                                 ("gorilla-warden/_internal/lib.txt", "lib\n", 0o644)] + \
                [(k, v, 0o644) for k, v in (extra or {}).items()]:
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), mode
            t.addfile(ti, io.BytesIO(data))


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class Harness(unittest.TestCase):
    """A stand-in release on a local web server, a stand-in systemctl, and the installer's calls to the app."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.home, self.rel = os.path.join(t, "home"), os.path.join(t, "release")
        os.makedirs(self.home)
        os.makedirs(self.rel)
        self.log = os.path.join(t, "calls.log")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=self.rel))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"
        self.lib = os.path.join(self.home, ".local", "lib", "gorilla-warden")
        self.bin = os.path.join(self.home, ".local", "bin", "gorilla-warden")

    def release(self, ver: str, **kw):
        for f in os.listdir(self.rel):
            os.remove(os.path.join(self.rel, f))
        src = os.path.join(self.tmp.name, f"gorilla-warden-{ver}-linux-{ARCH}.tar.gz")
        make_tgz(src, **kw)
        release_files.lay_out(self.rel, [src])
        sign(os.path.join(self.rel, "SHA256SUMS"))

    def run_script(self, *args, base=None, stdin_script=False, **env):
        # a stand-in systemctl first on PATH: the real one would act on this machine's user services
        fakebin = os.path.join(self.tmp.name, "fakebin")
        if not os.path.isdir(fakebin):
            os.makedirs(fakebin)
            with open(os.path.join(fakebin, "systemctl"), "w") as f:
                f.write('#!/bin/sh\necho "systemctl $*" >> "$GW_FAKE_LOG"\n')
            os.chmod(os.path.join(fakebin, "systemctl"), 0o755)
        e = {"PATH": fakebin + ":/usr/bin:/bin", "HOME": self.home, "GW_FAKE_LOG": self.log,
             "GW_INSTALL_BASE": base or self.base, "TMPDIR": self.tmp.name,
             "GW_INSTALL_TEST_KEY": f"test-1 {TEST_PUB}", **env}
        if stdin_script:     # as `curl ... | sh -s -- ARGS`
            with open(os.path.join(self.rel, "install-linux.sh"), "rb") as f:
                return subprocess.run(["sh", "-s", "--", *args], input=f.read(), env=e, capture_output=True,
                                      timeout=60)
        return subprocess.run(["sh", SCRIPT, *args], env=e, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)

    def calls(self) -> list[str]:
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def versions(self) -> list[str]:
        return sorted(os.listdir(os.path.join(self.lib, "versions")))



@unittest.skipUnless(sys.platform.startswith("linux") and ARCH, "the one-line install is for Linux")
class InstallLinuxTest(Harness):
    def test_fresh_install_layout_and_service(self):
        self.release("1.0.0")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"Installed Gorilla Warden 1.0.0", r.stdout)
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/1.0.0")
        self.assertEqual(os.path.realpath(self.bin), os.path.realpath(os.path.join(self.lib, "versions", "1.0.0", "gorilla-warden")))
        self.assertTrue(os.path.isfile(os.path.join(self.lib, "versions", "1.0.0", "_internal", "lib.txt")))
        self.assertEqual(self.calls(), ["gorilla-warden --help", "1.0.0 service install"])  # start check: staging folder
        self.assertFalse(os.path.lexists(os.path.join(self.lib, "previous")))
        self.assertIn(b"isn't on your PATH", r.stdout)
        self.assertEqual(self.versions(), ["1.0.0"])        # no staging folders left
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.startswith("gw-install")], [])

    def test_updates_keep_one_previous_version(self):
        for v in ("1.0.0", "1.1.0"):
            self.release(v)
            self.assertEqual(self.run_script().returncode, 0)
        r = self.run_script()       # 1.1.0 again: a repair, the going-back copy stays 1.0.0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(os.path.join(self.lib, "previous")), "versions/1.0.0")
        self.release("1.2.0")
        r = self.run_script()
        self.assertIn(b"Updated Gorilla Warden 1.1.0 -> 1.2.0", r.stdout)
        self.assertEqual(self.versions(), ["1.1.0", "1.2.0"])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/1.2.0")
        self.assertEqual(os.readlink(os.path.join(self.lib, "previous")), "versions/1.1.0")
        self.assertEqual(self.calls()[-1], "1.2.0 service install")     # restarts the service on the new one

    def test_changed_download_refused(self):
        self.release("1.0.0")
        self.assertEqual(self.run_script().returncode, 0)
        self.release("2.0.0")
        tgz = os.path.join(self.rel, f"gorilla-warden-2.0.0-linux-{ARCH}.tar.gz")
        make_tgz(tgz, app=FAKE_APP + "# changed\n")      # after SHA256SUMS was written
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"SHA-256 doesn't match", r.stderr)
        self.assertEqual(self.versions(), ["1.0.0"])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/1.0.0")

    def assert_refused(self, r, words: bytes):
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(words, r.stderr)
        self.assertIn(b"Nothing was installed", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.lib, "current")))
        self.assertEqual(self.calls(), [])

    def test_unsigned_release_refused(self):
        self.release("1.0.0")
        os.remove(os.path.join(self.rel, "SHA256SUMS.sig"))
        self.assert_refused(self.run_script(), b"SHA256SUMS.sig")

    def test_changed_list_refused(self):
        """A swapped archive with a SHA256SUMS rewritten to match it: the signature no longer fits."""
        self.release("1.0.0")
        sums = os.path.join(self.rel, "SHA256SUMS")
        tgz = os.path.join(self.rel, f"gorilla-warden-1.0.0-linux-{ARCH}.tar.gz")
        make_tgz(tgz, app=FAKE_APP + "# changed\n")
        with open(sums) as f:
            lines = [l for l in f.read().splitlines() if "linux" not in l]
        with open(sums, "w", newline="\n") as f:
            f.write("\n".join(sorted(lines + [f"{release_files.sha256(tgz)}  {os.path.basename(tgz)}"])) + "\n")
        self.assert_refused(self.run_script(), b"isn't signed by Flaming Ape's release key (test-1)")

    def test_other_key_refused(self):
        self.release("1.0.0")
        sums = os.path.join(self.rel, "SHA256SUMS")
        other = Ed25519PrivateKey.generate()
        sign(sums, "test-1", other)           # right name, wrong key
        self.assert_refused(self.run_script(), b"isn't signed by")
        sign(sums, "gw-1", TEST_KEY)          # the test key can't stand in for a built-in one
        self.assert_refused(self.run_script(), b"isn't signed by Flaming Ape's release key (gw-1)")
        sign(sums, "gw-9", TEST_KEY)
        self.assert_refused(self.run_script(), b"doesn't know (gw-9)")
        sign(sums, "test-1")                  # and the test key only for a release on this computer
        self.assertEqual(self.run_script(GW_INSTALL_TEST_KEY="").returncode, 1)

    def test_malformed_signature_refused(self):
        self.release("1.0.0")
        for text in ("", "test-1", "test-1 AAAA", "test-1 not;base64", "../x AAAA"):
            with open(os.path.join(self.rel, "SHA256SUMS.sig"), "w") as f:
                f.write(text + "\n")
            self.assert_refused(self.run_script(), b"")

    def test_needs_openssl_3(self):
        self.release("1.0.0")
        fake = os.path.join(self.tmp.name, "oldssl")
        os.makedirs(fake)
        with open(os.path.join(fake, "openssl"), "w") as f:
            f.write('#!/bin/sh\necho "OpenSSL 1.1.1w  11 Sep 2023"\n')
        os.chmod(os.path.join(fake, "openssl"), 0o755)
        r = self.run_script(PATH=os.path.join(self.tmp.name, "fakebin") + ":" + fake + ":/usr/bin:/bin")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"needs OpenSSL 3", r.stderr)
        self.assertFalse(os.path.exists(self.lib))

    def test_release_files_test_key(self):
        """release_files.py --test-key (release.yml's local copy, harness/vm_boot.py): signed, installable."""
        src = os.path.join(self.tmp.name, f"gorilla-warden-2.0.0-linux-{ARCH}.tar.gz")
        make_tgz(src)
        keyfile = os.path.join(self.tmp.name, "test-key")
        out = subprocess.run([sys.executable, os.path.join(ROOT, "packaging", "release_files.py"), "--test-key",
                              keyfile, self.rel, src], capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(keyfile) as f:
            key = f.read().strip()
        self.assertTrue(key.startswith("test-1 "))
        r = self.run_script(GW_INSTALL_TEST_KEY=key)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.versions(), ["2.0.0"])
        release_files.lay_out(self.rel, [src])         # a re-run drops the signature of the old list
        self.assertFalse(os.path.exists(os.path.join(self.rel, "SHA256SUMS.sig")))

    def test_built_in_keys_are_kens(self):
        with open(SCRIPT) as f:
            script = f.read()
        found = dict(re.findall(r'^\s*(gw-\d)\) echo "([A-Za-z0-9+/=]+)" ;;$', script, re.M))
        self.assertEqual({k: base64.b64decode(v).hex() for k, v in found.items()},
                         {k: "302a300506032b6570032100" + v for k, v in RELEASE_KEYS.items()})

    def test_app_that_cannot_start_changes_nothing(self):
        self.release("1.0.0")
        self.assertEqual(self.run_script().returncode, 0)
        self.release("2.0.0")
        r = self.run_script(GW_FAKE_BROKEN="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"GLIBC_2.99", r.stderr)
        self.assertIn(b"Nothing was changed", r.stderr)
        self.assertEqual(self.versions(), ["1.0.0"])
        self.assertEqual(self.calls()[-1], "gorilla-warden --help")     # never asked to install the service

    def test_plain_http_elsewhere_refused(self):
        self.release("1.0.0")
        r = self.run_script(base="http://192.0.2.1:9")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"must start with https://", r.stderr)
        self.assertFalse(os.path.exists(self.lib))

    def test_version_pin_and_bad_version(self):
        self.release("1.0.0")
        r = self.run_script("--version", "1.1.0")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"for version 1.0.0, not 1.1.0", r.stderr)
        r = self.run_script("--version", "../x")
        self.assertIn(b"not a version number", r.stderr)
        self.assertEqual(self.run_script("--version=v1.0.0").returncode, 0)

    def test_no_build_for_this_processor(self):
        other = "arm64" if ARCH == "x86_64" else "x86_64"
        src = os.path.join(self.tmp.name, f"gorilla-warden-1.0.0-linux-{other}.tar.gz")
        make_tgz(src)
        release_files.lay_out(self.rel, [src])
        sign(os.path.join(self.rel, "SHA256SUMS"))
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"no Linux {ARCH} build".encode(), r.stderr)

    def test_someone_elses_command_left_alone(self):
        os.makedirs(os.path.dirname(self.bin))
        with open(self.bin, "w") as f:
            f.write("mine\n")
        self.release("1.0.0")
        r = self.run_script("--no-service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"left alone", r.stdout)
        with open(self.bin) as f:
            self.assertEqual(f.read(), "mine\n")
        self.assertNotIn("1.0.0 service install", self.calls())

    def test_piped_like_curl_and_uninstall(self):
        self.release("1.0.0")
        r = self.run_script(stdin_script=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_script("--uninstall", stdin_script=True, GW_FAKE_DECLINE="1")    # e.g. --purge declined
        self.assertEqual(r.returncode, 2)
        self.assertTrue(os.path.isdir(self.lib))
        r = self.run_script("--uninstall", stdin_script=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[-1], "1.0.0 service uninstall")
        self.assertFalse(os.path.exists(self.lib))
        self.assertFalse(os.path.lexists(self.bin))
        r = self.run_script("--uninstall")
        self.assertIn(b"nothing to remove", r.stdout)

    def write_unit(self, ver: str) -> str:
        unit = os.path.join(self.home, ".config", "systemd", "user", "gorilla-warden.service")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        with open(unit, "w") as f:
            f.write(f'[Service]\nExecStart="{self.lib}/versions/{ver}/gorilla-warden" --no-browser\n')
        return unit

    def test_no_service_update_keeps_the_version_the_service_runs(self):
        self.release("1.0.0")
        self.assertEqual(self.run_script().returncode, 0)
        self.write_unit("1.0.0")
        for v in ("1.1.0", "1.2.0"):
            self.release(v)
            r = self.run_script("--no-service")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(b"The background service still runs 1.0.0", r.stdout)
        self.assertEqual(self.versions(), ["1.0.0", "1.1.0", "1.2.0"])
        self.release("1.3.0")
        self.assertEqual(self.run_script().returncode, 0)        # switches the service: 1.0.0 may go now
        self.assertEqual(self.versions(), ["1.2.0", "1.3.0"])

    def test_failed_service_switch_keeps_the_version_the_service_runs(self):
        self.release("1.0.0")
        self.assertEqual(self.run_script().returncode, 0)
        self.write_unit("1.0.0")
        self.release("1.1.0")
        self.assertEqual(self.run_script("--no-service").returncode, 0)
        self.release("1.2.0")
        r = self.run_script(GW_FAKE_SVC_FAIL="1")     # the service still runs 1.0.0: its folder must stay
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.versions(), ["1.0.0", "1.1.0", "1.2.0"])

    def test_interrupted_staging_is_cleared_and_stale_lock_taken_over(self):
        self.release("1.0.0")
        os.makedirs(os.path.join(self.lib, "versions", ".new-1.0.0.99999", "gorilla-warden"))
        os.makedirs(os.path.join(self.lib, ".lock"))
        with open(os.path.join(self.lib, ".lock", "pid"), "w") as f:
            f.write("999999999\n")            # no such process
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, "versions"))), ["1.0.0"])
        self.assertFalse(os.path.exists(os.path.join(self.lib, ".lock")))

    def test_running_install_holds_the_lock(self):
        self.release("1.0.0")
        os.makedirs(os.path.join(self.lib, ".lock"))
        with open(os.path.join(self.lib, ".lock", "pid"), "w") as f:
            f.write(f"{os.getpid()}\n")       # alive
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"another Gorilla Warden install is running", r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.lib, ".lock")))

    def test_uninstall_when_the_app_cannot_run(self):
        self.release("1.0.0")
        self.assertEqual(self.run_script().returncode, 0)
        unit = self.write_unit("1.0.0")
        os.chmod(os.path.join(self.lib, "versions", "1.0.0", "gorilla-warden"), 0o644)
        r = self.run_script("--uninstall", "--purge")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"can't delete its settings", r.stderr)
        self.assertTrue(os.path.exists(unit))
        r = self.run_script("--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"weren't put back", r.stdout)
        self.assertFalse(os.path.exists(unit))
        self.assertIn("systemctl --user disable --now gorilla-warden.service", self.calls())
        self.assertFalse(os.path.exists(self.lib))

    def test_uninstall_keeps_other_files_in_a_chosen_folder(self):
        lib = os.path.join(self.tmp.name, "mine")
        os.makedirs(lib)
        with open(os.path.join(lib, "user-file"), "w") as f:
            f.write("keep\n")
        r = self.run_script("--uninstall", GW_INSTALL_LIB=lib)
        self.assertEqual(r.returncode, 1)                   # not an install folder at all: nothing touched
        self.assertIn(b"doesn't look like", r.stderr)
        self.release("1.0.0")
        self.assertEqual(self.run_script(GW_INSTALL_LIB=lib).returncode, 0)
        r = self.run_script("--uninstall", GW_INSTALL_LIB=lib)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"is kept", r.stdout)
        self.assertEqual(os.listdir(lib), ["user-file"])

    def test_dangling_link_of_someone_else_left_alone(self):
        os.makedirs(os.path.dirname(self.bin))
        os.symlink("/opt/my-own-build/gorilla-warden", self.bin)
        self.release("1.0.0")
        r = self.run_script("--no-service")
        self.assertIn(b"left alone", r.stdout)
        self.assertEqual(os.readlink(self.bin), "/opt/my-own-build/gorilla-warden")

    def test_help_when_piped_and_user_in_address(self):
        self.release("1.0.0")
        r = self.run_script("--help", stdin_script=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn(b"--uninstall", r.stdout)
        r = self.run_script(base="http://localhost:1@192.0.2.1:9")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"can't contain a user name", r.stderr)

    def test_sums_file_lists_installer(self):
        self.release("1.0.0")
        with open(os.path.join(self.rel, "SHA256SUMS")) as f:
            names = [l.split("  ", 1)[1] for l in f.read().splitlines()]
        self.assertEqual(names, sorted([f"gorilla-warden-1.0.0-linux-{ARCH}.tar.gz", "install-linux.sh"]))

    def test_list_redone_over_all_release_files(self):
        """docs/proposed/publish-sums-all-files.patch: the draft step re-runs release_files.py over every file it
        uploads, so SHA256SUMS (and the signature over it) covers the Windows, macOS and .deb downloads too, not
        only the Linux job's files. The one-line install must still pick its own build from the longer list."""
        self.release("1.0.0")                      # what the Linux job of the release run leaves
        other = "arm64" if ARCH == "x86_64" else "x86_64"
        extra = {f"gorilla-warden-1.0.0-linux-{ARCH}.zip": b"zip", f"gorilla-warden-1.0.0-linux-{other}.tar.gz": b"x",
                 "gorilla-warden-1.0.0-windows-x86_64.zip": b"win", "gorilla-warden-1.0.0-setup.exe": b"MZ",
                 "gorilla-warden-1.0.0-macos-arm64.pkg": b"pkg", "gorilla-warden-1.0.0-macos-arm64.zip": b"mac",
                 "gorilla-warden_1.0.0_amd64.deb": b"deb"}
        for name, data in extra.items():
            with open(os.path.join(self.rel, name), "wb") as f:
                f.write(data)
        with open(os.path.join(self.rel, "install-linux.sh"), "rb") as f:
            script_before = f.read()
        release_files.lay_out(self.rel, [os.path.join(self.rel, n) for n in sorted(os.listdir(self.rel))])
        with open(os.path.join(self.rel, "SHA256SUMS")) as f:
            listed = {l.split("  ", 1)[1]: l.split("  ", 1)[0] for l in f.read().splitlines()}
        on_disk = sorted(n for n in os.listdir(self.rel) if n != "SHA256SUMS")
        self.assertEqual(sorted(listed), on_disk)
        for name in on_disk:
            self.assertEqual(listed[name], release_files.sha256(os.path.join(self.rel, name)), name)
        with open(os.path.join(self.rel, "install-linux.sh"), "rb") as f:
            self.assertEqual(f.read(), script_before)
        # where releases are signed (builder/release-signing), the offline signature is made over the draft's
        # list, after this step; a signature over the Linux-only list must not survive it
        sign = globals().get("sign")
        if sign:
            self.assertFalse(os.path.exists(os.path.join(self.rel, "SHA256SUMS.sig")))
            sign(os.path.join(self.rel, "SHA256SUMS"))
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"Installed Gorilla Warden 1.0.0", r.stdout)
        self.assertEqual(self.versions(), ["1.0.0"])



@unittest.skipUnless(sys.platform.startswith("linux") and ARCH, "the one-line install is for Linux")
class SystemInstallTest(Harness):
    """--system (docs/system-account-design.md): the same download and checks, the app root-owned in /opt, the
    service as its own account. Run without root here (GW_INSTALL_SYSTEM_TEST with stand-in folders)."""

    def setUp(self):
        super().setUp()
        self.lib = os.path.join(self.tmp.name, "opt", "gorilla-warden")
        self.bindir = os.path.join(self.tmp.name, "usr-local-bin")
        self.bin = os.path.join(self.bindir, "gorilla-warden")

    def system(self, *args, **env):
        return self.run_script("--system", *args, GW_INSTALL_SYSTEM_TEST="1", GW_INSTALL_LIB=self.lib,
                               GW_INSTALL_BIN=self.bindir, **env)

    def test_needs_sudo(self):
        self.release("1.0.0")
        r = self.run_script("--system")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"sudo sh -s -- --system", r.stderr)
        self.assertEqual(self.calls(), [])
        r = self.run_script("--system", GW_INSTALL_SYSTEM_TEST="1")     # the test switch alone: real folders, refused
        self.assertEqual(r.returncode, 1)

    def test_install_update_and_uninstall(self):
        self.release("1.0.0")
        old = os.umask(0o002)       # a group-writable default (some sudo setups): the app must still be root's only
        try:
            r = self.system()
        finally:
            os.umask(old)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/1.0.0")
        self.assertEqual(os.path.realpath(self.bin),
                         os.path.realpath(os.path.join(self.lib, "versions", "1.0.0", "gorilla-warden")))
        self.assertEqual(self.calls(), ["gorilla-warden --help", "1.0.0 service install --system"])
        self.assertIn(b"sudo gorilla-warden setup-link", r.stdout)
        self.assertNotIn(b"isn't on your PATH", r.stdout)
        for d in (self.lib, os.path.join(self.lib, "versions"), os.path.join(self.lib, "versions", "1.0.0")):
            self.assertEqual(os.stat(d).st_mode & 0o022, 0, d)        # only its owner (root) can change it
        self.release("1.1.0")
        r = self.system()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"Updated Gorilla Warden 1.0.0 -> 1.1.0", r.stdout)
        self.assertEqual(self.calls()[-1], "1.1.0 service install --system")
        r = self.system("--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[-1], "1.1.0 service uninstall --system")
        self.assertFalse(os.path.exists(self.lib))
        self.assertFalse(os.path.lexists(self.bin))

    def test_uninstall_declined_removes_nothing(self):
        self.release("1.0.0")
        self.assertEqual(self.system().returncode, 0)
        r = self.system("--uninstall", GW_FAKE_DECLINE="1")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.calls()[-1], "1.0.0 service uninstall --system")
        self.assertTrue(os.path.isdir(os.path.join(self.lib, "versions", "1.0.0")))


if __name__ == "__main__":
    unittest.main()
