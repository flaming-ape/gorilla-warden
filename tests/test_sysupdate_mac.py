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


class PrepareMac(_Base):
    def listing(self, ver="0.6.5", os_name="macos", expires=None, sha=None):
        return {"expires": expires or 4e9, "versions": [{"version": ver, "downloads": [
            {"os": os_name, "url": "https://example.invalid/x.pkg", "sha256": sha or "ab" * 32}]}]}

    def prepare(self, ver="0.6.5", listing=None, machine="arm64", download=None):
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
        pkg = asyncio.run(sysupdate.prepare_mac(ver, self.app, self.state, fetch_list=fetch, download=download or dl,
                                                machine=lambda: machine, euid=self.euid))
        return pkg, got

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
