# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Run Gorilla Warden as a native background service: starts by itself, restarts if it fails.

    gorilla-warden service install      [--data-dir DIR] [--no-check]   # then waits until it answers (see check)
    gorilla-warden service uninstall    [--purge]     # --purge also deletes settings, usage history and keys
    sudo gorilla-warden service install --system      # Linux: its own system account (docs/system-account-design.md)
    sudo gorilla-warden service uninstall --system [--purge]     # --purge: its folder and the account too
    gorilla-warden service status
    gorilla-warden service check        [--wait 30]   # waits until it answers; else says why, exit 1 (installers)
    gorilla-warden service check-folders [--program-dir DIR] [--data-dir DIR] [--data-dir-out FILE]
                                                       # Windows: would install refuse them? (the installer)
(from source: python -m gw.app service ...)

  Windows  a Windows Service ("Gorilla Warden"), automatic start at boot, restart on failure. Needs an
           administrator prompt. Runs as LocalSystem with its data in %ProgramData%\\GorillaWarden; the
           master key is kept by the service itself (a user's Credential Manager isn't visible to services).
  macOS    a LaunchAgent for the signed-in user: starts at login, restarted by launchd if it exits with an
           error. The master key stays in that user's Keychain, which is only unlocked after login.
  Linux    a systemd user service, started at boot when "linger" is on (turned on here when allowed),
           restarted on failure. Same layout as the live instance on the dev machine.

Uninstall stops and removes the service. Settings, usage history and the master key are kept unless
--purge is given (then they're deleted after a typed confirmation).
"""
import argparse
import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

NAME = "gorilla-warden"
WIN_NAME = "GorillaWarden"
WIN_RESUME_NAME = "GorillaWardenSwitch"    # only while an update's switch runs (gw/updater_win.py)
# the Windows service's addresses, for the trays: its data folder (and config) is closed to standard users, and to
# administrators' unelevated trays, so a tray read the defaults and missed any other port (probe round 19)
ADDR_KEY = r"SOFTWARE\Flaming Ape\Gorilla Warden"
MAC_LABEL = "com.flamingape.gorilla-warden"
MAC_TRAY_LABEL = MAC_LABEL + ".tray"     # the menu-bar item (gw/tray_mac.py): its own LaunchAgent, GUI session only


def self_cmd() -> list[str]:
    """How to start this program again (child processes, services): the bundled app, or python -m gw.app."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "gw.app"]


def app_root() -> str | None:
    """Folder that must be the working directory for `python -m gw.app` (None for the bundled app)."""
    if getattr(sys, "frozen", False):
        return None
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def platform() -> str:
    return "windows" if os.name == "nt" else "macos" if sys.platform == "darwin" else "linux"


def default_data_dir(plat: str | None = None) -> str:
    if (plat or platform()) == "windows":
        return os.path.join(os.environ.get("ProgramData") or r"C:\ProgramData", "GorillaWarden")
    from .app import data_dir
    return data_dir()


# ------------------------------------------------------------------ service definitions (pure; unit-tested)
# runs before every start (systemd quoting: $$ is $); $0 is the data folder. Nothing to do unless an update's
# switch left its file there; then the old version's app named on its first line decides (`update resume`).
GUARD = ('f="$$0/update-switch"; [ -f "$$f" ] || exit 0; read -r app < "$$f"; '
         '[ -x "$$app" ] && exec "$$app" update resume --data-dir "$$0"; exit 0')

def systemd_unit(cmd: list[str], ddir: str, cwd: str | None = None) -> str:
    if any(c in x for x in cmd + [ddir, cwd or ""] for c in "\n\r"):     # a line break would add unit lines
        raise ServiceError("A folder name with a line break in it can't be used for the service. Rename the "
                           "folder, or choose another one.")
    if any(c in cmd[0] for c in "\"'\\\t"):        # systemd refuses these in the program's path however quoted
        raise ServiceError(f"systemd can't start a program from {cmd[0]!r} (quote, backslash or tab in its path). "
                           "Move Gorilla Warden to a folder without them.")
    # the program's own path: systemd expands no $VAR in it, so $ stays single there (and only there)
    q = " ".join([_sh_quote(cmd[0], dollar=False)] + [_sh_quote(c) for c in cmd[1:] + ["--no-browser", "--data-dir",
                                                                                         ddir]])
    # WorkingDirectory takes the path as is (quotes would be part of it); only % (specifiers) needs doubling
    wd = f"WorkingDirectory={cwd.replace('%', '%%')}\n" if cwd else ""
    return f"""[Unit]
Description=Gorilla Warden (spend and usage control for AI agents)
After=network-online.target
# agents are pointed at Gorilla Warden: never give up restarting it (the default stops after 5 starts in 10 s)
StartLimitIntervalSec=0

[Service]
{wd}# an automatic update cut off half-way (gw/updater.py update-switch): its old version finishes it
ExecStartPre=-/bin/sh -c '{GUARD}' {_sh_quote(ddir)}
ExecStart={q}
Restart=always
RestartSec=3
# stopping: the supervisor ends its processes within a second; don't wait the default 90 s if it can't
TimeoutStopSec=20

[Install]
WantedBy=default.target
"""


# Linux system service (docs/system-account-design.md section 2, initech, Nov 13): Warden runs as its own system account,
# so a program running as the user (an agent) can't read its data folder, add a sign-in or stop it.
SYS_USER = NAME                                   # useradd --system ... gorilla-warden
SYS_STATE = f"/var/lib/{NAME}"                    # StateDirectory: made and chowned by systemd, 0700
SYS_DATA = f"{SYS_STATE}/data"
SYS_KEYS = f"{SYS_STATE}/keys"                    # key_store = "file", outside the data folder (backups)
SYS_RUN = f"/run/{NAME}"                          # public, read-only facts for the tray (addresses.json)
SYS_UNIT = f"/etc/systemd/system/{NAME}.service"
SYS_TRAY = f"/etc/xdg/autostart/{NAME}-tray.desktop"   # every user's tray icon at login (gw/tray_linux.py)
SYS_LIB = f"/opt/{NAME}"                          # root's program folder (gw/sysupdate.py SYS_LIB)
SYS_UPDATE_STATE = f"/var/lib/{NAME}-update"      # root's Update now folder (gw/sysupdate.py STATE)
# Update now cut off by a power loss (gw/sysupdate.py guard): root's switch file names the old, known good program
# under SYS_LIB/versions; only such a path (one level, root's, no link) is run, as root ("+" below), and only to
# finish or undo that switch.
SYS_GUARD = ('f="$$0/update-switch"; [ -f "$$f" ] || exit 0; read -r app < "$$f"; '
             'case "$$app" in *..*|"$$1"/versions/*/*/*) exit 0;; "$$1"/versions/*/gorilla-warden) ;; *) exit 0;; '
             'esac; d=$$(dirname "$$app"); [ ! -L "$$d" ] && [ -O "$$d" ] && [ ! -L "$$app" ] && [ -O "$$app" ] && '
             '[ -x "$$app" ] && exec "$$app" update system --guard; exit 0')


def systemd_system_unit(cmd: list[str], cwd: str | None = None) -> str:
    """The system unit: User= the service account, its data in /var/lib, the user's homes hidden from it. The
    program must sit outside every home (ProtectHome hides them, and a program the user can change is no guard)."""
    if any(c in x for x in cmd + [cwd or ""] for c in "\n\r"):
        raise ServiceError("A folder name with a line break in it can't be used for the service. Rename the "
                           "folder, or choose another one.")
    if any(c in cmd[0] for c in "\"'\\\t"):
        raise ServiceError(f"systemd can't start a program from {cmd[0]!r} (quote, backslash or tab in its path). "
                           "Move Gorilla Warden to a folder without them.")
    for x in [cmd[0]] + ([cwd] if cwd else []):
        if os.path.abspath(x).split(os.sep)[1:2] in (["home"], ["root"], ["tmp"]):
            raise ServiceError(f"The system service can't run Gorilla Warden from {x}: a program in a home or "
                               "temporary folder can be changed by that user, and the service can't see it. Install "
                               "it to /opt/gorilla-warden first.")
    q = " ".join([_sh_quote(cmd[0], dollar=False)] + [_sh_quote(c) for c in cmd[1:] + ["--no-browser", "--data-dir",
                                                                                         SYS_DATA]])
    wd = f"WorkingDirectory={cwd.replace('%', '%%')}\n" if cwd else ""
    return f"""[Unit]
Description=Gorilla Warden (spend and usage control for AI agents)
After=network-online.target
Wants=network-online.target
# agents are pointed at Gorilla Warden: never give up restarting it (the default stops after 5 starts in 10 s)
StartLimitIntervalSec=0

[Service]
User={SYS_USER}
Group={SYS_USER}
# its own files: the account only (data, key, log)
UMask=0077
StateDirectory={NAME} {NAME}/data {NAME}/keys
StateDirectoryMode=0700
# addresses.json for the tray and the command line: readable by everyone, nothing secret in it
RuntimeDirectory={NAME}
RuntimeDirectoryMode=0755
{wd}# Update now cut off half-way (root's {SYS_UPDATE_STATE}/update-switch): its old version finishes it, as root
ExecStartPre=-+/bin/sh -c '{SYS_GUARD}' {SYS_UPDATE_STATE} {SYS_LIB}
ExecStart={q}
Restart=always
RestartSec=3
TimeoutStopSec=20
# it never needs a user's files (Connect goes through the tray, as on Windows) or new privileges
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
PrivateDevices=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
RestrictNamespaces=yes
LockPersonality=yes
SystemCallArchitectures=native
CapabilityBoundingSet=
# netlink: glibc's address lookups (AI_ADDRCONFIG) ask the kernel which addresses this machine has
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
# not MemoryDenyWriteExecute: cffi (cryptography) may need writable+executable memory for callbacks

[Install]
WantedBy=multi-user.target
"""


def system_config(data: str = SYS_DATA, keys: str = SYS_KEYS) -> str:
    """The settings file of the system service: its database in the data folder, the master key file in keys/
    (outside the data folder, as everywhere: a copy of the data folder alone can't open the stored API keys)."""
    from .app import default_config, toml_str
    text = default_config().format(db=toml_str(f"{data}/gorilla-warden.db"), key=toml_str(f"{keys}/master.key"))
    # always the file: a service account has no keychain or Secret Service to open (on macOS "auto" means the
    # keychain, which the hidden account doesn't have)
    line = '\nkey_store = "file"     # the system service\'s own account has no keychain: the protected file above\n'
    out, n = re.subn(r"(?m)^(key_path = .*)$", lambda m: m.group(1) + line.rstrip("\n"), text, count=1)
    if not n:
        raise ServiceError("The settings template has no key_path line.")
    return out


def _changeable_by_others(st) -> bool:
    """Owned by someone other than root, or writable by a group other than root's (gid 0: root/wheel) or by
    everyone. A link's own mode means nothing; its owner still matters (it can be pointed elsewhere)."""
    import stat as st_mod
    if st.st_uid != 0:
        return True
    if st_mod.S_ISLNK(st.st_mode):
        return False
    return bool(st.st_mode & 0o002 or (st.st_mode & 0o020 and st.st_gid != 0))


def program_problem(cmd: list[str], cwd: str | None = None, lstat=os.lstat, walk=os.walk) -> str | None:
    """Why the system service mustn't run this program, or None. The service account's data is closed to the
    user, but if the user could change the program it runs (or a folder on the way to it, by renaming and
    replacing it), an agent running as that user would run its own code as the service account. So: every folder
    from / down to the program (as given and with links resolved) and everything in the app's own folder (cwd, or
    the program's folder for the bundled app) must be root's and not writable by others. On a Mac with Homebrew,
    /usr/local/lib is often the user's, and /Applications is writable by every administrator account."""
    def chain(path):
        path = os.path.abspath(path)
        out = []
        while True:
            out.append(path)
            parent = os.path.dirname(path)
            if parent == path:
                return out[::-1]
            path = parent
    program = cmd[0]
    tops = [program, os.path.realpath(program)] + ([cwd, os.path.realpath(cwd)] if cwd else [])
    for top in tops:
        for p in chain(top):
            try:
                st = lstat(p)
            except FileNotFoundError:
                continue        # not made yet: the nearest folder above it is checked, so nobody else can make it
            except OSError as e:
                return f"{p} can't be checked ({e.strerror or e})"
            if _changeable_by_others(st):
                return f"{p} can be changed by an account other than root"
    app = os.path.realpath(cwd) if cwd else os.path.dirname(os.path.realpath(program))
    if not cwd and os.path.basename(app) in ("bin", "sbin"):
        return None             # a system interpreter's folder (python -m with no app folder): chain checked above
    for d, dirs, files in walk(app):
        for n in [os.path.join(d, x) for x in dirs + files]:
            try:
                st = lstat(n)
            except FileNotFoundError:
                continue
            if _changeable_by_others(st):
                return f"{n} can be changed by an account other than root"
    return None


def refuse_changeable_program(cmd: list[str], cwd: str | None, how: str) -> None:
    problem = program_problem(cmd, cwd)
    if problem:
        raise ServiceError(f"The system service can't run Gorilla Warden from there: {problem}, so a program running "
                           f"as that account could replace what the service runs. {how}")


def _own_folder(path: str, acct, chown=None) -> None:
    """A folder of the service account's, 0700, set on a handle opened without following a link: the account owns
    the folder above (/var/lib/gorilla-warden) and could swap a name for a link to /etc between a check and a chmod
    or chown by path (second review of Update now, Nov 17: run again while the old service runs, that gave the
    account /etc)."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ServiceError(f"{path} isn't a folder; remove it and run the install again.")
        os.fchmod(fd, 0o700)
        if chown:                           # tests' stand-in
            chown(path, acct.pw_uid, acct.pw_gid)
        else:
            os.fchown(fd, acct.pw_uid, acct.pw_gid)
    finally:
        os.close(fd)


def point_system_service(cmd: list[str], cwd: str | None = None, runner: "Runner | None" = None,
                         root: str = "") -> None:
    """Update now's switch on a Linux system install (gw/sysupdate.py): only root's own files change, the unit, the
    tray entry and the command, then a restart. Never the service account's folders or settings (install_system_linux
    makes and hands those over; run again while the account's service runs, each of its by-path steps is a chance
    for the account to swap in a link)."""
    runner = runner or Runner()
    unit = systemd_system_unit(cmd, cwd)
    if not root:
        refuse_changeable_program(cmd, cwd, "Updates go to /opt/gorilla-warden, root's.")
    system_command(cmd, cwd, root)
    for path in (SYS_UNIT, SYS_TRAY):
        os.makedirs(os.path.dirname(root + path), exist_ok=True)
    _write(root + SYS_UNIT, unit)
    os.chmod(root + SYS_UNIT, 0o644)
    _write(root + SYS_TRAY, tray_autostart(cmd, None, cwd))
    os.chmod(root + SYS_TRAY, 0o644)
    runner.run(["systemctl", "daemon-reload"])
    runner.run(["systemctl", "restart", f"{NAME}.service"])


def extra_groups(user: str, own_gid: int, runner: "Runner | None" = None, group_db=None) -> list[str]:
    """The groups the service account belongs to beyond its own (audit 2, F-002): each one could give it access to
    files it shouldn't have, and a person or program in that group could reach its data. Linux: the group list
    (/etc/group). macOS: groups that name it as a member (dscl); everyone, localaccounts and the groups that include
    them (Public Folder sharing, Print Operator) cover every account on a Mac by nesting, so they don't count.
    macOS fails closed (third review, the reviewer's F-001): `dscl -search` prints nothing with exit 0 for "no groups", which
    a failed lookup can look like too, so the whole membership list is read instead. On a working Mac it always has
    lines, `admin` at least (root is in it). A failed, empty or admin-less answer raises GroupCheckError: install
    and start stop rather than run with groups nobody could check."""
    if sys.platform == "darwin":
        cmd = ["dscl", ".", "-list", "/Groups", "GroupMembership"]
        try:
            r = (runner or Runner()).run(cmd, check=False)
        except (ServiceError, OSError, subprocess.SubprocessError) as e:
            raise GroupCheckError(_group_check_message(user, f"{' '.join(cmd)}: {e}")) from None
        # one line per group with members: "<group>   <member> <member> ..."
        rows = [line.split() for line in (r.stdout or "").splitlines() if line.strip()]
        if r.returncode != 0 or not any(row[0] == "admin" for row in rows):
            why = (r.stderr or "").strip()[:200] or ("no answer" if not rows else "no admin group in the answer")
            raise GroupCheckError(_group_check_message(user, f"{' '.join(cmd)} exited {r.returncode}: {why}"))
        return sorted({row[0] for row in rows if user in row[1:]})
    import grp
    rows = group_db() if group_db else grp.getgrall()
    return sorted(g.gr_name for g in rows if user in g.gr_mem and g.gr_gid != own_gid)


def _group_check_message(user: str, detail: str) -> str:
    return (f"Gorilla Warden couldn't check which groups its own account ({user}) belongs to, so it won't run this "
            f"way. Try again in a minute; if it keeps happening, restart the Mac, then use Report a bug.\n"
            f"Advanced: {detail}")


def extra_groups_message(user: str, extra: list[str]) -> str:
    fix = (f"sudo dseditgroup -o edit -d {user} -t user <group>" if user == MAC_SYS_USER
           else f"sudo gpasswd -d {user} <group>")
    return (f"Gorilla Warden's own account ({user}) is also in other groups ({', '.join(extra)}). That could let it, "
            f"or others in those groups, reach files they shouldn't, so Gorilla Warden won't run this way. Take the "
            f"account out of those groups, then start Gorilla Warden again.\nAdvanced: {fix}")


def service_account_problem(group_db=None, getgroups=None, runner: "Runner | None" = None) -> str | None:
    """At start (gw/app.py): the system service refuses to run with groups beyond its own account's (F-002)."""
    if os.name == "nt":
        return None
    import pwd
    try:
        pw = pwd.getpwuid(os.geteuid())
    except KeyError:
        return None
    if pw.pw_name not in (SYS_USER, MAC_SYS_USER):
        return None            # a per-user install runs as the person, with their groups
    try:
        extra = extra_groups(pw.pw_name, pw.pw_gid, runner, group_db)
    except GroupCheckError as e:      # couldn't check: the service doesn't start (fail closed)
        return str(e)
    if not extra and sys.platform != "darwin":      # what this process actually holds (Linux: exactly the list)
        held = set((getgroups or os.getgroups)()) - {pw.pw_gid}
        if held:
            import grp
            extra = sorted(str(_group_name(grp, g)) for g in held)
    return extra_groups_message(pw.pw_name, extra) if extra else None


def _group_name(grp, gid: int):
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return gid


def install_system_linux(cmd: list[str], cwd: str | None = None, runner: "Runner | None" = None, root: str = "",
                         chown=None, account=None, euid=None, before_start=None, groups=None) -> str:
    """`sudo gorilla-warden service install --system` (Linux): the service account, its folders (0700, its own),
    the settings file, the system unit; enabled and (re)started. root: a folder standing in for / (tests);
    chown/account/euid: stand-ins for os.chown, pwd.getpwnam and os.geteuid (tests)."""
    runner = runner or Runner()
    if (euid or os.geteuid)() != 0:
        raise ServiceError("Installing the system service needs this computer's administrator approval. Run it with "
                           "sudo: sudo gorilla-warden service install --system")
    unit = systemd_system_unit(cmd, cwd)        # refuses a program the user could change, before anything is made
    if not root:                                # (root: tests' stand-in folders, which are the test user's)
        refuse_changeable_program(cmd, cwd, "Install it with the one-line install's --system or the .deb, which "
                                  "put it in /opt/gorilla-warden as root's.")
    if runner.run(["getent", "passwd", SYS_USER], check=False).returncode != 0:
        shell = "/usr/sbin/nologin" if os.path.exists("/usr/sbin/nologin") else "/sbin/nologin"
        # --groups "": no groups beyond its own, whatever /etc/default/useradd's EXTRA_GROUPS says (audit 2, F-002)
        runner.run(["useradd", "--system", "--user-group", "--groups", "", "--home-dir", SYS_STATE,
                    "--no-create-home", "--shell", shell, "--comment", "Gorilla Warden service", SYS_USER])
    if account is None:
        import pwd
        account = pwd.getpwnam
    acct = account(SYS_USER)
    if groups or not root:        # groups: tests' stand-in for extra_groups
        extra = (groups or extra_groups)(SYS_USER, acct.pw_gid)
        if extra:
            raise ServiceError(extra_groups_message(SYS_USER, extra))
    for d in (SYS_STATE, SYS_DATA, SYS_KEYS):
        path = root + d
        os.makedirs(path, mode=0o700, exist_ok=True)
        if os.path.islink(path):
            raise ServiceError(f"{d} is a link; remove it and run the install again.")
        _own_folder(path, acct, chown)
    _forget_system_update_switch(root)
    # the upgrade move (gw/sysmove.py): the user's own install's files, before settings are made or anything starts
    moved = before_start(acct) if before_start else None
    toml = root + f"{SYS_DATA}/gorilla-warden.toml"
    if not os.path.exists(toml):               # a reinstall keeps the settings it has
        fd = os.open(toml, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(system_config())
            f.flush()
            if chown:                       # tests' stand-in
                chown(toml, acct.pw_uid, acct.pw_gid)
            else:                           # on the handle: a name swapped after the create can't take it elsewhere
                os.fchown(f.fileno(), acct.pw_uid, acct.pw_gid)
    command_note = system_command(cmd, cwd, root)
    os.makedirs(os.path.dirname(root + SYS_UNIT), exist_ok=True)
    _write(root + SYS_UNIT, unit)
    os.chmod(root + SYS_UNIT, 0o644)
    # every user's tray icon (caution light, desktop notices, Connect): the service itself can't reach a desktop
    # or a home folder. Desktops read the folder; nothing to reload.
    os.makedirs(os.path.dirname(root + SYS_TRAY), exist_ok=True)
    _write(root + SYS_TRAY, tray_autostart(cmd, None, cwd))
    os.chmod(root + SYS_TRAY, 0o644)
    runner.run(["systemctl", "daemon-reload"])
    runner.run(["systemctl", "enable", f"{NAME}.service"])
    runner.run(["systemctl", "restart", f"{NAME}.service"])
    return ((moved + "\n" if moved else "") +
            f"Installed as a system service running as its own account ({SYS_USER}); it starts at boot and restarts "
            f"if it fails. Data: {SYS_DATA} (only that account can open it). Stopping it needs administrator "
            "approval." + command_note)


SYS_COMMAND = "/usr/local/bin/gorilla-warden"     # on sudo's secure_path: `sudo gorilla-warden admin reset-password`
COMMAND_MARK = "# gorilla-warden system command (gw/service.py)"


def _ours(path: str) -> bool:
    """A command this install made: a link to a gorilla-warden program, or the marked script."""
    if os.path.islink(path):
        return os.path.basename(os.readlink(path)) == NAME
    try:
        with open(path, encoding="utf-8") as f:
            return COMMAND_MARK in f.read(4096)
    except (OSError, UnicodeDecodeError):
        return False


def system_command(cmd: list[str], cwd: str | None, root: str = "") -> str:
    """The `gorilla-warden` command for the system install: a link to the program, or (run from source) a small
    script. Never replaces a command it didn't make; returns a note for the install message."""
    path = root + SYS_COMMAND
    if os.path.lexists(path) and not _ours(path):
        return f" ({SYS_COMMAND} exists and isn't Gorilla Warden's: left as it is.)"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    if len(cmd) == 1 and not cwd:
        os.symlink(cmd[0], tmp)
    else:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\n{COMMAND_MARK}\ncd {shlex.quote(cwd or '/')} && exec {shlex.join(cmd)} \"$@\"\n")
        os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    return f" Command: {SYS_COMMAND}."


def system_disconnect_all(cmd: list[str], cwd: str | None, runner: "Runner", users=None,
                          failed: set | None = None) -> list[str]:
    """Every user whose tray connected programs through the system service (their list in their own folder): those
    programs go straight to their providers again (plan section 4: "uninstall always restores"). Run as that user,
    with only their HOME, so the files keep their owner (as the .deb's removal does). users: [(name, home)]."""
    if users is None:
        import pwd
        users = [(p.pw_name, p.pw_dir) for p in pwd.getpwall()]
    out = []
    for name, home in users:
        if name == SYS_USER or not home or not os.path.isfile(
                os.path.join(home, ".local", "share", NAME, "connected.json")):
            continue
        r = runner.run(["runuser", "-u", name, "--", "env", "-i"] + (["-C", cwd] if cwd else []) +
                       [f"HOME={home}", f"USER={name}", f"LOGNAME={name}", "PATH=/usr/bin:/bin"] + cmd +
                       ["connect", "disconnect", "--all"], check=False)
        out.append(f"{name}: programs sent straight to their providers again." if r.returncode == 0 else
                   f"{name}: couldn't undo every connection; as {name}, run: gorilla-warden connect disconnect --all")
        if r.returncode and failed is not None:
            failed.add(name)
    return out


LINUX_USER_FOLDER = (".local", "share", NAME)


def linux_stop_trays(lib: str = SYS_LIB, proc: str = "/proc", kill=os.kill) -> int:
    """Uninstall --purge (1.1, initech, Nov 29): every user's tray icon of this install stopped first, so none writes its
    log or list of connections into a folder that is about to be deleted. A tray: a process whose program is in the
    system install's folder, started as `<program> tray`. Returns how many were stopped."""
    import signal
    lib = os.path.realpath(lib) + os.sep
    n = 0
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return 0
    for pid in pids:
        try:
            exe = os.path.realpath(os.readlink(os.path.join(proc, pid, "exe")))
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                args = f.read().split(b"\0")
        except OSError:     # gone, or not ours to read
            continue
        if exe.startswith(lib) and len(args) > 1 and args[1] == b"tray":
            try:
                kill(int(pid), signal.SIGTERM)
                n += 1
            except OSError:
                pass
    return n


def linux_remove_user_folders(runner: "Runner", users, kept=frozenset()) -> list[str]:
    """Uninstall --purge from "Uninstall Gorilla Warden..." (1.1, initech, Nov 29: nothing left behind): each user's own
    small folder (the tray's log, list of connected programs, backups of their programs' settings files) deleted as
    that user, so a link put in its path only ever reaches what that user could delete anyway. Kept: users in kept
    (a connection couldn't be undone: the backups are the way back), and a folder with its own settings file (that
    user's own install of Gorilla Warden, not the system one's)."""
    out = []
    for name, home in users:
        if name == SYS_USER or not home:
            continue
        folder = os.path.join(home, *LINUX_USER_FOLDER)
        if not os.path.lexists(folder):
            continue
        if os.path.lexists(os.path.join(folder, "gorilla-warden.toml")):
            out.append(f"{name}: kept {folder} (it holds {name}'s own install of Gorilla Warden).")
            continue
        if name in kept:
            out.append(f"{name}: kept {folder} (the backups of the connections that couldn't be undone).")
            continue
        r = runner.run(["runuser", "-u", name, "--", "/bin/rm", "-rf", "--", folder], check=False)
        out.append(f"{name}: deleted {folder}." if r.returncode == 0 else
                   f"{name}: couldn't delete {folder}; delete it yourself.")
    return out


DEB_APP = f"{SYS_LIB}/{NAME}"       # the .deb's program (packaging/make_deb.py APP)


def _deb_installed(runner: "Runner") -> bool:
    """dpkg knows the package and its files are there: installed, or unpacked but not configured (a dependency
    problem leaves it so; dpkg --purge still removes it)."""
    r = runner.run(["dpkg-query", "-W", "-f=${Status}", NAME], check=False)
    status = (r.stdout or "").split()
    return r.returncode == 0 and bool(status) and status[-1] not in ("not-installed", "config-files")


def remove_system_app_linux(runner: "Runner", root: str = "", which=shutil.which) -> str:
    """The program itself, last (1.1 item #1, initech, Nov 29: "removes every bit"): the .deb through dpkg (so it leaves
    the package list too), or the one-line install's folders in /opt/gorilla-warden (only what it made, as
    install-linux.sh --uninstall), and Update now's folder. Nothing is imported after this: the running program's
    own files may be gone."""
    lib = root + SYS_LIB
    if os.path.isfile(root + DEB_APP) and which("dpkg-query") and _deb_installed(runner):
        r = runner.run(["dpkg", "--purge", NAME], check=False)
        said = ("The Gorilla Warden package is removed." if r.returncode == 0 else
                f"The Gorilla Warden package couldn't be removed; run: sudo apt remove {NAME}")
    elif os.path.isdir(os.path.join(lib, "versions")) and not os.path.islink(lib):
        for sub in ("versions", "current", "previous", ".lock"):
            p = os.path.join(lib, sub)
            if os.path.islink(p) or os.path.isfile(p):
                os.unlink(p)
            elif os.path.isdir(p):
                shutil.rmtree(p)
        for f in os.listdir(lib):
            if f.startswith(".current."):
                os.unlink(os.path.join(lib, f))
        try:
            os.rmdir(lib)
            said = f"Deleted the program ({SYS_LIB})."
        except OSError:
            said = f"Deleted the program. {SYS_LIB} is kept: it holds files that aren't Gorilla Warden's."
    else:
        said = f"The program isn't in {SYS_LIB}, so it was left where it is."
    upd = root + SYS_UPDATE_STATE
    if os.path.isdir(upd) and not os.path.islink(upd):
        shutil.rmtree(upd)
    return said


def uninstall_system_linux(runner: "Runner | None" = None, root: str = "", euid=None, cmd=None, cwd=None,
                           users=None, purge: bool = False, remove_app: bool = False, stop_trays=None) -> str:
    """`sudo gorilla-warden service uninstall --system`: stopped, disabled, unit removed. The data and the account
    stay (keys, limits, history) unless purge (`--purge`, after the typed confirmation): then the account's whole
    folder (/var/lib/gorilla-warden: settings, history, master key) and the account go too, each user's tray icon
    is stopped and their own small folder deleted. cmd: this program, to disconnect each user's tray-connected
    programs once the service is stopped (None: skipped). remove_app (with purge; the tray's "Uninstall Gorilla
    Warden...", 1.1): the program too, last."""
    runner = runner or Runner()
    stop_trays = stop_trays or (lambda: linux_stop_trays(root + SYS_LIB))
    if users is None:
        import pwd
        users = [(p.pw_name, p.pw_dir) for p in pwd.getpwall()]
    if (euid or os.geteuid)() != 0:
        raise ServiceError("Removing the system service needs this computer's administrator approval. Run it with "
                           "sudo: sudo gorilla-warden service uninstall --system")
    unit = root + SYS_UNIT
    state = root + SYS_STATE
    if os.path.islink(state):
        raise ServiceError(f"{SYS_STATE} is a link, not the service's own folder: nothing was removed.")
    if not os.path.exists(unit):
        if purge and remove_app:        # what's left of an earlier uninstall
            stop_trays()
            return "\n".join(linux_remove_user_folders(runner, users) +
                             ([_purge_system(runner, state)] if os.path.isdir(state) else []) +
                             [remove_system_app_linux(runner, root)])
        if purge and os.path.isdir(state):
            return _purge_system(runner, state)
        return "There was no Gorilla Warden system service to remove."
    r = runner.run(["systemctl", "disable", "--now", f"{NAME}.service"], check=False)
    if r.returncode:
        said = ((r.stderr or "") + (r.stdout or "")).strip()
        raise ServiceError("Couldn't stop the service, so nothing was removed: " + (said[:300] or "systemctl failed"))
    _forget_system_update_switch(root)
    if purge:   # first, so no tray writes its list of connections while they are undone, or into a deleted folder
        stop_trays()
    kept: set = set()
    undone = system_disconnect_all(cmd, cwd, runner, users, failed=kept) if cmd else []
    _remove(unit)
    if os.path.exists(root + SYS_TRAY):
        _remove(root + SYS_TRAY)
    if os.path.lexists(root + SYS_COMMAND) and _ours(root + SYS_COMMAND):
        _remove(root + SYS_COMMAND)
    runner.run(["systemctl", "daemon-reload"], check=False)
    said = "".join(line + "\n" for line in undone)
    if purge:
        said += "The Gorilla Warden system service is stopped and removed.\n"
        if cmd:
            said += "".join(line + "\n" for line in linux_remove_user_folders(runner, users, kept))
        said += _purge_system(runner, state)
        return said + ("\n" + remove_system_app_linux(runner, root) if remove_app else "")
    return said + (
            f"The Gorilla Warden system service is stopped and removed. Its data stays in {SYS_STATE} (only "
            f"administrators and the {SYS_USER} account can open it).")


def _purge_system(runner: "Runner", state: str) -> str:
    """The system service's folder (its settings, history and master key: nothing else lives there; links inside
    are removed, never followed) and its account. Only once the service is stopped and its unit gone."""
    if os.path.isdir(state):
        shutil.rmtree(state)
    gone = runner.run(["userdel", SYS_USER], check=False).returncode == 0
    return (f"Deleted {SYS_STATE} (settings, usage history, stored API keys and the master key)" +
            (f" and the {SYS_USER} account." if gone else
             f". The {SYS_USER} account couldn't be removed (userdel {SYS_USER} removes it)."))


def _desktop_arg(arg: str) -> str:
    """One Exec= argument (Desktop Entry spec): quoted when it needs it, with \\, ", ` and $ escaped inside the
    quotes, then every backslash doubled again for the file's own string escapes; % doubled (field codes)."""
    arg = arg.replace("%", "%%")
    if arg and not any(c in arg for c in " \t\"'\\><~|&;$*?#()`"):
        return arg
    inner = "".join("\\" + c if c in '"`$\\' else c for c in arg)
    return ('"' + inner + '"').replace("\\", "\\\\")


def tray_autostart(cmd: list[str], ddir: str | None, cwd: str | None = None) -> str:
    """~/.config/autostart/gorilla-warden-tray.desktop: `<app> tray <data dir>` at each graphical login. A desktop
    without a tray (plain GNOME) starts it too; it then waits quietly for one (gw/tray_linux.py). ddir None: the
    system service's entry for every user (/etc/xdg/autostart), `<app> tray`: the tray keeps its own files in the
    user's own folder and finds the service through /run/gorilla-warden/addresses.json."""
    if any(c in x for x in cmd + [ddir or "", cwd or ""] for c in "\n\r"):     # a line break would add entry lines
        raise ServiceError("A folder name with a line break in it can't be used for the tray icon. Rename the "
                           "folder, or choose another one.")
    # GLib (GNOME's autostart, and other desktops using GIO) looks the program up before it turns %% into %, so a
    # program whose folder has a % in it is "not found" and the entry is skipped: started through sh then, which
    # GLib finds; the % is single again by the time sh runs it ($0 and "$@": nothing in the path is read as code)
    prog = (["sh", "-c", 'exec "$0" "$@"'] if "%" in cmd[0] else []) + cmd
    exe = " ".join(_desktop_arg(c) for c in prog + ["tray"] + ([ddir] if ddir else []))
    # a key's string escapes: \\ for a backslash, \s for a leading space (GLib strips it otherwise)
    path = "Path=" + re.sub(r"^ ", r"\\s", cwd.replace("\\", "\\\\")) + "\n" if cwd else ""
    return f"""[Desktop Entry]
Type=Application
Name=Gorilla Warden tray icon
Comment=Shows whether Gorilla Warden is running, and its caution light
Exec={exe}
{path}Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
"""


def launchd_plist(cmd: list[str], ddir: str, log: str, cwd: str | None = None) -> str:
    import plistlib
    d = {"Label": MAC_LABEL, "ProgramArguments": cmd + ["--no-browser", "--data-dir", ddir],
         "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},     # restarted only after a failure exit
         "ThrottleInterval": 5, "StandardOutPath": log, "StandardErrorPath": log}
    if cwd:
        d["WorkingDirectory"] = cwd
    return plistlib.dumps(d).decode()


# macOS system service (docs/system-account-design.md section 3): a LaunchDaemon running as a hidden account
MAC_SYS_USER = "_gorillawarden"
MAC_SYS_STATE = "/Library/Application Support/GorillaWarden System"     # 0700, the account's
MAC_SYS_DATA = MAC_SYS_STATE + "/data"
MAC_SYS_KEYS = MAC_SYS_STATE + "/keys"                                  # key_store = "file": a daemon has no keychain
MAC_SYS_PLIST = f"/Library/LaunchDaemons/{MAC_LABEL}.plist"
# addresses.json for every user's menu-bar item (the state folder is closed to them): the account's, 0755
MAC_SYS_PUBLIC = "/Library/Application Support/GorillaWarden Public"
# every user's menu-bar item at login (gw/tray_mac.py): `<app> tray`, its own files in the user's own folder
MAC_SYS_TRAY = f"/Library/LaunchAgents/{MAC_TRAY_LABEL}.plist"


def launchd_daemon_plist(cmd: list[str], cwd: str | None = None) -> str:
    """The LaunchDaemon: starts at boot (nobody logged in), as the hidden account, files private to it (umask 077),
    restarted after any exit. The program must be root-owned, outside every home and temporary folder."""
    import plistlib
    for x in [cmd[0]] + ([cwd] if cwd else []):
        top = os.path.abspath(x).replace("\\", "/").split("/")[1:3]
        if top[:1] in (["Users"], ["tmp"], ["var"]) or top == ["private", "tmp"] or top == ["private", "var"]:
            raise ServiceError(f"The system service can't run Gorilla Warden from {x}: a program in a home or "
                               "temporary folder can be changed by that user. Install it with the .pkg first.")
    log = MAC_SYS_STATE + "/logs/gorilla-warden.log"
    d = {"Label": MAC_LABEL, "ProgramArguments": cmd + ["--no-browser", "--data-dir", MAC_SYS_DATA],
         "UserName": MAC_SYS_USER, "GroupName": MAC_SYS_USER, "Umask": 0o077,
         "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
         "StandardOutPath": log, "StandardErrorPath": log}
    if cwd:
        d["WorkingDirectory"] = cwd
    return plistlib.dumps(d).decode()


def mac_account_commands(taken_uids: set[int], taken_gids: set[int]) -> list[list[str]]:
    """dscl commands making the hidden account and its group: the first id from 400 down that neither users nor
    groups use (below 500: hidden from the login window, like the system's own _ accounts)."""
    uid = next((i for i in range(400, 199, -1) if i not in taken_uids and i not in taken_gids), None)
    if uid is None:
        raise ServiceError("No free account number between 200 and 400 for the Gorilla Warden service account.")
    g, u = f"/Groups/{MAC_SYS_USER}", f"/Users/{MAC_SYS_USER}"
    return [["dscl", ".", "-create", g], ["dscl", ".", "-create", g, "PrimaryGroupID", str(uid)],
            ["dscl", ".", "-create", g, "RealName", "Gorilla Warden service"],
            ["dscl", ".", "-create", u], ["dscl", ".", "-create", u, "UniqueID", str(uid)],
            ["dscl", ".", "-create", u, "PrimaryGroupID", str(uid)],
            ["dscl", ".", "-create", u, "UserShell", "/usr/bin/false"],
            ["dscl", ".", "-create", u, "NFSHomeDirectory", "/var/empty"],
            ["dscl", ".", "-create", u, "RealName", "Gorilla Warden service"],
            ["dscl", ".", "-create", u, "IsHidden", "1"],
            ["dscl", ".", "-create", u, "Password", "*"]]


def _mac_ids(runner: "Runner", kind: str, attr: str) -> set[int]:
    """The ids in use (dscl . -list /Users UniqueID; /Groups PrimaryGroupID)."""
    out = runner.run(["dscl", ".", "-list", f"/{kind}", attr], check=False).stdout or ""
    return {int(p[-1]) for p in (line.split() for line in out.splitlines()) if p and p[-1].lstrip("-").isdigit()}


def install_system_mac(cmd: list[str], cwd: str | None = None, runner: "Runner | None" = None, root: str = "",
                       chown=None, account=None, euid=None, before_start=None) -> str:
    """`sudo gorilla-warden service install --system` (macOS, section 3): the hidden account, its folders (0700),
    the settings file, the LaunchDaemon (started now and at every boot) and every user's menu-bar item. root,
    chown, account, euid: stand-ins for tests, as install_system_linux."""
    runner = runner or Runner()
    if (euid or os.geteuid)() != 0:
        raise ServiceError("Installing the system service needs this computer's administrator approval. Run it with "
                           "sudo: sudo gorilla-warden service install --system")
    daemon = launchd_daemon_plist(cmd, cwd)       # refuses a program the user could change, before anything is made
    if not root:
        refuse_changeable_program(cmd, cwd, "Install it with the .pkg (as root's), then run this again.")
    tray = launchd_tray_plist(cmd, None, None, cwd)
    if runner.run(["dscl", ".", "-read", f"/Users/{MAC_SYS_USER}"], check=False).returncode != 0:
        for c in mac_account_commands(_mac_ids(runner, "Users", "UniqueID"), _mac_ids(runner, "Groups", "PrimaryGroupID")):
            runner.run(c)
    if account is None:
        import pwd
        account = pwd.getpwnam
    acct = account(MAC_SYS_USER)
    if not root:
        extra = extra_groups(MAC_SYS_USER, acct.pw_gid, runner)
        if extra:
            raise ServiceError(extra_groups_message(MAC_SYS_USER, extra))
    chown = chown or os.chown
    for d, mode in ((MAC_SYS_STATE, 0o700), (MAC_SYS_DATA, 0o700), (MAC_SYS_KEYS, 0o700),
                    (MAC_SYS_STATE + "/logs", 0o700), (MAC_SYS_PUBLIC, 0o755)):
        path = root + d
        os.makedirs(path, mode=mode, exist_ok=True)
        if os.path.islink(path):
            raise ServiceError(f"{d} is a link; remove it and run the install again.")
        os.chmod(path, mode)
        chown(path, acct.pw_uid, acct.pw_gid)
    moved = before_start(acct) if before_start else None
    toml = root + f"{MAC_SYS_DATA}/gorilla-warden.toml"
    if not os.path.exists(toml):               # a reinstall keeps the settings it has
        fd = os.open(toml, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(system_config(MAC_SYS_DATA, MAC_SYS_KEYS))
        chown(toml, acct.pw_uid, acct.pw_gid)
    for path, text in ((MAC_SYS_PLIST, daemon), (MAC_SYS_TRAY, tray)):
        os.makedirs(os.path.dirname(root + path), exist_ok=True)
        _write(root + path, text)
        os.chmod(root + path, 0o644)
        chown(root + path, 0, 0)               # launchd refuses a daemon plist that isn't root's
    if runner.run(["launchctl", "bootout", f"system/{MAC_LABEL}"], check=False).returncode == 0:   # a reinstall
        _mac_wait_gone(runner, f"system/{MAC_LABEL}")       # bootstrapping while the old one is still there fails
    runner.run(["launchctl", "enable", f"system/{MAC_LABEL}"], check=False)
    runner.run(["launchctl", "bootstrap", "system", MAC_SYS_PLIST])
    return ((moved + "\n" if moved else "") +
            f"Installed as a system service running as its own hidden account ({MAC_SYS_USER}); it starts at boot "
            f"and restarts if it stops. Data: {MAC_SYS_DATA} (only that account can open it). Stopping it needs "
            "administrator approval. The menu-bar item starts at each user's next login.")


def _mac_wait_gone(runner: "Runner", job: str, tries: int = 50) -> bool:
    """launchctl bootout returns before the job is gone (release run, Oct 17; the system daemon's: release run #12,
    Nov 18, "FAIL daemon removed"): up to 10 s until `launchctl print` no longer finds it."""
    for _ in range(tries):
        if runner.run(["launchctl", "print", job], check=False).returncode != 0:
            return True
        runner.sleep(0.2)
    return False


def _mac_users() -> list[tuple[str, str, int]]:
    """macOS people's accounts (uid 501 and up; system accounts start with "_"): [(name, home, uid)]."""
    import pwd
    return [(p.pw_name, p.pw_dir, p.pw_uid) for p in pwd.getpwall()
            if p.pw_uid >= 501 and not p.pw_name.startswith("_") and p.pw_dir]


def mac_disconnect_all(cmd: list[str], cwd: str | None, runner: "Runner", users) -> list[str]:
    return _mac_disconnect(cmd, cwd, runner, users)[0]


MAC_USER_FOLDER = ("Library", "Application Support", "GorillaWarden")


def mac_remove_user_folders(runner: "Runner", users, kept=frozenset()) -> list[str]:
    """Uninstall --purge (1.1, initech, Nov 29: nothing left behind): each user's own small folder (the menu-bar item's
    log, list of connected programs, backups of their programs' settings files) deleted as that user, so a link put
    in its path only ever reaches what that user could delete anyway. Users in kept: a connection couldn't be
    undone, so their backups stay (they are the way back)."""
    out = []
    for name, home, _uid in users:
        if name == MAC_SYS_USER or not home:
            continue
        folder = os.path.join(home, *MAC_USER_FOLDER)
        if not os.path.lexists(folder):
            continue
        if name in kept:
            out.append(f"{name}: kept {folder} (the backups of the connections that couldn't be undone).")
            continue
        r = runner.run(["/usr/bin/sudo", "-u", name, "/bin/rm", "-rf", "--", folder], check=False)
        out.append(f"{name}: deleted {folder}." if r.returncode == 0 else
                   f"{name}: couldn't delete {folder}; delete it yourself.")
    return out


def _mac_disconnect(cmd: list[str], cwd: str | None, runner: "Runner", users) -> tuple[list[str], set]:
    """macOS's system_disconnect_all: every user whose menu-bar item connected programs (their list in
    ~/Library/Application Support/GorillaWarden) gets them sent straight to their providers again, run as that user
    with only their HOME so the files keep their owner. Only files change on a Mac (~/.zshenv, bash's login file,
    program settings), so no login session is needed. users: [(name, home, uid)]. Returns the lines to say and the
    users whose connections couldn't all be undone."""
    out, failed = [], set()
    for name, home, _uid in users:
        if name == MAC_SYS_USER or not home or not os.path.isfile(
                os.path.join(home, "Library", "Application Support", "GorillaWarden", "connected.json")):
            continue
        # macOS's env has no -C: a source run's folder through sh
        r = runner.run(["/usr/bin/sudo", "-u", name, "/usr/bin/env", "-i", f"HOME={home}", f"USER={name}",
                        f"LOGNAME={name}", "PATH=/usr/bin:/bin"] +
                       (["/bin/sh", "-c", 'cd "$0" && exec "$@"', cwd] if cwd else []) + cmd +
                       ["connect", "disconnect", "--all"], check=False)
        out.append(f"{name}: programs sent straight to their providers again." if r.returncode == 0 else
                   f"{name}: couldn't undo every connection; as {name}, run: gorilla-warden connect disconnect --all")
        if r.returncode:
            failed.add(name)
    return out, failed


def uninstall_system_mac(runner: "Runner | None" = None, root: str = "", euid=None, purge: bool = False,
                         cmd=None, cwd=None, users=None) -> str:
    """`sudo gorilla-warden service uninstall --system [--purge]` (macOS): the daemon stopped and removed, every
    signed-in user's menu-bar item stopped and its entry removed, each user's connected programs sent straight to
    their providers again (cmd: this program; None skips that, as on Linux); with purge (after the typed
    confirmation) its folders and the account. users: [(name, home, uid)], None: this Mac's people."""
    runner = runner or Runner()
    if (euid or os.geteuid)() != 0:
        raise ServiceError("Removing the system service needs this computer's administrator approval. Run it with "
                           "sudo: sudo gorilla-warden service uninstall --system")
    state = root + MAC_SYS_STATE
    if os.path.islink(state):
        raise ServiceError(f"{MAC_SYS_STATE} is a link, not the service's own folder: nothing was removed.")
    said, undone, kept = "", [], set()
    if os.path.exists(root + MAC_SYS_PLIST):
        r = runner.run(["launchctl", "bootout", f"system/{MAC_LABEL}"], check=False)
        # 3 / 113: not loaded, already stopped
        if r.returncode not in (0, 3, 113) or not _mac_wait_gone(runner, f"system/{MAC_LABEL}"):
            raise ServiceError("Couldn't stop the service, so nothing was removed: " +
                               (((r.stderr or "") + (r.stdout or "")).strip()[:300] or "launchctl failed"))
        users = _mac_users() if users is None else users
        # the menu-bar item: removing its plist doesn't unload it from a signed-in user's session, so it stayed in
        # the menu bar, on the deleted program, until the next logout (pre-review of Mac round 2, Nov 19). Stopped
        # first, so it can't write its list of connections while they are undone
        for _name, _home, uid in users:
            runner.run(["launchctl", "bootout", f"gui/{uid}/{MAC_TRAY_LABEL}"], check=False)
        undone, kept = _mac_disconnect(cmd, cwd, runner, users) if cmd else ([], set())
        _remove(root + MAC_SYS_PLIST)
        _remove(root + MAC_SYS_TRAY)
        said = "The Gorilla Warden system service is stopped and removed."
    elif not purge:
        return "There was no Gorilla Warden system service to remove."
    if not purge:
        return "\n".join([said + f" Its data stays in {MAC_SYS_STATE} (only administrators and the {MAC_SYS_USER} "
                          "account can open it)."] + undone)
    said = "\n".join(([said] if said else []) + undone +
                     (mac_remove_user_folders(runner, _mac_users() if users is None else users, kept)
                      if cmd else []))
    for d in (state, root + MAC_SYS_PUBLIC):
        if os.path.isdir(d) and not os.path.islink(d):
            shutil.rmtree(d)
    gone = all(runner.run(["dscl", ".", "-delete", p], check=False).returncode == 0
               for p in (f"/Users/{MAC_SYS_USER}", f"/Groups/{MAC_SYS_USER}"))
    return ((said + "\n" if said else "") + f"Deleted {MAC_SYS_STATE} (settings, usage history, stored API keys and the "
            "master key)" + (f" and the {MAC_SYS_USER} account." if gone else
                             f". The {MAC_SYS_USER} account couldn't be removed (dscl . -delete /Users/{MAC_SYS_USER})."))


def launchd_tray_plist(cmd: list[str], ddir: str | None, log: str | None, cwd: str | None = None) -> str:
    """The menu-bar item's LaunchAgent: `<app> tray <data dir>` at each login, in the GUI (Aqua) session only. Quit
    exits 0, which leaves it stopped until the next login; a crash restarts it. ddir and log None: the system
    service's agent for every user (/Library/LaunchAgents): `<app> tray`, its log in the user's own folder."""
    import plistlib
    d = {"Label": MAC_TRAY_LABEL, "ProgramArguments": cmd + ["tray"] + ([ddir] if ddir else []), "RunAtLoad": True,
         "KeepAlive": {"SuccessfulExit": False}, "LimitLoadToSessionType": "Aqua", "ProcessType": "Interactive",
         "ThrottleInterval": 10}
    if log:
        d["StandardOutPath"] = d["StandardErrorPath"] = log
    if cwd:
        d["WorkingDirectory"] = cwd
    return plistlib.dumps(d).decode()


# restart after 5 s / 5 s / 30 s; an update's switch changes them while it runs (gw/updater_win.py resume_on_failure)
WIN_FAILURE = ["reset=", "86400", "actions=", "restart/5000/restart/5000/restart/30000"]


def windows_commands(cmd: list[str], ddir: str, cwd: str | None = None) -> list[list[str]]:
    """sc.exe calls that create the service: automatic start, restart after 5 s / 5 s / 30 s on failure.
    Services start in System32; from source (cwd given) the command imports the app from its folder itself."""
    if cwd and cmd[1:] == ["-m", "gw.app"]:
        cmd = [cmd[0], "-c", f"import sys; sys.path.insert(0, {cwd!r}); from gw.app import main; main()"]
    bin_path = subprocess.list2cmdline(cmd + ["--windows-service", "--data-dir", ddir])
    return [
        ["sc.exe", "create", WIN_NAME, "binPath=", bin_path, "start=", "auto", "DisplayName=", "Gorilla Warden"],
        ["sc.exe", "description", WIN_NAME, "Spend and usage control for your AI agents: proxy and dashboard (Gorilla Warden)."],
        ["sc.exe", "failure", WIN_NAME, *WIN_FAILURE],
        ["sc.exe", "failureflag", WIN_NAME, "1"],      # also restart when it stops with an error code
        ["sc.exe", "start", WIN_NAME],
    ]


def windows_acl(ddir: str) -> list[str]:
    """Only SYSTEM (the service) and Administrators may open the data folder. New folders under ProgramData are
    readable by every local user by default, and this one holds the usage history and the response cache.
    SIDs, not names, so it works in every Windows language.
    OWNER RIGHTS (S-1-3-4) read-only, as for the program folder: an owner may otherwise always rewrite the ACL."""
    return ["icacls", ddir, "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
            "*S-1-3-4:(OI)(CI)RX"]


# the data folder's lock as a security descriptor: protected (nothing inherited), SYSTEM and Administrators full,
# OWNER RIGHTS read and run; the same entries windows_acl grants
DATA_SDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;OW)"


def is_link(path: str) -> bool:
    """A symbolic link or a directory junction. Any user may make C:\\ProgramData\\GorillaWarden while it's missing,
    as a junction to any folder: the SYSTEM service would then keep its settings and history wherever the link
    points, and the lock (icacls) changes only the link itself, not that folder (Windows test PC, Nov 1)."""
    return os.path.islink(path) or _is_junction(path)


def _is_junction(path: str) -> bool:
    """os.path.isjunction's own test (Python 3.12+; the source zip runs on 3.11 too): a mount-point reparse tag."""
    try:
        return getattr(os.lstat(path), "st_reparse_tag", 0) == 0xA0000003    # IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, ValueError):
        return False


def make_locked_dir(ddir: str, sddl: str = DATA_SDDL) -> None:
    """Make the data folder already locked. Made plainly, a folder under ProgramData lets every user add files to it
    until icacls runs a few process starts later, and what one adds in that moment keeps its own rights (review,
    Nov 1). An existing folder is left as it is (install checks its owner, then locks it), and so is a link, even one
    to nothing (install refuses it in plain words; was a bare "WinError 183")."""
    if os.path.isdir(ddir) or is_link(ddir):
        return
    parent = os.path.dirname(ddir)
    if parent and parent != ddir:
        os.makedirs(parent, exist_ok=True)
    if os.name != "nt":                 # tests of the Windows steps on another system
        os.mkdir(ddir)
        return
    with _security_attributes(sddl) as (k32, wintypes, sa):
        k32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, _ptr(sa)]
        if not k32.CreateDirectoryW(ddir, sa):
            import ctypes
            err = ctypes.get_last_error()
            if err != 183 or not os.path.isdir(ddir):        # ERROR_ALREADY_EXISTS: made meanwhile, checked below
                raise ctypes.WinError(err)


def create_locked_file(path: str, sddl: str) -> int:
    """Windows: a new file (never an existing one: FileExistsError) made with sddl as its permissions, open for
    writing, as an os-level file descriptor. Its rights then don't depend on the folder's (audit F-007)."""
    import ctypes
    import msvcrt
    with _security_attributes(sddl) as (k32, wintypes, sa):
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, _ptr(sa),
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        # GENERIC_WRITE, no sharing, CREATE_NEW, FILE_ATTRIBUTE_NORMAL
        h = k32.CreateFileW(path, 0x40000000, 0, sa, 1, 0x80, None)
        if h is None or h == wintypes.HANDLE(-1).value:
            err = ctypes.get_last_error()
            if err in (80, 183):                                # ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS
                raise FileExistsError(err, "file exists", path)
            raise ctypes.WinError(err)
    return msvcrt.open_osfhandle(h, os.O_WRONLY | getattr(os, "O_BINARY", 0))


def _ptr(obj):
    import ctypes
    return ctypes.POINTER(type(obj))


class _security_attributes:
    """SECURITY_ATTRIBUTES holding sddl's security descriptor, freed on exit: (kernel32, wintypes, attributes)."""
    def __init__(self, sddl: str):
        self.sddl = sddl

    def __enter__(self):
        import ctypes
        from ctypes import wintypes
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class SA(ctypes.Structure):
            _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                        ("bInheritHandle", wintypes.BOOL)]
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        self.sd = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(self.sddl, 1, ctypes.byref(self.sd), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return self.k32, wintypes, SA(ctypes.sizeof(SA), self.sd, False)

    def __exit__(self, *exc):
        import ctypes
        self.k32.LocalFree.argtypes = [ctypes.c_void_p]
        self.k32.LocalFree(self.sd)
        return False


# owners a data folder may already have: SYSTEM, Administrators, TrustedInstaller (plus the installing account)
_TRUSTED_OWNERS = ("S-1-5-18", "S-1-5-32-544", "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464")


def windows_owner(path: str) -> str | None:
    """The owner SID of path ("S-1-5-..."), or None where it can't be read (not Windows)."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    owner, sd = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT = 1, OWNER_SECURITY_INFORMATION = 1
    if adv.GetNamedSecurityInfoW(path, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(sd)) != 0:
        return None
    try:
        return _sid_str(adv, k32, owner)
    finally:
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree(sd)


def _sid_str(adv, k32, sid) -> str | None:
    import ctypes
    out = ctypes.c_wchar_p()
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    if not adv.ConvertSidToStringSidW(sid, ctypes.byref(out)):
        return None
    try:
        return out.value
    finally:
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree(ctypes.cast(out, ctypes.c_void_p))


def windows_own_sids() -> set[str]:
    """This process's user and default-owner SIDs: a folder the installer itself just made has one of them."""
    if os.name != "nt":
        return set()
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    tok = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, ctypes.byref(tok)):    # TOKEN_QUERY
        return set()
    sids = set()
    try:
        for cls in (1, 4):              # TokenUser, TokenOwner: both start with the SID pointer
            buf = ctypes.create_string_buffer(256)
            n = wintypes.DWORD()
            if adv.GetTokenInformation(tok, cls, buf, 256, ctypes.byref(n)):
                s = _sid_str(adv, k32, ctypes.c_void_p.from_buffer(buf).value)
                if s:
                    sids.add(s)
    finally:
        k32.CloseHandle(tok)
    return sids


def windows_foreign_owner(ddir: str) -> str | None:
    """The owner SID of an existing data folder made by some other account, else None. A folder under ProgramData
    may be made by any user before the install; its owner could rewrite the lock later, and files put there first
    keep the rights they were given, so the SYSTEM service would read a config or update mark anyone may change."""
    owner = windows_owner(ddir)
    if owner is None or owner in _TRUSTED_OWNERS or owner in windows_own_sids():
        return None
    return owner


# rights through which another account could put a different folder at a path: on a folder above it, deleting or
# renaming what's in it (FILE_DELETE_CHILD), or changing its rights or owner (WRITE_DAC, WRITE_OWNER, GENERIC_ALL);
# on any folder above it but a drive's root, deleting or renaming that folder itself (DELETE)
_SWAP_CHILD = 0x40 | 0x40000 | 0x80000 | 0x10000000
_SWAP_SELF = 0x10000
# CREATOR OWNER / CREATOR GROUP: placeholders that only mean something on the copies a new file or folder inherits
_PLACEHOLDER_SIDS = ("S-1-3-0", "S-1-3-1")


def _others_rights(owner: str | None, aces: list | None, rights: int = _SWAP_CHILD | _SWAP_SELF
                   ) -> tuple[int, str | None]:
    """What accounts other than SYSTEM, Administrators and TrustedInstaller may do to one folder or file: (the
    rights, one such account holding any of `rights`). aces: (type, flags, mask, SID) per entry; None = no DACL at
    all, which grants everyone everything. Deny entries are left out (a refusal too many, never one too few)."""
    if aces is None:
        return 0x10000000, "S-1-1-0"                    # Everyone
    mask, who = 0, None
    owner_rights = False
    for typ, flags, m, sid in aces:
        if typ != 0 or flags & 0x08:                    # only plain allow entries that apply to the folder itself
            continue
        if sid == "S-1-3-4":                            # OWNER RIGHTS: replaces the owner's implicit rights
            owner_rights = True
            if owner in _TRUSTED_OWNERS:
                continue
        elif sid in _TRUSTED_OWNERS or sid in _PLACEHOLDER_SIDS:
            continue
        if m & rights:
            who = who or (owner if sid == "S-1-3-4" else sid)
        mask |= m
    if owner and owner not in _TRUSTED_OWNERS and not owner_rights:
        mask |= 0x40000                                 # an owner may always rewrite the rights
        who = who or owner
    return mask, who


def windows_swappable(path: str, read=None) -> tuple[str, str] | None:
    """(folder, account) if an account other than SYSTEM and Administrators could put another folder at path through
    a folder above it, else None (or when the rights can't be read: not Windows). The program folder's own lock
    (windows_program_acl) doesn't help when it was unzipped under a user's Downloads: that user may rename the locked
    folder away and put one with their own gorilla-warden.exe at the same path, which the SYSTEM service, every
    account's tray and the gorilla-warden:// handler then run (review, Nov 1). The same for a --data-dir under a
    user's folder: the service would read their gorilla-warden.toml. A junction above path is checked on both sides."""
    read = read or windows_security
    seen = set()
    for start in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
        child = start
        while True:
            folder = os.path.dirname(child)
            if folder == child:
                break
            if os.path.normcase(folder) not in seen:
                seen.add(os.path.normcase(folder))
                try:
                    sd = read(folder)
                except OSError:
                    return folder, "unreadable"
                if sd is False:
                    return None
                if is_link(folder):             # its own rights aren't read (the read follows it); refused (review)
                    return folder, "link"
                mask, who = _others_rights(*sd)
                root = os.path.dirname(folder) == folder
                if mask & (_SWAP_CHILD | (0 if root else _SWAP_SELF)):
                    return folder, who or "?"
            child = folder
    return None


# rights through which another account could change a file or folder inside a locked one: write or add data, delete
# or rename it (or what's in it), change its rights or owner (GENERIC_WRITE / GENERIC_ALL included)
_CHANGE = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000


def windows_open_inside(top: str, read=None, owners: bool = False) -> tuple[str, str, str] | None:
    """(path, account or "", "rights" | "owner" | "link" | "unreadable") for the first entry in top (top included)
    that another account may still change after the lock, else None (or when rights can't be read: not Windows). The
    lock (icacls /inheritance:r /grant:r) replaces only the entries for the SIDs it names: an entry the unzipping
    user gave themselves on the folder, or on any file in it, is kept, and on the folder it's inherited by every file
    (Windows test PC, Nov 1). A link inside points somewhere the lock never reaches. owners: also any entry
    another account put there before the lock, e.g. a gorilla-warden.toml in a folder every user could add files to,
    or a module the service loads in a folder a user unzipped (install.bat checks with owners; review, Nov 1).
    Not covered: a handle someone opened for writing before the lock stays usable (access is checked at open)."""
    read = read or windows_security
    own = None

    def check(p):
        nonlocal own
        if is_link(p):
            return p, "", "link"
        try:
            sd = read(p)
        except OSError:
            return p, "", "unreadable"
        if sd is False:
            raise LookupError
        owner, aces = sd
        if owners and owner and owner not in _TRUSTED_OWNERS:
            own = windows_own_sids() if own is None else own
            if owner not in own:
                return p, owner, "owner"
        mask, who = _others_rights(owner, aces, _CHANGE)
        return (p, who or "?", "rights") if mask & _CHANGE else None

    def unreadable(e):
        raise e
    try:
        hit = check(top)
        if hit:
            return hit
        for root, dirs, files in os.walk(top, onerror=unreadable):
            for name in dirs + files:
                hit = check(os.path.join(root, name))
                if hit:
                    return hit
    except LookupError:
        return None
    except OSError as e:
        return getattr(e, "filename", None) or top, "", "unreadable"
    return None


def _refuse_open_inside(path: str, what: str, read=None) -> None:
    hit = windows_open_inside(path, read, owners=True)
    if not hit:
        return
    p, who, kind = hit
    if kind == "link":
        why = f"{p} is a link to another place (a junction or symbolic link), which the lock doesn't reach"
    elif kind == "unreadable":
        why = f"{p} can't be read by an administrator, so it can't be shown safe"
    elif kind == "owner":
        why = (f"{p} was put there by {windows_account_name(who)}, not by an administrator or by you, before the "
               "folder was locked")
    else:
        why = f"{p} still lets {windows_account_name(who)} change it: its own rights entry was kept by the lock"
    does = "reads its settings there" if what == "data" else "runs the program in it"
    fix = ("Move or delete the folder, then install again (or choose a new --data-dir)." if what == "data" else
           "Unzip a fresh copy yourself into a new folder under C:\\Program Files or straight under C:\\, then "
           "install again from there.")
    raise ServiceError(f"{why}. The service {does} as SYSTEM, so another account could have its own program run with "
                       f"full rights. {fix}")


def windows_security(path: str):
    """(owner SID, [(type, flags, mask, SID), ...] or None for no DACL) of path; False where it can't be read because
    this isn't Windows. On Windows a failed read raises OSError (refused: an unreadable folder can't be shown safe)."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_void_p)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT = 1; OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION = 1 | 4
    err = adv.GetNamedSecurityInfoW(path, 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl), None,
                                    ctypes.byref(sd))
    if err:
        raise ctypes.WinError(err)
    try:
        own = _sid_str(adv, k32, owner)
        if not dacl.value:
            return own, None
        count = ctypes.c_uint16.from_address(dacl.value + 4).value     # ACL: revision, pad, size, AceCount
        aces = []
        for i in range(count):
            ace = ctypes.c_void_p()
            if not adv.GetAce(dacl, i, ctypes.byref(ace)):
                raise ctypes.WinError(ctypes.get_last_error())
            typ = ctypes.c_uint8.from_address(ace.value).value
            flags = ctypes.c_uint8.from_address(ace.value + 1).value
            if typ in (0, 1):                # ACCESS_ALLOWED / ACCESS_DENIED: header, mask, then the SID
                aces.append((typ, flags, ctypes.c_uint32.from_address(ace.value + 4).value,
                             _sid_str(adv, k32, ctypes.c_void_p(ace.value + 8))))
            else:                            # callback or object entries: kept as allow entries with every right
                aces.append((0, flags, 0x10000000, "?"))
        return own, aces
    finally:
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree(sd)


def windows_account_name(sid: str) -> str:
    """DOMAIN\\name for a SID where Windows can say, else the SID itself (for messages)."""
    if os.name != "nt" or not sid.startswith("S-1-"):
        return sid
    try:
        import ctypes
        from ctypes import wintypes
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psid = ctypes.c_void_p()
        adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        if not adv.ConvertStringSidToSidW(sid, ctypes.byref(psid)):
            return sid
        try:
            name, dom = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
            n, d, use = wintypes.DWORD(256), wintypes.DWORD(256), wintypes.DWORD()
            adv.LookupAccountSidW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR,
                                              ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
                                              ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
            if not adv.LookupAccountSidW(None, psid, name, ctypes.byref(n), dom, ctypes.byref(d), ctypes.byref(use)):
                return sid
            return f"{dom.value}\\{name.value}" if dom.value else name.value
        finally:
            k32.LocalFree.argtypes = [ctypes.c_void_p]
            k32.LocalFree(psid)
    except OSError:
        return sid


def _refuse_swappable(path: str, what: str) -> None:
    hit = windows_swappable(path)
    if not hit:
        return
    folder, who = hit
    if who in ("link", "unreadable"):
        why = (f"{folder} is a link to another place (a junction or symbolic link), and whoever may change the folder "
               "it's in could replace it" if who == "link" else
               f"the rights of {folder} can't be read, so it can't be shown that only administrators may change it")
        raise ServiceError(f"{path} can't be used: {why}. Put Gorilla Warden in a folder only administrators may "
                           "change: under C:\\Program Files (the installer's default) or a new folder straight under "
                           "C:\\ (e.g. C:\\GorillaWarden), without links in its path.")
    does = "reads its settings there" if what == "data" else "runs the program in it"
    where = "or leave out --data-dir" if what == "data" else "then install again from there"
    raise ServiceError(f"{path} could be swapped for another folder: {folder} lets {windows_account_name(who)} (not "
                       f"only administrators) rename or remove what's in it. The service {does} as SYSTEM, so that "
                       "account could have its own program run with full rights. Put Gorilla Warden in a folder only "
                       "administrators may change: under C:\\Program Files (the installer's default) or a new folder "
                       f"straight under C:\\ (e.g. C:\\GorillaWarden), {where}.")


# the Windows bundle's own top-level names (packaging/build_bundle.py, installer.nsi); "." = the updater's work files.
# The licence files came with de5cd60 (Oct 30) and were missing here: every installer built since refused its own
# Program Files folder ("holds other files"), shown by the installer smoke on Nov 1 (no release had them yet)
WIN_BUNDLE_NAMES = ("_internal", "versions", "uninstall.exe", "install.bat", "uninstall.bat",
                    "LICENSE", "NOTICE", "THIRD-PARTY-LICENSES.txt", "EULA.txt")


def windows_program_acl(folder: str) -> list[str]:
    """The program folder: the service runs from it as SYSTEM, and every account's tray starts from it at sign-in,
    so only SYSTEM and Administrators may change it; Users may read and run it. Unzipped under Downloads (or a
    folder like C:\\GW) it inherits write rights for every signed-in user, so anyone could swap the exe. OWNER RIGHTS
    (S-1-3-4): unzipped files belong to the user who unzipped them, and an owner may otherwise always rewrite the
    ACL (review, Oct 11)."""
    return ["icacls", folder, "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
            "*S-1-5-32-545:(OI)(CI)RX", "*S-1-3-4:(OI)(CI)RX"]


def _sh_quote(s: str, dollar: bool = True) -> str:
    # systemd's ExecStart quoting: double quotes, with \ and " escaped; % doubled (specifier character) and
    # $ doubled in arguments (systemd expands $VAR even inside quotes, but not in the program's path)
    if s and all(c.isalnum() or c in "/._-=:+," for c in s):
        return s
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (s.replace("$", "$$") if dollar else s) + '"'


# ------------------------------------------------------------------ install / uninstall
class Runner:
    """Runs system commands. Tests replace it to record the calls instead."""

    def run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
        try:
            # no terminal for the command: under sudo some of them run as a user (runuser, launchctl asuser), and a
            # program of that user's holding root's terminal could type into it or read what the admin types next
            r = subprocess.run(args, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               start_new_session=os.name != "nt")
        except FileNotFoundError:     # was a traceback, e.g. on Linux without systemd (WSL, containers)
            raise ServiceError(f"{args[0]} isn't available on this computer, so Gorilla Warden can't be set up as a "
                               "service here" + (" (it needs systemd)" if args[0] in ("systemctl", "loginctl") else "") +
                               ". Start it with the start script instead.") from None
        if check and r.returncode != 0:
            raise ServiceError(f"{' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    def image_path(self, name: str) -> str | None:
        """Windows: the service's command line from the registry (ImagePath), None if unreadable. The registry
        keeps it in Unicode; sc.exe's piped output is in the console's code page, which text=True decodes as ANSI,
        so a folder named "Ana María" came back wrong (probe round 31). Test runners override this."""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{name}", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                v = winreg.QueryValueEx(k, "ImagePath")[0]
        except (ImportError, OSError):
            return None
        return v if isinstance(v, str) and v else None

    def sleep(self, secs: float) -> None:
        time.sleep(secs)


def win_command_line(runner) -> str | None:
    """The installed Windows service's command line: the registry first (Unicode), then sc.exe qc's
    BINARY_PATH_NAME. None if not installed."""
    get = getattr(runner, "image_path", None)
    v = get(WIN_NAME) if get else None
    if v:
        return v
    r = runner.run(["sc.exe", "qc", WIN_NAME, "4096"], check=False)
    if r.returncode != 0:
        return None
    for line in (r.stdout or "").splitlines():
        k, _, v = line.partition(":")
        if k.strip() == "BINARY_PATH_NAME":
            return v.strip()
    return None


class ServiceError(Exception):
    pass


class GroupCheckError(ServiceError):
    """The service account's groups couldn't be read (macOS dscl failed or gave nothing): install and start stop."""


def _forget_system_update_switch(root: str = "") -> None:
    """A system install or uninstall by hand replaces whatever Update now's switch left unfinished: root's guard
    (SYS_GUARD) must not redo or undo it over this install, maybe months later (review Nov 18)."""
    from . import updater
    folder = root + SYS_UPDATE_STATE
    if os.path.isdir(folder) and not os.path.islink(folder):
        updater.clear_mark(folder)


def _forget_update_switch(ddir: str) -> None:
    """An install or uninstall by hand (or by install-linux.sh) replaces whatever an automatic update's switch had
    left unfinished: its guard must not redo that switch over this install later (gw/updater.py update-switch)."""
    from . import updater
    updater.clear_mark(os.path.abspath(ddir))


def paths(plat: str, home: str | None = None) -> dict:
    if plat == "linux":
        # always ~/.config: the user manager rarely has a shell profile's XDG_CONFIG_HOME, and the .deb's
        # upgrade and removal scripts (systemctl --user -M user@) look there too
        base = os.path.join(home or os.path.expanduser("~"), ".config")
        return {"unit": os.path.join(base, "systemd", "user", f"{NAME}.service"),
                # the tray icon at login (gw/tray_linux.py): the XDG autostart entry desktops start
                "autostart": os.path.join(base, "autostart", f"{NAME}-tray.desktop")}
    home = home or os.path.expanduser("~")
    if plat == "macos":
        return {"unit": os.path.join(home, "Library", "LaunchAgents", f"{MAC_LABEL}.plist"),
                "log": os.path.join(home, "Library", "Logs", "GorillaWarden.log"),
                # the menu-bar item (gw/tray_mac.py)
                "tray": os.path.join(home, "Library", "LaunchAgents", f"{MAC_TRAY_LABEL}.plist"),
                "tray_log": os.path.join(home, "Library", "Logs", "GorillaWarden-tray.log")}
    return {}


def _refuse_data_link(ddir: str) -> None:
    if is_link(ddir):
        raise ServiceError(f"Gorilla Warden's data folder can't be used: {ddir} is a shortcut-style link to another "
                           "folder, which Gorilla Warden can't protect.\n1. Delete the link (this leaves the folder "
                           "it points to alone).\n2. Install again.\n\nAdvanced: the folder is a junction or "
                           f"symbolic link; rmdir \"{ddir}\" removes only the link. The service writes there as "
                           "SYSTEM. Or choose another --data-dir.")


def _refuse_data_folder(ddir: str) -> None:
    """The data folder's refusals that come before the lock (a missing folder: only the folders above it)."""
    if os.path.isdir(ddir):
        # the folder is locked to SYSTEM and Administrators, everything in it included: on a folder like Documents
        # that would take the user's own files away from them. An earlier Warden data folder is fine (upgrades).
        if (os.path.normcase(ddir) != os.path.normcase(default_data_dir("windows")) and os.listdir(ddir)
                and not os.path.isfile(os.path.join(ddir, "gorilla-warden.toml"))):
            raise ServiceError(f"This folder can't be used for Gorilla Warden's data: {ddir} already holds other "
                               "files, and Gorilla Warden locks its data folder so other programs can't read it, "
                               "which would lock those files too. Choose an empty or new folder.\n\nAdvanced: "
                               "locked to SYSTEM and Administrators; or leave out --data-dir.")
        foreign = windows_foreign_owner(ddir)
        if foreign:
            raise ServiceError(f"This folder can't be used for Gorilla Warden's data: {ddir} was made by another "
                               f"account ({foreign}), not by an administrator, so that account could change what "
                               "Gorilla Warden reads there.\n1. Move or delete the folder.\n2. Install again."
                               "\n\nAdvanced: or choose another --data-dir.")
    _refuse_swappable(ddir, "data")


def _refuse_program_folder(prog: str) -> None:
    """The program folder's refusals that come before the lock (a missing folder: only the folders above it)."""
    if is_link(prog):
        raise ServiceError(f"This folder can't be used: {prog} is a shortcut-style link to another folder, which "
                           "Gorilla Warden can't protect. Choose a normal folder, or use the suggested one: "
                           "C:\\Program Files\\Gorilla Warden.\n\nAdvanced: the folder is a junction or symbolic "
                           "link, which the folder lock doesn't reach.")
    _refuse_swappable(prog, "program")
    if os.path.isdir(prog):
        other = [n for n in os.listdir(prog) if not (n.startswith((".", "gorilla-warden")) or n in WIN_BUNDLE_NAMES)]
        if other:
            raise ServiceError(f"This folder can't be used: {prog} already holds other files "
                               f"({', '.join(sorted(other)[:3])}). Gorilla Warden needs a folder of its own, so other "
                               "programs can't change it. Choose an empty folder, or use the suggested one: "
                               "C:\\Program Files\\Gorilla Warden.\n\nAdvanced: the program folder is locked to "
                               "Administrators.")


def check_folders(ddir: str, prog: str | None = None, plat: str | None = None) -> str:
    """Windows: every refusal install() can make before anything is copied, for a program folder (it needn't exist
    yet) and the data folder, changing nothing. The Windows installer runs it before it stops the old service: it
    stopped and removed it first, then copied the files, and only then did install() refuse the folder (an upgrade
    of an install in e.g. C:\\Tools\\Gorilla Warden, since C:\\Tools lets every user rename what's in it; or a custom
    folder holding other files), which left the PC with no service at all and every connected agent failing."""
    if (plat or platform()) != "windows":
        return "Nothing to check here: the folder checks are for Windows."
    ddir = os.path.abspath(ddir)
    _refuse_data_link(ddir)
    _refuse_data_folder(ddir)
    if prog:
        _refuse_program_folder(os.path.abspath(prog))
    return "The folders can be used."


def install(ddir: str, plat: str | None = None, runner: Runner | None = None, home: str | None = None,
            cmd: list[str] | None = None, cwd: str | None = None) -> str:
    plat, runner = plat or platform(), runner or Runner()
    if cmd is None:
        cmd, cwd = self_cmd(), app_root()
    ddir = os.path.abspath(ddir)    # the service starts in another folder: a relative path would be another place
    if plat == "windows":
        make_locked_dir(ddir)
        # after it, not before: a missing folder could otherwise be made a junction in between (make_locked_dir
        # then finds it there and leaves it); a folder it made itself is locked and can't be swapped any more
        _refuse_data_link(ddir)
    else:
        os.makedirs(ddir, exist_ok=True)
    p = paths(plat, home)
    if plat == "linux":
        os.makedirs(os.path.dirname(p["unit"]), exist_ok=True)
        _write(p["unit"], systemd_unit(cmd, ddir, cwd))
        os.makedirs(os.path.dirname(p["autostart"]), exist_ok=True)
        _write(p["autostart"], tray_autostart(cmd, ddir, cwd))
        runner.run(["systemctl", "--user", "daemon-reload"])
        runner.run(["systemctl", "--user", "enable", f"{NAME}.service"])
        # restart, not start: a reinstall or upgrade must replace an old copy that's still running
        runner.run(["systemctl", "--user", "restart", f"{NAME}.service"])
        # already on (an administrator did it) counts; asking again without rights fails even then
        boot = runner.run(["loginctl", "show-user", _user(), "-p", "Linger"], check=False).stdout.strip() == \
            "Linger=yes" or runner.run(["loginctl", "enable-linger"], check=False).returncode == 0
        return ("Gorilla Warden now runs in the background. It starts " +
                ("when this computer starts" if boot else "when you log in, not when the computer starts: starting "
                 "it before anyone logs in needs an administrator") +
                ", and restarts by itself if it stops. Its icon appears next to the clock the next time you log in."
                f"\n\nAdvanced: systemd user service; data in {ddir}; to show the icon now: "
                f"{shlex.join(cmd + ['tray', ddir])}" +
                ("" if boot else f"; for start at boot an administrator runs: loginctl enable-linger {_user()}") + ".")
    if plat == "macos":
        os.makedirs(os.path.dirname(p["unit"]), exist_ok=True)
        os.makedirs(os.path.dirname(p["log"]), exist_ok=True)
        job = f"gui/{_uid()}/{MAC_LABEL}"
        if runner.run(["launchctl", "bootout", job], check=False).returncode == 0:   # reinstall or upgrade:
            for _ in range(50):          # bootout returns before the job is gone; bootstrapping too soon fails
                if runner.run(["launchctl", "print", job], check=False).returncode != 0:
                    break
                runner.sleep(0.2)
        _write(p["unit"], launchd_plist(cmd, ddir, p["log"], cwd))
        for attempt in range(5):
            r = runner.run(["launchctl", "bootstrap", f"gui/{_uid()}", p["unit"]], check=attempt == 4)
            if r.returncode == 0:
                break
            runner.sleep(1.0)
        tray = _mac_tray_install(runner, p, cmd, ddir, cwd)
        return (f"Installed as a LaunchAgent; it starts when you log in and restarts if it fails. Data: {ddir}"
                + ("" if tray else ". The menu-bar icon starts at your next login."))
    if runner.run(["sc.exe", "query", WIN_NAME], check=False).returncode == 0:
        raise ServiceError("The Gorilla Warden service is already installed. Uninstall it first to reinstall.")
    # only now (refused above: the switch is still the installed service's own). On Windows an unfinished switch is
    # also its task, which runs at every start of Windows: left alone, with the file gone it started a new switch
    # over this install, to the version it had unpacked. And the boot-time resume service, with the old exe.
    _forget_update_switch(ddir)
    from .updater_win import TASK
    runner.run(["schtasks.exe", "/Delete", "/TN", TASK, "/F"], check=False)
    runner.run(["sc.exe", "delete", WIN_RESUME_NAME], check=False)
    _refuse_data_folder(ddir)
    prog = os.path.dirname(os.path.abspath(cmd[0]))
    bundle = not cwd and os.path.isdir(prog)   # the bundle (from source, cmd[0] is Python's own folder)
    if bundle:
        _refuse_program_folder(prog)
    runner.run(windows_acl(ddir))
    _refuse_open_inside(ddir, "data")
    if bundle:
        runner.run(windows_program_acl(prog))
        _refuse_open_inside(prog, "program")
    for c in windows_commands(cmd, ddir, cwd):
        runner.run(c)
    return f"Installed as the Windows service \"Gorilla Warden\"; it starts at boot and restarts if it fails. Data: {ddir}"


def _mac_tray_install(runner, p: dict, cmd: list[str], ddir: str, cwd: str | None) -> bool:
    """The menu-bar item's LaunchAgent, replaced and started now. Never fails the install: True if it started,
    False if launchd refused (e.g. no GUI session, over SSH); it then starts at the next login."""
    job = f"gui/{_uid()}/{MAC_TRAY_LABEL}"
    if runner.run(["launchctl", "bootout", job], check=False).returncode == 0:
        for _ in range(25):         # as for the service: bootstrapping before the old one is gone fails
            if runner.run(["launchctl", "print", job], check=False).returncode != 0:
                break
            runner.sleep(0.2)
    _write(p["tray"], launchd_tray_plist(cmd, ddir, p["tray_log"], cwd))
    return runner.run(["launchctl", "bootstrap", f"gui/{_uid()}", p["tray"]], check=False).returncode == 0


ADDR_FILE = "addresses.json"     # Linux system service: in SYS_RUN (RuntimeDirectory, 0755), read by every tray


def system_data_dir() -> str | None:
    """The system service's data folder when one is installed here (Linux or macOS), else None."""
    d = MAC_SYS_DATA if sys.platform == "darwin" else SYS_DATA if sys.platform.startswith("linux") else None
    return d if d and os.path.exists(os.path.join(d, "gorilla-warden.toml")) else None


def _addr_dir() -> str:
    """Where the system service publishes its addresses: Linux /run/gorilla-warden, macOS MAC_SYS_PUBLIC."""
    return MAC_SYS_PUBLIC if sys.platform == "darwin" else SYS_RUN


def publish_addresses(proxy_url: str, ui_url: str, run_dir: str | None = None) -> None:
    """The running service's addresses where every account's tray can read them: Windows HKLM (readable by
    Users); the Linux system service its RuntimeDirectory (/run/gorilla-warden, made by systemd only for it).
    Nothing secret: two local addresses."""
    if os.name != "nt":
        run_dir = run_dir or _addr_dir()
        if not os.path.isdir(run_dir) or not os.access(run_dir, os.W_OK):
            return                                        # a per-user install: its tray reads the settings file
        tmp = os.path.join(run_dir, f".{ADDR_FILE}.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"proxy": proxy_url, "dashboard": ui_url}, f)
        os.chmod(tmp, 0o644)                             # the service's umask is 077
        os.replace(tmp, os.path.join(run_dir, ADDR_FILE))
        return
    import winreg   # pragma: no cover (Windows)
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, ADDR_KEY, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, "ProxyURL", 0, winreg.REG_SZ, proxy_url)
        winreg.SetValueEx(k, "DashboardURL", 0, winreg.REG_SZ, ui_url)


def published_addresses(run_dir: str | None = None) -> tuple[str, str] | None:
    """What publish_addresses wrote (None: no service has)."""
    ok = lambda u: isinstance(u, str) and u.startswith("http://")    # noqa: E731
    if os.name != "nt":
        try:
            with open(os.path.join(run_dir or _addr_dir(), ADDR_FILE), encoding="utf-8") as f:
                d = json.load(f)
            proxy, ui = d.get("proxy"), d.get("dashboard")
        except (OSError, ValueError, AttributeError):
            return None
        return (proxy, ui) if ok(proxy) and ok(ui) else None
    try:   # pragma: no cover (Windows)
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ADDR_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            proxy, ui = winreg.QueryValueEx(k, "ProxyURL")[0], winreg.QueryValueEx(k, "DashboardURL")[0]
    except (ImportError, OSError):
        return None
    return (proxy, ui) if ok(proxy) and ok(ui) else None


def uninstall(plat: str | None = None, runner: Runner | None = None, home: str | None = None) -> str:
    plat, runner = plat or platform(), runner or Runner()
    p = paths(plat, home)
    there = plat == "windows" or os.path.exists(p["unit"])
    if plat == "linux":
        r = runner.run(["systemctl", "--user", "disable", "--now", f"{NAME}.service"], check=False)
        said = ((r.stderr or "") + (r.stdout or "")).strip()
        if r.returncode and os.path.exists(p["unit"]) and "not loaded" not in said and "does not exist" not in said:
            # e.g. "Failed to connect to bus" (su, ssh): removing the file now would leave it running or enabled
            raise ServiceError("Couldn't stop the service, so nothing was removed: " + (said[:300] or "systemctl "
                               "failed") + ". Run this again from your own login (not su or sudo).")
        _remove(p["unit"])
        _remove(p["autostart"])
        runner.run(["systemctl", "--user", "daemon-reload"], check=False)
    elif plat == "macos":
        job = f"gui/{_uid()}/{MAC_LABEL}"
        r = runner.run(["launchctl", "bootout", job], check=False)
        for _ in range(50):        # up to 10 s: bootout returns before the job is gone (release run, Oct 17)
            if runner.run(["launchctl", "print", job], check=False).returncode != 0:
                break
            runner.sleep(0.2)
        else:
            # still loaded: removing the file now would leave it running, and starting again at every login
            said = ((r.stderr or "") + (r.stdout or "")).strip()
            raise ServiceError("Couldn't stop the service, so nothing was removed" + (f": {said[:300]}" if said
                               else "") + ". Run this again from your own login, or restart the Mac and try again.")
        _remove(p["unit"])
        # the menu-bar item, after the service: stopped now, and with its file gone it never starts again at login
        runner.run(["launchctl", "bootout", f"gui/{_uid()}/{MAC_TRAY_LABEL}"], check=False)
        _remove(p["tray"])
    else:
        runner.run(["sc.exe", "stop", WIN_NAME], check=False)
        for _ in range(40):     # up to 20 s: its processes finish their requests and write their usage rows
            if "STOP_PENDING" not in (runner.run(["sc.exe", "query", WIN_NAME], check=False).stdout or ""):
                break
            runner.sleep(0.5)
        runner.run(["sc.exe", "delete", WIN_RESUME_NAME], check=False)     # an update's, if one was cut off
        # and its task: with no service and (after --purge) no data folder, its run at each start of Windows failed
        # before it could remove itself
        from .updater_win import TASK
        runner.run(["schtasks.exe", "/Delete", "/TN", TASK, "/F"], check=False)
        r = runner.run(["sc.exe", "delete", WIN_NAME], check=False)
        runner.run(["reg.exe", "delete", "HKLM\\" + ADDR_KEY, "/f", "/reg:64"], check=False)   # its addresses
        if r.returncode not in (0, 1060, 1072):    # no such service (already removed); marked for deletion
            raise ServiceError(f"Couldn't remove the service: {(r.stderr or r.stdout).strip()[:300]}")
        there = r.returncode != 1060
    return "The Gorilla Warden service is stopped and removed." if there else \
        "There was no Gorilla Warden service to remove."


READ_CAP = 1 << 20           # a settings file or unit file is a few kB


def read_plain(path: str, uid: int | None = None, cap: int = READ_CAP, follow: bool | None = None) -> bytes:
    """A small file's bytes through one handle: a plain file (a FIFO or device can't hang or feed root: opened
    non-blocking, refused on the handle), at most cap bytes, owned by uid if given. follow (default: not as root):
    whether a link at path is followed; root never follows one into a user's folder (an agent running as that user
    could point it at /etc/shadow or a FIFO; review of Nov 14 12:xx). OSError if it isn't such a file."""
    if follow is None:
        follow = not (os.name != "nt" and os.geteuid() == 0)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | (0 if follow else getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path} isn't a plain file")
        if uid is not None and st.st_uid != uid:
            raise OSError(f"{path} doesn't belong to the expected account")
        if st.st_size > cap:
            raise OSError(f"{path} is too big for a settings file")
        out = b""
        while len(out) <= cap:
            chunk = os.read(fd, cap + 1 - len(out))
            if not chunk:
                return out
            out += chunk
        raise OSError(f"{path} is too big for a settings file")
    finally:
        os.close(fd)


def listener_uids(port: int, runner: "Runner | None" = None, proc: str | None = None) -> set[int] | None:
    """The accounts of whatever listens on TCP port (any address) here; None if that can't be told. Linux: the
    owner column of /proc/net/tcp{,6}; macOS: lsof. Used before root prints a setup link for the system service:
    while its ports are free for a moment (the move stops the per-user service) a program of the user's could
    answer as Gorilla Warden and catch the link from the page's address (review of Nov 14 12:xx)."""
    if proc is not None or sys.platform.startswith("linux"):
        uids, seen = set(), False
        for name in ("tcp", "tcp6"):
            try:
                with open(os.path.join(proc or "/proc", "net", name), encoding="ascii") as f:
                    lines = f.read().splitlines()[1:]
            except OSError:
                continue
            seen = True
            for line in lines:
                parts = line.split()
                if len(parts) > 7 and parts[3] == "0A" and int(parts[1].rsplit(":", 1)[1], 16) == port:
                    uids.add(int(parts[7]))
        return uids if seen else None
    if sys.platform == "darwin":
        r = (runner or Runner()).run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fu"], check=False)
        if r.returncode not in (0, 1):      # 1: nothing listens
            return None
        return {int(l[1:]) for l in (r.stdout or "").splitlines() if l[:1] == "u" and l[1:].isdigit()}
    return None


def ports_are_the_services(cfg, uid: int, runner: "Runner | None" = None, proc: str | None = None) -> str | None:
    """None if the proxy and dashboard ports are listened on only by the service account (uid); else why not, in
    plain words, so root never prints a setup link to a page another program serves."""
    for port in (cfg.port, cfg.ui_port):
        uids = listener_uids(port, runner, proc)
        if uids is None:
            return f"couldn't tell which program listens on port {port}"
        if not uids:
            return f"nothing listens on port {port}"
        if uids != {uid}:
            return f"port {port} is held by a program of another account, not by Gorilla Warden's service"
    return None


def installed_data_dir(plat: str | None = None, runner: Runner | None = None, home: str | None = None) -> str | None:
    """The --data-dir the installed service runs with (None if not installed or unreadable), so uninstall --purge,
    check and a reinstall act on the folder the service really uses, not the default one."""
    plat, runner = plat or platform(), runner or Runner()
    try:
        if plat == "linux":
            import shlex
            text = read_plain(paths("linux", home)["unit"]).decode("utf-8")
            line = next((l[len("ExecStart="):] for l in text.splitlines() if l.startswith("ExecStart=")), None)
            if line is None:
                return None
            args = [a.replace("%%", "%").replace("$$", "$") for a in shlex.split(line)]   # undo _sh_quote
        elif plat == "macos":
            import plistlib
            args = plistlib.loads(read_plain(paths("macos", home)["unit"])).get("ProgramArguments") or []
        else:
            out = win_command_line(runner) or ""
            m = re.search(r'--data-dir\s+(?:"((?:[^"\\]|\\.)*)"|(\S+))', out)
            if not m:
                return None
            if m.group(2) is not None:
                return m.group(2)
            d = m.group(1).replace('\\"', '"')         # list2cmdline: \" inside, \\ doubled before the closing quote
            return d[:-1] if d.endswith("\\\\") else d
    except (OSError, ValueError, StopIteration):
        return None
    i = len(args) - 1 - args[::-1].index("--data-dir") if "--data-dir" in args else -1
    return args[i + 1] if 0 <= i < len(args) - 1 else None


def status(plat: str | None = None, runner: Runner | None = None, home: str | None = None) -> str:
    plat, runner = plat or platform(), runner or Runner()
    if plat == "linux":
        if not os.path.exists(paths("linux", home)["unit"]):   # is-active says "inactive" for unknown units too
            return "not installed"
        r = runner.run(["systemctl", "--user", "is-active", f"{NAME}.service"], check=False)
    elif plat == "macos":
        r = runner.run(["launchctl", "print", f"gui/{_uid()}/{MAC_LABEL}"], check=False)
        return "running" if r.returncode == 0 and "state = running" in r.stdout else \
            "installed, not running" if r.returncode == 0 else "not installed"
    else:
        r = runner.run(["sc.exe", "query", WIN_NAME], check=False)
        if r.returncode == 0:       # as on Linux: a service starting or stopping isn't "not running" (yet)
            for word, said in (("START_PENDING", "starting"), ("STOP_PENDING", "stopping"), ("RUNNING", "running")):
                if word in r.stdout:
                    return said
        return "not installed" if r.returncode == 1060 else \
            "installed, not running" if r.returncode == 0 else "unknown"
    state = r.stdout.strip()   # the unit file exists, so anything else is an installed service in some state
    return {"active": "running", "inactive": "installed, not running", "failed": "failed (restarting)",
            "activating": "starting (or waiting to restart after a failure)",
            "deactivating": "stopping"}.get(state, f"installed ({state or 'state unknown'})")


def _fetch(port: int, path: str) -> tuple[int, bytes] | None:
    """GET http://127.0.0.1:<port><path>. Loopback only by construction (the core makes no other calls)."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            s.settimeout(2)
            s.sendall(f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
            data = b""
            while len(data) < 65536:
                chunk = s.recv(8192)
                if not chunk:
                    break
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), body
    except (OSError, ValueError, IndexError):
        return None


def _json_ok(body: bytes) -> bool:
    import json
    try:
        return json.loads(body).get("ok") is True
    except (ValueError, AttributeError):
        return False


_CHECK_WORDS = {"usage_log": "its usage log can't be read", "agents": "its list of agents can't be read"}


def _checks(body: bytes) -> dict:
    import json
    try:
        c = json.loads(body).get("checks")
        return c if isinstance(c, dict) else {}
    except (ValueError, AttributeError):
        return {}


def _answers(body: bytes) -> bool:
    return bool(_checks(body))


def _failing_checks(body: bytes, tolerate=frozenset()) -> list[str]:
    return [_CHECK_WORDS.get(k, v if isinstance(v, str) else k) for k, v in _checks(body).items()
            if v is not True and k not in tolerate]


def _connectable(port: int) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def log_hint(plat: str | None = None, ddir: str | None = None) -> str:
    plat = plat or platform()
    if plat == "windows":
        where = os.path.join(ddir or default_data_dir(plat), "gorilla-warden.log")      # gw.app.SERVICE_LOG
        return f"{where}, and Event Viewer > Windows Logs > Application (source: {WIN_NAME})"
    if plat == "macos":
        return paths("macos")["log"]
    return f"journalctl --user -u {NAME}"


def _settings_for_check(ddir: str):
    """The settings the checks need (ports). As root (Update now on a system install), the service account's file
    is read through read_plain: a link, FIFO or huge file can't hang or feed root (second review, Nov 17)."""
    from . import config as config_mod
    cfg_file = os.path.join(ddir, "gorilla-warden.toml")
    if not os.path.lexists(cfg_file):
        return config_mod.Config()
    if os.name != "nt" and os.geteuid() == 0:
        return config_mod.load(cfg_file, data=read_plain(cfg_file))
    return config_mod.load(cfg_file)


def deep_failures(ddir: str, fetch=_fetch) -> set[str] | None:
    """The deep checks the running version fails now (taken before an update: a key that already couldn't be
    decrypted mustn't fail the new version). None: no answer."""
    import json
    from . import config as config_mod
    cfg = _settings_for_check(ddir)
    h = fetch(cfg.port, "/healthz?deep=1")
    if not h:
        return None
    try:
        checks = json.loads(h[1]).get("checks") or {}
    except (ValueError, AttributeError):
        return set()
    return {k for k, v in checks.items() if v is not True}


def check(ddir: str, wait: float = 30.0, fetch=_fetch, connectable=_connectable, sleep=None, clock=None,
          plat: str | None = None, deep: bool = False, tolerate: set[str] | frozenset = frozenset()) -> tuple[bool, str]:
    """After install: wait until the proxy and the dashboard answer as Gorilla Warden. If they don't, say why in
    plain words: another program on one of its ports, or the service didn't start (with where its log is).
    deep (the updater): the proxy must also be able to read its database and decrypt every stored key
    (/healthz?deep=1; a version before it ignores the question and answers ok). Checks in tolerate failed
    before the update too (deep_failures) and don't count."""
    import time
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    from . import config as config_mod
    cfg_file = os.path.join(ddir, "gorilla-warden.toml")     # named in its messages
    cfg = _settings_for_check(ddir)
    proxy, ui = cfg.port, cfg.ui_port

    failing: list[str] = []

    def ours() -> tuple[bool, bool]:
        h = fetch(proxy, "/healthz?deep=1" if deep else "/healthz")
        d = fetch(ui, "/")
        failing[:] = _failing_checks(h[1], tolerate) if h and h[0] == 503 else []
        p_ok = bool(h and (h[0] == 200 and _json_ok(h[1]) or h[0] == 503 and _answers(h[1]) and not failing))
        return p_ok, bool(d and d[0] == 200 and b"Gorilla Warden" in d[1])

    end = clock() + wait
    while True:
        p_ok, d_ok = ours()
        if p_ok and d_ok:
            return True, f"Gorilla Warden is running. Open its dashboard in your browser: http://127.0.0.1:{ui}/"
        if clock() >= end:
            break
        sleep(1.0)
    # the words a person sees (installer pop-ups, the initech's standing order of Nov 18): plain steps first, the ports,
    # checks, file and log names on an Advanced line
    icon = {"windows": "click Gorilla Warden's icon next to the clock",
            "macos": "click the ape icon in the menu bar"}.get(plat or platform(), "")
    if failing and not p_ok:
        also = "" if d_ok else f" Its dashboard didn't answer either (http://127.0.0.1:{ui}/)."
        report = (f"{icon} and choose Report a bug, or email support@flamingape.ai" if icon else
                  f"use Report a bug at the top of the dashboard (http://127.0.0.1:{ui}/), or email support@flamingape.ai")
        return False, ("Gorilla Warden started, but it can't pass your agents' requests on yet, so connected agents "
                       "won't reach their provider.\n"
                       "1. Restart your computer.\n"
                       f"2. If this message or the problem comes back, {report}.\n\n"
                       f"Advanced: its proxy can't serve requests: {'; '.join(failing)}.{also} "
                       f"Details in {log_hint(plat, ddir)}.")
    taken = [port for port, ok in ((proxy, p_ok), (ui, d_ok)) if not ok and connectable(port)]
    if taken:
        ports = f"port {taken[0]} is" if len(taken) == 1 else f"ports {taken[0]} and {taken[1]} are"
        # it keeps retrying on all three systems (Windows every 30 s, systemd Restart=always, launchd KeepAlive)
        return False, ("Gorilla Warden is installed, but it can't start yet: another program on this computer is "
                       "already using a connection point (port) it needs.\n"
                       "1. Close the other program, or restart your computer.\n"
                       "2. Gorilla Warden then starts by itself.\n\n"
                       f"Advanced: {ports} used by another program. To use other ports, change [server] port or "
                       f"[ui] port in {cfg_file} and restart the Gorilla Warden service.")
    where = f"{icon} and choose Open dashboard" if icon else f"go to http://127.0.0.1:{ui}/"
    return False, ("Gorilla Warden is installed but is taking longer than usual to start.\n"
                   f"1. Wait a minute, then {where}.\n"
                   "2. If it still doesn't open, restart your computer.\n\n"
                   f"Advanced: its service didn't answer within {wait:.0f} seconds; the reason is in "
                   f"{log_hint(plat, ddir)}.")


PURGE_REQUEST = "purge-key.request"
KEY_STAYS = ("The service didn't delete its master key as it stopped. It stays in the Windows Credential Manager "
             "of the Local System account; it can't decrypt anything once the data folder is gone.")


def purge_key_if_requested(ddir: str) -> str | None:
    """Windows uninstall with data deletion: the master key is in the service account's (LocalSystem's)
    Credential Manager, which the uninstaller, running as the signed-in admin, can't reach. So the uninstaller
    leaves PURGE_REQUEST in the data folder (closed to all but SYSTEM and Administrators) and stops the service;
    the service, as it stops, deletes its own key. Returns a line for the Event Log, or None if not requested."""
    marker = os.path.join(ddir, PURGE_REQUEST)
    if not os.path.exists(marker):
        return None
    os.remove(marker)
    key_path = _key_path(ddir)
    gone = purge(None, key_path) if key_path else []
    return ("Gorilla Warden deleted its master key as asked by the uninstaller: " + ", ".join(gone) if gone else
            "Gorilla Warden: the uninstaller asked to delete the master key, but none was found.")


PURGE_RESULT = "purge-key.result"     # the one-time task's answer (purge_key_as_system)
PURGE_TASK = "Gorilla Warden key removal"


def purge_task_xml(cmd: list[str], ddir: str, cwd: str | None = None) -> str:
    """A one-time task as SYSTEM (LocalSystem, the service's own account) that runs `service purge-key --as-system`.
    The same form as the updater's (gw/updater_win.py task_xml): from XML, so no 261-character command limit and
    no battery conditions; no trigger: it runs once, by /Run."""
    from xml.sax.saxutils import escape
    args = subprocess.list2cmdline(cmd[1:] + ["service", "purge-key", "--as-system", "--data-dir", ddir])
    wd = f"<WorkingDirectory>{escape(cwd)}</WorkingDirectory>" if cwd else ""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Gorilla Warden: delete the master key after an uninstall (runs once)</Description></RegistrationInfo>
  <Principals><Principal id="System"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="System"><Exec><Command>{escape(cmd[0])}</Command><Arguments>{escape(args)}</Arguments>{wd}</Exec></Actions>
</Task>
"""


def purge_key_as_system(ddir: str, runner: "Runner | None" = None, cmd: list[str] | None = None,
                        cwd: str | None = None, wait: float = 60.0, sleep=time.sleep) -> str | None:
    """Audit 2 F-004: the service deletes its own key as it stops (purge_key_if_requested), but one slow to stop,
    or not running at all, left the key in LocalSystem's Credential Manager. Then the uninstaller (an
    administrator, not SYSTEM) hands the request to a one-time task as SYSTEM and waits for its answer.
    Returns the task's line, or None if it didn't answer (the key may stay). Nothing to do without a request."""
    marker, result = os.path.join(ddir, PURGE_REQUEST), os.path.join(ddir, PURGE_RESULT)
    if not os.path.exists(marker):
        return "Gorilla Warden: the master key was already deleted."
    runner, cmd = runner or Runner(), cmd or self_cmd()
    try:
        os.remove(result)
    except OSError:
        pass
    try:
        fd, xml_path = tempfile.mkstemp(prefix="gw-purge-", suffix=".xml", dir=ddir)
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(purge_task_xml(cmd, ddir, cwd))
    except OSError:
        return None
    try:
        for c in (["schtasks.exe", "/Create", "/TN", PURGE_TASK, "/XML", xml_path, "/F"],
                  ["schtasks.exe", "/Run", "/TN", PURGE_TASK]):
            if runner.run(c, check=False).returncode != 0:
                return None
        for _ in range(max(1, int(wait / 0.5))):
            if os.path.exists(result):     # written whole or not at all (_write)
                try:
                    with open(result, encoding="utf-8") as f:
                        return f.read().strip() or None
                except OSError:
                    pass
            sleep(0.5)
        return None
    finally:
        runner.run(["schtasks.exe", "/Delete", "/TN", PURGE_TASK, "/F"], check=False)
        for p in (xml_path, result):
            try:
                os.remove(p)
            except OSError:
                pass


def purge_key_task_run(ddir: str) -> int:
    """`service purge-key --as-system`: the one-time task's own work, as SYSTEM. Its answer goes to PURGE_RESULT
    for the waiting uninstaller (a task's output goes nowhere). 0 = deleted or none found."""
    try:
        msg, code = purge_key_if_requested(ddir), 0
        if msg is None:
            msg = "Gorilla Warden: the master key was already deleted."
    except Exception as e:      # the request stays, so the uninstaller says the key may stay
        msg, code = None, 1
        print(f"Couldn't delete the master key: {type(e).__name__}: {e}", file=sys.stderr)
    if msg:
        _write(os.path.join(ddir, PURGE_RESULT), msg)
    return code


OWN_FILES = ("gorilla-warden.toml", "gorilla-warden.toml.tmp", "gorilla-warden.log", "gorilla-warden.log.1",
             PURGE_REQUEST, PURGE_RESULT, "open-setup.html", "open-setup.where",     # gw/setup.py's redirect page
             "tray.lock",       # gw/tray_mac.py's one-per-user lock; without it a macOS purge kept the folder
             "tray.log", "tray.log.1")      # gw/tray.py's TrayLog, written by each tray as it starts
DB_FILES = ("", "-wal", "-shm", "-journal")     # SQLite's companions of the database file


def purge(ddir: str | None, key_path: str | None, db: str | None = None) -> list[str]:
    """Delete settings, usage history (ddir; None keeps them) and the master key. Returns what was removed.
    Only Gorilla Warden's own files: --data-dir may name a folder that holds other things (it deleted the whole
    folder before); the folder itself goes only if nothing else is left in it. db: the database the config names."""
    from . import vault
    gone = []
    had_file = bool(key_path) and os.path.exists(key_path)
    if had_file:
        os.remove(key_path)
        gone.append(key_path)
    # Linux keeps the key in the store only with key_store = "os", which moves the file in: a key file means the
    # store was never used, so the keyring isn't asked (it could take up to vault.LINUX_STORE_WAIT_S)
    if key_path and not (had_file and sys.platform.startswith("linux")) and vault.delete_os_key(key_path):
        gone.append("the master key in the OS secure store")
    if key_path and os.path.isfile(key_path + ".lock"):    # vault._creation_lock's; it outlived every purge
        os.remove(key_path + ".lock")
        gone.append(key_path + ".lock")
    # its folder too, if it is the default one (~/.config/gorilla-warden) and nothing else is left in it
    kdir = os.path.dirname(os.path.abspath(key_path)) if key_path else None
    if kdir and os.path.normcase(kdir) == os.path.normcase(os.path.abspath(vault.key_dir())) and \
            os.path.isdir(kdir) and not os.listdir(kdir):
        os.rmdir(kdir)
        gone.append(kdir)
    if ddir and os.path.isdir(ddir):
        dbs = [os.path.join(ddir, n) for n in ("gorilla-warden.db", "gw.db")] + ([db] if db else [])
        from . import setup as setup_mod
        for d in dbs:      # a snap/flatpak browser's copy of the setup page, in Downloads (gw/setup.py open_link)
            setup_mod.remove_page(d)
        files = [os.path.join(ddir, n) for n in OWN_FILES + ("crashes.json", "update-result.json")] + [d + s for d in dbs for s in DB_FILES]
        backups = os.path.join(ddir, "backups")
        for d in dbs:   # its other names: kept rows, damaged files moved aside, the settings copy (gw/settingscopy.py)
            name = glob.escape(os.path.basename(d))
            files += glob.glob(glob.escape(d) + ".unwritten-*.jsonl") + glob.glob(glob.escape(d) + ".damaged-*")
            files.append(os.path.join(os.path.dirname(os.path.abspath(d)), "open-setup.html"))
            files += glob.glob(os.path.join(glob.escape(os.path.dirname(os.path.abspath(d))), "backups",
                                            name + ".settings*.db*"))
        files += glob.glob(os.path.join(glob.escape(backups), "updates", "before-*.db"))   # gw/updater.py
        # programs connected from the dashboard (gw/connect.py): their list, its lock and the backups of the files
        # they changed, once uninstall has undone every connection. One it couldn't undo keeps them all (the backups
        # hold its files as they were); before, they always stayed and the folder was "not Gorilla Warden's"
        stamps = []
        if not connections_left(ddir):
            files += [os.path.join(ddir, n) for n in ("connected.json", "connected.lock")]
            stamps = [d for d in glob.glob(os.path.join(glob.escape(backups), "*"))
                      if re.fullmatch(r"\d{8}-\d{6}-\d{6}", os.path.basename(d)) and os.path.isdir(d)]
            for d in stamps:
                files += [os.path.join(d, n) for n in os.listdir(d) if n == "manifest.json" or re.match(r"\d+-", n)]
        for f in dict.fromkeys(os.path.abspath(f) for f in files):
            if os.path.isfile(f):
                os.remove(f)
                gone.append(f)
        for d in (*stamps, os.path.join(backups, "updates"), backups, ddir):     # each only if nothing else is in it
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
                gone.append(d)
    return gone


def connections_left(ddir: str) -> bool:
    """Programs still recorded as connected in `ddir` (an unreadable list counts as some)."""
    from . import connect
    try:
        return bool(connect.load_state(ddir)["agents"])
    except Exception:
        return True


def _write(path: str, text: str):
    """Whole or not at all: the unit was truncated, then written, so a full disk or a power cut during an update's
    reinstall left it empty, and after the next reboot nothing started (going back rewrote it the same way)."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:      # not every system can sync a folder (Windows); the rename itself is atomic
        pass


def _remove(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _uid() -> int:
    return os.getuid() if hasattr(os, "getuid") else 0     # macOS paths only; 0 lets the tests run on Windows


def _user() -> str:
    import getpass
    return getpass.getuser()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gorilla-warden service",
                                 description="Run Gorilla Warden as a background service (starts by itself).")
    ap.add_argument("action", choices=["install", "uninstall", "status", "check", "check-folders", "purge-key"])
    ap.add_argument("--data-dir", help="data folder (default: the installed service's, else "
                                       f"{default_data_dir()})")
    ap.add_argument("--purge", action="store_true",
                    help="with uninstall: also delete settings, usage history and the master key")
    ap.add_argument("--confirmed", action="store_true",
                    help="with uninstall --system --purge: DELETE was already typed in the tray or menu-bar item's "
                         "Uninstall window (its administrator dialog runs this)")
    ap.add_argument("--remove-app", action="store_true",
                    help="with uninstall --system --purge --confirmed, Linux: also remove the program itself (the "
                         "tray's Uninstall Gorilla Warden...)")
    ap.add_argument("--wait", type=float, default=30.0,
                    help="with check or install: seconds to wait for it to answer (default: %(default)s)")
    ap.add_argument("--no-check", action="store_true", help="with install: don't wait for it to answer")
    ap.add_argument("--system", action="store_true",
                    help="with install, Linux: run as its own system account (needs sudo; data in /var/lib)")
    ap.add_argument("--from-user", metavar="NAME",
                    help="with install --system: move this user's own install (default: the user who ran sudo)")
    ap.add_argument("--as-system", action="store_true", help=argparse.SUPPRESS)     # purge-key's own task
    ap.add_argument("--program-dir", help="with check-folders: the folder the program will be installed in")
    ap.add_argument("--data-dir-out", help="with check-folders: if the folders can be used and the data folder "
                                           "isn't the default one, write its path to this file (UTF-16LE)")
    a = ap.parse_args(argv)
    from . import config as config_mod
    try:
        if a.action == "check-folders":     # the installer, before it removes the old service
            # the folder the installed service uses: an upgrade must keep it. The installer removes that service
            # before `service install` runs, which then can't find it any more and took the default folder: a
            # service installed with --data-dir came back with no settings, and every connected agent failed
            ddir = a.data_dir or installed_data_dir() or default_data_dir()
            try:
                print(check_folders(ddir, a.program_dir))
            except ServiceError as e:       # 3, not 1: the installer goes on after any other failure to run it
                print(e, file=sys.stderr)
                return 3
            # for the installer's `service install --data-dir`, only when it isn't the default folder. UTF-16LE
            # with no BOM or newline, read by NSIS FileReadUTF16LE: any folder name passes unchanged. Not a drive's
            # root (C:\): its \ would escape the closing quote of --data-dir "..." (and install refuses it anyway)
            ddir = os.path.abspath(ddir)
            if (a.data_dir_out and not ddir.endswith(("\\", "/"))
                    and os.path.normcase(ddir) != os.path.normcase(os.path.abspath(default_data_dir()))):
                with open(a.data_dir_out, "wb") as f:
                    f.write(ddir.encode("utf-16-le"))
            return 0
        if a.system:     # docs/system-account-design.md sections 2 and 3 (initech, Nov 13)
            plat = platform()
            if a.action not in ("install", "uninstall") or plat == "windows" or a.purge and a.action != "uninstall":
                raise ServiceError("--system is for `service install` and `service uninstall [--purge]` on Linux "
                                   "and macOS (the Windows service already runs as its own account).")
            mac = plat == "macos"
            state, sys_user, sys_data = ((MAC_SYS_STATE, MAC_SYS_USER, MAC_SYS_DATA) if mac else
                                         (SYS_STATE, SYS_USER, SYS_DATA))
            if a.action == "uninstall":
                if a.purge:
                    if os.geteuid() != 0:       # refused before asking, as without --purge
                        (uninstall_system_mac if mac else uninstall_system_linux)(euid=os.geteuid)
                    print(f"This deletes all Gorilla Warden settings, usage history and stored API keys in "
                          f"{state}, and the {sys_user} account.")
                    if a.confirmed:     # typed in "Uninstall Gorilla Warden..." (1.1, initech, Nov 29)
                        answer = "DELETE"
                    else:
                        try:
                            answer = input("Type DELETE to confirm: ")
                        except EOFError:    # no one to ask (stdin closed): same as declining
                            answer = ""
                    if answer.strip() != "DELETE":
                        print("Nothing deleted; the service is still installed.")
                        return 2
                print(uninstall_system_mac(purge=a.purge, cmd=self_cmd(), cwd=app_root()) if mac else
                      uninstall_system_linux(cmd=self_cmd(), cwd=app_root(), purge=a.purge,
                                             remove_app=a.purge and a.confirmed and a.remove_app))
                return 0
            from .admin import sudo_home
            from . import sysmove
            user, home = os.environ.get("SUDO_USER", ""), sudo_home()
            if a.from_user and os.geteuid() != 0:      # refused first, as install_system_linux does
                install_system_linux([], euid=os.geteuid)
            if a.from_user:
                import pwd
                try:
                    user, home = a.from_user, pwd.getpwnam(a.from_user).pw_dir
                except KeyError:
                    raise ServiceError(f"There is no user {a.from_user!r} on this computer.") from None
            runner = Runner()
            move = (lambda acct: sysmove.move_user_install(user, home, runner=runner,
                                                           chown=lambda p, u, g: os.chown(p, u, g, follow_symlinks=False),
                                                           account=lambda n: acct, plat=plat)) if home else None
            if mac:
                if os.geteuid() != 0:
                    install_system_mac([], euid=os.geteuid)
                print(install_system_mac(self_cmd(), app_root(), runner=runner, before_start=move))
            else:
                print(install_system_linux(self_cmd(), app_root(), runner=runner, before_start=move))
            if not a.no_check:
                ok, msg = check(sys_data, a.wait)
                print(msg)
                if not ok:
                    return 1
                # a fresh install: the first-run link (only root can make one now; the user can't open the folder)
                from . import setup
                from . import config as config_mod
                from .admin import as_owner
                try:
                    cfg = config_mod.load(os.path.join(sys_data, "gorilla-warden.toml"))
                    # check() only saw something answer like Gorilla Warden: the link goes out only if the
                    # service's own account holds both ports (review of Nov 14 12:xx: a program of the user's
                    # could take them while the move had them free and catch the link)
                    import pwd
                    why = ports_are_the_services(cfg, pwd.getpwnam(MAC_SYS_USER if mac else SYS_USER).pw_uid,
                                                 runner)
                    if why:
                        raise ServiceError(why)
                    with as_owner(sys_data):
                        url = setup.mint_link(cfg)
                except Exception as e:      # the service runs anyway: say how to get one instead
                    url = None
                    print(f"Couldn't make the setup link. To make one, run: sudo gorilla-warden setup-link\nDetails: {e}")
                if url:
                    print("Open this one-time link in your browser to choose the dashboard password:\n" + url)
            return 0
        a.data_dir = a.data_dir or installed_data_dir() or default_data_dir()
        if a.action == "purge-key":     # Windows uninstaller, after the service stopped without deleting its key
            a.data_dir = os.path.abspath(a.data_dir)
            if a.as_system:
                return purge_key_task_run(a.data_dir)
            msg = purge_key_as_system(a.data_dir, cwd=app_root())
            print(msg or KEY_STAYS)
            return 0 if msg else 1
        if a.action == "install":
            if platform() != "windows":     # Windows: in install(), once it isn't refused
                _forget_update_switch(a.data_dir)
            print(install(a.data_dir))
            if not a.no_check:
                ok, msg = check(a.data_dir, a.wait)
                print(msg)
                return 0 if ok else 1
        elif a.action == "status":
            print(status())
        elif a.action == "check":
            ok, msg = check(a.data_dir, a.wait)
            print(msg)
            return 0 if ok else 1
        else:
            a.data_dir = os.path.abspath(a.data_dir)
            key_path, db = _own_paths(a.data_dir) if a.purge else (None, None)
            # never delete what may be another install's: a database outside the folder (the confirmation names
            # only the folder), or a key path relative to wherever the app ran (here it would be this shell's)
            kept = [p for p in (db, key_path) if p and (not os.path.isabs(p) or p == db and not _inside(p, a.data_dir))]
            key_path = None if key_path in kept else key_path
            shared = _key_users(key_path, a.data_dir) if key_path else []
            if a.purge:
                print(f"This deletes all Gorilla Warden settings, usage history and stored API keys in {a.data_dir}.")
                try:
                    answer = input("Type DELETE to confirm: ")
                except EOFError:    # no one to ask (stdin closed): same as declining
                    answer = ""
                if answer.strip() != "DELETE":
                    print("Nothing deleted; the service is still installed.")
                    return 2        # the uninstall scripts stop here instead of removing the app under it
            marker = os.path.join(a.data_dir, PURGE_REQUEST)
            asked = a.purge and platform() == "windows" and os.path.isdir(a.data_dir)
            if asked:
                # the key is in the service account's Credential Manager, which only the service can reach:
                # it deletes its own key as it stops (as the installer's uninstaller does)
                _write(marker, "")
            # programs connected from the dashboard or the tray go back to their providers first (plan section 4:
            # "uninstall always restores"); before a purge, which would delete the list of what was changed
            from . import connect
            from .app import data_dir as user_data_dir
            for line in connect.disconnect_everywhere([a.data_dir, user_data_dir()]):
                print(line)
            print(uninstall())
            _forget_update_switch(a.data_dir)
            if a.purge:
                if asked:
                    for _ in range(60):
                        if not os.path.exists(marker):
                            break
                        time.sleep(0.5)
                    else:
                        print(purge_key_as_system(a.data_dir, cwd=app_root()) or KEY_STAYS)
                for g in purge(a.data_dir, None if shared else key_path, None if db in kept else db):
                    print("Deleted", g)
                for p in kept:
                    print(f"Kept {p}: " + ("it is outside " + a.data_dir if os.path.isabs(p) else
                                           "the settings name it relative to the folder the app ran in")
                          + ". Delete it yourself if no other Gorilla Warden uses it.")
                if shared:
                    print(f"Kept the master key {key_path}: the Gorilla Warden settings in {shared[0]} use it too.")
                if connections_left(a.data_dir):
                    print(f"Kept the list of connected programs and the backups of their files in {a.data_dir}: "
                          "a connection couldn't be undone (see above). Undo it from those backups, then delete "
                          "the folder.")
                elif os.path.isdir(a.data_dir):
                    print(f"Kept the folder {a.data_dir}: it holds files that aren't Gorilla Warden's.")
            else:
                print(f"Your settings and usage history are kept in {a.data_dir} "
                      "(uninstall --purge deletes them).")
    except ServiceError as e:
        print(e, file=sys.stderr)
        return 1
    except PermissionError:
        print("This needs administrator approval. On Windows, open the Command Prompt as administrator and run it "
              "again; on Mac or Linux, put sudo in front of the command.", file=sys.stderr)
        return 1
    except config_mod.ConfigError as e:     # was a traceback; before uninstall --purge changes anything
        print(f"Can't read Gorilla Warden's settings: {e}", file=sys.stderr)
        if a.action == "uninstall":     # only --purge reads them, before anything is removed: as declining, so
            print("Nothing deleted; the service is still installed.", file=sys.stderr)   # the scripts stop too
            return 2
        return 1
    except OSError as e:
        print("Couldn't finish. Run the same command again; if it keeps failing, use Report a bug.\nDetails: "
              f"{e.strerror or e}" + (f" ({e.filename})" if e.filename else ""), file=sys.stderr)
        return 1
    return 0


def _own_paths(ddir: str) -> tuple[str | None, str | None]:
    """The master key file and the database that the data folder's settings name (None, None without settings)."""
    cfg_file = os.path.join(ddir, "gorilla-warden.toml")
    if not os.path.exists(cfg_file):
        return None, None
    from . import config as config_mod
    cfg = config_mod.load(cfg_file)
    return cfg.key_path or cfg.db + ".key", cfg.db      # key as in open_vault


def _key_path(ddir: str) -> str | None:
    return _own_paths(ddir)[0]


def _inside(path: str, folder: str) -> bool:
    p, f = (os.path.normcase(os.path.abspath(x)) for x in (path, folder))
    return os.path.dirname(p) == f


def _key_users(key_path: str, ddir: str) -> list[str]:
    """Other Gorilla Warden data folders (the default ones) whose settings use this master key: then purge keeps
    it. Folders made before each got a key of its own (app.ensure_config) all named the shared master.key."""
    from .app import data_dir
    same = lambda x, y: os.path.normcase(os.path.abspath(x)) == os.path.normcase(os.path.abspath(y))
    users = []
    for other in dict.fromkeys((data_dir(), default_data_dir())):
        if same(other, ddir):
            continue
        try:
            k = _key_path(other)
        except (OSError, ValueError):
            continue
        if k and same(k, key_path):
            users.append(other)
    return users
