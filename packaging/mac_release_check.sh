#!/bin/bash
# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
#
# mac_release_check: is the initech's signed Mac installer the release run's installer, signed and notarized, and nothing
# else changed? Run by publish -> mac (the initech's OK, Nov 25 and Nov 29) before the draft's SHA256SUMS and
# manifest.payload are remade for it. Reads no key, password or secret; only checks.
#
#   bash packaging/mac_release_check.sh <release run's unsigned .pkg> <signed .pkg from the draft>
#
#   1. same file name (gorilla-warden-<version>-macos-arm64.pkg); the first is unsigned, the second isn't the same file;
#   2. the installer signature: Developer ID Installer: Flaming Ape LLC (3M7SZDD3AJ), Apple's distribution chain,
#      a trusted time stamp, notarized (pkgutil), the notary ticket stapled (stapler validate), and macOS would open it
#      (spctl: "Notarized Developer ID"; skipped only where Gatekeeper's checks are switched off, and said so);
#   3. nothing but signatures changed: same package settings, files, modes, links and install scripts, still a plain
#      package; every file that isn't a program byte-equal;
#   4. every program file (Mach-O) is signed "Developer ID Application: Flaming Ape LLC (3M7SZDD3AJ)", Team ID
#      3M7SZDD3AJ, hardened runtime, and passes codesign --verify --strict.
# Prints one line per check; exits 1 at the first failure.
set -euo pipefail

TEAM="3M7SZDD3AJ"
APP_ID="Developer ID Application: Flaming Ape LLC ($TEAM)"
PKG_ID="Developer ID Installer: Flaming Ape LLC ($TEAM)"

ok() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = Darwin ] || fail "needs macOS"
[ $# -eq 2 ] || fail "usage: bash mac_release_check.sh <unsigned .pkg> <signed .pkg>"
U="$1"; S="$2"
[ -f "$U" ] && [ -f "$S" ] || fail "both files must exist"
NAME="$(basename "$S")"
case "$NAME" in gorilla-warden-*-macos-arm64.pkg) ;; *) fail "$NAME isn't gorilla-warden-<version>-macos-arm64.pkg" ;; esac
[ "$(basename "$U")" = "$NAME" ] || fail "different file names: $(basename "$U") and $NAME"
[ "$(shasum -a 256 "$U" | cut -d' ' -f1)" != "$(shasum -a 256 "$S" | cut -d' ' -f1)" ] || fail "the draft's installer is still the unsigned one"
ok "1 same name, and the draft's file differs from the release run's: $NAME"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/gw-mac-check.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

pkgutil --check-signature "$U" > "$WORK/usig.txt" 2>&1 || true
grep -q "Status: no signature" "$WORK/usig.txt" || fail "the release run's installer is signed already: $(head -3 "$WORK/usig.txt" | tr '\n' ' ')"
pkgutil --check-signature "$S" > "$WORK/sig.txt" 2>&1 || { cat "$WORK/sig.txt" >&2; fail "pkgutil --check-signature refused the signed installer"; }
grep -q "Status: signed by a developer certificate issued by Apple for distribution" "$WORK/sig.txt" \
  || { cat "$WORK/sig.txt" >&2; fail "not signed with an Apple distribution (Developer ID) certificate"; }
grep -qE "^ +1\. $(printf '%s' "$PKG_ID" | sed 's/[().]/\\&/g')$" "$WORK/sig.txt" \
  || { cat "$WORK/sig.txt" >&2; fail "not signed by $PKG_ID"; }
grep -q "Signed with a trusted timestamp" "$WORK/sig.txt" || fail "no trusted time stamp"
grep -q "Notarization: trusted by the Apple notary service" "$WORK/sig.txt" || fail "pkgutil doesn't see it as notarized"
xcrun stapler validate "$S" > "$WORK/staple.txt" 2>&1 || { cat "$WORK/staple.txt" >&2; fail "no valid notary ticket stapled"; }
ok "2 signed by $PKG_ID, trusted time stamp, notarized, ticket stapled"
# never pipe into grep -q or head under pipefail: the reader stops early, the writer can die of SIGPIPE (exit 141)
# and the whole test reads as false (gw-mac-sign.sh, the initech's MacBook, Dec 1); read the output in full first
spctl --status > "$WORK/spctl-status.txt" 2>&1 || true
if grep -q "assessments enabled" "$WORK/spctl-status.txt"; then
  spctl --assess --type install -vv "$S" > "$WORK/spctl.txt" 2>&1 || { cat "$WORK/spctl.txt" >&2; fail "macOS would refuse to open it (spctl)"; }
  grep -q "source=Notarized Developer ID" "$WORK/spctl.txt" || { cat "$WORK/spctl.txt" >&2; fail "spctl doesn't see Notarized Developer ID"; }
  ok "2 macOS would open it: $(grep -E '^source=' "$WORK/spctl.txt")"
else
  printf 'NOTE  spctl skipped: Gatekeeper checks are switched off on this machine (%s); notarization checked above\n' \
    "$(sed -n 1p "$WORK/spctl-status.txt")"
fi

pkgutil --expand-full "$U" "$WORK/u" >/dev/null
pkgutil --expand-full "$S" "$WORK/s" >/dev/null
for d in u s; do
  [ -d "$WORK/$d/Payload" ] && [ ! -e "$WORK/$d/Distribution" ] || fail "$d: not a plain package like the release run's"
done
settings() { sed -E 's/ (generator-version|installKBytes|numberOfFiles)="[^"]*"//g' "$1/PackageInfo" | xmllint --c14n - ; }
[ "$(settings "$WORK/u")" = "$(settings "$WORK/s")" ] \
  || { diff <(settings "$WORK/u") <(settings "$WORK/s") >&2 || true; fail "package settings (PackageInfo) differ"; }
listing() { ( cd "$1" && find . -print0 | xargs -0 stat -f '%N %Sp %Y' | LC_ALL=C sort ); }
# Python may come as _internal/Python.framework (0.7.0 on; gw-mac-sign.sh signs it as a bundle): signing it adds
# exactly its version folder's _CodeSignature folder and CodeResources file, which the unsigned one doesn't have
FW="Library/GorillaWarden/app/_internal/Python.framework"
FWV=""
if [ -d "$WORK/u/Payload/$FW/Versions" ]; then
  ( cd "$WORK/u/Payload/$FW/Versions" && find . -mindepth 1 -maxdepth 1 -type d ) > "$WORK/fw-versions.txt"
  FWV="$FW/Versions/$(sed -n '1s|^\./||p' "$WORK/fw-versions.txt")"
  [ -f "$WORK/s/Payload/$FWV/_CodeSignature/CodeResources" ] || fail "the framework $FWV isn't signed as a bundle"
fi
listing "$WORK/s/Payload" | { if [ -n "$FWV" ]; then grep -v -e "^\./$FWV/_CodeSignature " -e "^\./$FWV/_CodeSignature/CodeResources "; else cat; fi; } > "$WORK/slist.txt"
[ "$(listing "$WORK/u/Payload")" = "$(cat "$WORK/slist.txt")" ] || fail "file list, modes or links differ"
# PackageInfo's file count: the same, plus exactly the 2 entries a signed framework adds
nfiles() { xmllint --xpath 'string(/pkg-info/payload/@numberOfFiles)' "$1/PackageInfo"; }
[ "$(nfiles "$WORK/s")" = "$(( $(nfiles "$WORK/u") + $([ -n "$FWV" ] && echo 2 || echo 0) ))" ] \
  || fail "the package's file count is $(nfiles "$WORK/s"), the release run's $(nfiles "$WORK/u")"
diff -r "$WORK/u/Scripts" "$WORK/s/Scripts" >/dev/null || fail "the install scripts differ"
( cd "$WORK/u/Payload" && find . -type f -print0 | xargs -0 file -h -N -F '|' ) > "$WORK/kinds.txt"
awk -F'|' '$2 ~ /Mach-O/ {print $1}' "$WORK/kinds.txt" | LC_ALL=C sort > "$WORK/machos.txt"
awk -F'|' '$2 !~ /Mach-O/ {print $1}' "$WORK/kinds.txt" | LC_ALL=C sort > "$WORK/others.txt"
N="$(grep -c . "$WORK/machos.txt" || true)"
[ "$N" -ge 2 ] || fail "found only $N program files"
while IFS= read -r f; do
  cmp -s "$WORK/u/Payload/$f" "$WORK/s/Payload/$f" || fail "a file that isn't a program changed: $f"
done < "$WORK/others.txt"
ok "3 same package settings, files, modes, links and scripts; $(grep -c . "$WORK/others.txt") other files byte-equal"

while IFS= read -r f; do
  p="$WORK/s/Payload/$f"
  codesign --verify --strict "$p" 2>"$WORK/v.txt" || { cat "$WORK/v.txt" >&2; fail "codesign --verify --strict: $f"; }
  codesign -dvv "$p" > "$WORK/d.txt" 2>&1 || fail "codesign -d: $f"
  grep -qxF "Authority=$APP_ID" "$WORK/d.txt" || fail "not signed by $APP_ID: $f"
  grep -qxF "TeamIdentifier=$TEAM" "$WORK/d.txt" || fail "Team ID isn't $TEAM: $f"
  grep -qE '^CodeDirectory .*flags=0x[0-9a-f]*\(runtime\)' "$WORK/d.txt" || fail "no hardened runtime: $f"
  grep -q '^Timestamp=' "$WORK/d.txt" || fail "no Apple time stamp: $f"
  if cmp -s "$WORK/u/Payload/$f" "$p"; then fail "a program file is unchanged (unsigned?): $f"; fi
done < "$WORK/machos.txt"
if [ -n "$FWV" ]; then
  p="$WORK/s/Payload/$FWV"
  codesign --verify --strict "$p" 2>"$WORK/v.txt" || { cat "$WORK/v.txt" >&2; fail "codesign --verify --strict: $FWV (the bundle)"; }
  codesign -dvv "$p" > "$WORK/d.txt" 2>&1 || fail "codesign -d: $FWV"
  grep -qxF "Authority=$APP_ID" "$WORK/d.txt" || fail "not signed by $APP_ID: $FWV"
  grep -qxF "TeamIdentifier=$TEAM" "$WORK/d.txt" || fail "Team ID isn't $TEAM: $FWV"
  grep -qE '^CodeDirectory .*flags=0x[0-9a-f]*\(runtime\)' "$WORK/d.txt" || fail "no hardened runtime: $FWV"
  grep -q '^Timestamp=' "$WORK/d.txt" || fail "no Apple time stamp: $FWV"
  ok "4 the framework $FWV checks as a bundle: same signer, Team ID, hardened runtime, time stamp, verify --strict"
fi
ok "4 all $N program files: $APP_ID, Team ID $TEAM, hardened runtime, time stamp, verify --strict"
echo "RESULT PASS $NAME $(shasum -a 256 "$S" | cut -d' ' -f1)"
