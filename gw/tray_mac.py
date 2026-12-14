# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""macOS menu-bar item: the caution light and the tray menu (beta UI list item 4), with AppKit through PyObjC.

Same behaviour as the Windows and Linux trays (gw/tray.py's TrayState and LightReader do the work): green when
running, grey when not; the icon blinks yellow "!" after a warn-mode limit or a Warden problem and red (stop
square) after a stop, until acknowledged (Acknowledge in the menu, opening the alert or the dashboard). The menu
holds the same rows. One difference, as macOS menu-bar items go: any click shows the menu (while lit, its first
rows are Acknowledge and Open the alert), where Windows and Linux open the alert on a left click.
Notices: a per-user service sends them itself (gw/alerts.py, osascript); the system service (a LaunchDaemon as its
own hidden account, docs/system-account-design.md) can't reach anyone's session, so for it the menu-bar item reads
them from /local/notices and shows them, as the Windows and Linux trays do.

Started at login by its own LaunchAgent (gw/service.py, `gorilla-warden tray <data dir>`), in the user's GUI
session, with no Dock icon. Quit exits 0, so launchd leaves it stopped until the next login; a crash restarts it.
The tray's own reads go to the dashboard on 127.0.0.1 as on Windows and Linux (/local/light).

Only `run` touches AppKit (PyObjC, a macOS-only dependency in requirements.txt): MenuBar and png_bytes are plain
Python and unit-tested on every OS.
"""
import os
import struct
import subprocess
import threading
import zlib

from .tray import (BLINK_S, POLL_S, Connector, LightReader, NoticeReader, ProgramsSender, TrayLog, TrayState,
                   status_line, tray_icon_path, tooltip)
from .tray_linux import ActionWorker, for_system_service, ico_pixmaps, show_notices

STATUS_TAG = 999        # the greyed status line (as on Windows and Linux)
ICON_PT = 18            # menu-bar icons are 18 points high (Apple's Human Interface Guidelines)


def png_bytes(w: int, h: int, argb: bytes) -> bytes:
    """A PNG (8-bit RGBA, no filter) from ico_pixmaps' ARGB32 rows, top row first: what NSImage reads."""
    rows = b"".join(b"\x00" + bytes(px for p in range(r * w * 4, (r + 1) * w * 4, 4)
                                    for px in (argb[p + 1], argb[p + 2], argb[p + 3], argb[p]))
                    for r in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def icon_pngs(level: str) -> list[tuple[int, bytes]]:
    """(pixel size, PNG) for each picture in the level's .ico; [] when it can't be read (the item then shows its
    title text instead)."""
    try:
        return [(w, png_bytes(w, h, px)) for w, h, px in ico_pixmaps(tray_icon_path(level))
                if w <= 64]     # 16 to 48: enough for 18 points at 1x, 2x and 3x
    except (OSError, ValueError):
        return []


class MenuBar:
    """The menu-bar item without AppKit (unit-tested): which icon and tooltip to show, the menu's rows, and what a
    click on a row does. `run_action(fn)` runs a menu action off the main thread (opening a browser, a connect
    that writes settings): a worker thread in the real tray, at once in tests."""

    def __init__(self, state: TrayState, run_action=None):
        self.state = state
        self.run_action = run_action or ActionWorker().put
        self.blink_on = False
        self.rows: list[tuple] = []         # [(tag, label, action)], label None = separator
        # each action keeps its tag across rebuilds: a click on a menu shown before the light changed (rows came or
        # went) still means what the user saw, or nothing; never the row now in that place
        self.tags: dict[str, int] = {}
        self.shown = None       # (icon level, tooltip, (running, lit)) last put on screen
        self.rebuild()

    def icon_level(self) -> str:
        return self.state.icon_name(self.blink_on)

    def tip(self) -> str:
        light = self.state.light.light if self.state.light is not None else None
        # "Click for details" is the Windows wording; here a click shows the menu
        return tooltip(bool(self.state.running), light if self.state.lit else None).replace(
            ". Click for details", ". Click for the menu")

    def rebuild(self) -> bool:
        """The menu as the other trays build it: the greyed status line, then TrayState's rows. True if it
        changed."""
        rows = [(STATUS_TAG, status_line(self.state.running, self.state.light.light if self.state.light is not None else None), None),
                (998, None, None)]
        seps = 0
        for label, action in self.state.menu():
            if action is None:
                seps += 1
            # a grayed row has no action: its own label is its key
            key = action if action else f"separator {seps}" if label is None else f"label {label}"
            if key not in self.tags:
                self.tags[key] = len(self.tags) + 1
            rows.append((self.tags[key], label, action))
        if rows == self.rows:
            return False
        self.rows = rows
        return True

    def clicked(self, tag: int) -> bool:
        row = next((r for r in self.rows if r[0] == tag), None)
        if row is None or not row[2]:
            return False
        action = row[2]
        self.run_action(lambda: self.state.act(action))
        return True

    def tick(self, blink: bool = False) -> dict:
        """What to change on screen since the last call: {"icon": level, "tip": text, "menu": True}, each only when
        it changed (the icon's blink turn when `blink`; the menu when running or lit moved: the Acknowledge rows
        come and go with the light, the status line with running. Otherwise it's rebuilt just before it opens)."""
        if blink:
            self.blink_on = self.state.blinking() and not self.blink_on
        icon, tip, mode = self.icon_level(), self.tip(), (self.state.running, self.state.lit)
        before = self.shown or (None, None, None)
        out = {}
        if icon != before[0]:
            out["icon"] = icon
        if tip != before[1]:
            out["tip"] = tip
        if mode != before[2] and self.rebuild():
            out["menu"] = True
        self.shown = (icon, tip, mode)
        return out


def tell(title: str, text: str):
    """What a connect or disconnect did: a notification (title and text as arguments, never pasted into the
    script), as the service's own notices on macOS."""
    try:
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                        title, text], timeout=10, check=False, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        print(f"{title}: {text}")


def confirm(title: str, text: str, run=subprocess.run) -> bool:
    """The tray's Connect question (the initech's review 8, note 7a): macOS's own dialog, Cancel the default button (title
    and text as arguments, never pasted into the script). True only for "Connect anyway"."""
    try:
        r = run(["osascript", "-e", "on run argv", "-e",
                 'display dialog (item 2 of argv) with title (item 1 of argv) buttons {"Cancel", "Connect anyway"} '
                 'default button "Cancel" cancel button "Cancel" with icon caution', "-e", "end run", title, text],
                timeout=600, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and "Connect anyway" in (r.stdout or "")


def ask_delete(title: str, text: str, run=subprocess.run) -> str | None:
    """"Uninstall Gorilla Warden..."'s warning window: macOS's own dialog with a box to type in, Cancel the default
    button (title and text as arguments, never pasted into the script). What was typed after Uninstall; None for
    Cancel (or no dialog)."""
    try:
        r = run(["osascript", "-e", "on run argv", "-e",
                 'set r to display dialog (item 2 of argv) with title (item 1 of argv) default answer "" buttons '
                 '{"Cancel", "Uninstall"} default button "Cancel" cancel button "Cancel" with icon stop', "-e",
                 'if button returned of r is "Uninstall" then return "typed:" & (text returned of r)', "-e",
                 'return ""', "-e", "end run", title, text],
                timeout=600, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").rstrip("\n")
    return out[len("typed:"):] if r.returncode == 0 and out.startswith("typed:") else None


def single(folder: str):
    """One tray per user, like the Windows mutex and the Linux bus name: an open, locked file in the data folder,
    or None when another tray holds it."""
    import fcntl
    os.makedirs(folder, exist_ok=True)
    f = open(os.path.join(folder, "tray.lock"), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def poller(state: TrayState, tlog: TrayLog, stop: threading.Event, notices=None, programs=None) -> None:
    """The dashboard and proxy reads (blocking HTTP and TCP on 127.0.0.1), off the main thread. notices:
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


def run(proxy_url: str, ui_url: str, log_dir: str | None = None) -> int:     # pragma: no cover (macOS)
    """`gorilla-warden tray` on macOS. Returns 0 at Quit, and also when it can't show anything (no AppKit, another
    tray running): launchd restarts the tray only after a failure exit, and those wouldn't get better."""
    import webbrowser
    from urllib.parse import urlparse
    from .app import data_dir
    folder = log_dir or data_dir()
    tlog = TrayLog(folder)
    try:
        import AppKit
        import Foundation
    except ImportError as e:
        tlog.write(f"no AppKit (PyObjC), no menu-bar item: {e}"[:300])
        print("Gorilla Warden: no menu-bar item without PyObjC. Open the dashboard: " + ui_url)
        return 0
    lock = single(folder)
    if lock is None:        # a tray already runs for this user: started again by hand, open the dashboard
        webbrowser.open(ui_url)
        return 0
    tlog.write(f"tray started (dashboard {ui_url})")
    # the service's own data folder when given (the LaunchAgent passes it): connections are kept there, where the
    # dashboard reads them (gw/ui.py)
    state = TrayState(proxy_url, ui_url, connector=Connector(urlparse(proxy_url).port or 8790, state_dir=log_dir),
                      tell=tell, light=LightReader(ui_url), confirm=confirm)
    bar = MenuBar(state)
    notices = programs = None
    if for_system_service(folder):
        from .tray import start_set_password, start_uninstall, start_update_now, update_now_command_mac
        state.set_password = lambda: start_set_password(tell, tlog)        # Initech, Nov 18 (3a)
        programs = ProgramsSender(state, ui_url, tlog,       # the dashboard's Programs page (gw/ui.py)
                                  on_update=lambda v: start_update_now(v, tell, tlog,       # and Update now
                                                                       command=update_now_command_mac))
        state.uninstall = lambda: start_uninstall(ask_delete, tell, tlog)    # 1.1 item #1 (initech, Nov 29)
        from .alerts import desktop_sender
        send = desktop_sender(ui_url)
        if send:
            notices = (NoticeReader(ui_url), send)
            tlog.write("system service: showing its notices")
    stop = threading.Event()
    threading.Thread(target=poller, args=(state, tlog, stop, notices, programs), daemon=True).start()

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)     # no Dock icon, no app menu
    item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(AppKit.NSVariableStatusItemLength)
    images = {}

    def image(level: str):
        if level not in images:
            img = None
            pngs = icon_pngs(level)
            if pngs:
                img = AppKit.NSImage.alloc().initWithSize_((ICON_PT, ICON_PT))
                for _, data in pngs:
                    rep = AppKit.NSBitmapImageRep.imageRepWithData_(Foundation.NSData.dataWithBytes_length_(
                        data, len(data)))
                    if rep is not None:
                        rep.setSize_((ICON_PT, ICON_PT))
                        img.addRepresentation_(rep)
            images[level] = img
        return images[level]

    shown = []

    # a name of our own: PyObjC registers the class process-wide, and a framework's own "Target" would clash
    class GWMenuBarTarget(AppKit.NSObject):
        # an exception left to AppKit from these would become an Objective-C one: logged instead, as in tick_
        def clicked_(self, sender):
            try:
                bar.clicked(int(sender.tag()))
            except Exception as e:
                tlog.write(f"menu click failed: {type(e).__name__}: {e}"[:300], once=True)

        def menuNeedsUpdate_(self, menu):
            try:
                if bar.rebuild():
                    fill(menu)
            except Exception as e:
                tlog.write(f"menu update failed: {type(e).__name__}: {e}"[:300], once=True)

        def tick_(self, timer):
            try:
                if state.quit:
                    stop.set()
                    app.stop_(None)
                    # stop_ takes effect after the next event: send one, so run() returns now
                    make = AppKit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_    # noqa: E501
                    app.postEvent_atStart_(make(AppKit.NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0),
                                           True)
                    return
                changed = bar.tick(blink=True)
                if "icon" in changed:
                    img = image(changed["icon"])
                    item.button().setImage_(img)
                    item.button().setTitle_("" if img is not None else "GW")
                if "tip" in changed:
                    item.button().setToolTip_(changed["tip"])
                if changed.get("menu"):
                    fill(menu)
                if not shown and item.button().image() is not None:
                    shown.append(1)     # from the main thread, once: the item is on screen with its icon
                    tlog.write("menu-bar item shown")
            except KeyboardInterrupt:   # Ctrl-C on a tray started by hand: Quit, never an Objective-C exception
                state.quit = True
            except Exception as e:      # never the tray's end
                tlog.write(f"menu-bar update failed: {type(e).__name__}: {e}"[:300], once=True)

    target = GWMenuBarTarget.alloc().init()
    menu = AppKit.NSMenu.alloc().init()
    menu.setAutoenablesItems_(False)
    menu.setDelegate_(target)

    def fill(m):
        m.removeAllItems()
        for tag, label, action in bar.rows:
            if label is None:
                m.addItem_(AppKit.NSMenuItem.separatorItem())
                continue
            row = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "clicked:", "")
            row.setTarget_(target)
            row.setTag_(tag)
            row.setEnabled_(bool(action))
            m.addItem_(row)

    fill(menu)
    item.setMenu_(menu)
    target.tick_(None)
    timer = Foundation.NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
        BLINK_S, target, "tick:", None, True)
    # the common modes: it keeps blinking (and sees Quit) while the menu is open, not only in the default mode
    Foundation.NSRunLoop.currentRunLoop().addTimer_forMode_(timer, Foundation.NSRunLoopCommonModes)
    try:
        app.run()
    finally:
        timer.invalidate()
        stop.set()
        tlog.write("tray quit")
        lock.close()
    return 0


__all__ = ["MenuBar", "png_bytes", "icon_pngs", "run"]
