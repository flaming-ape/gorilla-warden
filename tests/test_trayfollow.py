# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import os
import tempfile
import unittest
from unittest import mock

from gw import trayfollow as tf

BASE = r"C:\Program Files\Gorilla Warden"
OWN = BASE + r"\gorilla-warden-tray.exe"
NEW = BASE + r"\versions\0.6.1\gorilla-warden-tray.exe"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def follower(target, own=OWN, exists=lambda p: True):
    box = {"v": target}
    clock = Clock()
    f = tf.Follower(own, read=lambda: box["v"], exists=exists, clock=clock, settle_s=60)
    return f, box, clock


class ParseTest(unittest.TestCase):
    def test_run_value(self):
        self.assertEqual(tf.parse_run_value(f'"{NEW}"'), NEW)
        self.assertEqual(tf.parse_run_value(f"  {NEW} "), NEW)
        for bad in (None, 3, "", '""', f'"{NEW}" --x "y"'):
            self.assertIsNone(tf.parse_run_value(bad), bad)

    def test_install_root(self):
        self.assertEqual(tf.install_root(OWN), tf.install_root(NEW))
        self.assertNotEqual(tf.install_root(r"D:\other\gorilla-warden-tray.exe"), tf.install_root(OWN))
        self.assertEqual(tf.install_root(NEW.upper()), tf.install_root(OWN))

    def test_own_exe_only_when_frozen(self):
        with mock.patch.object(tf.sys, "frozen", False, create=True):
            self.assertIsNone(tf.own_exe())
        with mock.patch.object(tf.sys, "frozen", True, create=True), mock.patch.object(tf.sys, "executable", NEW):
            self.assertEqual(tf.own_exe(), NEW)
        with mock.patch.object(tf.sys, "frozen", True, create=True), \
                mock.patch.object(tf.sys, "executable", BASE + r"\gorilla-warden.exe"):
            self.assertIsNone(tf.own_exe())


class FollowerTest(unittest.TestCase):
    def test_moves_once_after_settling_with_service_up(self):
        f, box, clock = follower(f'"{NEW}"')
        self.assertIsNone(f.check(True))          # first sight
        clock.t += 59
        self.assertIsNone(f.check(True))
        clock.t += 1
        self.assertEqual(f.check(True), NEW)
        clock.t += 120
        self.assertIsNone(f.check(True))          # one try per target
        self.assertIn("already tried", f.why)

    def test_same_tray_does_nothing(self):
        f, box, clock = follower(OWN.lower())
        for _ in range(3):
            self.assertIsNone(f.check(True))
            clock.t += 100

    def test_service_down_restarts_the_wait(self):
        f, box, clock = follower(NEW)
        f.check(True)
        clock.t += 50
        self.assertIsNone(f.check(False))         # a switch checking or going back
        clock.t += 50
        self.assertIsNone(f.check(True))          # seen again: the wait starts over
        clock.t += 59
        self.assertIsNone(f.check(True))
        clock.t += 1
        self.assertEqual(f.check(True), NEW)

    def test_entry_moving_back_never_moves(self):
        f, box, clock = follower(NEW)
        f.check(True)
        clock.t += 30
        box["v"] = OWN                            # rolled back before it settled
        self.assertIsNone(f.check(True))
        clock.t += 100
        self.assertIsNone(f.check(True))
        box["v"] = NEW                            # a later switch to it again starts a fresh wait
        self.assertIsNone(f.check(True))
        clock.t += 60
        self.assertEqual(f.check(True), NEW)

    def test_entry_changing_target_restarts_the_wait(self):
        other = BASE + r"\versions\0.6.2\gorilla-warden-tray.exe"
        f, box, clock = follower(NEW)
        f.check(True)
        clock.t += 50
        box["v"] = other
        self.assertIsNone(f.check(True))
        clock.t += 59
        self.assertIsNone(f.check(True))
        clock.t += 1
        self.assertEqual(f.check(True), other)

    def test_refuses_outside_the_install_and_other_programs(self):
        for target in (r"D:\elsewhere\gorilla-warden-tray.exe", BASE + r"\versions\0.6.1\gorilla-warden.exe",
                       r"C:\Program Files\Gorilla Warden2\gorilla-warden-tray.exe"):
            f, box, clock = follower(target)
            f.check(True)
            clock.t += 100
            self.assertIsNone(f.check(True), target)
            self.assertIn("outside", f.why)

    def test_missing_target_or_entry_or_errors(self):
        f, box, clock = follower(NEW, exists=lambda p: False)
        f.check(True)
        clock.t += 100
        self.assertIsNone(f.check(True))
        self.assertIn("isn't there", f.why)
        f, box, clock = follower(None)
        self.assertIsNone(f.check(True))

        def boom():
            raise OSError("registry")
        f = tf.Follower(OWN, read=boom, clock=Clock())
        self.assertIsNone(f.check(True))
        self.assertIn("can't read", f.why)

    def test_not_installed_never_moves(self):
        f, box, clock = follower(NEW, own=None)
        f.check(True)
        clock.t += 100
        self.assertIsNone(f.check(True))


class SwitchTest(unittest.TestCase):
    def test_resumed_switch_with_the_service_up_never_moves(self):
        # review finding: a resumed switch re-checks the new version with the entry already on it, and the service's
        # stop/start can fall between two polls; the mark keeps the tray where it is until the switch is over
        mark = {"on": False}
        clock = Clock()
        f = tf.Follower(OWN, read=lambda: NEW, exists=lambda p: True, clock=clock, settle_s=60,
                        switching=lambda: mark["on"])
        f.check(True)
        clock.t += 30
        mark["on"] = True
        for _ in range(20):
            clock.t += 5
            self.assertIsNone(f.check(True))
        self.assertIn("switch", f.why)
        mark["on"] = False
        self.assertIsNone(f.check(True))          # the wait starts over once the switch is done
        clock.t += 59
        self.assertIsNone(f.check(True))
        clock.t += 1
        self.assertEqual(f.check(True), NEW)

    def test_switch_running_reads_the_mark(self):
        from gw.updater import MARK
        none = lambda: False        # noqa: E731
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(tf.switch_running(d, none))
            open(os.path.join(d, MARK), "w").close()
            self.assertTrue(tf.switch_running(d, none))
        with mock.patch.object(tf.os, "stat", side_effect=OSError(5, "I/O")):
            self.assertTrue(tf.switch_running("x", none))   # can't tell: treat as running

    def test_closed_data_folder_falls_back_to_the_resume_service(self):
        # the tray runs as the user; the service's data folder is SYSTEM/Administrators only (review, Oct 10:
        # with only the mark, a PermissionError meant "switching" forever and the tray never moved)
        with mock.patch.object(tf.os, "stat", side_effect=PermissionError):
            self.assertFalse(tf.switch_running("x", lambda: False))
            self.assertTrue(tf.switch_running("x", lambda: True))
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(tf.switch_running(d, lambda: True))     # no mark, resume service registered

    def test_resume_service_check_is_off_elsewhere(self):
        if os.name != "nt":
            self.assertFalse(tf.resume_service_present())


class StartedByFollowTest(unittest.TestCase):
    def test_flag_is_read_once_and_not_passed_on(self):
        env = {tf.FOLLOW_ENV: "1", "PATH": "x"}
        self.assertTrue(tf.started_by_follow(env))
        self.assertNotIn(tf.FOLLOW_ENV, env)
        self.assertFalse(tf.started_by_follow(env))
        self.assertFalse(tf.started_by_follow({}))

    def test_launch_marks_the_new_tray(self):
        seen = {}
        tf.launch(NEW, popen=lambda args, **kw: seen.update(kw))
        self.assertEqual(seen["env"][tf.FOLLOW_ENV], "1")
        self.assertEqual(seen["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")

    def test_new_tray_gets_a_minute(self):
        # a first start of a new exe (Defender scan, cold disk) can take well over 20 s (review, Oct 10)
        import inspect
        self.assertGreaterEqual(inspect.signature(tf.hand_over).parameters["wait_s"].default, 60)


class HandOverTest(unittest.TestCase):
    def run_hand_over(self, taken_after=None, launch_error=None):
        log, n = [], {"polls": 0}

        def taken():
            n["polls"] += 1
            return taken_after is not None and n["polls"] >= taken_after

        def launch(exe):
            log.append("launch")
            if launch_error:
                raise launch_error
        ok = tf.hand_over(NEW, release=lambda: log.append("release"), reacquire=lambda: log.append("reacquire"),
                          taken=taken, launch=launch, sleep=lambda s: None, wait_s=5)
        return ok, log

    def test_new_tray_takes_over(self):
        self.assertEqual(self.run_hand_over(taken_after=3), (True, ["release", "launch"]))

    def test_new_tray_never_takes_over_keeps_this_one(self):
        self.assertEqual(self.run_hand_over(), (False, ["release", "launch", "reacquire"]))

    def test_launch_error_keeps_this_one(self):
        self.assertEqual(self.run_hand_over(launch_error=OSError("gone")), (False, ["release", "launch", "reacquire"]))


class LaunchTest(unittest.TestCase):
    def test_launch_detached_from_its_folder(self):
        calls = []
        tf.launch(NEW, popen=lambda args, **kw: calls.append((args, kw)))
        (args, kw), = calls
        self.assertEqual(args, [NEW])
        self.assertEqual(kw["cwd"], BASE + r"\versions\0.6.1")
        self.assertTrue(kw["close_fds"])
        self.assertEqual(kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")


if __name__ == "__main__":
    unittest.main()
