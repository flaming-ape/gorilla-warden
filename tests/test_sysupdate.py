# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Update now on a Linux system install, the root step (gw/sysupdate.py): only a version number comes from outside;
root fetches and checks the signed list itself, never goes back to an older version, and unpacks only an archive
whose SHA-256 the signed list names."""
import asyncio
import hashlib
import json
import os
import sqlite3
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

from gw import sysupdate, updatecheck
from gw.updater import UpdateError
from tests.test_updatecheck import KEYS, NOW, payload, sign
from tests.test_updater import BAD_APP, archive, read

NAME = "linux-x86_64"


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class LibFixture(unittest.TestCase):
    def setUp(self):
        self.lib = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.lib, True)
        for v in ("0.6.3", "0.6.4"):
            d = os.path.join(self.lib, "versions", v)
            os.makedirs(d)
            with open(os.path.join(d, "gorilla-warden"), "wb") as f:
                f.write(b"#!/bin/sh\nexit 0\n")
        os.symlink("versions/0.6.4", os.path.join(self.lib, "current"))
        os.symlink("versions/0.6.3", os.path.join(self.lib, "previous"))
        self.src = archive(os.path.join(tempfile.mkdtemp(), "gw.tar.gz"))
        self.sha = hashlib.sha256(read(self.src)).hexdigest()
        self.asked = []

    def listing(self, ver="0.6.5", sha=None, os_name=NAME, **kw):
        return sign(payload(versions=[{"version": ver, "urgency": "normal", "rollout": 100, "notes": "",
                                       "downloads": [{"os": os_name, "url": "https://example.invalid/gw.tar.gz",
                                                      "sha256": sha or self.sha}]}], **kw))

    async def fetch_list(self, url):
        self.asked.append(url)
        return self.raw

    async def download(self, url, path, sha):
        # the real download checks the hash (tests/test_updatecheck); this one copies and checks it the same way
        shutil.copy(self.src, path)
        if hashlib.sha256(read(path)).hexdigest() != sha:
            os.remove(path)
            raise updatecheck.ManifestError("the downloaded update doesn't match the signed list")

    def prepare(self, ver="0.6.5", raw=None, now=NOW + 60):
        self.raw = raw if raw is not None else self.listing()
        return asyncio.run(sysupdate.prepare(ver, self.lib, KEYS, self.fetch_list, self.download, name=NAME,
                                             clock=lambda: now))



@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class PrepareTest(LibFixture):
    def test_a_newer_signed_version_is_unpacked_for_everyone_to_read(self):
        app = self.prepare()
        self.assertEqual(app, os.path.join(self.lib, "versions", "0.6.5", "gorilla-warden"))
        self.assertTrue(os.access(app, os.X_OK))
        self.assertTrue(os.stat(app).st_mode & stat.S_IROTH)
        self.assertEqual(self.asked, [updatecheck.MANIFEST_URL])      # the built-in address, nothing else
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")   # nothing switched
        self.assertEqual([n for n in os.listdir(os.path.join(self.lib, "versions")) if n.startswith(".")], [])

    def test_only_a_plain_newer_version_number_is_taken(self):
        for ver in ("../../etc", "0.6.5;rm", "", None, "0.6.5\n", "v0.6.5"):
            with self.assertRaisesRegex(UpdateError, "not a version number"):
                self.prepare(ver)
        for ver in ("0.6.4", "0.6.3", "0.5.9"):          # never back to an older (maybe vulnerable) release
            with self.assertRaisesRegex(UpdateError, "isn't newer than the installed 0.6.4"):
                self.prepare(ver, raw=self.listing(ver))
        self.assertEqual(self.asked, [])                 # refused before anything was fetched

    def test_the_list_must_be_signed_by_a_built_in_key_and_current(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        raw = self.listing()
        forged = sign(payload(versions=[]), key=Ed25519PrivateKey.generate())
        for bad, why in ((forged, "signature doesn't match"), (b"{}", "expected form"),
                         (raw.replace(b'"key": "test-1"', b'"key": "other"'), "key this version doesn't know")):
            with self.assertRaisesRegex(UpdateError, why):
                self.prepare(raw=bad)
        with self.assertRaisesRegex(UpdateError, "expired"):
            self.prepare(now=NOW + 8 * 86400)
        self.assertFalse(os.path.exists(os.path.join(self.lib, "versions", "0.6.5")))

    def test_the_version_must_be_in_the_list_for_this_computer(self):
        with self.assertRaisesRegex(UpdateError, "isn't in the signed release list"):
            self.prepare("0.6.6")
        with self.assertRaisesRegex(UpdateError, "no download for this computer"):
            self.prepare(raw=self.listing(os_name="linux-aarch64"))

    def test_an_archive_that_doesnt_match_the_list_is_refused_and_removed(self):
        with self.assertRaisesRegex(UpdateError, "doesn't match the signed list; nothing changed"):
            self.prepare(raw=self.listing(sha="b" * 64))
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, "versions"))), ["0.6.3", "0.6.4"])

    def test_an_app_that_doesnt_start_isnt_installed(self):
        self.src = archive(os.path.join(tempfile.mkdtemp(), "bad.tar.gz"), app=BAD_APP)
        self.sha = hashlib.sha256(read(self.src)).hexdigest()
        with self.assertRaisesRegex(UpdateError, "doesn't start on this system"):
            self.prepare()
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, "versions"))), ["0.6.3", "0.6.4"])

    def test_no_network_is_said_plainly(self):
        async def offline(url):
            raise OSError("Network is unreachable")
        with self.assertRaisesRegex(UpdateError, r"couldn't get the list of signed versions; nothing changed\. Check this computer's internet connection, "
                                                 r"then try again later\.\nAdvanced: OSError"):
            asyncio.run(sysupdate.prepare("0.6.5", self.lib, KEYS, offline, self.download, name=NAME,
                                          clock=lambda: NOW))


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class SwitchFixture(LibFixture):
    """versions/0.6.5 prepared, a data folder with a database, root's folder for the switch file."""
    def setUp(self):
        super().setUp()
        self.prepare()                                       # versions/0.6.5 ready
        self.ddir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.ddir, True)
        db = os.path.join(self.ddir, "gorilla-warden.db")
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f"[server]\ndb = {json.dumps(db)}\n")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
        self.state = os.path.join(tempfile.mkdtemp(), "update")
        self.started = []

    def switch(self, healthy=lambda app: True, **kw):
        def install(d, cmd):
            self.started.append(os.path.basename(os.path.dirname(cmd[0])))

        def check(d, w):
            self.checks.append(self.started[-1])
            return (True, "") if healthy(self.started[-1]) else (False, "didn't answer")
        self.checks = []
        return sysupdate.switch("0.6.5", self.lib, self.ddir, self.state, install=install, check=check, wait=0, **kw)



@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class SwitchTest(SwitchFixture):
    """The switch as root: the per-user updater's, but nothing written by root in the service account's folder."""
    # the ports must be the service account's (review of Nov 17: a squatter could fake or fail the deep check)
    def test_ports_held_by_another_program_stop_the_update_before_anything_changes(self):
        with self.assertRaisesRegex(UpdateError, "not updated: port 8790 is held by a program of another account"):
            self.switch(owner=lambda: "port 8790 is held by a program of another account, not by Gorilla Warden's")
        self.assertEqual(self.started, [])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")

    def test_an_answer_from_a_squatter_doesnt_keep_the_new_version(self):
        held = iter([None] + ["port 8780 is held by a program of another account"] * 9)
        res = self.switch(owner=lambda: next(held))
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertIn("something answered, but port 8780 is held", res["reason"])
        self.assertEqual(self.started, ["0.6.5", "0.6.4"])
        self.assertFalse(res["back_ok"])            # said, never taken as the old version being fine
        self.assertIn("port 8780 is held", res["back_reason"])

    def test_the_check_is_asked_again_once_the_ports_are_the_services(self):
        answers = iter([True, False])          # the first answer (a squatter's, maybe), then the service's own
        res = self.switch(healthy=lambda v: v != "0.6.5" or next(answers), owner=lambda: None)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual(self.checks[:2], ["0.6.5", "0.6.5"])

    def test_the_ports_are_checked_again_after_the_second_answer(self):
        held = iter([None, None] + ["port 8790 is held by a program of another account"] * 9)
        res = self.switch(owner=lambda: next(held))
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertIn("port 8790 is held", res["reason"])

    def test_by_default_the_owner_is_the_service_account(self):
        from types import SimpleNamespace
        from unittest import mock
        from gw import service
        seen = []
        with mock.patch.object(service, "ports_are_the_services",
                               side_effect=lambda cfg, uid: seen.append((cfg.port, uid)) or "nothing listens on port 8790"):
            with self.assertRaisesRegex(UpdateError, "nothing listens on port 8790"):
                self.switch(acct=SimpleNamespace(pw_uid=4242))
        self.assertEqual(seen, [(8790, 4242)])
        self.assertEqual(self.started, [])

    def test_switches_with_its_files_in_roots_folder(self):
        res = self.switch()
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(self.started, ["0.6.5"])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.5")
        with open(os.path.join(self.state, "update-result.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["outcome"], "updated")
        self.assertEqual(sorted(os.listdir(self.ddir)), ["backups", "gorilla-warden.db", "gorilla-warden.toml"])
        self.assertTrue(os.path.isfile(os.path.join(self.ddir, "backups", "updates", "before-0.6.5.db")))
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o755)

    def test_a_link_the_service_planted_is_never_written_through(self):
        victim = os.path.join(tempfile.mkdtemp(), "shadow")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("root:$6$x\n")
        for name in ("update-result.json", "update-switch"):
            os.symlink(victim, os.path.join(self.ddir, name))
        self.switch()
        with open(victim, encoding="utf-8") as f:
            self.assertEqual(f.read(), "root:$6$x\n")

    def test_a_version_that_doesnt_answer_goes_back(self):
        res = self.switch(healthy=lambda v: v != "0.6.5")
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual(self.started, ["0.6.5", "0.6.4"])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")
        self.assertFalse(os.path.exists(os.path.join(self.lib, "versions", "0.6.5")))

    def test_roots_folder_must_be_roots_and_not_a_link(self):
        os.symlink(tempfile.mkdtemp(), self.state)
        with self.assertRaisesRegex(UpdateError, "isn't a folder of this administrator's"):
            self.switch()
        self.assertEqual(self.started, [])
        os.remove(self.state)
        os.makedirs(self.state)
        with self.assertRaisesRegex(UpdateError, "isn't a folder of this administrator's"):
            sysupdate.state_folder(self.state, euid=os.geteuid() + 1)

    def test_by_default_the_switch_never_runs_the_full_install(self):
        from unittest import mock
        from gw import service
        with mock.patch.object(service, "point_system_service", side_effect=lambda cmd: self.started.append(cmd)), \
                mock.patch.object(service, "install_system_linux", side_effect=AssertionError("full install")):
            res = sysupdate.switch("0.6.5", self.lib, self.ddir, self.state, check=lambda d, w: (True, ""), wait=0)
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(self.started, [[os.path.join(self.lib, "versions", "0.6.5", "gorilla-warden")]])

    def test_never_a_switch_back_to_an_older_version(self):
        with self.assertRaisesRegex(UpdateError, "isn't newer than the installed 0.6.4"):
            sysupdate.switch("0.6.3", self.lib, self.ddir, self.state, install=lambda d, c: self.started.append(c),
                             check=lambda d, w: (True, ""), wait=0)
        self.assertEqual(self.started, [])

    @unittest.skipIf(os.name != "nt" and os.geteuid() == 0, "as root the drop would work")
    def test_a_copy_that_cant_drop_to_the_account_stops_the_switch(self):
        import pwd
        acct = pwd.getpwuid(os.getuid())        # not root: setgroups is refused, so the child fails
        with self.assertRaisesRegex(UpdateError, "as the service account"):
            sysupdate.as_account(acct, lambda: None)
        res = sysupdate.switch("0.6.5", self.lib, self.ddir, self.state, install=lambda d, c: self.started.append(c),
                               check=lambda d, w: (True, ""), wait=0, acct=acct,
                               owner=lambda: None)     # the ports check is tested above; not this machine's 8790
        self.assertEqual(res["outcome"], "not_started")
        self.assertIn("couldn't copy the database first", res["reason"])
        self.assertEqual(self.started, [])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class ReviewFixesTest(unittest.TestCase):
    """The second review of Update now (Nov 17)."""
    def test_folders_are_handed_over_on_a_handle_never_through_a_link(self):
        import pwd
        from gw import service
        acct = pwd.getpwuid(os.getuid())
        d = tempfile.mkdtemp()
        os.chmod(d, 0o755)
        service._own_folder(d, acct)                          # the real fchmod/fchown (to oneself: allowed)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
        victim = tempfile.mkdtemp()
        os.chmod(victim, 0o755)
        link = os.path.join(tempfile.mkdtemp(), "data")
        os.symlink(victim, link)                              # swapped in after the islink check
        with self.assertRaises(OSError):
            service._own_folder(link, acct)
        self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o755)

    def test_the_switch_changes_only_roots_files(self):
        from gw import service
        root = tempfile.mkdtemp()
        calls = []
        runner = type("R", (), {"run": lambda self, args, **k: calls.append(args)})()
        service.point_system_service(["/opt/gorilla-warden/versions/0.6.5/gorilla-warden"], runner=runner, root=root)
        with open(root + service.SYS_UNIT, encoding="utf-8") as f:
            self.assertIn("/opt/gorilla-warden/versions/0.6.5/gorilla-warden", f.read())
        self.assertTrue(os.path.isfile(root + service.SYS_TRAY))
        self.assertFalse(os.path.exists(root + service.SYS_STATE))    # nothing of the account's made or touched
        self.assertEqual(calls, [["systemctl", "daemon-reload"], ["systemctl", "restart", "gorilla-warden.service"]])

    def test_root_reads_the_services_settings_without_hanging_on_a_fifo(self):
        from unittest import mock
        from gw import service
        d = tempfile.mkdtemp()
        os.mkfifo(os.path.join(d, "gorilla-warden.toml"))
        with mock.patch.object(service.os, "geteuid", return_value=0), self.assertRaises(OSError):
            service._settings_for_check(d)

    def test_a_stopped_child_doesnt_hold_root_forever(self):
        import pwd
        import time
        from unittest import mock
        acct = pwd.getpwuid(os.getuid())
        with mock.patch.multiple(sysupdate.os, setgroups=lambda g: None, setgid=lambda g: None,
                                 setuid=lambda u: None, getuid=lambda: 1, geteuid=lambda: 1):
            t = time.monotonic()
            with self.assertRaisesRegex(UpdateError, "didn't finish in time"):
                sysupdate.as_account(acct, time.sleep, 30, timeout=0.3)
        self.assertLess(time.monotonic() - t, 5)


class FetchListTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_list_is_fetched_as_the_daily_check_fetches_it(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        seen = []

        async def h(request):
            seen.append(dict(request.headers))
            return web.Response(body=sign(payload()))
        app = web.Application()
        app.router.add_get("/manifest.json", h)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        raw = await updatecheck.fetch_list(f"http://127.0.0.1:{srv.port}/manifest.json")
        self.assertEqual(updatecheck.verify(raw, KEYS)["issued"], NOW)
        self.assertEqual(seen[0]["User-Agent"], updatecheck.USER_AGENT)
        self.assertNotIn("Cookie", seen[0])
        with self.assertRaises(updatecheck.ManifestError):      # https only, as the daily check
            await updatecheck.fetch_list("http://example.invalid/manifest.json")


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.name == "nt", "the root step (os.geteuid); on Windows main() refuses before it")
class RootCommandTest(unittest.TestCase):
    """`gorilla-warden update system --to <ver>` (run as root by the admin prompt) and the dashboard taking in its
    outcome from root's folder."""
    def setUp(self):
        from gw.registry import Registry
        from gw.vault import Vault
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.state = os.path.join(d, "update")
        self.reg = Registry(os.path.join(d, "r.db"), Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)

    def run_root(self, prepare_err=None, outcome="updated"):
        async def prepare(ver, lib):
            if prepare_err:
                raise UpdateError(prepare_err)

        def switch(ver, lib, state):
            from gw import updater
            res = {"to": ver, "from": "0.6.4", "outcome": outcome, "started": 1000.0}
            updater.write_result(state, res)
            return res
        old = os.umask(0o077)               # whatever umask the prompt left: the result must still be readable
        try:
            return sysupdate.run("0.6.5", "/nonexistent", self.state, prepare_fn=prepare, switch_fn=switch,
                                 clock=iter([5.0, 6.0]).__next__)
        finally:
            os.umask(old)

    @unittest.skipIf(sys.platform == "win32", "root's step: Linux")
    def test_a_refused_download_is_still_reported_to_the_dashboard(self):
        res = self.run_root(prepare_err="the signed release list has expired; nothing changed")
        self.assertEqual(res["outcome"], "not_started")
        path = os.path.join(self.state, "update-result.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o044, 0o044, "the service account must read it")
        taken = sysupdate.take_result(self.reg, self.state)
        self.assertEqual(taken["reason"], "the signed release list has expired; nothing changed")
        from gw import updater
        self.assertIn("expired", updater.install_error(self.reg, "0.6.5"))

    def test_any_failure_before_the_switch_is_reported(self):
        def switch(ver, lib, state):
            raise OSError("settings unreadable")
        res = sysupdate.run("0.6.5", "/nonexistent", self.state, prepare_fn=self.ok_prepare, switch_fn=switch,
                            clock=iter([5.0, 6.0]).__next__)
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(sysupdate.take_result(self.reg, self.state)["reason"],
                         "couldn't start the update; nothing changed. Try again later.\nAdvanced: OSError")

    def test_never_a_second_switch_over_one_the_guard_still_has_to_finish(self):
        from gw import updater
        os.makedirs(self.state)
        updater.write_mark(self.state, "/opt/gorilla-warden/versions/0.6.4/gorilla-warden",
                           {"to": "0.6.5", "from": "0.6.4", "tolerate": ["x"], "resumes": 2})
        before = open(os.path.join(self.state, updater.MARK)).read()
        self.assertEqual(sysupdate.unfinished(self.state), ("0.6.5", False), "no pid: cut off, not running")
        called = []

        async def prepare(ver, lib):
            called.append("prepare")

        def switch(ver, lib, state, **kw):
            called.append("switch")
        res = sysupdate.run("0.6.5", "/nonexistent", self.state, prepare_fn=prepare, switch_fn=switch,
                            clock=iter([5.0, 6.0]).__next__)
        self.assertEqual((res["outcome"], called), ("not_started", []))
        self.assertIn("isn't finished yet", res["reason"])
        self.assertIn("sudo systemctl restart gorilla-warden.service", res["reason"], "a way forward: the guard runs then")
        self.assertNotIn("resumed", res)
        self.assertEqual(open(os.path.join(self.state, updater.MARK)).read(), before, "the guard's file kept as it was")
        # the guard's own resume is not refused
        res = sysupdate.run("0.6.5", "/nonexistent", self.state, switch_fn=lambda v, l, state, resume: {"outcome": "ok"},
                            resume=True)
        self.assertEqual(res, {"outcome": "ok"})
        updater.write_mark(self.state, "/opt/gorilla-warden/versions/0.6.4/gorilla-warden",
                           {"to": "0.6.5", "pid": os.getpid(), "boot": updater.boot_id()})
        self.assertEqual(sysupdate.unfinished(self.state), ("0.6.5", True))
        self.assertIn("being switched over right now", sysupdate.busy_reason(("0.6.5", True)))
        updater.write_mark(self.state, "/opt/gorilla-warden/versions/0.6.4/gorilla-warden",
                           {"to": "0.6.5", "pid": os.getpid(), "boot": "another boot"})
        self.assertEqual(sysupdate.unfinished(self.state), ("0.6.5", False), "a pid of an earlier boot")
        updater.clear_mark(self.state)
        self.assertIsNone(sysupdate.unfinished(self.state))

    @staticmethod
    async def ok_prepare(ver, lib):
        return None

    def test_the_outcome_is_taken_in_once_and_the_file_stays(self):
        self.run_root()
        self.assertEqual(sysupdate.take_result(self.reg, self.state)["outcome"], "updated")
        self.assertIsNone(sysupdate.take_result(self.reg, self.state))
        self.assertTrue(os.path.exists(os.path.join(self.state, "update-result.json")), "root's file: never removed")

    def test_a_version_that_went_back_is_never_offered_again(self):
        from gw import updater
        self.run_root(outcome="rolled_back")
        sysupdate.take_result(self.reg, self.state)
        self.assertEqual(updater.failed(self.reg), ["0.6.5"])

    def test_no_result_or_garbage_is_nothing(self):
        self.assertIsNone(sysupdate.take_result(self.reg, self.state))
        os.makedirs(self.state)
        with open(os.path.join(self.state, "update-result.json"), "w") as f:
            f.write("{not json")
        self.assertIsNone(sysupdate.take_result(self.reg, self.state))

    def test_the_command_takes_only_a_version_number_and_needs_root(self):
        from gw import updater
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            updater.main(["system", "--to", "../../etc"])
        if os.name != "nt" and os.geteuid() != 0:
            with mock.patch.object(sysupdate, "run", side_effect=AssertionError("ran")), mock.patch("sys.stderr"):
                self.assertEqual(updater.main(["system", "--to", "0.6.5"]), 1)


class DashboardTakesRootsResultTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_system_install_dashboard_reads_roots_folder(self):
        from aiohttp import web
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        from gw.registry import Registry
        from gw.vault import Vault
        from tests.waits import async_until
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        u = ui_mod.UI(cfg, reg, EventHub())
        self.addCleanup(u.db.close)
        u.UPDATE_POLL_S = 0.02
        state = os.path.join(d, "update")
        os.makedirs(state)
        from gw import updater
        updater.write_result(state, {"to": "0.6.5", "from": "0.6.4", "outcome": "updated", "started": 7.0})
        app = web.Application()
        with mock.patch.object(sysupdate, "STATE", state), \
                mock.patch.object(sysupdate.take_result, "__defaults__", (state,)), \
                mock.patch.object(u, "_system_report_mode", return_value=True), \
                mock.patch.object(u, "_installs", return_value=False), \
                mock.patch.object(updatecheck, "available", return_value=False), \
                mock.patch.object(ui_mod.warden, "info", return_value={"warden_id": "w"}):
            await u.update_check(app)
            self.addCleanup(app["update_check"].cancel)
            self.assertTrue(await async_until(lambda: reg.get_setting("updates_last")))
            app["update_check"].cancel()
        self.assertEqual(json.loads(reg.get_setting("updates_last"))["to"], "0.6.5")


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class PowerCutTest(SwitchFixture):
    """Update now cut off half-way (a power loss): the system unit's guard, run as root before every start, finishes
    or undoes it from root's switch file, as the per-user service's guard does (gw/updater.py resume)."""
    def cut(self, current="0.6.5", pid=None, boot="another boot"):
        from gw import updater
        old_app = os.path.join(self.lib, "versions", "0.6.4", "gorilla-warden")
        os.chmod(old_app, 0o755)
        sysupdate.state_folder(self.state)
        updater.write_mark(self.state, old_app, {"to": "0.6.5", "from": "0.6.4", "prev": "0.6.3", "pid": pid,
                                                 "boot": boot, "started": 1.0, "resumes": 0})
        os.remove(os.path.join(self.lib, "current"))
        os.symlink(f"versions/{current}", os.path.join(self.lib, "current"))
        return old_app

    def guard(self, **kw):
        self.ran = []

        def run(cmd, **_):
            self.ran.append(cmd)
            from types import SimpleNamespace
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return sysupdate.guard(self.state, self.lib, run=run, clock=lambda: 1000.0, alive=lambda pid: True, **kw)

    def test_the_guard_starts_the_resume_as_root_in_a_system_unit(self):
        old_app = self.cut()
        self.assertEqual(self.guard(), "started")
        cmd = self.ran[0]
        self.assertEqual(cmd[0], "systemd-run")
        self.assertNotIn("--user", cmd)
        self.assertEqual(cmd[cmd.index("--"):], ["--", old_app, "update", "system", "--resume", "--to", "0.6.5"])

    def test_the_guard_leaves_a_running_switch_alone(self):
        from gw import updater
        self.cut(pid=os.getpid(), boot=updater.boot_id())
        self.assertEqual(self.guard(), "running")
        self.assertEqual(self.ran, [])

    def test_nothing_to_finish_is_nothing(self):
        self.assertEqual(self.guard(), "none")
        self.assertEqual(self.ran, [])

    def test_only_a_versions_program_under_roots_folder_is_ever_started(self):
        from gw import updater
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, True)
        evil = os.path.join(other, "gorilla-warden")
        with open(evil, "wb") as f:
            f.write(b"#!/bin/sh\nexit 0\n")
        os.chmod(evil, 0o755)
        os.symlink(other, os.path.join(self.lib, "versions", "9.9.9"))
        for folder in (("0.6.4", "sub"), ("base",)):        # real programs, but not a version's own
            d = os.path.join(self.lib, "versions", *folder)
            os.makedirs(d, exist_ok=True)
            shutil.copy(evil, os.path.join(d, "gorilla-warden"))
        for app in (evil, os.path.join(self.lib, "versions", "0.6.4", "..", "..", "x", "gorilla-warden"),
                    os.path.join(self.lib, "versions", "9.9.9", "gorilla-warden"),      # a link out of versions/
                    os.path.join(self.lib, "versions", "0.6.4", "other-program"),
                    os.path.join(self.lib, "versions", "0.6.4", "sub", "gorilla-warden"),
                    os.path.join(self.lib, "versions", "base", "gorilla-warden")):
            sysupdate.state_folder(self.state)
            updater.write_mark(self.state, app, {"to": "0.6.5", "from": "0.6.4"})
            self.assertEqual(self.guard(), "refused", app)
            self.assertEqual(self.ran, [])
            self.assertIsNone(updater.read_mark(self.state))
        updater.write_mark(self.state, os.path.join(self.lib, "versions", "0.6.4", "gorilla-warden"),
                           {"to": "../../x", "from": "0.6.4"})
        self.assertEqual(self.guard(), "refused")

    def test_a_folder_that_isnt_roots_is_never_read(self):
        self.cut()
        self.assertEqual(self.guard(euid=os.geteuid() + 1), "none")
        self.assertEqual(self.ran, [])

    def test_a_switch_cut_after_the_links_moved_is_done_again_without_a_second_copy(self):
        self.cut()
        res = self.switch(resume=True)
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(self.started, ["0.6.5"])
        self.assertFalse(os.path.exists(os.path.join(self.ddir, "backups")))     # made before the cut
        from gw import updater
        self.assertIsNone(updater.read_mark(self.state))
        with open(os.path.join(self.state, "update-result.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["outcome"], "updated")

    def test_a_resumed_switch_that_doesnt_answer_goes_back(self):
        self.cut()
        res = self.switch(resume=True, healthy=lambda v: v != "0.6.5")
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")

    def test_on_resume_the_ports_are_still_checked_after_each_answer(self):
        self.cut()
        res = self.switch(resume=True, owner=lambda: "port 8790 is held by a program of another account")
        self.assertEqual(res["outcome"], "rolled_back")         # not refused first: the new one may never hold them
        self.assertIn("something answered, but port 8790 is held", res["reason"])

    def default_check_switch(self, resume, deep_now):
        """switch with the real check (service.check): what it was told to tolerate."""
        from gw import service
        told = []

        def check(d, w, deep=False, tolerate=None):
            told.append(set(tolerate or ()))
            return True, ""
        with mock.patch.object(service, "deep_failures", return_value=deep_now), \
                mock.patch.object(service, "check", side_effect=check):
            res = sysupdate.switch("0.6.5", self.lib, self.ddir, self.state, install=lambda d, cmd: None, wait=0,
                                   owner=lambda: None, resume=resume)
        return res, told

    def test_the_failures_to_tolerate_are_taken_once_and_kept_for_a_resume(self):
        from gw import updater
        seen = []
        real = updater.write_mark
        with mock.patch.object(updater, "write_mark", side_effect=lambda d, a, i: seen.append(i) or real(d, a, i)):
            res, told = self.default_check_switch(False, {"key:main"})
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(seen[0]["tolerate"], ["key:main"])
        self.assertEqual(told[0], {"key:main"})

    def test_a_resume_never_asks_what_to_tolerate_of_whatever_answers_now(self):
        # the unchecked new version (or a squatter at boot) would have its own failures forgiven (review Nov 18)
        from gw import updater
        self.cut()
        m = updater.read_mark(self.state)
        updater.write_mark(self.state, m[0], dict(m[1], tolerate=["key:main"]))
        res, told = self.default_check_switch(True, {"key:main", "everything", "else"})
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(told[0], {"key:main"})

    def test_a_resume_without_a_kept_list_tolerates_nothing(self):
        self.cut()
        res, told = self.default_check_switch(True, {"everything"})
        self.assertEqual(told[0], set())

    def test_cut_while_going_back_finishes_going_back(self):
        self.cut(current="0.6.4")
        shutil.rmtree(os.path.join(self.lib, "versions", "0.6.5"))
        res = self.switch(resume=True)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual(self.started, ["0.6.4"])

    def test_resume_without_roots_switch_file_does_nothing(self):
        res = self.switch(resume=True)
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.started, [])
        self.assertEqual(os.readlink(os.path.join(self.lib, "current")), "versions/0.6.4")

    def test_the_root_command_resumes_without_preparing_again(self):
        seen = []
        res = sysupdate.run("0.6.5", self.lib, self.state, prepare_fn=lambda *a: seen.append("prepare"),
                            switch_fn=lambda ver, lib, state, resume=False: {"outcome": "updated", "resume": resume},
                            resume=True)
        self.assertEqual(seen, [])
        self.assertTrue(res["resume"])

    def test_a_resume_that_fails_before_the_switch_never_says_nothing_changed(self):
        # cut off before: the links may already be on the new version (review Nov 18)
        def switch(ver, lib, state, resume=False):
            raise OSError("settings unreadable")
        res = sysupdate.run("0.6.5", self.lib, self.state, switch_fn=switch, clock=iter([5.0, 6.0]).__next__,
                            resume=True)
        from gw import updater
        self.assertEqual((res["outcome"], res["reason"], res["resumed"]), ("not_started", "something went wrong\nAdvanced: OSError", True))
        with open(os.path.join(self.state, updater.RESULT), encoding="utf-8") as f:
            self.assertEqual(json.load(f), res)
        self.assertNotIn("nothing changed", updater.message(res))
        self.assertIn("may be running either version", updater.message(res))

    def test_the_guard_gives_up_after_too_many_tries_and_says_so_in_roots_folder(self):
        from gw import updater
        self.cut()
        info = updater.read_mark(self.state)
        updater.write_mark(self.state, info[0], dict(info[1], resumes=updater.MAX_RESUMES))
        self.assertEqual(self.guard(), "gave_up")
        self.assertEqual(self.ran, [])
        self.assertIsNone(updater.read_mark(self.state))
        with open(os.path.join(self.state, updater.RESULT), encoding="utf-8") as f:
            res = json.load(f)
        self.assertEqual((res["outcome"], res["to"], res["from"], res["started"]), ("gave_up", "0.6.5", "0.6.4", 1000.0))

    def test_a_systemd_run_that_always_fails_ends_in_a_give_up_too(self):
        # it never counted a try, so the switch file stayed and Update now refused for ever (review Nov 18)
        from types import SimpleNamespace
        from gw import updater
        self.cut()
        ran = []

        def fail(cmd, **_):
            ran.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="Failed to start transient service unit\n")
        for i in range(updater.MAX_LAUNCH_FAILS):
            self.assertTrue(sysupdate.guard(self.state, self.lib, run=fail, clock=lambda: 1000.0 + i,
                                            alive=lambda pid: True).startswith("failed"))
        self.assertIsNotNone(updater.read_mark(self.state))
        self.assertEqual(sysupdate.guard(self.state, self.lib, run=fail, clock=lambda: 2000.0,
                                         alive=lambda pid: True), "gave_up")
        self.assertEqual(len(ran), updater.MAX_LAUNCH_FAILS)
        self.assertIsNone(updater.read_mark(self.state), "Update now is no longer refused")
        with open(os.path.join(self.state, updater.RESULT), encoding="utf-8") as f:
            res = json.load(f)
        self.assertEqual((res["outcome"], res["launch_fails"], res["reason"]),
                         ("gave_up", updater.MAX_LAUNCH_FAILS, "Failed to start transient service unit"))

    def test_the_guard_command_never_fails_and_needs_root(self):
        with mock.patch.object(sysupdate, "guard", return_value="none") as g, \
                mock.patch("os.geteuid", return_value=1000):
            self.assertEqual(sysupdate.main(["--guard"]), 0)
        g.assert_not_called()
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(sysupdate, "guard", side_effect=RuntimeError("boom")), \
                mock.patch("os.geteuid", return_value=0), contextlib.redirect_stdout(out):
            self.assertEqual(sysupdate.main(["--guard"]), 0)
        self.assertEqual(out.getvalue(), "update guard: RuntimeError\n")


@unittest.skipUnless(sys.platform.startswith("linux"), "the Linux system install")
class SystemUnitGuardTest(unittest.TestCase):
    """The unit's own shell line: run as root before every start, it must only ever run a version's program under
    /opt/gorilla-warden/versions named in root's switch file, and never fail the start."""
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.lib = os.path.join(self.root, "lib")
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.state)
        self.out = os.path.join(self.root, "ran")
        self.app = self.program(os.path.join(self.lib, "versions", "0.6.4"))

    def program(self, folder):
        os.makedirs(folder, exist_ok=True)
        app = os.path.join(folder, "gorilla-warden")
        with open(app, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {self.out}\nexit 3\n')
        os.chmod(app, 0o755)
        return app

    def guard(self, line=None):
        from gw import service
        if line is not None:
            with open(os.path.join(self.state, "update-switch"), "w", encoding="utf-8") as f:
                f.write(line + "\n{}\n")
        r = __import__("subprocess").run(["/bin/sh", "-c", service.SYS_GUARD.replace("$$", "$"), self.state,
                                          self.lib], capture_output=True, text=True, timeout=10)
        try:
            with open(self.out, encoding="utf-8") as f:
                ran = f.read().splitlines()
            os.remove(self.out)
        except FileNotFoundError:
            ran = []
        return r.returncode, ran

    def test_the_unit_runs_the_guard_as_root_and_never_fails_the_start(self):
        from gw import service
        unit = service.systemd_system_unit(["/opt/gorilla-warden/versions/0.6.5/gorilla-warden"])
        self.assertIn(f"\nExecStartPre=-+/bin/sh -c '{service.SYS_GUARD}' /var/lib/gorilla-warden-update "
                      "/opt/gorilla-warden\n", unit)
        self.assertLess(unit.index("ExecStartPre="), unit.index("ExecStart="))
        self.assertEqual((service.SYS_LIB, service.SYS_UPDATE_STATE), (sysupdate.SYS_LIB, sysupdate.STATE))

    def test_no_switch_file_runs_nothing(self):
        self.assertEqual(self.guard(), (0, []))

    def test_the_switch_files_program_is_asked_to_guard(self):
        self.assertEqual(self.guard(self.app), (3, ["update system --guard"]))     # "-" in the unit: never fails

    def test_nothing_outside_the_versions_folder_is_run(self):
        outside = self.program(os.path.join(self.root, "elsewhere"))
        for line in (outside, os.path.join(self.lib, "versions", "0.6.4", "..", "..", "..", "elsewhere",
                                           "gorilla-warden"),
                     os.path.join(self.lib, "versions", "0.6.4", "gorilla-warden-x"), "", "gorilla-warden"):
            self.assertEqual(self.guard(line), (0, []), line)

    def test_only_a_versions_own_program_with_no_link_is_run(self):
        nested = self.program(os.path.join(self.lib, "versions", "0.6.4", "sub"))
        self.assertEqual(self.guard(nested), (0, []))
        os.symlink(os.path.join(self.lib, "versions", "0.6.4"), os.path.join(self.lib, "versions", "9.9.9"))
        self.assertEqual(self.guard(os.path.join(self.lib, "versions", "9.9.9", "gorilla-warden")), (0, []))
        os.symlink(self.app, os.path.join(self.lib, "versions", "0.6.4", "linked"))
        os.makedirs(os.path.join(self.lib, "versions", "0.6.6"))
        os.symlink(self.app, os.path.join(self.lib, "versions", "0.6.6", "gorilla-warden"))
        self.assertEqual(self.guard(os.path.join(self.lib, "versions", "0.6.6", "gorilla-warden")), (0, []))
