# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Linux .deb from the standalone app (run packaging/build_bundle.py first, on Linux):

    python packaging/make_deb.py      -> dist/gorilla-warden_<ver>_<arch>.deb
    python packaging/make_deb.py --version 0.5.0+upgradetest --out build    # CI's real-upgrade test only

Installs the app to /opt/gorilla-warden with /usr/bin/gorilla-warden. The background service stays per user
(`gorilla-warden service install`, a systemd user service, like the zip), because each user has their own
agents, data and key. The package scripts only act on those services when they run this package's app:
an upgrade restarts the running ones on the new version, a removal disconnects their
users' programs (as `service uninstall` does) and stops them. apt never deletes data or
keys; `gorilla-warden service uninstall --purge` does, per user, before removing the package.
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
from make_zip import VERSION  # noqa: E402
sys.path.insert(0, ROOT)
from gw import service  # noqa: E402

APP = "/opt/gorilla-warden"

# each user whose systemd user service runs this package's app (not a zip install elsewhere); when that
# user's systemd isn't running, manager_down is called with the unit file
FOR_EACH_USER = f"""for_each_user() {{
    getent passwd | while IFS=: read -r user _ _ _ _ home _; do
        unit="$home/.config/systemd/user/gorilla-warden.service"
        [ -f "$unit" ] && grep -q '^ExecStart="\\?{APP}/' "$unit" || continue
        systemctl --user -M "$user@" "$@" gorilla-warden.service >/dev/null 2>&1 || manager_down "$unit" || true
    done
}}
"""

# the system service (its own account, `gorilla-warden service install --system`: gw/service.py), when it runs
# this package's app
SYSTEM = f"""SYS_UNIT={service.SYS_UNIT}
SYS_TRAY={service.SYS_TRAY}
SYS_COMMAND={service.SYS_COMMAND}
# (installed with the package's /usr/bin link as the program, or the app itself)
system_runs_app() {{
    [ -f "$SYS_UNIT" ] && {{ grep -q '^ExecStart="\\?{APP}/' "$SYS_UNIT" ||
                            grep -q '^ExecStart="\\?/usr/bin/gorilla-warden[" ]' "$SYS_UNIT"; }}
}}
"""

POSTINST = f"""#!/bin/sh
set -e
{FOR_EACH_USER}
{SYSTEM}
manager_down() {{ :; }}    # it starts on the new version at that user's next login
if [ "$1" = configure ]; then
    if [ -n "$2" ]; then
        for_each_user try-restart    # upgrade: running services continue on the new version
        if system_runs_app; then systemctl try-restart gorilla-warden.service >/dev/null 2>&1 || true; fi
    else
        # plain steps (the initech's standing order, Nov 18); the system-account choice on the Advanced line
        echo "Gorilla Warden is installed, but not running yet. To finish:"
        echo "1. In a terminal, as yourself, type this line (without sudo) and press Enter. It sets"
        echo "   Gorilla Warden to run in the background and start with the computer:"
        echo "     gorilla-warden service install"
        echo "2. Then type this and press Enter. Your browser opens the page where you choose your"
        echo "   dashboard password:"
        echo "     gorilla-warden setup-link --open"
        echo ""
        echo "Advanced: to run it as its own system account instead (your agents then can't read its data or"
        echo "stop it), use  sudo gorilla-warden service install --system  in step 1; it prints the setup link"
        echo "(a new one: sudo gorilla-warden setup-link). The dashboard is at http://127.0.0.1:8780"
    fi
fi
"""

PRERM = f"""#!/bin/sh
set -e
{FOR_EACH_USER}
{SYSTEM}
# not signed in, so systemctl can't reach that user's systemd: remove the unit and its start-at-login link by
# hand, or it would restart the deleted app every 3 s from the next login on
manager_down() {{
    wants="${{1%/*}}/default.target.wants/gorilla-warden.service"
    [ ! -L "$wants" ] || rm -f -- "$wants" || true
    rm -f -- "$1" || true
}}
# the programs each of those users connected (Claude Code, Codex, ...) go straight to their providers again:
# left pointed at the removed app's port, they stopped working. As that user, with only their HOME, so the
# files keep their owner; plain file work, so it also works when they aren't signed in. With the system service,
# also every user whose tray connected programs (their list in their own folder)
disconnect_agents() {{
    system=no
    if system_runs_app; then system=yes; fi
    getent passwd | while IFS=: read -r user _ _ _ _ home _; do
        unit="$home/.config/systemd/user/gorilla-warden.service"
        if [ -f "$unit" ] && grep -q '^ExecStart="\\?{APP}/' "$unit"; then :
        elif [ "$system" = yes ] && [ -f "$home/.local/share/gorilla-warden/connected.json" ]; then :
        else continue
        fi
        runuser -u "$user" -- env -i HOME="$home" USER="$user" LOGNAME="$user" PATH=/usr/bin:/bin \\
            {APP}/gorilla-warden connect disconnect --all </dev/null || true
    done
}}
# the tray icon's start-at-login entry (gw/service.py tray_autostart), when it starts this package's app
remove_tray_autostart() {{
    getent passwd | while IFS=: read -r user _ _ _ _ home _; do
        entry="$home/.config/autostart/gorilla-warden-tray.desktop"
        # as root in a user's home: never through a link the user could point elsewhere
        [ ! -L "$home/.config" ] && [ ! -L "$home/.config/autostart" ] && [ ! -L "$entry" ] || continue
        [ -f "$entry" ] && grep -q '^Exec="\\?{APP}/' "$entry" || continue
        rm -f -- "$entry" || true
    done
}}
# the system service: stopped and its unit, tray entry and command removed, or it would restart the deleted app
# every 3 s. Its data and account stay (as `sudo gorilla-warden service uninstall --system`)
remove_system_service() {{
    system_runs_app || return 0
    systemctl disable --now gorilla-warden.service >/dev/null 2>&1 || true
    rm -f -- "$SYS_UNIT" || true
    if [ -f "$SYS_TRAY" ] && grep -q '^Exec="\\?\\({APP}/\\|/usr/bin/gorilla-warden[" ]\\)' "$SYS_TRAY"; then
        rm -f -- "$SYS_TRAY" || true
    fi
    case "$(readlink -- "$SYS_COMMAND" 2>/dev/null)" in {APP}/*|/usr/bin/gorilla-warden) rm -f -- "$SYS_COMMAND" || true ;; esac
    systemctl daemon-reload >/dev/null 2>&1 || true
}}
if [ "$1" = remove ]; then
    disconnect_agents
    remove_tray_autostart
    for_each_user disable --now   # its data and key stay; 'gorilla-warden service uninstall --purge' removes them
    remove_system_service
fi
"""


def deb_arch() -> str:
    return subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True,
                          check=True).stdout.strip()


def needed_glibc(bundle: str) -> str:
    """The lowest libc6 the bundle runs on: the highest GLIBC_x.y its ELF files require (packaging/glibc_floor.py),
    the same number release.yml checks with --max. Falls back to the build machine's own glibc (always enough,
    but too high when building on a newer system) when objdump can't tell."""
    import glibc_floor
    try:
        top, per = glibc_floor.floor(bundle)
    except (OSError, SystemExit) as e:         # no objdump, or a file it can't read
        per, why = {}, str(e) or type(e).__name__
    else:
        why = "no ELF file with glibc version references"
    if per:
        return glibc_floor.fmt(top)
    build = os.confstr("CS_GNU_LIBC_VERSION").split()[-1]
    print(f"note: glibc floor unknown ({why[:120]}); the package asks for this machine's glibc {build}")
    return build


def control(arch: str, size_kb: int, version: str = VERSION, glibc: str = "") -> str:
    glibc = glibc or os.confstr("CS_GNU_LIBC_VERSION").split()[-1]
    return f"""Package: gorilla-warden
Version: {version}
Architecture: {arch}
Maintainer: Flaming Ape LLC <noreply@flamingape.invalid>
Depends: libc6 (>= {glibc})
Section: net
Priority: optional
Installed-Size: {size_kb}
Description: spend and usage control for your AI agents
 A local proxy between your AI agents and their providers (Anthropic and
 OpenAI-compatible APIs). It shows live usage per agent, trims bloat without
 changing what the model sees, warns or blocks when an agent passes its
 limits, and stops runaway loops. Standalone: no Python needed.
"""


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Linux .deb from the standalone app")
    ap.add_argument("--version", default=VERSION, help="package version (default: the app's)")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"), help="output folder")
    a = ap.parse_args()
    bundle = os.path.join(ROOT, "dist", "bundle", "gorilla-warden")
    if not os.path.exists(os.path.join(bundle, "gorilla-warden")):
        sys.exit("No Linux bundle: run packaging/build_bundle.py first.")
    arch = deb_arch()
    stage = os.path.join(ROOT, "build", "deb")
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(bundle, stage + APP, symlinks=True)
    os.makedirs(os.path.join(stage, "usr", "bin"))
    os.symlink(APP + "/gorilla-warden", os.path.join(stage, "usr", "bin", "gorilla-warden"))
    for name in ("LICENSE", "NOTICE", "EULA.txt"):
        if os.path.exists(os.path.join(ROOT, name)):
            shutil.copy(os.path.join(ROOT, name), stage + APP)
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(stage) for f in fs
               if not os.path.islink(os.path.join(d, f))) // 1024
    os.makedirs(os.path.join(stage, "DEBIAN"))
    for name, text in (("control", control(arch, size, a.version, needed_glibc(bundle))), ("postinst", POSTINST), ("prerm", PRERM)):
        p = os.path.join(stage, "DEBIAN", name)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.chmod(p, 0o755 if name != "control" else 0o644)
    for d, dirs, fs in os.walk(stage):      # dpkg wants 0755 dirs; files keep their mode, minus group/other write
        for x in dirs:
            os.chmod(os.path.join(d, x), 0o755)
        for x in fs:
            p = os.path.join(d, x)
            if not os.path.islink(p):
                os.chmod(p, os.stat(p).st_mode & 0o755)
    os.makedirs(a.out, exist_ok=True)
    out = os.path.join(os.path.abspath(a.out), f"gorilla-warden_{a.version}_{arch}.deb")
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "--build", stage, out], check=True,
                   stdout=subprocess.DEVNULL)
    print("built", os.path.relpath(out, ROOT), f"({os.path.getsize(out) // 1024} KB)")


if __name__ == "__main__":
    main()
