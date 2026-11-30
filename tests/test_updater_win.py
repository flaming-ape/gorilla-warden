# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows updater (gw/updater_win.py): layout, safe unzip, the scheduled task, switch and rollback, with sc.exe and
schtasks recorded by a fake runner (runs on every OS; the real thing is the Windows VM test)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from gw import updater, updater_win as uw
from gw.updater import UpdateError


class FakeSC:
    """Answers sc.exe/schtasks like Windows: one service whose binPath changes with `config`."""

    def __init__(self, exe):
        self.exe, self.state, self.calls, self.pid, self.stop_slow = exe, "RUNNING", [], 100, 0
        self.failure = None

    def run(self, args, check=True):
        self.calls.append(args)
        out, rc = "", 0
        if args[:2] == ["sc.exe", "qc"]:
            out = f"SERVICE_NAME: GorillaWarden\n        BINARY_PATH_NAME   : {uw.bin_path(self.exe, 'D')}\n"
        elif args[:2] == ["sc.exe", "queryex"]:
            out = f"        STATE              : 1  {self.state}\n        PID                : {self.pid}\n"
            if self.state == "STOP_PENDING" and self.stop_slow:
                self.stop_slow -= 1
            elif self.state == "STOP_PENDING":
                self.state = "STOPPED"
        elif args[:2] == ["sc.exe", "stop"]:
            self.state, self.pid = "STOP_PENDING", self.pid
        elif args[:2] == ["sc.exe", "start"]:
            if self.state == "RUNNING":
                rc = 1056
            self.state, self.pid = "RUNNING", self.pid + 1
        elif args[:2] == ["sc.exe", "failure"]:
            self.failure = args
        elif args[:2] == ["sc.exe", "config"]:
            self.exe = args[args.index("binPath=") + 1].split('"')[1] if args[4].startswith('"') else \
                args[4].split(" --")[0]
        return subprocess.CompletedProcess(args, rc, out, "")

    def sleep(self, s):
        pass


def make_install(root):
    inst = os.path.join(root, "Gorilla Warden")
    os.makedirs(os.path.join(inst, "versions"))
    for f in (uw.APP, uw.TRAY, "uninstall.exe"):
        open(os.path.join(inst, f), "w").close()
    return inst


def add_version(inst, ver):
    d = os.path.join(inst, "versions", ver)
    os.makedirs(d)
    for f in (uw.APP, uw.TRAY):
        open(os.path.join(d, f), "w").close()
    return os.path.join(d, uw.APP)


class LayoutTest(unittest.TestCase):
    def test_base_and_versions(self):
        inst = make_install(tempfile.mkdtemp())
        new = add_version(inst, "0.9.0")
        self.assertEqual(uw.layout(os.path.join(inst, uw.APP)), (inst, uw.BASE))
        self.assertEqual(uw.layout(new), (inst, "0.9.0"))

    def test_not_an_install(self):
        d = tempfile.mkdtemp()
        open(os.path.join(d, uw.APP), "w").close()           # a zip install: no uninstaller next to it
        self.assertIsNone(uw.layout(os.path.join(d, uw.APP)))
        self.assertIsNone(uw.layout(os.path.join(d, "python.exe")))

    def test_service_exe_quoted_and_plain(self):
        sc = FakeSC(r"C:\Program Files\Gorilla Warden\gorilla-warden.exe")
        self.assertEqual(uw.service_exe(sc), r"C:\Program Files\Gorilla Warden\gorilla-warden.exe")
        sc.exe = r"C:\gw\gorilla-warden.exe"                 # no spaces: list2cmdline leaves it unquoted
        self.assertEqual(uw.service_exe(sc), r"C:\gw\gorilla-warden.exe")

    def test_service_exe_prefers_the_registry(self):
        """Probe round 31: sc.exe's output is in the console code page; the registry's ImagePath is Unicode."""
        sc = FakeSC(r"C:\Users\Ana María\gw\gorilla-warden.exe")
        sc.image_path = lambda name: uw.bin_path(r"C:\Users\Ana María\gw\gorilla-warden.exe", "D")
        sc.exe = "garbled"
        self.assertEqual(uw.service_exe(sc), r"C:\Users\Ana María\gw\gorilla-warden.exe")
        self.assertFalse([c for c in sc.calls if c[:2] == ["sc.exe", "qc"]])


class UnzipTest(unittest.TestCase):
    def zip(self, names):
        p = os.path.join(tempfile.mkdtemp(), "u.zip")
        with zipfile.ZipFile(p, "w") as z:
            for n in names:
                z.writestr(n, "x")
        return p

    def test_normal(self):
        stage = tempfile.mkdtemp()
        uw.safe_extract(self.zip(["gorilla-warden/gorilla-warden.exe", "gorilla-warden/_internal/a.dll"]), stage)
        self.assertTrue(os.path.isfile(os.path.join(stage, "gorilla-warden", "_internal", "a.dll")))

    def test_escapes_refused(self):
        for bad in ("../evil.exe", "gorilla-warden/../../evil.exe", "/abs.exe", "C:/Windows/evil.exe",
                    "gorilla-warden\\..\\..\\evil.exe"):
            stage = tempfile.mkdtemp()
            with self.assertRaises(UpdateError, msg=bad):
                uw.safe_extract(self.zip(["gorilla-warden/ok.txt", bad]), stage)
            self.assertEqual(os.listdir(stage), [], bad)      # checked before anything is written


class TaskTest(unittest.TestCase):
    def test_xml_runs_as_system_with_the_running_exe_on_battery_too(self):
        import xml.etree.ElementTree as ET
        exe, ddir = r"C:\Program Files\Gorilla Warden\gorilla-warden.exe", r"C:\ProgramData\Gorilla & Co" + "x" * 300
        root = ET.fromstring(uw.task_xml(exe, "0.9.0", ddir).split("?>", 1)[1])
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root.find(".//t:UserId", ns).text, "S-1-5-18")          # SYSTEM
        self.assertEqual(root.find(".//t:Command", ns).text, exe)
        args = root.find(".//t:Arguments", ns).text
        self.assertTrue(args.startswith("update apply --to 0.9.0 --data-dir"))
        self.assertIn("Gorilla & Co", args)                                        # escaped and back; no length cap
        self.assertEqual(root.find(".//t:DisallowStartIfOnBatteries", ns).text, "false")
        self.assertEqual(root.find(".//t:StopIfGoingOnBatteries", ns).text, "false")
        self.assertEqual(root.find(".//t:MultipleInstancesPolicy", ns).text, "IgnoreNew")

    def test_create_from_xml_then_run(self):
        sc = mock.Mock()
        sc.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        ddir = tempfile.mkdtemp()
        uw.launch(sc, "x.exe", "0.9.0", ddir)
        create, run = [c.args[0] for c in sc.run.call_args_list]
        self.assertEqual(create[:5], ["schtasks.exe", "/Create", "/TN", uw.TASK, "/XML"])
        self.assertEqual(run, ["schtasks.exe", "/Run", "/TN", uw.TASK])
        self.assertEqual(os.listdir(ddir), [])                                     # the XML file is gone

    def _resume(self, query_rc, mark=True, create_rc=0, sched=("RUNNING",), pid_alive=False, started=0.0,
                fn=uw.resume_at_start, app=None):
        ddir, calls, sched = tempfile.mkdtemp(), [], list(sched)
        inst = os.path.join(ddir, "inst")        # an install: the base copy runs, the switch's exe is a version
        os.makedirs(os.path.join(inst, "versions", "0.8.0"))
        for f in ("uninstall.exe", uw.APP, os.path.join("versions", "0.8.0", uw.APP)):
            open(os.path.join(inst, f), "w").close()
        app = app or os.path.join(inst, "versions", "0.8.0", uw.APP)
        if mark:
            updater.write_mark(ddir, app, {"to": "0.9.0", "from": "0.8.0", "state": {}, "pid": 42,
                                           "started": started})

        def run(args, check=True):
            calls.append(args)
            if args[:2] == ["sc.exe", "query"]:
                st = sched.pop(0) if len(sched) > 1 else sched[0]
                return subprocess.CompletedProcess(args, 0, f"        STATE              : 4  {st}\n", "")
            rc = query_rc if "/Query" in args else create_rc if "/Create" in args else 0
            return subprocess.CompletedProcess(args, rc, "", "ERROR: denied" if rc else "")
        with mock.patch.object(uw, "flush_registry"), mock.patch.object(uw, "task_xml", wraps=uw.task_xml) as tx, \
                mock.patch.object(sys, "executable", os.path.join(inst, uw.APP)):
            did = fn(ddir, mock.Mock(run=run, sleep=lambda s: None), alive_=lambda p: pid_alive,
                     booted=lambda: 1000.0)
        return did, [c for c in calls if c[0] == "schtasks.exe"], tx, app, ddir, calls

    def test_resume_never_runs_an_exe_from_outside_the_install(self):
        # the mark is a file in the data folder; the task it registers runs as SYSTEM. An exe named there that isn't
        # this install's (a folder some user could write, another install) is replaced by the running exe
        d = tempfile.mkdtemp()
        other = os.path.join(d, "payload.exe")
        open(other, "w").close()
        fake = os.path.join(d, "fake")             # an install look-alike elsewhere
        os.makedirs(fake)
        for f in ("uninstall.exe", uw.APP):
            open(os.path.join(fake, f), "w").close()
        for app in (other, os.path.join(fake, uw.APP)):
            did, _, tx, _, ddir, _ = self._resume(query_rc=1, app=app)
            self.assertEqual(did, "started")
            self.assertEqual(tx.call_args.args[0], os.path.join(ddir, "inst", uw.APP))
        self.assertTrue(uw.same_install(os.path.join(ddir, "inst", "versions", "0.8.0", uw.APP),
                                        os.path.join(ddir, "inst", uw.APP)))
        self.assertFalse(uw.same_install(other, other + "x"))             # not installed: only itself
        self.assertTrue(uw.same_install(other, other))

    def test_resume_at_start_leaves_a_live_switch_alone(self):
        # a switch run by hand has no task: its own pid, this boot -> nothing launched
        did, calls = self._resume(query_rc=1, pid_alive=True, started=2000.0)[:2]
        self.assertEqual((did, calls), ("running", []))
        # the same pid number after a power cut (file from before this boot) is someone else
        self.assertEqual(self._resume(query_rc=1, pid_alive=True, started=500.0)[0], "started")

    def test_resume_at_start_waits_for_task_scheduler(self):
        did, calls = self._resume(query_rc=1, sched=("START_PENDING", "STOPPED", "RUNNING"))[:2]
        self.assertEqual(did, "started")
        did, calls = self._resume(query_rc=1, sched=("STOPPED",))[:2]
        self.assertEqual((did, calls), ("scheduler not running", []))

    def test_resume_at_start_registers_a_lost_task_again_with_the_old_exe(self):
        did, calls, tx, app, ddir = self._resume(query_rc=1)[:5]
        self.assertEqual(did, "started")
        self.assertEqual(next(c for c in calls if "/Create" in c)[:4], ["schtasks.exe", "/Create", "/TN", uw.TASK])
        self.assertEqual(calls[-1], ["schtasks.exe", "/Run", "/TN", uw.TASK])
        self.assertEqual(tx.call_args.args, (app, "0.9.0", ddir))

    def test_resume_at_start_leaves_an_existing_task_or_no_switch_alone(self):
        did, calls = self._resume(query_rc=0)[:2]
        self.assertEqual((did, [c[1] for c in calls]), ("task", ["/Query"]))
        did, calls = self._resume(query_rc=1, mark=False)[:2]
        self.assertEqual((did, calls), ("none", []))

    def test_resume_at_start_leaves_a_switch_its_task_just_finished(self):
        """At boot the task's run can finish (file and task gone) between the first look and the task query."""
        ddir = tempfile.mkdtemp()
        updater.write_mark(ddir, os.path.join(ddir, "old.exe"), {"to": "0.9.0", "from": "0.8.0", "state": {}})
        calls = []

        def run(args, check=True):
            calls.append(args)
            if "/Query" in args:
                updater.clear_mark(ddir)        # the boot run finished just now
                return subprocess.CompletedProcess(args, 1, "", "")
            return subprocess.CompletedProcess(args, 0, "        STATE              : 4  RUNNING\n", "")
        self.assertEqual(uw.resume_at_start(ddir, mock.Mock(run=run), alive_=lambda p: False, booted=lambda: 1000.0),
                         "none")
        self.assertFalse(any("/Create" in c for c in calls))

    def test_resume_at_start_reports_a_failed_registration(self):
        self.assertTrue(self._resume(query_rc=1, create_rc=1)[0].startswith("failed ("))

    def test_failure_command_resumes_a_switch_whose_task_was_lost(self):
        """`update resume`, run by Windows when the (broken) new version fails at boot: the task again, old exe."""
        did, tasks, tx, app = self._resume(query_rc=1, fn=uw.resume_by_failure)[:4]
        self.assertEqual((did, tasks[-1]), ("started", ["schtasks.exe", "/Run", "/TN", uw.TASK]))
        self.assertEqual(tx.call_args.args[0], app)

    def test_failure_command_restarts_the_service_while_its_switch_checks_it(self):
        did, tasks, *_, calls = self._resume(query_rc=1, pid_alive=True, started=2000.0, fn=uw.resume_by_failure)
        self.assertEqual((did, tasks, calls[-1]), ("running", [], ["sc.exe", "start", "GorillaWarden"]))

    def test_failure_command_never_leaves_the_service_down(self):
        """A switch waiting for its task's next run (e.g. it gave up on a busy service at boot): a crash meanwhile is
        restarted, as the usual actions would; so while Task Scheduler is down."""
        for kw in ({"query_rc": 0}, {"query_rc": 1, "sched": ("STOPPED",)}):
            did, *_, calls = self._resume(fn=uw.resume_by_failure, **kw)
            self.assertIn(did, ("task", "scheduler not running"))
            self.assertEqual(calls[-1], ["sc.exe", "start", "GorillaWarden"])

    def test_failure_command_without_a_switch_puts_the_usual_actions_back_and_restarts(self):
        did, tasks, *_, calls = self._resume(query_rc=1, mark=False, fn=uw.resume_by_failure)
        self.assertEqual((did, tasks), ("restarted", []))
        self.assertEqual(calls, [["sc.exe", "failure", "GorillaWarden", *uw.service.WIN_FAILURE],
                                 ["sc.exe", "delete", "GorillaWardenSwitch"], ["sc.exe", "start", "GorillaWarden"]])

    def test_boot_time_resume_service_registers_a_lost_task_or_removes_itself(self):
        """A new version that never starts gets no failure actions; the resume service runs at boot regardless."""
        did, tasks, tx, app = self._resume(query_rc=1, fn=uw.resume_at_boot)[:4]
        self.assertEqual((did, tasks[-1], tx.call_args.args[0]), ("started", ["schtasks.exe", "/Run", "/TN", uw.TASK], app))
        did, tasks, *_, calls = self._resume(query_rc=1, mark=False, fn=uw.resume_at_boot)
        self.assertEqual((did, calls), ("none", [["sc.exe", "delete", "GorillaWardenSwitch"]]))

    def test_failure_is_an_update_error(self):
        sc = mock.Mock()
        sc.run.return_value = subprocess.CompletedProcess([], 1, "", "ERROR: Access is denied.\n")
        with self.assertRaisesRegex(UpdateError, "Access is denied"):
            uw.launch(sc, "x.exe", "0.9.0", tempfile.mkdtemp())


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.inst = make_install(tempfile.mkdtemp())
        self.ddir = tempfile.mkdtemp()
        self.sc = FakeSC(os.path.join(self.inst, uw.APP))

    def apply(self, ver, healthy, **kw):
        def check(d, w):
            return (self.sc.exe in healthy), "didn't answer"
        return uw.apply(self.inst, ver, self.ddir, runner=self.sc, check=check, wait=1, alive_=lambda p: False, **kw)

    def test_switch_names_the_installer_copys_version_never_base(self):
        """Found by harness/vm_win_update_now.py on a real Windows 11 VM (Nov 19): the dashboard said "Updated to
        9.9.9 (from base)." BASE is the installer's folder copy, no version a person knows."""
        os.makedirs(os.path.join(self.inst, "_internal"), exist_ok=True)
        with open(os.path.join(self.inst, "_internal", "VERSION"), "w") as f:
            f.write("0.8.0 (abc1234)\n")
        new = add_version(self.inst, "0.9.0")
        res = self.apply("0.9.0", {new})
        self.assertEqual((res["outcome"], res["from"], res["from_version"]), ("updated", uw.BASE, "0.8.0"))
        self.assertEqual(updater.message(res), "Updated to 0.9.0 (from 0.8.0).")

    def test_from_base_without_its_number_never_says_base(self):
        """A switch run by 0.6.4 or older (the version running does the switch) records only "base"."""
        for o in ("updated", "rolled_back", "gave_up"):
            msg = updater.message({"to": "0.6.5", "from": uw.BASE, "outcome": o})
            self.assertNotIn("base", msg, o)
            self.assertIn("the version before", msg, o)
        self.assertEqual(uw.copy_version(tempfile.mkdtemp(), uw.BASE), None)

    def test_switch(self):
        new = add_version(self.inst, "0.9.0")
        add_version(self.inst, "0.7.0")                         # an older leftover: removed
        res = self.apply("0.9.0", {new})
        self.assertEqual((res["outcome"], res["from"]), ("updated", uw.BASE))
        self.assertEqual(self.sc.exe, new)
        self.assertEqual(uw.read_state(self.inst), {"current": "0.9.0", "previous": uw.BASE})
        self.assertEqual(sorted(os.listdir(os.path.join(self.inst, "versions"))), ["0.9.0", "state.json"])
        self.assertTrue(os.path.isfile(os.path.join(self.inst, uw.APP)))      # the base is never removed
        flat = [c[:2] for c in self.sc.calls]
        self.assertLess(flat.index(["sc.exe", "stop"]), flat.index(["sc.exe", "config"]))
        self.assertLess(flat.index(["sc.exe", "config"]), flat.index(["sc.exe", "start"]))
        self.assertIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            self.assertEqual(json.load(f)["outcome"], "updated")

    def failure_calls(self):
        return [(i, c) for i, c in enumerate(self.sc.calls) if c[:2] == ["sc.exe", "failure"]]

    def test_windows_runs_the_old_versions_resume_if_the_new_one_fails_during_the_switch(self):
        new = add_version(self.inst, "0.9.0")
        base = os.path.join(self.inst, uw.APP)
        flushed = []
        with mock.patch.object(uw, "flush_registry", lambda: flushed.append(len(self.sc.calls))):
            self.apply("0.9.0", {new})
        (i, during), (j, after) = self.failure_calls()
        config = next(k for k, c in enumerate(self.sc.calls) if c[:2] == ["sc.exe", "config"])
        self.assertLess(i, config)
        create = next(k for k, c in enumerate(self.sc.calls) if c[:3] == ["sc.exe", "create", "GorillaWardenSwitch"])
        self.assertLess(create, config)
        self.assertTrue(any(max(i, create) < f <= config for f in flushed))     # on disk before the command line
        cr = self.sc.calls[create]
        self.assertEqual((cr[cr.index("binPath=") + 1], cr[cr.index("start=") + 1]),
                         (subprocess.list2cmdline([base, "--windows-switch-resume", "--data-dir", self.ddir]), "auto"))
        self.assertIn(["sc.exe", "delete", "GorillaWardenSwitch"], self.sc.calls[j:])    # gone after the switch
        self.assertEqual(during[during.index("actions=") + 1], "run/5000/run/5000/run/30000")
        self.assertEqual(during[during.index("command=") + 1],
                         subprocess.list2cmdline([base, "update", "resume", "--data-dir", self.ddir]))
        self.assertEqual(after[3:], uw.service.WIN_FAILURE)              # the usual restart actions back
        self.assertLess(j, next(k for k, c in enumerate(self.sc.calls) if c[:2] == ["schtasks.exe", "/Delete"]))

    def test_nothing_changed_leaves_the_failure_actions_alone(self):
        add_version(self.inst, "0.9.0")
        self.sc.exe = r"C:\somewhere\else\gorilla-warden.exe"
        self.apply("0.9.0", set())
        self.assertEqual(self.failure_calls(), [])

    def test_broken_version_goes_back(self):
        add_version(self.inst, "0.9.0")
        base = os.path.join(self.inst, uw.APP)
        res = self.apply("0.9.0", {base})
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertTrue(res["back_ok"])
        self.assertEqual(self.sc.exe, base)
        self.assertFalse(os.path.exists(os.path.join(self.inst, "versions", "0.9.0")))
        self.assertEqual(uw.read_state(self.inst), {})          # nothing recorded as switched

    def test_second_update_keeps_previous(self):
        v9 = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {v9})
        v10 = add_version(self.inst, "0.10.0")
        res = self.apply("0.10.0", {v10})
        self.assertEqual((res["outcome"], res["from"]), ("updated", "0.9.0"))
        self.assertEqual(sorted(os.listdir(os.path.join(self.inst, "versions"))), ["0.10.0", "0.9.0", "state.json"])

    def test_old_version_in_use_is_left_whole(self):
        """A tray still running from an old version's folder: Windows refuses the rename, the folder stays whole
        (not half-deleted under the tray) and a later update removes it, as well as any renamed leftover."""
        v9 = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {v9})
        v10 = add_version(self.inst, "0.10.0")
        self.apply("0.10.0", {v10})
        v11 = add_version(self.inst, "0.11.0")
        versions = os.path.join(self.inst, "versions")
        os.mkdir(os.path.join(versions, ".del-0.8.0.123"))
        real = open

        def busy(p, mode="r", *a, **k):        # Windows: a running program can't be opened for writing
            if mode == "r+b" and os.path.normcase(p) == os.path.normcase(v9):
                raise PermissionError(13, "in use")
            return real(p, mode, *a, **k)
        with mock.patch("builtins.open", busy):
            res = self.apply("0.11.0", {v11})
        self.assertEqual((res["outcome"], res["in_use"]), ("updated", ["0.9.0"]))
        self.assertTrue(os.path.isfile(v9))
        self.assertEqual(sorted(os.listdir(versions)), ["0.10.0", "0.11.0", "0.9.0", "state.json"])
        v12 = add_version(self.inst, "0.12.0")
        res = self.apply("0.12.0", {v12})
        self.assertNotIn("in_use", res)
        self.assertEqual(sorted(os.listdir(versions)), ["0.11.0", "0.12.0", "state.json"])

    def test_service_elsewhere_changes_nothing(self):
        add_version(self.inst, "0.9.0")
        self.sc.exe = r"C:\somewhere\else\gorilla-warden.exe"
        res = self.apply("0.9.0", set())
        self.assertEqual(res["outcome"], "not_started")
        self.assertNotIn(["sc.exe", "stop"], [c[:2] for c in self.sc.calls])

    def test_slow_stop_is_not_a_failed_version(self):
        add_version(self.inst, "0.9.0")
        self.sc.stop_slow = 10 ** 6                       # stays STOP_PENDING
        res = self.apply("0.9.0", set())
        self.assertEqual(res["outcome"], "not_started")   # tried again later, not put on the never-again list
        self.assertNotIn(["sc.exe", "config"], [c[:2] for c in self.sc.calls])
        self.assertTrue(os.path.isdir(os.path.join(self.inst, "versions", "0.9.0")))

    def test_already_running_counts_as_started(self):
        self.sc.state = "RUNNING"
        uw.start(self.sc)                                 # 1056 from sc.exe: no error
        self.assertEqual(self.sc.run(["sc.exe", "start"]).returncode, 1056)

    def test_after_switch_error_is_recorded(self):
        new = add_version(self.inst, "0.9.0")

        def after(inst, ver):
            raise PermissionError("registry")
        res = self.apply("0.9.0", {new}, after=after)
        self.assertEqual(res["outcome"], "updated")
        self.assertIn("PermissionError", res["after_error"])
        self.assertTrue(os.path.isfile(os.path.join(self.ddir, updater.RESULT)))

    def test_full_disk_before_the_switch_starts_the_service_again(self):
        new = add_version(self.inst, "0.9.0")
        base = os.path.join(self.inst, uw.APP)
        with mock.patch.object(updater, "write_mark", side_effect=OSError(28, "No space left on device")):
            res = self.apply("0.9.0", {new, base})
        self.assertEqual(res["outcome"], "not_started")
        self.assertIn("No space left", res["reason"])
        self.assertEqual((self.sc.state, self.sc.exe), ("RUNNING", base))
        self.assertTrue(os.path.isfile(os.path.join(self.ddir, updater.RESULT)))

    def test_full_disk_while_going_back_still_goes_back(self):
        add_version(self.inst, "0.9.0")
        base = os.path.join(self.inst, uw.APP)
        real, n = updater.write_mark, []

        def mark(*a, **k):      # the first note is written; the "going back" one finds the disk full
            n.append(1)
            if len(n) > 1:
                raise OSError(28, "No space left on device")
            return real(*a, **k)
        with mock.patch.object(updater, "write_mark", mark):
            res = self.apply("0.9.0", {base})
        self.assertEqual((res["outcome"], res["back_ok"]), ("rolled_back", True))
        self.assertIn("OSError", res["mark_error"])
        self.assertEqual((self.sc.state, self.sc.exe), ("RUNNING", base))

    def test_full_disk_recording_a_good_switch_still_reports_it(self):
        new = add_version(self.inst, "0.9.0")
        with mock.patch.object(uw, "write_state", side_effect=OSError(28, "No space left on device")):
            res = self.apply("0.9.0", {new})
        self.assertEqual((res["outcome"], self.sc.exe), ("updated", new))
        self.assertIn("OSError", res["state_error"])
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertTrue(os.path.isfile(os.path.join(self.ddir, updater.RESULT)))

    def test_result_written_before_the_task_is_removed(self):
        new = add_version(self.inst, "0.9.0")
        seen = []
        real = self.sc.run

        def run(args, check=True):
            if args[:2] == ["schtasks.exe", "/Delete"]:
                seen.append(os.path.isfile(os.path.join(self.ddir, updater.RESULT)))
            return real(args, check)
        self.sc.run = run
        self.apply("0.9.0", {new})
        self.assertEqual(seen, [True])

    def test_missing_version(self):
        res = self.apply("0.9.0", set())
        self.assertEqual(res["outcome"], "not_started")
        self.assertIn("isn't ready", res["reason"])


class PowerCut(BaseException):
    """The switch's process ends here, as in a power cut: nothing after this line of the switch runs."""


class ResumeTest(unittest.TestCase):
    """A switch cut off half-way: the task runs again at the next start of Windows and finishes it."""

    def setUp(self):
        self.inst = make_install(tempfile.mkdtemp())
        self.ddir = tempfile.mkdtemp()
        self.base = os.path.join(self.inst, uw.APP)
        self.sc = FakeSC(self.base)

    def apply(self, ver, healthy, cut=None):
        def check(d, w):
            if cut and cut(self.sc.exe):
                raise PowerCut
            return (self.sc.exe in healthy), "didn't answer"
        return uw.apply(self.inst, ver, self.ddir, runner=self.sc, check=check, wait=1, alive_=lambda p: False)

    def cut_off(self, ver, at):
        with self.assertRaises(PowerCut):
            self.apply(ver, set(), cut=at)
        self.assertIsNotNone(updater.read_mark(self.ddir))
        self.sc.calls.clear()

    def result(self):
        with open(os.path.join(self.ddir, updater.RESULT)) as f:
            return json.load(f)

    def test_the_task_also_runs_at_every_start_of_windows(self):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(uw.task_xml("x.exe", "0.9.0", "D").split("?>", 1)[1])
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root.find(".//t:Triggers/t:BootTrigger/t:Enabled", ns).text, "true")

    def test_file_is_there_only_while_switching(self):
        new = add_version(self.inst, "0.9.0")
        seen = []
        self.apply("0.9.0", {new}, cut=lambda exe: seen.append(updater.read_mark(self.ddir)) and False)
        app, info = seen[0]
        self.assertEqual((app, info["to"], info["from"], info["state"]), (self.base, "0.9.0", uw.BASE, {}))
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_cut_during_the_check_of_a_broken_version_goes_back_at_the_next_start(self):
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        self.assertEqual(self.sc.exe, new)                     # Windows starts the broken version at boot
        self.assertEqual(self.sc.failure[self.sc.failure.index("command=") + 1].split('"')[1], self.base)
        res = self.apply("0.9.0", {self.base})
        self.assertEqual(self.sc.failure[3:], uw.service.WIN_FAILURE)
        self.assertEqual((res["outcome"], res["resumed"], res["back_ok"]), ("rolled_back", 1, True))
        self.assertEqual(self.sc.exe, self.base)
        self.assertFalse(os.path.exists(os.path.join(self.inst, "versions", "0.9.0")))
        self.assertEqual(uw.read_state(self.inst), {})
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)
        self.assertEqual(self.result()["outcome"], "rolled_back")
        self.assertIn("cut off", updater.message(res))
        self.assertNotIn("db_copy", res)                       # copied once, before the first try

    def test_full_disk_on_a_resumed_switch_still_checks_or_goes_back(self):
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        with mock.patch.object(updater, "write_mark", side_effect=OSError(28, "No space left on device")):
            res = self.apply("0.9.0", {self.base})       # the new version is broken: never left running unchecked
        self.assertEqual((res["outcome"], res["back_ok"], self.sc.exe), ("rolled_back", True, self.base))
        self.assertIn("OSError", res["mark_error"])

    def test_cut_during_the_check_of_a_good_version_is_finished(self):
        v9 = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {v9})
        v10 = add_version(self.inst, "0.10.0")
        self.cut_off("0.10.0", at=lambda exe: exe == v10)
        res = self.apply("0.10.0", {v10})
        self.assertEqual((res["outcome"], res["from"], res["resumed"]), ("updated", "0.9.0", 1))
        self.assertEqual(uw.read_state(self.inst), {"current": "0.10.0", "previous": "0.9.0"})
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_resumed_switch_that_fails_points_the_tray_and_shortcut_back(self):
        """Cut after a passed check had pointed the tray and the shortcut at the new version; the redo fails: they
        point at the old version again before its folder goes (review, Oct 10)."""
        v9 = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {v9})
        v10 = add_version(self.inst, "0.10.0")
        pointed = []

        def cut_after(inst, ver):
            pointed.append(ver)
            raise PowerCut
        with self.assertRaises(PowerCut):
            uw.apply(self.inst, "0.10.0", self.ddir, runner=self.sc, check=lambda d, w: (True, ""), wait=1,
                     alive_=lambda p: False, after=cut_after)
        res = uw.apply(self.inst, "0.10.0", self.ddir, runner=self.sc,
                       check=lambda d, w: (self.sc.exe == v9, "didn't answer"), wait=1, alive_=lambda p: False,
                       after=lambda inst, ver: pointed.append(ver))
        self.assertEqual((res["outcome"], res["resumed"], self.sc.exe), ("rolled_back", 1, v9))
        self.assertEqual(pointed, ["0.10.0", "0.9.0"])
        self.assertNotIn("after_error", res)

    def test_resumed_switch_that_fails_puts_the_recorded_versions_back(self):
        """Cut after state.json already named the new version; the redo fails: state.json is as before."""
        v9 = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {v9})
        v10 = add_version(self.inst, "0.10.0")
        self.cut_off("0.10.0", at=lambda exe: exe == v10)
        uw.write_state(self.inst, "0.10.0", "0.9.0")
        res = self.apply("0.10.0", {v9})
        self.assertEqual((res["outcome"], self.sc.exe), ("rolled_back", v9))
        self.assertEqual(uw.read_state(self.inst), {"current": "0.9.0", "previous": uw.BASE})

    def test_cut_while_going_back_after_the_folder_was_removed(self):
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        uw.shutil.rmtree(os.path.dirname(new))                 # going back had got this far
        res = self.apply("0.9.0", {self.base})
        self.assertEqual((res["outcome"], res["back_ok"], self.sc.exe), ("rolled_back", True, self.base))
        self.assertIn("cut off while going back", res["reason"])
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_finished_switch_whose_task_was_left_does_nothing_at_the_next_start(self):
        new = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {new})
        os.remove(os.path.join(self.ddir, updater.RESULT))     # the dashboard took it in
        self.sc.calls.clear()
        res = self.apply("0.9.0", {new})
        self.assertEqual(res["outcome"], "finished_before")
        self.assertEqual(self.sc.exe, new)
        self.assertNotIn(["sc.exe", "stop", "GorillaWarden"], self.sc.calls)
        self.assertFalse(os.path.exists(os.path.join(self.ddir, updater.RESULT)))      # no line, no alert
        self.assertIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)

    def test_cut_after_the_result_was_written(self):
        new = add_version(self.inst, "0.9.0")
        self.apply("0.9.0", {new})
        updater.write_mark(self.ddir, self.base, {"to": "0.9.0", "from": uw.BASE, "state": {}})
        self.sc.calls.clear()
        res = self.apply("0.9.0", {new})
        self.assertEqual(res["outcome"], "finished_before")
        self.assertNotIn(["sc.exe", "stop", "GorillaWarden"], self.sc.calls)
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_installed_again_since_is_left_alone(self):
        new = add_version(self.inst, "0.9.0")
        other = add_version(self.inst, "0.8.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        self.sc.exe = other                                    # someone installed another version since
        res = self.apply("0.9.0", {new})
        self.assertEqual((res["outcome"], self.sc.exe), ("stale", other))
        self.assertEqual(self.sc.failure[3:], uw.service.WIN_FAILURE)
        self.assertIsNone(updater.read_mark(self.ddir))
        self.assertTrue(os.path.isdir(os.path.dirname(new)))

    def test_another_versions_file_is_dropped(self):
        updater.write_mark(self.ddir, self.base, {"to": "0.8.0", "from": uw.BASE, "state": {}})
        new = add_version(self.inst, "0.9.0")
        res = self.apply("0.9.0", {new})
        self.assertEqual((res["outcome"], res.get("resumed")), ("updated", None))
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_another_versions_file_dropped_before_a_failed_start_puts_the_usual_actions_back(self):
        updater.write_mark(self.ddir, self.base, {"to": "0.8.0", "from": uw.BASE, "state": {}})
        self.sc.failure = ["sc.exe", "failure", "GorillaWarden", "actions=", "run/5000"]     # that switch's
        res = self.apply("0.9.0", set())                                                 # 0.9.0 isn't there
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.sc.failure[3:], uw.service.WIN_FAILURE)

    def test_gives_up_after_too_many_tries(self):
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        for _ in range(updater.MAX_RESUMES):
            with self.assertRaises(PowerCut):
                self.apply("0.9.0", set(), cut=lambda exe: exe == new)
        updater.write_result(self.ddir, {"to": "0.9.0", "outcome": "not_started", "reason": "disk full",
                                         "started": time.time()})
        res = self.apply("0.9.0", {self.base})
        self.assertEqual(res["outcome"], "gave_up")
        self.assertIsNone(updater.read_mark(self.ddir))
        # said on the dashboard, not silent: the service may be left on the unchecked new version (review Nov 18)
        with open(os.path.join(self.ddir, updater.RESULT), encoding="utf-8") as f:
            told = json.load(f)
        self.assertEqual((told["outcome"], told["to"], told.get("reason")), ("gave_up", "0.9.0", "disk full"))
        self.assertIn("couldn't be finished", updater.message(told))

    def test_busy_resume_waits_then_keeps_the_task_for_the_next_start(self):
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        lock = os.path.join(self.inst, "versions", ".lock")
        os.mkdir(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{os.getppid()}\n")                       # a live process holds it
        sleeps = []
        self.sc.sleep = sleeps.append
        res = self.apply("0.9.0", {self.base})
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(sleeps, [updater.BUSY_RETRY_S] * (uw.BUSY_TRIES - 1))
        self.assertIsNotNone(updater.read_mark(self.ddir))
        self.assertNotIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)
        uw.shutil.rmtree(lock)
        self.assertEqual(self.apply("0.9.0", {self.base})["outcome"], "rolled_back")

    def test_busy_new_switch_doesnt_wait(self):
        add_version(self.inst, "0.9.0")
        lock = os.path.join(self.inst, "versions", ".lock")
        os.mkdir(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(f"{os.getppid()}\n")
        sleeps = []
        self.sc.sleep = sleeps.append
        res = self.apply("0.9.0", set())
        self.assertEqual((res["outcome"], sleeps), ("not_started", []))
        self.assertIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)

    def test_cut_while_checking_the_old_version_on_the_way_back_never_runs_the_new_one_again(self):
        new = add_version(self.inst, "0.9.0")
        with self.assertRaises(PowerCut):        # new fails its check; cut during the old version's check
            self.apply("0.9.0", set(), cut=lambda exe: exe == self.base)
        self.assertTrue(updater.read_mark(self.ddir)[1]["going_back"])
        self.assertTrue(os.path.isfile(new))
        self.sc.calls.clear()
        res = self.apply("0.9.0", {self.base, new})
        configs = [c for c in self.sc.calls if c[:2] == ["sc.exe", "config"]]
        self.assertTrue(configs and all(new not in " ".join(c) for c in configs))
        self.assertEqual((res["outcome"], res["back_ok"], self.sc.exe), ("rolled_back", True, self.base))
        self.assertEqual(res["reason"], "didn't answer")                   # why it was going back
        self.assertFalse(os.path.exists(os.path.dirname(new)))
        self.assertIsNone(updater.read_mark(self.ddir))

    def test_service_that_wont_stop_at_start_up_keeps_the_switch_for_later(self):
        """At a start of Windows the service can be starting (the broken version, again and again): a resume that
        can't stop it changes nothing, keeps the file and the task, and a later run finishes it."""
        new = add_version(self.inst, "0.9.0")
        self.cut_off("0.9.0", at=lambda exe: exe == new)
        real = self.sc.run

        def refuse(args, check=True):
            if args[:2] == ["sc.exe", "stop"]:
                self.sc.calls.append(args)
                return subprocess.CompletedProcess(args, 1061, "", "")
            return real(args, check)
        self.sc.run = refuse
        res = self.apply("0.9.0", {self.base})
        self.assertEqual(res["outcome"], "not_started")
        self.assertEqual(self.sc.exe, new)
        self.assertIsNotNone(updater.read_mark(self.ddir))
        self.assertEqual(updater.read_mark(self.ddir)[1]["resumes"], 0)       # tries that changed nothing don't count
        self.assertNotIn(["schtasks.exe", "/Delete", "/TN", uw.TASK, "/F"], self.sc.calls)
        self.sc.run = real
        res = self.apply("0.9.0", {self.base})
        self.assertEqual((res["outcome"], self.sc.exe), ("rolled_back", self.base))
        self.assertIsNone(updater.read_mark(self.ddir))


    @unittest.skipUnless(os.name == "nt", "Windows boot time")
    def test_boot_time_on_windows(self):
        import time
        self.assertTrue(0 < updater.booted_at() < time.time())


class StopTest(unittest.TestCase):
    def test_stop_is_sent_again_while_the_service_is_starting(self):
        sc = FakeSC("x.exe")
        sc.state = "START_PENDING"
        real, refused = sc.run, []

        def run(args, check=True):
            if args[:2] == ["sc.exe", "stop"] and not refused:
                refused.append(args)
                sc.calls.append(args)
                sc.state = "RUNNING"
                return subprocess.CompletedProcess(args, 1061, "", "")
            return real(args, check)
        sc.run = run
        self.assertTrue(uw.stop(sc, wait=5, alive_=lambda p: False))
        self.assertEqual(sum(c[:2] == ["sc.exe", "stop"] for c in sc.calls), 2)


class AliveTest(unittest.TestCase):
    def test_lock_never_uses_os_kill_on_windows(self):
        with mock.patch.object(updater.os, "name", "nt"), mock.patch.object(uw, "alive", return_value=True) as a, \
                mock.patch.object(updater.os, "kill", side_effect=AssertionError("os.kill on Windows")):
            self.assertTrue(updater._alive(1234))
        a.assert_called_once_with(1234)


if __name__ == "__main__":
    unittest.main()


class BackCheckTest(unittest.TestCase):
    def test_rollback_checks_the_old_version_without_deep(self):
        inst = make_install(tempfile.mkdtemp())
        add_version(inst, "0.9.0")
        sc = FakeSC(os.path.join(inst, uw.APP))
        seen = []

        def check(d, w, deep=False, tolerate=frozenset()):
            seen.append((sc.exe.endswith(os.path.join("0.9.0", uw.APP)), deep, set(tolerate)))
            return (not seen[-1][0]), "no"
        with mock.patch.object(uw.service, "check", check), \
                mock.patch.object(uw.service, "deep_failures", return_value={"keys"}):
            res = uw.apply(inst, "0.9.0", tempfile.mkdtemp(), runner=sc, wait=1, alive_=lambda p: False)
        self.assertEqual(res["outcome"], "rolled_back")
        self.assertTrue(res["back_ok"])
        self.assertEqual(seen, [(True, True, {"keys"}), (False, False, set())])


from gw import updater as gw_updater  # noqa: E402


class ToleratedOnResumeTest(unittest.TestCase):
    """Review Nov 18: the deep check's "already failing" list is taken before the switch, kept in its file, and a
    resume uses that, never what answers after the cut (maybe the unchecked new version)."""
    def run_apply(self, mark=None):
        inst = make_install(tempfile.mkdtemp())
        add_version(inst, "0.9.0")
        ddir = tempfile.mkdtemp()
        sc = FakeSC(os.path.join(inst, uw.APP))
        if mark is not None:
            gw_updater.write_mark(ddir, os.path.join(inst, uw.APP), dict({"to": "0.9.0", "from": uw.BASE, "pid": None}, **mark))
        told, marks = [], []
        real = gw_updater.write_mark

        def check(d, w, deep=False, tolerate=frozenset()):
            told.append((deep, set(tolerate)))
            return True, "ok"
        with mock.patch.object(uw.service, "check", check), \
                mock.patch.object(uw.service, "deep_failures", return_value={"keys", "everything"}), \
                mock.patch.object(gw_updater, "write_mark", side_effect=lambda d, a, i: marks.append(i) or real(d, a, i)):
            res = uw.apply(inst, "0.9.0", ddir, runner=sc, wait=1, alive_=lambda p: False)
        return res, told, marks

    def test_a_first_switch_asks_and_keeps_the_list(self):
        res, told, marks = self.run_apply()
        self.assertEqual(told[0], (True, {"keys", "everything"}))
        self.assertEqual(marks[0]["tolerate"], ["everything", "keys"])

    def test_a_resume_uses_the_kept_list(self):
        res, told, marks = self.run_apply({"tolerate": ["keys"]})
        self.assertEqual(res.get("resumed"), 1, res)
        self.assertEqual(told[0], (True, {"keys"}))
        self.assertEqual(marks[0]["tolerate"], ["keys"])

    def test_a_resume_of_a_file_without_the_list_tolerates_nothing(self):
        res, told, _ = self.run_apply({})
        self.assertEqual(told[0], (True, set()))


class InstallTest(unittest.IsolatedAsyncioTestCase):
    """Download -> unpack -> scheduled task, with the daily check's choice (gw/updater.py pick) mocked."""

    def setUp(self):
        self.inst = make_install(tempfile.mkdtemp())
        self.exe = os.path.join(self.inst, uw.APP)
        self.sc = FakeSC(self.exe)
        self.zip = os.path.join(tempfile.mkdtemp(), "u.zip")
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("gorilla-warden/gorilla-warden.exe", "x")
            z.writestr("gorilla-warden/_internal/a.dll", "x")
        self.reg = mock.Mock()

    async def download(self, url, dest, sha):
        import shutil
        shutil.copy(self.zip, dest)

    async def go(self, run=lambda *a, **k: subprocess.CompletedProcess(a, 0), wait_quiet=None):
        with mock.patch.object(uw, "ENABLED", True), mock.patch.object(uw.os, "name", "nt"), \
                mock.patch.object(updater, "pick", return_value=("0.9.0", {"url": "u", "sha256": "s"})), \
                mock.patch.object(uw.service, "installed_data_dir", return_value=tempfile.mkdtemp()):
            return await uw.maybe_install(self.reg, "id", exe=self.exe, runner=self.sc, run=run,
                                          download=self.download, wait_quiet=wait_quiet)

    async def test_unpacks_and_starts_the_task(self):
        self.assertEqual(await self.go(), "switching to 0.9.0")
        self.assertTrue(os.path.isfile(os.path.join(self.inst, "versions", "0.9.0", uw.APP)))
        self.assertTrue(os.path.isfile(os.path.join(self.inst, "versions", "0.9.0", "_internal", "a.dll")))
        self.assertEqual([c[:2] for c in self.sc.calls if c[0] == "schtasks.exe"],
                         [["schtasks.exe", "/Create"], ["schtasks.exe", "/Run"]])
        self.assertEqual([f for f in os.listdir(os.path.join(self.inst, "versions")) if f.startswith(".")], [])

    async def test_quiet_check_comes_after_the_unpack_and_before_the_task(self):
        """A request that started during the download is not cut: the dashboard's wait comes just before the
        switch's scheduled task (gw/updater.py fetch_and_launch)."""
        seen = []

        async def wait_quiet():
            seen.append((os.path.isfile(os.path.join(self.inst, "versions", "0.9.0", uw.APP)),
                         any(c[0] == "schtasks.exe" for c in self.sc.calls)))
        self.assertEqual(await self.go(wait_quiet=wait_quiet), "switching to 0.9.0")
        self.assertEqual(seen, [(True, False)])

    async def test_app_that_doesnt_start_isnt_installed(self):
        with self.assertRaisesRegex(UpdateError, "doesn't start"):
            await self.go(run=lambda *a, **k: subprocess.CompletedProcess(a, 1))
        self.assertEqual(os.listdir(os.path.join(self.inst, "versions")), [])
        self.assertFalse(any(c[0] == "schtasks.exe" for c in self.sc.calls))

    async def test_on_since_the_vm_test_and_only_on_windows(self):
        self.assertTrue(uw.ENABLED)
        with mock.patch("gw.updater.arch", lambda: "x86_64"):
            with mock.patch.object(uw.os, "name", "posix"):
                self.assertIsNone(uw.download_name())
            with mock.patch.object(uw.os, "name", "nt"):
                self.assertEqual(uw.download_name(), "windows-x86_64")

    async def test_service_runs_another_copy(self):
        self.sc.exe = r"C:\elsewhere\gorilla-warden.exe"
        self.assertIsNone(await self.go())


class ResultFolderTest(unittest.TestCase):
    def test_dashboard_looks_for_the_outcome_in_the_windows_service_folder(self):
        """The dashboard takes a switch's outcome from the service's data folder; on Windows that's the one in
        sc.exe's command line, not the Linux unit's (found by the Windows VM test: a rolled-back version would never
        have been put on the never-again list)."""
        seen = []
        with mock.patch.object(updater.os, "name", "nt"), \
                mock.patch("gw.service.installed_data_dir", lambda plat=None, **k: seen.append(plat) or "D"):
            self.assertEqual(updater.service_data_dir(), "D")
        self.assertEqual(seen, ["windows"])


class DurableTest(unittest.TestCase):
    """What a power cut soon after must not lose (the Windows VM lost all three before these were added)."""

    def test_state_json_is_synced(self):
        inst = make_install(tempfile.mkdtemp())
        with mock.patch.object(uw.os, "fsync") as fs:
            uw.write_state(inst, "0.9.0", uw.BASE)
        self.assertTrue(fs.called)
        self.assertEqual(uw.read_state(inst), {"current": "0.9.0", "previous": uw.BASE})

    def test_registry_flushed_after_the_switch_and_after_the_task_is_removed(self):
        inst, ddir = make_install(tempfile.mkdtemp()), tempfile.mkdtemp()
        new = add_version(inst, "0.9.0")
        sc = FakeSC(os.path.join(inst, uw.APP))
        order = []
        real = sc.run
        sc.run = lambda args, check=True: (order.append(args[1]), real(args, check))[1]
        with mock.patch.object(uw, "flush_registry", lambda: order.append("flush")):
            uw.apply(inst, "0.9.0", ddir, runner=sc, check=lambda d, w: (sc.exe == new, ""), wait=1,
                     alive_=lambda p: False)
        self.assertEqual(order[-3:], ["flush", "/Delete", "flush"])

    def test_unpacked_files_are_synced_before_the_switch(self):
        d = tempfile.mkdtemp()
        for n in ("a.exe", "b.dll"):
            with open(os.path.join(d, n), "wb") as f:
                f.write(b"x")
        with mock.patch.object(updater.os, "fsync") as fs:
            updater.sync_tree(d)
        self.assertEqual(fs.call_count, 2)

    def test_task_on_disk_before_it_runs(self):
        order = []
        sc = mock.Mock()
        sc.run.side_effect = lambda c, check=True: (order.append(c[1]), subprocess.CompletedProcess(c, 0, "", ""))[1]
        with mock.patch.object(uw, "flush_registry", lambda: order.append("flush")), \
                mock.patch.object(uw, "sync_task_file", lambda: order.append("sync")):
            uw.launch(sc, "x.exe", "0.9.0", tempfile.mkdtemp())
        self.assertEqual(order, ["/Create", "flush", "sync", "/Run"])

    def test_mark_replaced_durably(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(updater, "replace_durable", wraps=updater.replace_durable) as rd:
            updater.write_mark(d, "app", {"to": "0.9.0"})
        self.assertTrue(rd.called)
        self.assertEqual(updater.read_mark(d), ("app", {"to": "0.9.0"}))


class ShortcutTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.link = os.path.join(self.d, "Gorilla Warden.lnk")
        self.calls = []

    def run_(self, code=0):
        def run(cmd, **kw):
            self.calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, code, "", "")
        return run

    def test_missing_shortcut_stays_missing(self):
        uw.point_shortcut(self.link, r"C:\x\tray.exe", self.run_())
        self.assertEqual(self.calls, [])

    def test_paths_go_through_the_environment(self):
        open(self.link, "wb").close()
        target = r"C:\Program Files\Gorilla Warden\versions\1.2'3\gorilla-warden-tray.exe"
        uw.point_shortcut(self.link, target, self.run_())
        (cmd, kw), = self.calls
        self.assertEqual(cmd[0], "powershell.exe")
        self.assertNotIn(target, " ".join(cmd))
        self.assertNotIn(self.link, " ".join(cmd))
        self.assertEqual((kw["env"]["GW_LINK"], kw["env"]["GW_TARGET"]), (self.link, target))

    def test_failure_is_an_error(self):
        open(self.link, "wb").close()
        with self.assertRaises(OSError):
            uw.point_shortcut(self.link, r"C:\x\tray.exe", self.run_(1))

    def test_link_is_the_installers_all_users_one(self):
        with mock.patch.dict(os.environ, {"ProgramData": r"D:\PD"}):
            self.assertTrue(uw.start_menu_link().replace("\\", "/").endswith(
                "Microsoft/Windows/Start Menu/Programs/Gorilla Warden/Gorilla Warden.lnk"))
