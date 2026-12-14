# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Update now on the macOS system install (gw/sysupdate.py *_mac): the root step with stand-ins for the network,
`installer`, the service check and the ports (never runs as root, never runs installer)."""
import asyncio
import hashlib
import json
import subprocess
import os
import shutil
import tempfile
import unittest

from gw import sysupdate, updater
from gw.updater import UpdateError


def put_app(app, ver, extra="old"):
    os.makedirs(os.path.join(app, "_internal"), exist_ok=True)
    with open(os.path.join(app, "_internal", "VERSION"), "w") as f:
        f.write(ver + " (abc1234)\n")      # as every build writes it (packaging/build_bundle.py)
    with open(os.path.join(app, "gorilla-warden"), "w") as f:
        f.write(extra)


class _Ran:
    def __init__(self, returncode, stdout, stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


# `pkgutil --check-signature` as macOS prints it (the layout of Apple's tool; the Team ID in brackets at the end of
# the first certificate's name)
SIGNED_OURS = """Package "gorilla-warden-0.6.5.pkg":
   Status: signed by a developer certificate issued by Apple for distribution
   Notarization: trusted by the Apple notary service
   Signed with a trusted timestamp on: 2026-12-10 18:30:00 +0000
   Certificate Chain:
    1. Developer ID Installer: Flaming Ape LLC (3M7SZDD3AJ)
       Expires: 2031-12-01 00:00:00 +0000
       SHA256 Fingerprint:
           AA BB CC
       ------------------------------------------------------------------------
    2. Developer ID Certification Authority
       Expires: 2031-09-17 00:00:00 +0000
       ------------------------------------------------------------------------
    3. Apple Root CA
       Expires: 2035-02-09 21:40:36 +0000
"""
SIGNED_OTHER = SIGNED_OURS.replace("Flaming Ape LLC (3M7SZDD3AJ)", "Someone Else Inc (ABCDE12345)")
UNSIGNED = """Package "gorilla-warden-0.6.5.pkg":
   Status: no signature
"""
SELF_SIGNED = """Package "gorilla-warden-0.6.5.pkg":
   Status: signed by untrusted certificate
   Certificate Chain:
    1. Developer ID Installer: Flaming Ape LLC (3M7SZDD3AJ)
"""
APP_CERT = SIGNED_OURS.replace("Developer ID Installer:", "Developer ID Application:")


@unittest.skipIf(os.name == "nt", "the macOS system install")
class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gw-sysupd-mac-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app = os.path.join(self.tmp, "GorillaWarden", "app")
        self.state = os.path.join(self.tmp, "state")
        put_app(self.app, "0.6.4")
        self.euid = os.geteuid()


class InstalledVersion(_Base):
    def _write(self, text):
        with open(os.path.join(self.app, "_internal", "VERSION"), "w") as f:
            f.write(text)

    def test_the_build_s_version_file_is_read_as_its_first_word(self):
        """Mac mini, Nov 23: a real build's "0.6.4 (abc1234)" read whole was "no installed version", so Update
        now never asked for the password on any Mac."""
        for text, want in (("0.6.4 (abc1234)\n", "0.6.4"), ("0.6.4\n", "0.6.4"), ("0.6.4 (unknown)", "0.6.4")):
            with self.subTest(text):
                self._write(text)
                self.assertEqual(sysupdate.mac_installed(self.app), want)
                self.assertEqual(sysupdate.mac_check_request("0.6.5", self.app), want)

    def test_no_number_first_is_still_no_version(self):
        for text in ("", "\n", "(abc1234) 0.6.4", "v0.6.4 (abc)", "0.6.4x (abc)"):
            with self.subTest(text):
                self._write(text)
                with self.assertRaises(UpdateError):
                    sysupdate.mac_installed(self.app)

    def test_the_tray_offers_the_password_window_on_a_real_build(self):
        from gw import tray
        self._write("0.6.4 (abc1234)\n")
        prog = os.path.join(self.app, "gorilla-warden")
        cmd, _ = tray.update_now_command_mac("9.9.9", problem=lambda *a: None, app=prog, osascript=prog)
        self.assertIsNotNone(cmd)


class _PrepareBase(_Base):
    def listing(self, ver="0.6.5", os_name="macos", expires=None, sha=None):
        return {"expires": expires or 4e9, "versions": [{"version": ver, "downloads": [
            {"os": os_name, "url": "https://example.invalid/x.pkg", "sha256": sha or "ab" * 32}]}]}

    def prepare(self, ver="0.6.5", listing=None, machine="arm64", download=None, pkgutil=None):
        got = {}

        async def fetch(url):
            got["url"] = url
            return b"raw"

        async def dl(url, path, sha):
            got["dl"] = (url, path, sha)
            with open(path, "wb") as f:
                f.write(b"pkg")
        orig = sysupdate.updatecheck.verify
        sysupdate.updatecheck.verify = lambda raw, keys=None: listing or self.listing()
        self.addCleanup(setattr, sysupdate.updatecheck, "verify", orig)
        run = pkgutil or (lambda cmd: _Ran(0, SIGNED_OURS))
        pkg = asyncio.run(sysupdate.prepare_mac(ver, self.app, self.state, fetch_list=fetch, download=download or dl,
                                                machine=lambda: machine, euid=self.euid, run=run))
        return pkg, got


class PrepareMac(_PrepareBase):
    def test_downloads_the_macos_pkg_from_the_built_in_list_into_a_private_folder(self):
        pkg, got = self.prepare()
        self.assertEqual(got["url"], sysupdate.updatecheck.MANIFEST_URL)
        self.assertEqual(got["dl"][0], "https://example.invalid/x.pkg")
        self.assertEqual(got["dl"][2], "ab" * 32)
        self.assertTrue(os.path.isfile(pkg))
        self.assertEqual(os.stat(os.path.dirname(pkg)).st_mode & 0o777, 0o700)
        self.assertEqual(os.path.dirname(os.path.dirname(pkg)), self.state)

    def test_refusals_change_nothing(self):
        for ver, kw, words in (("0.6.4", {}, "isn't newer"), ("0.6.3", {}, "isn't newer"), ("x;rm", {}, "version"),
                               ("0.6.5", {"machine": "x86_64"}, "Apple-silicon"),
                               ("0.6.5", {"listing": self.listing(os_name="linux-arm64")}, "no download"),
                               ("0.6.5", {"listing": self.listing(ver="0.6.6")}, "isn't in the signed"),
                               ("0.6.5", {"listing": self.listing(expires=1)}, "expired")):
            with self.assertRaises(UpdateError, msg=ver) as cm:
                self.prepare(ver, **kw)
            self.assertIn(words, str(cm.exception))
        self.assertEqual(os.listdir(self.state) if os.path.isdir(self.state) else [], [])

    def test_a_bad_download_leaves_no_folder(self):
        async def bad(url, path, sha):
            open(path, "wb").close()
            raise sysupdate.updatecheck.ManifestError("the download's SHA-256 doesn't match the signed list")
        with self.assertRaises(UpdateError) as cm:
            self.prepare(download=bad)
        self.assertIn("SHA-256", str(cm.exception))
        self.assertEqual(os.listdir(self.state), [])


class PkgSignedByUs(_PrepareBase):
    """1.1 list #3 (initech, Nov 25; Mac signing plan Nov 18: "Update now will also check that the installer's Team ID
    is Flaming Ape LLC's before installing"): after the download matched the signed list, macOS's own pkgutil must
    say the .pkg is signed by an Apple-issued Developer ID Installer certificate with our Team ID, or nothing is
    installed and the download goes."""

    def test_our_team_id_is_built_in(self):
        """A proof build that installs a test-signed .pkg changes MAC_TEAM_ID on a branch that is never merged; this
        fails there, so the gate stops it (as test_updatecheck does for the keys and the list address)."""
        self.assertEqual(sysupdate.MAC_TEAM_ID, "3M7SZDD3AJ")
        with open(sysupdate.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("PROOF BUILD", src)
        self.assertNotIn("TEST BUILD", src)

    def test_our_signed_pkg_is_accepted_with_apples_own_tool(self):
        cmds = []

        def run(cmd):
            cmds.append(cmd)
            return _Ran(0, SIGNED_OURS)
        pkg, _ = self.prepare(pkgutil=run)
        self.assertTrue(os.path.isfile(pkg))
        self.assertEqual(cmds, [["/usr/sbin/pkgutil", "--check-signature", pkg]])

    def test_anything_else_is_refused_and_the_download_goes(self):
        for name, ran, words in (
                ("unsigned", _Ran(1, UNSIGNED), "isn't signed by Flaming Ape LLC"),
                ("another company", _Ran(0, SIGNED_OTHER), "ABCDE12345"),
                ("not trusted by Apple", _Ran(0, SELF_SIGNED), "untrusted"),
                ("an app certificate, not an installer one", _Ran(0, APP_CERT), "isn't signed by Flaming Ape LLC"),
                ("pkgutil failed", _Ran(1, SIGNED_OURS), "isn't signed by Flaming Ape LLC"),
                ("nothing printed", _Ran(0, ""), "isn't signed by Flaming Ape LLC"),
                ("our name, another Team ID", _Ran(0, SIGNED_OURS.replace("3M7SZDD3AJ", "L349U3XFYX")),
                 "L349U3XFYX")):
            with self.subTest(name):
                with self.assertRaises(UpdateError) as cm:
                    self.prepare(pkgutil=lambda cmd, r=ran: r)
                self.assertIn("othing changed", str(cm.exception))
                self.assertIn(words, str(cm.exception))
                self.assertEqual(os.listdir(self.state), [])

    def test_the_refusal_reads_as_initech_approved_it(self):
        """1.1 review item 7 (initech, Dec 7): the dashboard's line, word for word, Advanced part after it."""
        with self.assertRaises(UpdateError) as cm:
            self.prepare(pkgutil=lambda cmd: _Ran(1, UNSIGNED))
        line = updater.message({"to": "0.8.0", "outcome": "not_started", "reason": str(cm.exception)})
        self.assertTrue(line.startswith(
            "The update to 0.8.0 wasn't installed, because its installer isn't signed by Flaming Ape LLC, the maker "
            "of Gorilla Warden. Nothing changed. Try again later. If it keeps happening, use Report a bug.\nAdvanced: "
            "pkgutil --check-signature"), line)

    def test_no_pkgutil_is_a_refusal_too(self):
        def run(cmd):
            raise FileNotFoundError(cmd[0])
        with self.assertRaises(UpdateError) as cm:
            self.prepare(pkgutil=run)
        self.assertIn("couldn't check who signed", str(cm.exception))
        self.assertEqual(os.listdir(self.state), [])

    def test_only_the_first_certificate_counts(self):
        """The Team ID must be the signer's (certificate 1), not one further down the chain."""
        text = SIGNED_OTHER.replace("    3. Apple Root CA", "    3. Developer ID Installer: Flaming Ape LLC (3M7SZDD3AJ)")
        with self.assertRaises(UpdateError):
            self.prepare(pkgutil=lambda cmd: _Ran(0, text))

    def test_the_refusal_is_in_plain_words_with_details_on_the_advanced_line(self):
        with self.assertRaises(UpdateError) as cm:
            self.prepare(pkgutil=lambda cmd: _Ran(0, SIGNED_OTHER))
        first, _, advanced = str(cm.exception).partition("\nAdvanced: ")
        self.assertNotIn("pkgutil", first)
        self.assertNotIn("Team ID", first)
        self.assertIn("Team ID ABCDE12345", advanced)
        self.assertIn("3M7SZDD3AJ", advanced)


class SwitchMac(_Base):
    def setUp(self):
        super().setUp()
        self.pkgdir = os.path.join(self.state, ".dl-x")
        os.makedirs(self.pkgdir)
        self.pkg = os.path.join(self.pkgdir, "gorilla-warden-0.6.5.pkg")
        open(self.pkg, "w").close()
        self.ran, self.restarts, self.backups, self.reinstalls = [], [], [], []

    def switch(self, installs="0.6.5", rc=0, answers=(True,), owner=None, backup=None, check=None):
        answers = list(answers)
        self.marked = []

        class R:
            returncode = rc

        def run(cmd):
            self.ran.append(cmd)
            if cmd[0] == "/usr/sbin/installer":
                self.marked.append(os.path.exists(os.path.join(self.state, sysupdate.MAC_UPDATING)))
                if rc == "raise":
                    raise subprocess.TimeoutExpired(cmd, 900)
            if rc == 0 and installs:
                put_app(self.app, installs, extra="new")
            return R()

        def default_check():
            ok = answers.pop(0) if answers else True
            return ok, "ok" if ok else "the dashboard didn't answer"
        return sysupdate.switch_mac("0.6.5", self.pkg, self.app, self.state, ddir=self.tmp, run=run,
                                    check=check or default_check, owner=owner or (lambda: None),
                                    backup=backup or (lambda: self.backups.append(1)),
                                    restart=lambda: self.restarts.append(sysupdate.mac_installed(self.app)),
                                    reinstall=lambda: self.reinstalls.append(sysupdate.mac_installed(self.app)),
                                    euid=self.euid)

    def result(self):
        with open(os.path.join(self.state, updater.RESULT)) as f:
            return json.load(f)

    def program(self):
        with open(os.path.join(self.app, "gorilla-warden")) as f:
            return f.read()

    def test_installs_with_the_systems_installer_and_reports(self):
        res = self.switch()
        self.assertEqual(self.ran, [["/usr/sbin/installer", "-pkg", self.pkg, "-target", "/"]])
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual((res["from"], res["to"]), ("0.6.4", "0.6.5"))
        self.assertEqual(self.result()["outcome"], "updated")
        self.assertEqual(self.backups, [1])           # the database copied first
        self.assertEqual(self.restarts, ["0.6.5"])    # the new program runs, whatever the postinstall managed
        self.assertEqual(self.reinstalls, [])
        self.assertEqual(self.program(), "new")
        self.assertFalse(os.path.exists(self.pkgdir))
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.app))), ["app"])     # no copy left

    def test_the_postinstall_is_told_update_now_runs_it_only_while_installer_runs(self):
        # so the .pkg's postinstall doesn't open the dashboard again (review Nov 18)
        mark = os.path.join(self.state, sysupdate.MAC_UPDATING)
        self.assertEqual(self.switch()["outcome"], "updated")
        self.assertEqual(self.marked, [True])
        self.assertFalse(os.path.exists(mark))

    def test_the_update_mark_goes_when_installer_itself_fails(self):
        mark = os.path.join(self.state, sysupdate.MAC_UPDATING)
        res = self.switch(rc="raise")
        self.assertEqual((res["outcome"], self.marked), ("rolled_back", [True]))
        self.assertFalse(os.path.exists(mark))

    def test_a_version_that_doesnt_answer_is_undone(self):
        res = self.switch(answers=(False, True))
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertTrue(res["back_ok"])
        self.assertEqual(self.program(), "old")
        self.assertEqual(sysupdate.mac_installed(self.app), "0.6.4")
        self.assertEqual(self.restarts, ["0.6.5", "0.6.4"])
        self.assertEqual(self.reinstalls, ["0.6.4"])  # the old app's own plist and settings
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.app))), ["app"])
        self.assertIn("didn't start properly", updater.message(res))

    def test_an_error_after_installing_goes_back_too(self):
        def boom():
            raise OSError("settings swapped for a FIFO")
        res = self.switch(check=boom)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertFalse(res["back_ok"])
        self.assertIn("check after installing failed", res["reason"])
        self.assertEqual(sysupdate.mac_installed(self.app), "0.6.4")
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.app))), ["app"])

    def test_installer_failure_puts_the_old_app_back(self):
        res = self.switch(rc=1)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertIn("installer stopped", res["reason"])
        self.assertEqual(self.program(), "old")
        self.assertEqual(self.restarts, ["0.6.4"])    # never started the half-installed one

    def test_installed_other_version_is_undone(self):
        res = self.switch(installs="0.6.6")
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual(sysupdate.mac_installed(self.app), "0.6.4")

    def test_a_squatted_port_after_the_check_counts_as_not_answering(self):
        calls = iter([None, "port 8780 is held by uid 501", None])
        res = self.switch(owner=lambda: next(calls, None))
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertIn("something answered", res["reason"])

    def test_ports_not_the_services_refuses_before_anything(self):
        with self.assertRaises(UpdateError):
            self.switch(owner=lambda: "port 8790 is held by uid 501")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.backups, [])

    def test_no_downgrade_at_the_switch_either(self):
        put_app(self.app, "0.6.5")
        with self.assertRaises(UpdateError):
            self.switch()
        self.assertEqual(self.ran, [])

    def test_failed_backup_changes_nothing(self):
        def boom():
            raise UpdateError("the copy of the database failed")
        res = self.switch(backup=boom)
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.ran, [])


class RunMac(_Base):
    def test_outcome_written_when_refused_early(self):
        async def refuse(ver):
            raise UpdateError("version 0.6.5 isn't in the signed release list; nothing changed")
        res = sysupdate.run_mac("0.6.5", state=self.state, prepare_fn=refuse)
        self.assertEqual(res["outcome"], "not_started")
        with open(os.path.join(self.state, updater.RESULT)) as f:
            self.assertIn("isn't in the signed", json.load(f)["reason"])

    def test_state_folder_follows_the_platform(self):
        from unittest import mock
        with mock.patch("sys.platform", "darwin"):
            self.assertEqual(sysupdate.state_dir(), sysupdate.MAC_STATE)
        with mock.patch("sys.platform", "linux"):
            self.assertEqual(sysupdate.state_dir(), sysupdate.STATE)

    def test_paths_agree_with_the_pkg(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"))
        import make_macos_pkg
        from gw import setup
        self.assertEqual(sysupdate.MAC_APP, make_macos_pkg.APP)
        self.assertEqual(setup.MAC_PROGRAM, sysupdate.MAC_APP + "/gorilla-warden")


if __name__ == "__main__":
    unittest.main()
