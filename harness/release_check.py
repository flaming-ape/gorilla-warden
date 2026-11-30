# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Stranger download check of a published release (the Nov 13-17 final-build suite, "stranger download"): fetch a
GitHub release the way someone without a GitHub account does, and check what they get. $0, publishes nothing,
changes nothing on GitHub.

    python -m harness.release_check --repo OWNER/NAME --tag v0.6.1 [--install] [--require-signed]
        [--sums-key "ID BASE64"] [--manifest-key "ID HEX"] [--expect NAME,...] [--out FILE.json]

What a stranger can do is all it does: no token, no cookie, no Authorization header, no GitHub login, nothing read
from the environment (GITHUB_TOKEN is ignored on purpose). A draft release or a private repo is invisible to a
stranger, so it fails the first check. Every address it follows must be https (a redirect to http is refused); plain
http is accepted only for 127.0.0.1 / localhost, for the tests (`--api http://127.0.0.1:PORT`).

Checks, each PASS / FAIL / NOTE in plain words:
  1. visible: the release is found without signing in, is not a draft; pre-release or not is reported.
  2. files: every expected file for the version is there (default list: EXPECTED; --expect replaces it).
  3. downloads: each file downloads without signing in, its size matches what GitHub lists.
  4. SHA256SUMS: every file it lists matches; files a stranger gets that no list covers are named (a NOTE: they are
     checked another way, e.g. the Windows installer's Authenticode signature, or not at all).
  5. SHA256SUMS.sig: a release key's Ed25519 signature over SHA256SUMS (the keys the one-line installer in this tree
     knows, plus --sums-key). Missing = NOTE, or FAIL with --require-signed.
  6. manifest.json (the daily check's file): signed by a key this tree's gw/updatecheck.py knows (or --manifest-key),
     valid, for this version, not expiring within 7 days, each download's address under this release and its
     sha256 the downloaded file's. No key built in = NOTE (the check isn't in this build).
  7. Windows installer: carries an Authenticode signature block (presence only; Windows checks it on the test PC).
  8. --install (Linux only): runs the DOWNLOADED install-linux.sh as `curl ... | sh` would, in a scratch home
     (--no-service, scratch install folders), from the same release address, then `gorilla-warden --help` from the
     installed copy and harness.bundle_smoke --exe on it (GW_SMOKE_OFFLINE=1 unless --online-smoke).

Exit 0 when nothing FAILed. The full record goes to --out (default results/release-check-<tag>-<time>.json).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

API = "https://api.github.com"
# what release.yml + publish.yml put on a release ({v} = version without the v)
EXPECTED = ("gorilla-warden-{v}-linux-x86_64.tar.gz", "gorilla-warden-{v}-linux-x86_64.zip",
            "gorilla-warden-{v}-windows-x86_64.zip", "gorilla-warden-{v}-windows-x86_64-installer.exe",
            "gorilla-warden-{v}-macos-arm64.pkg", "gorilla-warden-{v}-macos-arm64.zip",
            "gorilla-warden_{v}_amd64.deb", "install-linux.sh", "SHA256SUMS", "manifest.json")
# publish.yml's hand-signing files (initech, Nov 2 option A; A9): the bytes he signed and his signature over them
SIGNING_FILES = ("manifest.payload", "manifest.payload.sig")
MAX_ASSET = 600 * 1024 * 1024
WARN_EXPIRY_S = 7 * 86400
UA = "gorilla-warden-release-check"


def local_http(url: str) -> bool:
    u = urllib.parse.urlparse(url)
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")


def allowed(url: str) -> bool:
    u = urllib.parse.urlparse(url)
    return (u.scheme == "https" or local_http(url)) and not u.username and not u.password


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        if not allowed(newurl):
            raise urllib.error.HTTPError(newurl, code, f"redirect to a refused address: {newurl}", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            for h in ("Authorization", "Cookie"):     # never sent anyway; never carried to another host either
                new.remove_header(h)
        return new


# no proxy from the environment, no cookie jar, no auth handler: a stranger's plain download
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects())


def fetch(url: str, dest: str | None = None, limit: int = MAX_ASSET, accept: str = "*/*") -> bytes | int:
    """GET without any credential. Returns the bytes, or with dest the size written."""
    if not allowed(url):
        raise ValueError(f"refused address {url} (https only; http only to this computer)")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with _OPENER.open(req, timeout=120) as r:
        if dest is None:
            data = r.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f"{url}: more than {limit} bytes")
            return data
        n = 0
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                n += len(chunk)
                if n > limit:
                    raise ValueError(f"{url}: more than {limit} bytes")
                f.write(chunk)
        return n


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sums(text: str) -> tuple[dict, list]:
    """sha256sum format -> {name: hex}, plus lines that aren't in it."""
    out, bad = {}, []
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._+~-]+)", line)
        if m and m.group(2) not in out:
            out[m.group(2)] = m.group(1)
        elif line.strip():
            bad.append(line)
    return out, bad


def installer_keys(path: str | None = None) -> dict:
    """The SHA256SUMS signing keys the one-line installer in this tree has built in: {id: base64 SPKI}."""
    path = path or os.path.join(ROOT, "packaging", "install-linux.sh")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^release_key\(\)\s*\{(.*?)^\}", text, re.S | re.M)
    if not m:
        return {}
    return dict(re.findall(r'^\s*([A-Za-z0-9.-]+)\)\s*echo\s+"([A-Za-z0-9+/=]+)"', m.group(1), re.M))


def verify_sums_sig(sums: bytes, sig_text: str, keys: dict) -> tuple[bool, str]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.serialization import load_der_public_key
    parts = sig_text.strip().split(" ")
    if len(parts) != 2 or not re.fullmatch(r"[A-Za-z0-9.-]+", parts[0]):
        return False, "the signature file is malformed"
    kid, b64 = parts
    if kid not in keys:
        return False, f"signed with a key this tree doesn't know ({kid})"
    try:
        sig = base64.b64decode(b64, validate=True)
        load_der_public_key(base64.b64decode(keys[kid])).verify(sig, sums)
    except (ValueError, InvalidSignature, TypeError):
        return False, f"the signature doesn't match key {kid}: SHA256SUMS was changed or isn't signed by it"
    return True, f"signed by {kid}"


def authenticode_present(path: str) -> bool:
    """Does the PE file carry a certificate table (data directory 4)? Presence only, not validity."""
    with open(path, "rb") as f:
        head = f.read(4096)
    if head[:2] != b"MZ" or len(head) < 0x40:
        return False
    pe = struct.unpack_from("<I", head, 0x3C)[0]
    if head[pe:pe + 4] != b"PE\0\0":
        return False
    opt = pe + 24
    magic = struct.unpack_from("<H", head, opt)[0]
    dirs = opt + (96 if magic == 0x10B else 112 if magic == 0x20B else -1)
    if dirs < opt:
        return False
    rva, size = struct.unpack_from("<II", head, dirs + 4 * 8)
    return rva > 0 and size > 8


class Report:
    def __init__(self):
        self.rows = []

    def add(self, check: str, result: str, detail: str):
        self.rows.append({"check": check, "result": result, "detail": detail})
        print(f"{result:5} {check}: {detail}")

    @property
    def failed(self) -> list:
        return [r for r in self.rows if r["result"] == "FAIL"]


def run(repo: str, tag: str, work: str, api: str = API, expect=None, sums_keys=None, manifest_keys=None,
        require_signed: bool = False, install: bool = False, online_smoke: bool = False) -> Report:
    rep = Report()
    ver = tag[1:] if tag.startswith("v") else tag
    public_base = f"https://github.com/{repo}/releases/download/{tag}/"
    os.makedirs(work, exist_ok=True)
    dl = os.path.join(work, "download")
    os.makedirs(dl, exist_ok=True)

    # 1. visible to a stranger
    try:
        rel = json.loads(fetch(f"{api.rstrip('/')}/repos/{repo}/releases/tags/{urllib.parse.quote(tag)}",
                               limit=8 << 20, accept="application/vnd.github+json"))
    except urllib.error.HTTPError as e:
        e.close()
        rep.add("visible", "FAIL", f"GitHub answered {e.code} without signing in: the release is a draft, the repo "
                "is private, or the tag doesn't exist. A stranger sees nothing.")
        return rep
    except (urllib.error.URLError, ValueError, OSError) as e:
        rep.add("visible", "FAIL", f"couldn't reach GitHub: {e}")
        return rep
    if rel.get("draft"):
        rep.add("visible", "FAIL", "the release is still a draft")
        return rep
    rep.add("visible", "PASS", f"{rel.get('name') or tag} found without signing in"
            + (" (marked pre-release)" if rel.get("prerelease") else " (full release, not pre-release)"))
    assets = {a["name"]: a for a in rel.get("assets", []) if isinstance(a, dict) and isinstance(a.get("name"), str)}

    # 2. expected files
    want = [n.format(v=ver) for n in (expect or EXPECTED)]
    if require_signed and "SHA256SUMS.sig" not in want:
        want.append("SHA256SUMS.sig")
    missing = [n for n in want if n not in assets]
    rep.add("files", "FAIL" if missing else "PASS",
            f"missing: {', '.join(missing)}" if missing else f"all {len(want)} expected files are there")
    extra = sorted(set(assets) - set(want) - {"SHA256SUMS.sig"} - set(SIGNING_FILES))
    if extra:
        rep.add("files", "NOTE", f"also on the release: {', '.join(extra)}")

    # 3. downloads, without signing in
    got, bad = {}, []
    for name, a in sorted(assets.items()):
        if "/" in name or name.startswith("."):
            bad.append(f"{name}: odd file name, not downloaded")
            continue
        url = a.get("browser_download_url", "")
        path = os.path.join(dl, name)
        try:
            n = fetch(url, path)
        except (urllib.error.URLError, ValueError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            bad.append(f"{name}: {e}")
            continue
        if isinstance(a.get("size"), int) and a["size"] != n:
            bad.append(f"{name}: {n} bytes, GitHub lists {a['size']}")
            continue
        got[name] = path
    rep.add("downloads", "FAIL" if bad else "PASS",
            "; ".join(bad) if bad else f"{len(got)} files downloaded without signing in "
            f"({sum(os.path.getsize(p) for p in got.values()) / 1e6:.1f} MB)")
    hashes = {n: sha256(p) for n, p in got.items()}

    # 4. SHA256SUMS
    covered = set()
    if "SHA256SUMS" in got:
        with open(got["SHA256SUMS"], "rb") as f:
            sums_raw = f.read()
        sums, odd = parse_sums(sums_raw.decode("utf-8", "replace"))
        wrong = [n for n, h in sums.items() if n in hashes and hashes[n] != h]
        absent = [n for n in sums if n not in hashes]
        covered = set(sums) - set(wrong) - set(absent)
        problems = ([f"hash differs: {', '.join(wrong)}"] if wrong else []) + \
                   ([f"listed but not on the release: {', '.join(absent)}"] if absent else []) + \
                   ([f"{len(odd)} lines not in sha256sum form"] if odd else [])
        rep.add("SHA256SUMS", "FAIL" if problems else "PASS",
                "; ".join(problems) if problems else f"{len(sums)} files listed, all match")
        if "install-linux.sh" in got and "install-linux.sh" not in sums:
            rep.add("SHA256SUMS", "FAIL", "install-linux.sh isn't in the list")
    else:
        sums_raw = None
        rep.add("SHA256SUMS", "FAIL", "no SHA256SUMS on the release")

    # 5. SHA256SUMS.sig
    if "SHA256SUMS.sig" in got and sums_raw is not None:
        keys = {**installer_keys(), **(sums_keys or {})}
        with open(got["SHA256SUMS.sig"], encoding="ascii", errors="replace") as f:
            ok, why = verify_sums_sig(sums_raw, f.read(), keys)
        rep.add("SHA256SUMS.sig", "PASS" if ok else "FAIL", why)
    else:
        rep.add("SHA256SUMS.sig", "FAIL" if require_signed else "NOTE",
                "no signature on the list of files (SHA256SUMS.sig)")

    # 6. manifest.json
    man_cover = set()
    if "manifest.json" in got:
        from gw import updatecheck
        keys = dict(updatecheck.RELEASE_KEYS if manifest_keys is None else manifest_keys)
        with open(got["manifest.json"], "rb") as f:
            raw = f.read()
        if not keys:
            rep.add("manifest.json", "NOTE", "not checked: no release key is built into this tree "
                    "(gw/updatecheck.py RELEASE_KEYS) and none was given")
        else:
            try:
                p = updatecheck.verify(raw, keys)
            except updatecheck.ManifestError as e:
                rep.add("manifest.json", "FAIL", str(e))
            else:
                problems = []
                mine = [v for v in p["versions"] if v["version"] == ver]
                if not mine:
                    problems.append(f"no entry for version {ver}")
                left = p["expires"] - time.time()
                if left <= 0:
                    problems.append("expired")
                elif left < WARN_EXPIRY_S:
                    problems.append(f"expires in {left / 86400:.1f} days")
                for v in mine:
                    for d in v.get("downloads", []):
                        name = d["url"].rsplit("/", 1)[-1]
                        if not d["url"].startswith(public_base):
                            problems.append(f"{d['os']} download isn't under {public_base}")
                        elif name not in hashes:
                            problems.append(f"{d['os']} download {name} isn't on the release")
                        elif hashes[name] != d["sha256"]:
                            problems.append(f"{d['os']} download {name}: sha256 differs")
                        else:
                            man_cover.add(name)
                rep.add("manifest.json", "FAIL" if problems else "PASS", "; ".join(problems) if problems else
                        f"signed, version {ver}, {len(man_cover)} downloads match, "
                        f"expires in {left / 86400:.0f} days")
    # 6b. manifest.payload (+ .sig): what the initech signed. The same bytes as manifest.json's payload, or a re-dated one
    # waiting for attach (publish -> resign); its signature, when there, must be a release key's
    if "manifest.payload" in got:
        from gw import updatecheck
        sys.path.insert(0, os.path.join(ROOT, "packaging"))
        import make_manifest
        with open(got["manifest.payload"], "rb") as f:
            body = f.read()
        notes = []
        if "manifest.payload.sig" in got:
            with open(got["manifest.payload.sig"], encoding="ascii", errors="replace") as f:
                try:
                    notes.append("signed by " + make_manifest.check_sig(
                        body, f.read(), dict(updatecheck.RELEASE_KEYS if manifest_keys is None else manifest_keys)))
                except ValueError as e:
                    rep.add("manifest.payload", "FAIL", f"manifest.payload.sig: {e}")
                    notes = None
        if notes is not None:
            live = None
            if "manifest.json" in got:
                try:
                    with open(got["manifest.json"], "rb") as f:
                        live = base64.b64decode(json.load(f)["payload"], validate=True)
                except (ValueError, KeyError, TypeError):
                    live = None
            same = live == body
            rep.add("manifest.payload", "PASS" if same else "NOTE",
                    ", ".join(notes + ["the same bytes as manifest.json's" if same else
                                       "differs from manifest.json's (a re-sign waiting for attach)"]))
    unchecked = sorted(set(got) - covered - man_cover - {"SHA256SUMS", "SHA256SUMS.sig", "manifest.json"}
                       - set(SIGNING_FILES))
    if unchecked:
        rep.add("coverage", "NOTE", "no hash list covers: " + ", ".join(unchecked))

    # 7. Windows installer signature block
    for name in sorted(n for n in got if n.endswith(".exe")):
        rep.add("authenticode", "PASS" if authenticode_present(got[name]) else "FAIL",
                f"{name}: " + ("carries a signature block (Windows checks it)" if authenticode_present(got[name])
                               else "no Authenticode signature"))

    # the one-line installer must fetch from this repo (a public repo under a new name would otherwise send
    # strangers' installs elsewhere)
    if "install-linux.sh" in got:
        with open(got["install-linux.sh"], encoding="utf-8", errors="replace") as f:
            m = re.search(r'^REPO_RELEASES="([^"]*)"', f.read(), re.M)
        home_url = f"https://github.com/{repo}/releases"
        where = m.group(1) if m else None
        rep.add("installer address", "PASS" if where == home_url else "FAIL",
                f"install-linux.sh downloads from {where}" + ("" if where == home_url else f", not {home_url}"))

    # 8. one-line install, the downloaded script
    if install:
        _install(rep, tag, ver, got, work, sums_keys or {}, online_smoke, api, public_base)
    return rep


def _install(rep, tag, ver, got, work, sums_keys, online_smoke, api, public_base):
    if not sys.platform.startswith("linux"):
        rep.add("install", "NOTE", "the one-line install is Linux only; skipped here")
        return
    if "install-linux.sh" not in got:
        rep.add("install", "FAIL", "no install-linux.sh to run")
        return
    home = os.path.join(work, "home")
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(home)
    lib, bindir = os.path.join(home, ".local", "lib", "gorilla-warden"), os.path.join(home, ".local", "bin")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "TMPDIR": work,
           "GW_INSTALL_LIB": lib, "GW_INSTALL_BIN": bindir, "LANG": "C.UTF-8"}
    if api != API:      # a test release on this computer: the installer reads the same files from there
        env["GW_INSTALL_BASE"] = _local_base(api, tag)
        for kid, key in sums_keys.items():
            env["GW_INSTALL_TEST_KEY"] = f"{kid} {key}"
    script = got["install-linux.sh"]
    r = subprocess.run(["sh", script, "--version", ver, "--no-service"], env=env, capture_output=True, text=True,
                       timeout=600)
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    if r.returncode != 0:
        rep.add("install", "FAIL", f"install-linux.sh exit {r.returncode}: " + " | ".join(tail))
        return
    exe = os.path.join(lib, "current", "gorilla-warden")
    ok = os.path.isfile(exe) and os.access(exe, os.X_OK) and \
        os.path.realpath(exe).endswith(os.path.join("versions", ver, "gorilla-warden"))
    rep.add("install", "PASS" if ok else "FAIL",
            f"installed {ver} to a scratch home" if ok else f"no app at {exe} after the install")
    if not ok:
        return
    h = subprocess.run([exe, "--help"], env=env, capture_output=True, text=True, timeout=120)
    rep.add("installed app", "PASS" if h.returncode == 0 else "FAIL",
            "starts (--help)" if h.returncode == 0 else f"--help exit {h.returncode}")
    if h.returncode != 0 or os.environ.get("GW_RELEASE_CHECK_NO_SMOKE") == "1":
        return
    senv = dict(os.environ, GW_NO_DESKTOP_ALERTS="1", GW_TEST_KEY_DIR=os.path.join(work, "keys"))
    if not online_smoke:
        senv["GW_SMOKE_OFFLINE"] = "1"
    s = subprocess.run([sys.executable, "-m", "harness.bundle_smoke", "--exe", exe], cwd=ROOT, env=senv,
                       capture_output=True, text=True, timeout=600)
    rep.add("bundle smoke", "PASS" if s.returncode == 0 else "FAIL",
            "the installed app's smoke test passed" + ("" if online_smoke else " (offline)") if s.returncode == 0
            else "exit %d: %s" % (s.returncode, " | ".join((s.stdout + s.stderr).strip().splitlines()[-3:])))


def _local_base(api: str, tag: str) -> str:
    """The test server serves the release files at <api>/download/<tag>/ (tests only)."""
    return f"{api.rstrip('/')}/download/{tag}"


def _key_arg(s: str) -> dict:
    kid, _, key = s.strip().partition(" ")
    if not kid or not key:
        raise argparse.ArgumentTypeError("expected 'ID KEY'")
    return {kid: key}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--api", default=API, help=argparse.SUPPRESS)
    ap.add_argument("--expect", help="comma-separated file names ({v} = version); replaces the default list")
    ap.add_argument("--sums-key", type=_key_arg, help="one more SHA256SUMS key: 'ID BASE64-SPKI'")
    ap.add_argument("--manifest-key", type=_key_arg, help="manifest key instead of the built-in ones: 'ID HEX'")
    ap.add_argument("--require-signed", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--online-smoke", action="store_true", help="let bundle_smoke make its one $0 call to Anthropic")
    ap.add_argument("--work", help="scratch folder (default: a new one under ~/.cache/gw-tmp)")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if a.api != API and not local_http(a.api):
        ap.error("--api is for tests on this computer only")
    work = a.work or tempfile.mkdtemp(prefix="release-check-", dir=_scratch_root())
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rep = run(a.repo, a.tag, work, api=a.api,
              expect=[s for s in a.expect.split(",") if s] if a.expect else None,
              sums_keys=a.sums_key, manifest_keys=a.manifest_key, require_signed=a.require_signed,
              install=a.install, online_smoke=a.online_smoke)
    out = a.out or os.path.join(ROOT, "results", f"release-check-{a.tag}-{stamp}.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"repo": a.repo, "tag": a.tag, "time": stamp, "work": work, "rows": rep.rows}, f, indent=1)
    n = {k: sum(r["result"] == k for r in rep.rows) for k in ("PASS", "FAIL", "NOTE")}
    print(f"{'FAIL' if rep.failed else 'PASS'}: {n['PASS']} passed, {n['FAIL']} failed, {n['NOTE']} notes -> {out}")
    return 1 if rep.failed else 0


def _scratch_root() -> str:
    d = os.path.join(os.path.expanduser("~"), ".cache", "gw-tmp")
    os.makedirs(d, exist_ok=True)
    return d


if __name__ == "__main__":
    sys.exit(main())
