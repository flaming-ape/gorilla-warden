# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Build the macOS installer (.pkg) from the standalone app (macOS only: pkgbuild).

    python packaging/build_bundle.py        # dist/bundle/gorilla-warden/
    python packaging/make_macos_pkg.py      -> dist/gorilla-warden-<ver>-macos-<arch>.pkg

Installs the app to /Library/GorillaWarden/app (root's: a folder an agent running as the user can't change) with
the command /usr/local/bin/gorilla-warden as a link to it (made by the postinstall where nothing else is). The postinstall runs the system install (initech, Nov 17:
the .pkg's default): `service install --system --from-user <signed-in user>` makes the hidden _gorillawarden
account and its LaunchDaemon, and moves the signed-in user's own install (an older .pkg's, per user) into it; then
a dialog on that user's screen, shown by root right after the Installer's administrator password, asks for the
dashboard password (admin password-dialog; initech, Nov 18: no setup link exists for an agent to read), and the
dashboard opens. Installing again upgrades in place. The older per-user .pkg's
app folder (/usr/local/lib/gorilla-warden) is removed once the move worked. To remove:
sudo /Library/GorillaWarden/app/uninstall.sh (settings are kept; --purge deletes them).

Ready for signing: set GW_MAC_INSTALLER_ID to a "Developer ID Installer: ..." identity in the keychain; unset =
unsigned (Gatekeeper then asks the user to allow it in System Settings). Notarization needs the initech's Apple account.
"""
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
from make_zip import VERSION  # noqa: E402

IDENT = "com.flamingape.gorilla-warden"
LABEL = "com.flamingape.gorilla-warden"      # the LaunchAgent's (gw/service.py MAC_LABEL)
APP = "/Library/GorillaWarden/app"          # root:wheel all the way down (/usr/local/lib is the user's with Homebrew)
BIN = "/usr/local/bin/gorilla-warden"
OLD_APP = "/usr/local/lib/gorilla-warden"   # the per-user .pkg's (0.6.x)
SYS_DATA = "/Library/Application Support/GorillaWarden System/data"     # gw/service.py MAC_SYS_DATA
DAEMON = f"/Library/LaunchDaemons/{LABEL}.plist"                         # gw/service.py MAC_SYS_PLIST
TRAY = f"/Library/LaunchAgents/{LABEL}.tray.plist"                        # gw/service.py MAC_SYS_TRAY
UPDATING = "/Library/Application Support/GorillaWarden Update/updating"  # gw/sysupdate.py MAC_STATE/MAC_UPDATING
BUDGET = 540   # seconds: the postinstall's windows are all gone by then (the Installer stops it at about 600)
FILES = ".payload-files"   # in APP: every path under _internal this package brings (the postinstall removes the rest)
AFTER = 120    # seconds the alert after the password windows may stay

POSTINSTALL = f"""#!/bin/sh
# Runs as root after the files are copied: the system service (its own hidden account), moving the signed-in user's
# own install into it. The setup link is never printed here: the Installer's log is readable by every administrator.
U=$(stat -f%Su /dev/console)
case "$U" in ""|root|_mbsetupuser|loginwindow) U= ;; esac
# the Installer stops this script after about 10 minutes and then says "The install failed" (release run 44587830030,
# Nov 19: the password window waited 10 minutes on GitHub's Mac, where nobody answers): every window here is gone
# within 9 minutes of the start. left: seconds of that still to use
START=$(date +%s)
left() {{ echo $(( {BUDGET} - $(date +%s) + START )); }}
# tell MESSAGE [MOST]: an alert on the user's screen for at most MOST seconds (300), never past the 9 minutes
tell() {{
  echo "Gorilla Warden: $1"
  W=$(left); [ "$W" -gt "${{2:-300}}" ] && W=${{2:-300}}
  [ -n "$U" ] && [ "$W" -ge 10 ] && launchctl asuser "$(id -u "$U")" sudo -u "$U" osascript -e 'on run argv' \\
    -e 'display alert "Gorilla Warden" message (item 1 of argv) giving up after ((item 2 of argv) as integer)' \\
    -e 'end run' "$1" "$W"
  return 0
}}
# the everyday command: made here, not in the payload, and only where nothing else is (/usr/local/bin is the user's
# on a Homebrew Mac: whatever is there must not make the Installer, and so every update, fail)
if [ ! -e "{BIN}" ] && [ ! -L "{BIN}" ] || {{ [ -L "{BIN}" ] && case "$(readlink "{BIN}")" in
    "{APP}/gorilla-warden"|"{OLD_APP}/gorilla-warden") true ;; *) false ;; esac; }}; then
  mkdir -p "$(dirname "{BIN}")" && ln -sfn "{APP}/gorilla-warden" "{BIN}"
fi
# what an earlier version left in the program's folder: the Installer copies the new files over the old ones and
# removes nothing (Mac mini, Dec 1: 0.6.4's _internal/libpython3.14.dylib stayed after 0.7.0, which ships
# Python.framework instead). Everything in _internal this package didn't bring goes, before the service restarts on
# it; no list (a package older than this step) = nothing removed. The list is made before the release is signed, and
# signing a bundle adds its _CodeSignature folder (Python.framework/Versions/<v>/_CodeSignature/CodeResources, Mac mini
# Dec 2): one is kept when the bundle folder it belongs to is listed
gw_listed() {{
  case "$1" in */_CodeSignature|*/_CodeSignature/*) set -- "${{1%%/_CodeSignature*}}" ;; esac
  grep -qxF -- "$1" "{APP}/{FILES}"
}}
# the list is used only whole: its last line "#end <N>" with N paths above it. Empty, cut short or otherwise damaged =
# the same as no list (the fixer's audit F-003, Dec 8: an empty list removed every file of the new version in _internal)
gw_list_ok() {{
  [ -f "{APP}/{FILES}" ] && [ ! -L "{APP}/{FILES}" ] || return 1
  N=$(tail -n 1 "{APP}/{FILES}")
  case "$N" in "#end "*[!0-9]*|"#end ") return 1 ;; "#end "*) N=${{N#"#end "}} ;; *) return 1 ;; esac
  [ "$N" -gt 0 ] && [ "$(grep -c -v '^#end ' "{APP}/{FILES}")" -eq "$N" ]
}}
if [ -d "{APP}/_internal" ] && [ ! -L "{APP}/_internal" ]; then
  if gw_list_ok; then
    (cd "{APP}" && find _internal -depth ! -type d -print) | while IFS= read -r F; do
      gw_listed "$F" || {{ rm -f "{APP}/$F" && echo "Gorilla Warden: removed $F (left by an earlier version)"; }}
    done
    (cd "{APP}" && find _internal -depth -type d -print) | while IFS= read -r F; do
      gw_listed "$F" || rmdir "{APP}/$F" 2>/dev/null
    done
  else
    echo "Gorilla Warden: files an earlier version may have left were kept (this version's list of its own files is missing or damaged)"
  fi
fi
RC=0
if [ -n "$U" ]; then
  MSG=$("{APP}/gorilla-warden" service install --system --from-user "$U" --no-check 2>&1) || RC=$?
else
  MSG=$("{APP}/gorilla-warden" service install --system --no-check 2>&1) || RC=$?
fi
echo "$MSG"
if [ "$RC" != 0 ]; then
  # nothing was moved (the move puts everything back): the user's own install, if any, still runs
  tell "Gorilla Warden was copied to your Mac, but it couldn't be set up to run in the background. Your earlier settings were not deleted.
1. Open the installer package again and install once more.
2. If this message comes back, email support@flamingape.ai with a screenshot of it.

Advanced: $MSG"
  exit 0
fi
# the older per-user .pkg's app: its service was moved and stopped above. Only root's own folder of ours, never a link
if [ -f "{OLD_APP}/uninstall.sh" ] && [ ! -L "{OLD_APP}" ] && [ "$(stat -f%u "{OLD_APP}")" = 0 ]; then
  rm -rf "{OLD_APP}"
fi
if ! CHECK=$("{APP}/gorilla-warden" service check --data-dir "{SYS_DATA}" --wait 30 2>&1); then
  tell "$CHECK"
  exit 0
fi
# the menu-bar item now, in every signed-in user's session: its LaunchAgent otherwise starts only at the next login
# (the initech's MacBook, Nov 18: the messages pointed to an ape icon that wasn't there). Already running (an update):
# restarted on the new program. Every signed-in user, not only the one at the screen (Mac mini, Nov 23: Update now
# approved, then the screen showed the login window, so the icon kept running the old program; other accounts on
# a shared Mac have their own icon). Already loaded: taken out and loaded again, not just restarted. launchd keeps
# the program's signature rule from the load, and a launch that fails it leaves the icon stuck until the next load
# (Mac mini, Nov 27: with kickstart -k, 4 of 8 installs that changed the signature left it stuck, "exit 78" every
# 10 s, and a stuck one stayed stuck, 2 of 2; with bootout + bootstrap, 6 of 6 running, 2 of them stuck before)
for N in $( {{ who | awk '$2 == "console" {{ print $1 }}'; echo "$U"; }} | sort -u); do
  case "$N" in ""|root|_mbsetupuser|loginwindow) continue ;; esac
  NU=$(id -u "$N" 2>/dev/null) || continue
  J="gui/$NU/{LABEL}.tray"
  if launchctl print "$J" >/dev/null 2>&1; then
    launchctl bootout "$J" >/dev/null 2>&1
    I=0   # bootout returns before the job is gone; bootstrapping too soon fails (at most 10 s)
    while [ "$I" -lt 50 ] && launchctl print "$J" >/dev/null 2>&1; do sleep 0.2; I=$((I + 1)); done
  fi
  launchctl bootstrap "gui/$NU" "{TRAY}" >/dev/null 2>&1 || launchctl kickstart -k "$J" >/dev/null 2>&1 || true
done
[ -n "$U" ] || {{ echo "Gorilla Warden: nobody is signed in; to choose the dashboard password run: sudo {APP}/gorilla-warden admin reset-password --type-password"; exit 0; }}
# a fresh install: the dashboard password in root's dialog on the user's screen, right after the Installer's
# administrator password (initech, Nov 18, answer 3a: no setup link exists for an agent to read). 4: the password is
# already set (an upgrade): the plain dashboard page, unless Update now runs this (root's fresh mark: the user
# clicked it in the dashboard, which is already open)
QUIET=
if [ -f "{UPDATING}" ] && [ ! -L "{UPDATING}" ] && [ "$(stat -f%u "{UPDATING}")" = 0 ] && \
    [ -n "$(find "{UPDATING}" -mmin -20 2>/dev/null)" ]; then
  QUIET=1
fi
RC=0
# the windows get what's left, keeping {AFTER} s for the alert after them (a window needs 30 s: none opens with less)
"{APP}/gorilla-warden" admin password-dialog --for "$U" --only-if-unset --data-dir "{SYS_DATA}" \\
  --within $(( $(left) - {AFTER} )) >/dev/null || RC=$?
if [ "$RC" = 4 ]; then
  [ -n "$QUIET" ] || launchctl asuser "$(id -u "$U")" sudo -u "$U" open "http://127.0.0.1:8780/"
elif [ "$RC" = 0 ]; then
  launchctl asuser "$(id -u "$U")" sudo -u "$U" open "http://127.0.0.1:8780/"
elif [ "$RC" = 3 ]; then
  tell "$(printf 'No dashboard password was chosen yet. To choose it:\n1. Click the ape icon in the menu bar.\n2. Choose Set dashboard password.\n3. Enter your Mac'"'"'s password when asked, then choose your dashboard password.')" {AFTER}
else
  tell "$(printf 'The window for choosing your dashboard password didn'"'"'t open. To try again:\n1. Click the ape icon in the menu bar.\n2. Choose Set dashboard password.\n\nAdvanced, in Terminal: sudo {APP}/gorilla-warden admin reset-password --type-password')" {AFTER}
fi
exit 0
"""

UNINSTALL = f"""#!/bin/sh
# Removes Gorilla Warden installed from the .pkg: the system service (and every user's menu-bar item entry), the app
# and the command. Settings and usage history ({SYS_DATA}) are kept, unless --purge is given: then they and the
# service's hidden account are deleted too (after you type DELETE).
#   sudo {APP}/uninstall.sh [--purge [--confirmed]]
# --confirmed: DELETE was already typed in the menu-bar item's "Uninstall Gorilla Warden..." window (its administrator
# dialog runs this; 1.1, initech, Nov 29)
[ "$(id -u)" = 0 ] || {{ echo "Removing Gorilla Warden needs your Mac's administrator password. Type this line and press Enter, then enter your password: sudo {APP}/uninstall.sh"; exit 1; }}
PURGE=
CONFIRMED=
[ "$1" = --purge ] && PURGE=--purge && [ "$2" = --confirmed ] && CONFIRMED=--confirmed
if [ -x "{APP}/gorilla-warden" ]; then
  RC=0
  "{APP}/gorilla-warden" service uninstall --system $PURGE $CONFIRMED || RC=$?
  # 2: the --purge confirmation was declined; the service still runs from {APP}, so leave everything in place
  [ "$RC" = 2 ] && {{ echo "Nothing was removed."; exit 1; }}
  [ "$RC" = 0 ] || {{ echo "Removing the background service didn't finish (see above); nothing else was removed."; exit 1; }}
else
  # a run cut off half-way (or the program deleted by hand): stop and remove the service without it
  launchctl bootout "system/{LABEL}" >/dev/null 2>&1 || true
  # the signed-in user's menu-bar item too: removing its file doesn't unload it
  CU=$(stat -f%u /dev/console 2>/dev/null)
  [ -n "$CU" ] && [ "$CU" != 0 ] && launchctl bootout "gui/$CU/{LABEL}.tray" >/dev/null 2>&1
  rm -f "{DAEMON}" "{TRAY}"
fi
# the command only if it's ours (a link to this app): /usr/local/bin may be the user's (Homebrew)
[ -L "{BIN}" ] && [ "$(readlink "{BIN}")" = "{APP}/gorilla-warden" ] && rm -f "{BIN}"
rm -rf "{APP}"
rmdir "$(dirname "{APP}")" 2>/dev/null || true
pkgutil --forget {IDENT} >/dev/null 2>&1 || true
echo "Gorilla Warden is removed."
# the app (and this script) is gone now: deleting the kept settings later means installing again first
[ -n "$PURGE" ] || {{ echo "Your settings, saved keys and usage history were kept, so if you install it again everything is still there."
  echo "Advanced: kept in {SYS_DATA}. To delete them too, install Gorilla Warden again, then run: sudo {APP}/uninstall.sh --purge"; }}
"""


def _script(path: str, text: str):
    with open(path, "w", newline="\n") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_payload_files(app: str):
    """APP/FILES: every file, link and folder under app/_internal, relative to app, one per line (what the postinstall
    keeps)."""
    rows = []
    for d, dirs, files in os.walk(os.path.join(app, "_internal")):
        for n in dirs + files:
            rows.append(os.path.relpath(os.path.join(d, n), app).replace(os.sep, "/"))
    rows.append("_internal")
    if any("\n" in r for r in rows):
        sys.exit("a file name under _internal holds a line break: the postinstall's list can't name it")
    with open(os.path.join(app, FILES), "w", newline="\n") as f:
        f.write(payload_list_text(rows))


def payload_list_text(rows) -> str:
    """The list as the postinstall reads it: one path a line, then "#end <N>" (it's used only whole)."""
    return "".join(r + "\n" for r in sorted(rows)) + f"#end {len(rows)}\n"


def main():
    if sys.platform != "darwin":
        sys.exit("the .pkg is built on macOS (pkgbuild); CI does it on its macOS runner")
    bundle = os.path.join(ROOT, "dist", "bundle", "gorilla-warden")
    if not os.path.exists(os.path.join(bundle, "gorilla-warden")):
        sys.exit("build the app first: python packaging/build_bundle.py")
    arch = platform.machine().lower().replace("aarch64", "arm64")
    out = os.path.join(ROOT, "dist", f"gorilla-warden-{VERSION}-macos-{arch}.pkg")
    with tempfile.TemporaryDirectory() as d:
        stage, scripts = os.path.join(d, "root"), os.path.join(d, "scripts")
        shutil.copytree(bundle, stage + APP, symlinks=True)
        _script(stage + APP + "/uninstall.sh", UNINSTALL)
        write_payload_files(stage + APP)
        os.makedirs(scripts)
        _script(os.path.join(scripts, "postinstall"), POSTINSTALL)
        # pkgbuild treats the bundled Python.framework as a relocatable component: Installer would then put it
        # wherever another copy with the same bundle id lives. Pin every component to where it belongs.
        plist = os.path.join(d, "components.plist")
        subprocess.run(["pkgbuild", "--analyze", "--root", stage, plist], check=True)
        with open(plist, "rb") as f:
            comps = plistlib.load(f)
        for c in comps:
            c["BundleIsRelocatable"] = False
        with open(plist, "wb") as f:
            plistlib.dump(comps, f)
        args = ["pkgbuild", "--root", stage, "--component-plist", plist, "--identifier", IDENT,
                "--version", VERSION, "--install-location", "/", "--scripts", scripts]
        if os.environ.get("GW_MAC_INSTALLER_ID"):
            args += ["--sign", os.environ["GW_MAC_INSTALLER_ID"]]
        subprocess.run(args + [out], check=True)
    print("built", os.path.relpath(out, ROOT), f"({os.path.getsize(out) // 1024} KB)")


if __name__ == "__main__":
    main()
