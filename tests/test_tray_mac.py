# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""macOS menu-bar item (gw/tray_mac.py, beta UI list item 4). Its plain-Python part (icons as PNG, the menu's rows
and what changes on screen) is checked on every OS; on macOS with PyObjC, the real `gorilla-warden tray` runs
against a stand-in dashboard that answers a red light, and its log must show the light read and no AppKit
failure (CI's macOS runner has a logged-in desktop session)."""
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib

from gw import tray, tray_linux, tray_mac

UI, PROXY = "http://127.0.0.1:8780", "http://127.0.0.1:8790"
LIT = {"level": "warning", "count": 2, "last": 9, "url": "/#alert/9",
       "alert": {"id": 9, "ts": 1792395879, "title": "Loop stopped", "kind": "loop"}}


def light(view, clock=None):
    """A LightReader whose dashboard answers `view` (a dict, changed in place by the test)."""
    def fetch(url, post=None):
        if post is not None:
            view.clear()
            view.update(tray.LightReader.OFF)
        return dict(view)
    r = tray.LightReader(UI, fetch=fetch, **({"clock": clock} if clock else {}))
    r.poll()
    return r


def make_bar(view=None, running=True, clock=None):
    opened = []
    state = tray.TrayState(PROXY, UI, opener=opened.append, prober=lambda u: running,
                           light=light(view if view is not None else dict(tray.LightReader.OFF), clock))
    state.refresh()
    return tray_mac.MenuBar(state, run_action=lambda fn: fn()), opened


def read_png(data: bytes):
    """(width, height, RGBA rows) of an 8-bit RGBA PNG with no filters, every chunk's CRC checked."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        assert struct.unpack(">I", data[pos + 8 + n:pos + 12 + n])[0] == zlib.crc32(kind + body), kind
        chunks[kind] = chunks.get(kind, b"") + body
        pos += 12 + n
    w, h, depth, color, _, _, _ = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert (depth, color) == (8, 6) and b"IEND" in chunks
    raw = zlib.decompress(chunks[b"IDAT"])
    rows = [raw[r * (w * 4 + 1):(r + 1) * (w * 4 + 1)] for r in range(h)]
    assert all(r[0] == 0 for r in rows)
    return w, h, [r[1:] for r in rows]


class IconTest(unittest.TestCase):
    def test_png_holds_the_icons_pixels_as_rgba_top_row_first(self):
        for level in tray.TRAY_ICONS:
            pix = tray_linux.ico_pixmaps(tray.tray_icon_path(level))
            pngs = dict(tray_mac.icon_pngs(level))
            self.assertEqual(sorted(pngs), [16, 20, 24, 32, 40, 48, 64])
            for w, h, argb in pix:
                pw, ph, rows = read_png(pngs[w])
                self.assertEqual((pw, ph), (w, h))
                rgba = b"".join(rows)
                for p in (0, len(argb) // 2, len(argb) - 4):      # a few pixels, ARGB -> RGBA
                    self.assertEqual(rgba[p:p + 4], argb[p + 1:p + 4] + argb[p:p + 1])
        self.assertNotEqual(dict(tray_mac.icon_pngs("warning"))[16], dict(tray_mac.icon_pngs("armed"))[16])

    def test_unreadable_icon_gives_no_pictures(self):
        from unittest import mock
        with mock.patch.object(tray_mac, "tray_icon_path", return_value=os.path.join(tempfile.gettempdir(), "no.ico")):
            self.assertEqual(tray_mac.icon_pngs("armed"), [])


class MenuBarTest(unittest.TestCase):
    def test_rows_status_line_first_and_greyed(self):
        bar, _ = make_bar()
        self.assertEqual(bar.rows[0], (tray_mac.STATUS_TAG, "Gorilla Warden: running", None))
        self.assertEqual(bar.rows[1][1], None)          # separator
        self.assertEqual([r[2] for r in bar.rows[2:]], [a for _, a in tray.MENU])
        self.assertFalse(bar.clicked(tray_mac.STATUS_TAG))      # greyed: nothing happens
        self.assertFalse(bar.clicked(12345))

    def test_lit_rows_and_click_acknowledges_and_opens(self):
        view = dict(LIT)
        bar, opened = make_bar(view)
        labels = [r[1] for r in bar.rows]
        self.assertEqual(labels[2:4], ["Acknowledge 2 alerts", "Open the alert"])
        alert = next(t for t, _, a in bar.rows if a == "alert")
        self.assertTrue(bar.clicked(alert))
        self.assertEqual(opened, [UI + "/#alert/9"])
        ack = next(t for t, _, a in bar.rows if a == "ack")
        self.assertTrue(bar.clicked(ack))
        self.assertFalse(bar.state.lit)

    def test_a_tag_keeps_its_action_when_rows_come_and_go(self):
        view = dict(LIT)
        bar, _ = make_bar(view)
        quit_tag = next(t for t, _, a in bar.rows if a == "quit")
        ack_tag = next(t for t, _, a in bar.rows if a == "ack")
        bar.state.light.ack()
        self.assertTrue(bar.rebuild())
        self.assertEqual(next(t for t, _, a in bar.rows if a == "quit"), quit_tag)
        self.assertFalse(bar.clicked(ack_tag))       # a menu shown while lit: its Acknowledge row is gone, no-op
        self.assertTrue(bar.clicked(quit_tag))
        self.assertTrue(bar.state.quit)

    def test_tick_blinks_the_icon_and_rebuilds_the_menu_only_when_lit_or_running_moves(self):
        # a warning there at the start blinks red and faded red at once; a new one starts with green and red for a few
        # seconds, then the same until acknowledged (the initech's 0.6.2 install test, note 3)
        t = [1000.0]
        view = dict(LIT)
        bar, _ = make_bar(view, clock=lambda: t[0])
        first = bar.tick()
        self.assertEqual(first["icon"], "warning")
        self.assertIn("Stopped: Loop stopped at", first["tip"])
        self.assertTrue(first["tip"].endswith("(+1 more). Click for the menu"))
        self.assertEqual(bar.tick(blink=True), {"icon": "warning-dim"})      # one already there: the slow blink
        self.assertEqual(bar.tick(blink=True), {"icon": "warning"})
        calls = []
        bar.state.menu = (lambda orig: lambda: calls.append(1) or orig())(bar.state.menu)
        view.update(count=3, last=10)                        # a new warning
        bar.state.light.poll()
        self.assertEqual(bar.tick(blink=True)["icon"], "armed")
        self.assertEqual(bar.tick(blink=True), {"icon": "warning"})
        self.assertEqual(bar.tick(), {})
        self.assertEqual(calls, [])         # blinking never reads the programs' settings again
        t[0] += tray.BLINK_FOR
        self.assertEqual(bar.tick(blink=True), {"icon": "warning-dim"})    # after the start: red and faded red
        self.assertEqual(bar.tick(blink=True), {"icon": "warning"})
        bar.state.light.ack()
        out = bar.tick(blink=True)
        self.assertEqual(out["tip"], "Gorilla Warden: running")
        self.assertTrue(out["menu"])
        self.assertEqual(out["icon"], "armed")               # acknowledged: green
        self.assertEqual(bar.tick(blink=True), {})

    def test_not_running_is_grey_with_its_status_line(self):
        bar, _ = make_bar(dict(LIT), running=False)
        out = bar.tick(blink=True)
        self.assertEqual(out["icon"], "off")
        self.assertEqual(out["tip"], "Gorilla Warden isn't running: agents sent through it can't reach their "
                                     "providers. Restart the computer to start it again.")
        self.assertEqual(bar.rows[0][1], status_line_off())
        self.assertNotIn("ack", [a for _, _, a in bar.rows])      # the light only while running


def status_line_off():
    return tray.status_line(False)


@unittest.skipIf(os.name == "nt", "the lock is the macOS (and Linux) one")
class SingleTest(unittest.TestCase):
    def test_second_tray_finds_the_lock_taken(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        a = tray_mac.single(d)
        self.addCleanup(a.close)
        self.assertIsNotNone(a)
        # flock is per open file: a second open in this process is refused like another process would be
        self.assertIsNone(tray_mac.single(d))
        a.close()
        b = tray_mac.single(d)
        self.assertIsNotNone(b)
        b.close()


def _appkit():
    if sys.platform != "darwin":
        return False
    try:
        import AppKit  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_appkit(), "the real menu-bar item needs macOS with PyObjC")
class RealMenuBarTest(unittest.TestCase):       # pragma: no cover (macOS)
    def test_tray_runs_reads_the_light_and_shows_it_without_appkit_errors(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        proxy = socket.socket()
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(8)
        self.addCleanup(proxy.close)

        class Light(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(LIT if self.path == "/local/light" else {}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        ui = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Light)
        self.addCleanup(ui.server_close)
        threading.Thread(target=ui.serve_forever, daemon=True).start()
        self.addCleanup(ui.shutdown)
        with open(os.path.join(d, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f"[server]\nport = {proxy.getsockname()[1]}\n[ui]\nport = {ui.server_address[1]}\n")
        env = dict(os.environ, GW_NO_DESKTOP_ALERTS="1")
        p = subprocess.Popen([sys.executable, "-m", "gw.app", "tray", d], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: p.stdout.close())
        log = os.path.join(d, "tray.log")
        text = ""
        for _ in range(100):
            time.sleep(0.1)
            if os.path.exists(log):
                with open(log, encoding="utf-8") as f:
                    text = f.read()
            if "caution light: warning" in text and "menu-bar item shown" in text and p.poll() is None:
                time.sleep(2.5)        # a few blink turns: both icons put on screen, the menu rebuilt
                break
        alive = p.poll() is None
        p.terminate()
        try:
            out = p.communicate(timeout=10)[0].decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            p.kill()
            out = p.communicate()[0].decode("utf-8", "replace")
        with open(log, encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(alive, out[-2000:] + text)
        self.assertIn("tray started", text)
        self.assertIn("caution light: warning", text)
        self.assertIn("menu-bar item shown", text)      # the main thread got its icon on screen, not only the poller
        self.assertNotIn("failed", text, text)
        self.assertNotIn("Traceback", out, out[-2000:])



class SystemServiceNoticesTest(unittest.TestCase):
    """The LaunchDaemon can't reach a user's session: the menu-bar item shows its notices."""

    def test_poller_shows_notices_only_when_given(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        answers = [{"boot": "b", "last": 1, "notices": []},
                   {"boot": "b", "last": 2, "notices": [{"id": 2, "kind": "blocked", "title": "Request blocked",
                                                         "text": "coder: over $5.00"}]}]
        shown = []

        class State:
            running, quit, light, rounds = True, False, None, 0

            def refresh(self):
                self.rounds += 1
                self.quit = self.rounds > 2
        stop = threading.Event()
        with unittest.mock.patch.object(tray_mac, "POLL_S", 0), \
                unittest.mock.patch.object(tray_linux.threading, "Thread") as th:
            th.side_effect = lambda target, args, daemon: type("T", (), {"start": lambda s: shown.append(args)})()
            tray_mac.poller(State(), tray.TrayLog(tmp.name), stop,
                            (tray.NoticeReader("http://127.0.0.1:8780", fetch=lambda u: answers.pop(0)), "send"))
        self.assertEqual(shown, [("Request blocked", "coder: over $5.00", True, 2)])
        st = State()
        tray_mac.poller(st, tray.TrayLog(tmp.name), stop)           # a per-user service: none
        self.assertEqual(st.rounds, 3)


if __name__ == "__main__":
    unittest.main()
