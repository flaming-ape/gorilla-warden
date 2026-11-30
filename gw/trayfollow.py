# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A running tray moves onto the version an update switched to (Windows).

After a good switch, gw/updater_win.py after_switch points the tray's sign-in entry (HKLM ...\\Run
"GorillaWardenTray") and the Start menu shortcut at the new version's tray. A tray that is already running still runs
from the old folder until the user signs out. Its menu and notices come from old code, and the folder can't be removed
at the next update (the update result lists it under `in_use`). The tray's poll asks a Follower every few seconds.
When the sign-in entry has pointed at another tray of the same install for SETTLE_S, and the service answers, the
tray hands over: it removes its icon, releases its one-tray-per-user mutex, starts the new tray (launch) and quits.

Careful on purpose:
  - the entry is written only after the new version passed its check, but a resumed switch re-checks it and may go
    back (and remove its folder) with the entry still on it; so the Follower waits while a switch is running (the
    switch's resume service is registered, or the `update-switch` mark is in the data folder; either can't be
    checked: running) or the service isn't answering, and the
    target has to stay the same for SETTLE_S after that; a tray never follows a version that's being checked;
  - only a tray of the same install (its own folder, or another version under its versions folder), never a path
    elsewhere;
  - one try per target, and hand_over keeps this tray if the new one doesn't take over (fails to start, or dies at
    start-up before taking the one-tray mutex): the user is never left with no tray;
  - a tray not running from an installed exe (source checkout, `gorilla-warden tray`) never moves.
"""
import ntpath
import os
import subprocess
import sys
import time

RUN_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "GorillaWardenTray"
TRAY = "gorilla-warden-tray.exe"
SETTLE_S = 60.0
FOLLOW_ENV = "GW_TRAY_FOLLOWING"     # set for a tray started by hand_over (launch)


def _norm(p: str) -> str:
    return ntpath.normcase(ntpath.normpath(p))


def install_root(exe: str) -> str:
    """The install folder of a tray exe: its own folder (the base copy) or the folder above versions\\<ver>."""
    d = ntpath.dirname(_norm(exe))
    up = ntpath.dirname(d)
    return ntpath.dirname(up) if ntpath.basename(up) == "versions" else d


def parse_run_value(value) -> str | None:
    """The exe path in a Run value ('"C:\\...\\gorilla-warden-tray.exe"', quotes optional, no arguments)."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        v = v[1:-1].strip()
    if not v or '"' in v:
        return None
    return v


def read_run_value() -> str | None:      # pragma: no cover (Windows)
    """The tray's sign-in entry as stored (Follower parses it), or None if it's missing or unreadable."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUN_KEY) as k:
            value, _ = winreg.QueryValueEx(k, RUN_VALUE)
    except OSError:
        return None
    return value


def own_exe() -> str | None:
    """This tray's exe when it runs as the installed (frozen) tray, else None (never moves)."""
    if not getattr(sys, "frozen", False):
        return None
    exe = sys.executable
    return exe if ntpath.basename(_norm(exe)) == TRAY else None


class Follower:
    """check() returns the tray exe to hand over to, once, when it's time; None otherwise."""

    def __init__(self, own: str | None, read=read_run_value, exists=os.path.isfile, clock=time.monotonic,
                 settle_s: float = SETTLE_S, switching=lambda: False):
        self.own = own
        self.switching = switching                       # switch_running(data dir) in the tray
        self.read, self.exists, self.clock, self.settle_s = read, exists, clock, settle_s
        self.seen: tuple[str, float] | None = None       # (target, first seen with the service answering)
        self.tried: set[str] = set()
        self.why = ""                                    # last reason for not moving, for the tray log

    def check(self, service_up: bool) -> str | None:
        target = self._target()
        if target is None:
            self.seen = None
            return None
        key = _norm(target)
        if not service_up:
            self.seen, self.why = None, "waiting: the service isn't answering"
            return None
        if self.switching():
            self.seen, self.why = None, "waiting: an update switch is running"
            return None
        now = self.clock()
        if self.seen is None or self.seen[0] != key:
            self.seen, self.why = (key, now), f"waiting {self.settle_s:.0f} s before moving to {target}"
            return None
        if now - self.seen[1] < self.settle_s:
            return None
        self.tried.add(key)
        self.why = f"moving to {target}"
        return target

    def _target(self) -> str | None:
        if not self.own:
            self.why = "not an installed tray"
            return None
        try:
            target = parse_run_value(self.read())
        except Exception as e:      # a registry hiccup is "nothing to do", never a crash of the tray
            self.why = f"can't read the sign-in entry: {type(e).__name__}"
            return None
        if not target:
            self.why = "no sign-in entry"
            return None
        key = _norm(target)
        if key == _norm(self.own):
            self.why = ""
            return None
        if ntpath.basename(key) != TRAY or install_root(key) != install_root(self.own):
            self.why = "the sign-in entry points outside this install"
            return None
        if key in self.tried:
            self.why = "already tried that version"
            return None
        if not self.exists(target):
            self.why = "the new tray isn't there"
            return None
        return target


def switch_running(ddir: str, resume_service=None) -> bool:
    """True while an update switch runs, and whenever that can't be ruled out. The tray runs as the signed-in user
    and the service's data folder is closed to standard users (gw/service.py), so gw/updater's `update-switch` mark
    can usually not be read; the boot-time resume service (gw/service.py WIN_RESUME_NAME, registered right after the
    mark and deleted at the switch's end, gw/updater_win.py) can be, by anyone. Either one present: running."""
    from .updater import MARK
    try:
        os.stat(os.path.join(ddir, MARK))
        return True
    except FileNotFoundError:
        pass
    except PermissionError:     # the usual case for the tray: the service's folder
        pass
    except OSError:
        return True
    return (resume_service or resume_service_present)()


def resume_service_present() -> bool:      # pragma: no cover (Windows)
    """True if the update switch's resume service is registered, or if that can't be checked."""
    if os.name != "nt":
        return False
    try:
        import win32service
        from .service import WIN_RESUME_NAME
        scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    except Exception:
        return True
    try:
        h = win32service.OpenService(scm, WIN_RESUME_NAME, win32service.SERVICE_QUERY_STATUS)
        win32service.CloseServiceHandle(h)
        return True
    except Exception as e:
        return getattr(e, "winerror", None) != 1060     # ERROR_SERVICE_DOES_NOT_EXIST; access denied = it exists
    finally:
        win32service.CloseServiceHandle(scm)


def launch(exe: str, popen=subprocess.Popen) -> None:
    """Start the new tray on its own (not tied to this process or its console), from its own folder. Call it after
    this tray has released its mutex, or the new one sees "already running" and just opens the dashboard."""
    flags = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    popen([exe], cwd=ntpath.dirname(exe), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags if os.name == "nt" else 0,
          env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1",      # a fresh frozen app, not this one's child
               FOLLOW_ENV: "1"})


def started_by_follow(environ=os.environ) -> bool:
    """True for a tray that an older one started when handing over (and forgets it: not passed on to programs it
    starts). If the old tray has the mutex again by then (the new one was too slow, hand_over gave up and kept the
    old tray), the new one ends quietly: no dashboard opened that nobody asked for (review, Oct 10)."""
    return environ.pop(FOLLOW_ENV, None) == "1"


def hand_over(exe: str, release, reacquire, taken, launch=launch, sleep=time.sleep, wait_s: float = 60.0) -> bool:
    """The tray's side of moving: release() (remove the icon, close the one-tray mutex), launch the new tray, and
    wait for it to take the mutex (taken() polls whether "Local\\GorillaWardenTray" exists again). True: the new
    tray runs, quit this one. False: it didn't start or didn't take over in wait_s; reacquire() (mutex and icon back)
    and keep running. Never raises."""
    release()
    try:
        launch(exe)
        waited = 0.0
        while waited < wait_s:
            sleep(0.5)
            waited += 0.5
            if taken():
                return True
    except Exception:
        pass
    reacquire()
    return False
