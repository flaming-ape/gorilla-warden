# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows tray icon: shows whether Gorilla Warden is running, opens the dashboard, and connects or disconnects
the programs on this computer (onboarding O1, gw/connect.py).

The service runs as LocalSystem and can't show anything on the desktop, so the tray is a small separate
process for the signed-in user (`gorilla-warden tray`, started at login by the installer). It checks that the
proxy's port on 127.0.0.1 accepts connections and opens the dashboard in the browser. Because it runs as the
user (the service can't write into a user's profile), it is also where agents are connected: "Connect <program>"
points the program's own settings at Gorilla Warden (backup in the user's own data folder), and "Disconnect all"
sends every program straight to its provider again: the way back when Gorilla Warden isn't running.
It also shows the dashboard's alerts (gw/alerts.py: loop stopped, request blocked, limit passed, Warden trouble) as
Windows notifications, read from the dashboard's /local/notices (this computer only, no sign-in), and is the caution
light (beta UI list item 4): the icon blinks yellow ("!") after a warn-mode limit or a Warden problem and red (stop
square) after a stop, until the user acknowledges (Acknowledge in the menu, or opening the alert or the dashboard).
A click on a lit icon opens the newest alert's details. Read from /local/light, acknowledged with /local/light/ack.
Uses pywin32's own tray API (already a Windows dependency): no extra packages.
"""
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from urllib.parse import urlparse

POLL_S = 5.0
BLINK_S = 1.0       # the lit icon and the plain one take turns, about once a second
# a new warning: green and red take turns this long, then red and faded red keep taking turns until it's
# acknowledged (the initech's 0.6.2 install test, note 3; was: solid red after these seconds). "Blink on new warnings" off:
# solid red
BLINK_FOR = 6.0
TRAY_ICONS = ("armed", "warning", "warning-dim", "watch", "off")


def probe(proxy_url: str, timeout: float = 1.5) -> bool:
    """Is the proxy listening? Loopback only: a TCP connect to 127.0.0.1 on the proxy's port (::1 for a proxy
    address [::1], see urls)."""
    u = urlparse(proxy_url)
    try:
        with socket.create_connection(("::1" if u.hostname == "::1" else "127.0.0.1", u.port or 8790),
                                      timeout=timeout):
            return True
    except OSError:
        return False


LIGHT_WORDS = {"caution": "Caution", "warning": "Stopped"}


def tooltip(running: bool, light: dict | None = None) -> str:
    """At most 127 characters (Windows' limit). A lit light says what and when ("Stopped: Loop stopped at 20:43")."""
    if not running:
        return ("Gorilla Warden isn't running: agents sent through it can't reach their providers. Restart the "
                "computer to start it again.")
    a = (light or {}).get("alert")
    f = (light or {}).get("fleet") or {}
    if not a and light and light.get("level") in LIGHT_WORDS and (f.get("red") or f.get("yellow")):
        # lit only by the Agent Alert System's entries not yet acknowledged (initech, Nov 4)
        n = int(f.get("red") or 0) + int(f.get("yellow") or 0)
        return (f"Gorilla Warden. {LIGHT_WORDS[light['level']]}: {n} fleet alert{'s' if n != 1 else ''} not "
                "acknowledged. Click to see them")[:127]
    if not a or light.get("level") not in LIGHT_WORDS:
        return "Gorilla Warden: " + state_words(light)
    when = time.strftime("%H:%M", time.localtime(float(a.get("ts") or 0)))
    more = int(light.get("count") or 1) - 1
    return (f"Gorilla Warden. {LIGHT_WORDS[light['level']]}: {a.get('title') or 'alert'} at {when}"
            + (f" (+{more} more)" if more > 0 else "") + ". Click for details")[:127]


def icon_path(running: bool = True, level: str = "ok") -> str:
    """The app icon (gw/static/gorilla-warden.ico, the orange ape head: packaging/make_app_icon.py), for the
    notifications' registration. The tray's own icons by state: tray_icon_path."""
    import os
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "gorilla-warden.ico")


def tray_icon_path(name: str) -> str:
    """The tray's icon for a state (TrayState.icon_name): gw/static/tray-<name>.ico, made by packaging/make_app_icon.py:
    armed (green, happy), warning (red, angry), watch (yellow with an eye and a dark outline), off (grey)."""
    import os
    if name not in TRAY_ICONS:
        name = "armed"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", f"tray-{name}.ico")


def status_line(running, light: dict | None = None) -> str:
    """The menu's first line (greyed): the state at a glance, not only in the tooltip (the initech's Sandbox test, #9)."""
    if running is None:
        return "Gorilla Warden: checking..."
    if not running:
        return "Gorilla Warden: NOT running. Agents pointed at it can't connect"
    return "Gorilla Warden: " + state_words(light)


def state_words(light: dict | None) -> str:
    """Armed or Disarmed and the alerts not yet acknowledged (the initech's review 8, note 7d): "Armed · 2 warnings",
    "Armed · all clear", "Disarmed · Watch only". A dashboard from before the light carried its mode: "running"."""
    mode = (light or {}).get("mode")
    if mode == "off":
        return "Disarmed · Watch only"
    if mode != "on":
        return "running"
    n = int((light or {}).get("count") or 0) if (light or {}).get("level") in LIGHT_WORDS else 0
    return f"Armed · {n} warning{'s' if n != 1 else ''}" if n else "Armed · all clear"


def local_json(url: str, post: dict | None = None) -> dict:
    """A plain GET (or, with `post`, a POST of that JSON with the X-GW-Tray header /local/light/ack asks for) to
    127.0.0.1 on the dashboard's port, whatever the address says (no HTTP library: the core has no way to reach
    anything else, tests/test_limits.py)."""
    import json
    u = urlparse(url)
    port = u.port or 8780
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=2)
        host = f"127.0.0.1:{port}"
    except OSError:        # a dashboard on "::" or "::1" (IPv6 only): the other loopback address
        s = socket.create_connection(("::1", port), timeout=2)
        host = f"[::1]:{port}"
    target = u.path + (f"?{u.query}" if u.query else "")
    if post is None:
        req = f"GET {target} HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
    else:
        body = json.dumps(post).encode("utf-8")
        req = (f"POST {target} HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\nX-GW-Tray: 1\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode("ascii") + body
    with s:
        s.sendall(req)
        buf = b""
        while len(buf) < 256 * 1024:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    if head.split(b" ", 2)[1:2] != [b"200"]:
        raise OSError("dashboard answered " + head[:40].decode("latin-1", "replace"))
    return json.loads(body.decode("utf-8"))


class LightReader:
    """The caution light from the dashboard (gw/alerts.py light_view, GET /local/light). `light` is the last answer
    ({"level": "ok"} until one comes, or when the dashboard stops answering: a stale red mustn't blink on)."""

    OFF = {"level": "ok", "count": 0, "last": 0, "alert": None, "url": "/"}

    def __init__(self, ui_url: str, fetch=None, clock=time.monotonic):
        self.ui_url, self.fetch, self.clock = ui_url.rstrip("/"), fetch or local_json, clock
        self.light, self.error = dict(self.OFF), None
        # when a new warning last came (a newer alert, or more not acknowledged), for the few seconds' blink; the
        # ones already there when the tray starts don't blink
        self.new_at, self._seen = None, None

    @property
    def lit(self) -> bool:
        return self.light.get("level") in LIGHT_WORDS

    def poll(self) -> bool:
        """Returns True if the level changed."""
        before = self.light.get("level")
        self.error = None
        try:
            d = self.fetch(self.ui_url + "/local/light")
            if d.get("level") not in ("ok",) + tuple(LIGHT_WORDS):
                raise ValueError(f"unknown level {d.get('level')!r}")
            self.light = d
            seen = (d.get("boot"), int(d.get("last") or 0), int(d.get("count") or 0))
            if self._seen is not None and d.get("level") in LIGHT_WORDS and (
                    seen[0] != self._seen[0] or seen[1] > self._seen[1] or seen[2] > self._seen[2]):
                self.new_at = self.clock()
            self._seen = seen
        except Exception as e:     # dashboard not up, or one from before the light: unlit
            self.error = f"{type(e).__name__}: {e}"[:200]
            self.light = dict(self.OFF)
        return self.light.get("level") != before

    def alert_url(self) -> str:
        """Where a click goes: the newest alert's details when lit (opening it acknowledges), else the dashboard."""
        url = str(self.light.get("url") or "/")
        return self.ui_url + (url if self.lit and (url.startswith("/#alert/") or url == "/#fleet") else "/")

    def ack(self) -> None:
        """Acknowledge what the light showed (up to its newest alert, so a later one stays lit), and the fleet
        entries."""
        try:
            # "fleet": the Agent Alert System's entries too (initech, Nov 4: they keep the light lit until acknowledged)
            up = {"upto": int(self.light.get("last") or 0), "fleet": True}
            self.light = self.fetch(self.ui_url + "/local/light/ack", post=up)
            self.error = None
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"[:200]


class Notice(tuple):
    """(title, text), as before, plus the alert's id and kind (None for the "more alerts" line)."""
    def __new__(cls, title: str, text: str, alert_id=None, kind=None):
        n = super().__new__(cls, (title, text))
        n.alert_id, n.kind = alert_id, kind
        return n

    @property
    def urgent(self) -> bool:
        """A stop (the caution light's red): its toast stays on screen until dismissed."""
        from .alerts import LEVELS
        return LEVELS.get(str(self.kind)) == "warning"


class NoticeReader:
    """New alerts from the dashboard (gw/alerts.py, GET /local/notices), to show as tray notices. The first answer
    only sets the starting point: alerts from before the tray started aren't shown again at each sign-in. At most
    DESKTOP_PER_HOUR pop-ups an hour, as the service shows them on Linux and macOS (gw/alerts.py AlertBook.add)."""

    def __init__(self, ui_url: str, fetch=None, clock=time.monotonic):
        self.ui_url, self.fetch, self.clock = ui_url.rstrip("/"), fetch or self._fetch, clock
        self.after, self.boot, self.error = None, None, None
        self.shown: list[float] = []        # when pop-ups were shown, the last hour

    @staticmethod
    def _fetch(url: str) -> dict:
        return local_json(url)

    def poll(self) -> list[Notice]:
        """[Notice(title, text)] to show now; [] when there's nothing new or the dashboard doesn't answer."""
        from urllib.parse import urlencode
        first = self.after is None
        self.error = None
        try:
            d = self.fetch(f"{self.ui_url}/local/notices?" + urlencode({"after": self.after or 0, "boot": self.boot or ""}))
            last, boot = int(d.get("last") or 0), str(d.get("boot") or "")
            notices = [Notice(str(n.get("title") or "Gorilla Warden"), str(n.get("text") or ""),
                              n.get("id") if isinstance(n.get("id"), int) else None, n.get("kind"))
                       for n in d.get("notices") or []]
            more = int(d.get("more") or 0)
        except Exception as e:     # dashboard not up, or an old one without notices: try again next time
            self.error = f"{type(e).__name__}: {e}"[:200]
            return []
        self.after, self.boot = last, boot
        if first:
            return []
        from .alerts import DESKTOP_PER_HOUR
        now = self.clock()
        self.shown = [t for t in self.shown if 0 <= now - t < 3600]
        room = DESKTOP_PER_HOUR - len(self.shown)
        if room <= 0:
            return []
        if len(notices) + bool(more) > room:      # the last pop-up of the hour says there are more
            more += len(notices) - (room - 1)
            notices = notices[:room - 1]
        if more:
            notices.append(Notice("Gorilla Warden", f"{more} more alert{'s' if more != 1 else ''}: see the dashboard."))
        self.shown += [now] * len(notices)
        return notices


# the app ID Windows files our notifications under. A new one in 0.6.4 (the initech's 0.6.3 install check, note b): the
# header of 0.6.3's toasts kept Windows' generic icon on an upgraded PC, most likely as Windows had already filed the
# old ID with 0.6.2's icon; a new ID is filed afresh with the ape. The old ID's key is removed (OLD_APP_IDS).
APP_ID = "FlamingApe.GorillaWarden.Notices"
OLD_APP_IDS = ("FlamingApe.GorillaWarden",)

# A real Windows notification (toast), kept in the notification centre even when Windows holds banners back (Do not
# disturb, the quiet hour after a first sign-in), unlike a tray balloon, which is then dropped (seen on Windows 11,
# harness/vm_boot_windows.py --desktop). Title and text come in through environment variables and go in as text
# nodes, so nothing in them is read as XML or as a command.
# With GW_TOAST_URL (this computer's dashboard, #alert/<id>: toast_url), a click on the toast opens that alert
# (protocol activation; opening it acknowledges the caution light). With GW_TOAST_URGENT (a stop: the light's red),
# scenario "reminder", which Microsoft's toast schema says "will be displayed pre-expanded and stay on the user's
# screen till dismissed", but is "silently ignored unless there's a toast button action": hence Open and Dismiss.
# Attributes are set through the DOM too. Focus / Do not disturb can still hold it back: Windows' rule.
TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
if ($env:GW_TOAST_ICON) {
    $i = $x.CreateElement('image')
    $i.SetAttribute('placement', 'appLogoOverride'); $i.SetAttribute('src', $env:GW_TOAST_ICON)
    [void]$x.GetElementsByTagName('binding').Item(0).AppendChild($i)
}
$t = $x.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($x.CreateTextNode($env:GW_TOAST_TITLE))
[void]$t.Item(1).AppendChild($x.CreateTextNode($env:GW_TOAST_TEXT))
$top = $x.DocumentElement
if ($env:GW_TOAST_URL) { $top.SetAttribute('launch', $env:GW_TOAST_URL); $top.SetAttribute('activationType', 'protocol') }
if ($env:GW_TOAST_URGENT -eq '1') {
    $top.SetAttribute('scenario', 'reminder')
    $acts = $x.CreateElement('actions')
    [void]$top.AppendChild($acts)
    if ($env:GW_TOAST_URL) {
        $a = $x.CreateElement('action')
        $a.SetAttribute('content', 'Open'); $a.SetAttribute('activationType', 'protocol'); $a.SetAttribute('arguments', $env:GW_TOAST_URL)
        [void]$acts.AppendChild($a)
    }
    $d = $x.CreateElement('action')
    $d.SetAttribute('content', 'Dismiss'); $d.SetAttribute('activationType', 'system'); $d.SetAttribute('arguments', 'dismiss')
    [void]$acts.AppendChild($d)
}
if ($env:GW_TOAST_PRINT) { $x.GetXml(); exit 0 }
$n = [Windows.UI.Notifications.ToastNotification]::new($x)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:GW_TOAST_APP).Show($n)
"""


_TOAST_URL = re.compile("http://" + re.escape("127.0.0.1") + r":\d{1,5}/(#alert/\d{1,12})?")


def toast_url(ui_url: str, alert_id) -> str | None:
    """Where a click on an alert's toast goes: this computer's dashboard at that alert, or None. Only exactly that
    shape (loopback, a port, a number): the toast hands it to the default browser."""
    try:
        url = f"{ui_url.rstrip('/')}/" + (f"#alert/{int(alert_id)}" if alert_id is not None else "")
    except (TypeError, ValueError):
        return None
    return url if _TOAST_URL.fullmatch(url) else None


def toast_command(title: str, text: str, app_id: str = APP_ID, url: str | None = None,
                  urgent: bool = False) -> tuple[list[str], dict]:
    """The hidden PowerShell call that shows one toast, and the environment it reads its words from. `url`
    (toast_url's): a click opens it; `urgent`: it stays on screen until dismissed (TOAST_PS)."""
    import os
    import pathlib
    import re
    # Windows' own PowerShell by full path (not whatever the working folder or PATH offers); control characters
    # out (not valid in XML, and NUL can't be in an environment variable)
    ps = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "WindowsPowerShell", "v1.0",
                      "powershell.exe")
    clean = lambda v, n: re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", v)[:n]   # noqa: E731
    cmd = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", TOAST_PS]
    icon = toast_icon_path()
    env = {"GW_TOAST_TITLE": clean(title, 200), "GW_TOAST_TEXT": clean(text, 600), "GW_TOAST_APP": app_id,
           # the ape head beside the text (the initech's 0.6.2 install test, note 4: Windows showed its generic icon)
           "GW_TOAST_ICON": pathlib.Path(icon).as_uri() if os.path.exists(icon) else "",
           "GW_TOAST_URL": url if url and _TOAST_URL.fullmatch(url) else "", "GW_TOAST_URGENT": "1" if urgent else "",
           "GW_TOAST_PRINT": ""}       # the test hook (TOAST_PS) never inherited from the tray's environment
    return cmd, env


def toast_icon_path() -> str:
    """The ape head as a PNG (packaging/make_app_icon.py), for Windows notifications: toasts show a PNG, the .ico
    gave Windows' generic icon (the initech's 0.6.2 install test, note 4)."""
    import os
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "toast-icon.png")


def app_id_values(icon: str) -> dict:
    """HKCU\\Software\\Classes\\AppUserModelId\\<APP_ID>: the name and icon Windows shows on our toasts."""
    return {"DisplayName": "Gorilla Warden", "IconUri": icon}


def notify_user(title: str, text: str, run=None, environ=None, fallback=None, url: str | None = None,
                urgent: bool = False) -> str:
    """Show a notice: a toast, else (PowerShell blocked or missing, an old Windows) the tray balloon. Returns
    which one, for tray.log."""
    import os
    cmd, extra = toast_command(title, text, url=url, urgent=urgent)
    try:
        r = (run or _run_hidden)(cmd, {**(environ if environ is not None else os.environ), **extra})
        if r == 0:
            return "toast"
        why = f"exit {r}"
    except Exception as e:    # no PowerShell, timed out, ...
        why = type(e).__name__
    if fallback:
        fallback(title, text)
    return f"balloon (toast failed: {why})"


def _run_hidden(cmd: list[str], env: dict) -> int:      # pragma: no cover (Windows)
    return subprocess.run(cmd, env=env, timeout=10, creationflags=0x08000000, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def register_app_id(icon: str) -> None:     # pragma: no cover (Windows)
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\AppUserModelId\\{APP_ID}") as k:
        for name, value in app_id_values(icon).items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
    for old in OLD_APP_IDS:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, f"Software\\Classes\\AppUserModelId\\{old}")
        except OSError:
            pass


class TrayLog:
    """A short log of what the tray did, in the user's own Gorilla Warden folder (tray.log, kept under 256 KB with
    one older copy): start, icon added, notices shown or why not. Never the notice texts (agent names live there),
    only counts and errors; an error that repeats every poll is written once, until something changes."""
    MAX = 256 * 1024

    def __init__(self, folder: str, clock=time.time):
        import os
        self.path, self.clock, self.last = os.path.join(folder, "tray.log"), clock, None

    def write(self, line: str, once: bool = False):
        import os
        if once and line == self.last:
            return
        self.last = line
        try:        # rotation on its own: a locked old copy mustn't stop the log
            if os.path.getsize(self.path) > self.MAX:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock())) + "  " + line + "\n")
        except OSError:
            pass


# The initech's review 8, note 7: each row says what it does; quitting the icon leaves protection running
MENU = [("Open dashboard", "open"), ("Report a bug", "report"), ("Check status now", "check"), (None, None),
        ("Quit tray icon (Gorilla Warden keeps running)", "quit")]
AWAITING = "Function Awaiting Providers' Approval"


def subscriptions_built() -> bool:
    from . import features
    return bool(features.SUBSCRIPTIONS)


def signin_warning(label: str) -> str:
    """Asked before connecting a program Gorilla Warden can't tell signs in with an API key (as the dashboard asks,
    The initech's review 8, note 5): Cancel is the default."""
    return (f"{label} keeps its own sign-in when it's connected here. This version of Gorilla Warden works with API "
            f"keys only, so it will refuse requests made with a subscription sign-in. With an API key, add the agent "
            f"under Add an agent instead.\n\nConnect {label} anyway?")


LINK_SCHEME = "gorilla-warden"
_LINK_AGENT = re.compile(r"(?=.*[A-Za-z0-9])[A-Za-z0-9._-]{1,64}")


def parse_link(url: str):
    """A gorilla-warden:// link from the dashboard: ("connect" | "disconnect", program, agent or None), or None.
    Windows' service can't change a user's settings (it runs as SYSTEM), so the dashboard's Connect button on
    Windows is this link; Windows starts the tray program with it, as the signed-in user. Strict on purpose (any web
    page can make such a link): two actions, the programs Gorilla Warden knows (not forwarded ones: dashboard only),
    an optional agent name with the dashboard's own rules, nothing else. The address written is always this
    computer's own Gorilla Warden, never anything from the link."""
    from urllib.parse import parse_qs, urlsplit
    from .connect import AGENTS
    try:
        u = urlsplit(url.strip())
        port = u.port                       # "connect:abc" raises here: refused like any other odd link
    except ValueError:
        return None
    if u.scheme.lower() != LINK_SCHEME or u.fragment or u.username or u.password or port is not None:
        return None
    action, kind = u.netloc.lower(), u.path.strip("/")
    if action not in ("connect", "disconnect") or kind not in AGENTS or AGENTS[kind].get("forward"):
        return None
    try:
        q = parse_qs(u.query, keep_blank_values=True, strict_parsing=bool(u.query), max_num_fields=2)
    except ValueError:
        return None
    if set(q) - {"agent"} or any(len(v) != 1 for v in q.values()):
        return None
    agent = q.get("agent", [None])[0]
    if agent is not None and (action != "connect" or not _LINK_AGENT.fullmatch(agent)):
        return None
    return action, kind, agent


PROGRAMS_REPORT = "programs.json"
REPORT_EVERY_S = 30.0


def programs_report(state, folder: str, clock=time.time) -> dict:
    """What this user's tray found (the initech's 0.6.2 install test, note 1): each program, whether it's set up here and how
    it signs in, and the tray's own program rows. Written to the user's %APPDATA%\\GorillaWarden\\programs.json,
    where the Windows service (SYSTEM, which can't read the user's sign-in files) reads it to gray Connect on the
    dashboard as the tray does. No sign-in value is in it, only "subscription" / "key" / None."""
    import json
    import os
    rep = {"ts": clock(), "subscriptions_built": subscriptions_built(), "programs": _programs_part(state),
           "menu": [label for label, action in state.menu() if label and label.startswith(
               ("Connect ", "Disconnect ", "    Add an agent"))]}
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, PROGRAMS_REPORT + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rep, f)
    os.replace(tmp, os.path.join(folder, PROGRAMS_REPORT))
    return rep


def _programs_part(state) -> dict:
    progs = []
    if state.connector is not None:
        try:
            progs = state.connector.programs()
        except Exception:       # never the tray's end over a settings file
            progs = []
    return {p["kind"]: {"label": p["label"], "found": bool(p["found"]), "signin": p.get("signin"),
                        "connected": bool(p["connected"])} for p in progs}


def system_report(state, user: str) -> dict:
    """programs_report for the Linux/macOS system service (initech, Nov 17: its Programs page shows the same rows and
    statuses as on Windows). The service can't read anyone's home (ProtectHome), so the user's tray sends it what
    the Windows tray leaves in programs.json, plus which agent name each program it connected sends as (for the
    page's "connected" status). No sign-in value, key or path is in it."""
    from . import connect
    agents = {}
    if state.connector is not None:
        try:
            st = connect.load_state(state.connector.state_dir)
        except Exception:       # a list it can't read: no connected programs to show
            st = {}
        for kind, rec in (st.get("agents") or {}).items():
            if (isinstance(rec, dict) and not rec.get("pending") and kind in connect.AGENTS
                    and isinstance(rec.get("agent"), str)):
                agents[kind] = {"tenant": str(rec.get("tenant", "default")), "agent": rec["agent"],
                                "ts": connect.connected_since(rec)}
    return {"user": user, "programs": _programs_part(state), "agents": agents}


class ProgramsSender:
    """The user's tray on a Linux/macOS system install: system_report to the dashboard's /local/programs every
    REPORT_EVERY_S (the Windows tray writes programs.json as often)."""

    def __init__(self, state, ui_url: str, tlog=None, user: str | None = None, post=local_json, clock=time.monotonic,
                 on_update=None):
        import getpass
        self.state, self.url, self.tlog, self.post, self.clock = state, ui_url + "/local/programs", tlog, post, clock
        self.user = user or getpass.getuser()
        self.sent = None
        self.on_update = on_update      # (version) -> None: the dashboard's Update now, for this user

    def tick(self) -> bool:
        if self.sent is not None and self.clock() - self.sent < REPORT_EVERY_S:
            return False
        self.sent = self.clock()
        try:
            got = self.post(self.url, post=system_report(self.state, self.user))
            ver = got.get("update_now") if isinstance(got, dict) else None
            if self.on_update is not None and isinstance(ver, str):
                from .updatecheck import _VERSION
                if _VERSION.fullmatch(ver):
                    self.on_update(ver)
            return True
        except Exception as e:      # never the tray's end; the dashboard may be restarting
            if self.tlog is not None:
                self.tlog.write(f"can't send the programs list: {type(e).__name__}: {e}"[:300], once=True)
            return False


SYSTEM_APP = "/opt/gorilla-warden/current/gorilla-warden"     # the Linux system install's program (root's)


PKEXEC = ("/usr/bin/pkexec", "/bin/pkexec")      # never from PATH: an agent could put a look-alike first in it
ASK_EVERY_S = 600.0         # at most one password prompt this often, whatever the dashboard asks


def update_now_command(ver: str, problem=None, app: str = SYSTEM_APP, pkexec=PKEXEC,
                       newer=None) -> tuple[list[str] | None, str]:
    """Update now on a Linux system install (initech, Nov 17, answer (c)): the command that asks for the administrator's
    password (pkexec: the desktop's own prompt), then runs the root step (gw/sysupdate.py), or None and the line to
    run by hand ("" = nothing to do). The program run as root, and pkexec itself, must be root's and unchangeable by
    anyone else (service.program_problem): the password must never go to something an agent could have put there.
    Only a version newer than the installed one (the request comes from the service account, which may be
    compromised: no prompts for nothing)."""
    from . import service
    from .updatecheck import _VERSION
    problem = problem or service.program_problem
    by_hand = f"sudo gorilla-warden update system --to {ver}"
    if not isinstance(ver, str) or not _VERSION.fullmatch(ver):
        return None, ""
    if newer is None:
        from . import sysupdate
        from .updater import UpdateError

        def newer(v):
            try:
                sysupdate.check_request(v, sysupdate.SYS_LIB)
                return True
            except UpdateError:
                return False
    if not newer(ver):
        return None, ""
    if problem([app], None) or not os.path.isfile(app):
        return None, by_hand
    pk = next((p for p in pkexec if os.path.isfile(p) and not problem([p], None)), None)
    return ([pk, app, "update", "system", "--to", ver] if pk else None), by_hand


MAC_APP = "/Library/GorillaWarden/app/gorilla-warden"       # the macOS .pkg's (root's)
OSASCRIPT = "/usr/bin/osascript"
# the system's administrator dialog; the program and version are arguments (quoted form), never part of the script
MAC_ASK = ("on run argv", 'do shell script (quoted form of item 1 of argv) & " update system --to " & '
           '(quoted form of item 2 of argv) with prompt "Gorilla Warden wants to install version " & item 2 of argv '
           '& "." with administrator privileges', "end run")


def update_now_command_mac(ver: str, problem=None, app: str = MAC_APP, osascript: str = OSASCRIPT,
                           newer=None) -> tuple[list[str] | None, str]:
    """Update now on the macOS system install: as update_now_command, with the system's own administrator dialog
    (osascript's "with administrator privileges") in place of pkexec. The root program is named by its full path,
    never PATH or /usr/local/bin (the user's on a Homebrew Mac)."""
    from . import service
    from .updatecheck import _VERSION
    problem = problem or service.program_problem
    by_hand = f"sudo {app} update system --to {ver}"
    if not isinstance(ver, str) or not _VERSION.fullmatch(ver):
        return None, ""
    if newer is None:
        from . import sysupdate
        from .updater import UpdateError

        def newer(v):
            try:
                sysupdate.mac_check_request(v, os.path.dirname(app))
                return True
            except UpdateError:
                return False
    if not newer(ver):
        return None, ""
    if problem([app], None) or not os.path.isfile(app):
        return None, by_hand
    if not os.path.isfile(osascript) or problem([osascript], None):
        return None, by_hand
    cmd = [osascript]
    for line in MAC_ASK:
        cmd += ["-e", line]
    return cmd + [app, ver], by_hand


SET_PASSWORD = "Set dashboard password..."
# the system's administrator dialog, then root's own password dialog (gw/admin.py password_dialog) on this user's
# screen; the program and the user are arguments (quoted form), never part of the script
MAC_SET = ("on run argv", 'do shell script (quoted form of item 1 of argv) & " admin password-dialog --for " & '
           '(quoted form of item 2 of argv) with prompt "Gorilla Warden wants to set the dashboard password." '
           'with administrator privileges', "end run")


def set_password_command_mac(user: str, problem=None, app: str = MAC_APP,
                             osascript: str = OSASCRIPT) -> tuple[list[str] | None, str]:
    """The menu-bar item on the macOS system install (initech, Nov 18, answer 3a): the Mac's administrator dialog, then
    root asks this user for the new dashboard password in its own dialog. The root program by its full path, root's
    and unchangeable by anyone else, as for Update now; else None and the line to run in Terminal."""
    from . import service
    problem = problem or service.program_problem
    by_hand = f"sudo {app} admin reset-password --type-password"
    if not isinstance(user, str) or not user or user.startswith("-"):
        return None, by_hand
    if problem([app], None) or not os.path.isfile(app):
        return None, by_hand
    if not os.path.isfile(osascript) or problem([osascript], None):
        return None, by_hand
    cmd = [osascript]
    for line in MAC_SET:
        cmd += ["-e", line]
    return cmd + [app, user], by_hand


def start_set_password(tell, tlog=None, user: str | None = None, popen=subprocess.Popen,
                       command=set_password_command_mac) -> bool:
    """The menu item's click: the dialogs in the background (the menu bar keeps running)."""
    import pwd
    # the account this process runs as, not $USER/$LOGNAME, which whoever started it set (review, Nov 18)
    cmd, by_hand = command(user or pwd.getpwuid(os.getuid()).pw_name)
    if cmd is None:
        tell("Gorilla Warden", "The window for choosing your dashboard password couldn't open here, because Gorilla "
                               "Warden's program files don't look as installed. Reinstall Gorilla Warden, then try "
                               f"again.\n\nAdvanced, in Terminal: {by_hand}")
        return False
    if tlog is not None:
        tlog.write("Set dashboard password: asking for the administrator's password")
    popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


UNINSTALL = "Uninstall Gorilla Warden..."
# The initech's approved wording (Nov 29 18:20, decision 18:32 point 5; 1.1 item #1)
UNINSTALL_TITLE = "Uninstall Gorilla Warden and delete everything?"
UNINSTALL_TEXT = ("This removes Gorilla Warden from this computer for every user: the program, the background service, "
                  "your agents' limits, saved provider keys, usage history and logs. Your agents will go straight to "
                  "their providers again, with no limits. This can't be undone.\n\nType DELETE to confirm.")
MAC_UNINSTALL_SH = "/Library/GorillaWarden/app/uninstall.sh"      # the .pkg's (root's); packaging/make_macos_pkg.py
# the system's administrator dialog; the script is an argument (quoted form), never part of the AppleScript
MAC_UNINSTALL = ("on run argv", 'do shell script (quoted form of item 1 of argv) & " --purge --confirmed" with prompt '
                 '"Gorilla Warden wants to uninstall itself and delete everything." with administrator privileges',
                 "end run")


def uninstall_command_mac(problem=None, script: str = MAC_UNINSTALL_SH,
                          osascript: str = OSASCRIPT) -> tuple[list[str] | None, str]:
    """"Uninstall Gorilla Warden..." on the macOS system install, after DELETE was typed: the Mac's administrator
    dialog, then the .pkg's uninstall.sh --purge --confirmed as root. The script by its full path, root's and
    unchangeable by anyone else (as for Update now: the password must never go to something an agent could have put
    there); else None and the line to run in Terminal."""
    from . import service
    problem = problem or service.program_problem
    by_hand = f"sudo {script} --purge"
    if problem([script], None) or not os.path.isfile(script):
        return None, by_hand
    if not os.path.isfile(osascript) or problem([osascript], None):
        return None, by_hand
    cmd = [osascript]
    for line in MAC_UNINSTALL:
        cmd += ["-e", line]
    return cmd + [script], by_hand


LINUX_UNINSTALL_APPS = (SYSTEM_APP, "/opt/gorilla-warden/gorilla-warden")    # one-line --system install; the .deb


def uninstall_command_linux(problem=None, apps=LINUX_UNINSTALL_APPS, pkexec=PKEXEC,
                            isfile=os.path.isfile) -> tuple[list[str] | None, str]:
    """"Uninstall Gorilla Warden..." on the Linux system install, after DELETE was typed: the desktop's own password
    prompt (pkexec), then the installed program's `service uninstall --system --purge --confirmed --remove-app` as
    root. The program and pkexec by their full paths, root's and unchangeable by anyone else (as for Update now: the
    password must never go to something an agent could have put there); else None and the line to run by hand."""
    from . import service
    problem = problem or service.program_problem
    app = next((a for a in apps if isfile(a) and not problem([a], None)), None)
    by_hand = "sudo gorilla-warden service uninstall --system --purge --confirmed --remove-app"
    if app is None:
        return None, by_hand
    pk = next((p for p in pkexec if isfile(p) and not problem([p], None)), None)
    if pk is None:
        return None, by_hand
    return [pk, app, "service", "uninstall", "--system", "--purge", "--confirmed", "--remove-app"], by_hand


WIN_UNINST_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\GorillaWarden"     # installer.nsi UNINST_KEY


def _win_install_location() -> str | None:      # pragma: no cover (Windows)
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WIN_UNINST_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, "InstallLocation")[0]
    except OSError:
        return None


def uninstall_command_win(own_exe: str | None = None, location=_win_install_location,
                          isfile=os.path.isfile) -> tuple[list[str] | None, str]:
    """"Uninstall Gorilla Warden..." on Windows, after DELETE was typed: the installer's own uninstall.exe, silent,
    deleting everything (/PURGE: the service's data, the master key, each user's own folder), started through
    Windows' administrator box (start_uninstall's popen: _win_runas). Only from the installed tray: its folder must be
    the one the installer recorded (HKLM, administrators only; the installer locks that folder to administrators,
    service.windows_program_acl), so the box is only ever for Flaming Ape's signed uninstaller. Else None and the
    line to run by hand."""
    own = os.path.dirname(os.path.abspath(own_exe or sys.executable))
    exe = os.path.join(own, "uninstall.exe")
    by_hand = f'"{exe}" /PURGE'
    loc = location()
    if not loc or os.path.normcase(os.path.realpath(loc.rstrip("\\/"))) != os.path.normcase(os.path.realpath(own)):
        return None, by_hand
    if not isfile(exe):
        return None, by_hand
    return [exe, "/S", "/PURGE"], by_hand


def start_uninstall(ask_delete, tell, tlog=None, popen=subprocess.Popen, command=uninstall_command_mac,
                    where: str = "in Terminal") -> bool:
    """The menu row's click: the warning window (ask_delete(title, text) -> what was typed, None for Cancel); only
    DELETE exactly goes on, to the administrator dialog and the removal, in the background."""
    typed = ask_delete(UNINSTALL_TITLE, UNINSTALL_TEXT)
    if (typed or "").strip() != "DELETE":
        if tlog is not None:
            tlog.write("Uninstall: cancelled" if typed is None else "Uninstall: DELETE not typed; nothing removed")
        if typed is not None:
            tell("Gorilla Warden", "Nothing was removed: the box needs the word DELETE, in capital letters.")
        return False
    cmd, by_hand = command()
    if cmd is None:
        tell("Gorilla Warden", "Gorilla Warden couldn't be removed from here, because its program files don't look as "
                               "installed. Ask an administrator of this computer to remove it.\n\n"
                               f"Advanced, {where}: {by_hand}")
        return False
    if tlog is not None:
        tlog.write("Uninstall: DELETE typed; asking for the administrator's password")
    popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


_asked = [None]     # when the tray last asked for the password (start_update_now)


def start_update_now(ver: str, tell, tlog=None, popen=subprocess.Popen, command=update_now_command,
                     clock=time.monotonic, asked=_asked) -> bool:
    """The tray, asked by the dashboard: the password prompt, the update in the background (the tray keeps running;
    the dashboard shows the outcome). Without pkexec: a notice with the line to run. At most once in ASK_EVERY_S
    (security review, Nov 17: a compromised service account could otherwise prompt again and again)."""
    if asked[0] is not None and clock() - asked[0] < ASK_EVERY_S:
        if tlog is not None:
            tlog.write(f"Update now: asked again within {int(ASK_EVERY_S / 60)} minutes; not asking for the password")
        return False
    cmd, by_hand = command(ver)
    if cmd is None:
        if tlog is not None and not by_hand:    # was silent (Mac mini, Nov 23: half an hour to find why)
            tlog.write(f"Update now: not asking for {ver}: it isn't newer than the installed version, or the "
                       "installed version can't be read")
        if by_hand:
            asked[0] = clock()
            tell("Gorilla Warden", f"Version {ver} couldn't be installed from here: this computer has no window for "
                 "asking the administrator's password. Ask an administrator of this computer to install it.\n"
                 f"Advanced, in a terminal: {by_hand}")
        return False
    asked[0] = clock()
    if tlog is not None:
        tlog.write(f"Update now: asking for the administrator's password to install {ver}")
    popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def link_refusal(action: str, prog: dict | None) -> str | None:
    """Why a link can't act on this user's program, as the tray menu decides which rows to show; None = it can."""
    if prog is None:
        return "Gorilla Warden doesn't know that program."
    label = prog["label"]
    if action == "disconnect":
        return None if prog["connected"] else f"{label} isn't connected to Gorilla Warden for this Windows user."
    if prog["connected"]:
        return f"{label} is already connected to Gorilla Warden."
    if prog["problem"]:
        return prog["problem"]
    if not prog["found"]:
        return f"{label} isn't set up for this Windows user, so there's nothing to connect yet."
    if prog["sends_here"]:
        return f"{label} already sends to Gorilla Warden (set by hand)."
    if prog.get("signin") == "subscription" and not subscriptions_built():
        return (f"{label} signs in with a subscription. {AWAITING}: this version works with API keys only. Add the "
                "agent with an API key under Add an agent instead.")
    return None


def link_prompt(action: str, kind: str, agent: str | None, path: str | None) -> str:
    """The yes/no question the tray asks before acting on a link: what changes, where, and how to undo it. An agent
    name stands on its own line: the dashboard's links never carry one, so a link that does came from elsewhere."""
    from .connect import AGENTS
    label = AGENTS[kind]["label"]
    where = f" in {path}" if path else ""
    if action == "disconnect":
        return (f"Disconnect {label} from Gorilla Warden?\n\nIts setting{where} goes back to what it was, so it "
                "sends straight to its provider again.")
    return (f"Connect {label} to Gorilla Warden?\n\nThis changes one setting{where} so {label} sends through "
            f"Gorilla Warden on this computer" + (f", as the agent named:\n\n    {agent}\n\n" if agent else ". ")
            + "A backup is kept. Undo it any time with Disconnect in the Gorilla Warden tray menu.\n\nOnly choose "
            "Yes if you just clicked Connect on your own Gorilla Warden dashboard.")


class Connector:
    """The user's side of onboarding: gw.connect against this user's home and data folder."""

    def __init__(self, port: int, env=None, state_dir: str | None = None):
        from . import connect
        from .app import data_dir
        self.port, self.env, self.state_dir = port, env or connect.Env(), state_dir or data_dir()

    def programs(self) -> list[dict]:
        from . import connect
        return connect.detect(self.env, self.port, connect.load_state(self.state_dir))

    def connect(self, kind, agent: str | None = None) -> str:
        from . import connect
        rec = connect.connect(kind, self.env, self.state_dir, self.port, agent=agent)
        label = connect.AGENTS[kind]["label"]
        tail = (" Programs started from now on use it; restart your computer so every program picks it up."
                if connect.AGENTS[kind]["restart"] else f" The next time {label} starts, it sends through Gorilla Warden.")
        return (f"Connected {label}.{tail} To undo it, choose Disconnect in this menu.\n\nAdvanced: changed "
                + "; ".join(connect.describe(c) for c in rec["changes"]) + " (a backup is kept).")

    def disconnect(self, kind=None) -> str:
        from . import connect
        outs = connect.disconnect_all(self.env, self.state_dir) if kind is None else \
            [connect.disconnect(kind, self.env, self.state_dir)]
        kept = [r["what"] for o in outs for r in o.get("results", []) if r["result"] == "changed"]
        errs = [o["error"] for o in outs if o.get("error")]
        msg = "Disconnected: your programs send straight to their providers again." if outs else "Nothing was connected."
        if kept:
            msg += " Left as you changed it: " + "; ".join(kept) + "."
        if errs:
            msg += "\n\n" + "\n".join(errs)
        return msg


class TrayState:
    """Platform-neutral part (unit-tested): current status and what each menu item does."""

    def __init__(self, proxy_url: str, ui_url: str, opener=webbrowser.open, prober=probe, connector=None,
                 tell=print, ask=None, restart=None, light=None, confirm=None):
        self.proxy_url, self.ui_url, self.opener, self.prober = proxy_url, ui_url, opener, prober
        self.light = light          # LightReader, or None (no caution light)
        self.set_password = None    # () -> None: macOS system install, "Set dashboard password..." (initech, Nov 18)
        self.uninstall = None       # () -> None: "Uninstall Gorilla Warden...", the menu's last row (1.1, initech, Nov 29)
        self.connector, self.tell = connector, tell      # tell(title, text): a message box on Windows
        # ask(title, text) -> True for Yes (a Yes/No box on Windows); restart(): restart the computer. Both only
        # for "Restart now" after connecting a program that reads its address at sign-in (plan 4)
        self.ask, self.restart = ask, restart
        # confirm(title, text) -> True only for "Connect anyway"; Cancel is the default (the initech's review 8, note 7a).
        # None: this desktop has no way to ask, so a program not known to use an API key is connected from the
        # dashboard instead
        self.confirm = confirm
        self.running = None
        self.quit = False

    def menu(self) -> list[tuple]:
        """(label, action) rows, built at each right-click: a program per row, Disconnect all when any is
        connected (first when Gorilla Warden isn't running: that's what the user needs then)."""
        items, progs = list(MENU), []
        if self.set_password is not None:       # before the separator above Quit
            items.insert(len(items) - 2, (SET_PASSWORD, "set-password"))
        if self.uninstall is not None:          # at the bottom, under Quit
            items += [(None, None), (UNINSTALL, "uninstall")]
        if self.lit:        # first, while the icon blinks
            items = [("Acknowledge" + (f" {n} alerts" if (n := int(self.light.light.get("count") or 0)) > 1
                                       else " alert"), "ack"), ("Open the alert", "alert"), (None, None)] + items
        if self.connector is not None:
            try:
                progs = self.connector.programs()
            except Exception:       # never lose the menu over a settings file
                progs = []
        rows = []
        for p in progs:
            if p["connected"]:
                rows.append((f"Disconnect {p['label']}", "disconnect:" + p["kind"]))
            elif p["found"] and not p["problem"] and not p["sends_here"] and not p.get("forward"):   # dashboard only
                if p.get("signin") == "subscription" and not subscriptions_built():
                    # grayed, as on the dashboard (the initech's review 8, notes 5 and 7a), and the way to do it with a key
                    rows.append((f"Connect {p['label']}: {AWAITING}", ""))
                    rows.append(("    Add an agent with an API key...", "add-agent"))
                else:
                    rows.append((f"Connect {p['label']}", "connect:" + p["kind"]))
        if any(p["connected"] for p in progs):
            rows.append(("Disconnect all (send agents straight to their providers)", "disconnect-all"))
        if not rows:
            return items
        k = 5 if self.lit else 2        # after the light's rows, Open dashboard and Report a problem
        if self.running is False and any(p["connected"] for p in progs):
            return [rows[-1], (None, None)] + items[:k] + [(None, None)] + rows[:-1] + items[k:]
        return items[:k] + [(None, None)] + rows + items[k:]

    @property
    def lit(self) -> bool:
        return bool(self.running) and self.light is not None and self.light.lit

    @property
    def disarmed(self) -> bool:
        return self.light is not None and self.light.light.get("mode") == "off"

    def blinking(self, now: float | None = None) -> bool:
        """Armed with a warning not acknowledged, and Settings "Blink on new warnings" on (the default): the icon
        blinks until it's acknowledged (the initech's 0.6.2 install test, note 3)."""
        return self.lit and not self.disarmed and self.light.light.get("blink") is not False

    def blink_start(self, now: float | None = None) -> bool:
        """The first seconds after a new warning: green and red take turns (then red and faded red). Warnings already
        there when the tray started have no start: they blink red at once."""
        lr = self.light
        if not self.blinking() or lr.new_at is None:
            return False
        return (lr.clock() if now is None else now) - lr.new_at < BLINK_FOR

    def icon_name(self, blink_on: bool = False) -> str:
        """Which tray icon (the initech's review 8, note 8): off when Gorilla Warden isn't running; watch (yellow) when
        Disarmed, even with alerts; warning (red) while Armed with a warning not acknowledged, taking turns with
        armed (green) for the blink's first seconds, then with faded red until acknowledged (solid red with "Blink on
        new warnings" off); armed otherwise."""
        if not self.running:
            return "off"
        if self.disarmed:
            return "watch"
        if self.lit:
            if blink_on and self.blinking():
                return "armed" if self.blink_start() else "warning-dim"
            return "warning"
        return "armed"

    def refresh(self) -> bool:
        """Returns True if the status changed."""
        now = self.prober(self.proxy_url)
        changed = now != self.running
        self.running = now
        return changed

    def click(self):
        """A left click: the newest alert's details while the light is lit (that acknowledges it), else the
        dashboard."""
        self.act("alert" if self.lit else "open")

    def act(self, action: str):
        if action == "open":
            self.opener(self.ui_url)
        elif action == "alert":
            self.opener(self.light.alert_url() if self.light is not None else self.ui_url)
        elif action == "ack" and self.light is not None:
            self.light.ack()
        elif action == "report":    # the dashboard's report form (support@flamingape.ai); nothing is sent by itself
            self.opener(self.ui_url.rstrip("/") + "/#report")
        elif action == "check":      # is it running, armed, any warnings (the status line)
            self.refresh()
            if self.light is not None:
                self.light.poll()
        elif action == "add-agent":
            self.opener(self.ui_url.rstrip("/") + "/#connections")
        elif action == "quit":
            self.quit = True
        elif action == "set-password" and self.set_password is not None:
            self.set_password()
        elif action == "uninstall" and self.uninstall is not None:
            self.uninstall()
        elif action.startswith("connect:") and self.connector is not None:
            if self._may_connect(action.split(":", 1)[1]):
                self._change(action)
        elif action.startswith(("disconnect:", "disconnect-all")) and self.connector is not None:
            self._change(action)

    def _may_connect(self, kind: str, asked: bool = False) -> bool:
        """The dashboard's rules for Connect (the initech's review 8, notes 5 and 7a), read again at the click: a program
        known to sign in with a subscription isn't connected in a build without pass-through; one known to use an
        API key is; any other is asked first, Cancel the default. asked: the user already said yes (a link's
        question, which the dashboard's own warning came before)."""
        try:
            prog = next((p for p in self.connector.programs() if p["kind"] == kind), None)
        except Exception as e:      # plain message, never a crash
            self.tell("Gorilla Warden", "Gorilla Warden couldn't read your programs' settings, so nothing was changed. "
                      f"Try again; if it keeps happening, use Report a bug in this menu.\nAdvanced: {e}")
            return False
        if prog is None:
            return False
        if prog.get("signin") == "subscription" and not subscriptions_built():
            self.tell("Gorilla Warden", f"{prog['label']} signs in with a subscription. {AWAITING}: this version works "
                      "with API keys only. Add the agent with an API key under Add an agent on the dashboard. "
                      "Nothing was changed.")
            return False
        if prog.get("signin") == "key" or prog.get("forward") or asked:
            return True
        if self.confirm is None:
            self.tell("Gorilla Warden", f"Connect {prog['label']} from the dashboard (Add/Remove AI Agent, Programs on "
                      "this computer): it asks first how it signs in. Nothing was changed.")
            return False
        return bool(self.confirm("Gorilla Warden", signin_warning(prog["label"])))

    def _change(self, action: str, agent: str | None = None):
        """Connect or disconnect a program and say what happened (a connect that needs a restart offers one)."""
        from .connect import AGENTS, ConnectError
        kind = action.split(":", 1)[1] if ":" in action else None
        done = False
        try:
            text = self.connector.connect(kind, agent) if action.startswith("connect:") \
                else self.connector.disconnect(kind)
            done = True
        except ConnectError as e:
            text = str(e)
        except Exception as e:      # plain message, never a crash of the tray
            text = f"Gorilla Warden couldn't do that. Try again, or use Report a bug in this menu.\nAdvanced: {e}"
        if (done and action.startswith("connect:") and AGENTS.get(kind, {}).get("restart")
                and self.ask is not None and self.restart is not None):
            # "Connected. Restart your computer to finish." [Restart now] [I'll restart later]
            if self.ask("Gorilla Warden", text + "\n\nRestart your computer now to finish? Save your work "
                        "first. Choose No to restart later yourself."):
                try:
                    self.restart()
                except Exception as e:
                    self.tell("Gorilla Warden", "The computer couldn't be restarted from here. Restart it from the "
                              f"Start menu.\nAdvanced: {e}")
            return
        self.tell("Gorilla Warden", text)

    def handle_link(self, url: str) -> bool:
        """A gorilla-warden:// link (parse_link): asks first, then connects or disconnects as the tray menu does.
        Returns True if it acted. Anything unexpected changes nothing and says so."""
        parsed = parse_link(url)
        if parsed is None or self.connector is None or self.ask is None:
            self.tell("Gorilla Warden", "This link isn't one Gorilla Warden understands, so nothing was changed.")
            return False
        action, kind, agent = parsed
        try:
            prog = next((p for p in self.connector.programs() if p["kind"] == kind), None)
        except Exception as e:      # plain message, never a crash
            self.tell("Gorilla Warden", "Gorilla Warden couldn't read your programs' settings, so nothing was changed. "
                      f"Try again; if it keeps happening, use Report a bug in this menu.\nAdvanced: {e}")
            return False
        why = link_refusal(action, prog)
        if why:
            self.tell("Gorilla Warden", why + " Nothing was changed.")
            return False
        if not self.ask("Gorilla Warden", link_prompt(action, kind, agent, prog.get("path"))):
            return False
        self._change(f"{action}:{kind}", agent)
        return True


def urls(data_dir: str | None = None, published=None) -> tuple[str, str]:
    """The service's proxy and dashboard addresses, from its config (read only). Its folder is closed to standard
    users (and to an administrator's unelevated tray): then what the Windows service published (service.
    publish_addresses), else the defaults."""
    import os
    from . import config as config_mod
    from .service import default_data_dir, published_addresses
    path = os.path.join(data_dir or default_data_dir(), "gorilla-warden.toml")
    try:
        cfg = config_mod.load(path)
    except (OSError, ValueError) as e:
        got = (published or published_addresses)() if isinstance(e, OSError) else None
        if got:
            return got
        cfg = config_mod.Config()
    return config_mod.local_url(cfg.host, cfg.port), config_mod.local_url(cfg.ui_host, cfg.ui_port)


def link_args(argv: list[str]) -> tuple[str | None, str | None]:
    """(link, data dir) from `--url <link>`, or (None, data dir) for a normal start `[data dir]`. A link start
    never takes a data dir: the command line comes from a web page's link, so anything after the link (a quote
    that slipped through) makes it an empty link, which is refused, never a folder to read."""
    if argv and argv[0] == "--url":
        return (argv[1] if len(argv) == 2 else ""), None
    return None, (argv[0] if argv else None)


def main(argv: list[str]):      # pragma: no cover (Windows)
    """`gorilla-warden-tray.exe [data dir]` (a windowed program: no console window at sign-in) or
    `gorilla-warden tray [data dir]`. `--url gorilla-warden://...` is a dashboard Connect link (the installer
    registers the scheme): handled in this short-lived process, alongside a running tray, then it exits."""
    if argv and argv[0] == "--register-notices":
        # the notification registration a tray makes at start, alone (the installer smoke checks it on a runner)
        register_app_id(toast_icon_path())
        return 0
    if argv and argv[0] == "--programs-report":
        # write this user's programs.json and exit (the installer smoke on a Windows runner checks it)
        from .app import data_dir
        proxy_url, ui_url = urls(argv[1] if len(argv) > 1 else None)
        from urllib.parse import urlparse
        return programs_report(TrayState(proxy_url, ui_url, connector=Connector(urlparse(proxy_url).port or 8790)),
                               data_dir())
    if argv and argv[0] == "--show-uninstall-window":
        # the Uninstall window alone, nothing removed whatever is typed (the VM desktop check takes its picture)
        from .app import data_dir
        typed = _win_ask_delete(UNINSTALL_TITLE, UNINSTALL_TEXT)
        TrayLog(data_dir()).write("uninstall window shown (test): " + ("cancelled" if typed is None else
                                                                        f"{len(typed)} characters typed"))
        return 0
    link, ddir = link_args(argv)
    if link is not None:
        return run_link(link, *urls(ddir))
    return run(*urls(ddir), service_dir=ddir)


def _win_tell(title, text):      # pragma: no cover (Windows)
    import win32api
    import win32con
    win32api.MessageBox(0, text, title, win32con.MB_OK | win32con.MB_ICONINFORMATION | win32con.MB_SETFOREGROUND)


def _win_confirm(title, text) -> bool:      # pragma: no cover (Windows)
    """OK / Cancel, Cancel the default (the initech's review 8, note 7a): the sign-in warning before a Connect."""
    import win32api
    import win32con
    return win32api.MessageBox(0, text, title, win32con.MB_OKCANCEL | win32con.MB_ICONWARNING
                               | win32con.MB_SETFOREGROUND | win32con.MB_DEFBUTTON2) == win32con.IDOK


def _win_ask(title, text) -> bool:      # pragma: no cover (Windows)
    import win32api
    import win32con
    return win32api.MessageBox(0, text, title, win32con.MB_YESNO | win32con.MB_ICONQUESTION
                               | win32con.MB_SETFOREGROUND | win32con.MB_DEFBUTTON2) == win32con.IDYES


UNINSTALL_BUTTON, UNINSTALL_EDIT = 101, 100


def _win_delete_template(title: str, text: str) -> list:
    """The Windows "Uninstall Gorilla Warden..." window (a dialog template, dialog units): the stop sign, the initech's text,
    a box to type in, Uninstall and Cancel; Cancel is the default button, as on the Mac."""
    import win32con
    child = win32con.WS_CHILD | win32con.WS_VISIBLE
    return [[title, (0, 0, 280, 124), win32con.DS_MODALFRAME | win32con.WS_POPUP | win32con.WS_VISIBLE
             | win32con.WS_CAPTION | win32con.WS_SYSMENU | win32con.DS_SETFONT | win32con.DS_CENTER
             | win32con.DS_SETFOREGROUND, None, (9, "Segoe UI")],
            [0x82, "", 102, (10, 10, 21, 20), child | win32con.SS_ICON],
            [0x82, text, -1, (40, 10, 230, 66), child | win32con.SS_LEFT],
            [0x81, "", UNINSTALL_EDIT, (40, 80, 230, 14), child | win32con.WS_BORDER | win32con.WS_TABSTOP
             | win32con.ES_AUTOHSCROLL],
            [0x80, "Uninstall", UNINSTALL_BUTTON, (150, 102, 58, 15), child | win32con.WS_TABSTOP
             | win32con.BS_PUSHBUTTON],
            [0x80, "Cancel", win32con.IDCANCEL, (212, 102, 58, 15), child | win32con.WS_TABSTOP
             | win32con.BS_DEFPUSHBUTTON]]


def _win_ask_delete(title, text) -> str | None:      # pragma: no cover (Windows)
    """What was typed when Uninstall was clicked; None for Cancel, Esc or the window's X."""
    import win32api
    import win32con
    import win32gui
    typed = [None]

    def proc(hwnd, msg, wparam, lparam):
        if msg == win32con.WM_INITDIALOG:
            win32gui.SendMessage(win32gui.GetDlgItem(hwnd, 102), win32con.STM_SETICON,
                                 win32gui.LoadIcon(0, win32con.IDI_HAND), 0)
            win32gui.SetFocus(win32gui.GetDlgItem(hwnd, UNINSTALL_EDIT))
            return False        # focus set here: in the box, so typing goes there
        if msg == win32con.WM_COMMAND:
            cid = win32api.LOWORD(wparam)
            if cid == UNINSTALL_BUTTON:
                typed[0] = win32gui.GetDlgItemText(hwnd, UNINSTALL_EDIT)
                win32gui.EndDialog(hwnd, 1)
                return True
            if cid == win32con.IDCANCEL:
                win32gui.EndDialog(hwnd, 0)
                return True
        if msg == win32con.WM_CLOSE:
            win32gui.EndDialog(hwnd, 0)
            return True
        return False

    win32gui.DialogBoxIndirect(win32api.GetModuleHandle(None),
                               _win_delete_template(title, text.replace("\n", "\r\n")), 0, proc)
    return typed[0]


def _win_runas(tlog):      # pragma: no cover (Windows)
    """start_uninstall's popen on Windows: the program through Windows' administrator box (UAC). Cancelled there:
    logged, nothing else (the person said no)."""
    def start(cmd, **_kw):
        import ctypes
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", cmd[0], subprocess.list2cmdline(cmd[1:]), None, 1)
        if r <= 32:
            tlog.write("Uninstall: not started at the administrator's box" + (" (cancelled)" if r == 5 else
                                                                               f" (error {r})"))
    return start


def _win_restart():      # pragma: no cover (Windows)
    # a normal restart, as from the Start menu: Windows asks programs to close and keeps the 30 s grace
    # no way to cancel is offered (initech, Nov 18: S19)
    subprocess.run(["shutdown", "/r", "/t", "30", "/c", "Restarting in 30 seconds to finish connecting your programs "
                    "to Gorilla Warden. Save your work now."], check=True, creationflags=0x08000000)


def run_link(link: str, proxy_url: str, ui_url: str):      # pragma: no cover (Windows)
    """A dashboard Connect/Disconnect link: ask, act as this user, say what happened (TrayState.handle_link)."""
    from urllib.parse import urlparse
    from .app import data_dir
    state = TrayState(proxy_url, ui_url, connector=Connector(urlparse(proxy_url).port or 8790), tell=_win_tell,
                      ask=_win_ask, restart=_win_restart, confirm=_win_confirm)
    acted = state.handle_link(link)
    TrayLog(data_dir()).write(f"link {'acted on' if acted else 'not acted on'}: {(parse_link(link) or ('?',))[0]}")


def run(proxy_url: str = "http://127.0.0.1:8790", ui_url: str = "http://127.0.0.1:8780",
        service_dir: str | None = None):   # pragma: no cover (Windows)
    import win32api
    import win32con
    import win32event
    import win32gui
    import winerror

    # one tray per signed-in user: started again (Start menu, a second sign-in entry), just open the dashboard
    mutex = win32event.CreateMutex(None, False, "Local\\GorillaWardenTray")
    taken = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS   # read at once: the import below may reset it
    from . import trayfollow
    following = trayfollow.started_by_follow()
    if taken:
        if not following:       # a tray handing over that gave up waiting for this one: nothing to open
            webbrowser.open(ui_url)
        return
    held = {"mutex": mutex}         # released and taken again when moving to an updated tray (gw/trayfollow.py)
    from urllib.parse import urlparse as _p
    tell, ask, restart = _win_tell, _win_ask, _win_restart
    from .app import data_dir
    tlog = TrayLog(data_dir())
    tlog.write(f"tray started (dashboard {ui_url})")
    state = TrayState(proxy_url, ui_url, connector=Connector(_p(proxy_url).port or 8790), tell=tell, ask=ask,
                      restart=restart, light=LightReader(ui_url), confirm=_win_confirm)
    if uninstall_command_win()[0] is not None:     # the installed tray only (1.1 item #1, initech, Nov 29)
        state.uninstall = lambda: start_uninstall(_win_ask_delete, tell, tlog, popen=_win_runas(tlog),
                                                  command=uninstall_command_win,
                                                  where="in a Command Prompt opened as administrator")
    blink = {"on": False}       # the lit icon's turn (BLINK_S)
    ids = {}
    msg_notify = win32con.WM_USER + 20

    icons = {}

    def icon():
        running = bool(state.running)
        key = state.icon_name(blink["on"])
        if key not in icons:
            try:
                px = win32api.GetSystemMetrics(win32con.SM_CXSMICON)     # tray size, follows display scaling
                icons[key] = win32gui.LoadImage(0, tray_icon_path(key), win32con.IMAGE_ICON, px, px,
                                                win32con.LR_LOADFROMFILE)
            except Exception:   # the system icons as before, rather than no tray icon at all
                icons[key] = win32gui.LoadIcon(0, win32con.IDI_APPLICATION if running else win32con.IDI_WARNING)
        return icons[key]

    def tip() -> str:
        try:
            return tooltip(bool(state.running), state.light.light if state.lit else None)
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):   # an odd answer: the plain line
            return tooltip(bool(state.running))

    def notify(hwnd, flag) -> bool:
        data = (hwnd, 0, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP, msg_notify, icon(), tip())
        try:
            win32gui.Shell_NotifyIcon(flag, data)
            return True
        except Exception:   # taskbar not up yet (early at sign-in) or restarting: retried, never fatal
            return False

    def add_icon(hwnd):
        """At sign-in the tray can start before the taskbar exists; keep trying for a minute."""
        for i in range(60):
            if notify(hwnd, win32gui.NIM_ADD):
                tlog.write(f"icon added (attempt {i + 1})")
                return
            time.sleep(1)
        tlog.write("icon not added: the taskbar didn't accept it for a minute")

    clicks = {win32con.WM_LBUTTONDOWN: "left down", win32con.WM_LBUTTONUP: "left up",
              win32con.WM_RBUTTONUP: "right up"}

    def on_notify(hwnd, msg, wparam, lparam):
        if lparam in clicks:        # which clicks arrived, for "nothing happens when I click it"
            tlog.write("mouse: " + clicks[lparam])
        if lparam == win32con.WM_LBUTTONUP:
            state.click()
        elif lparam == win32con.WM_RBUTTONUP:
            menu = win32gui.CreatePopupMenu()
            win32gui.AppendMenu(menu, win32con.MF_STRING | win32con.MF_GRAYED, 999,
                                status_line(state.running, state.light.light if state.light is not None else None))
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            ids.clear()
            for i, (label, action) in enumerate(state.menu()):
                if label is None:
                    win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
                elif not action:        # a row that can't be clicked (Function Awaiting Providers' Approval)
                    win32gui.AppendMenu(menu, win32con.MF_STRING | win32con.MF_GRAYED, 1000 + i, label)
                else:
                    ids[1000 + i] = action
                    win32gui.AppendMenu(menu, win32con.MF_STRING, 1000 + i, label)
            x, y = win32gui.GetCursorPos()
            win32gui.SetForegroundWindow(hwnd)
            win32gui.TrackPopupMenu(menu, win32con.TPM_LEFTALIGN, x, y, 0, hwnd, None)
            win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
        return 0

    def on_command(hwnd, msg, wparam, lparam):
        state.act(ids.get(win32api.LOWORD(wparam), ""))
        if state.quit:
            win32gui.DestroyWindow(hwnd)
        else:
            notify(hwnd, win32gui.NIM_MODIFY)
        return 0

    def on_destroy(hwnd, msg, wparam, lparam):
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
        except Exception:   # already removed (moved to an updated tray)
            pass
        win32gui.PostQuitMessage(0)
        return 0

    wc = win32gui.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName = "GorillaWardenTray"
    def on_taskbar_created(hwnd, msg, wparam, lparam):   # Explorer restarted: icons must be added again
        add_icon(hwnd)
        return 0

    taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")
    wc.lpfnWndProc = {msg_notify: on_notify, win32con.WM_COMMAND: on_command, win32con.WM_DESTROY: on_destroy,
                      taskbar_created: on_taskbar_created}
    win32gui.RegisterClass(wc)
    hwnd = win32gui.CreateWindow(wc.lpszClassName, "Gorilla Warden", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    state.refresh()
    add_icon(hwnd)

    reader = NoticeReader(ui_url)

    try:
        register_app_id(toast_icon_path())
    except OSError as e:
        tlog.write(f"app ID not registered: {e}"[:200])

    def balloon(title, text):
        # the fallback when a toast can't be shown; Windows drops it while it holds notifications back
        data = (hwnd, 0, getattr(win32gui, "NIF_INFO", 0x10), msg_notify, icon(), tip(), text[:255], 10000,
                title[:63], getattr(win32gui, "NIIF_INFO", 0x1))
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, data)
            tlog.write("balloon handed to Windows")
        except Exception as e:
            tlog.write(f"balloon not shown: {type(e).__name__}: {e}"[:300])

    from .service import default_data_dir
    sdir = service_dir or default_data_dir()
    follower = trayfollow.Follower(trayfollow.own_exe(), switching=lambda: trayfollow.switch_running(sdir))

    def release():
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
        except Exception:
            pass
        win32api.CloseHandle(held.pop("mutex"))

    def reacquire():
        m = win32event.CreateMutex(None, False, "Local\\GorillaWardenTray")
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:      # the new tray took over after all
            win32api.CloseHandle(m)
            held["late"] = True
            return
        held["mutex"] = m
        notify(hwnd, win32gui.NIM_ADD)

    def taken():
        try:
            win32api.CloseHandle(win32event.OpenMutex(win32con.SYNCHRONIZE, False, "Local\\GorillaWardenTray"))
            return True
        except Exception:
            return False

    def follow() -> bool:
        """True when this tray has handed over to the updated one and should end."""
        new = follower.check(bool(state.running))
        if follower.why != held.get("why"):     # only changes: TrayLog's once= sees the notices' lines in between
            held["why"] = follower.why
            if follower.why:
                tlog.write("update: " + follower.why)
        if not new:
            return False
        moved = trayfollow.hand_over(new, release, reacquire, taken) or held.pop("late", False)
        tlog.write(f"update: {'moved to' if moved else 'kept this tray; the new one did not start:'} {new}")
        return moved

    def report():
        try:
            programs_report(state, data_dir())
        except Exception as e:      # never the tray's end
            tlog.write(f"programs report failed: {type(e).__name__}: {e}"[:300], once=True)

    def poll():
        reported = 0.0
        while not state.quit:
            if time.monotonic() - reported >= REPORT_EVERY_S:     # for the dashboard's Programs page (Windows)
                reported = time.monotonic()
                report()
            try:
                if follow():
                    state.quit = True
                    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                    return
            except Exception as e:      # never the tray's end
                tlog.write(f"update: follow failed: {type(e).__name__}: {e}"[:300], once=True)
            if state.running:
                notices = reader.poll()
                if reader.error:
                    tlog.write("can't read notices: " + reader.error, once=True)
                elif notices:
                    tlog.write(f"{len(notices)} new notice(s)")
                else:
                    tlog.write("reading notices", once=True)
                for i, n in enumerate(notices):
                    if i:
                        time.sleep(1.5)     # back-to-back updates can replace each other before they show
                    tlog.write("notice shown as " + notify_user(n[0], n[1], fallback=balloon, urgent=n.urgent,
                                                                url=toast_url(ui_url, n.alert_id)))
                if state.light.poll():
                    tlog.write("caution light: " + state.light.light["level"])
                    notify(hwnd, win32gui.NIM_MODIFY)
                if state.light.error:
                    tlog.write("can't read the caution light: " + state.light.error, once=True)
            time.sleep(POLL_S)
            if state.refresh():
                notify(hwnd, win32gui.NIM_MODIFY)

    def blinker():
        """While lit, the lit icon and the plain one take turns; unlit, the plain one stays (one change only)."""
        shown = None
        while not state.quit:
            time.sleep(BLINK_S)
            try:
                blink["on"] = state.blinking() and not blink["on"]
                now = state.icon_name(blink["on"])
                if now != shown:
                    shown = now
                    notify(hwnd, win32gui.NIM_MODIFY)
            except Exception as e:      # never the blinking's end
                tlog.write(f"blink failed: {type(e).__name__}: {e}"[:300], once=True)
    threading.Thread(target=poll, daemon=True).start()
    threading.Thread(target=blinker, daemon=True).start()
    win32gui.PumpMessages()
    if "mutex" in held:
        win32api.CloseHandle(held["mutex"])
