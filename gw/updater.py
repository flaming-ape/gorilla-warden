# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Installing updates, with automatic rollback (docs/plan-onboarding-and-hub.md 9.4).

Built for the Linux user install (the one-line install's layout, packaging/install-linux.sh). Windows, macOS and
the .deb come later (plan 9.6); until then they get the notice only, as with "Tell me".

    <LIB>/versions/<ver>/gorilla-warden     one folder per version, side by side
    <LIB>/current  -> versions/<ver>         what ~/.local/bin/gorilla-warden runs
    <LIB>/previous -> versions/<older>       kept for going back
    <LIB>/.lock/pid                          one install at a time (the same lock as install-linux.sh)

With the choice Automatic, an offer from the daily check, and this program running as the background service
from that layout, the dashboard process:
  1. downloads the offer's "linux-<arch>" archive named in the signed manifest (https only) and refuses it unless
     its SHA-256 matches the manifest's (gw/updatecheck.py download). It unpacks it into versions/.new-<ver>.<pid>/
     (tarfile's "data" filter: nothing lands outside it), checks the app starts on this system (--help), then
     renames it to versions/<ver>/. Nothing is switched yet: the service still runs the version it ran.
  2. starts the switch in a transient systemd user unit (systemd-run --user), so stopping the service doesn't stop
     the switch. The switch is run by the version that's running now, which is known to work, never by the new one:
        gorilla-warden update apply --to <ver> --data-dir <dir>
  3. apply: copies the database (<data dir>/backups/updates/before-<ver>.db, the last 3 kept), points current at
     the new version and previous at the old, rewrites the service to run the new version and restarts it, then
     waits up to 60 s for the proxy and the dashboard to answer as Gorilla Warden (gw/service.py check, deep: the
     proxy's /healthz?deep=1 also reads the database and decrypts every stored key).
     If they don't, it points everything back, restarts the old version and waits for it again; the failed
     version's folder is removed.
  4. The outcome goes to <data dir>/update-result.json. The dashboard that comes up (new or old) takes it in:
     a dashboard line and an alert ("Updated to 0.6.1" or "The update to 0.6.1 didn't start properly, so Gorilla
     Warden went back to 0.6.0 ..."). A version that failed is never tried again; the next one is.

A switch cut off half-way (power loss, the computer restarting, the switch's unit killed) is finished later: while
it runs, <data dir>/update-switch names the old version's app. The service's unit (gw/service.py systemd_unit) runs
a small guard before every start; when that file is there and its switch is no longer running (its process is gone
or the computer restarted), the guard has the old, known-good version run the switch again from the start in a new
transient unit (`update resume` -> `update apply --resume`): the new version, its 60 s check, and going back if it
doesn't answer. So a new version that can't start at all after a power cut still ends up back on the old one.

Download or unpack problems are shown on the dashboard and tried again the next day. Nothing is sent anywhere:
the only network use is the download itself.
"""
import argparse
import json
import os
import platform as _platform
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time

RESULT = "update-result.json"
MARK = "update-switch"       # in the data folder while a switch runs: line 1 the old (known good) app, line 2 JSON
HEALTH_WAIT_S = 60.0
RETRY_S = 86400.0            # a download/unpack that failed is tried again a day later
KEEP_DB_COPIES = 3
LOCK_GRACE_S = 30.0          # a lock folder without a pid this young is still being taken (install-linux.sh)
RESULT_POLL_S = (300.0, 3.0)  # after the dashboard starts: look for a switch's outcome this long, this often
RESUME_GRACE_S = 300.0       # a resume started this recently (same boot) is still on its way: don't start another
BUSY_RETRY_S = 30.0          # a resume that found the lock taken: the guard may start another this much later
MAX_RESUMES = 5              # an interrupted switch is redone at most this often, then left as it is
MAX_LAUNCH_FAILS = 10        # ... and its resume's launch (systemd-run) may fail at this many starts, then the same


class UpdateError(Exception):
    """Plain English, shown on the dashboard."""


def arch() -> str | None:
    m = _platform.machine().lower()
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(m)


def download_name() -> str | None:
    """The manifest's download "os" this install takes (gw/updatecheck.py docstring)."""
    a = arch()
    return f"linux-{a}" if a and sys.platform.startswith("linux") else None


def layout(exe: str | None = None, running: bool = True) -> tuple[str, str] | None:
    """(LIB, running version folder) when this program runs from the one-line install's layout; else None.
    running=False: any version folder of it (a resumed switch is run by the old version, current may be the new)."""
    if not sys.platform.startswith("linux"):
        return None
    if exe is None:
        if not getattr(sys, "frozen", False):
            return None
        exe = sys.executable
    exe = os.path.realpath(exe)
    vdir = os.path.dirname(exe)
    versions = os.path.dirname(vdir)
    lib = os.path.dirname(versions)
    if os.path.basename(exe) != "gorilla-warden" or os.path.basename(versions) != "versions":
        return None
    cur = os.path.join(lib, "current")
    if not os.path.islink(cur) or running and os.path.realpath(cur) != vdir:
        return None
    return lib, os.path.basename(vdir)


def runs_as_service(exe: str, home: str | None = None) -> bool:
    """The systemd user service runs this very program (not, say, a copy started by hand next to it)."""
    import shlex
    from . import service
    try:
        with open(service.paths("linux", home)["unit"], encoding="utf-8") as f:
            line = next((l[len("ExecStart="):] for l in f if l.startswith("ExecStart=")), "")
        args = shlex.split(line)
    except (OSError, ValueError):
        return False
    # both sides real: a home reached through a link (/home -> /var/home on Fedora Silverblue) is written
    # into the unit as the link, while exe is already resolved
    return bool(args) and os.path.realpath(args[0].replace("%%", "%").replace("$$", "$")) == os.path.realpath(exe)


def service_data_dir(home: str | None = None) -> str | None:
    """The installed service's data folder: where a switch writes its outcome for the dashboard to take in."""
    from . import service
    return service.installed_data_dir("windows" if os.name == "nt" else "linux", home=home)


def supported(exe: str | None = None, home: str | None = None) -> bool:
    if os.name == "nt":
        from . import updater_win
        return updater_win.supported(exe)
    lay = layout(exe)
    return bool(lay and download_name() and runs_as_service(exe or sys.executable, home))


# ------------------------------------------------------------------ the install folder
class Busy(UpdateError):
    pass


class Lock:
    """<LIB>/.lock with the holder's pid: the same lock as install-linux.sh. A lock whose process is gone is taken."""

    def __init__(self, lib: str):
        self.path = os.path.join(lib, ".lock")

    def __enter__(self):
        try:
            os.mkdir(self.path)
        except FileExistsError:
            try:
                with open(os.path.join(self.path, "pid")) as f:
                    pid = int(f.read().strip())
            except (OSError, ValueError):
                pid = None
            try:
                made = os.stat(self.path).st_mtime
            except OSError:
                made = 0.0
            young = time.time() - made < LOCK_GRACE_S
            try:
                with open(os.path.join(self.path, "boot")) as f:
                    other_boot = f.read().strip() not in ("", boot_id())
            except OSError:
                other_boot = False
            # taken before the computer restarted: stale, whoever has that pid now. The folder's time counts too:
            # a power cut moments after taking it can leave the folder without its files
            if other_boot or made < booted_at() - 5:
                pid, young = None, False
            # no pid yet: install-linux.sh makes the folder, then writes its pid; a fresh one is still being taken
            if (pid and _alive(pid)) or (pid is None and young):
                raise Busy("another Gorilla Warden install or update is running"
                           + (f" (process {pid})" if pid else "")) from None
            shutil.rmtree(self.path, ignore_errors=True)
            try:
                os.mkdir(self.path)
            except FileExistsError:      # someone else took over the stale lock at the same moment
                raise Busy("another Gorilla Warden install or update is running") from None
        with open(os.path.join(self.path, "pid"), "w") as f:
            f.write(f"{os.getpid()}\n")
        with open(os.path.join(self.path, "boot"), "w") as f:
            f.write(boot_id() + "\n")
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)


def _alive(pid: int) -> bool:
    if os.name == "nt":            # os.kill(pid, 0) would end the process there
        from .updater_win import alive
        return alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _point(lib: str, name: str, ver: str | None) -> None:
    """Atomically point <LIB>/<name> at versions/<ver> (None: remove it)."""
    link = os.path.join(lib, name)
    if ver is None:
        if os.path.islink(link):
            os.remove(link)
        return
    tmp = os.path.join(lib, f".{name}.{os.getpid()}")
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(f"versions/{ver}", tmp)
    os.replace(tmp, link)


def _target(lib: str, name: str) -> str | None:
    link = os.path.join(lib, name)
    return os.path.basename(os.readlink(link)) if os.path.islink(link) else None


def unpack(lib: str, ver: str, archive: str, run=subprocess.run) -> str:
    """Unpack a verified archive to versions/<ver>/ and check the app starts here. Returns the app's path."""
    versions = os.path.join(lib, "versions")
    with Lock(lib):
        if ver in (_target(lib, "current"), _target(lib, "previous")):
            raise UpdateError(f"version {ver} is already installed here")
        for d in os.listdir(versions):            # leftovers of an interrupted run (the lock says none is going)
            if d.startswith((".new-", ".old-")):
                shutil.rmtree(os.path.join(versions, d), ignore_errors=True)
            elif d.startswith(".dl-") and not d.startswith(f".dl-{ver}.{os.getpid()}."):
                try:
                    os.remove(os.path.join(versions, d))
                except OSError:
                    pass
        stage = os.path.join(versions, f".new-{ver}.{os.getpid()}")
        os.mkdir(stage)
        try:
            try:
                with tarfile.open(archive, "r:gz") as t:
                    t.extractall(stage, filter="data")
            except (tarfile.TarError, OSError, EOFError) as e:
                raise UpdateError(f"couldn't unpack the update\nAdvanced: {type(e).__name__}") from None
            app = os.path.join(stage, "gorilla-warden", "gorilla-warden")
            if not (os.path.isfile(app) and os.access(app, os.X_OK)):
                raise UpdateError("the update doesn't contain the app")
            try:
                r = run([app, "--help"], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
                ok = r.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if not ok:
                raise UpdateError(f"version {ver} doesn't start on this system, so it wasn't installed")
            dest = os.path.join(versions, ver)
            if os.path.lexists(dest):             # a leftover copy: never the running one (checked above)
                shutil.rmtree(dest)
            sync_tree(os.path.join(stage, "gorilla-warden"))
            os.rename(os.path.join(stage, "gorilla-warden"), dest)
            return os.path.join(dest, "gorilla-warden")
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def launch(lib: str, cur: str, ver: str, ddir: str, run=subprocess.run) -> None:
    """Start `update apply` in its own transient systemd user unit, run by the current (known good) version."""
    app = os.path.join(lib, "versions", cur, "gorilla-warden")
    cmd = ["systemd-run", "--user", "--collect", "--quiet", f"--unit=gorilla-warden-update-{int(time.time())}",
           "--description=Gorilla Warden update", "--", app, "update", "apply", "--to", ver, "--data-dir", ddir]
    try:
        r = run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"couldn't start the switch to the new version\nAdvanced: {type(e).__name__}") from None
    if r.returncode != 0:
        raise UpdateError("couldn't start the switch to the new version: "
                          + ((r.stderr or r.stdout or "").strip().splitlines() or ["systemd-run failed"])[-1][:200])


def backup_db(ddir: str, ver: str) -> str | None:
    """A copy of the database before switching (sqlite's online backup: consistent while the service writes)."""
    from . import config as config_mod
    cfg_file = os.path.join(ddir, "gorilla-warden.toml")
    cfg = config_mod.load(cfg_file) if os.path.exists(cfg_file) else config_mod.Config()
    db = cfg.db if os.path.isabs(cfg.db) else os.path.join(ddir, cfg.db)
    if not os.path.isfile(db):
        return None
    out_dir = os.path.join(ddir, "backups", "updates")
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    out = os.path.join(out_dir, f"before-{ver}.db")
    src, dst = sqlite3.connect(db), sqlite3.connect(out)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(out, 0o600)
    copies = sorted((os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.startswith("before-")),
                    key=os.path.getmtime)
    for old in copies[:-KEEP_DB_COPIES]:
        os.remove(old)
    return out


def apply(lib: str, ver: str, ddir: str, install=None, check=None, wait: float = HEALTH_WAIT_S,
          clock=time.time, resume: bool = False, state: str | None = None, backup=None, back_check=None,
          keep: dict | None = None) -> dict:
    """Switch the service to versions/<ver>, check it, go back if it doesn't come up. Writes and returns the result.
    resume: an interrupted switch (update-switch left behind) is done again from the start, with its old version.
    state: where the switch file and the result go (default the data folder; root's own folder on a system install,
    gw/sysupdate.py: root never writes in the service account's folder). backup: copies the database (default
    backup_db; on a system install it runs as the service account). back_check: the check after going back to the
    old version (default: `check` if given, else the plain service check). keep: more facts for the switch file,
    kept on resume (gw/sysupdate.py: the failures to tolerate, taken once before the first switch)."""
    st = state or ddir
    backup = backup or backup_db
    from . import service
    install = install or (lambda d, cmd: service.install(d, cmd=cmd))
    back_check = back_check or check or (lambda d, w: service.check(d, w))       # the old version: as before the update
    before = set()
    if check is None:       # what already failed isn't the new version's fault; on a resume, what was taken before
        # the first switch (whatever answers after the cut, the unchecked new version maybe, is never asked)
        kept = kept_failures(st, ver) if resume else None
        before = kept if kept is not None else set() if resume else (service.deep_failures(ddir) or set())
        check = lambda d, w: service.check(d, w, deep=True, tolerate=before)     # noqa: E731
    versions = os.path.join(lib, "versions")
    res = {"to": ver, "started": clock()}
    mark = read_mark(st) if resume else None
    if resume:
        if not mark or mark[1].get("to") != ver:
            return {"to": ver, "outcome": "not_started", "reason": "no interrupted switch to finish"}
        if _finished(st, ver):      # it had finished; only the file was left behind
            clear_mark(st)
            return {"to": ver, "outcome": "finished_before"}
        res["resumed"] = mark[1].get("resumes", 1)
    try:
        with Lock(lib):
            if resume:      # the links may already point at the new version: the file says what was there
                old, prev = mark[1].get("from"), mark[1].get("prev")
                if _target(lib, "current") not in (old, ver):     # installed again since: not this switch's
                    raise _Stale
            else:
                old, prev = _target(lib, "current"), _target(lib, "previous")
            res["from"] = old
            new_app = os.path.join(versions, ver, "gorilla-warden")
            old_app = os.path.join(versions, old or "", "gorilla-warden")
            if resume and old and old != ver and os.path.isfile(old_app) and not os.path.isfile(new_app):
                # cut off after going back had removed the new version's folder: finish going back
                _point(lib, "current", old)
                _point(lib, "previous", _kept(versions, prev, ver))
                write_mark(st, old_app, dict(mark[1], pid=os.getpid(), boot=boot_id()))
                back, why_back = _start(install, back_check, ddir, old_app, wait)
                res.update(outcome="rolled_back", reason="the switch was cut off while going back", back_ok=back)
                if not back:
                    res["back_reason"] = why_back
                raise _Done
            if not old or old == ver or not os.path.isfile(new_app) or not os.path.isfile(old_app):
                raise UpdateError(f"version {ver} isn't ready to switch to")
            if not resume:
                try:
                    res["db_copy"] = backup(ddir, ver)
                except Exception as e:     # an unreadable config or database: nothing switched
                    raise UpdateError("couldn't copy the database first, so nothing was changed\nAdvanced: "
                                      f"{type(e).__name__}") from None
            try:
                write_mark(st, old_app, dict({"tolerate": sorted(before)}, **(keep or {}),
                                             **{"to": ver, "from": old, "prev": prev, "pid": os.getpid(),
                                                "boot": boot_id(), "started": res["started"],
                                                "resumes": res.get("resumed", 0)}))
            except OSError as e:
                if resume:      # the links may already be on the new version: keep the file, the next start redoes it
                    raise
                raise UpdateError(f"couldn't record the switch ({e.strerror or e}), so nothing was changed") from None
            res["_marked"] = True
            try:
                _point(lib, "current", ver)
                _point(lib, "previous", old)
            except OSError as e:
                if resume:      # as above: the kept switch file finishes or undoes it at the next start
                    raise
                # a full disk or a permission error: before, it escaped half-switched (the service on the old
                # version, `current` on the unchecked new one, no result for the dashboard). Only links that moved
                # go back (a failed replace leaves its link as it was). If `current` can't go back, the error
                # escapes and the kept switch file redoes the switch at the next start, as before.
                if _target(lib, "current") != old:
                    try:
                        _point(lib, "current", old)
                    except OSError:
                        raise e from None
                if _target(lib, "previous") != prev:
                    try:
                        _point(lib, "previous", prev)
                    except OSError:
                        pass     # `previous` on the running version is harmless: both are kept
                raise UpdateError(f"couldn't switch the version links ({e.strerror or e}), so nothing was "
                                  "changed") from None
            ok, why = _start(install, check, ddir, new_app, wait)
            if ok:
                res["outcome"] = "updated"
                for d in os.listdir(versions):     # this version and the one before it are kept
                    if d not in (ver, old) and not d.startswith("."):
                        shutil.rmtree(os.path.join(versions, d), ignore_errors=True)
            else:
                res.update(outcome="rolled_back", reason=why)
                _point(lib, "current", old)
                _point(lib, "previous", _kept(versions, prev, ver))
                back, why_back = _start(install, back_check, ddir, os.path.join(versions, old, "gorilla-warden"), wait)
                res["back_ok"] = back
                if not back:
                    res["back_reason"] = why_back
                shutil.rmtree(os.path.join(versions, ver), ignore_errors=True)
    except _Done:
        pass
    except _Stale:
        clear_mark(st)
        return {"to": ver, "outcome": "stale"}
    except Busy as e:
        res.update(outcome="not_started", reason=str(e))
        if resume:      # keep the file: a start of the service from BUSY_RETRY_S on tries again
            m = read_mark(st)
            if m:
                write_mark(st, m[0], dict(m[1], resume_at=clock() - RESUME_GRACE_S + BUSY_RETRY_S))
            return res
    except UpdateError as e:
        res.update(outcome="not_started", reason=str(e))
    res["finished"] = clock()
    marked = res.pop("_marked", False)
    write_result(st, res)
    if resume or marked:  # never another switch's file (that one holds the lock)
        clear_mark(st)  # after the result: a cut here leaves both, and the resume just removes the file
    return res


class _Done(Exception):
    pass


class _Stale(Exception):
    pass


def _kept(versions: str, prev: str | None, ver: str) -> str | None:
    """What previous goes back to: the version before, if its folder is still there (a dangling link helps no one)."""
    return prev if prev and prev != ver and os.path.isdir(os.path.join(versions, prev)) else None


def _finished(ddir: str, ver: str) -> bool:
    """The switch to ver wrote its outcome (a "busy" from another attempt doesn't count)."""
    try:
        with open(os.path.join(ddir, RESULT), encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(res, dict) and res.get("to") == ver and res.get("outcome") in ("updated", "rolled_back")


def sync_tree(path: str) -> None:
    """Every file under path on disk before the switch can start it: a power cut soon after an unpack can otherwise
    leave its files empty or zero-filled (seen on the Windows VM with freshly copied files)."""
    for root, _, files in os.walk(path):
        for f in files:
            p = os.path.join(root, f)
            if os.path.islink(p):
                continue
            try:
                with open(p, "r+b") as fh:
                    os.fsync(fh.fileno())
            except OSError:
                pass


def booted_at() -> float:
    if os.name == "nt":       # milliseconds since this boot (a cold start or restart; a power cut is one)
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32")
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return time.time() - k32.GetTickCount64() / 1000.0
        except (OSError, AttributeError):
            return 0.0
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return ""


def write_mark(ddir: str, app: str, info: dict) -> None:
    path = os.path.join(ddir, MARK)
    tmp = path + f".{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(app + "\n" + json.dumps(info) + "\n")
        f.flush()
        os.fsync(f.fileno())     # it must outlive a power cut that comes moments later
    replace_durable(tmp, path)
    try:
        fd = os.open(ddir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def replace_durable(src: str, dst: str) -> None:
    """os.replace whose result is on disk when it returns. Windows: MoveFileEx with MOVEFILE_WRITE_THROUGH (on the VM
    a plain rename 2 s before a power cut was lost; a directory can't be fsynced there). Elsewhere the caller syncs
    the folder."""
    import ctypes
    if os.name != "nt" or not hasattr(ctypes, "WinDLL"):
        os.replace(src, dst)
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.MoveFileExW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    if not k32.MoveFileExW(src, dst, 0x1 | 0x8):        # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        raise ctypes.WinError(ctypes.get_last_error())


def read_mark(ddir: str) -> tuple[str, dict] | None:
    try:
        with open(os.path.join(ddir, MARK), encoding="utf-8") as f:
            app, info = f.readline().rstrip("\n"), json.loads(f.readline())
    except (OSError, ValueError):
        return None
    return (app, info) if app and isinstance(info, dict) and isinstance(info.get("to"), str) else None


def kept_failures(ddir: str, ver: str) -> set | None:
    """The deep checks that already failed before the switch to ver began, as its switch file kept them (a resume
    never asks again: whatever answers after a cut, maybe the unchecked new version or another program on the port
    at start-up, would have its own failures forgiven). None: no switch file for ver; empty: one without the list."""
    m = read_mark(ddir)
    if not m or m[1].get("to") != ver:
        return None
    kept = m[1].get("tolerate")
    return {x for x in kept if isinstance(x, str)} if isinstance(kept, list) else set()


def clear_mark(ddir: str) -> None:
    try:
        os.remove(os.path.join(ddir, MARK))
    except OSError:
        pass


def resume(ddir: str, run=subprocess.run, clock=time.time, alive=None, command=None) -> str:
    """The unit's guard, before every start of the service, run by the old version named in update-switch: when a
    switch was cut off, start it again in its own transient unit. Quick, and never fails the start. Returns what
    it did (for tests and the service log). ddir: the folder with update-switch. command(app, info, unit): the
    systemd-run line (default the per-user one; gw/sysupdate.py guard: the system install's, as root)."""
    alive = alive or _alive
    mark = read_mark(ddir)
    if not mark:
        clear_mark(ddir)        # an unreadable leftover would run this guard on every start
        return "none"
    app, info = mark
    same_boot = info.get("boot") == boot_id()
    if same_boot and isinstance(info.get("pid"), int) and alive(info["pid"]):
        return "running"        # the switch itself restarted the service
    if same_boot and clock() - (info.get("resume_at") or 0) < RESUME_GRACE_S:
        return "starting"       # a resume was just started and hasn't taken over yet
    n = int(info.get("resumes") or 0) + 1
    fails = int(info.get("launch_fails") or 0)
    stuck = fails >= MAX_LAUNCH_FAILS   # a launch that fails at every start never counted a try (review Nov 18):
    if (n > MAX_RESUMES or stuck) and _finished(ddir, info["to"]):  # the last try finished; only its file was left
        clear_mark(ddir)                                    # (a cut between its result and the file's removal)
        return "finished_before"
    if n > MAX_RESUMES or stuck:    # said on the dashboard: the service may be left on the unchecked new version
        res = gave_up_result(info, clock(), ddir)
        if stuck and n <= MAX_RESUMES:
            res.update(launch_fails=fails, resumed=n - 1)
            if isinstance(info.get("launch_why"), str) and info["launch_why"]:
                res["reason"] = info["launch_why"][:300]
        write_result(ddir, res)
        clear_mark(ddir)
        return "gave_up"
    write_mark(ddir, app, dict(info, pid=None, boot=boot_id(), resume_at=clock(), resumes=n, launch_fails=0,
                               launch_why=""))     # launched: only failures in a row count
    why = ""
    unit = f"--unit=gorilla-warden-update-{int(clock())}"
    cmd = command(app, info, unit) if command else \
        ["systemd-run", "--user", "--collect", "--quiet", unit,
         "--description=Gorilla Warden update (finishing an interrupted switch)", "--",
         app, "update", "apply", "--resume", "--to", info["to"], "--data-dir", ddir]
    try:
        r = run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return "started"
        why = ((r.stderr or r.stdout or "").strip().splitlines() or [f"exit {r.returncode}"])[-1][:200]
    except (OSError, subprocess.TimeoutExpired) as e:
        why = type(e).__name__
    # nothing started: the next start of the service tries again, no waiting, no try counted; counted apart instead,
    # so a launch that always fails ends in a give-up the dashboard shows, not a switch file kept for ever
    write_mark(ddir, app, dict(info, launch_fails=fails + 1, launch_why=why))
    return f"failed ({why})"


def gave_up_result(info: dict, now: float, ddir: str | None = None) -> dict:
    """The outcome of a switch that was cut off more than MAX_RESUMES times: left as it is, maybe on the new version
    without its check. Written for the dashboard (never silent), and the version is never tried again (record).
    ddir: where the last try's own result may still be, not taken in yet; its reason is kept (review Nov 18: the
    give-up replaced it, so why the last try failed was lost)."""
    res = {"to": info.get("to"), "outcome": "gave_up", "started": now, "finished": now, "resumed": MAX_RESUMES}
    if isinstance(info.get("from"), str):
        res["from"] = info["from"]
    last = _read_result(ddir) if ddir else None
    began = info.get("started")
    if last and last.get("to") == res["to"] and isinstance(last.get("reason"), str) and last["reason"] \
            and isinstance(began, (int, float)) and isinstance(last.get("started"), (int, float)) \
            and last["started"] >= began:   # a try of this switch, never an earlier attempt's (review Nov 18)
        res["reason"] = last["reason"][:300]
    return res


def _read_result(ddir: str) -> dict | None:
    try:
        with open(os.path.join(ddir, RESULT), encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, ValueError):
        return None
    return res if isinstance(res, dict) else None


def _start(install, check, ddir: str, app: str, wait: float) -> tuple[bool, str]:
    try:
        install(ddir, [app])
        return check(ddir, wait)
    except Exception as e:      # a failing systemctl is "didn't start", not a crash of the switch
        return False, str(e) or type(e).__name__


def write_result(ddir: str, res: dict) -> None:
    path = os.path.join(ddir, RESULT)
    tmp = path + f".{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f)
    os.replace(tmp, path)


# ------------------------------------------------------------------ the dashboard's side
def take_result(reg, ddir: str) -> dict | None:
    """The switch's outcome, once: kept as the "updates_last" setting; a version that failed goes on the list of
    versions never tried again."""
    path = os.path.join(ddir, RESULT)
    try:
        with open(path, encoding="utf-8") as f:
            res = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        res = None
    try:
        os.remove(path)
    except OSError:
        pass
    return record(reg, res)


def record(reg, res) -> dict | None:
    """A switch's outcome taken in (take_result; on a system install gw/sysupdate.py take_result)."""
    if not isinstance(res, dict) or not isinstance(res.get("to"), str):
        return None
    reg.set_setting("updates_last", json.dumps(res))
    if res.get("outcome") in ("rolled_back", "gave_up"):  # it ran and didn't answer, or never finished: never again
        bad = failed(reg)
        if res["to"] not in bad:
            reg.set_setting("updates_failed", json.dumps(bad + [res["to"]]))
    elif res.get("outcome") == "not_started":     # busy, disk full, ...: shown, tried again tomorrow
        reg.set_setting("updates_try", json.dumps({"version": res["to"], "ts": res.get("finished") or time.time(),
                                                   "error": res.get("reason") or "the switch didn't start"}))
    elif res.get("outcome") == "updated":
        reg.set_setting("updates_try", "{}")
    return res


def _json_setting(reg, name: str, default):
    try:
        v = json.loads(reg.get_setting(name) or "null")
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


def failed(reg) -> list:
    return [v for v in _json_setting(reg, "updates_failed", []) if isinstance(v, str)]


def last(reg) -> dict | None:
    return _json_setting(reg, "updates_last", {}) or None


# when Gorilla Warden may not be running after an update (the initech's plain words, Nov 18: S39): the step first, the
# command on its own line
NET_STEP = "Check this computer's internet connection; Gorilla Warden tries again tomorrow."
RESTART_STEP = "Restart the computer; if the dashboard still doesn't open, use Report a bug."
CHECK_ADVANCED = "\nAdvanced, in a terminal: gorilla-warden service check"


def message(res: dict | None) -> str | None:
    """The plain-English line for a switch's outcome (dashboard and alert)."""
    if not res:
        return None
    to, frm = res.get("to"), res.get("from_version") or res.get("from")
    if not frm or frm == "base":     # Windows' installer copy (gw/updater_win.py BASE) from a switch that didn't
        frm = "the version before"   # record its number (0.6.4 and older run the switch): never "(from base)"
    o = res.get("outcome")
    # a reason's technical part ("...\nAdvanced: URLError") goes last, after the steps
    reason, _, adv = str(res.get("reason") or "").partition("\nAdvanced: ")
    check = f"\nAdvanced: {adv}; in a terminal: gorilla-warden service check" if adv else CHECK_ADVANCED
    cut = (" The switch had been cut off (for example by a restart) and was finished when Gorilla Warden started "
           "again.") if res.get("resumed") else ""
    if o in ("stale", "finished_before"):    # a leftover switch file, nothing done: no line, no alert
        return None
    if o == "updated":
        return f"Updated to {to} (from {frm}).{cut}"
    if o == "rolled_back":
        if res.get("back_ok") is False:
            return (f"The update to {to} didn't start properly, and going back to {frm} didn't work either, so "
                    f"Gorilla Warden may not be running. {RESTART_STEP}{cut}{CHECK_ADVANCED}")
        return (f"The update to {to} didn't start properly, so Gorilla Warden went back to {frm} (agents may have "
                f"waited up to about a minute). Nothing for you to do; the next version will be tried.{cut}")
    if o == "gave_up":
        times = f"and couldn't be started again after {res['launch_fails']} tries" \
            if isinstance(res.get("launch_fails"), int) else f"{MAX_RESUMES} times and couldn't be finished"
        return (f"The update to {to} was cut off (for example by a restart) {times}. Gorilla Warden may be running "
                f"{to} without its check, or still {frm}. {RESTART_STEP} {to} won't be offered again."
                + (f" The last try said: {reason}" if reason else "") + check)
    if o == "not_started" and res.get("resumed"):
        return (f"The update to {to} had been cut off (for example by a restart) and couldn't be finished yet: "
                f"{reason or 'it could not start'}. Gorilla Warden may be running either version. "
                f"{RESTART_STEP}{check}")
    sep = ", " if reason.startswith("because ") else ": "     # "wasn't installed, because its installer isn't ..."
    return f"The update to {to} wasn't installed{sep}{reason or 'it could not start'}." + (f"\nAdvanced: {adv}" if adv else "")


async def maybe_install(reg, warden_id: str, keys=None, exe: str | None = None, home: str | None = None,
                        clock=time.time, run=subprocess.run, download=None, wait_quiet=None) -> str | None:
    """Automatic: install the daily check's offer when this install supports it. Returns what it did, or None.
    `wait_quiet`: awaited just before the switch (see fetch_and_launch)."""
    if os.name == "nt":
        from . import updater_win
        return await updater_win.maybe_install(reg, warden_id, keys, exe, clock=clock, run=run, download=download,
                                               wait_quiet=wait_quiet)
    exe = exe or sys.executable
    lay = layout(exe)
    if not lay or not download_name() or not runs_as_service(exe, home):
        return None
    lib, cur = lay
    ddir = service_data_dir(home)
    if not ddir:
        return None
    got = pick(reg, keys, warden_id, cur, download_name(), (_target(lib, "current"), _target(lib, "previous")),
               clock)
    if not got:
        return None
    ver, dl = got
    archive = os.path.join(lib, "versions", f".dl-{ver}.{os.getpid()}.tar.gz")
    return await fetch_and_launch(reg, ver, dl, archive, download, clock,
                                  lambda: unpack(lib, ver, archive, run), lambda: launch(lib, cur, ver, ddir, run),
                                  wait_quiet)


def pick(reg, keys, warden_id: str, cur: str, name: str, installed: tuple, clock=time.time) -> tuple | None:
    """The daily check's offer for this install: (version, download entry for `name`), or None. Not a version
    that failed here, one already installed side by side (e.g. went back by hand) or one tried in the last hour."""
    from . import updatecheck
    p = updatecheck.stored(reg, keys)
    if p and p["expires"] < clock():     # an old list kept on disk: its prices still count, never its updates
        return None
    o = updatecheck.offer(p, updatecheck.current_version() or cur, warden_id) if p else None
    if not o or o["version"] in failed(reg):
        return None
    ver = o["version"]
    if ver in installed:
        return None
    tried = _json_setting(reg, "updates_try", {})
    if tried.get("version") == ver and clock() - (tried.get("ts") or 0) < RETRY_S:
        return None
    entry = next(v for v in p["versions"] if v["version"] == ver)
    dl = next((d for d in entry.get("downloads", []) if d["os"] == name), None)
    return (ver, dl) if dl else None


async def fetch_and_launch(reg, ver: str, dl: dict, archive: str, download, clock, unpack_it, launch_it,
                           wait_quiet=None) -> str:
    """Download (SHA-256 checked), unpack, start the switch; the attempt is recorded either way. `wait_quiet`
    (the dashboard's wait for no request in flight) is awaited again just before the switch: a request that
    started during the download and unpack (up to minutes) would otherwise be cut by the restart."""
    import asyncio
    from . import updatecheck
    reg.set_setting("updates_try", json.dumps({"version": ver, "ts": clock()}))
    try:
        await (download or updatecheck.download)(dl["url"], archive, dl["sha256"])
        await asyncio.to_thread(unpack_it)
        if wait_quiet is not None:
            await wait_quiet()
        launch_it()
    except (UpdateError, updatecheck.ManifestError) as e:
        reg.set_setting("updates_try", json.dumps({"version": ver, "ts": clock(), "error": str(e)}))
        raise UpdateError(str(e)) from None
    except Exception as e:
        reg.set_setting("updates_try", json.dumps({"version": ver, "ts": clock(),
                                                   "error": f"couldn't download the update. {NET_STEP}\nAdvanced: "
                                                            f"{type(e).__name__}"}))
        raise UpdateError(f"couldn't download the update. {NET_STEP}\nAdvanced: {type(e).__name__}") from None
    finally:
        try:
            os.remove(archive)
        except OSError:
            pass
    return f"switching to {ver}"


def install_error(reg, version: str | None) -> str | None:
    """The last install problem, while it's about the version on offer."""
    t = _json_setting(reg, "updates_try", {})
    e = t.get("error")
    return e if isinstance(e, str) and version and t.get("version") == version else None


# ------------------------------------------------------------------ command line (run by the switch's unit)
def main(argv: list[str]) -> int:
    if argv[:1] == ["system"]:     # Update now on a Linux system install, as root (gw/sysupdate.py)
        from . import sysupdate
        return sysupdate.main(argv[1:])
    ap = argparse.ArgumentParser(prog="gorilla-warden update",
                                 description="Switch the background service to an unpacked version (used by "
                                             "automatic updates; checks it and goes back if it doesn't start).")
    ap.add_argument("action", choices=["apply", "resume"])
    ap.add_argument("--to", help="version folder under versions/ (apply)")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--wait", type=float, default=HEALTH_WAIT_S)
    ap.add_argument("--resume", action="store_true", help="finish a switch that was cut off (started by the guard)")
    a = ap.parse_args(argv)
    if a.action == "resume":       # the service unit's guard: never fails the start
        if os.name == "nt":        # the service's failure command while a switch runs (gw/updater_win.py)
            from . import updater_win
            try:
                print("update resume:", updater_win.resume_by_failure(os.path.abspath(a.data_dir)))
            except Exception as e:
                print("update resume:", type(e).__name__)
        else:
            try:
                print("update guard:", resume(os.path.abspath(a.data_dir)))
            except Exception as e:
                print("update guard:", type(e).__name__)
        return 0
    if not a.to:
        ap.error("--to is required")
    from .updatecheck import _VERSION
    if not _VERSION.fullmatch(a.to):    # a version folder's name only: "..", "base" or a path would leave versions/
        ap.error(f"--to {a.to!r} isn't a version number")
    if os.name == "nt":            # the Windows installer's layout (gw/updater_win.py), run by its scheduled task
        from . import updater_win
        lay = updater_win.layout(sys.executable) if getattr(sys, "frozen", False) else None
        if not lay:
            print("This isn't the Windows installer's layout; nothing changed.", file=sys.stderr)
            return 1
        res = updater_win.apply(lay[0], a.to, os.path.abspath(a.data_dir), wait=a.wait,
                                after=updater_win.after_switch)
        print(message(res))
        return 0 if res.get("outcome") == "updated" else 1
    lay = layout(running=not a.resume)
    if not lay:
        print("This isn't the one-line install's layout; nothing changed.", file=sys.stderr)
        return 1
    res = apply(lay[0], a.to, os.path.abspath(a.data_dir), wait=a.wait, resume=a.resume)
    print(message(res) or res.get("outcome"))
    return 0 if res.get("outcome") == "updated" else 1
