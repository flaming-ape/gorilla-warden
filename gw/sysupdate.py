# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Update now on a Linux system install: the root step (initech, Nov 17, answer (c): a button that asks for the admin
password, then updates; docs/system-account-design.md section 9).

The program lives in /opt/gorilla-warden, root's, so nothing running as an agent or as the service account can
replace it. Installing a new version therefore needs root, and the root step must not be steered by the service: a
compromised service account could ask for anything. So the root step takes ONE thing from outside, a version
number, and does every check itself:

  1. the number must be a plain version (updatecheck._VERSION) and newer than the version installed: never a
     downgrade to an older, maybe vulnerable, release;
  2. the signed release list is fetched by root itself from the built-in address (updatecheck.MANIFEST_URL; never
     an address from the service's settings file, which the service account can change), its signature checked
     with the release keys built into THIS program, and it must not have expired;
  3. the version must be in that list with a download for this machine; the archive is downloaded (https only,
     each redirect checked) and refused unless its SHA-256 matches the signed list;
  4. it is unpacked into /opt/gorilla-warden/versions/<ver> by the per-user updater's own code (gw/updater.py
     unpack: tarfile's "data" filter, the app must start), root's and readable by everyone (umask 022).

Then the switch (`switch`), the per-user updater's own (gw/updater.py apply: copy the database, point current at
the new version, rewrite the unit and restart, the deep check, back to the old version if it fails), with two
differences, because the data folder belongs to the service account (which could plant a link there for root to
write through):
  - the switch file and the result go to root's own folder, STATE (0755, nothing secret in them);
  - the database copy is made by a child process that has dropped to the service account (its own folder, its own
    files), never by root.

A program of another account holding one of Warden's ports (before the switch, or squatting while the service
restarts) can't answer the check for it: the ports must be the service account's (service.ports_are_the_services)
before the switch and after every check that passes.

The command: `gorilla-warden update system --to <ver>` (main; root only), prepare then switch; its outcome is always
in STATE/update-result.json (0644), also when nothing changed, and the dashboard takes it in once (take_result:
the file is root's, so it stays; the one taken is known by its start time).

The hand-off (Linux): the dashboard's POST /api/update-now (gw/ui.py update_now) goes to the clicking user's tray
with its next programs report; the tray runs `pkexec <root's program> update system --to <ver>` (gw/tray.py
start_update_now): the desktop's own administrator password prompt. The button: Settings > Updates and prices
(Linux system install only; on-screen, waiting for the initech's OK). macOS: the root step is *_mac below (the signed
list's .pkg, checked by macOS's pkgutil to be signed by Flaming Ape LLC's Developer ID (MAC_TEAM_ID), through
`installer`, the old app kept and put back on failure; docs/system-account-design.md); its
menu-bar hand-off and administrator dialog aren't built yet. Proven in a VM by harness/vm_system_proof.py part C (harness/vm_update_now.py:
a proof build, pkexec in a terminal) once the initech runs it.

A switch cut off (a power loss, the root step killed): the system unit's guard (service.SYS_GUARD, run as root by
`ExecStartPre=-+` before every start of the service) runs the old, known good program named in root's switch file
with `update system --guard` (`guard`), which starts `update system --resume --to <ver>` in a transient system unit:
the per-user updater's resume (updater.apply resume=True: done again from the start, or the going back finished),
without the database copy (made before the cut) and without the "newer than installed" and ports-first checks
(`current` may already be the new version, and a broken one may never hold the ports); the ports are still checked
after every check that passes. At most updater.MAX_RESUMES times, then left as it is, said on the dashboard
(updater.gave_up_result) and that version never offered again.
"""
import asyncio
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from . import updatecheck, updater
from .updater import UpdateError

SYS_LIB = "/opt/gorilla-warden"
STATE = "/var/lib/gorilla-warden-update"     # root's: the switch file and the result (not the service's StateDirectory)
MAC_APP = "/Library/GorillaWarden/app"      # the .pkg's (packaging/make_macos_pkg.py APP)
MAC_STATE = "/Library/Application Support/GorillaWarden Update"     # root's, as STATE
MAC_INSTALLER_TIMEOUT_S = 900.0
MAC_UPDATING = "updating"   # in MAC_STATE while `installer` runs: the .pkg's postinstall doesn't open the dashboard
# Flaming Ape LLC's Apple Team ID: Update now installs only a .pkg that macOS's pkgutil says is signed by an
# Apple-issued "Developer ID Installer" certificate with this Team ID (1.1 list #3, initech, Nov 25; Mac signing plan,
# Nov 18). A proof build that installs a test-signed .pkg changes this line on a branch that is never merged
# (tests/test_sysupdate_mac.py checks the real one, so the gate stops such a branch).
MAC_TEAM_ID = "3M7SZDD3AJ"
MAC_PKGUTIL = "/usr/sbin/pkgutil"
MAC_PKGUTIL_TIMEOUT_S = 120.0
# again (the user clicked Update now in it; packaging/make_macos_pkg.py UPDATING)
RECHECK_WAIT_S = 10.0       # the check once more, after the ports are known to be the service's


def check_request(ver, lib: str = SYS_LIB) -> str:
    """The version asked for, only if it is a plain version number newer than the one installed."""
    if not isinstance(ver, str) or not updatecheck._VERSION.fullmatch(ver):
        raise UpdateError("not a version number")
    cur = updater._target(lib, "current")
    if not cur or not updatecheck._VERSION.fullmatch(cur):
        raise UpdateError(f"no installed version found in {lib}")
    if updatecheck._vt(ver) <= updatecheck._vt(cur):
        raise UpdateError(f"version {ver} isn't newer than the installed {cur}; nothing changed")
    return cur


def pick_download(p: dict, ver: str, name: str, now: float) -> dict:
    """The verified list's download of `ver` for this machine (`name`, e.g. linux-x86_64)."""
    if p["expires"] < now:
        raise UpdateError("the signed release list has expired; nothing changed")
    entry = next((v for v in p.get("versions", []) if v["version"] == ver), None)
    if entry is None:
        raise UpdateError(f"version {ver} isn't in the signed release list; nothing changed")
    dl = next((d for d in entry.get("downloads", []) if d["os"] == name), None)
    if dl is None:
        raise UpdateError(f"version {ver} has no download for this computer ({name}); nothing changed")
    return dl


async def prepare(ver: str, lib: str = SYS_LIB, keys=None, fetch_list=None, download=None, unpack=None,
                  name: str | None = None, clock=time.time) -> str:
    """Root: steps 1-4 above. Returns the unpacked app's path. Raises UpdateError (nothing changed)."""
    check_request(ver, lib)
    name = name or updater.download_name()
    if not name:
        raise UpdateError("updates aren't available for this computer's processor")
    try:
        raw = await (fetch_list or updatecheck.fetch_list)(updatecheck.MANIFEST_URL)
        p = updatecheck.verify(raw, keys)
    except updatecheck.ManifestError as e:
        raise UpdateError(f"{e}; nothing changed") from None
    except Exception as e:              # no network, DNS, a timeout: said plainly
        raise UpdateError("couldn't get the list of signed versions; nothing changed. Check this computer's internet "
                          f"connection, then try again later.\nAdvanced: {type(e).__name__}") from None
    dl = pick_download(p, ver, name, clock())
    archive = os.path.join(lib, "versions", f".dl-{ver}.{os.getpid()}.tar.gz")
    old_mask = os.umask(0o022)          # root's files, readable by the service account
    try:
        try:
            await (download or updatecheck.download)(dl["url"], archive, dl["sha256"])
        except updatecheck.ManifestError as e:
            raise UpdateError(f"{e}; nothing changed") from None
        except Exception as e:
            raise UpdateError(f"couldn't download version {ver}; nothing changed. Check this computer's internet "
                              f"connection, then try again later.\nAdvanced: {type(e).__name__}") from None
        return await asyncio.to_thread(unpack or updater.unpack, lib, ver, archive)
    finally:
        os.umask(old_mask)
        try:
            os.remove(archive)
        except OSError:
            pass


def state_folder(path: str = STATE, euid=None) -> str:
    """Root's own folder for the switch file and the result: made 0755, refused if it is a link or not root's."""
    euid = os.geteuid() if euid is None else euid
    os.makedirs(path, mode=0o755, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != euid:
        raise UpdateError(f"{path} isn't a folder of this administrator's; nothing changed")
    os.chmod(path, 0o755)
    return path


AS_ACCOUNT_TIMEOUT_S = 600.0


def as_account(acct, fn, *args, timeout: float = AS_ACCOUNT_TIMEOUT_S) -> None:
    """fn(*args) in a forked child that has dropped to the service account (groups, group, user), so its files are
    the account's and it can't follow a link the account planted to anywhere the account couldn't write itself. The
    running service is left alone (unlike gw/sysmove.py's helper, which ends every process of the account).
    acct None (not root: tests): in this process. Raises UpdateError when the child fails."""
    if acct is None:
        fn(*args)
        return
    pid = os.fork()
    if pid == 0:                                # child: never returns into the caller's code
        code = 1
        try:
            os.closerange(3, 1 << 16)           # none of root's handles go along
            os.setgroups([])
            os.setgid(acct.pw_gid)
            os.setuid(acct.pw_uid)
            if os.getuid() == 0 or os.geteuid() == 0:
                raise OSError("still root")
            fn(*args)
            code = 0
        except BaseException:
            code = 1
        finally:
            os._exit(code)
    end = time.monotonic() + timeout
    while True:                                 # the account can stop its child (SIGSTOP): never wait forever
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        if time.monotonic() > end:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            raise UpdateError("the copy of the database (as the service account) didn't finish in time")
        time.sleep(0.05)
    if os.waitstatus_to_exitcode(status) != 0:
        raise UpdateError("the copy of the database (as the service account) failed")


def switch(ver: str, lib: str = SYS_LIB, ddir: str | None = None, state: str = STATE, install=None, check=None,
           wait: float = updater.HEALTH_WAIT_S, acct=None, euid=None, owner=None, resume: bool = False) -> dict:
    """Root, after prepare: switch the system service to versions/<ver> (gw/updater.py apply), result in `state`.
    owner: () -> None if the proxy and dashboard ports are held only by the service account, else why not (default
    service.ports_are_the_services). Checked before the switch and after every check that passes: a program of
    another account squatting a port while the service restarts could otherwise answer the check, so a broken
    version would be kept (or failures to tolerate inflated before it), or a good one undone without saying why.
    resume: finish a switch that was cut off (`guard`); only with root's switch file for this version (apply)."""
    from . import service
    ddir = ddir or service.SYS_DATA
    if resume:                          # the switch file (root's) was written after this check passed
        if not isinstance(ver, str) or not updatecheck._VERSION.fullmatch(ver):
            raise UpdateError("not a version number")
    else:
        check_request(ver, lib)         # newer than the installed one here too: never a switch back (review Nov 17)
    state_folder(state, euid)
    if acct is None and (os.geteuid() if euid is None else euid) == 0:
        import pwd
        acct = pwd.getpwnam(service.SYS_USER)
    install = install or (lambda d, cmd: service.point_system_service(cmd))
    if owner is None:
        owner = (lambda: service.ports_are_the_services(service._settings_for_check(ddir), acct.pw_uid)) \
            if acct is not None else (lambda: None)
    why = None if resume else owner()     # cut off: the new version may be the one running, and never hold them
    if why:
        raise UpdateError(f"not updated: {why}. Make sure Gorilla Warden is running (the dashboard opens), then "
                          "click Update now again.\nAdvanced, in a terminal: sudo gorilla-warden service status")
    if resume:      # never asked again of whatever answers now (the unchecked new version, or a squatter at
        # boot): what was taken before the first switch, kept in root's switch file (review Nov 18)
        before = updater.kept_failures(state, ver) or set()
    else:           # asked of the service itself (its ports checked above)
        before = (service.deep_failures(ddir) or set()) if check is None else set()
    if check is None:
        check, back = (lambda d, w: service.check(d, w, deep=True, tolerate=before)), \
            (lambda d, w: service.check(d, w))
    else:
        back = check

    def owned(c):
        def run(d, w):
            ok, why = c(d, w)
            if not ok:
                return ok, why
            held = owner()
            if held:
                return False, f"something answered, but {held}"
            # the service holds the ports now and never lets go of them while it runs, so this answer is its own
            # (the first could have come from a program that held a port for a moment, then let go)
            ok, why = c(d, min(w, RECHECK_WAIT_S))
            held = owner() if ok else None      # and still the service's (review: it could have died in between)
            return (False, f"something answered, but {held}") if held else (ok, why)
        return run

    def backup(d, v):
        as_account(acct, updater.backup_db, d, v)
        return os.path.join(d, "backups", "updates", f"before-{v}.db")
    return updater.apply(lib, ver, ddir, install=install, check=owned(check), back_check=owned(back), wait=wait,
                         state=state, backup=backup, resume=resume, keep={"tolerate": sorted(before)})


def unfinished(state: str = STATE) -> tuple[str, bool] | None:
    """A switch still in root's folder: (its version, running now?), else None. Not running: one cut off, which the
    guard finishes at the service's next start. Root's switch file is 0644 in a 0755 folder: the dashboard reads it
    too."""
    m = updater.read_mark(state)
    if not m:
        return None
    info = m[1]
    live = info.get("boot") == updater.boot_id() and isinstance(info.get("pid"), int) and updater._alive(info["pid"])
    return info["to"], bool(live)


def busy_reason(pending: tuple[str, bool]) -> str:
    ver, live = pending
    if live:
        return f"the update to {ver} is being switched over right now; nothing changed. Try again in a few minutes"
    return (f"the update to {ver} was cut off (for example by a restart) and isn't finished yet; nothing changed. "
            f"Restarting the computer finishes it.\nAdvanced, in a terminal: sudo systemctl restart {service_unit()}")


def service_unit() -> str:
    from . import service
    return f"{service.NAME}.service"


def run(ver: str, lib: str = SYS_LIB, state: str = STATE, prepare_fn=None, switch_fn=None, clock=time.time,
        resume: bool = False) -> dict:
    """Root: `gorilla-warden update system --to <ver>` (Update now's admin step): prepare, then switch. The outcome
    is always in state/update-result.json for the dashboard (take_result), also when nothing changed. resume: the
    guard's `--resume`: the switch only (prepared before the cut)."""
    os.umask(0o022)         # the result must be readable by the service account, whatever umask the prompt left
    state_folder(state)
    started = clock()
    try:
        if resume:
            return (switch_fn or switch)(ver, lib, state=state, resume=True)
        pending = unfinished(state)     # never a second switch over one the guard still has to finish: its switch
        if pending:                     # file (old version, failures to tolerate, tries) would be replaced (review Nov 18)
            raise UpdateError(busy_reason(pending))
        asyncio.run((prepare_fn or prepare)(ver, lib))
        return (switch_fn or switch)(ver, lib, state=state)
    except Exception as e:      # before anything switched (apply writes its own outcome once it runs): e.g. settings
        # the service account made unreadable; said on the dashboard, not lost (security review, Nov 17)
        if resume:      # cut off before: the links may already be on the new version, so never "nothing changed"
            why = str(e) if isinstance(e, UpdateError) else f"something went wrong\nAdvanced: {type(e).__name__}"
        else:
            why = str(e) if isinstance(e, UpdateError) else \
                f"couldn't start the update; nothing changed. Try again later.\nAdvanced: {type(e).__name__}"
        res = {"to": ver, "outcome": "not_started", "reason": why, "started": started, "finished": clock()}
        if resume:
            res["resumed"] = True       # updater.message: "may be running either version"
        updater.write_result(state, res)
        return res


def guard_app(app: str, lib: str = SYS_LIB) -> bool:
    """The program a switch file names may be run by the guard as root only if it is a version's program under lib
    (the one-line install's and the switch's own layout), with no way out of it (no "..", no link out)."""
    versions = os.path.join(lib, "versions")
    if not isinstance(app, str) or ".." in app.split("/") or os.path.basename(app) != "gorilla-warden":
        return False
    folder = os.path.dirname(app)
    if os.path.dirname(folder) != versions or not updatecheck._VERSION.fullmatch(os.path.basename(folder)):
        return False
    real = os.path.realpath(app)
    return real.startswith(os.path.realpath(versions) + os.sep) and os.path.isfile(real) and os.access(real, os.X_OK)


def guard(state: str = STATE, lib: str = SYS_LIB, run=subprocess.run, clock=time.time, alive=None,
          euid=None) -> str:
    """Root, before every start of the system service (service.SYS_GUARD; never fails the start): a switch cut off
    is started again in its own transient system unit (`update system --resume`), as updater.resume does for the
    per-user service. Only root's own folder is read, and only a version's program under lib is ever started."""
    try:
        state_folder(state, euid)
    except (OSError, UpdateError):
        return "none"           # not root's folder (or none): no switch of root's to finish
    mark = updater.read_mark(state)
    if mark and not (guard_app(mark[0], lib) and updatecheck._VERSION.fullmatch(mark[1]["to"])):
        updater.clear_mark(state)
        return "refused"

    def command(app, info, unit):
        return ["systemd-run", "--collect", "--quiet", unit,
                "--description=Gorilla Warden update (finishing an interrupted Update now)", "--",
                app, "update", "system", "--resume", "--to", info["to"]]
    return updater.resume(state, run=run, clock=clock, alive=alive, command=command)


def state_dir() -> str:
    return MAC_STATE if sys.platform == "darwin" else STATE


# ------------------------------------------------------------------ macOS (the .pkg's system install)
def mac_installed(app: str = MAC_APP) -> str:
    """The version in the installed app (its _internal/VERSION, root's like the rest of the app): the file's first
    word, as every build writes "0.6.4 (abc1234)" (packaging/build_bundle.py; Mac mini, Nov 23: the whole line
    was read, so no Mac could ever Update now and the tray said nothing)."""
    try:
        with open(os.path.join(app, "_internal", "VERSION"), encoding="utf-8") as f:
            cur = (f.read(64).split() or [""])[0]
    except OSError:
        cur = ""
    if not updatecheck._VERSION.fullmatch(cur):
        raise UpdateError(f"no installed version found in {app}")
    return cur


def mac_check_request(ver, app: str = MAC_APP) -> str:
    if not isinstance(ver, str) or not updatecheck._VERSION.fullmatch(ver):
        raise UpdateError("not a version number")
    cur = mac_installed(app)
    if updatecheck._vt(ver) <= updatecheck._vt(cur):
        raise UpdateError(f"version {ver} isn't newer than the installed {cur}; nothing changed")
    return cur


# The initech's words (1.1 review item 7, Dec 7), shown as "The update to X wasn't installed, because ..." (updater.message)
_NOT_OURS = ("because its installer isn't signed by Flaming Ape LLC, the maker of Gorilla Warden. Nothing changed. "
             "Try again later. If it keeps happening, use Report a bug")


def mac_pkg_signer(pkg: str, team: str = MAC_TEAM_ID, run=None) -> None:
    """Root, macOS: raise UpdateError (plain words, details on the Advanced line) unless `pkgutil --check-signature`
    says the .pkg is signed by a certificate Apple issued (its Developer ID chain, which pkgutil checks up to Apple's
    root) and the signer, certificate 1, is a "Developer ID Installer" with Team ID `team`. The .pkg is in root's own
    0700 folder (prepare_mac), so what is checked here is what `installer` gets."""
    run = run or (lambda c: subprocess.run(c, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                           timeout=MAC_PKGUTIL_TIMEOUT_S,
                                           env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C", "LANG": "C"}))
    try:
        r = run([MAC_PKGUTIL, "--check-signature", pkg])
        out = r.stdout or ""
        rc = r.returncode
    except Exception as e:
        raise UpdateError("couldn't check who signed this update's installer, so it wasn't installed; nothing changed. "
                          f"Try again later; if it keeps happening, use Report a bug.\nAdvanced: {type(e).__name__}") \
            from None
    status, signer = "", ""
    lines = out.splitlines()
    for i, line in enumerate(lines):
        t = line.strip()
        if t.startswith("Status:") and not status:
            status = t[len("Status:"):].strip()
        elif t == "Certificate Chain:":
            nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
            signer = nxt[3:].strip() if nxt.startswith("1. ") else ""
            break
    prefix = "Developer ID Installer: "
    got_team = ""
    if signer.startswith(prefix) and signer.endswith(")") and " (" in signer:
        got_team = signer[signer.rindex(" (") + 2:-1]
    trusted = status.startswith("signed by a developer certificate issued by Apple")
    if rc == 0 and trusted and signer.startswith(prefix) and got_team == team:
        return
    seen = f"Team ID {got_team}" if got_team else f"signer {signer or 'none'}"
    raise UpdateError(f"{_NOT_OURS}\nAdvanced: pkgutil --check-signature: exit {rc}, status {status or 'none'}, "
                      f"{seen} (expected a Developer ID Installer certificate with Team ID {team})")


async def prepare_mac(ver: str, app: str = MAC_APP, state: str = MAC_STATE, keys=None, fetch_list=None,
                      download=None, machine=None, clock=time.time, euid=None, run=None) -> str:
    """Root, macOS: steps 1-3 above for the signed list's "macos" download (the arm64 .pkg), into a new 0700 folder
    of root's in `state`, then the signer check (mac_pkg_signer; `run` stands in for pkgutil in tests). Returns the
    .pkg's path. Raises UpdateError (nothing changed, the download removed)."""
    mac_check_request(ver, app)
    if (machine or platform.machine)() != "arm64":
        raise UpdateError("updates are built for Apple-silicon Macs only (this one has an Intel processor); "
                          "nothing changed")
    try:
        raw = await (fetch_list or updatecheck.fetch_list)(updatecheck.MANIFEST_URL)
        p = updatecheck.verify(raw, keys)
    except updatecheck.ManifestError as e:
        raise UpdateError(f"{e}; nothing changed") from None
    except Exception as e:
        raise UpdateError("couldn't get the list of signed versions; nothing changed. Check this computer's internet "
                          f"connection, then try again later.\nAdvanced: {type(e).__name__}") from None
    dl = pick_download(p, ver, "macos", clock())
    d = tempfile.mkdtemp(prefix=".dl-", dir=state_folder(state, euid))     # root's 0700, a new name
    pkg = os.path.join(d, f"gorilla-warden-{ver}.pkg")
    try:
        await (download or updatecheck.download)(dl["url"], pkg, dl["sha256"])
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        if isinstance(e, updatecheck.ManifestError):
            raise UpdateError(f"{e}; nothing changed") from None
        raise UpdateError(f"couldn't download version {ver}; nothing changed. Check this computer's internet "
                          f"connection, then try again later.\nAdvanced: {type(e).__name__}") from None
    try:
        mac_pkg_signer(pkg, run=run)
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return pkg


def switch_mac(ver: str, pkg: str, app: str = MAC_APP, state: str = MAC_STATE, ddir: str | None = None,
               run=None, check=None, owner=None, backup=None, restart=None, reinstall=None,
               wait: float = updater.HEALTH_WAIT_S, euid=None, clock=time.time) -> dict:
    """Root, macOS: install the checked .pkg with the system's `installer` (its postinstall reinstalls and restarts
    the service, gw/service.py install_system_mac), then the deep check. The database is copied first (as the service
    account) and the old app kept next to it, so a version that doesn't answer is undone: the old app put back and
    the service reinstalled from it. Run from the app `installer` replaces: everything the check and the way back need
    is loaded before (deep_failures, owner), and any failure after it goes back. Result in `state` (the dashboard takes it in: take_result)."""
    from . import service
    ddir = ddir or service.MAC_SYS_DATA
    frm = mac_check_request(ver, app)
    state_folder(state, euid)
    acct = None
    if (os.geteuid() if euid is None else euid) == 0:
        import pwd
        acct = pwd.getpwnam(service.MAC_SYS_USER)
    if owner is None:
        owner = (lambda: service.ports_are_the_services(service._settings_for_check(ddir), acct.pw_uid)) \
            if acct is not None else (lambda: None)
    why = owner()
    if why:
        raise UpdateError(f"not updated: {why}. Make sure Gorilla Warden is running (the dashboard opens), then "
                          "click Update now again.\nAdvanced, in a terminal: sudo gorilla-warden service status")
    if check is None:
        before = service.deep_failures(ddir) or set()
        check = lambda: service.check(ddir, wait, deep=True, tolerate=before)        # noqa: E731
    run = run or (lambda c: subprocess.run(c, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                           timeout=MAC_INSTALLER_TIMEOUT_S))
    restart = restart or (lambda: run(["launchctl", "kickstart", "-k", f"system/{service.MAC_LABEL}"]))
    started = clock()
    res = {"from": frm, "to": ver, "started": started}

    def done(outcome, **kw):
        res.update(outcome=outcome, finished=clock(), **kw)
        updater.write_result(state, res)
        return res

    def answers():
        ok, why = check()
        held = owner() if ok else None
        return (False, f"something answered, but {held}") if held else (ok, why)

    problem = service.program_problem([os.path.join(app, "gorilla-warden")]) if acct is not None else None
    if problem:      # root copies and renames there: only root's own folder (review, Nov 18)
        return done("not_started", reason=f"the installed app's folder isn't safe to update ({problem}); nothing "
                                          "changed")
    old = os.path.join(os.path.dirname(app), f".app-{frm}")
    try:
        (backup or (lambda: as_account(acct, updater.backup_db, ddir, frm)))()
        shutil.rmtree(old, ignore_errors=True)
        shutil.copytree(app, old, symlinks=True)        # root's app (checked above): nothing to follow
    except Exception as e:
        shutil.rmtree(old, ignore_errors=True)
        return done("not_started", reason=f"couldn't keep a copy of {frm} first; nothing changed. Try again later; if it "
                                                  f"keeps happening, use Report a bug.\nAdvanced: {type(e).__name__}")
    # from here on every failure, an exception included (settings the service account swapped, a module that
    # couldn't load from the replaced app), ends in going back: never "nothing changed" with the new app in place
    quiet = os.path.join(state, MAC_UPDATING)
    try:
        try:        # best effort: without it the postinstall just opens the dashboard page once more
            with open(quiet, "w", encoding="utf-8") as f:
                f.write(f"{ver}\n")
        except OSError:
            pass
        try:
            r = run(["/usr/sbin/installer", "-pkg", pkg, "-target", "/"])
        finally:
            try:
                os.remove(quiet)
            except OSError:
                pass
        rc = r.returncode
        got = None
        try:
            got = mac_installed(app)
        except UpdateError:
            pass
        if rc != 0 or got != ver:
            ok, why = False, f"the installer stopped ({rc})"
        else:
            # restarted whatever the postinstall did: the service runs the program at the same path, now the new one
            # (a postinstall that stopped half-way would otherwise leave the old version running and answering)
            restart()
            ok, why = answers()
    except Exception as e:
        ok, why = False, f"the check after installing failed\nAdvanced: {type(e).__name__}"
    if ok:
        shutil.rmtree(old, ignore_errors=True)
        shutil.rmtree(os.path.dirname(pkg), ignore_errors=True)
        return done("updated")
    # back to the old app: put it in place, reinstall the service with it (its own plist and settings), ask again
    failed = os.path.join(os.path.dirname(app), f".app-failed-{ver}")
    back_ok = False
    try:
        shutil.rmtree(failed, ignore_errors=True)
        if os.path.lexists(app):
            os.rename(app, failed)
        os.rename(old, app)
        try:
            (reinstall or (lambda: run(["/usr/bin/env", "-u", "SUDO_USER", os.path.join(app, "gorilla-warden"),
                                        "service", "install", "--system", "--no-check"])))()
        except (OSError, subprocess.SubprocessError):
            pass
        restart()
        back_ok, _ = answers()
    except Exception:
        back_ok = False
    shutil.rmtree(failed, ignore_errors=True)
    shutil.rmtree(os.path.dirname(pkg), ignore_errors=True)
    return done("rolled_back", reason=why, back_ok=back_ok)


def run_mac(ver: str, state: str = MAC_STATE, prepare_fn=None, switch_fn=None, clock=time.time) -> dict:
    """Root, macOS: `gorilla-warden update system --to <ver>`; the outcome always in state/update-result.json."""
    os.umask(0o022)
    started = clock()
    try:
        state_folder(state)
        pkg = asyncio.run((prepare_fn or prepare_mac)(ver))
        return (switch_fn or switch_mac)(ver, pkg, state=state)
    except Exception as e:
        why = str(e) if isinstance(e, UpdateError) else \
            f"couldn't start the update; nothing changed. Try again later.\nAdvanced: {type(e).__name__}"
        res = {"to": ver, "outcome": "not_started", "reason": why, "started": started, "finished": clock()}
        try:
            updater.write_result(state, res)
        except OSError:
            pass
        return res


def take_result(reg, state: str | None = None) -> dict | None:
    """The dashboard (service account): the root step's outcome, once. The file is root's, so it stays; the one
    already taken in is known by its start time."""
    try:
        with open(os.path.join(state or state_dir(), updater.RESULT), encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(res, dict) or not isinstance(res.get("started"), (int, float)):
        return None
    if reg.get_setting("updates_sys_taken") == repr(res["started"]):
        return None
    reg.set_setting("updates_sys_taken", repr(res["started"]))
    return updater.record(reg, res)


def main(argv: list[str]) -> int:
    """`gorilla-warden update system --to <ver>`: run as root by the admin prompt (pkexec) from the desktop tray."""
    import argparse
    ap = argparse.ArgumentParser(prog="gorilla-warden update system",
                                 description="Install a newer signed version on this computer's system install "
                                             "(Update now; needs the administrator).")
    ap.add_argument("--to", help="the version on offer, e.g. 0.6.5")
    ap.add_argument("--guard", action="store_true", help=argparse.SUPPRESS)     # the system unit's, before each start
    ap.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)    # started by the guard
    a = ap.parse_args(argv)
    if a.guard:
        if os.name == "nt" or sys.platform == "darwin" or os.geteuid() != 0:
            return 0
        old = os.umask(0o022)   # a give-up's result must be readable by the service account (take_result)
        try:
            print("update guard:", guard())
        except Exception as e:      # never fails the start of the service
            print("update guard:", type(e).__name__)
        finally:
            os.umask(old)
        return 0
    if not a.to:
        ap.error("--to is required")
    if not updatecheck._VERSION.fullmatch(a.to):
        ap.error(f"--to {a.to!r} isn't a version number")
    if os.name == "nt" or os.geteuid() != 0:
        print("Run this as the administrator (Update now asks for the password).", file=sys.stderr)
        return 1
    if a.resume and sys.platform == "darwin":
        ap.error("--resume is the Linux system unit's")
    res = run_mac(a.to) if sys.platform == "darwin" else run(a.to, resume=a.resume)
    print(updater.message(res) or res.get("outcome"))
    return 0 if res.get("outcome") == "updated" else 1
