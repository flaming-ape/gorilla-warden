# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The daily check (decision B, docs/plan-onboarding-and-hub.md 9.1): the only outbound call the core makes.

Once a day the dashboard process downloads one small signed file, the manifest, from GitHub Releases. It only
downloads: the request carries no ID, version, usage or anything else about this install (a fixed User-Agent and
nothing else; no cookies). The manifest lists the releases (version, urgency, rollout %, plain-English notes,
downloads) and the current price tables.

Nothing in it is used unless its Ed25519 signature checks out against a release key built into this program
(RELEASE_KEYS). A build without a release key never makes the call at all. A manifest older than the one already
accepted is refused (no replaying old prices), and its prices replace the built-in table only if it was issued
after that table's date (gw/pricing.py TABLE_DATE), so an old download can't undo a newer build's prices.

The verified file is kept as it was downloaded, in the settings table ("manifest"); every proxy process checks
the signature again before applying its prices (apply_stored). The choice is the "updates" setting: notify ("Tell me",
the default on every system since the initech's Nov 18 decision: nothing installs on its own), auto or off ("Don't check"). Installing updates (plan 9.4) is gw/updater.py: the Linux user
install for now; on other installs auto behaves like notify.

Download "os" names: "windows" (installer), "linux-x86_64" / "linux-arm64" (the .tar.gz the one-line install
uses; gw/updater.py installs these), "macos".

Envelope (manifest.json):  {"key": "<key id>", "payload": "<base64 of the JSON below>", "sig": "<base64>"}
Payload: {"format": 1, "issued": <unix s>, "expires": <unix s>,
          "versions": [{"version": "0.6.0", "urgency": "normal"|"urgent", "rollout": 0-100, "notes": "...",
                        "downloads": [{"os": "windows", "url": "<https address>", "sha256": "<hex>"}]}],
          "prices": {"<model id>": {"provider": "anthropic", "input": 2.0, "output": 10.0, "cache_read": 0.2,
                                    "cache_write": 2.5, "min_cache_tokens": 1024, "fast_mult": 1.0}}}
"""
import asyncio
import base64
import hashlib
import json
import math
import os
import re
import time
from urllib.parse import urlparse

from . import pricing, tls

# Release signing keys (Ed25519 raw public keys, hex) by key id: the initech's, made Nov 2, 2026 on his workstation (gw-1
# signs, gw-2 is the offline spare). Only the public halves are here; the private halves stay with the initech, who signs
# each release's manifest.payload by hand with gw-release-sign.py (option A: never on GitHub). Turned on Nov 16
# (the initech: "GO", freeze checklist A9). Empty would mean the check is not in this build: no download is ever made.
RELEASE_KEYS: dict[str, str] = {
    "gw-1": "c1cc25c6743ac8074655fe91b0865cf4d05fea638850dd836519269fc1af27fc",
    "gw-2": "22c321a684d7a82d5a1c96465f88ea7ec4672ae47205bf4932f0e7b779d28c00",
}
# Test Wardens never make the call (the unit tests set GW_NO_UPDATE_CHECK; every harness that starts a Warden sets
# GW_NO_DESKTOP_ALERTS, tests/test_quiet_harness.py): no test run reaches GitHub or shows a real offer.
TEST_SWITCHES = ("GW_NO_UPDATE_CHECK", "GW_NO_DESKTOP_ALERTS")

# Where the signed file lives (1.1 item #11, docs/design-update-file-address.md). Releases published after
# GitHub's release immutability is turned on can't have their files replaced, so the file that is re-signed every
# 35 days and changed when a rollout widens lives on its own branch of the public repo. The newest release still
# carries its own copy (put on while it is a draft), which is where 0.7.x looks: it is tried when the branch's
# copy can't be had (blocked host, gone, unreadable), so a firewall that allows only github.com still updates.
MANIFEST_URL = "https://raw.githubusercontent.com/flaming-ape/gorilla-warden/update-file/manifest.json"
RELEASE_MANIFEST_URL = "https://github.com/flaming-ape/gorilla-warden/releases/latest/download/manifest.json"
# the newest release's page, where a copy that can't update itself downloads it (the banner links it; initech, Nov 19)
RELEASE_PAGE = RELEASE_MANIFEST_URL.rsplit("/download/", 1)[0]


def addresses(url: str | None = None) -> tuple[str, ...]:
    """The addresses to try, in order: a mirror set in the settings file ([updates] url) alone; otherwise the
    branch copy, then the newest release's copy."""
    if url and url != MANIFEST_URL:
        return (url,)
    return tuple(dict.fromkeys((MANIFEST_URL, RELEASE_MANIFEST_URL)))   # (a proof build sets both alike)
CHOICES = ("auto", "notify", "off")
EVERY_S = 86400
MAX_BYTES = 512 * 1024
TIMEOUT_S = 30
MAX_PACKAGE_BYTES = 400 * 1024 * 1024     # a release archive (the Linux one is about 60 MB)
DOWNLOAD_TIMEOUT_S = 1800
USER_AGENT = "gorilla-warden"          # the same for every install: nothing about this one
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]{0,99}$")
_VERSION = re.compile(r"^\d{1,4}(\.\d{1,4}){1,3}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
PROVIDERS = tuple(sorted({p.provider for p in pricing.PRICES.values()}))   # the providers the table knows
SKEW_S = 86400                       # a file "issued" further ahead than this is a signing mistake: refused


class ManifestError(ValueError):
    """A manifest that can't be used, in plain English (shown on the dashboard). `advanced`: the technical detail,
    shown only on a small "Advanced" line under it (the initech's standing order, Nov 18)."""

    def __init__(self, message: str, advanced: str | None = None):
        super().__init__(message)
        self.advanced = advanced


def verify(raw: bytes | str, keys: dict[str, str] | None = None) -> dict:
    """The manifest's payload if its signature checks out against a built-in key and every field is sane."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    keys = RELEASE_KEYS if keys is None else keys
    try:
        # exactly UTF-8 without a BOM: the envelope isn't signed, and the stored copy must read back the same
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        if text.startswith("\ufeff"):
            raise ValueError
        env = json.loads(text)
        kid, payload, sig = env["key"], base64.b64decode(env["payload"], validate=True), \
            base64.b64decode(env["sig"], validate=True)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):   # UnicodeDecodeError is a ValueError;
        raise ManifestError("the update file isn't in the expected form") from None   # Recursion: nested 100,000 deep
    if not isinstance(kid, str) or kid not in keys:
        raise ManifestError("the update file is signed with a key this version doesn't know")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[kid])).verify(sig, payload)
    except (InvalidSignature, ValueError):
        raise ManifestError("the update file's signature doesn't match: it was changed or isn't ours") from None
    try:
        p = json.loads(payload)
    except (ValueError, RecursionError):
        raise ManifestError("the update file isn't in the expected form") from None
    try:
        return _check(p)
    except ManifestError:
        raise
    except Exception:          # anything odd in a signed file (a 400-digit number, ...) is just "not valid"
        raise ManifestError("the update file is signed but its contents aren't valid") from None


def _num(v, lo: float, hi: float) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi
    except OverflowError:      # an int too big for a float
        return False


TICKET = re.compile(r"cs-[0-9]{1,7}")    # a support ticket a release fixes (customer service's numbering)


def _check(p) -> dict:
    bad = ManifestError("the update file is signed but its contents aren't valid")
    if not isinstance(p, dict) or p.get("format") != 1:
        raise bad
    if not (_num(p.get("issued"), 0, 1e11) and _num(p.get("expires"), 0, 1e11)) or p["expires"] <= p["issued"]:
        raise bad
    vs, prices = p.get("versions", []), p.get("prices", {})
    if not isinstance(vs, list) or not isinstance(prices, dict):
        raise bad
    for v in vs:
        if not (isinstance(v, dict) and isinstance(v.get("version"), str) and _VERSION.fullmatch(v["version"])
                and v.get("urgency", "normal") in ("normal", "urgent") and _num(v.get("rollout", 100), 0, 100)
                and isinstance(v.get("notes", ""), str) and len(v.get("notes", "")) <= 20000
                and isinstance(v.get("downloads", []), list)):
            raise bad
        fx = v.get("fixed", [])
        if not (isinstance(fx, list) and len(fx) <= 500 and all(isinstance(t, str) and TICKET.fullmatch(t) for t in fx)):
            raise bad
        for d in v.get("downloads", []):
            if not (isinstance(d, dict) and isinstance(d.get("os"), str) and isinstance(d.get("url"), str)
                    and urlparse(d["url"]).scheme == "https" and isinstance(d.get("sha256"), str)
                    and _SHA.fullmatch(d["sha256"])):
                raise bad
    for model, row in prices.items():
        if not (_MODEL.fullmatch(model) and isinstance(row, dict) and row.get("provider") in PROVIDERS
                and set(row) <= {"provider", "input", "output", "cache_read", "cache_write", "min_cache_tokens",
                                 "fast_mult", "long_from", "long_mult"}
                and all(_num(row.get(k), 0, 10000) for k in ("input", "output", "cache_read", "cache_write"))
                and row["input"] > 0 and row["output"] > 0     # a zero price would switch dollar caps off
                and isinstance(row.get("min_cache_tokens", 0), int) and _num(row.get("min_cache_tokens", 0), 0, 10**6)
                and _num(row.get("fast_mult", 1.0), 1, 10)
                and isinstance(row.get("long_from", 0), int) and _num(row.get("long_from", 0), 0, 10**8)
                and _num(row.get("long_mult", 1.0), 1, 10)):
            raise bad
    return p


def prices_from(p: dict) -> dict[str, pricing.Price]:
    def row(m, r):
        # a table without the long-prompt card keeps the built-in one (tables from before it existed)
        old = pricing.PRICES.get(m)
        return pricing.Price(r["provider"], float(r["input"]), float(r["output"]), float(r["cache_read"]),
                             float(r["cache_write"]), int(r.get("min_cache_tokens", 0)), True,
                             float(r.get("fast_mult", 1.0)), int(r.get("long_from", old.long_from if old else 0)),
                             float(r.get("long_mult", old.long_mult if old else 1.0)),
                             # the signed table has no Fast-mode multiple (older builds refuse unknown keys): built-in
                             old.priority_mult if old else pricing.PRIORITY_MULT)
    return {m: row(m, r) for m, r in p.get("prices", {}).items()}


# ------------------------------------------------------------ versions
def _vt(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def version_path() -> str:
    """Where this install's VERSION file is: the bundle's own folder (PyInstaller's sys._MEIPASS, where
    packaging/build_bundle.py puts it), or the top of an unpacked source zip (packaging/make_zip.py)."""
    import sys
    if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        return os.path.join(sys._MEIPASS, "VERSION")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION")


def current_version() -> str | None:
    """This install's version: the VERSION file's first word ("0.5.0 (abc1234)" -> "0.5.0"); None in a source
    checkout (no VERSION file)."""
    try:
        with open(version_path()) as f:
            v = f.read().split()[0]
        return v if _VERSION.fullmatch(v) else None
    except (OSError, IndexError):
        return None


def in_rollout(warden_id: str, version: str, rollout: float) -> bool:
    """Plan 9.3: each Warden works out for itself whether it's in a release's slice; nobody is told."""
    h = int.from_bytes(hashlib.sha256(f"{warden_id}:{version}".encode()).digest()[:8], "big")
    return h / 2**64 * 100 < rollout


def offer(p: dict, current: str | None, warden_id: str) -> dict | None:
    """The newest release above this one whose rollout includes this Warden (urgent ones always do)."""
    if not current or not _VERSION.fullmatch(current):   # (e.g. Windows' installer folder name "base")
        return None
    best = None
    for v in p.get("versions", []):
        if _vt(v["version"]) <= _vt(current):
            continue
        if v.get("urgency") != "urgent" and not in_rollout(warden_id, v["version"], v.get("rollout", 100)):
            continue
        if best is None or _vt(v["version"]) > _vt(best["version"]):
            best = v
    return None if best is None else {"version": best["version"], "urgency": best.get("urgency", "normal"),
                                      "notes": best.get("notes", "")}


# ------------------------------------------------------------ stored manifest
def accept(reg, raw: bytes, now: float | None = None, keys=None) -> dict:
    """Verify a downloaded manifest and keep it if it's newer than the one kept. Raises ManifestError."""
    p = verify(raw, keys)
    now = time.time() if now is None else now
    if p["expires"] < now:
        raise ManifestError("the update file has expired (an old copy was served)")
    if p["issued"] > now + SKEW_S:   # accepted, it would make every later file look "older"
        raise ManifestError("the update file is dated in the future; check this computer's clock")
    old = stored(reg, keys)
    # a kept file dated ahead (by up to SKEW_S) counts as issued when it was taken: it mustn't block correct
    # files, signed a little before they're fetched, for a day
    if old and min(old["issued"], _num_setting(reg, "manifest_at", old["issued"])) > p["issued"]:
        raise ManifestError("the update file is older than the one already here (an old copy was served)")
    reg.set_setting("manifest", raw.decode("utf-8") if isinstance(raw, bytes) else raw)   # verify() read it so
    reg.set_setting("manifest_at", str(now))
    return p


def _num_setting(reg, name: str, default: float) -> float:
    try:
        return float(reg.get_setting(name) or default)
    except ValueError:
        return default


def stored(reg, keys=None) -> dict | None:
    raw = reg.get_setting("manifest")
    if not raw:
        return None
    try:
        return verify(raw, keys)
    except ManifestError:
        return None


_applied: list = [None]      # (stored text, keys) last applied in this process


def apply_stored(reg, keys=None) -> int:
    """Use the kept manifest's prices in this process (signature checked again here). Prices from a manifest
    issued before the built-in table's date are ignored. A kept file's prices stay in use after it expires
    (expiry only stops an old copy being accepted): they're still the newest prices this install has, and the
    choice "Don't check" keeps them too. Returns how many models it priced."""
    raw = reg.get_setting("manifest") if reg is not None else None
    state = (raw, tuple(sorted((RELEASE_KEYS if keys is None else keys).items())))
    if state == _applied[0]:
        return len(pricing.overrides())
    p = None
    if raw:
        try:
            p = verify(raw, keys)
        except ManifestError:
            p = None
    if p is None or p["issued"] <= pricing.TABLE_DATE:
        pricing.set_overrides({})
    else:
        pricing.set_overrides(prices_from(p), p["issued"])
    _applied[0] = state
    return len(pricing.overrides())


# ------------------------------------------------------------ the check
def choice(reg, default: str = "notify") -> str:
    c = reg.get_setting("updates") if reg is not None else None
    return c if c in CHOICES else default


def available(keys=None) -> bool:
    return bool(RELEASE_KEYS if keys is None else keys)


def test_instance() -> bool:
    """A test Warden (TEST_SWITCHES): the daily download is skipped; everything else works as installed."""
    return any(os.environ.get(k) for k in TEST_SWITCHES)


def allowed_url(url: str, local: bool = True) -> bool:
    """https; plain http only to this computer and only with local (the configured address, tests)."""
    u = urlparse(url)
    return u.scheme == "https" or (local and u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"))


async def fetch(session, url: str, max_bytes: int = MAX_BYTES, out=None, proxy: str | None = None) -> bytes:
    """One plain GET: a fixed User-Agent, no cookies, no query added. Redirects (GitHub sends release files to its
    download host) are followed by hand, each hop checked before it's requested: https only. With `out` (a binary
    file), the body is written there instead of returned (release archives, gw/updater.py). `proxy`: [server]
    outbound_proxy, for each hop."""
    import aiohttp
    from yarl import URL
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S if out is None else DOWNLOAD_TIMEOUT_S)
    # a redirect may go to plain http on this computer only if the start did: an https server can't point the
    # check at local services
    local = urlparse(url).scheme == "http"
    for _ in range(6):
        if not allowed_url(url, local):
            raise ManifestError("the update address must start with https:// (a redirect too)")
        async with session.get(url, headers={"User-Agent": USER_AGENT}, allow_redirects=False,
                               timeout=timeout, proxy=tls.proxy_for(url, proxy)) as r:
            if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = str(r.url.join(URL(r.headers["Location"])))
                continue
            if r.status != 200:
                # plain words first, the number only on the Advanced line (the initech's Windows check, Nov 21: "404")
                raise ManifestError("no update information was found" if r.status == 404 else
                                    "the update server didn't answer as expected",
                                    f"the update server answered HTTP {r.status}")
            data, n = b"", 0
            while chunk := await r.content.read(64 * 1024):
                n += len(chunk)
                if n > max_bytes:
                    raise ManifestError("the update file is larger than expected")
                if out is None:
                    data += chunk
                else:
                    out.write(chunk)
            return data
    raise ManifestError("the update address redirected too many times")


async def download(url: str, path: str, sha256: str, max_bytes: int = MAX_PACKAGE_BYTES,
                   proxy: str | None = None) -> None:
    """Download a release file named in the signed manifest to `path` and check its SHA-256 against the
    manifest's (the manifest's signature covers it). Raises ManifestError; a refused file is deleted."""
    import aiohttp
    h = hashlib.sha256()

    class Out:
        def __init__(self, f):
            self.f = f

        def write(self, b):
            h.update(b)
            self.f.write(b)
    try:
        with open(path, "wb") as f:
            # bytes as sent: a server answering with Content-Encoding: gzip mustn't change what's hashed
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls.client_context()),
                                         cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False) as s:
                await fetch(s, url, max_bytes, Out(f), proxy)
        if h.hexdigest() != sha256:
            raise ManifestError("the downloaded update doesn't match the signed list: it was changed or damaged")
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise


async def fetch_list(url: str | None = None, proxy: str | None = None, keys=None) -> bytes:
    """The signed release list, as the daily check gets it (the root step of Update now on a Linux system install,
    gw/sysupdate.py, gets it this way too, from the built-in addresses). Each address of addresses(url) in turn;
    the first whose file is signed with a built-in key wins. If none, the first address's failure is raised."""
    import aiohttp
    first, urls = None, addresses(url)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls.client_context()),
                                     cookie_jar=aiohttp.DummyCookieJar()) as s:
        if len(urls) == 1:                 # a mirror: its file is checked by the caller, as before
            return await fetch(s, urls[0], proxy=proxy)
        for u in urls:
            try:
                raw = await fetch(s, u, proxy=proxy)
                verify(raw, keys)
                return raw
            except (ManifestError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                first = first or e
    raise first


async def check_once(reg, url: str, keys=None, now: float | None = None, proxy: str | None = None) -> dict:
    """Download, verify, keep. Records the outcome in the "updates_status" setting and returns it."""
    import aiohttp
    now = time.time() if now is None else now
    st = status(reg)
    st["last_try"] = now
    try:
        raw = await fetch_list(url, proxy=proxy, keys=keys)
        accept(reg, raw, now, keys)
        st.update(last_ok=now, error=None, error_advanced=None)
    except ManifestError as e:
        st.update(error=str(e), error_advanced=e.advanced)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        st.update(error="couldn't reach the update server", error_advanced=type(e).__name__)
    except Exception as e:     # still recorded, so a surprise waits a day like any failure
        st.update(error="the update file couldn't be used", error_advanced=type(e).__name__)
    reg.set_setting("updates_status", json.dumps(st))
    return st


def status(reg) -> dict:
    try:
        st = json.loads(reg.get_setting("updates_status") or "{}")
        return st if isinstance(st, dict) else {}
    except ValueError:
        return {}


def due(reg, now: float, every_s: float = EVERY_S) -> bool:
    last = status(reg).get("last_try")
    return not _num(last, 0, now) or now - last >= every_s


def summary(reg, warden_id: str, default: str = "notify", keys=None) -> dict:
    """What the dashboard shows: the choice, whether the check is in this build, its last outcome, the offer."""
    p = stored(reg, keys)
    st = status(reg)
    old = re.fullmatch(r"the update server answered (\d+)", st.get("error") or "")
    if old:          # saved by an earlier version: shown in today's words until the next check replaces it
        st.update(error="no update information was found" if old[1] == "404" else "the update server didn't answer as expected",
                  error_advanced=f"the update server answered HTTP {old[1]}")
    return {"available": available(keys), "choice": choice(reg, default), "last_ok": st.get("last_ok"),
            "last_try": st.get("last_try"), "error": st.get("error"),
            "error_advanced": st.get("error_advanced"), "installs": False,
            # an expired list still prices (apply_stored) but offers nothing, like gw/updater.py pick()
            "offer": offer(p, current_version(), warden_id) if p and p["expires"] >= time.time() else None,
            "prices": len(prices_from(p)) if p and p["issued"] > pricing.TABLE_DATE else 0,
            "prices_issued": p["issued"] if p else None, "release_page": RELEASE_PAGE}
