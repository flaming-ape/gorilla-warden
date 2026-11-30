# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The opt-in content log (plan D2): off by default, so Gorilla Warden stores numbers only (tokens, cost, time,
status, rules). Switched on with [server] content_log_dir, it saves each request body (the conversation text;
never headers, and a remote MCP server's credentials in the body hidden, its address cut to the scheme and host, so
never a key; anywhere else in the text, whatever looks like a key is hidden too: see KEY_PATTERNS) as one file,
readable only by this user, and deletes files older than content_log_days in the hourly housekeeping. Only files
it wrote itself (by their name) are ever deleted: the folder may hold other files."""
import json
import os
import re
import time
from urllib.parse import urlsplit

from .store import private_path

# Windows: what each content file and a folder made for them get (audit F-007: files took the folder's
# permissions, so in a folder such as C:\gwlogs every user of the computer could read them): nothing inherited;
# SYSTEM, Administrators and the owner (the account Gorilla Warden runs as) only. Linux/macOS: 0600 / 0700
PRIVATE_SDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
FILE_SDDL = "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)"      # the same for a file (nothing to pass on)

NAME = re.compile(r"^[A-Za-z0-9_.-]{0,80}-\d+\.\d{3}\.json$")


def write(folder: str, job: str, raw: bytes, now: float | None = None) -> str:
    if not os.path.isdir(folder):
        if os.name == "nt":
            from .service import make_locked_dir
            make_locked_dir(folder, PRIVATE_SDDL)
        else:
            os.makedirs(folder, exist_ok=True)
            private_path(folder, 0o700)    # a folder it makes; an existing one keeps its permissions
    job = re.sub(r'[^A-Za-z0-9_.-]', '_', job)[:80].lstrip('.')
    ms = round((time.time() if now is None else now) * 1000)
    raw = _hide_credentials(raw)
    for i in range(1000):   # two requests of a job (every job-less one is "-") in the same millisecond: the next
        path = os.path.join(folder, f"{job}-{(ms + i) / 1000:.3f}.json")    # one, never over the first (O_TRUNC was)
        try:
            fd = _create(path)
            break
        except FileExistsError:
            if i == 999:
                raise
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    return path


def _create(path: str) -> int:
    """A new file only this account (and, on Windows, SYSTEM and Administrators) can read, whatever the folder's
    permissions; FileExistsError if it's there already."""
    if os.name == "nt":
        from .service import create_locked_file
        return create_locked_file(path, FILE_SDDL)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)


# credentials a request body can carry for a remote MCP server: Anthropic's mcp_servers[].authorization_token and
# OpenAI's MCP tool ({"type": "mcp", "authorization": ..., "headers": {"Authorization": ...}})
_SECRET_FIELDS = {"mcp_servers": ("authorization_token",), "tools": ("authorization", "headers")}
# ... and in the server's address: many hosted MCP servers put the key in the path (.../mcp/s/<secret>/mcp), the
# query (?api_key=<secret>) or a user:password before the host
_URL_FIELDS = {"mcp_servers": ("url",), "tools": ("server_url",)}
HIDDEN = "[hidden by Gorilla Warden]"
TOO_DEEP = json.dumps({"gorilla_warden": "request body nested too deeply to check for credentials: not saved"}).encode()


def _hide_url(url):
    """Only the scheme and host of an address with anything after them; the address itself if there's nothing."""
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
    except (TypeError, ValueError):
        return HIDDEN
    if u.path in ("", "/") and not (u.query or u.fragment or u.username or u.password or "@" in u.netloc):
        return url
    if not u.scheme or not host:
        return HIDDEN
    host = f"[{host}]" if ":" in host else host
    return f"{u.scheme}://{host}{port}/{HIDDEN}"


# Key-like text anywhere in the body's strings (message text, tool-call arguments, tool results, system prompts;
# audit HAL-008). Narrower than proxy.KEY_LIKE on purpose: a whole conversation passes through here, so base64
# (images, files), hex digests (sha256, commit ids) and long code names must stay readable. Each pattern hides
# only the secret part (the label, URL scheme and private-key frame stay).
_DIGIT_OR_UPPER = r"(?=[A-Za-z0-9_\-]*[0-9A-Z])"
_SECRET_LABEL = r"(?:password|passwd|pwd|passphrase|secret|client[-_]?secret|secret[-_]?key)"
_KEY_LABEL = (r"(?:api[-_]?key|x[-_]api[-_]key|apikey|access[-_]?token|refresh[-_]?token|id[-_]?token|auth[-_]?token|"
              r"bearer[-_]?token|token|key|authorization)")
KEY_PATTERNS = [
    # -----BEGIN ... PRIVATE KEY----- blocks: the body between the frame lines
    re.compile(r"(?P<pre>-----BEGIN [A-Z ]*PRIVATE KEY-----)[\s\S]*?(?P<post>-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    # user:password@host in an address: the password
    re.compile(r"(?i)(?P<pre>(?<![a-z0-9+.\-])[a-z][a-z0-9+.\-]{0,30}://[^/\s:@]{1,256}:)[^/\s@]{1,256}(?P<post>@)"),
    # Bearer <token> (also Basic/Token)
    re.compile(r"(?P<pre>\b(?:[Bb]earer|BEARER|Basic|Token)\s+)[A-Za-z0-9._~+/=\-]{12,}"),
    # password = x, "secret": "x", PASSWORD:x, db_password=... (any value of 4+ characters not followed by "(";
    # no ":" or "=" in it, as below).
    # The label starts after anything but a letter or digit (db_password), never a scan back over a prefix: that
    # was quadratic on long runs such as ab-ab-ab-...
    re.compile(r"(?i)(?P<pre>(?<![a-z0-9])" + _SECRET_LABEL + r"[\"']?\s*[:=]\s*[\"']?)"
               r"[^\s\"',;&()=:]{4,4096}+(?!\()"),
    # api_key=..., "token": "...", key: ... ; only a value that could be a key: 12+ characters, a digit or a capital.
    # A value never holds ":" or "=" (base64 padding stays visible): a label can't sit inside another label's value,
    # so a body of key:key:key:... is read once, not once per label
    re.compile(r"(?i)(?P<pre>(?<![a-z0-9])" + _KEY_LABEL + r"[\"']?\s*[:=]\s*[\"']?)"
               r"(?-i:(?=[^\s\"',;&()=:]{0,4095}?[0-9A-Z]))[^\s\"',;&()=:]{12,4096}+(?!\()"),
    # prefixed keys: sk-ant-..., sk-proj-..., gw-..., ghp_..., xai-..., hf_..., with 16+ characters after the
    # prefix including a digit or a capital (lower-case names such as gw-builder-shift-report stay)
    re.compile(r"(?<![\w\-+/.])(?:sk|rk|gw|fake|xai|ghp|gho|ghs|ghu|github_pat|glpat|xox[abpr]|gsk|nvapi|pplx|hf|r8)"
               r"[-_]" + _DIGIT_OR_UPPER + r"[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?<![\w+/])(?:(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_\-]{30,})(?![\w])"),       # AWS, Google
    re.compile(r"(?<![\w\-.])eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]*"),         # a JWT
]


# Speed (the patterns run in the request path, over whole conversations): each pattern starts with a look-behind
# or a set of letters, so Python's re tries it at every position, ~130 ms per MB of body for all 8. So each one runs
# only where it could match. Patterns 0, 1, 6, 7 run only on a string holding their literal text (1: "://" and "@").
# Patterns 2-5 find their anchor first with a literal-led search (fast), then try the pattern only at the few
# positions a match could start from (at most `back` characters before an anchor), in order, as sub() would: the
# same result, as tests/test_contentlog_keys.py checks. The case-insensitive labels (3, 4) are found in text.lower():
# re's IGNORECASE also matches these four non-ASCII letters to ASCII ones, which lower() doesn't, so a string holding
# one takes the full pattern; lower() keeps every other string's length (U+0130 is the only letter it lengthens).
_FOLD_EXTRA = ("\u0130", "\u0131", "\u017f", "\u212a")      # İ ı ſ K (Kelvin)
_SEP = r"[\"']?\s*[:=]"
_PREFIXES = ("sk", "rk", "gw", "fake", "xai", "ghp", "gho", "ghs", "ghu", "github_pat", "glpat", "xoxa", "xoxb", "xoxp",
             "xoxr", "gsk", "nvapi", "pplx", "hf", "r8")


def _prefix_anchor(sep: str):
    """Each `sep` (a one-character search) after a key prefix; look-behinds of one length each, as re requires."""
    by_len = {}
    for p in _PREFIXES:
        by_len.setdefault(len(p), []).append(re.escape(p + sep))
    return re.compile(re.escape(sep) + "(?:" + "|".join("(?<=" + "|".join(v) + ")" for v in by_len.values()) + ")")


# pattern index: (anchors, how far before an anchor a match can start, anchors found in text.lower())
_ANCHORS = {
    2: ([re.compile(x + r"\s") for x in ("earer", "EARER", "Basic", "Token")], 1, False),      # [Bb]earer, BEARER
    3: ([re.compile(x + _SEP) for x in (r"pass(?:word|wd|phrase)", "pwd", r"secret(?:[-_]?key)?")], 7, True),
    4: ([re.compile(x + _SEP) for x in ("key", "token", "authorization")], 8, True),     # refresh_token: 8
    5: ([_prefix_anchor("-"), _prefix_anchor("_")], 10, False),                           # github_pat: 10
}
_LITERALS = {           # every literal text in the tuple's list must be there (any one of an inner tuple)
    0: ["PRIVATE KEY-----"], 1: ["://", "@"], 6: [("AKIA", "ASIA", "AIza")], 7: ["eyJ"]}


def _holds(text: str, need: list) -> bool:
    return all(any(x in text for x in n) if isinstance(n, tuple) else n in text for n in need)


def _lower(text: str):
    if not text.isascii() and any(c in text for c in _FOLD_EXTRA):
        return None
    return text.lower()


def _hide_match(m) -> str:
    return (m.groupdict().get("pre") or "") + HIDDEN + (m.groupdict().get("post") or "")


def _sub_near(pat, text: str, anchors: list, back: int) -> str:
    """pat.sub(_hide_match, text) when every match starts at most `back` characters before an anchor position."""
    out, last = [], 0
    for pos in sorted({p for a in anchors for p in range(max(a - back, 0), a + 1)}):
        if pos < last:
            continue
        m = pat.match(text, pos)       # look-behinds still see the text before pos
        if m:
            out += [text[last:m.start()], _hide_match(m)]
            last = m.end()
    return "".join(out) + text[last:] if out else text


def hide_keys(text: str) -> str:
    """`text` with every key-like part replaced by HIDDEN (labels, URL schemes and the private-key frame kept)."""
    low = _lower(text)
    for i, pat in enumerate(KEY_PATTERNS):
        if i in _ANCHORS:
            finds, back, folded = _ANCHORS[i]
            if folded and low is None:
                new = pat.sub(_hide_match, text)
            else:
                anchors = [m.start() for f in finds for m in f.finditer(low if folded else text)]
                if not anchors:
                    continue
                new = _sub_near(pat, text, anchors, back)
        elif _holds(text, _LITERALS[i]):
            new = pat.sub(_hide_match, text)
        else:
            continue
        if new != text:     # the later patterns read the text as it now is
            text, low = new, _lower(new)
    return text


def _hide_in(value, changed: list):
    """`value` (parsed JSON) with hide_keys applied to every string, keys of objects included; changed gets an
    entry when anything was hidden."""
    if isinstance(value, str):
        new = hide_keys(value)
        if new != value:
            changed.append(True)
        return new
    if isinstance(value, list):
        return [_hide_in(v, changed) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(v, str) and v and _SECRET_NAME.fullmatch(k):   # {"password": "x"}, {"api_key": "..."}
                out[_hide_in(k, changed)] = HIDDEN
                changed.append(True)
            else:
                out[_hide_in(k, changed)] = _hide_in(v, changed)
        return out
    return value


# an object member whose name says it holds a secret: its whole string value is hidden. Not bare "key" or "token"
# names (OpenAI's prompt_cache_key, a cache "key", "max_tokens" are no secrets)
_SECRET_NAME = re.compile(r"(?i)(?:[a-z0-9]+[-_])*(?:" + _SECRET_LABEL + r"|api[-_]?key|x[-_]api[-_]key|apikey|"
                          r"access[-_]?token|refresh[-_]?token|id[-_]?token|auth[-_]?token|bearer[-_]?token|"
                          r"authorization)")


def _hide_credentials(raw: bytes) -> bytes:
    dup = []

    def pairs(kv):      # a name sent twice: the parsed body keeps the last one, the raw bytes both
        if len({k for k, _ in kv}) != len(kv):
            dup.append(True)
        return dict(kv)
    try:
        body = json.loads(raw, object_pairs_hook=pairs)
    except ValueError:
        return raw
    except RecursionError:  # nested too deep to check here though the proxy could read it: a note, never the bytes
        return TOO_DEEP
    if not isinstance(body, dict):
        return raw
    hidden = False
    for list_key, names in _SECRET_FIELDS.items():
        items = body.get(list_key)
        for item in items if isinstance(items, list) else ():
            for f in names:
                if isinstance(item, dict) and item.get(f) is not None:
                    item[f] = HIDDEN
                    hidden = True
    for list_key, names in _URL_FIELDS.items():
        items = body.get(list_key)
        for item in items if isinstance(items, list) else ():
            for f in names:
                if isinstance(item, dict) and item.get(f) is not None:
                    new = _hide_url(item[f]) if isinstance(item[f], str) else HIDDEN
                    if new != item[f]:
                        item[f] = new
                        hidden = True
    # with a repeated name, saved as parsed (what the provider is sent): {"mcp_servers": [{token}], "mcp_servers": []}
    # kept the token in the raw bytes, unseen by the check above
    changed = []
    try:
        body = _hide_in(body, changed)
    except RecursionError:
        return TOO_DEEP
    if not (hidden or dup or changed):
        return raw
    try:
        return json.dumps(body).encode()
    except RecursionError:  # was a Warden 500 for the request (only with the content log on)
        return TOO_DEEP


def prune(folder: str | None, days: float, now: float | None = None, everything: bool = False) -> int:
    """Delete this log's files older than `days` (0 = keep them), or all of them (`everything`: the dashboard's
    Delete all history now). Returns the number deleted."""
    if not folder or (days <= 0 and not everything) or not os.path.isdir(folder):
        return 0
    cut = float("inf") if everything else (time.time() if now is None else now) - days * 86400
    n = 0
    with os.scandir(folder) as it:
        for e in it:
            try:
                if NAME.match(e.name) and e.is_file(follow_symlinks=False) and e.stat().st_mtime < cut:
                    os.remove(e.path)
                    n += 1
            except OSError:   # gone already, or not ours to delete
                pass
    return n
