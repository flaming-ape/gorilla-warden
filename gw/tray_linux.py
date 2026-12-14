# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Linux tray icon: the caution light and the tray menu (beta UI list item 4), over D-Bus.

The desktop's tray (KDE, Xfce, Cinnamon, Ubuntu's GNOME with its AppIndicator extension) shows items that follow
the StatusNotifierItem spec: a program exports `org.kde.StatusNotifierItem` and a `com.canonical.dbusmenu` menu on
the user's session bus and registers with `org.kde.StatusNotifierWatcher`. Plain GNOME (e.g. Fedora) has no
watcher: then nothing shows, the tray keeps waiting for one, and the service's own pop-ups (gw/alerts.py,
notify-send) remain the only signal.

Same behaviour as the Windows tray (gw/tray.py, whose TrayState and LightReader do the work): green when running,
grey when not; the icon blinks yellow "!" after a warn-mode limit or a Warden problem and red (stop square) after
a stop, until acknowledged (Acknowledge in the menu, opening the alert or the dashboard); a click on a lit icon
opens the newest alert, else the dashboard. Status is NeedsAttention while lit, so a host that treats it specially
(KDE moves it out of the overflow) does so. Notices: a per-user service sends them itself (gw/alerts.py,
notify-send); the system service (its own account, docs/system-account-design.md) can't reach anyone's desktop, so
for it the tray reads them from /local/notices, as on Windows, and shows them with notify-send.

Uses jeepney (pure Python, already the Linux dependency for Secret Service): no extra packages. Only the session
bus is touched; the tray's own reads go to the dashboard on 127.0.0.1 as on Windows (/local/light).
"""
import os
import shutil
import struct
import subprocess
import threading
import time

from .tray import (BLINK_S, LIGHT_WORDS, POLL_S, Connector, LightReader, NoticeReader, ProgramsSender, TrayLog,
                   TrayState, start_update_now, tray_icon_path, status_line, tooltip)

SNI_PATH, MENU_PATH = "/StatusNotifierItem", "/MenuBar"
SNI_IFACE, MENU_IFACE = "org.kde.StatusNotifierItem", "com.canonical.dbusmenu"
PROPS_IFACE, INTRO_IFACE, PEER_IFACE = ("org.freedesktop.DBus.Properties", "org.freedesktop.DBus.Introspectable",
                                        "org.freedesktop.DBus.Peer")
WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
SINGLE_NAME = "ai.flamingape.GorillaWardenTray"     # one tray per user session, like the Windows mutex
STATUS_ID = 999         # the greyed status line's menu id (as on Windows)


def ico_pixmaps(path: str) -> list[tuple[int, int, bytes]]:
    """The .ico's 32-bit images as StatusNotifierItem pixmaps: (width, height, ARGB32 in network byte order, top
    row first). Our icons (packaging/make_app_icon.py) hold uncompressed BMP entries: BGRA rows, bottom row first."""
    with open(path, "rb") as f:
        data = f.read()
    _, kind, count = struct.unpack_from("<HHH", data, 0)
    if kind != 1:
        raise ValueError(f"{path}: not an icon file")
    out = []
    for i in range(count):
        w, h, _, _, _, bits, size, off = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
        w, h = w or 256, h or 256
        if bits != 32 or data[off:off + 4] != b"(\x00\x00\x00":      # PNG or paletted entry: not ours, skipped
            continue
        hdr = struct.unpack_from("<I", data, off)[0]
        rows = [data[off + hdr + r * w * 4: off + hdr + (r + 1) * w * 4] for r in range(h)]
        pix = bytearray()
        for row in reversed(rows):
            for p in range(0, len(row), 4):
                b, g, r, a = row[p:p + 4]
                pix += bytes((a, r, g, b))
        out.append((w, h, bytes(pix)))
    return out


def menu_label(text: str) -> str:
    """dbusmenu reads "_" as the access-key mark: a literal one is doubled."""
    return text.replace("_", "__")


INTROSPECT = {
    SNI_PATH: f"""<node>
 <interface name="{SNI_IFACE}">
  <property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/><property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/><property name="OverlayIconName" type="s" access="read"/>
  <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionMovieName" type="s" access="read"/><property name="IconThemePath" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/>
  </method>
  <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/>
  </method>
  <signal name="NewTitle"/><signal name="NewIcon"/><signal name="NewAttentionIcon"/><signal name="NewOverlayIcon"/>
  <signal name="NewToolTip"/><signal name="NewStatus"><arg name="status" type="s"/></signal>
 </interface>
</node>""",
    MENU_PATH: f"""<node>
 <interface name="{MENU_IFACE}">
  <property name="Version" type="u" access="read"/><property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/><property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout"><arg type="i" name="parentId" direction="in"/>
   <arg type="i" name="recursionDepth" direction="in"/><arg type="as" name="propertyNames" direction="in"/>
   <arg type="u" name="revision" direction="out"/><arg type="(ia{{sv}}av)" name="layout" direction="out"/></method>
  <method name="GetGroupProperties"><arg type="ai" name="ids" direction="in"/>
   <arg type="as" name="propertyNames" direction="in"/><arg type="a(ia{{sv}})" name="properties" direction="out"/>
  </method>
  <method name="GetProperty"><arg type="i" name="id" direction="in"/><arg type="s" name="name" direction="in"/>
   <arg type="v" name="value" direction="out"/></method>
  <method name="Event"><arg type="i" name="id" direction="in"/><arg type="s" name="eventId" direction="in"/>
   <arg type="v" name="data" direction="in"/><arg type="u" name="timestamp" direction="in"/></method>
  <method name="EventGroup"><arg type="a(isvu)" name="events" direction="in"/>
   <arg type="ai" name="idErrors" direction="out"/></method>
  <method name="AboutToShow"><arg type="i" name="id" direction="in"/><arg type="b" name="needUpdate" direction="out"/>
  </method>
  <method name="AboutToShowGroup"><arg type="ai" name="ids" direction="in"/>
   <arg type="ai" name="updatesNeeded" direction="out"/><arg type="ai" name="idErrors" direction="out"/></method>
  <signal name="ItemsPropertiesUpdated"><arg type="a(ia{{sv}})"/><arg type="a(ias)"/></signal>
  <signal name="LayoutUpdated"><arg type="u" name="revision"/><arg type="i" name="parent"/></signal>
 </interface>
</node>""",
    "/": f'<node><node name="{SNI_PATH[1:]}"/><node name="{MENU_PATH[1:]}"/></node>',
}


class TrayItem:
    """The D-Bus side, without a bus (unit-tested): answers method calls on the item and its menu, and says which
    signals a change needs. `run_action(fn)` runs a menu action off the D-Bus thread (opening a browser, a
    connect that writes settings): a thread in the real tray, at once in tests."""

    def __init__(self, state: TrayState, icons: dict | None = None, run_action=None):
        self.state = state
        self.icons = icons if icons is not None else {}     # icon name (tray.TRAY_ICONS) -> pixmaps
        self.run_action = run_action or ActionWorker().put
        self.blink_on = False
        self.rows: list[tuple] = []         # [(id, label, action)], label None = separator
        # each action keeps its id across rebuilds: a click from a menu shown before the light changed (rows came or
        # went) still means what the user saw, or nothing; never the row now in that place
        self.ids: dict[str, int] = {}
        self.revision = 0
        self.shown = None       # (icon, status, tooltip) last announced
        self.rebuild()

    # -- what's shown --
    def icon_level(self) -> str:
        return self.state.icon_name(self.blink_on)

    def pixmaps(self, level: str) -> list:
        if level not in self.icons:
            try:
                # 64 px and under, as on macOS: the app icon's 128 and 256 px pictures (review 8, note 8) would make
                # every icon change a third of a megabyte on the session bus, and no panel draws them
                self.icons[level] = [p for p in ico_pixmaps(tray_icon_path(level)) if p[0] <= 64]
            except (OSError, ValueError):
                self.icons[level] = []
        return self.icons[level]

    def status(self) -> str:
        return "NeedsAttention" if self.state.lit and not self.state.disarmed else "Active"   # Disarmed: yellow

    def tip(self) -> str:
        light = self.state.light.light if self.state.light is not None else None
        return tooltip(bool(self.state.running), light if self.state.lit else None)

    def sni_props(self) -> dict:
        icon = ("a(iiay)", self.pixmaps(self.icon_level()))
        return {
            "Category": ("s", "ApplicationStatus"), "Id": ("s", "gorilla-warden"), "Title": ("s", "Gorilla Warden"),
            "Status": ("s", self.status()), "WindowId": ("i", 0), "IconName": ("s", ""), "IconPixmap": icon,
            "OverlayIconName": ("s", ""), "OverlayIconPixmap": ("a(iiay)", []), "AttentionIconName": ("s", ""),
            # the same picture: a host showing the attention icon while NeedsAttention still blinks with ours
            "AttentionIconPixmap": icon, "AttentionMovieName": ("s", ""), "IconThemePath": ("s", ""),
            "ToolTip": ("(sa(iiay)ss)", ("", [], "Gorilla Warden", self.tip())), "ItemIsMenu": ("b", False),
            "Menu": ("o", MENU_PATH),
        }

    def menu_props(self) -> dict:
        return {"Version": ("u", 3), "TextDirection": ("s", "ltr"),
                "Status": ("s", "notice" if self.state.lit else "normal"), "IconThemePath": ("as", [])}

    # -- the menu --
    def rebuild(self) -> bool:
        """The menu as the Windows tray builds it at each right-click: the greyed status line, then TrayState's
        rows. Returns True (and bumps the revision) if it changed."""
        rows = [(STATUS_ID, status_line(self.state.running, self.state.light.light if self.state.light is not None else None), None),
                (998, None, None)]
        seps = 0
        for label, action in self.state.menu():
            if action is None:
                seps += 1
            # a grayed row has no action: its own label is its key
            key = action if action else f"separator {seps}" if label is None else f"label {label}"
            if key not in self.ids:
                self.ids[key] = len(self.ids) + 1
            rows.append((self.ids[key], label, action))
        if rows == self.rows:
            return False
        self.rows, self.revision = rows, self.revision + 1
        return True

    @staticmethod
    def item_props(label, action) -> dict:
        if label is None:
            return {"type": ("s", "separator")}
        props = {"label": ("s", menu_label(label))}
        if not action:          # the status line, and a row that can't be clicked
            props["enabled"] = ("b", False)
        return props

    def layout(self, parent: int, depth: int):
        root = (0, {"children-display": ("s", "submenu")},
                [("(ia{sv}av)", (i, self.item_props(lb, a), [])) for i, lb, a in self.rows] if depth != 0 else [])
        if parent == 0:
            return root
        row = next((r for r in self.rows if r[0] == parent), None)
        if row is None:
            raise KeyError(parent)
        return (row[0], self.item_props(row[1], row[2]), [])

    def props_of(self, id_: int) -> dict:
        if id_ == 0:
            return {"children-display": ("s", "submenu")}
        row = next((r for r in self.rows if r[0] == id_), None)
        if row is None:
            raise KeyError(id_)
        return self.item_props(row[1], row[2])

    def clicked(self, id_: int) -> bool:
        row = next((r for r in self.rows if r[0] == id_), None)
        if row is None:
            return False
        if row[2]:
            action = row[2]
            self.run_action(lambda: self.state.act(action))
        return True

    # -- D-Bus messages --
    def handle(self, msg) -> list:
        """Replies (and signals) for one incoming message; [] for anything that isn't a method call to us."""
        from jeepney import HeaderFields, MessageType, new_error, new_method_return
        h = msg.header
        if h.message_type != MessageType.method_call:
            return []
        path, iface, member = (h.fields.get(HeaderFields.path), h.fields.get(HeaderFields.interface),
                               h.fields.get(HeaderFields.member))
        body = msg.body
        try:
            ret = self._call(path, iface, member, body)
        except _DBusError as e:
            return [new_error(msg, e.name, "s", (e.text,))]
        except Exception as e:      # never the tray's end: the caller gets a D-Bus error
            return [new_error(msg, "org.freedesktop.DBus.Error.Failed", "s", (f"{type(e).__name__}: {e}"[:200],))]
        sig, out, extra = ret
        return [new_method_return(msg, sig, out)] + extra

    def _call(self, path, iface, member, body):
        if iface == INTRO_IFACE or (iface is None and member == "Introspect"):
            if path not in INTROSPECT:
                raise _DBusError("org.freedesktop.DBus.Error.UnknownObject", f"no object {path}")
            return "s", (INTROSPECT[path],), []
        if iface == PEER_IFACE or (iface is None and member == "Ping"):
            return (None, (), []) if member == "Ping" else ("s", ("gorilla-warden",), [])
        if path == SNI_PATH:
            props = self.sni_props
            if iface == PROPS_IFACE:
                return self._props(member, body, SNI_IFACE, props)
            if iface in (SNI_IFACE, None):
                if member == "Activate":
                    self.run_action(self.state.click)
                    return None, (), []
                if member == "SecondaryActivate":       # middle click: the dashboard
                    self.run_action(lambda: self.state.act("open"))
                    return None, (), []
                if member in ("ContextMenu", "Scroll"):  # the host shows the menu from Menu
                    return None, (), []
        elif path == MENU_PATH:
            if iface == PROPS_IFACE:
                return self._props(member, body, MENU_IFACE, self.menu_props)
            if iface in (MENU_IFACE, None):
                return self._menu_call(member, body)
        else:
            raise _DBusError("org.freedesktop.DBus.Error.UnknownObject", f"no object {path}")
        raise _DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"no method {iface}.{member}")

    def _props(self, member, body, iface, props):
        if member == "GetAll":
            return "a{sv}", ((props() if body[0] in (iface, "") else {}),), []
        if member == "Get":
            got = props()
            if body[0] not in (iface, "") or body[1] not in got:
                raise _DBusError("org.freedesktop.DBus.Error.UnknownProperty", f"no property {body[1]}")
            return "v", (got[body[1]],), []
        if member == "Set":
            raise _DBusError("org.freedesktop.DBus.Error.PropertyReadOnly", "read only")
        raise _DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"no method {member}")

    def _menu_call(self, member, body):
        bad = "com.canonical.dbusmenu.Error.UnknownId"
        if member == "GetLayout":
            try:
                return "u(ia{sv}av)", (self.revision, self.layout(body[0], body[1])), []
            except KeyError:
                raise _DBusError(bad, f"no item {body[0]}") from None
        if member == "GetGroupProperties":
            known = [0] + [r[0] for r in self.rows]
            return "a(ia{sv})", ([(i, self.props_of(i)) for i in (body[0] or known) if i in known],), []
        if member == "GetProperty":
            try:
                got = self.props_of(body[0])
            except KeyError:
                raise _DBusError(bad, f"no item {body[0]}") from None
            if body[1] not in got:
                raise _DBusError(bad, f"no property {body[1]}")
            return "v", (got[body[1]],), []
        if member == "Event":
            if body[1] == "clicked" and not self.clicked(body[0]):
                raise _DBusError(bad, f"no item {body[0]}")
            return None, (), []
        if member == "EventGroup":
            errors = [e[0] for e in body[0] if e[1] == "clicked" and not self.clicked(e[0])]
            return "ai", (errors,), []
        if member == "AboutToShow":
            changed = self.rebuild()
            return "b", (changed,), ([self.layout_signal()] if changed else [])
        if member == "AboutToShowGroup":
            changed = self.rebuild()
            return "aiai", (([0] if changed else []), []), ([self.layout_signal()] if changed else [])
        raise _DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"no method {member}")

    def layout_signal(self):
        from jeepney import DBusAddress, new_signal
        return new_signal(DBusAddress(MENU_PATH, interface=MENU_IFACE), "LayoutUpdated", "ui", (self.revision, 0))

    def tick(self, now: float | None = None, blink: bool = False) -> list:
        """Signals for whatever changed since the last call (the icon's blink turn when `blink`, status, tooltip,
        the menu when the running/lit state moved)."""
        from jeepney import DBusAddress, new_signal
        if blink:
            self.blink_on = self.state.blinking() and not self.blink_on
        item = DBusAddress(SNI_PATH, interface=SNI_IFACE)
        icon, status, tip = self.icon_level(), self.status(), self.tip()
        before = self.shown or (None, None, None)
        out = []
        if icon != before[0]:
            out += [new_signal(item, "NewIcon"), new_signal(item, "NewAttentionIcon")]
        if status != before[1]:
            out.append(new_signal(item, "NewStatus", "s", (status,)))
        if tip != before[2]:
            out.append(new_signal(item, "NewToolTip"))
        if status != before[1] or (icon == "off") != (before[0] == "off"):
            if self.rebuild():      # Acknowledge rows come and go with the light; the status line with running
                out.append(self.layout_signal())
        self.shown = (icon, status, tip)
        return out


class ActionWorker:
    """Menu actions one at a time, in order, off the D-Bus thread (as the Windows tray runs them on its window's
    thread): two quick clicks never connect twice at once or pile up pop-ups."""

    def __init__(self):
        import queue
        self.q = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def put(self, fn):
        self.q.put(fn)

    def _run(self):
        while True:
            fn = self.q.get()
            try:
                fn()
            except Exception as e:      # never the worker's end
                print(f"tray action failed: {type(e).__name__}: {e}"[:300])


class _DBusError(Exception):
    def __init__(self, name, text):
        super().__init__(text)
        self.name, self.text = name, text


def tell(title: str, text: str):
    """What a connect or disconnect did: a desktop pop-up (no message boxes without a toolkit)."""
    exe = shutil.which("notify-send")
    if exe:
        subprocess.run([exe, "--app-name=Gorilla Warden", "--", title, text], check=False, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        print(f"{title}: {text}")


def confirm_dialog(which=shutil.which, run=subprocess.run):
    """confirm(title, text) for the tray's Connect (the initech's review 8, note 7a): a question box with Cancel the default
    (zenity, else kdialog). None when neither is installed: the tray then sends the user to the dashboard."""
    zen, kde = which("zenity"), which("kdialog")
    if zen:
        def ask(title, text):
            r = run([zen, "--question", "--default-cancel", "--title", title, "--ok-label", "Connect anyway",
                     "--cancel-label", "Cancel", "--no-markup", "--text", text], check=False, timeout=600,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return r.returncode == 0
        return ask
    if kde:
        def ask(title, text):     # kdialog's warning box: Cancel is the default button
            r = run([kde, "--title", title, "--warningcontinuecancel", text, "--continue-label", "Connect anyway"],
                    check=False, timeout=600, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return r.returncode == 0
        return ask
    return None


def ask_delete_dialog(which=shutil.which, run=subprocess.run):
    """ask_delete(title, text) for "Uninstall Gorilla Warden..." (1.1, initech, Nov 29): a window with the initech's text and a
    box to type in, Uninstall and Cancel (zenity, else kdialog). What was typed after Uninstall; None for Cancel or
    the window's X. None when neither is installed: the tray then has no such row."""
    zen, kde = which("zenity"), which("kdialog")
    if zen:
        def ask(title, text):
            try:
                r = run([zen, "--entry", "--title", title, "--text", text, "--ok-label", "Uninstall",
                         "--cancel-label", "Cancel", "--width", "460"],
                        check=False, timeout=600, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            except (OSError, subprocess.SubprocessError):
                return None
            return (r.stdout or "").rstrip("\n") if r.returncode == 0 else None
        return ask
    if kde:
        def ask(title, text):
            try:
                r = run([kde, "--title", title, "--inputbox", text, ""], check=False, timeout=600,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True)
            except (OSError, subprocess.SubprocessError):
                return None
            return (r.stdout or "").rstrip("\n") if r.returncode == 0 else None
        return ask
    return None


def serve(conn, item: TrayItem, log=print, stop=None, watcher_wait: float = 0.25) -> None:
    """The D-Bus loop on an open session-bus connection: owns the item's names, registers with the watcher (again
    whenever one appears), answers calls, and sends the signals TrayItem.tick asks for. All sending is on this
    thread. Returns when `item.state.quit` (Quit in the menu) or `stop` is set."""
    from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
    from jeepney.bus_messages import DBus, MatchRule, message_bus
    bus = DBus()
    name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
    conn.send_and_get_reply(bus.RequestName(name, 4), timeout=5)
    rule = MatchRule(type="signal", sender=message_bus.bus_name, interface=message_bus.interface,
                     member="NameOwnerChanged", path=message_bus.object_path)
    rule.add_arg_condition(0, WATCHER)
    conn.send_and_get_reply(bus.AddMatch(rule), timeout=5)
    watcher = DBusAddress(WATCHER_PATH, bus_name=WATCHER, interface=WATCHER)

    def register():
        conn.send(new_method_call(watcher, "RegisterStatusNotifierItem", "s", (name,)))

    has = conn.send_and_get_reply(bus.NameHasOwner(WATCHER), timeout=5).body[0]
    log("registering with the desktop's tray" if has else
        "no tray on this desktop (StatusNotifierWatcher); waiting for one, pop-ups still show")
    if has:
        register()
    for sig in item.tick():
        conn.send(sig)
    next_blink = time.monotonic() + BLINK_S
    while not item.state.quit and not (stop is not None and stop.is_set()):
        try:
            msg = conn.receive(timeout=watcher_wait)
        except TimeoutError:
            msg = None
        if msg is not None:
            h = msg.header
            try:
                if (h.message_type == MessageType.signal and h.fields.get(HeaderFields.member) == "NameOwnerChanged"
                        and h.fields.get(HeaderFields.sender) == message_bus.bus_name     # not any peer's forgery
                        and h.fields.get(HeaderFields.signature) == "sss" and msg.body[0] == WATCHER and msg.body[2]):
                    log("the desktop's tray (re)started: registering")
                    register()
                elif h.message_type == MessageType.error and h.fields.get(HeaderFields.error_name):
                    log(f"tray host: {h.fields[HeaderFields.error_name]}: {msg.body[:1]}"[:300])
                for out in item.handle(msg):
                    conn.send(out)
            except Exception as e:      # an odd message from a peer is never the tray's end
                log(f"odd D-Bus message: {type(e).__name__}: {e}"[:300])
        now = time.monotonic()
        blink = now >= next_blink
        if blink:
            next_blink = now + BLINK_S
        for sig in item.tick(blink=blink):
            conn.send(sig)


def for_system_service(folder: str, published=None) -> bool:
    """Is the tray's service the system one (whose notices the tray shows)? Yes when the user's own folder has no
    settings of its own (no per-user install) and the system service published its addresses."""
    from .service import published_addresses
    return (not os.path.isfile(os.path.join(folder, "gorilla-warden.toml"))
            and bool((published or published_addresses)()))


def show_notices(reader: NoticeReader, send, tlog: TrayLog, start=None) -> int:
    """New notices, each shown on its own thread: notify-send with an Open button waits for the click."""
    start = start or (lambda fn, args: threading.Thread(target=fn, args=args, daemon=True).start())
    notices = reader.poll()
    if reader.error:
        tlog.write("can't read notices: " + reader.error, once=True)
    elif notices:
        tlog.write(f"{len(notices)} new notice(s)")
    for n in notices:
        start(send, (n[0], n[1], n.urgent, n.alert_id))
    return len(notices)


def poller(state: TrayState, tlog: TrayLog, stop: threading.Event, notices=None, programs=None) -> None:
    """The dashboard and proxy reads (blocking HTTP and TCP on 127.0.0.1), off the D-Bus thread. notices:
    (NoticeReader, send) for the system service, else None; programs: its ProgramsSender (gw/tray.py), else None."""
    while not state.quit and not stop.is_set():
        try:
            state.refresh()
            if state.running and notices:
                show_notices(*notices, tlog)
            if state.running and programs is not None:
                programs.tick()
            if state.running and state.light is not None:
                if state.light.poll():
                    tlog.write("caution light: " + state.light.light["level"])
                if state.light.error:
                    tlog.write("can't read the caution light: " + state.light.error, once=True)
        except Exception as e:      # never the tray's end
            tlog.write(f"poll failed: {type(e).__name__}: {e}"[:300], once=True)
        stop.wait(POLL_S)


def run(proxy_url: str, ui_url: str, bus: str = "SESSION", log_dir: str | None = None) -> int:
    """`gorilla-warden tray` on Linux. Returns 0 at Quit; 1 when there's no session bus."""
    import webbrowser
    from urllib.parse import urlparse
    from jeepney.bus_messages import DBus
    from jeepney.io.blocking import open_dbus_connection
    from .app import data_dir
    tlog = TrayLog(log_dir or data_dir())
    try:
        conn = open_dbus_connection(bus)
    except Exception as e:
        tlog.write(f"no session bus, no tray icon: {type(e).__name__}: {e}"[:300])
        print("Gorilla Warden: no desktop session bus here, so no tray icon. Open the dashboard: " + ui_url)
        return 1
    with conn:
        got = conn.send_and_get_reply(DBus().RequestName(SINGLE_NAME, 4), timeout=5).body[0]
        if got != 1:        # a tray already runs in this session: started again from the menu, open the dashboard
            webbrowser.open(ui_url)
            return 0
        tlog.write(f"tray started (dashboard {ui_url})")
        # the service's own data folder when given (the autostart entry passes it): connections are kept there,
        # where the dashboard reads them (gw/ui.py)
        state = TrayState(proxy_url, ui_url, connector=Connector(urlparse(proxy_url).port or 8790, state_dir=log_dir),
                          tell=tell, confirm=confirm_dialog(),
                          light=LightReader(ui_url))
        notices = programs = None
        if for_system_service(log_dir or data_dir()):
            programs = ProgramsSender(state, ui_url, tlog,      # the dashboard's Programs page (gw/ui.py)
                                      on_update=lambda v: start_update_now(v, tell, tlog))      # and Update now
            ask_delete = ask_delete_dialog()
            if ask_delete is not None:      # 1.1 item #1 (initech, Nov 29)
                from .tray import start_uninstall, uninstall_command_linux
                state.uninstall = lambda: start_uninstall(ask_delete, tell, tlog, command=uninstall_command_linux,
                                                          where="in a terminal")
            from .alerts import desktop_sender
            send = desktop_sender(ui_url)
            if send:
                notices = (NoticeReader(ui_url), send)
                tlog.write("system service: showing its notices")
            else:
                tlog.write("system service: no notify-send (or turned off), so no desktop notices")
        stop = threading.Event()
        threading.Thread(target=poller, args=(state, tlog, stop, notices, programs), daemon=True).start()
        try:
            serve(conn, TrayItem(state), log=tlog.write)
        finally:
            stop.set()
        tlog.write("tray quit")
    return 0


__all__ = ["TrayItem", "ico_pixmaps", "serve", "run", "LIGHT_WORDS"]
