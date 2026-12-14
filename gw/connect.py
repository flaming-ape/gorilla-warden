# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Connect agents on this computer to Gorilla Warden, and disconnect them again (onboarding O1, plan section 4).

Each agent's own settings come first; the user's environment variables are the fallback (the table of
programs is gw/providers/clients.py; this module knows only file formats):

  claude-code   ~/.claude/settings.json  env.ANTHROPIC_BASE_URL       (CLAUDE_CONFIG_DIR moves the folder)
  codex         ~/.codex/config.toml     openai_base_url (top level)  (CODEX_HOME moves the folder; checked with
                                         the real Codex CLI: one line, its own login and key keep working)
  python-apps   ANTHROPIC_BASE_URL and OPENAI_BASE_URL for programs that read them (the Anthropic and OpenAI SDKs):
                Linux ~/.config/environment.d/60-gorilla-warden.conf plus a marked block in the file bash reads
                at login (as on macOS below; Fedora and RHEL have a ~/.bash_profile, so bash never reads ~/.profile);
                Windows the user's environment in the registry plus a "settings changed" broadcast;
                macOS a marked block in ~/.zshenv (zsh, the default shell, reads it in every shell) and in the
                file bash reads at login (~/.bash_profile, else ~/.bash_login, else ~/.profile; a new
                ~/.bash_profile would hide an existing ~/.profile, so none is created). Programs started from
                Finder or the Dock don't read shell files and keep calling the provider directly

Every agent gets its own address, http://127.0.0.1:<port>/a/default/<agent>: its own sign-in or key passes
through, so nothing is stored and no key is written into any file.

Rules (#20e and section 4 "Backups and undo"):
- a file that can't be read as JSON / TOML is never touched (plain-English error instead);
- before any change the file is copied to <state>/backups/<time>/ with a manifest of what changed;
- Disconnect removes only what Gorilla Warden added. If the user changed that setting since, it is left alone and
  reported; their other edits are always kept. A whole old file is never copied back over a newer one;
- addresses written in a program's code are never edited.

Pure file work, no network, no admin rights: the Linux service (a user service) calls it directly; on Windows the
service runs as SYSTEM, so the tray program (the signed-in user) does the work. CLI:
  python -m gw.connect status | connect <agent> [--port N] | disconnect <agent>|--all [--every-user] [--state-dir DIR]
"""
import argparse
import contextlib
import copy
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

from .providers.clients import CLIENTS as AGENTS   # the programs and their settings (one entry each)
COMMENT = "# added by Gorilla Warden; Disconnect in Gorilla Warden removes it"
BLOCK_START, BLOCK_END = "# >>> Gorilla Warden >>>", "# <<< Gorilla Warden <<<"


class ConnectError(Exception):
    """Plain-English reason nothing was changed."""


def address(agent: str, port: int = 8790, tenant: str = "default") -> str:
    return f"http://127.0.0.1:{port}/a/{tenant}/{agent}"


def values_for(kind: str, agent: str, port: int = 8790, tenant: str = "default") -> dict:
    """setting name -> what it gets: the agent's address plus the program's suffix (OpenAI-format clients: /v1)."""
    a, spec = address(agent, port, tenant), AGENTS[kind]
    if spec["format"] == "env":
        return {n: a + suf for n, suf in spec["vars"].items()}
    return {spec["keys"][-1]: a + spec["suffix"]}


# ------------------------------------------------------------------ where things are
class Env:
    """The places one user's settings live. Tests pass a fake home, environment, platform and registry."""

    def __init__(self, home=None, environ=None, plat=None, registry=None):
        self.home = home or os.path.expanduser("~")
        self.environ = os.environ if environ is None else environ
        self.plat = plat or ("windows" if os.name == "nt" else sys.platform)
        self.registry = registry if registry is not None else (WinRegistry() if self.plat == "windows" else None)

    def settings_file(self, kind):
        spec = AGENTS[kind]
        return os.path.join(self.environ.get(spec["dir_env"]) or os.path.join(self.home, spec["dir"]), spec["file"])

    def environment_d(self):
        return os.path.join(self.environ.get("XDG_CONFIG_HOME") or os.path.join(self.home, ".config"),
                            "environment.d", "60-gorilla-warden.conf")

    def profile(self):
        """The first login file bash reads (its own order), else ~/.profile: a new ~/.bash_profile would hide an
        existing ~/.profile, so none is created."""
        return next((os.path.join(self.home, n) for n in (".bash_profile", ".bash_login", ".profile")
                     if os.path.lexists(os.path.join(self.home, n))), os.path.join(self.home, ".profile"))

    def mac_profiles(self):
        """macOS: zsh's ~/.zshenv, and bash's login file (profile()). ~/.zshenv even when ZDOTDIR is set here: it is
        usually set inside ~/.zshenv, and zsh then never reads $ZDOTDIR/.zshenv. One file reached by both names
        (dotfile links) is listed once."""
        zsh, bash = os.path.join(self.home, ".zshenv"), self.profile()
        return [zsh] if os.path.realpath(zsh) == os.path.realpath(bash) else [zsh, bash]

    def zsh_later(self):
        """zsh's files read after ~/.zshenv in a Terminal window; an address set there wins over ours."""
        d = self.environ.get("ZDOTDIR") or self.home
        return [os.path.join(d, n) for n in (".zprofile", ".zshrc", ".zlogin")]


def _which(name, env: Env):
    return shutil.which(name, path=env.environ.get("PATH"))


def _is_here(url, port: int) -> bool:
    """True if url is this computer's Warden proxy (127.0.0.1, localhost or ::1 on its port)."""
    try:
        u = urlsplit(str(url or "").strip())
        return u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost", "::1") and u.port == port
    except ValueError:
        return False


def offered(kind, env: Env) -> bool:
    return env.plat in AGENTS[kind].get("platforms", [env.plat])


def _yaml_unset(v):
    return v is None or str(v).strip() in ("", "~", "null", "Null", "NULL")


def _dotenv_has(path, name) -> bool:
    """Whether a dotenv file sets name (only the name is looked at; values are never read out)."""
    if not os.path.exists(path):
        return False
    try:
        text = _read_text(path)
    except ConnectError:
        return True                     # can't tell: assume it might
    rx = re.compile(r"^\s*(?:export\s+)?" + re.escape(name) + r"\s*=\s*\S")
    return any(rx.match(l) for l in text.splitlines())


def forward_target(kind, env: Env, port: int = 8790) -> str:
    """For a program that sends to its own endpoint (spec "forward"): the address Gorilla Warden must forward its
    agent to (an OpenAI-format base, without /v1). ConnectError, in plain English, if this setup can't be connected
    automatically (the spec says which provider setting uses the address, and what else would override it)."""
    spec = AGENTS[kind]
    fw, label = spec["forward"], spec["label"]
    path = env.settings_file(kind)
    m = read_yaml_section(path, spec["keys"][0])
    if not m:
        raise ConnectError(f"{label} isn't set up yet ({path} has no {spec['keys'][0]} settings). Run its own "
                           "setup first, then connect it here.")
    by_hand = ("To use it with Gorilla Warden, give it an agent token instead: see the lines on an API-key agent's "
               "connect page.")
    provider = "auto" if _yaml_unset(m.get("provider")) else m["provider"]
    if provider != fw["provider"]:
        raise ConnectError(f"{label} uses the provider \"{provider}\". Gorilla Warden connects it automatically "
                           f"only when it sends to {fw['what']}. " + by_hand)
    for k, ok in fw["unchanged"].items():
        if not _yaml_unset(m.get(k)) and m.get(k) != ok:
            raise ConnectError(f"{label}'s {spec['keys'][0]}.{k} setting is one Gorilla Warden doesn't change. "
                               + by_hand)
    home = os.path.dirname(path)
    if env.environ.get(fw["env"], "").strip() or _dotenv_has(os.path.join(home, fw["dotenv"]), fw["env"]):
        raise ConnectError(f"{label}'s address is set by {fw['env']} (its environment or {fw['dotenv']} file), "
                           "which overrides its settings file. " + by_hand)
    url = "" if _yaml_unset(m.get("base_url")) else m["base_url"].strip().rstrip("/")
    if not url:
        raise ConnectError(f"{label} has no address ({spec['keys'][0]}.base_url) to send through Gorilla Warden. "
                           + by_hand)
    if _is_here(url, port):
        raise ConnectError(f"{label} already sends to Gorilla Warden.")
    try:
        u = urlsplit(url)
        u.port
    except ValueError:
        u = None
    if (u is None or u.scheme not in ("http", "https") or not u.hostname or "@" in u.netloc
            or any(ch in url for ch in "{}$ ") or not url.endswith("/v1")):
        raise ConnectError(f"{label}'s address {url} isn't a plain address ending in /v1, so Gorilla Warden can't "
                           "forward it as it is. " + by_hand)
    return url[:-3]


def detect(env: Env, port: int = 8790, state: dict | None = None) -> list[dict]:
    """What's on this computer and whether it already sends to Gorilla Warden. Reads only the settings files
    named above (never scans a disk). state = the saved connections, to tell "connected by us" apart."""
    state = state or {}
    out = []
    for kind, meta in AGENTS.items():
        if not offered(kind, env):
            continue
        d = {"kind": kind, "label": meta["label"], "restart": meta["restart"], "found": False, "current": None,
             "connected": kind in state.get("agents", {}), "problem": None,
             "forward": bool(meta.get("forward"))}
        try:
            if meta["format"] == "env":
                d["path"] = "user environment variables"
                d["found"] = True       # any Python program may read them; nothing to find
                d["current"] = _env_get(env, next(iter(meta["vars"])))
            else:
                p = env.settings_file(kind)
                d["path"] = p
                d["found"] = os.path.isdir(os.path.dirname(p)) or bool(_which(meta["binary"], env))
                if os.path.exists(p) and meta["format"] == "yaml":
                    d["current"] = (read_yaml_section(p, meta["keys"][0]) or {}).get(meta["keys"][1])
                elif os.path.exists(p):
                    node = _read_json(p) if meta["format"] == "json" else _read_toml(p)
                    for k in meta["keys"]:
                        node = node.get(k) if isinstance(node, dict) else None
                    d["current"] = node
                if meta.get("forward") and d["found"] and not d["connected"] and not _is_here(d["current"], port):
                    forward_target(kind, env, port)      # can it be connected? (the reason if not)
        except ConnectError as e:
            d["problem"] = str(e)
        rec = state.get("agents", {}).get(kind)
        d["agent"] = f"{rec['tenant']}/{rec['agent']}" if rec and "agent" in rec else None
        # any address on this Warden counts: another agent name, or set by hand with a gw- token (.../v1)
        d["sends_here"] = _is_here(d["current"], port)
        d["other_address"] = d["current"] if d["current"] and not d["sends_here"] else None
        d["signin"] = signs_in(kind, env)
        out.append(d)
    return out


def signs_in(kind, env: Env):
    """How a program signs in to its provider, as far as its own files and environment tell: "subscription" (a plan
    sign-in and no API key set where the program reads one), "key", or None when Gorilla Warden can't tell (no rules
    for it; nothing set up yet; a file it can't read). The rules are the program's "signin" list (gw/providers/
    clients.py), the first that matches wins. Only whether a value is set is looked at: no value (a token, a key) is
    returned, kept or logged. Initech, Nov 15 (review 7, note 4): a program known to sign in with a subscription gets no
    Connect button in a build without pass-through."""
    spec = AGENTS.get(kind) or {}
    folder = os.path.dirname(env.settings_file(kind)) if spec.get("dir") else None
    read = {}
    for rule in spec.get("signin", ()):
        if rule.get("always"):
            hit = True
        elif "env" in rule:
            hit = any(env.environ.get(v) for v in rule["env"])
        else:
            f = rule["file"]
            path = (os.path.join(env.environ.get(spec["dir_env"]) or env.home, f[5:]) if f.startswith("home:")
                    else os.path.join(folder, f))
            if path not in read:
                try:
                    read[path] = ((_read_toml(path) if path.endswith(".toml") else _read_json(path))
                                  if os.path.exists(path) else {})
                except (ConnectError, OSError):
                    return None      # a file it can't read may hold a key
            def at(keys, node=read[path]):
                for k in keys:
                    node = node.get(k) if isinstance(node, dict) else None
                return node
            hit = (at(rule["equals"][0]) == rule["equals"][1] if "equals" in rule
                   else any(bool(at(k)) for k in rule["any"]))
        if hit:
            return rule["is"]
    return None


# ------------------------------------------------------------------ file helpers
def _read_text(path):
    try:
        with open(path, encoding="utf-8", newline="") as f:   # keep CRLF files CRLF
            return f.read()
    except UnicodeDecodeError:
        raise ConnectError(f"{path} isn't plain text, so Gorilla Warden left it alone.")
    except OSError as e:
        raise ConnectError(f"Gorilla Warden can't read {path} ({e.strerror}).")


def _read_json(path):
    try:
        d = json.loads(_read_text(path).lstrip("\ufeff") or "{}")   # Windows editors may add a BOM
    except ValueError:
        raise ConnectError(f"{path} isn't valid JSON (perhaps a hand edit), so Gorilla Warden left it alone. "
                           "Fix the file or add the line yourself.")
    if not isinstance(d, dict):
        raise ConnectError(f"{path} doesn't hold settings Gorilla Warden understands, so it was left alone.")
    return d


def _read_toml(path):
    try:
        return tomllib.loads(_read_text(path).lstrip("\ufeff"))
    except tomllib.TOMLDecodeError:
        raise ConnectError(f"{path} isn't valid TOML (perhaps a hand edit), so Gorilla Warden left it alone. "
                           "Fix the file or add the line yourself.")


def _write_text(path, text):
    """Atomic replace, keeping the file's permissions (settings files can be private). A symlinked dotfile stays a
    link (its target is written); a file with other hard links is written in place so they all see it."""
    path = os.path.realpath(path)
    d = os.path.dirname(path)
    try:     # before anything is opened: the in-place write below truncates first
        text.encode("utf-8")
    except UnicodeError:     # a lone "\udc80" escape in a JSON file decodes to text UTF-8 can't hold
        raise ConnectError(f"Gorilla Warden couldn't write {path}: it contains a character that can't be saved "
                           "(a lone \\u escape). Remove it from the file and try again.") from None
    try:
        os.makedirs(d, exist_ok=True)
        st = os.stat(path) if os.path.exists(path) else None
        if st is not None and not os.access(path, os.W_OK):   # the replace below would ignore it
            raise ConnectError(f"{path} is read-only, so Gorilla Warden left it alone. Make it writable, or add "
                               "the line yourself.")
        if st is not None and st.st_nlink > 1:
            _write_in_place(path, text.encode("utf-8"))
            return
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".gw-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            if st is not None:
                os.chmod(tmp, st.st_mode & 0o7777)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as e:     # e.g. Windows: another program has the file open
        raise ConnectError(f"Gorilla Warden couldn't write {path} ({e.strerror}). Close any program that has it "
                           "open and try again.")


def _write_in_place(path, data):
    """Overwrite a file in place (unbuffered, so nothing is left half in a buffer). If the write fails part way
    (a full disk), the original bytes go back: they usually fit in the space the file already had (not always on
    copy-on-write file systems such as Btrfs or APFS, where the file can still end up half old, half new)."""
    with open(path, "r+b", buffering=0) as f:
        old = f.read()

        def put(b):
            f.seek(0)
            view = memoryview(b)
            while view:
                view = view[f.write(view):]
            f.truncate()
        try:
            put(data)
        except OSError:
            put(old)
            raise


def _unlink(path):
    try:
        os.unlink(os.path.realpath(path))     # a symlinked dotfile: its target goes, the link stays as it was
    except OSError as e:
        raise ConnectError(f"Gorilla Warden couldn't remove {path} ({e.strerror}).")


def _newline(text):
    return "\r\n" if "\r\n" in text else "\n"


def _split(text):
    """Lines with their own endings, split on \n only: the user's lines are put back byte for byte (splitlines()
    would also split on form feeds and Unicode separators, and joining would rewrite every ending)."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _body(line):
    return line.rstrip("\r\n")


def _bom(text):
    return ("﻿", text[1:]) if text.startswith("﻿") else ("", text)


# ------------------------------------------------------------------ the edits
# Each plan_* function reads and checks, and returns (change record, apply): connect() saves the record before
# applying it, so a crash in between always leaves a record that Disconnect can work from.
_ABSENT = {"absent": True}


def _json_text(doc, like):
    """JSON as the file had it: byte-order mark and line endings kept, non-ASCII as is; numbers JSON can't hold
    (1e400 read as infinity) refused rather than written as Infinity, which breaks strict readers."""
    bom, body = _bom(like)
    try:
        out = json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError:
        raise ConnectError("The settings file has a number Gorilla Warden can't write back exactly, so it was left "
                           "alone. Add the line yourself.")
    return bom + (out.replace("\n", "\r\n") if "\r\n" in body else out)


def plan_json(path, keys, value):
    exists = os.path.exists(path)
    text = _read_text(path) if exists else ""
    doc = _read_json(path) if exists else {}
    node, created = doc, []
    for k in keys[:-1]:
        if k not in node:
            node[k] = {}
            created.append(k)
        if not isinstance(node[k], dict):
            raise ConnectError(f"In {path}, \"{k}\" isn't a group of settings, so Gorilla Warden left the file alone.")
        node = node[k]
    before = copy.deepcopy(node[keys[-1]]) if keys[-1] in node else _ABSENT
    node[keys[-1]] = value
    out = _json_text(doc, text)
    return ({"op": "json", "file": path, "keys": list(keys), "before": before, "after": value,
             "created_file": not exists, "created_keys": created}, lambda: _write_text(path, out))


def _json_undo(c):
    path = c["file"]
    if not os.path.exists(path):
        return "gone"
    text = _read_text(path)
    doc = _read_json(path)
    chain = [doc]
    for k in c["keys"][:-1]:
        nxt = chain[-1].get(k)
        if not isinstance(nxt, dict):
            return "changed"
        chain.append(nxt)
    node, last = chain[-1], c["keys"][-1]
    if node.get(last, _ABSENT) != c["after"]:
        return "changed"
    if c["before"] == _ABSENT:
        del node[last]
    else:
        node[last] = c["before"]
    # take out the groups we created if nothing else went into them since
    for depth in range(len(c["keys"]) - 1, 0, -1):
        if c["keys"][depth - 1] in c["created_keys"] and chain[depth] == {}:
            del chain[depth - 1][c["keys"][depth - 1]]
    if c["created_file"] and doc == {}:
        _unlink(path)
        return "restored"
    _write_text(path, _json_text(doc, text))
    return "restored"


_TABLE = re.compile(r"^\s*\[")


def _toml_key_line(key):
    return re.compile(r"^\s*" + re.escape(key) + r"\s*=")


def _same(a, b):
    """Parsed documents equal, with nan equal to nan (TOML allows nan; nan != nan would make every check fail)."""
    j = lambda d: json.dumps(d, sort_keys=True, default=str)
    return j(a) == j(b)


def _toml_parse(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def plan_toml(path, key, value):
    """A top-level `key = "value"` line: replaced where it is, or added at the top of the file (top-level keys
    must come before the first [table]). The result is parsed and compared: only that key may change (a line
    that only looks top-level, e.g. inside a multi-line string, fails the check and nothing is written)."""
    exists = os.path.exists(path)
    bom, text = _bom(_read_text(path) if exists else "")
    old = _read_toml(path) if exists else {}
    nl = _newline(text)
    lines = _split(text)
    new = f"{key} = {json.dumps(value)}"
    rx, before, at = _toml_key_line(key), None, None
    for i, line in enumerate(lines):
        if _TABLE.match(line):
            break
        if rx.match(line):
            before, at = _body(line), i
            break
    ours = [COMMENT + nl, new + nl]
    if at is None:
        lines[0:0] = ours
    else:
        lines[at:at + 1] = ours
    out = "".join(lines)
    if not _same(_toml_parse(out), {**old, key: value}):
        raise ConnectError(f"Gorilla Warden couldn't add its line to {path} safely, so the file was left alone. "
                           f"Add `{new}` near the top yourself.")
    return ({"op": "toml", "file": path, "key": key, "before_line": before, "after_line": new,
             "created_file": not exists}, lambda: _write_text(path, bom + out))


def _toml_undo(c):
    path = c["file"]
    if not os.path.exists(path):
        return "gone"
    bom, text = _bom(_read_text(path))
    now, key = _toml_parse(text), c["key"]
    if now is None:      # e.g. the user is half-way through an edit: the record stays for a later Disconnect
        raise ConnectError(f"{path} isn't valid TOML right now (perhaps a hand edit), so Gorilla Warden left it "
                           "alone. Fix the file, then disconnect again.")
    ours = (_toml_parse(c["after_line"]) or {}).get(key)
    if key not in now or not _same(now[key], ours):
        return "changed"
    stuck = ConnectError(f"{path} still sends to Gorilla Warden, but its {key} line isn't one Gorilla Warden can "
                         f"take out safely, so the file was left alone. Remove that line yourself, then disconnect "
                         "again.")
    # our line by key and value, not exact text: a formatter may have re-spaced it or added a comment. Each such
    # line is tried in turn; the first whose removal changes only that setting is it (a copy inside a multi-line
    # string isn't)
    expected = {k: v for k, v in now.items() if k != key}
    if c["before_line"] is not None:
        expected[key] = (_toml_parse(c["before_line"]) or {}).get(key)
    lines, rx = _split(text), _toml_key_line(key)
    for i, line in enumerate(lines):
        if _TABLE.match(line):
            raise stuck
        if not (rx.match(line) and _same((_toml_parse(_body(line)) or {}).get(key), ours)):
            continue
        end = line[len(_body(line)):] or _newline(text)
        new = lines[:i] + ([c["before_line"] + end] if c["before_line"] is not None else []) + lines[i + 1:]
        if i > 0 and _body(new[i - 1]).strip() == COMMENT:
            del new[i - 1]
        out = "".join(new)
        if _same(_toml_parse(out), expected):
            break
    else:
        raise stuck
    if c["created_file"] and not out.strip():
        _unlink(path)
        return "restored"
    _write_text(path, bom + out)
    return "restored"


def plan_own_file(path, text):
    """A file that is wholly Gorilla Warden's (environment.d). One already there with the same content (an earlier
    install, or written by hand) is left as it is, and stays on Disconnect."""
    existed = os.path.exists(path)
    if existed and _read_text(path) != text:
        raise ConnectError(f"{path} already exists with other content, so Gorilla Warden left it alone.")
    return ({"op": "own_file", "file": path, "text": text, "existed": existed},
            (lambda: None) if existed else lambda: _write_text(path, text))


def _own_file_undo(c, rollback=False):
    """rollback: a connect that didn't go through puts back what was there, so a file of ours left by an earlier
    install stays. Disconnect removes it all the same: it holds Warden's address, which is about to go away."""
    if not os.path.exists(c["file"]):
        return "gone"
    if c.get("existed") and rollback:
        return "restored"
    if _read_text(c["file"]) != c["text"]:
        return "changed"
    _unlink(c["file"])
    return "restored"


def plan_block(path, body_lines):
    """A marked block at the end of a shell profile; the user's lines are kept byte for byte."""
    exists = os.path.exists(path)
    text = _read_text(path) if exists else ""
    if any(_body(l) == BLOCK_START for l in _split(text)):
        raise ConnectError(f"{path} already has a Gorilla Warden block; take it out, then connect again.")
    nl = _newline(text)
    sep = "" if not text or text.endswith("\n") else nl
    out = text + sep + "".join(l + nl for l in [BLOCK_START, *body_lines, BLOCK_END])
    return ({"op": "block", "file": path, "lines": list(body_lines), "created_file": not exists, "sep": sep},
            lambda: _write_text(path, out))


def _block_undo(c):
    path = c["file"]
    if not os.path.exists(path):
        return "gone"
    lines = _split(_read_text(path))
    bodies = [_body(l) for l in lines]
    try:
        s = bodies.index(BLOCK_START)
        e = bodies.index(BLOCK_END, s)
    except ValueError:
        return "changed"
    kept = [l for l in lines[s + 1:e] if _body(l) not in c["lines"]]   # what the user added inside stays
    at_end = e == len(lines) - 1
    lines[s:e + 1] = kept
    if c.get("sep") and at_end and not kept and s > 0 and lines[s - 1].endswith(c["sep"]):
        lines[s - 1] = lines[s - 1][:-len(c["sep"])]   # the file had no last line break: put it back that way
    result = "restored" if not kept else "partly"
    out = "".join(lines)
    if c["created_file"] and not out.strip():
        _unlink(path)
        return result
    _write_text(path, out)
    return result


# ------------------------------------------------------------------ YAML (Hermes): one key in a flat block
# No YAML library ships with Gorilla Warden, so this reads only the simplest shape and refuses everything else:
# a top-level `section:` line followed by `  key: value` lines at one indent (comments and blank lines allowed),
# plain or quoted one-line values. Anchors, tags, flow style, multi-line values, nesting or tabs: left alone.
_YAML_TOP = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(?:\s*|\s+#.*)$")
_YAML_KEY = re.compile(r"^( +)([A-Za-z_][A-Za-z0-9_]*):(?:\s+(.*?))?\s*$")


def _yaml_scalar(raw):
    """A one-line YAML value as a string, or None if it isn't a simple one."""
    raw = (raw or "").strip()
    if raw.startswith('"'):
        m = re.match(r'^("(?:[^"\\]|\\.)*")\s*(?:#.*)?$', raw)
        try:
            return json.loads(m.group(1)) if m else None
        except ValueError:
            return None
    if raw.startswith("'"):
        m = re.match(r"^'((?:[^']|'')*)'\s*(?:#.*)?$", raw)
        return m.group(1).replace("''", "'") if m else None
    raw = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    if not raw or raw[0] in "|>&*!%@`[]{},?-:#" or "\t" in raw or ": " in raw:
        return None
    return raw


def _yaml_section(text, section):
    """(lines, header index, [(index, key, value)], child indent) for a flat top-level section, or raises
    ConnectError (shape it can't edit safely). header index None: no such section."""
    if re.search("\r(?!\n)|[\x85\u2028\u2029]", text):
        raise ConnectError("line breaks other than \\n")    # YAML breaks lines there too; _split doesn't
    lines = _split(text)
    if any(re.match(r"^(---|\.\.\.)(\s|$)", l) for l in lines):
        raise ConnectError("more than one document")
    head, kids, indent = None, [], None
    for i, line in enumerate(lines):
        b = _body(line)
        if head is None:
            if b.split(":")[0] == section and not b.startswith(" "):
                if not _YAML_TOP.match(b):
                    raise ConnectError("not a plain section")
                head = i
            elif re.match(r"^" + re.escape(section) + r"\s*:", b):
                raise ConnectError("odd section header")
            continue
        s = b.strip()
        if not s or s.startswith("#"):
            continue
        if "\t" in b or "\f" in b:
            raise ConnectError("tab or form feed")
        if not b.startswith((" ", "\t")):
            if b.split(":")[0] == section:
                raise ConnectError("section twice")
            break
        m = _YAML_KEY.match(b)
        if not m or (indent is not None and len(m.group(1)) != indent):
            raise ConnectError("nested or odd line")
        indent = len(m.group(1))
        v = _yaml_scalar(m.group(3))
        if v is None:
            raise ConnectError("value not simple")
        if any(k == m.group(2) for _, k, _ in kids):
            raise ConnectError("key twice")
        kids.append((i, m.group(2), v))
    if head is not None:
        later = [l for l in lines[head + 1:] if re.match(r"^" + re.escape(section) + r"\s*:", _body(l))]
        if later:
            raise ConnectError("section twice")
    return lines, head, kids, indent or 2


def read_yaml_section(path, section) -> dict | None:
    """{key: value} of a flat top-level section (None if the file or section is missing); ConnectError if the
    section isn't the simple shape Gorilla Warden edits."""
    if not os.path.exists(path):
        return None
    _, text = _bom(_read_text(path))
    try:
        _, head, kids, _ = _yaml_section(text, section)
    except ConnectError:
        raise ConnectError(f"The {section} settings in {path} are written in a way Gorilla Warden doesn't edit, so "
                           "it left the file alone. Set the address yourself (see the agent's connect page).")
    return None if head is None else {k: v for _, k, v in kids}


def plan_yaml(path, keys, value):
    """keys = [section, key]: `  key: "value"` inside the flat top-level section, replaced where it is or added
    as the section's first key. The file is read back and compared: only that key may change."""
    section, key = keys
    old = read_yaml_section(path, section)
    if old is None:
        raise ConnectError(f"{path} has no {section} settings to add the address to, so Gorilla Warden left it "
                           "alone. Run the program's own setup first.")
    bom, text = _bom(_read_text(path))
    lines, head, kids, indent = _yaml_section(text, section)
    nl = _newline(text)
    new = " " * indent + f"{key}: {json.dumps(value)}"
    ours = [" " * indent + COMMENT + nl, new + nl]
    at = next((i for i, k, _ in kids if k == key), None)
    before = _body(lines[at]) if at is not None else None
    if at is None:
        if not lines[head].endswith("\n"):
            lines[head] += nl
        lines[head + 1:head + 1] = ours
    else:
        end = lines[at][len(_body(lines[at])):]
        lines[at:at + 1] = ours[:1] + [new + end]
    out = "".join(lines)
    try:
        got = {k: v for _, k, v in _yaml_section(out, section)[2]}
    except ConnectError:
        got = None
    if got != {**old, key: value} or _yaml_rest(out, section) != _yaml_rest(text, section):
        raise ConnectError(f"Gorilla Warden couldn't add its line to {path} safely, so the file was left alone. "
                           f"Set {section}.{key} to {value} yourself.")
    return ({"op": "yaml", "file": path, "keys": [section, key], "before_line": before, "after_line": new},
            lambda: _write_text(path, bom + out))


def _yaml_rest(text, section):
    """Every line outside the section's keys, so a check can see nothing else moved."""
    lines, head, kids, _ = _yaml_section(text, section)
    skip = {i for i, _, _ in kids}
    return [_body(l) for i, l in enumerate(lines) if i not in skip and _body(l).strip() != COMMENT]


def _yaml_undo(c):
    path = c["file"]
    if not os.path.exists(path):
        return "gone"
    bom, text = _bom(_read_text(path))
    section, key = c["keys"]
    try:
        lines, head, kids, _ = _yaml_section(text, section)
    except ConnectError:
        return "changed"
    at = next((i for i, k, _ in kids if k == key and _body(lines[i]) == c["after_line"]), None)
    if head is None or at is None:
        return "changed"
    end = lines[at][len(_body(lines[at])):]
    lines[at:at + 1] = [c["before_line"] + end] if c["before_line"] is not None else []
    if at > 0 and _body(lines[at - 1]).strip() == COMMENT:
        del lines[at - 1]
    out = "".join(lines)
    try:
        now = {k: v for _, k, v in kids}
        got = {k: v for _, k, v in _yaml_section(out, section)[2]}
    except ConnectError:
        return "changed"
    expected = {k: v for k, v in now.items() if k != key}
    if c["before_line"] is not None:
        expected[key] = _yaml_scalar(c["before_line"].split(":", 1)[1])
    if got != expected:
        return "changed"
    _write_text(path, bom + out)
    return "restored"


# ------------------------------------------------------------------ Windows user environment
class WinRegistry:
    """HKCU\\Environment: the user's permanent environment variables. Programs started after the broadcast see
    them (Explorer re-reads); already-open terminals keep the old value until restarted. hive: another user's
    settings as HKEY_USERS\\<hive> (the uninstaller, for every user of this PC); None: this user's own."""

    def __init__(self, hive: str | None = None):
        self.hive = hive

    def _key(self, access=None):
        import winreg
        root, path = ((winreg.HKEY_CURRENT_USER, "Environment") if self.hive is None else
                      (winreg.HKEY_USERS, self.hive + "\\Environment"))
        return winreg.OpenKey(root, path, 0, winreg.KEY_READ if access is None else access)

    def get(self, name):
        import winreg
        try:
            with self._key() as k:
                v, t = winreg.QueryValueEx(k, name)
                return {"value": v, "type": t}
        except FileNotFoundError:
            return None

    def set(self, name, value, typ=None):
        import winreg
        with self._key(winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, typ if typ is not None else winreg.REG_SZ, value)

    def delete(self, name):
        import winreg
        with self._key(winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)

    def broadcast(self):
        import ctypes
        HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x2
        ctypes.windll.user32.SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
                                                 SMTO_ABORTIFHUNG, 5000, ctypes.byref(ctypes.c_ulong()))


def plan_reg(reg, name, value):
    return {"op": "reg", "name": name, "before": reg.get(name), "after": value}, lambda: reg.set(name, value)


def _reg_undo(c, reg):
    now = reg.get(c["name"])
    if now is None:
        return "gone"
    if now["value"] != c["after"]:
        return "changed"
    if c["before"] is None:
        reg.delete(c["name"])
    else:
        reg.set(c["name"], c["before"]["value"], c["before"]["type"])
    return "restored"


def restart_how(plat=None) -> str | None:
    """What finishes a connection that needs a restart, where "restart your computer" isn't it (None: the
    dashboard's own wording)."""
    if (plat or sys.platform) == "darwin":
        return ("Open a new Terminal window to finish: programs started from it use Gorilla Warden; already-open "
                "windows, and apps started from Finder or the Dock, keep calling the provider directly.")
    return None


def _env_get(env: Env, name):
    if env.plat == "windows":
        v = env.registry.get(name)
        return v["value"] if v else None
    if env.plat == "darwin":
        found = None
        for p in [env.mac_profiles()[0], *env.zsh_later()]:      # what a new Terminal window ends up with
            if not os.path.exists(p):
                continue
            for line in _read_text(p).splitlines():
                m = re.match(r'\s*export\s+' + re.escape(name) + r'=(?:"([^"]*)"|\'([^\']*)\'|(\S*))\s*(?:#.*)?$', line)
                if m:
                    found = next(g for g in m.groups() if g is not None)   # the last one wins, as in the shell
        return found
    p = env.environment_d()
    if os.path.exists(p):
        for line in _read_text(p).splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1]
    return None


# ------------------------------------------------------------------ connect / disconnect with backups
def _stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def connected_since(rec) -> float:
    """When a program was connected (seconds since 1970). Records made before "ts" was kept have only the stamp."""
    if isinstance(rec.get("ts"), (int, float)):
        return float(rec["ts"])
    try:
        return datetime.datetime.strptime(rec.get("time") or "", "%Y%m%d-%H%M%S-%f").timestamp()
    except (TypeError, ValueError):
        return 0.0


def load_state(state_dir) -> dict:
    p = os.path.join(state_dir, "connected.json")
    if not os.path.exists(p):
        return {"agents": {}}
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("agents"), dict):
            raise ValueError
        return d
    except (OSError, ValueError):
        raise ConnectError(f"Gorilla Warden's list of connected programs ({p}) can't be read. The files it changed "
                           f"were backed up in {os.path.join(state_dir, 'backups')}.")


@contextlib.contextmanager
def _locked(state_dir):
    """One connect or disconnect at a time per data folder (two dashboard tabs, the tray, a double click)."""
    os.makedirs(state_dir, exist_ok=True)
    f = open(os.path.join(state_dir, "connected.lock"), "a+")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            for _ in range(300):
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise ConnectError("Another connect or disconnect is still running; try again in a moment.")
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        locked = True
        yield
    finally:
        if os.name == "nt" and locked:
            import msvcrt
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)   # Windows: unlock before closing
            except OSError:
                pass
        f.close()       # releases the lock (flock)


def _save_state(state_dir, state):
    _write_text(os.path.join(state_dir, "connected.json"), json.dumps(state, indent=2) + "\n")


def _backup(state_dir, stamp, files, manifest):
    try:
        return _backup_files(state_dir, stamp, files, manifest)
    except OSError as e:
        raise ConnectError(f"Gorilla Warden couldn't make its backup ({e}), so nothing was changed.")


def _backup_files(state_dir, stamp, files, manifest):
    d = os.path.join(state_dir, "backups", stamp)
    os.makedirs(d, exist_ok=True)
    copies = {}
    for i, f in enumerate(files):
        if os.path.exists(f):
            name = f"{i}-{os.path.basename(f)}"
            shutil.copy2(f, os.path.join(d, name))
            copies[f] = name
    manifest["copies"] = copies
    _write_text(os.path.join(d, "manifest.json"), json.dumps(manifest, indent=2) + "\n")
    return d


BACKUP_DAYS = 90       # Initech, Oct 30: backups expire (same as the request history's default)


def expire_backups(state_dir, days: float = BACKUP_DAYS, now: float | None = None) -> int:
    """Delete Connect and Disconnect backups older than `days`. Kept whatever their age: the backup of a program
    that is still connected, the backup of a Disconnect that didn't put everything back (or that doesn't say,
    from before results were recorded), and the Connect backup that Disconnect undid (the program's files as they
    were before Gorilla Warden changed them), which the user may need to restore by hand. Disconnect undoes from its
    own record, not from that backup, so it's tied to it by the connection's time ("connected_at" = "time"). A
    Connect backup whose connection has ended counts its days from that Disconnect, so the originals aren't
    deleted within the hour of a Disconnect of a program connected long ago. Only folders with our manifest.json
    are touched. Returns the number deleted."""
    root = os.path.join(state_dir, "backups")
    if not os.path.isdir(root):
        return 0
    cut = (time.time() if now is None else now) - days * 86400
    try:
        live = {os.path.normcase(os.path.abspath(str(r.get("backup") or "")))
                for r in load_state(state_dir)["agents"].values() if isinstance(r, dict)}
    except (ConnectError, OSError):
        return 0        # the list of connections can't be read: nothing is known to be safe to delete
    found = []          # (folder, manifest, its time)
    for e in os.scandir(root):
        man = os.path.join(e.path, "manifest.json")
        try:
            if not e.is_dir(follow_symlinks=False) or not os.path.isfile(man):
                continue
            with open(man, encoding="utf-8") as f:
                m = json.load(f)
            if isinstance(m, dict):
                found.append((e.path, m, os.path.getmtime(man)))
        except (OSError, ValueError):
            continue

    def whole(m) -> bool:       # a Disconnect that put everything back
        return isinstance(m.get("results"), list) and all(r == "restored" for r in m["results"])
    held, ended = set(), {}     # connections (agent, time) a Disconnect left partly undone / ended at (its time)
    for _, m, t in found:
        if m.get("action") == "disconnect":
            k = (m.get("agent"), m.get("connected_at"))
            if not whole(m):
                held.add(k)
            ended[k] = max(ended.get(k, t), t)
    n = 0
    for path, m, t in found:
        try:
            if os.path.normcase(os.path.abspath(path)) in live:
                continue
            if m.get("action") == "disconnect" and not whole(m):
                continue
            if m.get("action") == "connect":
                k = (m.get("agent"), m.get("time"))
                if k in held:
                    continue
                t = max(t, ended.get(k, t))
            if t >= cut:
                continue
            shutil.rmtree(path)
            n += 1
        except (OSError, AttributeError, TypeError):
            continue
    return n


def _files_for(kind, env: Env):
    if AGENTS[kind]["format"] != "env":
        return [env.settings_file(kind)]
    if env.plat == "windows":
        return []
    return env.mac_profiles() if env.plat == "darwin" else [env.environment_d(), env.profile()]


def connect(kind, env: Env, state_dir, port: int = 8790, agent: str | None = None, tenant: str = "default",
            forward_to: str | None = None) -> dict:
    """Point one program at Gorilla Warden, as agent tenant/agent (default: default/<kind>). Returns the record
    {"changes": [...], "backup": dir, "address": ...}. Raises ConnectError with nothing changed if a file can't be
    edited safely. forward_to: where the caller (the dashboard) set up forwarding for a "forward" program; the file
    must still say the same, or nothing is changed."""
    if kind not in AGENTS:
        raise ConnectError(f"Gorilla Warden doesn't know how to connect \"{kind}\".")
    spec = AGENTS[kind]
    if not offered(kind, env):
        raise ConnectError(f"Connecting {spec['label']} automatically isn't available on this system yet.")
    if spec.get("forward") and not forward_to:
        raise ConnectError(f"Connect {spec['label']} from the Gorilla Warden dashboard (Add/Remove AI Agent tab, Programs on this computer): it also sets "
                           f"up where Gorilla Warden sends {spec['label']}'s requests.")
    if spec["format"] == "env" and env.plat not in ("windows", "linux", "darwin"):
        raise ConnectError(f"Connecting {spec['label']} automatically isn't available on this system yet; set "
                           f"{' / '.join(spec['vars'])} yourself (see the agent's connect page).")
    with _locked(state_dir):
        state = load_state(state_dir)
        if kind in state["agents"]:
            raise ConnectError(f"{spec['label']} is already connected.")
        if spec.get("forward") and forward_target(kind, env, port) != forward_to:   # checked again under the lock
            raise ConnectError(f"{spec['label']}'s settings changed while connecting; nothing was changed. Try again.")
        v = values_for(kind, agent or kind, port, tenant)
        files = _files_for(kind, env)
        # check every file first, so a problem in the second never leaves the first half-changed
        for f in files:
            if os.path.exists(f):
                if spec["format"] == "yaml":
                    read_yaml_section(f, spec["keys"][0])
                else:
                    (_read_json if f.endswith(".json") else _read_toml if f.endswith(".toml") else _read_text)(f)
        if spec["format"] == "json":
            plans = [lambda: plan_json(env.settings_file(kind), spec["keys"], v[spec["keys"][-1]])]
        elif spec["format"] == "yaml":
            plans = [lambda: plan_yaml(env.settings_file(kind), spec["keys"], v[spec["keys"][-1]])]
        elif spec["format"] == "toml":
            plans = [lambda: plan_toml(env.settings_file(kind), spec["keys"][0], v[spec["keys"][0]])]
        elif env.plat == "windows":
            plans = [lambda n=n: plan_reg(env.registry, n, v[n]) for n in v]
        elif env.plat == "darwin":
            plans = [lambda f=f: plan_block(f, [f'export {n}="{v[n]}"' for n in v]) for f in files]
        else:
            plans = [lambda: plan_own_file(env.environment_d(), "".join(f"{n}={v[n]}\n" for n in v)),
                     lambda: plan_block(env.profile(), [f'export {n}="{v[n]}"' for n in v])]
        stamp = _stamp()
        backup = _backup(state_dir, stamp, files, {"action": "connect", "agent": kind, "time": stamp})
        rec = {"time": stamp, "ts": time.time(), "port": port, "tenant": tenant, "agent": agent or kind,
               "address": address(agent or kind, port, tenant), "backup": backup, "changes": [], "pending": True}
        state["agents"][kind] = rec
        try:
            for plan in plans:
                change, apply = plan()
                rec["changes"].append(change)
                _save_state(state_dir, state)      # recorded before the change: a crash leaves a way back
                apply()
            if any(c["op"] == "reg" for c in rec["changes"]):
                env.registry.broadcast()
            del rec["pending"]
            _save_state(state_dir, state)
        except BaseException:
            undone = _undo_all(rec["changes"], env, rollback=True)   # a change never applied reports "changed": nothing touched
            if any(str(r).startswith("error") for _, r in undone):
                raise                              # keep the (pending) record: Disconnect is the way back
            del state["agents"][kind]
            try:
                _save_state(state_dir, state)
            except ConnectError:
                pass
            raise
        try:
            man_path = os.path.join(backup, "manifest.json")
            with open(man_path, encoding="utf-8") as f:
                man = json.load(f)
            man["changes"] = rec["changes"]
            _write_text(man_path, json.dumps(man, indent=2) + "\n")
        except (OSError, ValueError, ConnectError):
            pass                                   # the manifest is for people; connected.json is the record
        return rec


def _undo_one(c, env: Env, rollback=False):
    if c["op"] == "json":
        return _json_undo(c)
    if c["op"] == "toml":
        return _toml_undo(c)
    if c["op"] == "yaml":
        return _yaml_undo(c)
    if c["op"] == "own_file":
        return _own_file_undo(c, rollback)
    if c["op"] == "block":
        return _block_undo(c)
    if c["op"] == "reg":
        return _reg_undo(c, env.registry)
    return "unknown"


def _undo_all(changes, env, rollback=False):
    out = []
    for c in reversed(changes):
        try:
            out.append((c, _undo_one(c, env, rollback)))
        except ConnectError as e:
            out.append((c, "error: " + str(e)))
    return list(reversed(out))


def changed_list(state: dict) -> list[dict]:
    """What Gorilla Warden changed on this computer, per connected program, for people (dashboard, plan O2):
    [{"kind", "label", "time", "changes": [text], "backup"}]. Names of files and variables only, never values."""
    out = []
    for kind, rec in sorted((state.get("agents") or {}).items()):
        if not isinstance(rec, dict):
            continue
        try:
            changes = [describe(c) for c in rec.get("changes") or [] if isinstance(c, dict)]
        except (KeyError, TypeError):
            changes = ["(the record of this change can't be read; the backup folder has the original files)"]
        out.append({"kind": kind, "label": AGENTS.get(kind, {}).get("label", kind),
                    "time": _since_or_none(rec),
                    "changes": changes, "backup": str(rec.get("backup") or ""), "pending": bool(rec.get("pending"))})
    return out


def _since_or_none(rec) -> float | None:
    try:
        return connected_since(rec) or None
    except Exception:
        return None


def describe(c) -> str:
    where = c.get("file") or f"user environment variable {c.get('name')}"
    if c["op"] in ("json", "yaml"):
        return f"{where}: {'.'.join(c['keys'])}"
    if c["op"] == "toml":
        return f"{where}: {c['key']}"
    if c["op"] == "block":
        return f"{where}: the Gorilla Warden block"
    return where


def disconnect(kind, env: Env, state_dir) -> dict:
    """Take out what connect() added. Returns {"results": [{"what", "result"}]}; result is restored | partly
    (the user added lines inside our block; those stay) | changed (the setting was changed since: left as is) |
    gone (the file or value was removed since)."""
    with _locked(state_dir):
        return _disconnect(kind, env, state_dir)


def _disconnect(kind, env: Env, state_dir) -> dict:
    state = load_state(state_dir)
    rec = state["agents"].get(kind)
    if not rec:
        raise ConnectError(f"{AGENTS.get(kind, {}).get('label', kind)} isn't connected by Gorilla Warden.")
    files = [c["file"] for c in rec["changes"] if "file" in c]
    manifest = {"action": "disconnect", "agent": kind, "connected_at": rec["time"]}
    backup = _backup(state_dir, _stamp(), files, manifest)
    results = [{"what": describe(c), "result": r} for c, r in _undo_all(rec["changes"], env)]
    try:        # backup expiry keeps this backup if anything wasn't put back (expire_backups)
        _write_text(os.path.join(backup, "manifest.json"),
                    json.dumps({**manifest, "results": [r["result"] for r in results]}, indent=2) + "\n")
    except OSError:
        pass
    if env.plat == "windows" and any(c["op"] == "reg" for c in rec["changes"]):
        env.registry.broadcast()
    if not any(r["result"].startswith("error") for r in results):
        del state["agents"][kind]
        _save_state(state_dir, state)
    return {"agent": kind, "results": results}


def disconnect_all(env: Env, state_dir) -> list[dict]:
    """Uninstall: everything Gorilla Warden connected goes back."""
    out = []
    for kind in list(load_state(state_dir)["agents"]):
        try:
            out.append(disconnect(kind, env, state_dir))
        except ConnectError as e:
            out.append({"agent": kind, "error": str(e)})
        except Exception as e:     # one unexpected failure must not leave the other programs connected
            out.append({"agent": kind, "error": f"{type(e).__name__}: {e}"})
    return out


def disconnect_everywhere(state_dirs) -> list[str]:
    """Uninstall: undo every connection recorded in these folders (the service's data folder, and this user's own
    one, where the Windows tray keeps them). Never raises: uninstall goes on regardless."""
    lines, seen = [], set()
    for sd in state_dirs:
        if not sd or os.path.normcase(os.path.abspath(sd)) in seen:
            continue
        seen.add(os.path.normcase(os.path.abspath(sd)))
        try:
            lines += _undo_lines(disconnect_all(Env(), sd))
        except Exception as e:          # e.g. an unreadable list: say so, keep uninstalling
            lines.append(f"Couldn't undo the agent connections recorded in {sd}: {e}")
    return lines


def _undo_lines(outs, who: str = "") -> list[str]:
    lines = []
    for o in outs:
        label = who + AGENTS.get(o["agent"], {}).get("label", o["agent"])
        if o.get("error"):
            lines.append(f"{label}: {o['error']}")
        for r in o.get("results", []):
            lines.append(f"Disconnected {label}: {r['what']}: " + {
                "restored": "back to how it was", "partly": "our lines removed, yours kept",
                "changed": "left as you changed it", "gone": "already removed"}.get(r["result"], r["result"]))
    return lines


# ------------------------------------------------------------------ Windows uninstall: every user of this PC
PROFILE_LIST = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"


# a person's account: local, Microsoft account or Active Directory (S-1-5-21-…), or Microsoft Entra ID, which
# Windows calls Azure AD (S-1-12-1-…; the fixer's audit F-001, Dec 8). Not SYSTEM and the service accounts (S-1-5-18/19/20,
# S-1-5-80-…), whose folders the tray never runs in.
PERSON_SIDS = ("S-1-5-21-", "S-1-12-1-")


def windows_profiles() -> list[tuple[str, str]]:
    """[(SID, profile folder)] of this PC's people (PERSON_SIDS), each with a real profile folder."""
    import winreg
    out = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, PROFILE_LIST) as k:
        i = 0
        while True:
            try:
                sid = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            if not sid.startswith(PERSON_SIDS):
                continue
            try:
                with winreg.OpenKey(k, sid) as s:
                    path = os.path.expandvars(winreg.QueryValueEx(s, "ProfileImagePath")[0])
            except OSError:
                continue
            if path and os.path.isdir(path):
                out.append((sid, path))
    return out


@contextlib.contextmanager
def windows_user_hive(sid: str, profile: str, run=None):
    """That user's registry settings, for their HKCU\\Environment changes: already open under HKEY_USERS\\<SID>
    while they're signed in; otherwise their NTUSER.DAT is opened under HKEY_USERS for the uninstaller (reg.exe,
    administrator rights) and closed again after. Yields a WinRegistry for it."""
    import winreg
    try:
        winreg.OpenKey(winreg.HKEY_USERS, sid).Close()
        yield WinRegistry(sid)
        return
    except FileNotFoundError:
        pass
    import gc
    import subprocess
    run = run or (lambda args: subprocess.run(args, capture_output=True, text=True, check=False,
                                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    reg = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "reg.exe")
    name = "GorillaWarden-" + sid
    r = run([reg, "load", "HKU\\" + name, os.path.join(profile, "NTUSER.DAT")])
    if r.returncode:
        raise ConnectError("their Windows settings couldn't be opened: " +
                           ((r.stderr or r.stdout or "").strip()[:200] or "reg load failed"))
    try:
        yield WinRegistry(name)
    finally:
        for _ in range(5):          # a handle still open keeps the file in use: let it go, then retry
            gc.collect()
            if run([reg, "unload", "HKU\\" + name]).returncode == 0:
                break
            time.sleep(0.5)


def disconnect_every_user(users=None, hive=windows_user_hive, skip_dirs=()) -> list[str]:
    """Windows uninstall: every user of this PC whose tray connected programs (their list in
    <profile>\\AppData\\Roaming\\GorillaWarden) gets them sent straight to their providers again, as macOS and Linux
    already do. The uninstaller runs as one administrator, so another user's files are changed from here and their
    environment variables through their own registry settings (hive). users: [(SID, profile folder)], None: this
    PC's. Never raises: uninstall goes on regardless."""
    lines = []
    skip = {os.path.normcase(os.path.abspath(d)) for d in skip_dirs if d}
    try:
        users = windows_profiles() if users is None else users
    except OSError as e:
        return [f"Couldn't list this PC's users to disconnect their agents: {e}"]
    for sid, profile in users:
        who = os.path.basename(profile.rstrip("\\/")) or sid
        sd = os.path.join(profile, "AppData", "Roaming", "GorillaWarden")
        if os.path.normcase(os.path.abspath(sd)) in skip or not os.path.isfile(os.path.join(sd, "connected.json")):
            continue
        try:
            if not load_state(sd)["agents"]:
                continue
            with hive(sid, profile) as reg:
                outs = disconnect_all(Env(home=profile, environ={}, plat="windows", registry=reg), sd)
            lines += _undo_lines(outs, f"{who}: ")
        except Exception as e:
            lines.append(f"{who}: couldn't undo every connection ({e}). Their programs' settings files can be put "
                         "back by hand from the copies in " + os.path.join(sd, "backups"))
    return lines



def _reparse(path: str) -> bool:
    """A link or a junction (a folder that points somewhere else)."""
    try:
        return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))
    except OSError:
        return True


def remove_user_folders(users=None, own: str | None = None, rmtree=None) -> list[str]:
    """Windows uninstall with "Also delete my keys, limits and history" (1.1, initech, Nov 29: nothing left behind), after
    every connection was undone and every tray stopped: each user's own small folder (<profile>\\AppData\\Roaming\\
    GorillaWarden: the tray's log, its list of connected programs, backups of their programs' settings files) and
    own, the administrator's. Kept, and said, while its list still has a program on it: a connection couldn't be
    undone, so the backups are the way back. Never through a link or junction (the uninstaller runs as administrator
    and these folders are the user's own): refused, and said. users: [(SID, profile folder)], None: this PC's. Never
    raises."""
    import shutil
    rmtree = rmtree or shutil.rmtree
    lines, seen = [], set()
    try:
        users = windows_profiles() if users is None else users
    except OSError as e:
        users = []
        lines.append(f"Couldn't list this PC's users to delete their Gorilla Warden folders: {e}")
    todo = [("", [own])] if own else []      # first: the administrator's own (its %APPDATA% may be elsewhere)
    for sid, profile in users:
        roaming = os.path.join(profile, "AppData", "Roaming")
        todo.append((os.path.basename(profile.rstrip("\\/")) or sid,
                     [os.path.join(profile, "AppData"), roaming, os.path.join(roaming, "GorillaWarden")]))
    for who, steps in todo:
        sd = steps[-1]
        key = os.path.normcase(os.path.abspath(sd))
        if key in seen or not os.path.lexists(sd):
            continue
        seen.add(key)
        tag = f"{who}: " if who else ""
        if any(_reparse(s) for s in steps) or not os.path.isdir(sd):
            lines.append(f"{tag}not deleted: {sd} isn't a plain folder (it points somewhere else). Delete it by hand "
                         "if it's yours.")
            continue
        try:
            left = load_state(sd)["agents"]
        except Exception:       # an unreadable list: the backups may be the only way back
            left = {"?": None}
        if left:
            lines.append(f"{tag}kept {sd}: it has the backups of the connections that couldn't be undone.")
            continue
        try:
            rmtree(sd)
            lines.append(f"{tag}deleted {sd}.")
        except OSError as e:
            lines.append(f"{tag}couldn't delete {sd} ({e.strerror or e}); delete it by hand.")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gorilla-warden connect", description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=("status", "connect", "disconnect"))
    ap.add_argument("agent", nargs="?", choices=tuple(AGENTS))
    ap.add_argument("--all", action="store_true", help="disconnect everything (used by the uninstaller)")
    ap.add_argument("--every-user", action="store_true",
                    help="with --all, Windows: every user of this PC too (the uninstaller, as administrator)")
    ap.add_argument("--remove-folders", action="store_true",
                    help="with --all --every-user, Windows: then delete each user's own Gorilla Warden folder (the "
                         "uninstaller deleting everything, after the trays have stopped)")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--state-dir", help="where the backups and the list of connections are kept")
    a = ap.parse_args(argv)
    if a.action == "disconnect" and a.all and not a.state_dir:
        # the uninstallers (the .deb's removal, per user; the Windows one): this user's own list and the installed
        # service's, whose dashboard keeps its own (as `service uninstall` does)
        from .app import data_dir
        from .service import installed_data_dir
        for line in disconnect_everywhere([installed_data_dir(), data_dir()]):
            print(line)
        if a.every_user and os.name == "nt":
            for line in disconnect_every_user(skip_dirs=[data_dir()]):
                print(line)
            if a.remove_folders:
                for line in remove_user_folders(own=data_dir()):
                    print(line)
        return 0
    if not a.state_dir:
        from .app import data_dir
        a.state_dir = data_dir()
    env = Env()
    try:
        if a.action == "status":
            for d in detect(env, a.port, load_state(a.state_dir)):
                state = ("connected" if d["connected"] else "sends here" if d["sends_here"] else
                         f"sends to {d['other_address']}" if d["other_address"] else
                         "found" if d["found"] else "not found")
                print(f"{d['label']}: {state}" + (f" ({d['problem']})" if d["problem"] else ""))
        elif a.action == "connect":
            if not a.agent:
                ap.error("name the agent to connect")
            rec = connect(a.agent, env, a.state_dir, a.port)
            print(f"Connected {AGENTS[a.agent]['label']} to {rec['address']}. Backup: {rec['backup']}")
        else:
            outs = disconnect_all(env, a.state_dir) if a.all else (
                [disconnect(a.agent, env, a.state_dir)] if a.agent else ap.error("name the agent, or --all"))
            for o in outs:
                for r in o.get("results", []):
                    print(f"{o['agent']}: {r['what']}: {r['result']}")
                if o.get("error"):
                    print(f"{o['agent']}: {o['error']}")
    except ConnectError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
