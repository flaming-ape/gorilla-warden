#!/bin/bash
# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
#
# gw-mac-sign: sign and notarize the Mac installer on the initech's MacBook (Mac signing-key plan, section 4; the initech's OK Nov 24).
#
#   bash gw-mac-sign.sh gorilla-warden-<version>-macos-arm64.pkg SHA256SUMS
#
# Both files come from the draft release (the release run made them). Nothing here prints or keeps a key or a
# password. macOS asks for each use of a key that a tool isn't allowed (Allow, never Always Allow), and it asks once
# per signature, not once per run: signing the 19 program files straight from the login keychain meant about 20
# password windows (initech, Nov 27). So step 3 first copies the two Flaming Ape LLC identities (and nothing else) into
# a temporary keychain that only this run knows the password of and that lets codesign and pkgbuild use the keys:
# macOS asks once per key to allow that copy, so expect two password windows in all. The copy goes straight from
# memory into the temporary keychain: no key is written to a file. The temporary keychain lives in this run's private
# folder and is deleted right after signing, also when the run stops or is interrupted (Ctrl-C). Your login keychain
# is not changed.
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
# Bundles: Python itself may come as _internal/Python.framework (PyInstaller packs it that way when the build
# machine's Python is a framework build: 0.7.0, Dec 1; 0.6.4 had a plain libpython3.14.dylib). That one framework is
# signed as a bundle (its inner program files first, then the framework, which adds its _CodeSignature/CodeResources
# file), before the other files. The script still stops for any other app, framework or bundle.
#
# Test without Apple keys (Mac mini, no keychain): --trial signs with a throwaway ad-hoc signature, leaves the
# installer unsigned and skips steps 6-7. --rehearsal <keychain> does the real key copy and signing from a test
# keychain holding throwaway look-alike identities (not trusted, so the installer itself stays unsigned: pkgbuild
# only signs with a trusted one) and also stops after step 5. Neither output is ever for a release.
set -euo pipefail

TEAM="3M7SZDD3AJ"
APP_ID="Developer ID Application: Flaming Ape LLC ($TEAM)"
PKG_ID="Developer ID Installer: Flaming Ape LLC ($TEAM)"
NOTARY_PROFILE="gw-notary"
IDENT="com.flamingape.gorilla-warden"        # packaging/make_macos_pkg.py IDENT
APP_DIR="Library/GorillaWarden/app"           # packaging/make_macos_pkg.py APP, inside the package's files

TRIAL=0
REHEARSAL=0
SRC_KC=""
case "${1:-}" in
  --trial) TRIAL=1; shift ;;
  --rehearsal) REHEARSAL=1; SRC_KC="${2:-}"; shift 2 || true ;;
esac
say() { printf '%s\n' "$*"; }
fail() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = Darwin ] || fail "run this on your Mac."
[ $# -eq 2 ] || fail "usage: bash gw-mac-sign.sh [--trial | --rehearsal <test keychain>] gorilla-warden-<version>-macos-arm64.pkg SHA256SUMS"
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
elif [ "$REHEARSAL" = 1 ]; then
  [ -f "$SRC_KC" ] || fail "--rehearsal needs a test keychain file"
  case "$SRC_KC" in */login.keychain*) fail "--rehearsal is for a test keychain, never the login keychain" ;; esac
  say "REHEARSAL: key copy and signing from the test keychain $SRC_KC; installer left unsigned, no notary. For testing only."
  xcrun --find swiftc >/dev/null 2>&1 || fail "swiftc is missing: install Apple's Command Line Tools (xcode-select --install)"
else
  SRC_KC="$(security login-keychain | sed -E 's/^[[:space:]]*"//; s/"[[:space:]]*$//')"
  [ -f "$SRC_KC" ] || fail "can't find your login keychain"
  for id in "$APP_ID" "$PKG_ID"; do
    ids="$(security find-identity -v -p basic "$SRC_KC")"   # read in full: a pipe into grep -q can fail (step 5)
    printf '%s\n' "$ids" | grep -F "\"$id\"" >/dev/null || fail "the certificate \"$id\" isn't in your keychain as a valid certificate (plan section 3; if Keychain Access says it isn't trusted, install Apple's \"Developer ID - G2\" intermediate, plan section 3 step 9)"
  done
  xcrun --find notarytool >/dev/null 2>&1 || fail "notarytool is missing: install Apple's Command Line Tools (xcode-select --install)"
  xcrun --find swiftc >/dev/null 2>&1 || fail "swiftc is missing: install Apple's Command Line Tools (xcode-select --install)"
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
KC=""                                          # the temporary signing keychain (step 3), inside $WORK
# macOS 26 (the initech's MacBook; a GitHub Mac runner, Dec 1): codesign --keychain finds no identity in a keychain that
# isn't in the user's keychain search list. So the temporary keychain is put at the front of that list while
# signing, and the list is put back exactly as it was right after signing, and on every exit.
SEARCH_SAVED=0
ORIG_LIST=()
restore_search_list() {
  if [ "$SEARCH_SAVED" = 1 ]; then
    security list-keychains -d user -s ${ORIG_LIST[@]+"${ORIG_LIST[@]}"} || printf 'NOTE: put your keychain list back by hand: Keychain Access shows it\n' >&2
    SEARCH_SAVED=0
  fi
}
cleanup() {
  restore_search_list
  if [ -n "$KC" ]; then security delete-keychain "$KC" >/dev/null 2>&1 || true; fi
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP                   # so the EXIT clean-up runs on Ctrl-C too

# The two identities, copied once into a keychain of this run's own (see the top). Exports exactly the two named
# identities: `security export` can't pick, it would copy every identity in the keychain and ask once per key.
make_signing_keychain() {
  cat > "$WORK/copy.swift" <<'SWIFT'
// Copy exactly the named signing identities (certificate + private key) from one keychain into another, in memory:
// no key is ever written to a file. Only codesign and pkgbuild may use the copied keys. No network use.
import Foundation
import Security

func die(_ s: String) -> Never { FileHandle.standardError.write((s + "\n").data(using: .utf8)!); exit(1) }
let a = CommandLine.arguments
guard a.count >= 4 else { die("usage: gw-copy-ids <from keychain> <to keychain> <certificate name>...") }
func open(_ path: String) -> SecKeychain {
  var kc: SecKeychain?
  guard SecKeychainOpen(path, &kc) == errSecSuccess, let k = kc else { die("can't open keychain \(path)") }
  return k
}
let from = open(a[1]), to = open(a[2])
let q: [String: Any] = [kSecClass as String: kSecClassIdentity, kSecMatchSearchList as String: [from],
                        kSecMatchLimit as String: kSecMatchLimitAll, kSecReturnRef as String: true]
var res: CFTypeRef?
let st = SecItemCopyMatching(q as CFDictionary, &res)
guard st == errSecSuccess || st == errSecItemNotFound else { die("keychain search failed (\(st))") }
let all = (res as? [SecIdentity]) ?? []
var picked: [SecIdentity] = []
for name in a[3...] {
  let hits = all.filter { id in
    var c: SecCertificate?
    return SecIdentityCopyCertificate(id, &c) == errSecSuccess && c.map { SecCertificateCopySubjectSummary($0) as String? } == name
  }
  guard hits.count == 1 else { die("found \(hits.count) certificates with keys named \"\(name)\" (need exactly 1)") }
  picked.append(hits[0])
}
// a one-time passphrase for the in-memory copy (the export format needs one); random, never shown or saved
var rnd = [UInt8](repeating: 0, count: 24)
guard SecRandomCopyBytes(kSecRandomDefault, rnd.count, &rnd) == errSecSuccess else { die("no random bytes") }
let pass = rnd.map { String(format: "%02x", $0) }.joined() as CFString
var out = SecItemImportExportKeyParameters()
out.version = UInt32(SEC_KEY_IMPORT_EXPORT_PARAMS_VERSION)
out.passphrase = Unmanaged.passUnretained(pass)
var data: CFData?
let ex = SecItemExport(picked as CFArray, .formatPKCS12, [], &out, &data)
guard ex == errSecSuccess, let blob = data else {
  die("macOS didn't allow the copy (\(ex): \(SecCopyErrorMessageString(ex, nil) as String? ?? ""))")
}
// who may use the copied keys without asking: codesign and pkgbuild only
var apps: [SecTrustedApplication] = []
for path in ["/usr/bin/codesign", "/usr/bin/pkgbuild"] {
  var app: SecTrustedApplication?
  guard SecTrustedApplicationCreateFromPath(path, &app) == errSecSuccess, let x = app else { die("can't find \(path)") }
  apps.append(x)
}
var access: SecAccess?
guard SecAccessCreate("Gorilla Warden signing (temporary)" as CFString, apps as CFArray, &access) == errSecSuccess,
      let acc = access else { die("can't set who may use the copied keys") }
var inp = SecItemImportExportKeyParameters()
inp.version = UInt32(SEC_KEY_IMPORT_EXPORT_PARAMS_VERSION)
inp.passphrase = Unmanaged.passUnretained(pass)
inp.accessRef = Unmanaged.passUnretained(acc)
var fmt = SecExternalFormat.formatPKCS12, kind = SecExternalItemType.itemTypeAggregate
let im = SecItemImport(blob, nil, &fmt, &kind, [], &inp, to, nil)
guard im == errSecSuccess else {
  die("the keys couldn't be put in the temporary keychain (\(im): \(SecCopyErrorMessageString(im, nil) as String? ?? ""))")
}
SWIFT
  # The Command Line Tools may default to a newer macOS SDK than their Swift compiler can read (the initech's MacBook, Dec 1:
  # SDK 27 with Swift 6.3.3). Then try the installed SDKs: this Mac's own macOS version first, then newest first.
  if ! xcrun swiftc -O -suppress-warnings -o "$WORK/gw-copy-ids" "$WORK/copy.swift" >"$WORK/swiftc.log" 2>&1; then
    local major sdk built=0
    major="$(sw_vers -productVersion | cut -d. -f1)"
    for sdk in $( { ls -d /Library/Developer/CommandLineTools/SDKs/MacOSX"$major"*.sdk \
                      "$(xcode-select -p 2>/dev/null)"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX"$major"*.sdk
                    ls -d /Library/Developer/CommandLineTools/SDKs/MacOSX[0-9]*.sdk \
                      "$(xcode-select -p 2>/dev/null)"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX[0-9]*.sdk | sort -r
                  } 2>/dev/null | awk '!seen[$0]++' ); do
      if SDKROOT="$sdk" xcrun swiftc -O -suppress-warnings -o "$WORK/gw-copy-ids" "$WORK/copy.swift" >>"$WORK/swiftc.log" 2>&1; then
        say "    (the key copy helper was built with $(basename "$sdk"); the default SDK didn't fit this Swift)"
        built=1; break
      fi
    done
    [ "$built" = 1 ] || { cat "$WORK/swiftc.log" >&2; fail "couldn't build the key copy helper; tell Claude Code"; }
  fi
  local kcpass
  kcpass="$(openssl rand -hex 24)"   # this run only, never shown or saved
  KC="$WORK/signing.keychain-db"
  security create-keychain -p "$kcpass" "$KC" || fail "couldn't make the temporary keychain"
  security set-keychain-settings -l -u -t 3600 "$KC"
  security unlock-keychain -p "$kcpass" "$KC"
  say "    macOS now asks twice to let gw-copy-ids copy a key: type your Mac's login password, click Allow (not Always Allow)"
  "$WORK/gw-copy-ids" "$SRC_KC" "$KC" "$APP_ID" "$PKG_ID" || fail "the two keys couldn't be copied (see the line above)"
  security set-key-partition-list -S apple-tool:,apple: -s -k "$kcpass" "$KC" >/dev/null \
    || fail "couldn't let codesign use the temporary keychain"
  # count in the "Matching identities" list only: with trusted certificates (a real Mac) find-identity lists each
  # identity a second time under "Valid identities only" (found Dec 1 on a GitHub Mac runner)
  for id in "$APP_ID" "$PKG_ID"; do
    [ "$(security find-identity -p basic "$KC" | awk '/Matching identities/{m=1} /Valid identities only/{m=0} m' \
      | grep -cF "\"$id\"")" = 1 ] || fail "the temporary keychain doesn't hold the two identities"
  done
  # the search list, saved, then the temporary keychain in front (see KC= above); put back right after signing
  while IFS= read -r line; do
    line="$(printf '%s' "$line" | sed -E 's/^[[:space:]]*"//; s/"[[:space:]]*$//')"
    [ -z "$line" ] || ORIG_LIST+=("$line")
  done < <(security list-keychains -d user)
  SEARCH_SAVED=1
  security list-keychains -d user -s "$KC" ${ORIG_LIST[@]+"${ORIG_LIST[@]}"} || fail "couldn't add the temporary keychain to the search list"
}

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
FW="$APP_DIR/_internal/Python.framework"     # the one bundle signed as a bundle (see the top)
BUNDLES="$(cd "$ROOT" && find . \( -name '*.app' -o -name '*.framework' -o -name '*.bundle' -o -name '*.plugin' \
  -o -name '*.xpc' -o -name '*.appex' -o -name '*.kext' -o -name '*.dext' -o -name '*.systemextension' -o -name 'Info.plist' \) \
  | grep -v -x -e "./$FW" -e "./$FW/Versions/[^/]*/Resources/Info.plist" | head -5 || true)"
[ -z "$BUNDLES" ] || fail "the installer holds a bundle, which must be signed as a bundle (this script signs files one by one): $BUNDLES. Tell Claude Code."
FWV=""                                        # the framework's version folder, e.g. .../Python.framework/Versions/3.14
if [ -e "$ROOT/$FW" ]; then
  [ -d "$ROOT/$FW" ] && [ ! -L "$ROOT/$FW" ] || fail "$FW isn't a folder; tell Claude Code"
  VERS="$(cd "$ROOT/$FW/Versions" 2>/dev/null && find . -mindepth 1 -maxdepth 1 -type d ! -type l | sed 's|^\./||')"
  [ -n "$VERS" ] && [ "$(printf '%s\n' "$VERS" | grep -c .)" = 1 ] || fail "$FW should hold exactly one version folder; tell Claude Code"
  FWV="$FW/Versions/$VERS"
  case "$(file -h -b "$ROOT/$FWV/Python")" in *Mach-O*) ;; *) false ;; esac || fail "$FWV/Python isn't a program file; tell Claude Code"
  [ -f "$ROOT/$FWV/Resources/Info.plist" ] || fail "$FWV has no Resources/Info.plist; tell Claude Code"
  [ ! -e "$ROOT/$FWV/_CodeSignature" ] || fail "$FWV is signed already; tell Claude Code"
fi
cp -Rp "$WORK/x" "$WORK/before"      # for step 5

# 3. sign the program files, innermost first (from the temporary keychain: no password window per file)
say "3/7 signing the program files"
LIST="$WORK/machos.txt"
( cd "$ROOT" && find "$APP_DIR" -type f -print0 | xargs -0 file -h -N -F '|' \
    | awk -F'|' '$2 ~ /Mach-O/ {print $1}' ) > "$LIST.all"
# the framework's own program files are signed with the framework, first (see the top); its main file, Python, is
# signed by signing the framework itself
: > "$LIST.fw"
if [ -n "$FWV" ]; then
  grep "^$FW/" "$LIST.all" | grep -v -x -e "$FWV/Python" | awk -F/ '{print NF "\t" $0}' | sort -rn | cut -f2- > "$LIST.fw" || true
fi
# deepest path first; the two programs people run go last
awk -F/ '{print NF "\t" $0}' "$LIST.all" | sort -rn | cut -f2- | { grep -v "^$FW/" || true; } \
  | grep -v -x -e "$APP_DIR/gorilla-warden" -e "$APP_DIR/gorilla-warden-tray" > "$LIST" || true
for main in "$APP_DIR/gorilla-warden" "$APP_DIR/gorilla-warden-tray"; do
  if [ -f "$ROOT/$main" ]; then printf '%s\n' "$main" >> "$LIST"; fi
done
N="$(grep -c . "$LIST")"
[ "$N" -ge 2 ] || fail "found only $N program files to sign"
cat "$LIST.fw" "$LIST" > "$LIST.signed"; [ -z "$FWV" ] || printf '%s\n' "$FWV/Python" >> "$LIST.signed"
if [ "$TRIAL" = 1 ]; then
  # An ad-hoc signature has no Team ID, so the hardened runtime's library check would refuse Python's own library
  # (a real Developer ID gives every file the same Team ID, which passes it). The trial alone turns that one check
  # off, to test everything else the hardened runtime enforces. Never on a real signature.
  /usr/libexec/PlistBuddy -c "Add :com.apple.security.cs.disable-library-validation bool true" "$WORK/trial.plist" >/dev/null
  SIGN=(--sign - --timestamp=none --entitlements "$WORK/trial.plist")
elif [ "$REHEARSAL" = 1 ]; then
  make_signing_keychain
  SIGN=(--sign "$APP_ID" --timestamp --keychain "$KC")   # Apple's time stamp, as a real run (Dec 1)
else
  make_signing_keychain
  SIGN=(--sign "$APP_ID" --timestamp --keychain "$KC")
fi
if [ -n "$FWV" ]; then
  if [ -s "$LIST.fw" ]; then
    ( cd "$ROOT" && tr '\n' '\0' < "$LIST.fw" | xargs -0 codesign --force --options runtime "${SIGN[@]}" 2>&1 ) \
      | { grep -v ': replacing existing signature$' || true; }
  fi
  ( cd "$ROOT" && codesign --force --options runtime "${SIGN[@]}" "$FWV" 2>&1 ) \
    | { grep -v ': replacing existing signature$' || true; }
  ( cd "$ROOT" && codesign --verify --strict "$FWV" ) || fail "the signed $FWV doesn't verify; tell Claude Code"
  say "    Python.framework signed as a bundle and verified"
fi
( cd "$ROOT" && tr '\n' '\0' < "$LIST" | xargs -0 codesign --force --options runtime "${SIGN[@]}" 2>&1 ) \
  | { grep -v ': replacing existing signature$' || true; }
( cd "$ROOT" && tr '\n' '\0' < "$LIST.signed" | xargs -0 -n 50 codesign --verify --strict )
say "    $N program files signed and verified"

# 4. the installer again: same files, same scripts, same settings as packaging/make_macos_pkg.py
say "4/7 building the installer"
pkgbuild --analyze --root "$ROOT" "$WORK/components.plist" >/dev/null
/usr/libexec/PlistBuddy -c "Print" "$WORK/components.plist" >/dev/null
i=0
while /usr/libexec/PlistBuddy -c "Print :$i" "$WORK/components.plist" >/dev/null 2>&1; do
  # Set, or Add when pkgbuild left the key out (a signed framework, Dec 1), as the builder's plistlib does
  /usr/libexec/PlistBuddy -c "Set :$i:BundleIsRelocatable false" "$WORK/components.plist" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Add :$i:BundleIsRelocatable bool false" "$WORK/components.plist"
  i=$((i + 1))
done
if [ "$TRIAL" = 1 ] || [ "$REHEARSAL" = 1 ]; then
  INSTALLER_SIGN=()
else
  INSTALLER_SIGN=(--sign "$PKG_ID" --timestamp --keychain "$KC")
fi
mkdir -p "$OUT_DIR"
# a plain package like the release run's (pkgbuild alone, signed here), not a product archive (productbuild)
pkgbuild --root "$ROOT" --component-plist "$WORK/components.plist" --identifier "$IDENT" --version "$VERSION" \
  --install-location / --scripts "$WORK/x/Scripts" ${INSTALLER_SIGN[@]+"${INSTALLER_SIGN[@]}"} "$WORK/out.pkg" >/dev/null

restore_search_list                                               # signing done: the search list as it was
if [ -n "$KC" ]; then security delete-keychain "$KC"; KC=""; fi   # and the key copies go now

# 5. nothing but the signatures changed
say "5/7 comparing with the release run's installer"
pkgutil --expand-full "$WORK/out.pkg" "$WORK/after" >/dev/null
A="$WORK/after"
[ -d "$A/Payload" ] && [ ! -e "$A/Distribution" ] || fail "the new installer isn't a plain package like the release run's"
# the package's settings: the same, except the tool's own version and the size (signatures add bytes)
settings() { sed -E 's/ (generator-version|installKBytes|numberOfFiles)="[^"]*"//g' "$1/PackageInfo" | xmllint --c14n - ; }
if [ "$(settings "$WORK/before")" != "$(settings "$A")" ]; then
  diff <(settings "$WORK/before") <(settings "$A") >&2 || true
  fail "the package settings (PackageInfo) differ after signing"
fi
# the file count: the same, plus exactly 2 for a signed framework (its _CodeSignature folder and CodeResources)
nfiles() { xmllint --xpath 'string(/pkg-info/payload/@numberOfFiles)' "$1/PackageInfo"; }
[ "$(nfiles "$A")" = "$(( $(nfiles "$WORK/before") + $([ -n "$FWV" ] && echo 2 || echo 0) ))" ] \
  || fail "the package's file count is $(nfiles "$A") after signing, $(nfiles "$WORK/before") before"
listing() { ( cd "$1" && find . -print0 | xargs -0 stat -f '%N %Sp %Y' | LC_ALL=C sort ); }
# signing the framework adds exactly its _CodeSignature folder and the CodeResources file in it; nothing else may
listing "$A/Payload" > "$WORK/after-list.txt"
if [ -n "$FWV" ]; then
  grep -q "^\./$FWV/_CodeSignature/CodeResources " "$WORK/after-list.txt" || fail "the signed framework has no CodeResources"
  grep -v -e "^\./$FWV/_CodeSignature " -e "^\./$FWV/_CodeSignature/CodeResources " "$WORK/after-list.txt" > "$WORK/after-list.tmp"
  mv "$WORK/after-list.tmp" "$WORK/after-list.txt"
fi
[ "$(listing "$WORK/before/Payload")" = "$(cat "$WORK/after-list.txt")" ] || fail "file list, modes or links differ after signing"
diff -r "$WORK/before/Scripts" "$A/Scripts" >/dev/null || fail "the install scripts differ"
# every program file and the framework, as they are in the new installer: valid, by $APP_ID, hardened runtime
# The signer is checked by codesign itself (a code requirement on the signing certificate's name), not by reading
# its printed text. The initech's MacBook, Dec 1: the text check `codesign -dvv | grep -q "Authority=…"` said "not signed
# by" on a file step 3 had just signed: grep -q stops reading at the match, codesign is killed writing its next line
# (SIGPIPE, exit 141), and pipefail makes that a failure (Mac mini, macOS 27: 100 of 100). Never pipe into grep -q here.
REQ="=certificate leaf[subject.CN] = \"$APP_ID\""
( cd "$A/Payload" && { cat "$LIST.signed"; [ -z "$FWV" ] || printf '%s\n' "$FWV"; } | while IFS= read -r f; do
    if ! codesign --verify --strict -R "$REQ" "$f" 2>"$WORK/v.txt"; then
      cat "$WORK/v.txt" >&2; codesign -dvv "$f" >&2 2>&1 || true
      echo "doesn't verify as signed by $APP_ID: $f" >&2; exit 1
    fi
    d="$(codesign -dvv "$f" 2>&1)" || { printf '%s\n' "$d" >&2; echo "codesign -d failed: $f" >&2; exit 1; }
    case "$d" in *"flags="*"(runtime)"*) ;; *) printf '%s\n' "$d" >&2; echo "no hardened runtime: $f" >&2; exit 1 ;; esac
  done ) || fail "a signature in the new installer doesn't check"
while IFS= read -r f; do
  printf '%s\n' "$f"
done < "$LIST.signed" | LC_ALL=C sort > "$WORK/signed-sorted.txt"
( cd "$WORK/before/Payload" && find . -type f | sed 's|^\./||' | LC_ALL=C sort ) > "$WORK/all-files.txt"
LC_ALL=C comm -23 "$WORK/all-files.txt" "$WORK/signed-sorted.txt" | while IFS= read -r f; do
  cmp -s "$WORK/before/Payload/$f" "$A/Payload/$f" || { echo "changed: $f" >&2; exit 1; }
done || fail "a file that isn't a program changed"
say "    same files, modes and links; only the program files' signatures differ$([ -z "$FWV" ] || echo ", plus the framework's CodeResources"); every signature checks"

if [ "$TRIAL" = 1 ] || [ "$REHEARSAL" = 1 ]; then
  cp "$WORK/out.pkg" "$OUT"
  if [ "$TRIAL" = 1 ]; then say "TRIAL done: $OUT"; else say "REHEARSAL done: $OUT"; fi
  say "SHA-256 $(shasum -a 256 "$OUT" | awk '{print $1}')"
  exit 0
fi

# 6. Apple's notary service
say "6/7 sending to Apple's notary service (usually 2 to 10 minutes; the very first time can take about an hour)"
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
