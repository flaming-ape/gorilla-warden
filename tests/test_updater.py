# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Installing updates with automatic rollback (gw/updater.py): side-by-side versions, switch, health check, back."""
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from gw import service, updatecheck, updater
from gw.registry import Registry
from gw.vault import Vault
from tests.test_updatecheck import KEYS, NOW, payload, sign
from tests.waits import async_until

OK_APP = b"#!/bin/sh\nexit 0\n"
BAD_APP = b"#!/bin/sh\necho 'GLIBC_2.99 not found' >&2\nexit 1\n"


def archive(path: str, app: bytes = OK_APP, extra: dict | None = None, name="gorilla-warden/gorilla-warden"):
    with tarfile.open(path, "w:gz") as t:
        for n, data, mode in [(name, app, 0o755)] + [(k, v, 0o644) for k, v in (extra or {}).items()]:
            ti = tarfile.TarInfo(n)
            ti.size, ti.mode = len(data), mode
            t.addfile(ti, io.BytesIO(data))
    return path


def read(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


@unittest.skipUnless(sys.platform.startswith("linux"), "the updater is for the Linux one-line install (gw/updater.py; Windows has gw/updater_win.py, macOS and .deb come later)")
class Fixture(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.lib = os.path.join(self.home, ".local", "lib", "gorilla-warden")
        self.ddir = os.path.join(self.home, ".local", "share", "gorilla-warden")
        os.makedirs(self.ddir)
        for v in ("0.4.0", "0.5.0"):
            self.version(v)
        os.symlink("versions/0.5.0", os.path.join(self.lib, "current"))
        os.symlink("versions/0.4.0", os.path.join(self.lib, "previous"))
        self.exe = os.path.join(self.lib, "versions", "0.5.0", "gorilla-warden")
        db = os.path.join(self.ddir, "gorilla-warden.db")
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w") as f:
            f.write(f'[server]\ndb = "{db}"\n')
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE t (x)")
        c.execute("INSERT INTO t VALUES (42)")
        c.commit()
        c.close()
        unit = service.paths("linux", self.home)["unit"]
        os.makedirs(os.path.dirname(unit))
        with open(unit, "w") as f:
            f.write(service.systemd_unit([self.exe], self.ddir))

    def version(self, v: str, app: bytes = OK_APP) -> str:
        d = os.path.join(self.lib, "versions", v)
        os.makedirs(d)
        p = os.path.join(d, "gorilla-warden")
        with open(p, "wb") as f:
            f.write(app)
        os.chmod(p, 0o755)
        return p

    def link(self, name):
        p = os.path.join(self.lib, name)
        return os.readlink(p) if os.path.islink(p) else None

    def versions(self):
        return sorted(os.listdir(os.path.join(self.lib, "versions")))


class LayoutTest(Fixture):
    def test_detects_the_one_line_layout_and_the_service(self):
        self.assertEqual(updater.layout(self.exe), (os.path.realpath(self.lib), "0.5.0"))   # real: tests/__init__.py
        self.assertTrue(updater.runs_as_service(self.exe, self.home))
        self.assertEqual(updater.service_data_dir(self.home), self.ddir)
        old = os.path.join(self.lib, "versions", "0.4.0", "gorilla-warden")
        self.assertIsNone(updater.layout(old), "not what current points at")
        self.assertFalse(updater.runs_as_service(old, self.home))
        self.assertIsNone(updater.layout("/opt/gorilla-warden/gorilla-warden"))   # the .deb
        self.assertIsNone(updater.layout(), "a source checkout never installs updates")


class UnpackTest(Fixture):
    def test_good_archive(self):
        a = archive(os.path.join(self.home, "a.tar.gz"))
        app = updater.unpack(self.lib, "0.6.0", a)
        self.assertEqual(app, os.path.join(self.lib, "versions", "0.6.0", "gorilla-warden"))
        self.assertEqual(self.link("current"), "versions/0.5.0", "nothing switched yet")
        self.assertEqual(self.versions(), ["0.4.0", "0.5.0", "0.6.0"])
        self.assertFalse(os.path.exists(os.path.join(self.lib, ".lock")))

    def test_refused(self):
        cases = {"no app": archive(os.path.join(self.home, "b.tar.gz"), name="other/thing"),
                 "doesn't start": archive(os.path.join(self.home, "c.tar.gz"), BAD_APP),
                 "escapes the folder": archive(os.path.join(self.home, "d.tar.gz"),
                                               extra={"../../../evil": b"x"}),
                 "not an archive": os.path.join(self.home, "e.tar.gz")}
        write(cases["not an archive"], b"<html>")
        for name, a in cases.items():
            with self.subTest(name), self.assertRaises(updater.UpdateError):
                updater.unpack(self.lib, "0.6.0", a)
            self.assertEqual(self.versions(), ["0.4.0", "0.5.0"], name)
        self.assertFalse(os.path.exists(os.path.join(self.lib, "evil")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "evil")))

    def test_never_over_the_running_version(self):
        with self.assertRaises(updater.UpdateError):
            updater.unpack(self.lib, "0.5.0", archive(os.path.join(self.home, "a.tar.gz")))

    def test_waits_for_another_install(self):
        os.mkdir(os.path.join(self.lib, ".lock"))
        write(os.path.join(self.lib, ".lock", "pid"), str(os.getppid()))
        with self.assertRaises(updater.Busy):
            updater.unpack(self.lib, "0.6.0", archive(os.path.join(self.home, "a.tar.gz")))
        self.assertTrue(os.path.isdir(os.path.join(self.lib, ".lock")), "the other run's lock is left alone")

    def test_a_lock_being_taken_is_respected(self):
        lock = os.path.join(self.lib, ".lock")
        os.mkdir(lock)               # install-linux.sh: mkdir, then the pid a moment later
        with self.assertRaises(updater.Busy):
            updater.unpack(self.lib, "0.6.0", archive(os.path.join(self.home, "a.tar.gz")))
        os.utime(lock, (1, 1))       # long gone without a pid: taken over
        updater.unpack(self.lib, "0.6.0", archive(os.path.join(self.home, "a.tar.gz")))

    def test_a_lock_from_before_a_restart_is_taken_whoever_has_its_pid_now(self):
        os.mkdir(os.path.join(self.lib, ".lock"))
        write(os.path.join(self.lib, ".lock", "pid"), f"{os.getpid()}\n")       # alive: someone else's now
        write(os.path.join(self.lib, ".lock", "boot"), "an-earlier-boot\n")
        with updater.Lock(self.lib):
            self.assertEqual(read(os.path.join(self.lib, ".lock", "boot")).decode().strip(), updater.boot_id())
        os.mkdir(os.path.join(self.lib, ".lock"))
        write(os.path.join(self.lib, ".lock", "pid"), f"{os.getpid()}\n")
        write(os.path.join(self.lib, ".lock", "boot"), updater.boot_id() + "\n")
        with self.assertRaises(updater.Busy):
            updater.Lock(self.lib).__enter__()

    def test_a_lock_folder_from_before_the_restart_without_its_files(self):
        """A power cut moments after the lock was taken: the folder is there, its files never reached the disk."""
        d = os.path.join(self.lib, ".lock")
        os.mkdir(d)
        os.utime(d, (updater.booted_at() - 60,) * 2)
        with updater.Lock(self.lib):
            pass
        os.mkdir(d)     # the same, made in this boot: still being taken
        with self.assertRaises(updater.Busy):
            updater.Lock(self.lib).__enter__()

    def test_takes_over_a_lock_whose_process_is_gone(self):
        os.mkdir(os.path.join(self.lib, ".lock"))
        p = subprocess.Popen(["true"])
        p.wait()
        write(os.path.join(self.lib, ".lock", "pid"), str(p.pid))
        updater.unpack(self.lib, "0.6.0", archive(os.path.join(self.home, "a.tar.gz")))


class ApplyTest(Fixture):
    def setUp(self):
        super().setUp()
        self.version("0.6.0")
        self.started = []

    def install(self, ddir, cmd):
        self.assertEqual(ddir, self.ddir)
        self.started.append(os.path.basename(os.path.dirname(cmd[0])))

    def test_updated(self):
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), clock=lambda: NOW)
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(self.started, ["0.6.0"])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.6.0", "versions/0.5.0"))
        self.assertEqual(self.versions(), ["0.5.0", "0.6.0"], "this version and the one before it are kept")
        copy = os.path.join(self.ddir, "backups", "updates", "before-0.6.0.db")
        self.assertEqual(sqlite3.connect(copy).execute("SELECT x FROM t").fetchone(), (42,))
        self.assertEqual(os.stat(copy).st_mode & 0o777, 0o600)
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            self.assertEqual(json.load(f)["outcome"], "updated")
        self.assertFalse(os.path.exists(os.path.join(self.lib, ".lock")))

    def test_full_disk_while_moving_links_changes_nothing(self):
        """Builder probe, 2026-10-11: an OSError while moving the links escaped half-switched: `current` on the
        unchecked new version while the service ran the old one, no result for the dashboard."""
        import errno
        real = os.symlink

        def symlink(src, dst):
            if ".previous." in dst:
                raise OSError(errno.ENOSPC, "No space left on device")
            real(src, dst)
        with mock.patch.object(updater.os, "symlink", symlink):
            res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"))
        self.assertEqual(res["outcome"], "not_started")
        self.assertIn("No space left", res["reason"])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.5.0", "versions/0.4.0"))
        self.assertEqual(self.started, [])
        self.assertFalse(os.path.exists(os.path.join(self.ddir, updater.MARK)))
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            self.assertEqual(json.load(f)["outcome"], "not_started")

    def test_full_disk_never_empties_the_service_unit(self):
        """The unit was truncated, then written: a full disk during the reinstall (and again going back) left it
        empty, so after the next reboot nothing started."""
        import builtins
        import errno
        unit = service.paths("linux", self.home)["unit"]
        before = read(unit)
        real = builtins.open

        class Full:
            def __init__(self, f):
                self.f = f
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.f.close()
            def write(self, s):
                raise OSError(errno.ENOSPC, "No space left on device")

        def fake_open(path, mode="r", *a, **k):
            f = real(path, mode, *a, **k)
            return Full(f) if str(path).startswith(unit) and "w" in mode else f
        with mock.patch.object(service, "_systemctl", lambda *a, **k: None, create=True), \
                mock.patch("builtins.open", fake_open):
            with self.assertRaises(OSError):
                service._write(unit, "new text")
        self.assertEqual(read(unit), before)
        self.assertEqual([n for n in os.listdir(os.path.dirname(unit)) if n.endswith(".tmp")], [])

    def test_rolled_back_when_it_doesnt_answer(self):
        checks = iter([(False, "its service didn't answer within 60 seconds"), (True, "ok")])
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: next(checks))
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertTrue(res["back_ok"])
        self.assertEqual(self.started, ["0.6.0", "0.5.0"])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.5.0", "versions/0.4.0"))
        self.assertEqual(self.versions(), ["0.4.0", "0.5.0"], "the failed version is removed")
        self.assertIn("went back to 0.5.0", updater.message(res))

    def test_rolled_back_when_the_service_command_fails(self):
        def install(ddir, cmd):
            self.install(ddir, cmd)
            if "0.6.0" in cmd[0]:
                raise service.ServiceError("systemctl failed")
        res = updater.apply(self.lib, "0.6.0", self.ddir, install, lambda d, w: (True, "ok"))
        self.assertEqual((res["outcome"], res["back_ok"]), ("rolled_back", True))
        self.assertEqual(self.link("current"), "versions/0.5.0")

    def test_neither_answers(self):
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (False, "no"))
        self.assertEqual((res["outcome"], res["back_ok"]), ("rolled_back", False))
        self.assertEqual(self.link("current"), "versions/0.5.0")
        self.assertIn("service check", updater.message(res))

    def test_nothing_changes_without_the_new_version(self):
        res = updater.apply(self.lib, "0.7.0", self.ddir, self.install, lambda d, w: (True, "ok"))
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.started, [])
        self.assertEqual(self.link("current"), "versions/0.5.0")


def dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class ResumeTest(ApplyTest):
    """A switch cut off half-way (power loss, restart, its unit killed) is finished by the old version."""

    def cut(self, current="0.6.0", previous="0.5.0", **info):
        old_app = os.path.join(self.lib, "versions", "0.5.0", "gorilla-warden")
        updater.write_mark(self.ddir, old_app, dict({"to": "0.6.0", "from": "0.5.0", "prev": "0.4.0",
                                                     "pid": dead_pid(), "boot": updater.boot_id()}, **info))
        for name, v in (("current", current), ("previous", previous)):
            os.remove(os.path.join(self.lib, name))
            os.symlink(f"versions/{v}", os.path.join(self.lib, name))
        return old_app

    def default_check(self, resume, deep_now):
        """apply with the real check (service.check): what it was told to tolerate, and the switch files written."""
        told, marks = [], []

        def check(d, w, deep=False, tolerate=None):
            told.append(set(tolerate or ()))
            return True, "ok"
        real = updater.write_mark
        with mock.patch("gw.service.deep_failures", return_value=deep_now), \
                mock.patch("gw.service.check", side_effect=check), \
                mock.patch.object(updater, "write_mark", side_effect=lambda d, a, i: marks.append(i) or real(d, a, i)):
            res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, resume=resume)
        return res, told, marks

    def test_the_failures_to_tolerate_are_taken_before_the_switch_and_kept_in_its_file(self):
        res, told, marks = self.default_check(False, {"key:main"})
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(told[0], {"key:main"})
        self.assertEqual(marks[0]["tolerate"], ["key:main"])

    def test_a_resume_never_asks_what_to_tolerate_of_whatever_answers_now(self):
        # after the cut the unchecked new version (or another program on the port at start-up) may be the one
        # answering: its own failures would be forgiven (review Nov 18)
        self.cut(tolerate=["key:main"])
        res, told, marks = self.default_check(True, {"key:main", "everything", "else"})
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual(told[0], {"key:main"})
        self.assertEqual(marks[0]["tolerate"], ["key:main"])      # kept for a second cut

    def test_a_resume_of_a_file_without_the_list_tolerates_nothing(self):
        self.cut()
        res, told, _ = self.default_check(True, {"everything"})
        self.assertEqual(told[0], set())

    def test_kept_failures_only_for_this_versions_switch(self):
        self.assertIsNone(updater.kept_failures(self.ddir, "0.6.0"))
        self.cut(tolerate=["a", 3, None])
        self.assertEqual(updater.kept_failures(self.ddir, "0.6.0"), {"a"})
        self.assertIsNone(updater.kept_failures(self.ddir, "0.7.0"))

    def test_disk_error_while_resuming_keeps_the_switch_file(self):
        """Review: a resumed switch may already have `current` on the new version; turning a disk error into
        "nothing was changed" would have deleted the file that finishes or undoes it at the next start."""
        import errno
        self.cut()

        def full(*a, **k):
            raise OSError(errno.EACCES, "Permission denied")
        with mock.patch.object(updater, "write_mark", full):
            with self.assertRaises(OSError):
                updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertTrue(os.path.exists(os.path.join(self.ddir, updater.MARK)))

    def test_the_file_is_there_while_switching_and_gone_after(self):
        seen = []

        def install(ddir, cmd):
            self.install(ddir, cmd)
            seen.append(updater.read_mark(self.ddir))
        updater.apply(self.lib, "0.6.0", self.ddir, install, lambda d, w: (True, "ok"))
        app, info = seen[0]
        self.assertEqual(app, os.path.join(self.lib, "versions", "0.5.0", "gorilla-warden"), "the old version")
        self.assertEqual((info["to"], info["from"], info["prev"], info["pid"]), ("0.6.0", "0.5.0", "0.4.0",
                                                                                  os.getpid()))
        self.assertIsNone(updater.read_mark(self.ddir))
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            self.assertNotIn("_marked", json.load(f))

    def test_resumed_new_version_answers(self):
        self.cut(resumes=1)
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual((res["outcome"], res["from"], res["resumed"]), ("updated", "0.5.0", 1))
        self.assertEqual(self.started, ["0.6.0"])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.6.0", "versions/0.5.0"))
        self.assertEqual(self.versions(), ["0.5.0", "0.6.0"])
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertIn("cut off", updater.message(res))

    def test_resumed_new_version_that_never_starts_goes_back(self):
        self.cut(resumes=1)
        checks = iter([(False, "its service didn't answer within 60 seconds"), (True, "ok")])
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: next(checks), resume=True)
        self.assertEqual((res["outcome"], res["back_ok"]), ("rolled_back", True))
        self.assertEqual(self.started, ["0.6.0", "0.5.0"])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.5.0", "versions/0.4.0"),
                         "the links as they were before the switch, from the file")
        self.assertEqual(self.versions(), ["0.4.0", "0.5.0"])
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_cut_before_the_links_moved(self):
        self.cut(current="0.5.0", previous="0.4.0", resumes=1)
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual(res["outcome"], "updated")
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.6.0", "versions/0.5.0"))

    def test_cut_after_going_back_removed_the_new_version(self):
        self.cut(current="0.5.0", previous="0.4.0", resumes=1)
        import shutil
        shutil.rmtree(os.path.join(self.lib, "versions", "0.6.0"))
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual((res["outcome"], res["back_ok"]), ("rolled_back", True))
        self.assertEqual(self.started, ["0.5.0"])
        self.assertEqual(self.link("current"), "versions/0.5.0")
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_cut_after_the_result_was_written(self):
        self.cut()
        updater.write_result(self.ddir, {"to": "0.6.0", "outcome": "updated"})
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual(res["outcome"], "finished_before")
        self.assertEqual(self.started, [])
        self.assertIsNone(updater.read_mark(self.ddir))
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            self.assertEqual(json.load(f)["outcome"], "updated", "left for the dashboard")

    def test_busy_never_removes_another_switchs_file(self):
        self.cut(current="0.5.0", previous="0.4.0")
        with updater.Lock(self.lib):
            res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"))
            self.assertEqual(res["outcome"], "not_started")
            self.assertIsNotNone(updater.read_mark(self.ddir))
            res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
            self.assertEqual(res["outcome"], "not_started")
            self.assertIsNotNone(updater.read_mark(self.ddir), "kept: the next start of the service tries again")
            import time
            ok = lambda c, **k: subprocess.CompletedProcess(c, 0)  # noqa: E731
            self.assertEqual(updater.resume(self.ddir, run=ok), "starting")
            self.assertEqual(updater.resume(self.ddir, run=ok, clock=lambda: time.time() + updater.BUSY_RETRY_S + 1),
                             "started", "30 s later, not after the full 5-min grace")
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual(res["outcome"], "updated", "the earlier attempt's busy result isn't taken for the outcome")

    def test_apply_command_takes_only_a_version_number(self):
        # "--to .." named the install folder itself (versions/..), which a failed check's go-back would delete
        with mock.patch.object(updater, "apply") as ap, mock.patch("sys.stderr", io.StringIO()):
            for bad in ("..", "base", "../x", "0.6.0/..", "0.6.0\n", "C:\\x", ""):
                with self.assertRaises(SystemExit):
                    updater.main(["apply", "--to", bad, "--data-dir", self.ddir])
            ap.assert_not_called()

    def test_resume_command_runs_from_the_old_version(self):
        """current already points at the new version: the old app must still find its install (review defect)."""
        old_app = self.cut()
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", old_app), \
                mock.patch.object(updater, "apply", return_value={"to": "0.6.0", "outcome": "updated"}) as ap, \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(updater.main(["apply", "--resume", "--to", "0.6.0", "--data-dir", self.ddir]), 0)
            self.assertEqual(ap.call_args.args[:2], (os.path.realpath(self.lib), "0.6.0"))
            self.assertTrue(ap.call_args.kwargs["resume"])
            ap.reset_mock()
            self.assertEqual(updater.main(["apply", "--to", "0.6.0", "--data-dir", self.ddir]), 1,
                             "a plain apply still runs only from the current version")
            ap.assert_not_called()

    def test_installed_again_since_the_cut(self):
        """install-linux.sh put 0.7.0 in after the cut: the leftover file must not take it back (review defect)."""
        import shutil
        self.version("0.7.0")
        self.cut(current="0.7.0", previous="0.5.0")
        shutil.rmtree(os.path.join(self.lib, "versions", "0.6.0"))
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual(res["outcome"], "stale")
        self.assertEqual(self.started, [])
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.7.0", "versions/0.5.0"))
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertFalse(os.path.exists(os.path.join(self.ddir, updater.RESULT)), "no alert")

    def test_going_back_never_leaves_previous_dangling(self):
        import shutil
        self.cut(resumes=1)
        shutil.rmtree(os.path.join(self.lib, "versions", "0.4.0"))    # an earlier attempt's clean-up
        checks = iter([(False, "no"), (True, "ok")])
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: next(checks), resume=True)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertEqual((self.link("current"), self.link("previous")), ("versions/0.5.0", None))

    def test_resume_without_the_file_does_nothing(self):
        res = updater.apply(self.lib, "0.6.0", self.ddir, self.install, lambda d, w: (True, "ok"), resume=True)
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.started, [])
        self.assertEqual(self.link("current"), "versions/0.5.0")


class GuardTest(Fixture):
    """`update resume`: the unit's guard before every start of the service."""

    def setUp(self):
        super().setUp()
        self.calls = []

    def fake_run(self, cmd, **kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def mark(self, **info):
        app = os.path.join(self.lib, "versions", "0.5.0", "gorilla-warden")
        updater.write_mark(self.ddir, app, dict({"to": "0.6.0", "from": "0.5.0", "prev": "0.4.0",
                                                 "boot": updater.boot_id()}, **info))
        return app

    def test_nothing_to_do(self):
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run), "none")
        write(os.path.join(self.ddir, updater.MARK), "garbage")
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run), "none")
        self.assertFalse(os.path.exists(os.path.join(self.ddir, updater.MARK)), "an unreadable file is removed")
        self.assertEqual(self.calls, [])

    def test_the_switch_itself_restarting_the_service(self):
        self.mark(pid=os.getpid())
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run), "running")
        self.assertEqual(self.calls, [])

    def test_cut_off_switch_is_started_again_by_the_old_version(self):
        app = self.mark(pid=dead_pid())
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW), "started")
        cmd = self.calls[0]
        self.assertEqual(cmd[:2], ["systemd-run", "--user"])
        self.assertEqual(cmd[cmd.index("--") + 1:],
                         [app, "update", "apply", "--resume", "--to", "0.6.0", "--data-dir", self.ddir])
        info = updater.read_mark(self.ddir)[1]
        self.assertEqual((info["resumes"], info["pid"], info["resume_at"]), (1, None, NOW))
        # the service restarting again before the resume took over: not started twice
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW + 10), "starting")
        self.assertEqual(len(self.calls), 1)
        # ... but again once that one is long gone
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW + 400), "started")

    def test_after_a_restart_of_the_computer(self):
        self.mark(pid=os.getpid(), boot="another-boot", resume_at=NOW)   # that pid is someone else now
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW + 5), "started")

    def test_a_launch_that_failed_is_tried_again_at_the_next_start(self):
        self.mark(pid=dead_pid())
        fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "Failed to connect to bus\n")  # noqa: E731
        self.assertEqual(updater.resume(self.ddir, run=fail, clock=lambda: NOW), "failed (Failed to connect to bus)")
        info = updater.read_mark(self.ddir)[1]
        self.assertFalse(info.get("resume_at") or info.get("resumes"), "no grace, no try counted")
        self.assertEqual((info["launch_fails"], info["launch_why"]), (1, "Failed to connect to bus"))
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW + 3), "started")
        self.assertEqual(updater.read_mark(self.ddir)[1]["launch_fails"], 0, "only failures in a row count")

    def test_a_launch_that_always_fails_ends_in_a_give_up_that_is_said(self):
        # it never counted a try, so it never gave up and the switch file stayed for ever (review Nov 18)
        self.mark(pid=dead_pid(), resumes=2)
        fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "Failed to connect to bus\n")  # noqa: E731
        for i in range(updater.MAX_LAUNCH_FAILS):
            self.assertEqual(updater.resume(self.ddir, run=fail, clock=lambda: NOW + i),
                             "failed (Failed to connect to bus)")
        self.assertIsNotNone(updater.read_mark(self.ddir), "still tried at every start until the limit")
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW + 50), "gave_up")
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertEqual(self.calls, [], "not launched once more after the limit")
        reg = Registry(os.path.join(self.home, "r.db"), Vault(os.path.join(self.home, "k")))
        self.addCleanup(reg.close)
        res = updater.take_result(reg, self.ddir)
        self.assertEqual((res["outcome"], res["launch_fails"], res["resumed"]),
                         ("gave_up", updater.MAX_LAUNCH_FAILS, 2))
        msg = updater.message(res)
        self.assertIn(f"couldn't be started again after {updater.MAX_LAUNCH_FAILS} tries", msg)
        self.assertNotIn(f"{updater.MAX_RESUMES} times", msg)
        self.assertIn("The last try said: Failed to connect to bus", msg)
        self.assertIn("gorilla-warden service check", msg)
        self.assertEqual(updater.failed(reg), ["0.6.0"])

    def test_launch_failures_between_launches_dont_add_up(self):
        self.mark(pid=dead_pid())
        fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "x\n")  # noqa: E731
        t = NOW
        for _ in range(3):
            for _ in range(updater.MAX_LAUNCH_FAILS - 1):
                t += 1
                updater.resume(self.ddir, run=fail, clock=lambda: t)
            t += 1
            self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: t), "started")
            t += 1000       # that resume was cut off too, long ago
        self.assertEqual(updater.read_mark(self.ddir)[1]["resumes"], 3)

    def test_a_stuck_launch_whose_last_try_had_finished_is_no_false_alarm(self):
        self.mark(pid=dead_pid(), launch_fails=updater.MAX_LAUNCH_FAILS)
        updater.write_result(self.ddir, {"to": "0.6.0", "outcome": "updated", "started": NOW, "finished": NOW})
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW), "finished_before")
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_gives_up_after_a_few_tries(self):
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES)
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run), "gave_up")
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertEqual(self.calls, [])

    def test_giving_up_is_said_on_the_dashboard_and_that_version_never_offered_again(self):
        # the service may be left on the unchecked new version: never silent (review Nov 18)
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES)
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW), "gave_up")
        reg = Registry(os.path.join(self.home, "r.db"), Vault(os.path.join(self.home, "k")))
        self.addCleanup(reg.close)
        res = updater.take_result(reg, self.ddir)
        self.assertEqual((res["outcome"], res["to"], res["from"], res["started"]), ("gave_up", "0.6.0", "0.5.0", NOW))
        msg = updater.message(res)
        self.assertIn("couldn't be finished", msg)
        self.assertIn("may be running 0.6.0 without its check, or still 0.5.0", msg)
        self.assertIn("gorilla-warden service check", msg)
        self.assertEqual(updater.failed(reg), ["0.6.0"])

    def test_giving_up_keeps_why_the_last_try_failed(self):
        # its result not taken in yet: the give-up used to replace it, so the reason was lost (review Nov 18)
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES, started=NOW - 100)
        updater.write_result(self.ddir, {"to": "0.6.0", "outcome": "not_started", "resumed": 4,
                                         "reason": "no space left on the disk", "started": NOW - 9})
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW), "gave_up")
        with open(os.path.join(self.ddir, updater.RESULT), encoding="utf-8") as f:
            res = json.load(f)
        self.assertEqual((res["outcome"], res["reason"]), ("gave_up", "no space left on the disk"))
        self.assertIn("The last try said: no space left on the disk\nAdvanced", updater.message(res))
        # another version's leftover reason is never taken
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES)
        updater.write_result(self.ddir, {"to": "0.5.9", "outcome": "not_started", "reason": "old", "started": 1})
        updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW)
        with open(os.path.join(self.ddir, updater.RESULT), encoding="utf-8") as f:
            res = json.load(f)
        self.assertNotIn("reason", res)
        self.assertNotIn("last try", updater.message(res))
        # nor the same version's reason from an attempt before this switch began (e.g. an earlier "busy")
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES, started=NOW - 100)
        updater.write_result(self.ddir, {"to": "0.6.0", "outcome": "not_started", "reason": "busy", "started": NOW - 500})
        updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW)
        with open(os.path.join(self.ddir, updater.RESULT), encoding="utf-8") as f:
            self.assertNotIn("reason", json.load(f))

    def test_a_last_try_that_finished_is_never_reported_as_given_up(self):
        # cut between its result and the removal of its file (review Nov 18)
        self.mark(pid=dead_pid(), resumes=updater.MAX_RESUMES)
        updater.write_result(self.ddir, {"to": "0.6.0", "from": "0.5.0", "outcome": "updated", "started": NOW - 9})
        self.assertEqual(updater.resume(self.ddir, run=self.fake_run, clock=lambda: NOW), "finished_before")
        self.assertIsNone(updater.read_mark(self.ddir))
        with open(os.path.join(self.ddir, updater.RESULT), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["outcome"], "updated")
        self.assertEqual(self.calls, [])

    def test_a_resume_that_couldnt_start_never_says_nothing_changed(self):
        msg = updater.message({"to": "0.6.0", "outcome": "not_started", "reason": "disk full", "resumed": 2})
        self.assertIn("had been cut off", msg)
        self.assertIn("may be running either version", msg)
        self.assertEqual(updater.message({"to": "0.6.0", "outcome": "not_started", "reason": "disk full"}),
                         "The update to 0.6.0 wasn't installed: disk full.")

    def test_command_line_never_fails_the_start(self):
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(updater.main(["resume", "--data-dir", self.ddir]), 0)
            with mock.patch.object(updater, "resume", side_effect=OSError):
                self.assertEqual(updater.main(["resume", "--data-dir", self.ddir]), 0)

    def test_the_units_shell_guard(self):
        """The ExecStartPre line as systemd runs it ($$ is $): the old app runs only when the file is there."""
        unit = service.systemd_unit([self.exe], self.ddir)
        line = next(l for l in unit.splitlines() if l.startswith("ExecStartPre="))
        self.assertEqual(line, f"ExecStartPre=-/bin/sh -c '{service.GUARD}' {self.ddir}")
        script = service.GUARD.replace("$$", "$")
        out = os.path.join(self.home, "args")
        app = os.path.join(self.home, "old app")
        write(app, f'#!/bin/sh\necho "$@" > "{out}"\n')
        os.chmod(app, 0o755)
        guard = lambda: subprocess.run(["/bin/sh", "-c", script, self.ddir], timeout=10).returncode  # noqa: E731
        self.assertEqual(guard(), 0)
        self.assertFalse(os.path.exists(out), "no file: nothing run")
        updater.write_mark(self.ddir, app, {"to": "0.6.0"})
        self.assertEqual(guard(), 0)
        self.assertEqual(read(out).decode().strip(), f"update resume --data-dir {self.ddir}")
        os.remove(out)
        os.chmod(app, 0o644)
        self.assertEqual(guard(), 0, "an app that can't run doesn't stop the start")
        self.assertFalse(os.path.exists(out))


class DashboardSideTest(Fixture):
    def setUp(self):
        super().setUp()
        self.reg = Registry(os.path.join(self.home, "r.db"), Vault(os.path.join(self.home, "k")))

    def test_result_taken_once_and_failed_version_remembered(self):
        updater.write_result(self.ddir, {"to": "0.6.0", "from": "0.5.0", "outcome": "rolled_back", "back_ok": True})
        self.assertEqual(updater.take_result(self.reg, self.ddir)["outcome"], "rolled_back")
        self.assertIsNone(updater.take_result(self.reg, self.ddir))
        self.assertEqual(updater.failed(self.reg), ["0.6.0"])
        self.assertIn("went back to 0.5.0", updater.message(updater.last(self.reg)))
        updater.write_result(self.ddir, {"to": "0.6.1", "from": "0.5.0", "outcome": "updated"})
        updater.take_result(self.reg, self.ddir)
        self.assertEqual(updater.failed(self.reg), ["0.6.0"])
        self.assertEqual(updater.message(updater.last(self.reg)), "Updated to 0.6.1 (from 0.5.0).")

    def test_a_switch_that_didnt_start_is_retried(self):
        updater.write_result(self.ddir, {"to": "0.6.0", "from": "0.5.0", "outcome": "not_started",
                                         "reason": "another Gorilla Warden install or update is running",
                                         "finished": NOW})
        updater.take_result(self.reg, self.ddir)
        self.assertEqual(updater.failed(self.reg), [])
        self.assertIn("another", updater.install_error(self.reg, "0.6.0"))
        updater.write_result(self.ddir, {"to": "0.6.0", "from": "0.5.0", "outcome": "updated"})
        updater.take_result(self.reg, self.ddir)
        self.assertIsNone(updater.install_error(self.reg, "0.6.0"))

    def manifest(self, archive_path, version="0.6.0"):
        sha = hashlib.sha256(read(archive_path)).hexdigest()
        p = payload(versions=[{"version": version, "rollout": 100, "notes": "n", "downloads": [
            {"os": "linux-x86_64", "url": "https://example.invalid/gw.tar.gz", "sha256": sha},
            {"os": "linux-arm64", "url": "https://example.invalid/gw-arm.tar.gz", "sha256": sha}]}])
        updatecheck.accept(self.reg, sign(p), NOW, KEYS)

    async def install_once(self, run, fetched):
        async def download(url, path, sha):
            fetched.append(url)
            with open(path, "wb") as f:
                f.write(read(self.archive_path))
        return await updater.maybe_install(self.reg, "w1", KEYS, self.exe, self.home, clock=lambda: NOW,
                                           run=run, download=download)

    def test_automatic_install_hands_over_to_the_running_version(self):
        import asyncio
        self.archive_path = archive(os.path.join(self.home, "a.tar.gz"))
        self.manifest(self.archive_path)
        calls, fetched = [], []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.run(cmd, **kw) if cmd[0] != "systemd-run" else \
                subprocess.CompletedProcess(cmd, 0, "", "")
        self.assertEqual(asyncio.run(self.install_once(run, fetched)), "switching to 0.6.0")
        self.assertEqual(len(fetched), 1)
        unit = calls[-1]
        self.assertEqual(unit[:2], ["systemd-run", "--user"])
        self.assertEqual(unit[unit.index("--") + 1:],
                         [os.path.realpath(self.exe), "update", "apply", "--to", "0.6.0", "--data-dir", self.ddir],
                         "the switch is run by the version running now")
        self.assertIn("0.6.0", self.versions())
        self.assertEqual(self.link("current"), "versions/0.5.0")
        self.assertFalse([f for f in os.listdir(os.path.join(self.lib, "versions")) if f.startswith(".")])
        # not again the same day; a version that failed never again
        self.assertIsNone(asyncio.run(self.install_once(run, fetched)))
        self.reg.set_setting("updates_try", "{}")
        self.reg.set_setting("updates_failed", json.dumps(["0.6.0"]))
        self.assertIsNone(asyncio.run(self.install_once(run, fetched)))
        self.assertEqual(len(fetched), 1)

    def test_problems_are_shown_and_retried_tomorrow(self):
        import asyncio
        self.archive_path = archive(os.path.join(self.home, "a.tar.gz"), BAD_APP)
        self.manifest(self.archive_path)
        run = lambda cmd, **kw: subprocess.run(cmd, **kw)
        with self.assertRaises(updater.UpdateError):
            asyncio.run(self.install_once(run, []))
        self.assertIn("doesn't start on this system", updater.install_error(self.reg, "0.6.0"))
        self.assertIsNone(updater.install_error(self.reg, "0.6.1"), "only about the version on offer")
        self.assertEqual(updater.failed(self.reg), [], "a download/unpack problem isn't a failed version")
        self.assertEqual(self.versions(), ["0.4.0", "0.5.0"])

    def test_not_for_other_installs(self):
        import asyncio
        self.archive_path = archive(os.path.join(self.home, "a.tar.gz"))
        self.manifest(self.archive_path)
        os.remove(service.paths("linux", self.home)["unit"])     # started by hand, not the service
        fetched = []
        self.assertIsNone(asyncio.run(self.install_once(lambda *a, **k: None, fetched)))
        self.assertEqual(fetched, [])


class DownloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_hash_checked_and_bad_file_removed(self):
        body = b"x" * 300_000

        async def h(request):
            return web.Response(body=body)
        app = web.Application()
        app.router.add_get("/gw.tar.gz", h)
        async with TestServer(app, host="127.0.0.1") as srv:
            url = str(srv.make_url("/gw.tar.gz"))
            d = tempfile.mkdtemp()
            good = os.path.join(d, "good")
            await updatecheck.download(url, good, hashlib.sha256(body).hexdigest())
            self.assertEqual(read(good), body)
            bad = os.path.join(d, "bad")
            with self.assertRaises(updatecheck.ManifestError):
                await updatecheck.download(url, bad, "0" * 64)
            self.assertFalse(os.path.exists(bad))
            with self.assertRaises(updatecheck.ManifestError):
                await updatecheck.download(url, bad, hashlib.sha256(body).hexdigest(), max_bytes=1000)
            self.assertFalse(os.path.exists(bad))


if __name__ == "__main__":
    unittest.main()


class PickTest(unittest.TestCase):
    def test_an_expired_list_offers_no_update(self):
        reg = mock.Mock(get_setting=mock.Mock(return_value=None))
        p = {"issued": 1000, "expires": 2000, "versions": [
            {"version": "9.9.9", "urgency": "urgent", "downloads": [{"os": "linux-x86_64", "url": "u", "sha256": "s"}]}]}
        with mock.patch.object(updatecheck, "stored", return_value=p), \
                mock.patch.object(updatecheck, "current_version", return_value="0.1.0"):
            self.assertEqual(updater.pick(reg, None, "w", "0.1.0", "linux-x86_64", (), clock=lambda: 1500)[0], "9.9.9")
            self.assertIsNone(updater.pick(reg, None, "w", "0.1.0", "linux-x86_64", (), clock=lambda: 2001))


class WaitForQuietTest(unittest.IsolatedAsyncioTestCase):
    """Automatic: the switch restarts the service, which cuts requests in flight (a long streamed answer stopped
    mid-way), so the dashboard waits for a quiet moment before installing, at most UPDATE_WAIT_MAX_S."""

    async def test_install_waits_for_no_requests_in_flight(self):
        import asyncio
        import time
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        hub = EventHub()
        u = ui_mod.UI(cfg, reg, hub)
        self.addCleanup(u.db.close)
        u.UPDATE_RECHECK_S = u.UPDATE_POLL_S = 0.02
        u.UPDATE_QUIET_S = 0.3
        offer = {"available": True, "choice": "auto", "installs": True, "offer": {"version": "9.9.9"}}
        hub.publish({"type": "start", "id": 1, "agent": "a", "connection": "c"})     # a long stream
        install = mock.AsyncMock(return_value=None)
        app = web.Application()
        with mock.patch.object(updatecheck, "available", return_value=False), \
                mock.patch.object(u, "_updates", return_value=offer), \
                mock.patch.object(u, "_installs", return_value=False), \
                mock.patch.object(u.alerts, "update_offer"), mock.patch.object(updater, "maybe_install", install), \
                mock.patch.object(ui_mod.warden, "info", return_value={"warden_id": "w"}):
            await u.update_check(app)
            self.addCleanup(app["update_check"].cancel)
            await asyncio.sleep(0.5)
            install.assert_not_called()          # in flight: not installed
            hub.publish({"type": "done", "id": 1, "agent": "a", "outcome": "ok"})
            await asyncio.sleep(0.1)
            install.assert_not_called()          # ended, but not quiet long enough yet
            self.assertTrue(await async_until(lambda: install.called))
            install.assert_called()
            app["update_check"].cancel()
        # busy around the clock: installed anyway after UPDATE_WAIT_MAX_S
        hub.publish({"type": "start", "id": 2, "agent": "a", "connection": "c"})
        now = time.time()
        self.assertFalse(u._quiet_for_update(now))
        self.assertTrue(u._quiet_for_update(now + u.UPDATE_WAIT_MAX_S + 1))


class AskFirstByDefaultTest(unittest.IsolatedAsyncioTestCase):
    """Initech, Nov 18: updates are optional on every system, Windows included. With the choice never changed (and no
    [updates] check in the config), an offer on an install that can install it is only offered, never installed."""

    async def test_default_offer_is_not_installed(self):
        import asyncio
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        u = ui_mod.UI(cfg, reg, EventHub())
        self.addCleanup(u.db.close)
        u.UPDATE_RECHECK_S = u.UPDATE_POLL_S = u.UPDATE_QUIET_S = 0.01
        install, offered = mock.AsyncMock(return_value=None), mock.Mock()
        app = web.Application()
        with mock.patch.object(updatecheck, "available", return_value=True), \
                mock.patch.object(updatecheck, "due", return_value=False), \
                mock.patch.object(updatecheck, "offer", return_value={"version": "9.9.9"}), \
                mock.patch.object(updatecheck, "stored", return_value={"expires": NOW + 86400, "issued": 0}), \
                mock.patch.object(u, "_installs", return_value=True), \
                mock.patch.object(updater, "service_data_dir", return_value=None), \
                mock.patch.object(u.alerts, "update_offer", offered), mock.patch.object(updater, "maybe_install", install), \
                mock.patch.object(ui_mod.warden, "info", return_value={"warden_id": "w"}):
            self.assertEqual(u._updates()["choice"], "notify")
            await u.update_check(app)
            self.addCleanup(app["update_check"].cancel)
            self.assertTrue(await async_until(lambda: offered.call_count >= 3))
            install.assert_not_called()                                   # offered, never installed
            offered.assert_called_with({"version": "9.9.9"})
            reg.set_setting("updates", "auto")                           # picked by hand: installs as before
            u._update_wake.set()
            self.assertTrue(await async_until(lambda: install.called))
            app["update_check"].cancel()


class InstallNowTest(unittest.IsolatedAsyncioTestCase):
    """Update now on an install that updates itself (Windows installer, Linux one-line install; initech, Nov 18): with
    the choice Tell me, the click installs the offer right away, even with a request in flight (the person picked
    the moment), once per click; an install that can't update itself says so."""

    async def asyncSetUp(self):
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        self.reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.hub = EventHub()
        self.ui_mod = ui_mod
        self.u = ui_mod.UI(cfg, self.reg, self.hub)
        self.addCleanup(self.u.db.close)
        self.u.UPDATE_RECHECK_S = self.u.UPDATE_POLL_S = 0.01
        self.offer = {"available": True, "choice": "notify", "installs": True, "offer": {"version": "9.9.9"}}

    async def test_click_installs_now_without_waiting_for_quiet(self):
        import asyncio
        install = mock.AsyncMock(return_value="switching to 9.9.9")
        app = web.Application()
        self.hub.publish({"type": "start", "id": 1, "agent": "a", "connection": "c"})    # an answer in flight
        with mock.patch.object(updatecheck, "available", return_value=False), \
                mock.patch.object(self.u, "_updates", return_value=self.offer), \
                mock.patch.object(self.u, "_installs", return_value=True), \
                mock.patch.object(self.u.alerts, "update_offer"), mock.patch.object(updater, "maybe_install", install), \
                mock.patch.object(self.ui_mod.warden, "info", return_value={"warden_id": "w"}):
            await self.u.update_check(app)
            self.addCleanup(app["update_check"].cancel)
            await asyncio.sleep(0.1)
            install.assert_not_called()                       # Tell me: offered only
            r = self.u._install_now()
            self.assertEqual((r.status, json.loads(r.body)), (200, {"ok": True, "version": "9.9.9", "installing": True}))
            self.assertTrue(await async_until(lambda: install.called))
            self.assertIsNone(install.call_args.kwargs.get("wait_quiet"))     # no wait: the person chose now
            await asyncio.sleep(0.1)
            self.assertEqual(install.call_count, 1)           # once per click
            app["update_check"].cancel()

    async def test_refusals(self):
        with mock.patch.object(self.u, "_installs", return_value=False):
            r = self.u._install_now()
            self.assertEqual(r.status, 409)
            self.assertIn("can't update itself", json.loads(r.body)["error"])
        with mock.patch.object(self.u, "_installs", return_value=True):
            for u in ({**self.offer, "offer": None}, {**self.offer, "available": False},
                      {**self.offer, "offer": {"version": "9.9.9", "failed": True}}):
                with mock.patch.object(self.u, "_updates", return_value=u):
                    self.assertEqual(self.u._install_now().status, 409, u)
            with mock.patch.object(self.u, "_updates", return_value=self.offer):
                self.assertEqual(self.u._install_now().status, 200)
                self.assertEqual(self.u._install_now().status, 409)       # a second click while it's pending


class QuietJustBeforeSwitchTest(unittest.IsolatedAsyncioTestCase):
    """A request that started during the download and unpack (minutes on a slow line) would be cut by the switch's
    restart: the quiet check runs again right before the switch, not only before the download."""

    async def test_switch_waits_for_a_request_started_during_the_download(self):
        import asyncio
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        hub = EventHub()
        u = ui_mod.UI(cfg, reg, hub)
        self.addCleanup(u.db.close)
        u.UPDATE_RECHECK_S = 0.02
        u.UPDATE_QUIET_S = 0.2
        launched = []

        async def download(url, path, sha):
            hub.publish({"type": "start", "id": 1, "agent": "a", "connection": "c"})    # starts mid-download
            with open(path, "wb") as f:
                f.write(b"x")
        task = asyncio.ensure_future(updater.fetch_and_launch(
            reg, "9.9.9", {"url": "u", "sha256": "s"}, os.path.join(d, "a.tgz"), download, lambda: NOW,
            lambda: None, lambda: launched.append(1), u._wait_quiet))
        await asyncio.sleep(0.3)
        self.assertEqual(launched, [], "switched with a request in flight")
        hub.publish({"type": "done", "id": 1, "agent": "a", "outcome": "ok"})
        await asyncio.sleep(0.05)
        self.assertEqual(launched, [], "switched before the quiet time")
        self.assertEqual(await asyncio.wait_for(task, 2), "switching to 9.9.9")
        self.assertEqual(launched, [1])
        self.assertFalse(os.path.exists(os.path.join(d, "a.tgz")))

    async def test_dashboard_passes_its_wait_to_the_install(self):
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        u = ui_mod.UI(cfg, reg, EventHub())
        self.addCleanup(u.db.close)
        u.UPDATE_RECHECK_S = u.UPDATE_POLL_S = 0.02
        offer = {"available": True, "choice": "auto", "installs": True, "offer": {"version": "9.9.9"}}
        install = mock.AsyncMock(return_value=None)
        app = web.Application()
        with mock.patch.object(updatecheck, "available", return_value=False), \
                mock.patch.object(u, "_updates", return_value=offer), \
                mock.patch.object(u, "_installs", return_value=False), \
                mock.patch.object(u, "_quiet_for_update", return_value=True), \
                mock.patch.object(u.alerts, "update_offer"), mock.patch.object(updater, "maybe_install", install), \
                mock.patch.object(ui_mod.warden, "info", return_value={"warden_id": "w"}):
            await u.update_check(app)
            self.addCleanup(app["update_check"].cancel)
            self.assertTrue(await async_until(lambda: install.called))
            app["update_check"].cancel()
        install.assert_called()
        self.assertEqual(install.call_args.kwargs.get("wait_quiet"), u._wait_quiet)


class QuietWaitBoundTest(unittest.IsolatedAsyncioTestCase):
    """The wait for a quiet moment is UPDATE_WAIT_MAX_S at most in all: on a machine busy around the clock, the
    check just before the switch (after the download) must not start a second full wait (12 h instead of 6)."""

    async def test_busy_machine_waits_the_maximum_once(self):
        import shutil
        import time
        from gw import config, ui as ui_mod
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        hub = EventHub()
        u = ui_mod.UI(cfg, reg, hub)
        self.addCleanup(u.db.close)
        hub.publish({"type": "start", "id": 1, "agent": "a", "connection": "c"})     # never quiet
        now = time.time()
        self.assertFalse(u._quiet_for_update(now))
        self.assertTrue(u._quiet_for_update(now + u.UPDATE_WAIT_MAX_S + 1))     # the check before the download
        # the download and unpack took a minute, still busy: the check before the switch goes ahead too
        self.assertTrue(u._quiet_for_update(now + u.UPDATE_WAIT_MAX_S + 61))
