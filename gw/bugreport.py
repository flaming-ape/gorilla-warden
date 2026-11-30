# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Report a problem (docs/plan-onboarding-and-hub.md section 10): the report is built here, shown in full to the
user as editable text, and only leaves the computer when the user saves it or emails it themselves. Gorilla
Warden never sends it on its own (sending to an intake endpoint comes once the initech has set one up).

What a report holds: the user's "What happened?" text and optional reply email; the Gorilla Warden version, OS
and kind of install; the last update or rollback outcome; recent "needs attention" notices; and recent problem
lines from Gorilla Warden's own log (Linux: the service's user journal; Windows: gorilla-warden.log in the data
folder; macOS: the LaunchAgent's log). Never: API keys, agent tokens, prompts, answers, code.

Gorilla Warden's log doesn't hold those in the first place; strip() is the second pass over the whole report (the
user's own words get the key and header rules only, so a quoted error message stays): anything that looks like a key, a token, a sign-in header, or a long quoted text is replaced by
[removed], and the report says how many items were removed and why.
"""
import contextlib
import json
import os
import platform as _platform
import re
import signal
import subprocess
import sys
import time

# The initech confirmed Oct 8. Only this public address ever goes in the code, docs or config (the repo is open source)
REPORT_EMAIL = "support@flamingape.ai"
MAX_LOG_LINES = 40
MAX_LINE = 4000              # a log line in full (the preview folds long ones; initech, Oct 16)
MAX_BLOCKED = 20
MAX_AGENTS = 50
MAX_TEXT = 8000

_PROBLEM = re.compile(r"(?i)\b(error|fail|failed|can't|couldn't|cannot|skipped|refused|denied|traceback|exception|"
                      r"warning|not installed|didn't|crash|exit code|timed out|timeout)\b|\w(Error|Exception)\b")
KEY = "looked like a key, token or password"
HEADER = "looked like a sign-in header"
QUOTE = "long quoted text (could be part of a prompt)"
PERSONAL = "this computer's or the user's name"
_V = r"[^\s\"',;&]"           # a value: up to a space, quote or separator
# (label, pattern), applied in order. A pattern with a group "pre" keeps that part (the label, the URL scheme).
_STRIP = [
    (KEY, re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    (KEY, re.compile(r"(?i)(?P<pre>\b[a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@")),          # user:password@host
    (HEADER, re.compile(r"(?i)\b(authorization|x-api[-_]key|api[-_]key|cookie|set-cookie|proxy-authorization)"
                        r"[\"']?\s*[:=]\s*[\"']?(?:(?:Bearer|Basic|Token)\s+)?" + _V + "+")),
    (HEADER, re.compile(r"(?i)\b(authorization|x-api[-_]key|api[-_]key|proxy-authorization)(%3A|%3D)"
                        r"(%20)*((Bearer|Basic|Token)(%20|\+)+)?[^\s\"'&;]+")),            # URL-encoded
    (KEY, re.compile(r"\bBearer\s+\S+", re.I)),
    # name = value, "name": "value", ?name=value&: the value goes, the name stays; also with a prefix
    # (smtp_password=, DB_PASS:): \b alone never matched after the _
    (KEY, re.compile(r"(?i)(?P<pre>\b(?:[a-z0-9]+[-_])*(?:api[-_]?key|access[-_]?token|refresh[-_]?token|id[-_]?token|client[-_]?secret|"
                     r"aws[-_]secret[-_]access[-_]key|secret[-_]?key|secret|password|passwd|pass|pwd|passphrase|token|"
                     r"accountkey|sharedaccesskey|session(?:[-_]?id)?|sig|signature|key|credentials?)[\"']?\s*[:=]\s*[\"']?)"
                     + _V + "{3,}")),
    (KEY, re.compile(r"(?<![\w-])[A-Za-z0-9_-]{43}=")),       # a Fernet key (the master key), any first character
    # ^ before the prefix rules: "...C5L-rk-Abq...=" lost only its tail to the rk- rule, and the rest showed
    (KEY, re.compile(r"\b(sk|rk|pk|gw|fake|xai|ghp|gho|ghs|github_pat|glpat|xox[abpr]|gsk|nvapi|pplx|hf|r8)"
                     r"[-_][A-Za-z0-9_\-]{8,}")),
    (KEY, re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16,}\b|\bAIza[A-Za-z0-9_\-]{30,}")),
    (KEY, re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}(\.[A-Za-z0-9_\-]+)?")),
    (KEY, re.compile(r"(?<![\w])[0-9a-fA-F]{32,}(?![\w])")),                                 # hex keys
    # long runs mixing upper case, lower case and digits (base64 secrets, also with /, and base64url ones that
    # start with - or _); never starting right after / . ~ so paths, and lower-case names like unit or agent
    # names, stay
    (KEY, re.compile(r"(?<![\w/+=\-.~])[-_]*(?=[\w/+=\-]*[A-Z])(?=[\w/+=\-]*[a-z])(?=[\w/+=\-]*\d)"
                     r"[A-Za-z0-9][\w/+=\-]{19,}")),
    (QUOTE, re.compile(r"\"[^\"\n]{60,}\"|(?<![A-Za-z])'[^'\n]{60,}'(?![A-Za-z])|`[^`\n]{60,}`")),
]
# a quoted file name (tracebacks): kept. With spaces only when it names a Python file (a traceback's File "...");
# a space in the user's folder name (C:\Users\Ana María\...) took the file out of every traceback line
_FILE = re.compile(r"""^(["'`])(/|[A-Za-z]:\\|~/)(\S*|.*\.pyw?)\1$""")


def strip(text: str, quotes: bool = True, removed: dict | None = None) -> tuple[str, dict]:
    """Replace anything key-, token-, password-, header- or (with quotes) prompt-like with [removed].
    Returns (text, {reason: count})."""
    removed = {} if removed is None else removed

    def sub(label):
        def f(m):
            if label == QUOTE and _FILE.match(m.group(0)):
                return m.group(0)
            removed[label] = removed.get(label, 0) + 1
            pre = m.groupdict().get("pre") or ""
            return pre + "[removed]" + ("@" if pre.endswith("://") else "")
        return f
    for label, pat in _STRIP:
        if quotes or label != QUOTE:
            text = pat.sub(sub(label), text)
    return text, removed


def install_kind() -> str:
    from . import updater
    if os.name == "nt":
        return "Windows" + (" (installed app)" if getattr(sys, "frozen", False) else " (from source)")
    if sys.platform == "darwin":
        return "macOS" + (" (installed app)" if getattr(sys, "frozen", False) else " (from source)")
    if not getattr(sys, "frozen", False):
        return "Linux (from source or zip)"
    if updater.layout():
        return "Linux (one-line install)"
    if os.path.realpath(sys.executable).startswith("/opt/gorilla-warden/"):
        return "Linux (.deb package)"
    return "Linux (standalone app)"


def version() -> str:
    from .updatecheck import version_path
    try:
        with open(version_path()) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "development copy (no VERSION file)"


def log_lines(ddir: str | None, run=subprocess.run) -> list[str]:
    """Recent problem lines from Gorilla Warden's own log (the service's), newest last."""
    lines: list[str] = []
    try:
        if os.name == "nt" or sys.platform == "darwin":
            if os.name == "nt":
                path = os.path.join(ddir or "", "gorilla-warden.log")
            else:
                from . import service
                path = service.paths("macos")["log"]
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 256 * 1024))
                lines = f.read().decode("utf-8", "replace").splitlines()
        else:
            r = run(["journalctl", "--user", "-u", "gorilla-warden.service", "-n", "2000", "-o", "short-iso",
                     "--no-pager"], capture_output=True, text=True, timeout=15)
            lines = r.stdout.splitlines() if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return problem_lines(lines)


def problem_lines(lines: list[str]) -> list[str]:
    """The problem lines among a log's lines (warnings, failures, restarts, exceptions), newest last, capped."""
    return [l[:MAX_LINE] for l in lines if _PROBLEM.search(l)][-MAX_LOG_LINES:]


def blocked_lines(db, now: float, days: float = 7) -> list[str]:
    """Recent requests Gorilla Warden refused, with the reason (time, agent, status, reason; never content)."""
    from .guard import event_words
    out = []
    try:
        rows = db.execute("SELECT ts, tenant, agent, status, rules, error FROM requests WHERE ts>? AND "
                          "(rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%') ORDER BY ts DESC LIMIT ?",
                          (now - days * 86400, MAX_BLOCKED * 5)).fetchall()
    except Exception as e:     # never in the way of the report
        return [f"(couldn't read the request log: {type(e).__name__})"]
    for ts, tenant, agent, status, rules, err in rows:
        rule = [r for r in (rules or "").split(",") if r.startswith("blocked:") or r == "loop_halt"]
        if not rule:           # "blocked:" inside a pass-through path, not a refusal
            continue
        out.append(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))} {tenant}/{agent} HTTP {status} "
                   f"({rule[0]}): {event_words(rules, err)}")
        if len(out) >= MAX_BLOCKED:
            break
    return out


_SECRETISH = re.compile(r"(?i)key|secret|pass|token|cookie|auth")
# host names and addresses that would say who or where the user is (a Tailscale name, a mirror on a share):
# whether they're set is enough to find a problem
_SET_ONLY = ("public_url", "ui_allowed_hosts", "updates_url", "outbound_proxy")
# a Windows path also as Python writes it in an error message (C:\\Users\\Ana) and with forward slashes
_WSEP = r"(?:\\{1,2}|/)"
_USER_DIR = re.compile(r"(?i)(/home/|/Users/)([^/\s\"']+)|([A-Z]:" + _WSEP + r"(?:Users|Documents and Settings)" + _WSEP
                       + r")([^\\/\n\"']+)")
# a network share (\\server\share\...): the server's name and the folders say where the user is
_UNC = re.compile(r"(?<![^\s\"'(=\[])(?:\\{4}|\\{2})(?=[\w.-])[^\s\"']+")
_EMAIL = re.compile(r"(?<![\w.+:/-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# provider addresses shown as they are: anything else (a company gateway, a Tailscale name) only as "custom"
# (with the catalog's own addresses)
_PUBLIC_HOSTS = ("openrouter.ai", "api.x.ai", "generativelanguage.googleapis.com", "api.groq.com", "api.mistral.ai",
                 "api.deepseek.com", "api.together.xyz", "api.fireworks.ai")


def where(url) -> str:
    """A provider address for the report: public providers and this computer as they are, other hosts left out."""
    from urllib.parse import urlsplit
    from .providers.catalog import CATALOG
    public = _PUBLIC_HOSTS + tuple(urlsplit(p["base_url"]).hostname for p in CATALOG.values() if p.get("base_url"))
    if not url:
        return "none"
    try:
        u = urlsplit(str(url))
        host = (u.hostname or "").lower()
        port = f":{u.port}" if u.port else ""
    except ValueError:
        return "[custom address]"
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost") or \
            any(host == h or host.endswith("." + h) for h in public):
        return f"{u.scheme}://{u.hostname}{port}{u.path}"
    return f"{u.scheme}://[custom host]{port}{u.path}"


def conn_name(c) -> str:
    """A connection's name for the report, without a host where() leaves out: onboarding names a connection after
    its address ("Codex's endpoint (llm-gw.corp.example.com)")."""
    from urllib.parse import urlsplit
    name = str(c.name)
    if "[custom" in where(c.base_url):
        try:
            host = urlsplit(str(c.base_url)).hostname
        except ValueError:
            host = None
        if host:
            name = re.sub(re.escape(host), "[custom host]", name, flags=re.I)
    return name


def personal(text: str, removed: dict | None = None) -> str:
    """This computer's name and the user's name (also in home folders) replaced: journal lines start with the host
    name, paths and tracebacks hold the user's folder."""
    import getpass
    import socket
    removed = {} if removed is None else removed
    n = 0

    def user_dir(m):     # a Windows user folder's name may hold spaces ("Ana María"), a Unix one doesn't
        nonlocal n
        n += 1
        return (m.group(1) or m.group(3)) + "[user]"
    text = _USER_DIR.sub(user_dir, text)
    text, k = _UNC.subn(r"\\\\[network path]", text)
    n += k
    text, k = _EMAIL.subn("[email]", text)
    n += k
    hosts, users = set(), set()
    with contextlib.suppress(Exception):
        h = socket.gethostname()
        hosts |= {h, h.split(".")[0]}
    with contextlib.suppress(Exception):
        users.add(getpass.getuser())
    for name, label in sorted(([(x, "[this computer]") for x in hosts] + [(x, "[user]") for x in users]),
                              key=lambda p: len(p[0]), reverse=True):
        if len(name) < 3:        # "pc", "me": would take parts of ordinary words
            continue
        text, k = re.subn(r"(?i)(?<![\w.-])" + re.escape(name) + r"(?![\w-])", label, text)
        n += k
    if n:
        removed[PERSONAL] = removed.get(PERSONAL, 0) + n
    return text


def settings_lines(cfg=None, reg=None) -> list[str]:
    """The settings, with every key and token value left out: the config file's (as loaded) and the dashboard's.
    Stored API keys, agent tokens and their hashes, the admin password and mail passwords are never read here."""
    from dataclasses import asdict, fields, is_dataclass
    out = []
    if cfg is not None:
        out.append("Config file (as loaded):")
        for f in fields(cfg):
            v = getattr(cfg, f.name)
            if _SECRETISH.search(f.name) or f.name in ("db", "debug_dump_dir"):
                continue        # key_path, and folders that would show the user's name
            if f.name in _SET_ONLY:
                out.append(f"  {f.name}: {'set' if v else 'not set'}")
                continue
            if is_dataclass(v):
                v = {k: x for k, x in asdict(v).items() if x is not None}
                if not v:
                    continue
            elif f.name == "upstreams":
                v = {k: where(x) for k, x in v.items()}
            elif isinstance(v, dict):
                v = {k: asdict(x) if is_dataclass(x) else x for k, x in v.items()}
                if not v:
                    continue
            out.append(f"  {f.name} = {json.dumps(v, default=str)}")
    if reg is not None:
        try:
            out.append("Dashboard:")
            out.append(f"  armed: {'yes' if reg.mode() == 'on' else 'no (disarmed, watch only)'}")
            for c in reg.connections():
                out.append(f"  connection {conn_name(c)}: {c.provider}, {c.kind}, {where(c.base_url)}, "
                           f"key stored: {'yes' if c.has_key else 'no'}")
            names = {c.id: conn_name(c) for c in reg.connections()}
            agents = reg.agents()
            for a in agents[:MAX_AGENTS]:
                out.append(f"  agent {a.tenant}/{a.name}: team {a.team}, connection "
                           f"{names.get(a.connection_id, 'none (own sign-in)')}, "
                           f"{'on' if a.enabled else 'disabled'}, settings {json.dumps(a.settings)}")
            if len(agents) > MAX_AGENTS:
                out.append(f"  and {len(agents) - MAX_AGENTS} more agents")
            if hasattr(reg, "unknown_agents"):
                out.append(f"  limits for unknown agent names: {json.dumps(reg.unknown_agents())}")
                out.append(f"  total for all agents: {json.dumps(reg.total_limits())}")
        except Exception as e:  # never in the way of the report
            out.append(f"  (couldn't read the dashboard's settings: {type(e).__name__})")
    return out


def build(what: str = "", email: str = "", ddir: str | None = None, reg=None, alerts=None, now=None,
          lines: list[str] | None = None, blocked: list[str] | None = None,
          settings: list[str] | None = None) -> dict:
    """The report as text (what the user sees and edits) plus what was removed."""
    from . import updater
    now = time.time() if now is None else now
    removed: dict = {}
    # the user's own words: keys and headers out (pasted by mistake); quoted error messages stay
    what, _ = strip((what or "").strip()[:MAX_TEXT], quotes=False, removed=removed)
    email, _ = strip(" ".join((email or "").split())[:200], quotes=False, removed=removed)
    parts = ["Gorilla Warden bug report",
             f"Made: {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(now))}",
             "", "What happened (your words):", what or "(not filled in)",
             "", f"Reply to: {email or '(no email given)'}", ""]
    facts = [f"Version: {version()}",
             f"System: {_platform.system()} {_platform.release()} ({_platform.machine()})",
             f"Install: {install_kind()}"]
    if reg is not None:
        last = updater.message(updater.last(reg))
        if last:
            facts.append(f"Last update: {last}")
        err = updater.install_error(reg, (updater._json_setting(reg, "updates_try", {}) or {}).get("version"))
        if err:
            facts.append(f"Last update attempt: {err}")
    if alerts is not None:
        recent = [a for a in alerts.recent(50) if a.get("kind") == "warden"][:10]
        if recent:
            facts.append("Recent 'needs attention' notices:")
            facts += [f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(a['ts']))} {a['text']}" for a in recent]
    if blocked is not None:
        facts += ["", "Requests Gorilla Warden refused in the last 7 days (newest first):"] + \
                 ([f"  {l}" for l in blocked] or ["  (none)"])
    if settings is not None:
        facts += ["", "Settings (keys and tokens left out):"] + [f"  {l}" for l in settings]
    logs = log_lines(ddir) if lines is None else lines
    facts += ["", "Recent problem lines from Gorilla Warden's own log:"] + ([f"  {l}" for l in logs] or ["  (none)"])
    body, _ = strip(personal("\n".join(facts), removed), removed=removed)
    # each log line as it ends up in the report, for the preview to fold and unfold (initech, Oct 16)
    full_logs = [strip(personal(l))[0] for l in logs]
    text = "\n".join(parts) + "\n" + body + "\n"
    if removed:
        n = sum(removed.values())
        text += "\n" + f"{n} item{'s' if n != 1 else ''} removed automatically (" + \
            "; ".join(f"{c} {why}" for why, c in removed.items()) + ").\n"
    return {"text": text, "removed": removed, "email_to": REPORT_EMAIL, "log_lines": full_logs,
            "file_name": f"gorilla-warden-report-{time.strftime('%Y%m%d-%H%M', time.localtime(now))}.txt"}


# ------------------------------------------------------------------ the offer after something went wrong (plan 10)
CRASHES = "crashes.json"      # in the data folder, next to the database
KEEP_CRASHES = 20
OFFER_DAYS = 7                # older events aren't offered any more
KEEP_SEEN = 50
WIN_CTRL_C_EXIT = 0xC000013A   # Windows: ended by Ctrl+C / the console closing, as at shutdown: not a crash
_PARTS = {"dashboard": "the dashboard", "admission": "the shared limit checker"}


def _part(name: str) -> str:
    return _PARTS.get(name) or ("the proxy agents send to" if str(name).startswith("proxy") else str(name))


def crashes(ddir: str) -> list[dict]:
    try:
        with open(os.path.join(ddir, CRASHES), encoding="utf-8") as f:
            recs = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in recs if isinstance(r, dict) and isinstance(r.get("ts"), (int, float))] \
        if isinstance(recs, list) else []


def record_crash(ddir: str, name: str, code, now: float | None = None) -> None:
    """The supervisor (gw/app.py): a part of Gorilla Warden exited by itself and was restarted. Kept for offer().
    A clean exit, a Ctrl+C or a stop that reached the part before the supervisor (systemd signals the whole service)
    isn't a crash. Never raises."""
    if code in (0, -signal.SIGINT, -signal.SIGTERM, WIN_CTRL_C_EXIT):
        return
    try:
        recs = (crashes(ddir) + [{"ts": time.time() if now is None else now, "part": name, "code": code}])
        path = os.path.join(ddir, CRASHES)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(recs[-KEEP_CRASHES:], f)
        os.replace(path + ".tmp", path)
    except (OSError, TypeError, ValueError):
        pass


def _seen(reg) -> list:
    try:
        v = json.loads(reg.get_setting("report_offer_seen") or "[]")
    except ValueError:
        return []
    return [k for k in v if isinstance(k, str)] if isinstance(v, list) else []


def offer(reg, ddir: str | None, now: float | None = None) -> dict | None:
    """The newest thing that went wrong in the last OFFER_DAYS that the user hasn't been asked about yet: a part
    that crashed and was restarted, an update that was rolled back, an update that couldn't be installed. The
    dashboard then asks "Something went wrong. Want to send us a report?" once per event (dismiss()). Nothing is
    sent: the answer opens the same report form as the button. Only the last switch's outcome is kept, so a rollback
    followed by a good update before anyone opened the dashboard isn't offered any more."""
    from . import updater
    now = time.time() if now is None else now
    events: dict[str, tuple[float, str]] = {}
    for c in crashes(ddir) if ddir else []:
        how = ("stopped responding" if c.get("code") == "hung"     # the supervisor's Watchdog (gw/app.py)
               else f"stopped unexpectedly (exit code {c.get('code')})")
        events[f"crash:{c['ts']}"] = (c["ts"], f"Part of Gorilla Warden ({_part(c.get('part'))}) {how} "
                                               f"and was restarted.")
    res = updater.last(reg)
    if res and res.get("outcome") in ("rolled_back", "gave_up") and isinstance(res.get("finished"), (int, float)):
        events[f"rollback:{res.get('to')}"] = (res["finished"], updater.message(res) or "An update was rolled back.")
    t = updater._json_setting(reg, "updates_try", {})
    ver = t.get("version")
    if isinstance(t.get("error"), str) and isinstance(t.get("ts"), (int, float)) and f"rollback:{ver}" not in events:
        events[f"install:{ver}"] = (t["ts"], f"Installing the update to {ver} didn't work: {t['error'].rstrip('.')}.")
    seen = set(_seen(reg))
    fresh = [(ts, key, why) for key, (ts, why) in events.items()
             if key not in seen and now - OFFER_DAYS * 86400 < ts <= now + 300]
    if not fresh:
        return None
    ts, key, why = max(fresh)
    return {"key": key, "ts": ts, "why": why, "more": len(fresh) - 1}


def dismiss(reg, ddir: str | None, now: float | None = None) -> None:
    """The user answered the offer (made a report or said no): every event offered so far counts as asked."""
    keys = _seen(reg)
    for _ in range(KEEP_CRASHES + 2):     # at most every crash kept, a rollback and an install error
        o = offer(reg, ddir, now)
        if o is None:
            return
        keys.append(o["key"])
        reg.set_setting("report_offer_seen", json.dumps(keys[-KEEP_SEEN:]))
