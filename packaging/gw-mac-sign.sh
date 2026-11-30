#!/bin/bash
# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
#
# gw-mac-sign: sign and notarize the Mac installer on the initech's MacBook (Mac signing-key plan, section 4; the initech's OK Nov 24).
#
#   bash gw-mac-sign.sh gorilla-warden-<version>-macos-arm64.pkg SHA256SUMS
#
# Both files come from the draft release (the release run made them). Nothing here reads, prints or stores a key
# or a password: the keys stay in the login keychain and macOS asks before each use (click Allow, not Always Allow).
# The program files are signed in one go and the installer once, so expect about three password windows.
#
# What it does, in order (stops at the first problem; your files are never changed):
#   1. checks the installer is the one the release run made (its SHA-256 is in SHA256SUMS) and is still unsigned;
#   2. unpacks it into a new private folder;
#   3. signs every program file inside it, innermost first, with the hardened runtime and Apple's time stamp;
#   4. builds the installer again from the same files and scripts, in the same format (a plain package, no
#      Distribution file: the release run makes it with pkgbuild alone), signed with the installer certificate;
#   5. checks that nothing but the signatures changed (same files, same modes, same links, other files byte-equal,
#      same install scripts, same package settings in PackageInfo, still no Distribution file);
#   6. sends it to Apple's notary service (saved login "gw-notary") and waits for the answer;
#   7. attaches the notary's ticket (stapler) and checks it the way a user's Mac will (spctl, pkgutil).
# Result: signed/gorilla-warden-<version>-macos-arm64.pkg next to the unsigned one, and its SHA-256.
# It stops if the installer holds an app, framework or other bundle: those must be signed as bundles, which this
# script doesn't do (0.6.4 has none; an assistant's review, Nov 27).
#
# Test without Apple keys (Mac mini, no keychain): --trial signs with a throwaway ad-hoc signature, leaves the
# installer unsigned and skips steps 6-7. A trial installer is for testing only; it never goes on a release.
set -euo pipefail

TEAM="3M7SZDD3AJ"
APP_ID="Developer ID Application: Flaming Ape LLC ($TEAM)"
PKG_ID="Developer ID Installer: Flaming Ape LLC ($TEAM)"
NOTARY_PROFILE="gw-notary"
IDENT="com.flamingape.gorilla-warden"        # packaging/make_macos_pkg.py IDENT
APP_DIR="Library/GorillaWarden/app"           # packaging/make_macos_pkg.py APP, inside the package's files

TRIAL=0
if [ "${1:-}" = "--trial" ]; then TRIAL=1; shift; fi
say() { printf '%s\n' "$*"; }
fail() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = Darwin ] || fail "run this on your Mac."
[ $# -eq 2 ] || fail "usage: bash gw-mac-sign.sh [--trial] gorilla-warden-<version>-macos-arm64.pkg SHA256SUMS"
PKG="$1"; SUMS="$2"
[ -f "$PKG" ] || fail "no file $PKG"
[ -f "$SUMS" ] || fail "no file $SUMS"
NAME="$(basename "$PKG")"
case "$NAME" in
  gorilla-warden-*-macos-arm64.pkg) ;;
  *) fail "$NAME is not a Gorilla Warden Mac installer (gorilla-warden-<version>-macos-arm64.pkg)" ;;
esac
VERSION="${NAME#gorilla-warden-}"; VERSION="${VERSION%-macos-arm64.pkg}"
OUT_DIR="$(cd "$(dirname "$PKG")" && pwd)/signed"
OUT="$OUT_DIR/$NAME"
[ ! -e "$OUT" ] || fail "$OUT already exists: move it away first"

if [ "$TRIAL" = 1 ]; then
  say "TRIAL: throwaway ad-hoc signature, installer left unsigned, no notary. For testing only."
else
  for id in "$APP_ID" "$PKG_ID"; do
    security find-identity -v -p basic | grep -qF "\"$id\"" || fail "the certificate \"$id\" isn't in your keychain as a valid certificate (plan section 3; if Keychain Access says it isn't trusted, install Apple's \"Developer ID - G2\" intermediate, plan section 3 step 9)"
  done
  xcrun --find notarytool >/dev/null 2>&1 || fail "notarytool is missing: install Apple's Command Line Tools (xcode-select --install)"
fi

# 1. the release run's file, unsigned
say "1/7 checking $NAME against SHA256SUMS"
WANT="$(awk -v n="$NAME" '{f=$2; sub(/^\*/, "", f)} f == n {print $1}' "$SUMS")"
[ -n "$WANT" ] || fail "$NAME is not listed in $SUMS"
GOT="$(shasum -a 256 "$PKG" | awk '{print $1}')"
[ "$GOT" = "$WANT" ] || fail "$NAME's SHA-256 is $GOT, SHA256SUMS says $WANT: download both again from the draft"
if pkgutil --check-signature "$PKG" >/dev/null 2>&1; then
  fail "$NAME is already signed: use the unsigned one the release run made"
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/gw-mac-sign.XXXXXX")"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

# 2. unpack
say "2/7 unpacking"
pkgutil --expand-full "$PKG" "$WORK/x" >/dev/null
[ ! -e "$WORK/x/Distribution" ] || fail "the installer has a Distribution file: the release run makes a plain package; tell Claude Code"
ROOT="$WORK/x/Payload"
[ -x "$ROOT/$APP_DIR/gorilla-warden" ] || fail "the installer has no $APP_DIR/gorilla-warden: not a Gorilla Warden .pkg?"
GOT_ID="$(xmllint --xpath 'string(/pkg-info/@identifier)' "$WORK/x/PackageInfo")"
GOT_VER="$(xmllint --xpath 'string(/pkg-info/@version)' "$WORK/x/PackageInfo")"
[ "$GOT_ID" = "$IDENT" ] || fail "package identifier is $GOT_ID, expected $IDENT"
[ "$GOT_VER" = "$VERSION" ] || fail "package version is $GOT_VER, the file name says $VERSION"
BUNDLES="$(cd "$ROOT" && find . \( -name '*.app' -o -name '*.framework' -o -name '*.bundle' -o -name '*.plugin' \
  -o -name '*.xpc' -o -name '*.appex' -o -name '*.kext' -o -name '*.dext' -o -name '*.systemextension' -o -name 'Info.plist' \) | head -5)"
[ -z "$BUNDLES" ] || fail "the installer holds a bundle, which must be signed as a bundle (this script signs files one by one): $BUNDLES. Tell Claude Code."
cp -Rp "$WORK/x" "$WORK/before"      # for step 5

# 3. sign the program files, innermost first, in one codesign run (one keychain window)
say "3/7 signing the program files"
LIST="$WORK/machos.txt"
( cd "$ROOT" && find "$APP_DIR" -type f -print0 | xargs -0 file -h -N -F '|' \
    | awk -F'|' '$2 ~ /Mach-O/ {print $1}' ) > "$LIST.all"
# deepest path first; the two programs people run go last
awk -F/ '{print NF "\t" $0}' "$LIST.all" | sort -rn | cut -f2- \
  | grep -v -x -e "$APP_DIR/gorilla-warden" -e "$APP_DIR/gorilla-warden-tray" > "$LIST" || true
for main in "$APP_DIR/gorilla-warden" "$APP_DIR/gorilla-warden-tray"; do
  if [ -f "$ROOT/$main" ]; then printf '%s\n' "$main" >> "$LIST"; fi
done
N="$(grep -c . "$LIST")"
[ "$N" -ge 2 ] || fail "found only $N program files to sign"
if [ "$TRIAL" = 1 ]; then
  # An ad-hoc signature has no Team ID, so the hardened runtime's library check would refuse Python's own library
  # (a real Developer ID gives every file the same Team ID, which passes it). The trial alone turns that one check
  # off, to test everything else the hardened runtime enforces. Never on a real signature.
  /usr/libexec/PlistBuddy -c "Add :com.apple.security.cs.disable-library-validation bool true" "$WORK/trial.plist" >/dev/null
  SIGN=(--sign - --timestamp=none --entitlements "$WORK/trial.plist")
else
  SIGN=(--sign "$APP_ID" --timestamp)
fi
( cd "$ROOT" && tr '\n' '\0' < "$LIST" | xargs -0 codesign --force --options runtime "${SIGN[@]}" 2>&1 ) \
  | { grep -v ': replacing existing signature$' || true; }
( cd "$ROOT" && tr '\n' '\0' < "$LIST" | xargs -0 -n 50 codesign --verify --strict )
say "    $N program files signed and verified"

# 4. the installer again: same files, same scripts, same settings as packaging/make_macos_pkg.py
say "4/7 building the installer"
pkgbuild --analyze --root "$ROOT" "$WORK/components.plist" >/dev/null
/usr/libexec/PlistBuddy -c "Print" "$WORK/components.plist" >/dev/null
i=0
while /usr/libexec/PlistBuddy -c "Print :$i" "$WORK/components.plist" >/dev/null 2>&1; do
  /usr/libexec/PlistBuddy -c "Set :$i:BundleIsRelocatable false" "$WORK/components.plist"
  i=$((i + 1))
done
if [ "$TRIAL" = 1 ]; then
  INSTALLER_SIGN=()
else
  INSTALLER_SIGN=(--sign "$PKG_ID" --timestamp)
fi
mkdir -p "$OUT_DIR"
# a plain package like the release run's (pkgbuild alone, signed here), not a product archive (productbuild)
pkgbuild --root "$ROOT" --component-plist "$WORK/components.plist" --identifier "$IDENT" --version "$VERSION" \
  --install-location / --scripts "$WORK/x/Scripts" ${INSTALLER_SIGN[@]+"${INSTALLER_SIGN[@]}"} "$WORK/out.pkg" >/dev/null

# 5. nothing but the signatures changed
say "5/7 comparing with the release run's installer"
pkgutil --expand-full "$WORK/out.pkg" "$WORK/after" >/dev/null
A="$WORK/after"
[ -d "$A/Payload" ] && [ ! -e "$A/Distribution" ] || fail "the new installer isn't a plain package like the release run's"
# the package's settings: the same, except the tool's own version and the size (signatures add bytes)
settings() { sed -E 's/ (generator-version|installKBytes)="[^"]*"//g' "$1/PackageInfo" | xmllint --c14n - ; }
if [ "$(settings "$WORK/before")" != "$(settings "$A")" ]; then
  diff <(settings "$WORK/before") <(settings "$A") >&2 || true
  fail "the package settings (PackageInfo) differ after signing"
fi
listing() { ( cd "$1" && find . -print0 | xargs -0 stat -f '%N %Sp %Y' | LC_ALL=C sort ); }
[ "$(listing "$WORK/before/Payload")" = "$(listing "$A/Payload")" ] || fail "file list, modes or links differ after signing"
diff -r "$WORK/before/Scripts" "$A/Scripts" >/dev/null || fail "the install scripts differ"
while IFS= read -r f; do
  printf '%s\n' "$f"
done < "$LIST" | LC_ALL=C sort > "$WORK/signed-sorted.txt"
( cd "$WORK/before/Payload" && find . -type f | sed 's|^\./||' | LC_ALL=C sort ) > "$WORK/all-files.txt"
LC_ALL=C comm -23 "$WORK/all-files.txt" "$WORK/signed-sorted.txt" | while IFS= read -r f; do
  cmp -s "$WORK/before/Payload/$f" "$A/Payload/$f" || { echo "changed: $f" >&2; exit 1; }
done || fail "a file that isn't a program changed"
say "    same files, modes and links; only the $N program files' signatures differ"

if [ "$TRIAL" = 1 ]; then
  cp "$WORK/out.pkg" "$OUT"
  say "TRIAL done: $OUT"
  say "SHA-256 $(shasum -a 256 "$OUT" | awk '{print $1}')"
  exit 0
fi

# 6. Apple's notary service
say "6/7 sending to Apple's notary service (usually 2 to 10 minutes)"
xcrun notarytool submit "$WORK/out.pkg" --keychain-profile "$NOTARY_PROFILE" --wait --timeout 1h \
  --output-format plist > "$WORK/notary.plist" || true
STATUS="$(/usr/libexec/PlistBuddy -c 'Print :status' "$WORK/notary.plist" 2>/dev/null || echo unknown)"
SUB="$(/usr/libexec/PlistBuddy -c 'Print :id' "$WORK/notary.plist" 2>/dev/null || echo '')"
if [ "$STATUS" != Accepted ]; then
  [ -z "$SUB" ] || xcrun notarytool log "$SUB" --keychain-profile "$NOTARY_PROFILE" "$OUT_DIR/notary-log-$VERSION.json" || true
  fail "the notary service answered \"$STATUS\" (submission ${SUB:-none}); its log, if any: $OUT_DIR/notary-log-$VERSION.json. Send that file to Claude Code; it holds no secret."
fi
say "    accepted (submission $SUB)"

# 7. ticket and the user's Mac's checks
say "7/7 attaching the ticket and checking"
xcrun stapler staple "$WORK/out.pkg" >/dev/null
xcrun stapler validate "$WORK/out.pkg" >/dev/null || fail "stapler validate failed"
pkgutil --check-signature "$WORK/out.pkg" > "$WORK/sig.txt" || fail "pkgutil --check-signature failed"
grep -qF "$PKG_ID" "$WORK/sig.txt" || fail "the installer isn't signed by $PKG_ID"
grep -q "trusted timestamp" "$WORK/sig.txt" || fail "the installer's signature has no trusted time stamp"
spctl --assess --type install -vv "$WORK/out.pkg" > "$WORK/spctl.txt" 2>&1 || { cat "$WORK/spctl.txt" >&2; fail "macOS would refuse to open it"; }
grep -q "Notarized Developer ID" "$WORK/spctl.txt" || { cat "$WORK/spctl.txt" >&2; fail "macOS doesn't see it as notarized"; }
cp "$WORK/out.pkg" "$OUT"
say ""
say "Done: $OUT"
say "SHA-256 $(shasum -a 256 "$OUT" | awk '{print $1}')"
say "Next: tell Claude Code it's done. Before it goes on a release, it is installed on the Mac mini and the full Mac"
say "check runs (service, menu bar, Update now, requests); then it replaces the unsigned one on the draft (same name)."
