# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Automatic updates for the Windows installer (docs/design-windows-updater.md). The Linux one-line install's
updater is gw/updater.py; this module holds what differs on Windows and reuses the rest:

  - layout: the installer's folder ($INSTDIR, the "base" copy) with updates side by side in $INSTDIR\\versions\\<ver>;
  - the pointer is the service's own command line (sc.exe config binPath=), recorded in versions\\state.json;
  - the switch runs as a one-time scheduled task as SYSTEM, outside the service's job object (gw/app.py kills
    everything the service started when it stops);
  - process checks never use os.kill, which on Windows ends the process.

Everything that runs a command takes a runner (gw/service.py Runner), so tests record the calls.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import zipfile

from . import service
from .updater import UpdateError, replace_durable

APP = "gorilla-warden.exe"
TRAY = "gorilla-warden-tray.exe"
BASE = "base"                       # $INSTDIR itself, as the installer put it
TASK = "Gorilla Warden update"
STOP_WAIT_S = 30.0

def alive(pid: int) -> bool:
    """Is process pid running? OpenProcess + GetExitCodeProcess (os.kill(pid, 0) would end it on Windows)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5           # access denied: it exists
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return True
        return code.value == 259                      # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


# ------------------------------------------------------------------ where things are
def version_dir(inst: str, ver: str) -> str:
    return inst if ver == BASE else os.path.join(inst, "versions", ver)


def copy_version(inst: str, ver: str) -> str | None:
    """The version number of an installed copy, from its VERSION file ("0.6.4 (abc1234)" -> "0.6.4"). The
    installer's own copy is named BASE, which is no version a person knows; None if it can't be read."""
    from .updatecheck import _VERSION
    try:
        with open(os.path.join(version_dir(inst, ver), "_internal", "VERSION"), encoding="utf-8") as f:
            v = (f.read().split() or [""])[0]
    except OSError:
        return None
    return v if _VERSION.fullmatch(v) else None


def app_path(inst: str, ver: str) -> str:
    return os.path.join(version_dir(inst, ver), APP)


def same_install(exe: str, running: str) -> bool:
    """Is exe one of the running program's install (its base copy or a version under it)? Where the running program
    isn't an installed copy (from source), only itself."""
    mine, other = layout(running), layout(exe)
    if mine is None:
        return os.path.normcase(os.path.abspath(exe)) == os.path.normcase(os.path.abspath(running))
    return other is not None and os.path.normcase(other[0]) == os.path.normcase(mine[0])


def layout(exe: str) -> tuple[str, str] | None:
    """(INSTDIR, version name) when exe is the installer's copy (BASE) or one under INSTDIR\\versions; else None."""
    exe = os.path.abspath(exe)
    if os.path.basename(exe).lower() != APP:
        return None
    d = os.path.dirname(exe)
    parent = os.path.dirname(d)
    if os.path.basename(parent).lower() == "versions":
        inst = os.path.dirname(parent)
        if os.path.isfile(os.path.join(inst, "uninstall.exe")):
            return inst, os.path.basename(d)
        return None
    if os.path.isfile(os.path.join(d, "uninstall.exe")):     # the installer writes it next to the app
        return d, BASE
    return None


def read_state(inst: str) -> dict:
    try:
        with open(os.path.join(inst, "versions", "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(inst: str, current: str, previous: str | None) -> None:
    path = os.path.join(inst, "versions", "state.json")
    tmp = path + f".{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"current": current, "previous": previous}, f)
        f.flush()
        os.fsync(f.fileno())        # a power cut moments later left it zero-filled on the VM
    replace_durable(tmp, path)


def flush_registry() -> None:
    """Windows writes registry changes to disk lazily: on the VM a power cut ~30 s after a switch lost the service's
    new command line, the tray's Run value and the task's removal (the task came back and ran its switch again).
    So a finished switch flushes the hives it changed (services, Run, uninstall entry, scheduled tasks)."""
    try:
        import winreg
    except ImportError:         # not Windows
        return
    for sub in ("SYSTEM", "SOFTWARE"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub) as k:
                winreg.FlushKey(k)
        except OSError:
            pass

# ------------------------------------------------------------------ the service's command line
def bin_path(exe: str, ddir: str) -> str:
    return subprocess.list2cmdline([exe, "--windows-service", "--data-dir", ddir])


def service_exe(runner) -> str | None:
    """The exe the service runs (its command line: registry ImagePath, else sc.exe qc BINARY_PATH_NAME)."""
    v = service.win_command_line(runner)
    if not v:
        return None
    if v.startswith('"'):
        return v[1:].split('"', 1)[0]
    return v.split(" --", 1)[0].strip()


def _query(runner) -> tuple[str, int | None]:
    """(state, pid) from sc.exe queryex."""
    out = runner.run(["sc.exe", "queryex", service.WIN_NAME], check=False).stdout or ""
    state = next((s for s in ("STOP_PENDING", "START_PENDING", "STOPPED", "RUNNING") if s in out), "UNKNOWN")
    pid = None
    for line in out.splitlines():
        k, _, v = line.partition(":")
        if k.strip() == "PID":
            try:
                pid = int(v.strip()) or None
            except ValueError:
                pass
    return state, pid


def stop(runner, wait: float = STOP_WAIT_S, alive_=None) -> bool:
    """Stop the service and wait until its process is gone too (STOPPED is reported when the service's main
    function returns, before the process and its job's children have exited and let go of ports and files).
    Returns False if it didn't stop in time. A service still starting refuses the stop (1061, e.g. at boot, when
    Windows has just started it or its restart-on-failure has), so the stop is sent again every 2 s while it's
    starting or running."""
    alive_ = alive_ or alive
    _, pid = _query(runner)
    runner.run(["sc.exe", "stop", service.WIN_NAME], check=False)
    for i in range(int(wait / 0.5)):
        state, now = _query(runner)
        if state == "STOPPED" and not (pid and alive_(pid)):
            return True
        if state in ("START_PENDING", "RUNNING"):
            pid = now or pid
            if i % 4 == 3:
                runner.run(["sc.exe", "stop", service.WIN_NAME], check=False)
        runner.sleep(0.5)
    return False


def start(runner) -> None:
    r = runner.run(["sc.exe", "start", service.WIN_NAME], check=False)
    # 1056: already running. Windows' restart-on-failure can start it between our stop and start; the health
    # check that follows says whether it's the right version answering.
    if r.returncode not in (0, 1056):
        raise UpdateError(f"Gorilla Warden didn't start\nAdvanced: {(r.stderr or r.stdout or '').strip()[:200]}")


def point_service(runner, exe: str, ddir: str) -> None:
    runner.run(["sc.exe", "config", service.WIN_NAME, "binPath=", bin_path(exe, ddir)])


# ------------------------------------------------------------------ unpack
def safe_extract(archive: str, stage: str) -> None:
    """Unzip into stage; refuse any member that would land outside it (.., drive letters, absolute paths)."""
    root = os.path.abspath(stage)
    with zipfile.ZipFile(archive) as z:
        for m in z.infolist():
            name = m.filename.replace("\\", "/")
            if name.startswith("/") or ":" in name or ".." in name.split("/"):
                raise UpdateError("the update contains a file outside its own folder, so it wasn't installed")
            dest = os.path.abspath(os.path.join(root, *name.split("/")))
            if os.path.commonpath([root, dest]) != root:
                raise UpdateError("the update contains a file outside its own folder, so it wasn't installed")
        z.extractall(root)


# ------------------------------------------------------------------ the scheduled task that runs the switch
def task_xml(exe: str, ver: str, ddir: str) -> str:
    """A one-time task as SYSTEM. From XML, not /TR: no 261-character command limit, and no default power
    conditions (a task made with /Create alone doesn't start on battery and is killed when the laptop is
    unplugged, which could stop it half-way through a switch). Started with /Run; never runs twice at once.
    It also runs at every start of Windows until it removes itself, so a switch cut off by a power cut or a restart
    is finished then by the old (known good) version: apply() finds update-switch and does it again."""
    from xml.sax.saxutils import escape
    args = subprocess.list2cmdline(["update", "apply", "--to", ver, "--data-dir", ddir])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Gorilla Warden: switch to version {escape(ver)} (removes itself)</Description></RegistrationInfo>
  <Principals><Principal id="System"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
  </Settings>
  <Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>
  <Actions Context="System"><Exec><Command>{escape(exe)}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""


def task_commands(xml_path: str) -> list[list[str]]:
    return [["schtasks.exe", "/Create", "/TN", TASK, "/XML", xml_path, "/F"],
            ["schtasks.exe", "/Run", "/TN", TASK]]


def launch(runner, exe: str, ver: str, ddir: str) -> None:
    """Start `update apply` with the running (known good) exe, outside the service's job object."""
    try:
        fd, xml_path = tempfile.mkstemp(prefix="gw-update-", suffix=".xml", dir=ddir)
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(task_xml(exe, ver, ddir))
    except OSError as e:
        raise UpdateError(f"couldn't start the switch to the new version\nAdvanced: {type(e).__name__}") from None
    try:
        for c in task_commands(xml_path):
            r = runner.run(c, check=False)
            if r.returncode != 0:
                raise UpdateError("couldn't start the switch to the new version: "
                                  + ((r.stderr or r.stdout or "").strip().splitlines() or ["schtasks failed"])[-1][:200])
            if "/Create" in c:      # on disk before the switch starts, or a power cut takes its boot trigger too
                flush_registry()
                sync_task_file()
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass


def sync_task_file() -> None:
    """Task Scheduler keeps a task in the registry and as a file in System32\\Tasks; both must be on disk (on the VM
    a power cut 2 s after /Create lost the task although the registry had been flushed)."""
    path = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "Tasks", TASK)
    try:
        with open(path, "r+b") as f:
            os.fsync(f.fileno())
    except OSError:
        pass


def remove_task(runner) -> None:
    runner.run(["schtasks.exe", "/Delete", "/TN", TASK, "/F"], check=False)


def task_exists(runner) -> bool:
    return runner.run(["schtasks.exe", "/Query", "/TN", TASK], check=False).returncode == 0


def scheduler_running(runner) -> bool:
    r = runner.run(["sc.exe", "query", "Schedule"], check=False)
    return r.returncode == 0 and "RUNNING" in (r.stdout or "")


SCHEDULER_WAIT = (120.0, 5.0)       # at a start of Windows, Task Scheduler can come up after the service: wait, every


def resume_at_start(ddir: str, runner=None, alive_=None, booted=None) -> str:
    """The dashboard, at its start: a switch was cut off (update-switch is there) but its task is gone, so nothing
    would finish it at this start of Windows. On the VM a power cut seconds after /Create lost the task's registry
    entry along with the service's new command line, so the old version is running here: register the task again
    and run it (the old version's exe from the file). apply() counts resumes, so this can't loop. Nothing is done
    while the switch that wrote the file is still running (this boot, its pid alive: a switch run by hand has no
    task), or before Task Scheduler answers (a failed query isn't a missing task). Returns what it did (for tests
    and the service log)."""
    from . import updater
    runner = runner or service.Runner()
    mark = updater.read_mark(ddir)
    if not mark:
        return "none"
    app, info = mark
    pid = info.get("pid")
    if (isinstance(pid, int) and (info.get("started") or 0) >= (booted or updater.booted_at)() - 5
            and (alive_ or alive)(pid)):
        return "running"        # its own switch (pids from before this boot don't count)
    span, every = SCHEDULER_WAIT
    for _ in range(int(span / every)):
        if scheduler_running(runner):
            break
        runner.sleep(every)
    else:
        return "scheduler not running"
    if task_exists(runner):
        return "task"           # its boot run (or a live switch) finishes it
    if not updater.read_mark(ddir):
        return "none"           # the task's boot run finished it meanwhile and removed itself (a new run would
                                # take the switch for a new one: "isn't ready", or the failed version again)
    import sys
    if not os.path.isfile(app) or not same_install(app, sys.executable):
        app = sys.executable    # the mark names the switch's exe; this one runs it as SYSTEM, so only from this install
    try:
        launch(runner, app, info["to"], ddir)
    except UpdateError as e:
        return f"failed ({e})"
    return "started"


# ------------------------------------------------------------------ while a switch runs: Windows itself resumes it
def resume_on_failure(runner, old_exe: str, ddir: str) -> None:
    """While a switch runs, the service's failure actions run the old (known good) version's `update resume`
    instead of restarting the service. They live in the service's registry key next to its command line and are
    flushed before the command line changes, so a power cut can't keep the new command line without them. On the
    VM a cut lost the task's registry entry while HKLM\\SOFTWARE had been flushed; if a cut ever kept the new
    command line but lost the task, nothing else would finish the switch. Windows only runs failure actions for a
    service that started and then ended: a new version that never connects to the service manager is a failed start
    with no recovery (VM, Oct 10), so that case is still open (docs/design-windows-updater.md)."""
    cmd = subprocess.list2cmdline([old_exe, "update", "resume", "--data-dir", ddir])
    runner.run(["sc.exe", "failure", service.WIN_NAME, "reset=", "86400",
                "actions=", "run/5000/run/5000/run/30000", "command=", cmd], check=False)
    # a new version that never starts gets no failure actions (VM, Oct 10): a service of its own, started by
    # Windows at boot, does the same then (resume_at_boot); same hive, flushed with the above
    bp = subprocess.list2cmdline([old_exe, "--windows-switch-resume", "--data-dir", ddir])
    r = runner.run(["sc.exe", "create", service.WIN_RESUME_NAME, "binPath=", bp, "start=", "auto",
                    "DisplayName=", "Gorilla Warden update switch"], check=False)
    if r.returncode == 1073:        # already there (going back after a failed check)
        runner.run(["sc.exe", "config", service.WIN_RESUME_NAME, "binPath=", bp], check=False)
    elif r.returncode:              # e.g. 1072, still marked for deletion: the failure actions above still cover
        print(f"update switch: no boot-time resume service ({r.returncode})", flush=True)    # a start-then-crash
    flush_registry()


def restart_on_failure(runner) -> None:
    """The service's usual failure actions (gw/service.py), back once the switch is over; the boot-time resume
    service goes."""
    runner.run(["sc.exe", "failure", service.WIN_NAME, *service.WIN_FAILURE], check=False)
    runner.run(["sc.exe", "delete", service.WIN_RESUME_NAME], check=False)


def resume_at_boot(ddir: str, runner=None, alive_=None, booted=None) -> str:
    """The boot-time resume service (gw/winservice.py SwitchResumeService), at a start of Windows: a switch cut off
    whose task is gone is registered and run again (resume_at_start); no switch left: the service removes itself."""
    from . import updater
    runner = runner or service.Runner()
    if not updater.read_mark(ddir):
        runner.run(["sc.exe", "delete", service.WIN_RESUME_NAME], check=False)
        return "none"
    return resume_at_start(ddir, runner, alive_=alive_, booted=booted)


def resume_by_failure(ddir: str, runner=None, alive_=None, booted=None) -> str:
    """`update resume`, run by Windows (as SYSTEM) when the service failed while resume_on_failure was in force.
    A switch cut off whose task is gone: register and run it again (resume_at_start). The switch still running (its
    check of the new version), or waiting for its task's next run or for Task Scheduler: start the service again, as
    the usual restart action would. No switch left: the usual actions back, and the restart they would have done."""
    from . import updater
    runner = runner or service.Runner()
    if not updater.read_mark(ddir):
        restart_on_failure(runner)
        flush_registry()
        runner.run(["sc.exe", "start", service.WIN_NAME], check=False)
        return "restarted"
    did = resume_at_start(ddir, runner, alive_=alive_, booted=booted)
    if did != "started":        # only a switch started just now restarts it itself; never leave the service down
        runner.run(["sc.exe", "start", service.WIN_NAME], check=False)
    return did


# ------------------------------------------------------------------ the switch
BUSY_TRIES = 6       # a resume at start-up that finds the lock taken tries again every 30 s, this often


def apply(inst: str, ver: str, ddir: str, runner=None, check=None, wait: float = 60.0, clock=time.time,
          after=None, alive_=None) -> dict:
    """Switch the service to versions\\<ver>, check it, go back if it doesn't come up. Writes and returns the
    result (same shape as gw/updater.py apply). after(inst, ver): what a good switch also updates (tray, uninstall
    entry); tests leave it out. Only a version that was started and failed is "rolled_back" (never retried);
    anything before that is "not_started" (tried again later).

    While the service is being switched, <data dir>\\update-switch (gw/updater.py MARK) records the old version and
    state.json as they were. The task runs again at the next start of Windows until it removes itself; finding that
    file then means this switch was cut off (instances of the task never overlap, and a live one holds the lock), so
    it's done again from the start: the new version, its check, going back if it doesn't answer."""
    from . import updater
    runner = runner or service.Runner()
    back_check = check or (lambda d, w: service.check(d, w))       # the old version: as before the update
    before = set()
    if check is None:       # what already failed isn't the new version's fault; finishing a switch that was cut off:
        # what was taken before it began (never asked of whatever answers now, maybe the unchecked new version)
        before = updater.kept_failures(ddir, ver)
        if before is None:
            before = service.deep_failures(ddir) or set()
        check = lambda d, w: service.check(d, w, deep=True, tolerate=before)     # noqa: E731
    res = {"to": ver, "started": clock()}
    for attempt in range(BUSY_TRIES):
        try:
            with updater.Lock(os.path.join(inst, "versions")):
                _switch(inst, ver, ddir, runner, check, back_check, wait, after, alive_, res, before)
            break
        except updater.Busy as e:
            res.update(outcome="not_started", reason=str(e))
            m = updater.read_mark(ddir)
            if not (m and m[1].get("to") == ver):
                break
            if attempt == BUSY_TRIES - 1:      # the file and the task stay: the next start of Windows tries again
                res["finished"] = clock()
                updater.write_result(ddir, res)
                return res
            runner.sleep(updater.BUSY_RETRY_S)
        except _Quiet as q:         # nothing to do, nothing to tell (but giving up is told): the task goes
            restart_on_failure(runner)
            flush_registry()
            if q.args[0] == "gave_up":      # the service may be left on the unchecked new version: said, not silent
                updater.write_result(ddir, updater.gave_up_result(q.args[1], clock(), ddir))
            updater.clear_mark(ddir)
            remove_task(runner)
            flush_registry()
            return {"to": ver, "outcome": q.args[0]}
        except UpdateError as e:
            res.update(outcome="not_started", reason=str(e))
            break
    res["finished"] = clock()
    marked = res.pop("_marked", False)
    if marked or "resumed" in res:
        restart_on_failure(runner)       # the switch is over: the version running now passed its check
    flush_registry()                     # the switch itself on disk before its file goes
    updater.write_result(ddir, res)      # before the task goes: removing it mustn't cost the result
    if marked or "resumed" in res:
        updater.clear_mark(ddir)         # after the result: a cut here leaves both, and the resume finds it done
    remove_task(runner)
    flush_registry()                     # the task's removal: it would otherwise come back after a power cut
    return res


class _Quiet(Exception):
    pass


def _switch(inst, ver, ddir, runner, check, back_check, wait, after, alive_, res, tolerate=()) -> None:
    """apply()'s work, under the lock; fills in res (res["resumed"]: finishing a switch that had been cut off)."""
    from . import updater
    mark = updater.read_mark(ddir)
    if mark and mark[1].get("to") != ver:     # another version's switch, cut off, whose task this one replaced
        updater.clear_mark(ddir)
        mark = None
        res["_marked"] = True                 # its failure actions go back to the usual ones at the end
    if mark:
        if updater._finished(ddir, ver):      # it had finished; only the file was left behind
            raise _Quiet("finished_before")
        n = int(mark[1].get("resumes") or 0) + 1
        if n > updater.MAX_RESUMES:
            raise _Quiet("gave_up", mark[1])
        res["resumed"] = n
    svc = service_exe(runner)
    lay = layout(svc) if svc else None
    if not lay or os.path.normcase(lay[0]) != os.path.normcase(inst):
        if mark:
            raise _Quiet("stale")
        raise UpdateError("the service doesn't run from this install, so nothing was changed")
    if mark:
        old, st_before = mark[1].get("from"), mark[1].get("state") or {}
        if lay[1] not in (old, ver):          # installed again since: not this switch's
            raise _Quiet("stale")
    else:
        old, st_before = lay[1], read_state(inst)
        if old == ver:                        # done before (a boot run of a task that wasn't removed)
            raise _Quiet("finished_before")
    res["from"] = old
    if old == BASE:      # what the dashboard line names: "Updated to 0.6.5 (from 0.6.4)", never "(from base)"
        res["from_version"] = copy_version(inst, old)
    new_exe, old_exe = app_path(inst, ver), app_path(inst, old or "")
    if mark and old and old != ver and os.path.isfile(old_exe) and (mark[1].get("going_back")
                                                                  or not os.path.isfile(new_exe)):
        # cut off while going back (the new version had failed its check): finish going back, never run it again
        res.update(outcome="rolled_back", reason=mark[1].get("why") or "the switch was cut off while going back")
        _go_back(inst, ver, ddir, runner, back_check, wait, alive_, res, mark[1], old_exe, st_before, after)
        return
    if not old or old == ver or ver == BASE or not os.path.isfile(new_exe) or not os.path.isfile(old_exe):
        raise UpdateError(f"version {ver} isn't ready to switch to")
    if not mark:
        try:
            res["db_copy"] = updater.backup_db(ddir, ver)
        except Exception as e:
            raise UpdateError(f"couldn't copy the database first, so nothing was changed\nAdvanced: {type(e).__name__}") \
                from None
    if not stop(runner, alive_=alive_):
        if mark:        # at a start of Windows the service can be busy starting: keep the file and try again
            raise updater.Busy(f"the service didn't stop within {STOP_WAIT_S:.0f} seconds")
        start(runner)
        raise UpdateError(f"the service didn't stop within {STOP_WAIT_S:.0f} seconds, so nothing was changed")
    info = {"to": ver, "from": old, "state": st_before, "pid": os.getpid(), "started": res["started"],
            "resumes": res.get("resumed", 0), "tolerate": sorted(tolerate)}
    try:
        updater.write_mark(ddir, old_exe, info)      # before the service is pointed anywhere new
    except OSError as e:        # e.g. a full disk after the database copy
        if not mark:            # nothing switched yet: the service back as it was
            start(runner)
            raise UpdateError(f"couldn't record the switch, so nothing was changed\nAdvanced: {type(e).__name__}: {e}") \
                from None
        # a resumed switch: the file from before (same version, same old app) is still there, only its count is
        # stale; go on, so the new version is checked or gone back from, never started unchecked (review)
        res["mark_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    res["_marked"] = True
    resume_on_failure(runner, old_exe, ddir)
    ok, why = _start(runner, check, new_exe, ddir, wait)
    if ok:
        res["outcome"] = "updated"
        try:
            write_state(inst, ver, old)
        except OSError as e:     # the switch is done and checked; the service's own path says which version runs
            res["state_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        if after:
            try:
                after(inst, ver)
            except Exception as e:      # the switch itself is done and checked
                res["after_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        versions = os.path.join(inst, "versions")
        for d in os.listdir(versions):     # this version, the one before it and the base are kept
            p = os.path.join(versions, d)
            if d.startswith(".del-") and os.path.isdir(p):      # left by an earlier update
                shutil.rmtree(p, ignore_errors=True)
            elif d not in (ver, old) and not d.startswith(".") and os.path.isdir(p) and not remove_unused(p):
                res.setdefault("in_use", []).append(d)
    else:
        res.update(outcome="rolled_back", reason=why)
        _go_back(inst, ver, ddir, runner, back_check, wait, alive_, res, info, old_exe, st_before, after)


def _go_back(inst, ver, ddir, runner, back_check, wait, alive_, res, info, old_exe, st_before, after=None) -> None:
    """The new version failed its check: back to the old one, its folder removed. Recorded first, so a cut from here
    on finishes going back at the next start instead of trying the failed version again."""
    from . import updater
    try:
        updater.write_mark(ddir, old_exe, dict(info, going_back=True, why=res.get("reason"), pid=os.getpid(),
                                               resumes=res.get("resumed", info.get("resumes", 0))))
    except OSError as e:     # still go back: never leave the failed version running for want of a note
        res["mark_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    res["_marked"] = True
    resume_on_failure(runner, old_exe, ddir)
    stopped = stop(runner, alive_=alive_)
    if not stopped and "resumed" in res:
        raise updater.Busy(f"the service didn't stop within {STOP_WAIT_S:.0f} seconds")
    _restore_state(inst, st_before)      # a resumed switch can have recorded the new version already
    back, why_back = _start(runner, back_check, old_exe, ddir, wait)
    res["back_ok"] = back
    if not back:
        res["back_reason"] = why_back
    now = service_exe(runner) or ""
    inside = os.path.normcase(os.path.abspath(now)).startswith(
        os.path.normcase(os.path.abspath(version_dir(inst, ver))) + os.sep)
    if after and "resumed" in res and res.get("from"):
        # an earlier run of this switch may have passed its check and pointed the tray and the shortcut at the new
        # version before the cut: back on the old one too, before its folder goes (review, Oct 10)
        try:
            after(inst, res["from"])
        except Exception as e:
            res["after_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    if stopped and not inside:     # never a folder the service still runs from
        shutil.rmtree(version_dir(inst, ver), ignore_errors=True)


def _restore_state(inst: str, st: dict) -> None:
    if read_state(inst) == st:
        return
    if st.get("current"):
        write_state(inst, st["current"], st.get("previous"))
    else:
        try:
            os.remove(os.path.join(inst, "versions", "state.json"))
        except OSError:
            pass


def in_use(path: str) -> bool:
    """A program or library in this folder is running. Windows lets a running program's folder be renamed and
    everything but the program itself be deleted (seen on the VM), but refuses to open a running program or loaded
    library for writing, so that's the test (nothing is written)."""
    for root, _, files in os.walk(path):
        for f in files:
            if f.lower().endswith((".exe", ".dll", ".pyd")):
                try:
                    with open(os.path.join(root, f), "r+b"):
                        pass
                except PermissionError:
                    return True
                except OSError:
                    pass
    return False


def remove_unused(path: str) -> bool:
    """Remove an old version's folder, but only whole: a tray icon started from it before the last update can still
    be running, and deleting around it would leave it with half its files. In use: left as it is, and the next
    update tries again. Renamed before deleting, so an interrupted delete never leaves a half version under its
    name."""
    if in_use(path):
        return False
    gone = os.path.join(os.path.dirname(path), f".del-{os.path.basename(path)}.{os.getpid()}")
    try:
        os.rename(path, gone)
    except OSError:
        return False
    shutil.rmtree(gone, ignore_errors=True)
    return True


def _start(runner, check, exe: str, ddir: str, wait: float) -> tuple[bool, str]:
    """Point the (stopped) service at exe, start it, check it."""
    try:
        point_service(runner, exe, ddir)
        start(runner)
        return check(ddir, wait)
    except Exception as e:      # a failing sc.exe is "didn't start", not a crash of the switch
        return False, str(e) or type(e).__name__


# ------------------------------------------------------------------ after a good switch
RUN_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"
UNINST_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\GorillaWarden"


def start_menu_link() -> str:
    """The all-users Start menu shortcut packaging/windows/installer.nsi makes (SetShellVarContext all)."""
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", "Gorilla Warden", "Gorilla Warden.lnk")


def point_shortcut(link: str, target: str, run=subprocess.run) -> None:
    """Rewrite an existing .lnk to start target (Windows' own WScript.Shell, so nothing extra is bundled). Paths go
    in through the environment, never into the command's text. A missing shortcut (removed by the user) stays
    missing."""
    if not os.path.isfile(link):
        return
    ps = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:GW_LINK); $s.TargetPath = $env:GW_TARGET; "
          "$s.WorkingDirectory = Split-Path $env:GW_TARGET; $s.Save()")
    r = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=60, env={**os.environ, "GW_LINK": link, "GW_TARGET": target})
    if r.returncode != 0:
        raise OSError(f"Start menu shortcut not updated ({r.returncode})")


def after_switch(inst: str, ver: str, run=subprocess.run) -> None:
    """The tray at sign-in, the Start menu shortcut and the uninstall entry's version follow the new copy
    (packaging/windows/installer.nsi wrote them for the base). After a good switch, and again for the old version when
    a resumed switch goes back (an earlier run may have pointed them at the new one); the current and previous
    versions' folders are never removed."""
    import winreg
    tray = os.path.join(version_dir(inst, ver), TRAY)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "GorillaWardenTray", 0, winreg.REG_SZ, f'"{tray}"')
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UNINST_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, ver)
    except OSError:
        pass
    point_shortcut(start_menu_link(), tray, run)    # last: an error here is recorded as after_error


# ------------------------------------------------------------------ download, unpack, start the switch
ENABLED = True      # on since the Windows VM test passed (update + forced bad update; harness/vm_boot_windows.py --update)


def download_name() -> str | None:
    from .updater import arch
    a = arch()
    return f"windows-{a}" if ENABLED and os.name == "nt" and a else None


def unpack(inst: str, ver: str, archive: str, run=subprocess.run) -> str:
    """Unpack a verified zip to versions\\<ver>\\ and check the app starts there. Returns the app's path."""
    from . import updater
    versions = os.path.join(inst, "versions")
    os.makedirs(versions, exist_ok=True)
    with updater.Lock(versions):
        st = read_state(inst)
        if ver in (BASE, st.get("current"), st.get("previous")):
            raise UpdateError(f"version {ver} is already installed here")
        for d in os.listdir(versions):            # leftovers of an interrupted run
            if d.startswith(".new-"):
                shutil.rmtree(os.path.join(versions, d), ignore_errors=True)
        stage = os.path.join(versions, f".new-{ver}.{os.getpid()}")
        os.mkdir(stage)
        try:
            try:
                safe_extract(archive, stage)
            except (zipfile.BadZipFile, OSError, EOFError) as e:
                raise UpdateError(f"couldn't unpack the update\nAdvanced: {type(e).__name__}") from None
            app = os.path.join(stage, "gorilla-warden", APP)
            if not os.path.isfile(app):
                raise UpdateError("the update doesn't contain the app")
            try:
                ok = run([app, "--help"], stdin=subprocess.DEVNULL, capture_output=True, timeout=120).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if not ok:
                raise UpdateError(f"version {ver} doesn't start on this system, so it wasn't installed")
            dest = os.path.join(versions, ver)
            if os.path.lexists(dest):             # a leftover copy: never the running one (checked above)
                shutil.rmtree(dest)
            updater.sync_tree(os.path.join(stage, "gorilla-warden"))
            os.rename(os.path.join(stage, "gorilla-warden"), dest)
            return os.path.join(dest, APP)
        finally:
            shutil.rmtree(stage, ignore_errors=True)


async def maybe_install(reg, warden_id: str, keys=None, exe: str | None = None, runner=None, clock=time.time,
                        run=subprocess.run, download=None, wait_quiet=None) -> str | None:
    """Automatic, Windows installer: the service runs this exe from the installer's layout; download the offer's
    windows-<arch> zip, unpack it beside, start the switch as a scheduled task. Returns what it did, or None."""
    import sys
    from . import updater
    exe = os.path.abspath(exe or sys.executable)
    runner = runner or service.Runner()
    lay = layout(exe)
    name = download_name()
    if not lay or not name:
        return None
    svc = service_exe(runner)
    if not svc or os.path.normcase(os.path.abspath(svc)) != os.path.normcase(exe):
        return None
    inst, cur = lay
    ddir = service.installed_data_dir("windows", runner=runner)
    if not ddir:
        return None
    st = read_state(inst)
    got = updater.pick(reg, keys, warden_id, cur, name, (cur, st.get("current"), st.get("previous")), clock)
    if not got:
        return None
    ver, dl = got
    archive = os.path.join(inst, "versions", f".dl-{ver}.{os.getpid()}.zip")
    os.makedirs(os.path.dirname(archive), exist_ok=True)
    return await updater.fetch_and_launch(reg, ver, dl, archive, download, clock,
                                          lambda: unpack(inst, ver, archive, run),
                                          lambda: launch(runner, exe, ver, ddir), wait_quiet)


def supported(exe: str | None = None, runner=None) -> bool:
    """This program is the installer's copy (or an update beside it) and the service runs it."""
    import sys
    if not download_name() or not (exe or getattr(sys, "frozen", False)):
        return False
    exe = os.path.abspath(exe or sys.executable)
    svc = service_exe(runner or service.Runner())
    return bool(layout(exe) and svc and os.path.normcase(os.path.abspath(svc)) == os.path.normcase(exe))
