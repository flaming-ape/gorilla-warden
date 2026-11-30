#!/bin/sh
# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
#
# Gorilla Warden one-line install for Linux: no root, no Python needed (the standalone app).
#
#   curl -fsSL https://github.com/flaming-ape/gorilla-warden/releases/latest/download/install-linux.sh | sh
#
# Options (after `sh -s --` when piped, e.g. `... | sh -s -- --uninstall`):
#   --version X     install release X instead of the latest (also: GW_VERSION=X)
#   --no-service    copy the app only; don't install or switch the background service
#   --uninstall     stop and remove the service and the app; programs connected to Gorilla Warden are put back
#   --purge         with --uninstall: also delete settings, usage history and keys (asks you to type DELETE)
#   --system        with sudo: Gorilla Warden runs as its own system account, so agents running as you can't read
#                   its data or stop it (docs/system-account-design.md). The app goes to /opt/gorilla-warden, the
#                   command to /usr/local/bin; an existing per-user install of the user running sudo moves over
#                   (keys, limits, agents, history kept). With --uninstall: removes that system install.
#
# What it does:
#   1. downloads SHA256SUMS and SHA256SUMS.sig from the release (HTTPS only) and refuses them unless the signature
#      is Flaming Ape's release key's (built in below; checked with OpenSSL 3);
#   2. downloads gorilla-warden-<version>-linux-<arch>.tar.gz and refuses it unless its SHA-256 matches the list;
#   3. unpacks it to ~/.local/lib/gorilla-warden/versions/<version>/, checks the app starts on this system, then
#      points ~/.local/lib/gorilla-warden/current at it (the version before stays, for going back) and links
#      ~/.local/bin/gorilla-warden to it;
#   4. `gorilla-warden service install`: a systemd user service that starts at boot and restarts if it fails.
# Running it again updates to the latest release. Settings and usage history (~/.local/share/gorilla-warden)
# are never touched by an install or update. Nothing is sent anywhere except the downloads themselves.
#
# Test-only settings: GW_INSTALL_BASE (where the release files are), GW_INSTALL_ALLOW_HTTP=1 (a plain-http
# base that isn't this computer), GW_INSTALL_LIB / GW_INSTALL_BIN (install folders), GW_INSTALL_TEST_KEY="<id> <key>"
# (one more signing key, never gw-1 or gw-2; only with a base on this computer or GW_INSTALL_ALLOW_HTTP=1),
# GW_INSTALL_SYSTEM_TEST=1 (--system without root; only with GW_INSTALL_LIB and GW_INSTALL_BIN set).
set -eu

REPO_RELEASES="https://github.com/flaming-ape/gorilla-warden/releases"

say() { printf '%s\n' "$*"; }
# what stopped: "wasn't installed" while installing, "wasn't removed" while uninstalling (the initech's plain words, Nov 18)
FAIL_WHAT="Gorilla Warden install"
fail() { printf '%s: %s\n' "$FAIL_WHAT" "$*" >&2; exit 1; }

usage() {
    cat <<'END'
Gorilla Warden one-line install for Linux (no root needed). Options, after `sh -s --` when piped:
  --version X     install release X instead of the latest
  --no-service    copy the app only; don't install or switch the background service
  --uninstall     stop and remove the service and the app; connected programs are put back
  --purge         with --uninstall: also delete settings, usage history and keys (asks you to type DELETE)
  --system        with sudo: run as its own system account (agents can't read its data or stop it); the app
                  goes to /opt/gorilla-warden. With --uninstall: remove that system install
END
}

fetch() {   # fetch URL FILE
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --proto '=https,http' --proto-redir '=https' --retry 2 -o "$2" "$1" || return 1
    else
        wget -q -O "$2" "$1" || return 1
    fi
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

# The release signing keys: Ed25519 public halves as base64 SubjectPublicKeyInfo. The private halves never touch
# GitHub or a build machine; each release's SHA256SUMS is signed offline (gw-release-sign.py), giving SHA256SUMS.sig =
# "<key id> <base64 signature>" over the file's exact bytes. gw-2 is the spare, for when gw-1 has to be retired.
release_key() {    # release_key ID -> the key, or nothing
    case "$1" in
        gw-1) echo "MCowBQYDK2VwAyEAwcwlxnQ6yAdGVf6RsIZc9NBf6mOIUN2DZRkmn8GvJ/w=" ;;
        gw-2) echo "MCowBQYDK2VwAyEAIsMhpoTXqC1aHJZGX4jqfsRnKuRyBb9JMvDnt3nSjAA=" ;;
        *)
            if [ -n "${GW_INSTALL_TEST_KEY:-}" ] && [ "${GW_INSTALL_TEST_KEY%% *}" = "$1" ] && test_base; then
                echo "${GW_INSTALL_TEST_KEY#* }"
            fi ;;
    esac
}

test_base() {      # is the release on this computer, or on a test machine allowed by GW_INSTALL_ALLOW_HTTP=1?
    [ "${GW_INSTALL_ALLOW_HTTP:-}" = 1 ] && return 0
    case "$BASE" in
        http://127.0.0.1:*|http://127.0.0.1/*|http://localhost:*|http://localhost/*) return 0 ;;
    esac
    return 1
}

has_openssl3() {
    command -v openssl >/dev/null 2>&1 || return 1
    case "$(openssl version 2>/dev/null)" in
        "OpenSSL "[3-9].*|"OpenSSL "[1-9][0-9].*) return 0 ;;
    esac
    return 1
}

verify_sums() {    # verify_sums DIR: DIR/SHA256SUMS.sig must be a release key's signature over DIR/SHA256SUMS
    sig=$(tr -d '\r\n' < "$1/SHA256SUMS.sig")
    kid=${sig%% *}
    b64=${sig#* }
    case "$kid" in
        ''|*[!A-Za-z0-9.-]*) fail "the release's signature file is malformed. Nothing was installed." ;;
    esac
    case "$b64" in
        ''|*[!A-Za-z0-9+/=]*) fail "the release's signature file is malformed. Nothing was installed." ;;
    esac
    pub=$(release_key "$kid")
    [ -n "$pub" ] || fail "the release is signed with a key this installer doesn't know ($kid). Nothing was installed."
    printf '%s\n%s\n%s\n' "-----BEGIN PUBLIC KEY-----" "$pub" "-----END PUBLIC KEY-----" > "$1/release-key.pem"
    printf '%s' "$b64" | openssl base64 -d -A > "$1/SHA256SUMS.sig.bin" 2>/dev/null || \
        fail "the release's signature file is malformed. Nothing was installed."
    [ "$(wc -c < "$1/SHA256SUMS.sig.bin" | tr -d ' ')" = 64 ] || \
        fail "the release's signature file is malformed. Nothing was installed."
    openssl pkeyutl -verify -pubin -inkey "$1/release-key.pem" -rawin -in "$1/SHA256SUMS" \
        -sigfile "$1/SHA256SUMS.sig.bin" >/dev/null 2>&1 || \
        fail "the release's list of files isn't signed by Flaming Ape's release key ($kid): it was changed, or isn't \
an official release. Nothing was installed."
}

check_base() {     # https only, except this computer (or GW_INSTALL_ALLOW_HTTP=1 for test machines)
    case "$1" in
        *@*) fail "the download address can't contain a user name or @ ($1)" ;;
        https://*) ;;
        http://127.0.0.1:*|http://127.0.0.1/*|http://localhost:*|http://localhost/*) ;;
        http://*) [ "${GW_INSTALL_ALLOW_HTTP:-}" = 1 ] || fail "the download address must start with https:// ($1)" ;;
        *) fail "the download address must start with https:// ($1)" ;;
    esac
}

our_link() {       # is $1 a link this installer made (into $LIB)?
    [ -L "$1" ] && case "$(readlink "$1")" in "$LIB"/*) return 0 ;; esac
    return 1
}

unit_version() {   # the version folder the background service runs from, if it runs one of ours
    line=$(grep '^ExecStart=' "$UNIT" 2>/dev/null | head -n 1 || true)
    rest=${line#*"$LIB/versions/"}
    if [ -n "$line" ] && [ "$rest" != "$line" ]; then
        printf '%s\n' "${rest%%/*}"
    fi
}

uninstall() {
    FAIL_WHAT="Gorilla Warden wasn't removed"
    if [ ! -e "$LIB" ] && [ ! -L "$LIB" ]; then
        say "Gorilla Warden isn't installed in $LIB; nothing to remove."
        exit 0
    fi
    [ -d "$LIB/versions" ] || fail "$LIB doesn't look like this installer's folder (no versions/ in it); nothing removed."
    app=""      # an installed app that runs: current, else the going-back copy, else any kept version
    for c in "$LIB/current/gorilla-warden" "$LIB/previous/gorilla-warden" "$LIB"/versions/*/gorilla-warden; do
        if [ -x "$c" ] && "$c" --help </dev/null >/dev/null 2>&1; then
            app="$c"
            break
        fi
    done
    if [ -n "$app" ]; then
        if [ "$PURGE" = 1 ]; then
            # the confirmation is typed at the terminal: when piped, this script itself is on stdin
            ( : </dev/tty ) 2>/dev/null || fail "--purge needs a terminal to confirm. Run: $app service uninstall $SVC_ARGS--purge"
            set +e; "$app" service uninstall $SVC_ARGS--purge </dev/tty; rc=$?; set -e
        else
            set +e; "$app" service uninstall $SVC_ARGS</dev/null; rc=$?; set -e
        fi
        [ "$rc" = 2 ] && { say "Nothing removed."; exit 2; }
        [ "$rc" = 0 ] || fail "removing the service didn't finish (see above); the app is left in $LIB"
    else
        [ "$PURGE" = 0 ] || fail "the installed app can't run, so it can't delete its settings (--purge). Nothing \
removed; run --uninstall without --purge."
        if [ -n "$(unit_version)" ]; then
            systemctl $SYSTEMCTL_SCOPE disable --now gorilla-warden.service >/dev/null 2>&1 || true
            rm -f "$UNIT"
            systemctl $SYSTEMCTL_SCOPE daemon-reload >/dev/null 2>&1 || true
            say "The background service is stopped and removed."
        fi
        say "Important: programs you connected to Gorilla Warden (for example Claude Code) weren't put back, because \
the installed app can't run. They still send their requests to Gorilla Warden, so they won't reach their provider \
until their settings are put back. Copies of their original settings files are in \
~/.local/share/gorilla-warden/backups (one folder for each change, named by its date and time). Copy each file back \
to where it came from, or open the program's settings and remove the Gorilla Warden address."
    fi
    if our_link "$BIN/gorilla-warden"; then
        rm -f "$BIN/gorilla-warden"
    fi
    # only what this installer made: a folder chosen with GW_INSTALL_LIB may hold other files
    rm -rf "$LIB/versions" "$LIB/current" "$LIB/previous" "$LIB/.lock"
    rm -f "$LIB"/.current.*
    if rmdir "$LIB" 2>/dev/null; then
        say "Gorilla Warden is removed ($LIB)."
    else
        say "Gorilla Warden is removed. $LIB is kept: it holds files that aren't Gorilla Warden's."
    fi
}

install() {
    FAIL_WHAT="Gorilla Warden wasn't installed"
    [ "$(uname -s)" = Linux ] || fail "this installer is for Linux. On macOS use the .pkg; on Windows the installer (.exe)."
    case "$(uname -m)" in
        x86_64|amd64) ARCH=x86_64 ;;
        aarch64|arm64) ARCH=arm64 ;;
        *) fail "there's no Gorilla Warden build for this processor ($(uname -m))." ;;
    esac
    if [ "$SYSTEM" = 0 ] && [ "$(id -u)" = 0 ] && [ "${GW_INSTALL_AS_ROOT:-}" != 1 ]; then
        fail "run this as yourself, not as root or with sudo. It installs into your home folder and runs as \
your own background service, next to your agents. (A system-wide install, as its own account: add --system.)"
    fi
    if [ -x /opt/gorilla-warden/gorilla-warden ] && command -v dpkg-query >/dev/null 2>&1 &&
        dpkg-query -W -f='${Status}' gorilla-warden 2>/dev/null | grep -q 'install ok installed'; then
        fail "Gorilla Warden is already installed from the .deb package. Update it with apt, or remove it \
(sudo apt remove gorilla-warden) before using this installer."
    fi
    command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || fail "this computer is missing a standard \
tool the installer needs (curl or wget, for downloading). Install it with your system's software tool, then run the \
install line again."
    command -v tar >/dev/null 2>&1 || fail "this computer is missing a standard tool the installer needs (tar, for \
unpacking the download). Install it with your system's software tool, then run the install line again."
    command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 || fail "this computer is missing a \
standard tool the installer needs (sha256sum, for checking the download). Install it with your system's software \
tool, then run the install line again."
    has_openssl3 || fail "this computer is missing OpenSSL, the tool the installer uses to check that the download \
really comes from Flaming Ape.
1. Install it: sudo apt install openssl (Debian, Ubuntu) or sudo dnf install openssl (Fedora).
2. Run the install line again.
Advanced: needs OpenSSL 3 (the openssl command) to check the release's signature."

    if [ -n "${GW_INSTALL_BASE:-}" ]; then
        BASE="${GW_INSTALL_BASE%/}"
    elif [ -n "$VERSION" ]; then
        BASE="$REPO_RELEASES/download/v$VERSION"
    else
        BASE="$REPO_RELEASES/latest/download"
    fi
    check_base "$BASE"

    mkdir -p "$LIB/versions"
    # one install at a time; a lock left by a run that no longer exists is taken over
    if ! mkdir "$LIB/.lock" 2>/dev/null; then
        other=$(cat "$LIB/.lock/pid" 2>/dev/null || true)
        # taken before the computer restarted: stale, whoever has that pid now (gw/updater.py Lock does the same)
        lock_boot=$(cat "$LIB/.lock/boot" 2>/dev/null || true)
        [ -z "$lock_boot" ] || [ "$lock_boot" = "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" ] || other=""
        if [ -n "$other" ] && kill -0 "$other" 2>/dev/null; then
            fail "another Gorilla Warden install is running (process $other). Try again when it has finished."
        fi
        rm -rf "$LIB/.lock"
        mkdir "$LIB/.lock"
    fi
    echo $$ > "$LIB/.lock/pid"
    cat /proc/sys/kernel/random/boot_id > "$LIB/.lock/boot" 2>/dev/null || true
    TMP=$(mktemp -d "${TMPDIR:-/tmp}/gw-install.XXXXXX")
    stage=""
    trap 'rm -rf "$TMP" ${stage:+"$stage"} "$LIB/.lock"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    # staging folders of runs that were interrupted (the lock says no other run is going)
    for d in "$LIB/versions"/.new-* "$LIB/versions"/.old-*; do
        if [ -d "$d" ]; then rm -rf "$d"; fi
    done

    say "Downloading the list of release files from $BASE ..."
    fetch "$BASE/SHA256SUMS" "$TMP/SHA256SUMS" || fail "couldn't download $BASE/SHA256SUMS. Check the internet connection${VERSION:+ and that release $VERSION exists}."
    fetch "$BASE/SHA256SUMS.sig" "$TMP/SHA256SUMS.sig" || fail "couldn't download $BASE/SHA256SUMS.sig, the release's \
signature, so its files can't be checked. Nothing was installed."
    verify_sums "$TMP"

    # one line per file: "<64 hex>  gorilla-warden-<version>-linux-<arch>.tar.gz"
    pat="^[0-9a-f]\{64\}  gorilla-warden-[0-9][0-9A-Za-z.+~-]*-linux-$ARCH\.tar\.gz\$"
    line=$(grep "$pat" "$TMP/SHA256SUMS" | head -n 1 || true)
    [ -n "$line" ] || fail "this release has no Linux $ARCH build."
    want=${line%%  *}
    file=${line#*  }
    ver=${file#gorilla-warden-}
    ver=${ver%-linux-$ARCH.tar.gz}
    [ -z "$VERSION" ] || [ "$ver" = "$VERSION" ] || fail "the release files are for version $ver, not $VERSION."

    say "Downloading Gorilla Warden $ver ($file) ..."
    fetch "$BASE/$file" "$TMP/$file" || fail "couldn't download $BASE/$file."
    got=$(sha256_of "$TMP/$file")
    [ "$got" = "$want" ] || fail "the download doesn't match the official release (it was damaged or changed on the \
way). Run the install line again. If this keeps happening, email support@flamingape.ai.
Advanced: its SHA-256 doesn't match the release list (SHA256SUMS). Nothing was installed."

    stage="$LIB/versions/.new-$ver.$$"
    mkdir "$stage"
    tar -xzf "$TMP/$file" -C "$stage" --no-same-owner || fail "couldn't unpack $file."
    # the archive holds one folder, gorilla-warden/; nothing else is used (a stray path never leaves $stage)
    [ -f "$stage/gorilla-warden/gorilla-warden" ] && [ -x "$stage/gorilla-warden/gorilla-warden" ] ||
        fail "the download doesn't contain the app."
    if ! "$stage/gorilla-warden/gorilla-warden" --help </dev/null >"$TMP/run.log" 2>&1; then
        sed -n '1,5p' "$TMP/run.log" >&2
        fail "it can't run on this version of Linux (error above). It needs Ubuntu 22.04, Debian 12 or newer. \
Nothing was changed.
Advanced: needs glibc 2.35."
    fi

    prev="" keep=""
    [ -L "$LIB/current" ] && prev=$(basename "$(readlink "$LIB/current")")
    [ -L "$LIB/previous" ] && keep=$(basename "$(readlink "$LIB/previous")")
    [ -n "$prev" ] && [ "$prev" != "$ver" ] && keep="$prev"   # a repair of the same version keeps the old one
    dest="$LIB/versions/$ver"
    if [ -e "$dest" ]; then     # same version again (a repair): swap folders, the running copy keeps its files
        mv "$dest" "$LIB/versions/.old-$ver.$$"
    fi
    mv "$stage/gorilla-warden" "$dest"
    rm -rf "$stage" "$LIB/versions/.old-$ver.$$"
    stage=""
    ln -s "versions/$ver" "$LIB/.current.$$"
    mv -T "$LIB/.current.$$" "$LIB/current" 2>/dev/null || { rm -f "$LIB/current"; mv "$LIB/.current.$$" "$LIB/current"; }
    # keep this version and the one before it (for going back); older ones go. The version the background
    # service runs from is kept too until the service is switched (never, with --no-service)
    [ "$keep" != "$ver" ] && [ -d "$LIB/versions/$keep" ] || keep=""
    running=$(unit_version)
    for d in "$LIB/versions"/*; do
        [ -d "$d" ] || continue
        n=$(basename "$d")
        [ "$n" = "$ver" ] || [ "$n" = "$keep" ] || [ "$n" = "$running" ] || rm -rf "$d"
    done
    if [ -n "$keep" ]; then
        ln -sfn "versions/$keep" "$LIB/previous"
    else
        rm -f "$LIB/previous"
    fi

    mkdir -p "$BIN"
    link="$BIN/gorilla-warden"
    if { [ -e "$link" ] || [ -L "$link" ]; } && ! our_link "$link"; then
        say "Note: $link already exists and isn't from this installer, so it was left alone. The app is $LIB/current/gorilla-warden."
    else
        ln -sfn "$LIB/current/gorilla-warden" "$link"
    fi

    if [ -n "$prev" ] && [ "$prev" != "$ver" ]; then
        say "Updated Gorilla Warden $prev -> $ver."
    else
        say "Installed Gorilla Warden $ver in $LIB."
    fi
    if [ "$NO_SERVICE" = 1 ] && [ -n "$running" ] && [ "$running" != "$ver" ]; then
        say "The background service still runs $running. Switch it to $ver with: $LIB/current/gorilla-warden service install"
    elif [ "$NO_SERVICE" = 1 ]; then
        say "Start it with: $LIB/current/gorilla-warden"
    else
        say "Setting up the background service ..."
        FAIL_WHAT="Gorilla Warden was copied, but it isn't running"
        "$LIB/current/gorilla-warden" service install $SVC_ARGS</dev/null ||
            fail "it couldn't be set up to run in the background (the reason is above). Run the install line again; \
if this keeps happening, email support@flamingape.ai.
Advanced: $LIB/current/gorilla-warden service check"
        # the service runs $ver now: the version it ran before can go
        case "$running" in
            ""|.|..|"$ver"|"$keep") ;;
            *) rm -rf "$LIB/versions/$running" ;;
        esac
    fi
    if [ "$SYSTEM" = 1 ]; then
        say ""
        # the service install printed the one-time link; only an administrator can make another
        say "If the setup link above is gone, make a new one: type sudo gorilla-warden setup-link and press Enter \
(it asks for your computer password)."
        say "The dashboard is at http://127.0.0.1:8780"
        return 0
    fi
    cmd=gorilla-warden
    case ":$PATH:" in
        *":$BIN:"*) ;;
        *) cmd="$BIN/gorilla-warden"
           say "Note: this terminal window doesn't know the gorilla-warden command yet (it will after you next log \
in), so type it in full as shown. (Advanced: $BIN isn't on your PATH in this window.)" ;;
    esac
    say ""
    # before the dashboard password is set, the setup page needs a one-time link that only this user can make
    say "Next: choose your dashboard password (skip this if you already have one)."
    say "1. Type this line and press Enter:"
    say "     $cmd setup-link --open"
    say "2. Your browser opens the setup page. Choose a password there."
    say ""
    say "After that, the dashboard is always at http://127.0.0.1:8780"
}

main() {
    VERSION="${GW_VERSION:-}" NO_SERVICE=0 UNINSTALL=0 PURGE=0 SYSTEM=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --version) [ $# -ge 2 ] || fail "--version needs a version number"; VERSION="$2"; shift ;;
            --version=*) VERSION="${1#--version=}" ;;
            --no-service) NO_SERVICE=1 ;;
            --uninstall) UNINSTALL=1 ;;
            --purge) PURGE=1 ;;
            --system) SYSTEM=1 ;;
            -h|--help) usage; exit 0 ;;
            *) fail "unknown option $1 (see --help)" ;;
        esac
        shift
    done
    VERSION="${VERSION#v}"
    case "$VERSION" in
        *[!0-9A-Za-z.+~-]*) fail "not a version number: $VERSION" ;;
    esac
    if [ "$SYSTEM" = 1 ]; then
        # its own account (gw/service.py install_system_linux): root-owned app, readable by everyone
        if [ "${GW_INSTALL_SYSTEM_TEST:-}" = 1 ] && [ -n "${GW_INSTALL_LIB:-}" ] && [ -n "${GW_INSTALL_BIN:-}" ]; then :
        elif [ "$(id -u)" != 0 ]; then
            fail "--system needs this computer's administrator approval: run it with sudo (... | sudo sh -s -- --system)."
        fi
        umask 022
        LIB="${GW_INSTALL_LIB:-/opt/gorilla-warden}"
        BIN="${GW_INSTALL_BIN:-/usr/local/bin}"
        UNIT=/etc/systemd/system/gorilla-warden.service           # gw/service.py SYS_UNIT
        SVC_ARGS="--system " SYSTEMCTL_SCOPE=""
    else
        [ -n "${HOME:-}" ] || fail "HOME isn't set."
        LIB="${GW_INSTALL_LIB:-$HOME/.local/lib/gorilla-warden}"
        BIN="${GW_INSTALL_BIN:-$HOME/.local/bin}"
        UNIT="$HOME/.config/systemd/user/gorilla-warden.service"    # where `service install` writes it (gw/service.py)
        SVC_ARGS="" SYSTEMCTL_SCOPE="--user"
    fi
    if [ "$UNINSTALL" = 1 ]; then
        uninstall
    else
        [ "$PURGE" = 0 ] || fail "--purge goes with --uninstall"
        install
    fi
}

# everything runs from here, so a download cut off half-way runs nothing
main "$@"
