# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Write the daily check's manifest (gw/updatecheck.py) for a release: versions + current prices, for the initech to sign.

The initech holds the release keys (gw-1 signs, gw-2 is the spare; public halves in gw/updatecheck.py RELEASE_KEYS). Their
private halves never reach GitHub or a build machine (initech, Nov 2, option A): he signs by hand on his workstation
with gw-release-sign.py, which signs a file's exact bytes and writes <file>.sig ("<key id> <base64>"). So a
release's manifest is made in three steps (.github/workflows/publish.yml):

    # 1. the bytes to sign (no key): every release file in a folder, with its address under the release's base URL
    python packaging/make_manifest.py payload --version 0.6.4 --assets dist/upload \
        --base-url https://github.com/flaming-ape/gorilla-warden/releases/download/v0.6.4 \
        --notes "Fixes ..." [--fixed cs-1001] [--urgent] [--rollout 10] [--expires-days 35] --out manifest.payload
    #    or, before it expires / to widen the rollout (10% -> 100%): the published file, newly dated
    python packaging/make_manifest.py payload --from manifest.json [--rollout 100] --out manifest.payload

    # 2. The initech, on his workstation: python gw-release-sign.py manifest.payload   -> manifest.payload.sig

    # 3. the file installs download: payload + signature, checked exactly as every install checks it, against the
    #    keys built into this tree only
    python packaging/make_manifest.py attach --payload manifest.payload --sig manifest.payload.sig --out manifest.json
    #    the same check for the list of files: python packaging/make_manifest.py checksig SHA256SUMS SHA256SUMS.sig

The file expires after --expires-days (EXPIRES_DAYS, 35: a monthly re-sign by hand with a week to spare), or
installs report it as expired. Prices are the verified rows of the built-in table (gw/pricing.py) of the tree it
runs in. `build`/`resign` with --key-file (or `genkey`) sign in one step with a key file: tests and rehearsals with a
throwaway key only; the release keys are never in a file here.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time

EXPIRES_DAYS = 35      # The initech's signing plan (Oct 2026): 14 -> 35 days

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _private(hex_key: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    try:
        raw = bytes.fromhex(hex_key.strip())
        if len(raw) != 32:
            raise ValueError
        return Ed25519PrivateKey.from_private_bytes(raw)
    except ValueError:
        raise SystemExit("release key: expected 64 hex characters (an Ed25519 private key)") from None


def public_hex(key) -> str:
    from cryptography.hazmat.primitives import serialization as ser
    return key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw).hex()


def genkey(out: str) -> str:
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    if os.path.exists(out):
        raise SystemExit(f"{out} already exists: not overwriting a key")
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(raw.hex() + "\n")
    return public_hex(key)


def prices() -> dict:
    from gw import pricing
    return {m: {"provider": p.provider, "input": p.input, "output": p.output, "cache_read": p.cache_read,
                "cache_write": p.cache_write, "min_cache_tokens": p.min_cache_tokens, "fast_mult": p.fast_mult,
                **({"long_from": p.long_from, "long_mult": p.long_mult} if p.long_from else {})}
            for m, p in sorted(pricing.PRICES.items()) if signable(p)}


# Released builds (v0.6.0 and earlier) know only these providers and refuse the whole update file, version offers
# too, over a row of another provider or with a zero input or output price (updatecheck._check); xAI and Gemini
# rows (from Oct 29) and input-only rows (embeddings) stay built in.
SIGNED_PROVIDERS = ("anthropic", "openai")


def signable(p) -> bool:
    return p.verified and p.provider in SIGNED_PROVIDERS and p.input > 0 and p.output > 0


def download(spec: str) -> dict:
    """"<os>=<local file>@<https url>": the file's SHA-256 goes into the manifest."""
    try:
        os_name, rest = spec.split("=", 1)
        path, url = rest.rsplit("@", 1)
    except ValueError:
        raise SystemExit(f"--download {spec!r}: expected <os>=<file>@<https url>") from None
    if not url.startswith("https://"):
        raise SystemExit(f"--download {spec!r}: the address must be https")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"os": os_name, "url": url, "sha256": h.hexdigest()}


# release file name -> the manifest's download "os" (gw/updatecheck.py docstring; the updaters' download_name())
ASSET_KINDS = (("-windows-x86_64-installer.exe", "windows"), ("-windows-x86_64.zip", "windows-x86_64"),
               ("-linux-x86_64.tar.gz", "linux-x86_64"), ("-linux-arm64.tar.gz", "linux-arm64"),
               ("-macos-arm64.pkg", "macos"))


def assets(folder: str, version: str, base_url: str) -> list:
    """--download specs for the release files in folder: gorilla-warden-<version><suffix> for each ASSET_KINDS
    suffix found; other files (SHA256SUMS, install-linux.sh, .deb) aren't installed by the updater."""
    if not base_url.startswith("https://"):
        raise SystemExit(f"--base-url {base_url!r}: the address must be https")
    names = set(os.listdir(folder))
    out = [f"{kind}={os.path.join(folder, n)}@{base_url.rstrip('/')}/{n}"
           for suffix, kind in ASSET_KINDS for n in [f"gorilla-warden-{version}{suffix}"] if n in names]
    if not out:
        raise SystemExit(f"--assets {folder}: no gorilla-warden-{version}-<os>-<arch> release files in it")
    return out


def payload_bytes(payload: dict) -> bytes:
    """The exact bytes that are signed (and base64'd into the envelope): canonical JSON, checked as installs do."""
    from gw import updatecheck
    updatecheck._check(json.loads(json.dumps(payload)))    # the contents installs accept (raises ManifestError)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def envelope(kid: str, body: bytes, sig: bytes) -> bytes:
    return json.dumps({"key": kid, "payload": base64.b64encode(body).decode("ascii"),
                       "sig": base64.b64encode(sig).decode("ascii")}).encode("utf-8")


def _sign(key, kid: str, payload: dict) -> bytes:
    from gw import updatecheck
    body = payload_bytes(payload)
    raw = envelope(kid, body, key.sign(body))
    updatecheck.verify(raw, {kid: public_hex(key)})       # exactly what every install will do; raises if not
    return raw


def read_sig(text: str) -> tuple[str, bytes]:
    """A .sig file as gw-release-sign.py writes it: one line, "<key id> <signature in base64>"."""
    parts = text.strip().split(" ")
    if len(parts) != 2 or not parts[0]:
        raise ValueError("the .sig file isn't one line of \"<key id> <signature>\" (gw-release-sign.py writes it)")
    try:
        sig = base64.b64decode(parts[1], validate=True)
    except ValueError:
        raise ValueError("the .sig file's signature isn't base64") from None
    if len(sig) != 64:
        raise ValueError("the .sig file's signature isn't an Ed25519 signature (64 bytes)")
    return parts[0], sig


def check_sig(data: bytes, sig_text: str, keys: dict | None = None) -> str:
    """Whether <file>.sig signs data with a key built into this tree. Returns the key id; raises ValueError."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from gw import updatecheck
    keys = updatecheck.RELEASE_KEYS if keys is None else keys
    kid, sig = read_sig(sig_text)
    if kid not in keys:
        raise ValueError(f"signed with {kid!r}, which isn't a release key built into this version "
                         f"({', '.join(sorted(keys)) or 'none'})")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[kid])).verify(sig, data)
    except InvalidSignature:
        raise ValueError(f"the signature doesn't match: the file was changed after signing, or it was signed "
                         f"with another key than {kid}") from None
    return kid


def attach(body: bytes, sig_text: str, keys: dict | None = None, now: float | None = None) -> bytes:
    """manifest.json from manifest.payload + the initech's manifest.payload.sig, checked exactly as every install checks
    it (gw/updatecheck.accept: signature against the built-in keys, contents, not expired, not dated ahead)."""
    from gw import updatecheck
    keys = updatecheck.RELEASE_KEYS if keys is None else keys
    kid = check_sig(body, sig_text, keys)
    raw = envelope(kid, body, read_sig(sig_text)[1])
    p = updatecheck.verify(raw, keys)
    now = time.time() if now is None else now
    if p["expires"] < now:
        raise updatecheck.ManifestError("the update file has expired: make a new payload (resign)")
    if p["issued"] > now + updatecheck.SKEW_S:
        raise updatecheck.ManifestError("the update file is dated in the future; check this computer's clock")
    return raw


def branch_check(new: bytes, current: bytes | None, published: set, keys: dict | None = None,
                 now: float | None = None) -> dict:
    """publish -> branch (1.1 #11, docs/design-update-file-address.md): may this manifest.json go on the public
    repo's update-file branch, which 1.1+ installs read first? The same checks as attach, plus two the branch
    needs because nothing on it is a draft: not older than the branch's file (installs holding that one would
    refuse it), and every version it lists is a published release (else installs are offered downloads that
    are still a draft, which they can't fetch). current: the branch's manifest.json now (None: the branch is new
    or empty). published: tags of published releases ("v0.7.0"). Returns the checked contents; raises
    ManifestError (a ValueError) with the reason in plain words."""
    from gw import updatecheck
    keys = updatecheck.RELEASE_KEYS if keys is None else keys
    p = updatecheck.verify(new, keys)
    now = time.time() if now is None else now
    if p["expires"] < now:
        raise updatecheck.ManifestError("the update file has expired: make a new payload (resign)")
    if p["issued"] > now + updatecheck.SKEW_S:
        raise updatecheck.ManifestError("the update file is dated in the future; check this computer's clock")
    if current is not None:
        try:
            old = updatecheck.verify(current, keys)
        except updatecheck.ManifestError:
            old = None     # a branch file no install accepts can't hold one back; replacing it is the fix
        if old is not None and p["issued"] < old["issued"]:
            raise updatecheck.ManifestError(
                "this file is older than the one on the update-file branch, so installs would refuse it: "
                "run publish -> resign (it starts from the branch's file), sign it, then branch")
    drafts = [v["version"] for v in p["versions"] if f"v{v['version']}" not in published]
    if drafts:
        raise updatecheck.ManifestError(
            f"version {', '.join(drafts)} isn't a published release yet: press Publish on its draft first "
            "(installs would be offered downloads they can't fetch)")
    return p


def build_payload(version: str, downloads: list, notes: str = "", urgent: bool = False, rollout: float = 100,
                  expires_days: float = EXPIRES_DAYS, now: float | None = None, fixed=()) -> dict:
    """fixed: support ticket IDs this release fixes ("cs-1001"); listed in the notes as "Fixed: cs-1001, ..." so
    customer service can tell those customers which version has their fix (initech, Oct 8)."""
    from gw import updatecheck
    now = time.time() if now is None else now
    fixed = list(dict.fromkeys(fixed))
    bad = [t for t in fixed if not updatecheck.TICKET.fullmatch(t)]
    if bad:
        raise updatecheck.ManifestError(f"ticket IDs look like cs-1001, not {', '.join(bad)}")
    if fixed:
        notes = (notes.rstrip() + "\n\n" if notes.strip() else "") + "Fixed: " + ", ".join(fixed)
    return {"format": 1, "issued": int(now), "expires": int(now + expires_days * 86400),
            "versions": [{"version": version, "urgency": "urgent" if urgent else "normal", "rollout": rollout,
                          "notes": notes, "downloads": downloads, **({"fixed": fixed} if fixed else {})}],
            "prices": prices()}


def resign_payload(old: bytes, keys: dict, rollout: float | None = None, expires_days: float = EXPIRES_DAYS,
                   now: float | None = None) -> dict:
    """A fresh copy of a manifest one of these keys signed: the same versions, notes, downloads and prices, issued
    now with a new expiry; rollout (if given) replaces the newest version's (10% -> 100%, or 0 to halt). Installs
    take it because it's issued later than the copy they hold. Prices are kept, not taken from this tree: a re-sign
    runs on any checkout, and newer price rows could fail released installs' checks (new prices = a new release)."""
    from gw import updatecheck
    p = updatecheck.verify(old, keys)                     # only re-date what a release key signed
    now = time.time() if now is None else now
    # an old file dated up to SKEW_S ahead is one installs may hold; they take a newer one issued now
    # (updatecheck.accept()). Further ahead than that, no install took it: this computer's clock is behind
    if p["issued"] > now + updatecheck.SKEW_S:
        raise updatecheck.ManifestError("the old file is dated in the future; check this computer's clock")
    if rollout is not None:
        if not p["versions"]:
            raise updatecheck.ManifestError("the old file lists no versions to change the rollout of")
        newest = max(p["versions"], key=lambda v: updatecheck._vt(v["version"]))
        newest["rollout"] = rollout
        if rollout == 0:
            # a halt (docs/rollback-plan.md): urgent skips the rollout in every install's offer(), so a halted
            # urgent release would still be offered to all of them; halted means offered to none
            newest["urgency"] = "normal"
    p.update(issued=int(now), expires=int(now + expires_days * 86400))
    return p


def resign(key, kid: str, old: bytes, rollout: float | None = None, expires_days: float = EXPIRES_DAYS,
           now: float | None = None) -> bytes:
    """resign_payload() signed in one step with a key file (tests, rehearsals)."""
    return _sign(key, kid, resign_payload(old, {kid: public_hex(key)}, rollout, expires_days, now))


def build(key, kid: str, version: str, downloads: list, notes: str = "", urgent: bool = False,
          rollout: float = 100, expires_days: float = EXPIRES_DAYS, now: float | None = None, fixed=()) -> bytes:
    """build_payload() signed in one step with a key file (tests, rehearsals)."""
    return _sign(key, kid, build_payload(version, downloads, notes, urgent, rollout, expires_days, now, fixed))


def describe(p: dict, out: str) -> None:
    for v in p["versions"]:
        print(f"version {v['version']}: rollout {v.get('rollout', 100):g}%, {v.get('urgency', 'normal')}, "
              f"downloads {', '.join(d['os'] for d in v.get('downloads', [])) or 'none'}")
    print(f"wrote {out}: {len(p['prices'])} prices, valid until "
          f"{time.strftime('%Y-%m-%d', time.gmtime(p['expires']))}")


def _write(out: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "wb") as f:
        f.write(data)


def _payload_cmd(a) -> int:
    from gw import updatecheck
    try:
        if a.src:
            if a.version or a.assets or a.download or a.notes or a.fixed or a.urgent:
                raise SystemExit("--from re-dates a published file: only --rollout and --expires-days go with it")
            with open(a.src, "rb") as f:
                p = resign_payload(f.read(), updatecheck.RELEASE_KEYS, a.rollout, a.expires_days)
        else:
            if not a.version:
                raise SystemExit("--version (or --from manifest.json to re-date the published file)")
            if bool(a.assets) != bool(a.base_url):
                raise SystemExit("--assets and --base-url go together")
            specs = a.download + (assets(a.assets, a.version, a.base_url) if a.assets else [])
            p = build_payload(a.version, [download(d) for d in specs], a.notes, a.urgent,
                              100 if a.rollout is None else a.rollout, a.expires_days,
                              fixed=[t.strip() for t in a.fixed.split(",") if t.strip()])
        body = payload_bytes(p)
    except updatecheck.ManifestError as e:
        raise SystemExit(f"not written: {e} (check --from, --version, --notes, --rollout, --expires-days)") from None
    _write(a.out, body)
    describe(p, a.out)
    print(f"SHA-256 of the bytes to sign: {hashlib.sha256(body).hexdigest()}")
    return 0


def _attach_cmd(a) -> int:
    from gw import updatecheck
    with open(a.payload, "rb") as f:
        body = f.read()
    with open(a.sig, encoding="ascii", errors="replace") as f:
        sig_text = f.read()
    try:
        raw = attach(body, sig_text)
    except (ValueError, updatecheck.ManifestError) as e:   # ManifestError is a ValueError
        raise SystemExit(f"not written: {e}") from None
    p = updatecheck.verify(raw)
    if a.expect_version and not any(v["version"] == a.expect_version for v in p["versions"]):
        raise SystemExit(f"not written: the payload doesn't list version {a.expect_version}")
    _write(a.out, raw)
    print(f"signed by {json.loads(raw)['key']}, checked as every install checks it")
    describe(p, a.out)
    return 0


def _branch_check_cmd(a) -> int:
    from gw import updatecheck
    with open(a.new, "rb") as f:
        new = f.read()
    current = None
    if a.current and os.path.exists(a.current):
        with open(a.current, "rb") as f:
            current = f.read()
    with open(a.published_tags, encoding="utf-8") as f:
        published = {t.strip() for t in f if t.strip()}
    try:
        p = branch_check(new, current, published)
    except updatecheck.ManifestError as e:
        raise SystemExit(f"not for the branch: {e}") from None
    print(f"{a.new}: signed by {json.loads(new)['key']}, checked as every install checks it; "
          f"{'replaces the branch file' if current else 'first file on the branch'}")
    describe(p, a.new)
    return 0


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def mac_swap(payload: bytes, sums: str, unsigned: str, signed: str) -> tuple[str, bytes]:
    """publish -> mac (the initech's OK, Nov 25): the draft's SHA256SUMS and manifest.payload, remade for the initech's signed Mac
    installer. Only the .pkg's SHA-256 changes, in both; everything else stays byte for byte (SHA256SUMS) or field
    for field (the payload: versions, notes, rollout, dates, prices). Refused unless both lists name exactly the
    release run's unsigned installer, so a list can't be pointed at a file it never listed."""
    from gw import updatecheck
    name = os.path.basename(signed)
    m = re.fullmatch(r"gorilla-warden-(.+)-macos-arm64\.pkg", name)
    if not m or os.path.basename(unsigned) != name:
        raise SystemExit(f"not written: {name} and {os.path.basename(unsigned)}: the same "
                         "gorilla-warden-<version>-macos-arm64.pkg name, please")
    old, new = _sha256(unsigned), _sha256(signed)
    if old == new:
        raise SystemExit("not written: the signed installer is the same file as the unsigned one")
    lines = sums.splitlines(keepends=True)
    hits = [i for i, ln in enumerate(lines) if re.fullmatch(r"[0-9a-f]{64} [ *]" + re.escape(name) + r"\r?\n?", ln)]
    if len(hits) != 1:
        raise SystemExit(f"not written: SHA256SUMS has {len(hits)} lines for {name} (need exactly 1)")
    i = hits[0]
    if lines[i][:64] != old:
        raise SystemExit(f"not written: SHA256SUMS lists {lines[i][:64]} for {name}, the release run's file is {old}")
    lines[i] = new + lines[i][64:]
    p = json.loads(payload)
    updatecheck._check(json.loads(json.dumps(p)))
    if len(p["versions"]) != 1 or p["versions"][0]["version"] != m.group(1):
        raise SystemExit(f"not written: the payload must list exactly version {m.group(1)}")
    macs = [d for d in p["versions"][0]["downloads"] if d["os"] == "macos"]
    if len(macs) != 1 or macs[0]["url"].rsplit("/", 1)[-1] != name:
        raise SystemExit(f"not written: the payload must have exactly one macos download named {name}")
    if macs[0]["sha256"] != old:
        raise SystemExit(f"not written: the payload lists {macs[0]['sha256']} for {name}, the release run's file is {old}")
    macs[0]["sha256"] = new
    return "".join(lines), payload_bytes(p)


def _mac_swap_cmd(a) -> int:
    with open(a.payload, "rb") as f:
        body = f.read()
    with open(a.sums, encoding="utf-8", newline="") as f:
        sums = f.read()
    try:
        new_sums, new_body = mac_swap(body, sums, a.unsigned, a.signed)
    except ValueError as e:                               # ManifestError is a ValueError
        raise SystemExit(f"not written: {e}") from None
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "SHA256SUMS"), "w", encoding="utf-8", newline="") as f:
        f.write(new_sums)
    _write(os.path.join(a.out_dir, "manifest.payload"), new_body)
    print(f"{os.path.basename(a.signed)}: {_sha256(a.unsigned)} -> {_sha256(a.signed)} in SHA256SUMS and manifest.payload")
    print(f"SHA-256 of the new manifest.payload (to sign): {hashlib.sha256(new_body).hexdigest()}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("genkey")
    g.add_argument("--out", required=True)
    b = sub.add_parser("build")
    b.add_argument("--key-id", required=True)
    b.add_argument("--key-file", help="file with a (test) private key, hex")
    b.add_argument("--version", required=True)
    b.add_argument("--download", action="append", default=[])
    b.add_argument("--assets", help="folder of release files: one download per gorilla-warden-<version>-<os> file")
    b.add_argument("--base-url", help="with --assets: the https address the files are published under")
    b.add_argument("--notes", default="")
    b.add_argument("--fixed", default="", help="support tickets fixed, comma-separated: cs-1001,cs-1004")
    b.add_argument("--urgent", action="store_true")
    b.add_argument("--rollout", type=float, default=100)
    b.add_argument("--expires-days", type=float, default=EXPIRES_DAYS)
    b.add_argument("--out", default=os.path.join(ROOT, "dist", "manifest.json"))
    r = sub.add_parser("resign")
    r.add_argument("--key-id", required=True)
    r.add_argument("--key-file", help="file with a (test) private key, hex")
    r.add_argument("--from", dest="src", required=True, help="the manifest.json to re-sign")
    r.add_argument("--rollout", type=float, help="new rollout %% for the newest version (default: unchanged)")
    r.add_argument("--expires-days", type=float, default=EXPIRES_DAYS)
    r.add_argument("--out", default=os.path.join(ROOT, "dist", "manifest.json"))
    for c in (b, r):
        c.add_argument("--require-built-in", action="store_true",
                       help="refuse a key id that isn't in this tree's RELEASE_KEYS (the release pipeline)")
    pl = sub.add_parser("payload", help="the bytes for the initech to sign (no key)")
    pl.add_argument("--from", dest="src", help="re-date this published manifest.json (resign)")
    pl.add_argument("--version")
    pl.add_argument("--download", action="append", default=[])
    pl.add_argument("--assets", help="folder of release files: one download per gorilla-warden-<version>-<os> file")
    pl.add_argument("--base-url", help="with --assets: the https address the files are published under")
    pl.add_argument("--notes", default="")
    pl.add_argument("--fixed", default="", help="support tickets fixed, comma-separated: cs-1001,cs-1004")
    pl.add_argument("--urgent", action="store_true")
    pl.add_argument("--rollout", type=float, help="rollout %% (new release: default 100; --from: unchanged)")
    pl.add_argument("--expires-days", type=float, default=EXPIRES_DAYS)
    pl.add_argument("--out", default=os.path.join(ROOT, "dist", "manifest.payload"))
    at = sub.add_parser("attach", help="manifest.json from manifest.payload + the initech's manifest.payload.sig")
    at.add_argument("--payload", required=True)
    at.add_argument("--sig", required=True)
    at.add_argument("--expect-version", help="refuse a payload that doesn't list this version")
    at.add_argument("--out", default=os.path.join(ROOT, "dist", "manifest.json"))
    ms = sub.add_parser("mac-swap", help="publish -> mac: SHA256SUMS + manifest.payload for the signed Mac installer")
    ms.add_argument("--payload", required=True, help="the draft's manifest.payload")
    ms.add_argument("--sums", required=True, help="the draft's SHA256SUMS")
    ms.add_argument("--unsigned", required=True, help="the release run's unsigned .pkg")
    ms.add_argument("--signed", required=True, help="The initech's signed .pkg (same file name)")
    ms.add_argument("--out-dir", required=True)
    bc = sub.add_parser("branch-check", help="publish -> branch: may this manifest.json go on the update-file branch?")
    bc.add_argument("--new", required=True, help="the signed manifest.json to put on the branch")
    bc.add_argument("--current", help="the branch's manifest.json now (missing or not given: the branch is new)")
    bc.add_argument("--published-tags", required=True, help="file: one published release tag per line (v0.7.0)")
    cs = sub.add_parser("checksig", help="does <file>.sig sign <file> with a built-in release key?")
    cs.add_argument("file")
    cs.add_argument("sig")
    a = ap.parse_args(argv)
    if a.cmd == "payload":
        return _payload_cmd(a)
    if a.cmd == "attach":
        return _attach_cmd(a)
    if a.cmd == "mac-swap":
        return _mac_swap_cmd(a)
    if a.cmd == "branch-check":
        return _branch_check_cmd(a)
    if a.cmd == "checksig":
        with open(a.file, "rb") as f:
            data = f.read()
        with open(a.sig, encoding="ascii", errors="replace") as f:
            try:
                kid = check_sig(data, f.read())
            except ValueError as e:
                raise SystemExit(f"{a.file}: {e}") from None
        print(f"{a.file}: signed by {kid}")
        return 0
    if a.cmd == "genkey":
        print("public key (hex), for RELEASE_KEYS:", genkey(a.out))
        print(f"private key written to {a.out} (only readable by you): a test key. Release keys are the initech's and "
              "are never kept in a file here.")
        return 0
    if not a.key_file:
        raise SystemExit("build/resign sign with --key-file (a test key). A release: payload, the initech signs, attach")
    with open(a.key_file) as f:
        hex_key = f.read()
    key = _private(hex_key)
    from gw import updatecheck
    if updatecheck.RELEASE_KEYS.get(a.key_id) not in (None, public_hex(key)):
        raise SystemExit(f"key id {a.key_id}: this key isn't the one built into this version (RELEASE_KEYS)")
    if a.key_id not in updatecheck.RELEASE_KEYS and a.require_built_in:
        raise SystemExit(f"key id {a.key_id} isn't built into this version (RELEASE_KEYS): its installs would "
                         "ignore the file")
    if a.key_id not in updatecheck.RELEASE_KEYS:
        print(f"note: key id {a.key_id} isn't built into this version (RELEASE_KEYS), so its installs won't use "
              "this file", file=sys.stderr)
    if a.cmd == "resign":
        with open(a.src, "rb") as f:
            old = f.read()
        try:
            raw = resign(key, a.key_id, old, a.rollout, a.expires_days)
        except updatecheck.ManifestError as e:
            raise SystemExit(f"not written: {e} (check --from, --rollout, --expires-days)") from None
    else:
        if bool(a.assets) != bool(a.base_url):
            raise SystemExit("--assets and --base-url go together")
        specs = a.download + (assets(a.assets, a.version, a.base_url) if a.assets else [])
        try:
            raw = build(key, a.key_id, a.version, [download(d) for d in specs], a.notes, a.urgent, a.rollout,
                        a.expires_days, fixed=[t.strip() for t in a.fixed.split(",") if t.strip()])
        except updatecheck.ManifestError as e:  # e.g. --version v0.6.0, notes too long: the installs' own refusal
            raise SystemExit(f"not written: {e} (check --version, --notes, --rollout, --expires-days)") from None
    _write(a.out, raw)
    describe(updatecheck.verify(raw, {a.key_id: public_hex(key)}), a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
