# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Alerts (plan D6, free core): short notices when something needs the user's attention, shown on the dashboard,
as desktop notifications and, on Windows, as tray notices.

Made in the dashboard process from the live request events (gw/events.py) and the dashboard's own health checks:
  loop     Gorilla Warden stopped an agent repeating itself
  blocked  a block-mode limit or rule refused an agent's request
  limit    an agent went past a warn-mode limit (its requests still go through)
  nearing  an agent's usage reached guard.NEAR (80%) of a limit set to stop (its requests still go through)
  price    an agent with a dollar limit used a model with no price, so that limit can't count it (initech, Oct 19, 4b)
  repeating an agent sent the same request body REPEAT_N times within REPEAT_S seconds, each one answered (the initech,
           Oct 19, beta UI list item 7: a warning, not a stop; tool-call loops are stopped by the proxy as before)
  warden   Gorilla Warden itself has a problem (shared admission process down, request log can't be written)
  update   the daily check found a newer version (once per version; gw/updatecheck.py)
Each (kind, agent) alerts at most once per quiet period, so a runaway past its limit gives one notice, not one per
request. A notice carries no prompt or answer text and no credentials: kind, agent name, a short line. The line is the
rule's own reason, so for a spending limit it names the amount spent and the limit, as the request log does.

Desktop delivery:
  Linux    notify-send (when the user's session bus is reachable from the service)
  macOS    osascript "display notification"
  Windows  the service can't reach the desktop; the tray (gw/tray.py, runs as the signed-in user) polls
           GET /local/notices on the dashboard (loopback only, no sign-in: see notices_since) and shows each one.
Email: through the user's own mail server, when set up (gw/alertmail.py).

Kept across restarts (initech, Oct 18: a link to an alert from before a restart must still open it): the last KEEP
alerts in a small `alerts` table next to the dashboard's settings, with the same fields as above (no prompt or answer
text and no credentials; the short line is the rule's own reason, so it can name a limit and the amount past it, as
the request log in the same file does). Written by one background thread on its own connection: a database locked
by another program never holds up the dashboard's (and, in a single process, the proxy's) event loop. The quiet
periods start over with each dashboard start.

The caution light (initech, Oct 18; docs/beta-ui-list.md item 4), aviation style: the highest level among the alerts
since the user last acknowledged them. LEVELS: a stop (loop, blocked) is "warning" (red), a warn-mode limit, an
agent nearing a stopping limit, a dollar limit that can't count a model, an agent repeating the same request or a
Warden problem is "caution"
(yellow), an update offer doesn't light it. Acknowledging (opening the dashboard, the
tray's Acknowledge, opening the alert) turns it back to "ok" (green); the last acknowledged id is a setting, so the
light also survives a restart.
"""
import html
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from . import db as dbm
from .names import quoted

KINDS = ("loop", "blocked", "limit", "nearing", "price", "repeating", "warden", "update")
DEFAULT_KINDS = KINDS
QUIET_S = {"loop": 600.0, "blocked": 1800.0, "limit": 3600.0, "nearing": 3600.0, "price": 86400.0, "repeating": 600.0, "warden": 900.0, "update": 86400.0}
KEEP = 100
DESKTOP_PER_HOUR = 20     # pop-ups at most per hour: agents that change name per run past a shared limit are each new
TITLES = {"loop": "Loop stopped", "blocked": "Request blocked", "limit": "Limit passed (warning only)",
          "nearing": "Nearing a limit", "price": "No price for a model",
          "repeating": "Repeating the same request",
          "warden": "Gorilla Warden needs attention", "update": "New Gorilla Warden version"}
MAX_REASON = 160
MAX_FULL = 2000     # an email's copy of the text: whole, only bounded (initech, Oct 21: emails cut off "...repeated ca…")
LEVELS = {"loop": "warning", "blocked": "warning", "limit": "caution", "nearing": "caution", "price": "caution",
          "repeating": "caution", "warden": "caution"}
RANK = {"ok": 0, "caution": 1, "warning": 2}
# repeating: the same body answered REPEAT_N times within REPEAT_S. An SDK's own retries (2 by default in the
# OpenAI and Anthropic SDKs) follow a failed or refused request, which isn't counted, so they never add up to it
REPEAT_N, REPEAT_S = 5, 60.0
REPEAT_MAX = 20000     # answered requests kept per agent name for it (333 a second for REPEAT_S)
FIELDS = ("id", "ts", "kind", "agent", "title", "text", "boot")     # "full" isn't kept: emails go out at add()


def _clip(text: str, n: int = MAX_REASON) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def settings(reg) -> dict:
    """{"desktop": bool, "kinds": [...]} from the registry (defaults: desktop on, every kind). The kinds turned
    *off* are what's stored, so a kind added in a later version starts on."""
    import json
    desktop = reg.get_setting("alerts_desktop") != "off"
    try:
        off = set(json.loads(reg.get_setting("alerts_kinds_off") or "[]"))
    except (ValueError, TypeError):
        off = set()
    # the tray icon blinks a few seconds when a new warning comes (the initech's review 8, note 8): on unless turned off
    return {"desktop": desktop, "kinds": [k for k in DEFAULT_KINDS if k not in off],
            "blink": reg.get_setting("tray_blink") != "off"}


def save_settings(reg, desktop: bool, kinds, blink=None) -> dict:
    """blink: None leaves "Blink on new warnings" as it is."""
    import json
    if (not isinstance(desktop, bool) or not isinstance(kinds, list) or any(k not in KINDS for k in kinds)
            or blink is not None and not isinstance(blink, bool)):
        raise ValueError("bad alert settings")
    if blink is not None:
        reg.set_setting("tray_blink", "on" if blink else "off")
    reg.set_setting("alerts_desktop", "on" if desktop else "off")
    reg.set_setting("alerts_kinds_off", json.dumps([k for k in KINDS if k not in kinds]))
    return settings(reg)


def agent_words(key: str) -> str:
    """An alert's agent ("owner/name") as a sentence names it (gw/guard.py agent_label): '"coder"', or '"coder" (owner
    "initech")' when its owner isn't the default one; in quotes (gw/names.py, Nov 26)."""
    tenant, sep, name = str(key or "").partition("/")
    if not sep:
        return quoted(tenant)
    return quoted(name) if tenant == "default" else f"{quoted(name)} (owner {quoted(tenant)})"


def _about(who: str, reason: str) -> str:
    """The reason, led by the agent's name unless it already starts with it (the initech's plain words, Nov 18: not
    "coder: coder used ...")."""
    plain = who.replace('"', "")         # a reason written before names were quoted (Nov 26): "coder (owner initech) used ..."
    return reason if reason.startswith((who + " ", plain + " ")) else f"{who}: {reason}"


def _which_limit(text: str) -> str:
    """Which limit an alert's reason is about, in a few words: "its 1-hour limit", "the limit for all agents"."""
    t = text or ""
    if "all agents on this computer" in t:
        return "the limit for all agents"
    if ("owner " in t and "(all its agents)" in t) or "all of owner " in t:
        return "its owner's limit"
    if " job " in t or t.startswith("job ") or "job limit" in t:
        return "its job limit"
    if "last hour" in t or "1-hour" in t:
        return "its 1-hour limit"
    if "last 24 hours" in t or "24-hour" in t:
        return "its 24-hour limit"
    return "a limit"


def popup_text(a: dict) -> str:
    """A pop-up's line: short, so Windows doesn't cut it off (the initech's 0.6.3 install check, note b: "test1 stopped: over
    its 1-hour limit. Click Open to review."). The whole reason stays on the dashboard and in emails."""
    kind = a.get("kind")
    name = agent_words(str(a.get("agent") or ""))
    t = a.get("text") or ""
    open_ = " Click Open to review."
    if kind == "blocked":
        lim = _which_limit(t)
        what = f"over {lim}" if lim != "a limit" else "a request was refused"
        if "not allowed" in t or "isn't an allowed" in t or "allowed model" in t:
            what = "a model or call it isn't allowed"
        return f"{name} stopped: {what}.{open_}"
    if kind == "loop":
        return f"{name} stopped: it was repeating the same request.{open_}"
    if kind == "limit":
        return f"{name} is over {_which_limit(t)} (warning only).{open_}"
    if kind == "nearing":
        return f"{name} is nearing {_which_limit(t)}.{open_}"
    if kind == "price":
        return f"{name} used a model with no price.{open_}"
    if kind == "repeating":
        return f"{name} is sending the same request again and again.{open_}"
    return t


def popup_title(a: dict) -> str:
    """A pop-up's title with the alert's own time ("Loop stopped at 20:43"): a banner that waited on an idle screen
    still says when it happened (GNOME keeps it up until the user is back, and its "Just now" never updates: Oct 18)."""
    return f"{a['title']} at {time.strftime('%H:%M', time.localtime(a['ts']))}"


ACTION_WAIT_S = 12 * 3600      # how long a pop-up's Open button is waited on (a critical one stays until dismissed)


def _has_actions(exe: str) -> bool:
    """notify-send 0.7.10+ has --action (it then waits for the click and prints the action's name)."""
    try:
        out = subprocess.run([exe, "--help"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
        return "--action" in (out.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def desktop_sender(ui_url: str | None = None):
    """The way this OS shows a notification from this process, or None (Windows: the tray does it; a container
    has no desktop). Returns send(title, text, urgent=False, alert_id=None) -> None; never raises. `urgent` (a stop:
    the caution light's red) is a critical notice on Linux, which GNOME and KDE keep on screen until dismissed;
    macOS's osascript notices have no such level (the user's notification style decides).
    With ui_url (this computer's dashboard address) and an alert id, a Linux pop-up gets an Open button that opens
    that alert on the dashboard (#alert/<id>, details after sign-in; opening it acknowledges the caution light).
    notify-send then waits for the click, on the alert's own thread (AlertBook.add), up to ACTION_WAIT_S."""
    if os.environ.get("GW_CONTAINER") or sys.platform == "win32":   # sys.platform: tests can pretend another OS
        return None
    if os.environ.get("GW_NO_DESKTOP_ALERTS"):      # test instances (demo dry run): never on the person's screen
        return None
    if sys.platform == "darwin":
        exe = shutil.which("osascript")
        if not exe:
            return None
        # title and text as arguments, never pasted into the script: no quoting to get wrong
        argv = [exe, "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e", "end run"]
    else:
        exe = shutil.which("notify-send")
        if not exe:
            return None
        bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or (
            os.path.exists(os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "bus")) and os.environ.get("XDG_RUNTIME_DIR"))
        if not bus:
            return None
        argv = [exe, "--app-name=Gorilla Warden", "--"]
    opener = shutil.which("xdg-open") if ui_url and argv[-1] == "--" and _has_actions(exe) else None

    def send(title: str, text: str, urgent: bool = False, alert_id=None) -> None:
        cmd, wait = argv, 5
        if argv[-1] == "--":      # notify-send: most servers read the body as markup (an agent name "<a href=…>")
            text = html.escape(text, quote=False)
            opts = ["--urgency=critical"] if urgent else []
            if opener and isinstance(alert_id, int):
                opts.append("--action=open=Open")
                wait = ACTION_WAIT_S
            cmd = argv[:-1] + opts + ["--"]
        try:
            r = subprocess.run(cmd + [title, text], timeout=wait, check=False, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            if wait != 5 and (r.stdout or "").strip() == "open":
                # the address is this computer's dashboard and a number: nothing from the alert's text
                subprocess.run([opener, f"{ui_url.rstrip('/')}/#alert/{alert_id}"], timeout=30, check=False,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    return send


# also made by the system move's rebuild (sysmove.reference_db)
TABLE_SQL = ("CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, agent TEXT, title TEXT, "
             "text TEXT, boot TEXT)")

class AlertBook:
    """Recent alerts, in order, with ids that only grow. `boot` changes with each dashboard start, so a reader
    holding an id from before a restart knows to start over."""

    def __init__(self, reg=None, clock=time.time, sender=None, mailer=None, db: str | None = None):
        """db: the database file to keep alerts and the acknowledgement in (the registry's); None keeps them in
        memory only (tests), with the acknowledgement in reg's settings."""
        self.reg, self.clock, self.sender, self.mailer = reg, clock, sender, mailer
        self.boot = secrets.token_hex(4)
        self.items: deque = deque(maxlen=KEEP)
        self._next = 1
        self._ack = 0                            # last acknowledged id (setting "alerts_ack")
        self.db = self._writer = None
        if db:
            self._load(db)
        elif reg is not None:
            try:
                self._ack = int(reg.get_setting("alerts_ack") or 0)
            except (TypeError, ValueError, dbm.Error):
                pass
        # ids that start over (a new database) must not hide every new alert behind an old acknowledgement
        self._ack = min(self._ack, self._next - 1)
        self._last: dict[tuple, float] = {}      # (kind, agent) -> when it last alerted
        self._open: set = set()                  # warden problems currently going on (alert once per spell)
        self._settings = None                    # (monotonic time, settings)
        self._popped: list[float] = []           # when desktop notices were shown (DESKTOP_PER_HOUR)
        self._seen: dict[str, tuple] = {}       # agent -> ((time, body hash) of its answered requests in the last
        #                                         REPEAT_S, oldest first; body hash -> copies among them)
        self._stopped: dict[str, float] = {}     # agent -> its last refusal (even with those alerts off): see on_event

    SETTINGS_TTL_S = 5.0

    def _load(self, path: str) -> None:
        """The alerts and the acknowledgement kept from earlier runs. A database that can't be read or written
        (locked, read-only) only means they aren't kept: never a failed start. Reads only (WAL: they never wait for
        a lock); a missing table is made by the writer thread."""
        try:
            self.db = dbm.connect(path)
        except dbm.Error:
            return
        try:
            rows = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM alerts ORDER BY id DESC LIMIT {KEEP}").fetchall()
        except dbm.Error:
            rows = []
        try:
            r = self.db.execute("SELECT value FROM ui_settings WHERE key='alerts_ack'").fetchone()
            self._ack = int(r[0]) if r and r[0] else 0
        except (dbm.Error, TypeError, ValueError):
            pass
        for r in reversed(rows):
            self.items.append(dict(zip(FIELDS, r)))
        if self.items:
            self._next = self.items[-1]["id"] + 1
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="gw-alerts")
        self._writer.submit(self._write, [
            (TABLE_SQL, ()),
            ("CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT)", ())])  # registry.SCHEMA's

    def _write(self, statements) -> None:
        """On the writer thread, in order. A failure loses only this write (shown all the same, not kept)."""
        for sql, args in statements:
            try:
                self.db.execute(sql, args)
            except dbm.Error:
                return

    def _later(self, statements) -> None:
        if self._writer is not None:
            try:
                self._writer.submit(self._write, statements)
            except RuntimeError:        # closed (shutting down)
                pass

    def _keep(self, a: dict) -> None:
        self._later([(f"INSERT INTO alerts({', '.join(FIELDS)}) VALUES({', '.join('?' * len(FIELDS))})",
                      tuple(a[f] for f in FIELDS)),
                     ("DELETE FROM alerts WHERE id <= ?", (a["id"] - KEEP,))])

    def clear(self) -> None:
        """Delete every kept alert (the dashboard's Delete all history now). Ids keep growing from here, so a tray
        or tab holding one stays in step, and the light goes green (all acknowledged)."""
        self.items.clear()
        self._ack = self._next - 1
        if self.db is not None:
            self._later([("DELETE FROM alerts", ()),
                         ("INSERT INTO ui_settings VALUES('alerts_ack', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(self._ack),))])
        elif self.reg is not None:
            try:
                self.reg.set_setting("alerts_ack", str(self._ack))
            except dbm.Error:
                pass

    def flush(self) -> None:
        """Wait for the writes so far (tests; close)."""
        if self._writer is not None:
            try:
                self._writer.submit(lambda: None).result(30)
            except RuntimeError:
                pass

    def close(self) -> None:
        if self._writer is not None:
            self._writer.shutdown(wait=True)
            self._writer = None
        if self.db is not None:
            try:
                self.db.close()
            except dbm.Error:
                pass
            self.db = None

    def settings(self) -> dict:
        """Cached for a few seconds: a kind that's off is asked about on every matching request event."""
        if self.reg is None:
            return {"desktop": True, "kinds": list(DEFAULT_KINDS), "blink": True}
        now = time.monotonic()
        if self._settings is None or now - self._settings[0] > self.SETTINGS_TTL_S:
            self._settings = (now, settings(self.reg))
        return self._settings[1]

    def changed(self) -> None:
        """Settings saved: read them again at the next use."""
        self._settings = None

    def add(self, kind: str, agent: str | None, text: str, key: str | None = None, always: bool = False) -> dict | None:
        """Record an alert unless the same (kind, agent) alerted within its quiet period, or the user turned this
        kind off (always: shown all the same, e.g. what the move to the system install reset, where the kinds turned
        off came from a folder an agent could change). Returns the alert, or None."""
        now = self.clock()
        k = (kind, key or agent or "")
        # 0 <=: a clock set back (NTP) mustn't put the last alert in the future and silence this one for hours
        if 0 <= now - self._last.get(k, -1e18) < QUIET_S.get(kind, 600.0):
            return None
        st = self.settings()
        if kind not in st["kinds"] and not always:
            return None
        if len(self._last) >= 10 * KEEP:          # one entry per agent name ever seen: drop those past their quiet period
            self._last = {x: t for x, t in self._last.items()
                          if 0 <= now - t < QUIET_S.get(x[0], 600.0)}
        self._last[k] = now
        a = {"id": self._next, "ts": now, "kind": kind, "agent": agent, "title": TITLES.get(kind, "Gorilla Warden"),
             "text": _clip(text), "full": _clip(text, MAX_FULL),     # pop-ups and the dashboard: text; emails: full
             "boot": self.boot}
        self._next += 1
        self.items.append(a)
        self._keep(a)
        self._popped = [t for t in self._popped if 0 <= now - t < 3600]    # a clock set back drops the "future" ones
        if st["desktop"] and self.sender is not None and len(self._popped) < DESKTOP_PER_HOUR:
            self._popped.append(now)                   # a few seconds at worst: never on the event loop
            threading.Thread(target=self.sender, args=(popup_title(a), popup_text(a), LEVELS.get(kind) == "warning",
                                                       a["id"]), daemon=True).start()
        if self.mailer is not None:                    # its own on/off and hourly cap (gw/alertmail.py)
            self.mailer.alert(a)
        return a

    def on_event(self, ev: dict) -> dict | None:
        """A live request event (gw/events.py): a "done" with outcome loop / blocked / warn makes an alert, and so
        does one that went through nearing a stopping limit (its "near" line, gw/guard.py NEAR)."""
        if ev.get("type") != "done":
            return None
        agent, reason = str(ev.get("agent") or "?"), _clip(ev.get("reason") or "", MAX_FULL)   # add() shortens
        who = agent_words(agent)
        if ev.get("unpriced") and ev.get("outcome") in ("ok", "warn", "watch"):
            # once a day per agent and model; the request's own outcome (a warn-mode limit) alerts as well below
            m = _clip(str(ev["unpriced"]), 40)
            self.add("price", agent, f"{who} used {m}, which has no price: its requests count as $0, so its "
                     "dollar limit can't count them. Its token limits still apply.",
                     key=f"{agent} {m}")
        o = ev.get("outcome")
        if ev.get("same") and o in ("ok", "warn", "watch"):
            n = self._repeats(agent, str(ev["same"]))
            if n >= REPEAT_N:     # a warn-mode limit on the same request alerts as well below
                self.add("repeating", agent, f"{who} sent the same request {n} times in "
                         f"{int(REPEAT_S)} seconds, each one answered. Nothing was stopped.")
        if o in ("loop", "blocked"):
            if len(self._stopped) >= 10 * KEEP:
                self._stopped.clear()
            self._stopped[agent] = self.clock()
        if o == "loop":
            return self.add("loop", agent, f"{who} was repeating the same request; Gorilla Warden stopped it."
                            + (f" {reason}" if reason else ""))
        if o == "blocked":
            return self.add("blocked", agent, _about(who, reason or "a limit or rule refused the request."))
        if o == "watch":    # switched off (watch only, initech, Nov 13): flagged, not acted on
            return self.add("limit", agent, _about(who, reason or "past a limit set to stop.")
                            + " Watch only: not stopped (an armed Warden would have stopped it).")
        if o == "warn":
            return self.add("limit", agent, _about(who, reason or "past a limit set to warn.")
                            + " Its requests still go through.")
        if o == "ok" and ev.get("near"):
            if 0 <= self.clock() - self._stopped.get(agent, -1e18) < QUIET_S["blocked"]:
                return None     # already stopped: a request checked before the stop and answered after it is old news
            # once per limit's scope ("agent initech/a", "all agents on this computer"): agents sharing a total give one;
            # a job's limit counts as its agent's (an agent that starts a job per run: one alert, not one per run)
            near, tail = str(ev["near"]), ". Its requests stop at the limit."
            scope = near.split(" used ", 1)[0]
            key = "job limits of " + scope.split(" of ", 1)[1] if scope.startswith("job ") and " of " in scope else scope
            head = "" if near.startswith((who + " ", who.replace('"', "") + " ")) else f"{who}: "
            return self.add("nearing", agent, head + _clip(near, max(40, MAX_REASON - len(head) - len(tail))) + tail, key=key)
        return None

    def _repeats(self, agent: str, same: str) -> int:
        """Count this answered body among the agent's last REPEAT_S seconds; returns how many copies there are.
        Counted by time, not by a number of entries (audit F-009: the last 200 entries hid a repeat behind
        60 other requests between copies): every answered request of the last REPEAT_S stays counted, up to
        REPEAT_MAX per agent name (an agent name past REPEAT_MAX / REPEAT_S requests a second drops its oldest)."""
        now = self.clock()
        seen = self._seen.get(agent)
        if seen is None:
            if len(self._seen) >= 10 * KEEP:      # one entry per agent name: drop those quiet for REPEAT_S
                self._seen = {a: d for a, d in self._seen.items() if d[0] and 0 <= now - d[0][-1][0] < REPEAT_S}
                if len(self._seen) >= 10 * KEEP // 2:
                    # still that many active names: keep the most recently active half, so the table stays bounded
                    # and this rebuild runs once per 5 * KEEP new names, not on every one (post-audit review, Nov 3:
                    # 20,000 names took 17 s and kept all 20,000)
                    keep = sorted(self._seen.items(), key=lambda i: i[1][0][-1][0])[-(10 * KEEP // 2):]
                    self._seen = dict(keep)
            seen = self._seen[agent] = (deque(), {})
        order, counts = seen
        while order and (len(order) >= REPEAT_MAX or not 0 <= now - order[0][0] < REPEAT_S):
            _, old = order.popleft()        # a clock set back drops the "future" ones too
            if counts[old] <= 1:
                del counts[old]
            else:
                counts[old] -= 1
        order.append((now, same))
        counts[same] = n = counts.get(same, 0) + 1
        return n

    def problem(self, key: str, active: bool, text: str) -> dict | None:
        """A Warden health condition (key) seen as active or not: one alert when it starts, none while it lasts."""
        if not active:
            self._open.discard(key)
            return None
        if key in self._open:
            return None
        a = self.add("warden", None, text, key=key)
        if a is not None:       # suppressed (quiet period, kind off): try again while it lasts
            self._open.add(key)
        return a

    def update_offer(self, offer: dict | None) -> dict | None:
        """The daily check's offer (gw/updatecheck.py offer()): one alert per version, also across restarts."""
        if not offer or self.reg is None:
            return None
        urgent = offer.get("urgency") == "urgent"
        seen = offer["version"] + (" urgent" if urgent else "")     # re-issued as an urgent fix: alert again
        if self.reg.get_setting("alerts_update_seen") == seen:
            return None
        a = self.add("update", None, f"Version {offer['version']} is available"
                     + (" (urgent fix)" if urgent else "") + ". See the dashboard, Settings tab."
                     + (f" {offer['notes']}" if offer.get("notes") else ""), key=seen)
        if a is not None:
            self.reg.set_setting("alerts_update_seen", seen)
        return a

    def recent(self, n: int = 20) -> list[dict]:
        return list(self.items)[-n:][::-1]

    def get(self, aid) -> dict | None:
        return next((a for a in self.items if a["id"] == aid), None)

    def since(self, after: int, boot: str | None) -> list[dict]:
        """Alerts after id `after`; if `boot` isn't this dashboard's (it restarted since), the ones made since this
        start (the kept ones from before were shown then)."""
        if boot != self.boot:
            return [a for a in self.items if a["boot"] == self.boot]
        return [a for a in self.items if a["id"] > after]

    # ------------------------------------------------------------ the caution light
    def acked(self) -> int:
        return self._ack

    def light(self) -> dict:
        """{"level": "ok" | "caution" | "warning", "count": unacknowledged alerts that light it, "last": the newest
        of them (what an Acknowledge acknowledges, so one that came after the user looked stays lit), "alert": the
        newest of the top level (id, kind, title, ts) or None}."""
        ack = self.acked()
        lit = [a for a in self.items if a["id"] > ack and a["kind"] in LEVELS]
        level = max((LEVELS[a["kind"]] for a in lit), key=RANK.get, default="ok")
        top = next((a for a in reversed(lit) if LEVELS[a["kind"]] == level), None)
        return {"level": level, "count": len(lit), "last": lit[-1]["id"] if lit else 0,
                "alert": {k: top[k] for k in ("id", "kind", "title", "ts")} if top else None}

    def ack(self, upto=None) -> dict:
        """Acknowledge the alerts up to id `upto` (all of them when None). Only ever moves forward, and not past
        the newest alert: an acknowledgement can't hide alerts that haven't happened yet."""
        last = self._next - 1
        try:
            upto = last if upto is None else min(int(upto), last)
        except (TypeError, ValueError):
            raise ValueError("bad alert id")
        if upto > self._ack:
            self._ack = upto
            if self.db is not None:      # on the writer thread; a failure: acknowledged until the next restart
                self._later([("INSERT INTO ui_settings VALUES('alerts_ack', ?) "
                              "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(upto),))])
            elif self.reg is not None:
                try:
                    self.reg.set_setting("alerts_ack", str(upto))
                except dbm.Error:
                    pass
        return self.light()


def light_view(book: AlertBook, light: dict | None = None) -> dict:
    """The tray's light (GET /local/light): loopback only, no sign-in, like notices_since. `url` opens the alert
    on the dashboard (the link carries only its id; the details need the sign-in). `light`: the dashboard's
    (gw/ui.py, with the Agent Alert System's entries), else the book's own."""
    v = dict(light) if light is not None else book.light()
    v["boot"] = book.boot
    f = v.get("fleet") or {}
    v["url"] = (f"/#alert/{v['alert']['id']}" if v["alert"]
                else "/#fleet" if f.get("red") or f.get("yellow") else "/")
    return v


def notices_since(book: AlertBook, after, boot) -> dict:
    """The tray's view (GET /local/notices): {"boot", "last", "desktop", "notices"}. No sign-in, loopback only, so
    any program on this computer can read it: only kind, agent name, time and the short line (no content or keys;
    a spending limit's line names the amount spent and the limit, as audit/NETWORK.md says). Empty while desktop
    notifications are off."""
    try:
        after = max(0, int(after or 0))
    except (TypeError, ValueError):
        after = 0
    st = book.settings()
    items = book.since(after, boot) if st["desktop"] else []
    last = book.items[-1]["id"] if book.items else 0
    return {"boot": book.boot, "last": last, "desktop": st["desktop"],
            "notices": [{"id": a["id"], "ts": a["ts"], "kind": a["kind"], "title": popup_title(a), "text": popup_text(a)}
                        for a in items[-5:]], "more": max(0, len(items) - 5)}
