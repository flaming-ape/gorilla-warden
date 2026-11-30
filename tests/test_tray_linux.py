# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Linux tray icon (gw/tray_linux.py, beta UI list item 4): StatusNotifierItem + dbusmenu over D-Bus. The item is
checked without a bus (every reply serialised and parsed back, so a wrong signature fails), then end to end on a
private dbus-daemon with a stand-in for the desktop's StatusNotifierWatcher (skipped where there's none)."""
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from gw import tray, tray_linux

try:
    import jeepney      # the Linux dependency (requirements.txt); absent on Windows and macOS
except ImportError:     # pragma: no cover
    jeepney = None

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


def make_item(view=None, running=True, clock=None):
    opened = []
    state = tray.TrayState(PROXY, UI, opener=opened.append, prober=lambda u: running,
                           light=light(view if view is not None else dict(tray.LightReader.OFF), clock))
    state.refresh()
    return tray_linux.TrayItem(state, run_action=lambda fn: fn()), opened


def roundtrip(msg):
    from jeepney.low_level import Parser
    if msg.header.serial in (None, -1):
        msg.header.serial = 1
    p = Parser()
    p.add_data(msg.serialise())
    return p.get_next_message()


def call(item, path, iface, member, sig=None, body=()):
    from jeepney import DBusAddress, new_method_call
    m = new_method_call(DBusAddress(path, bus_name=":1.5", interface=iface), member, sig, body)
    m.header.serial = 7
    return [roundtrip(r) for r in item.handle(roundtrip(m))]


def kind(msg):
    from jeepney import HeaderFields
    return msg.header.message_type.name, msg.header.fields.get(HeaderFields.member) or \
        msg.header.fields.get(HeaderFields.error_name)


@unittest.skipIf(jeepney is None, "jeepney is the Linux tray's D-Bus library")
class IconTest(unittest.TestCase):
    def test_every_size_and_argb_from_bgra_top_row_first(self):
        path = tray.tray_icon_path("warning")
        pix = tray_linux.ico_pixmaps(path)
        self.assertEqual([p[0] for p in pix], [16, 20, 24, 32, 40, 48, 64])
        for w, h, data in pix:
            self.assertEqual((w, h, len(data)), (w, w, w * w * 4))
        # the 16 px entry's first BMP row is the picture's bottom row: its first pixel is the pixmap's (0, 15)
        with open(path, "rb") as f:
            raw = f.read()
        off = struct.unpack_from("<I", raw, 6 + 12)[0]
        b, g, r, a = raw[off + 40: off + 44]
        self.assertEqual(pix[0][2][15 * 16 * 4: 15 * 16 * 4 + 4], bytes((a, r, g, b)))
        self.assertGreater(sum(1 for i in range(0, len(pix[0][2]), 4) if pix[0][2][i] == 255), 50)

    def test_not_an_icon(self):
        with tempfile.NamedTemporaryFile(suffix=".ico", delete=False) as f:
            f.write(b"\x00\x00\x02\x00\x00\x00")
        self.addCleanup(os.unlink, f.name)
        with self.assertRaises(ValueError):
            tray_linux.ico_pixmaps(f.name)


@unittest.skipIf(jeepney is None, "jeepney is the Linux tray's D-Bus library")
class ItemTest(unittest.TestCase):
    def props(self, item):
        (r,) = call(item, tray_linux.SNI_PATH, tray_linux.PROPS_IFACE, "GetAll", "s", (tray_linux.SNI_IFACE,))
        self.assertEqual(kind(r)[0], "method_return")
        return r.body[0]

    def test_running_unlit(self):
        item, _ = make_item()
        p = self.props(item)
        self.assertEqual(p["Status"], ("s", "Active"))
        self.assertEqual(p["Menu"], ("o", "/MenuBar"))
        self.assertEqual(p["ToolTip"][1][3], "Gorilla Warden: running")
        sizes = [x[0] for x in p["IconPixmap"][1]]     # the tray icon's sizes (review 8, note 8)
        self.assertEqual(sizes, [16, 20, 24, 32, 40, 48, 64])
        self.assertEqual(p["IconPixmap"][1][0][2], tray_linux.ico_pixmaps(tray.tray_icon_path("armed"))[0][2])

    def test_not_running_is_grey_and_says_so(self):
        item, _ = make_item(running=False)
        p = self.props(item)
        self.assertEqual(p["IconPixmap"][1][0][2], tray_linux.ico_pixmaps(tray.tray_icon_path("off"))[0][2])
        self.assertIn("isn't running", p["ToolTip"][1][3])

    def test_lit_needs_attention_blinks_and_menu_offers_acknowledge(self):
        # a new warning: green and red take turns a few seconds (BLINK_FOR), then red and faded red until it's
        # acknowledged (the initech's 0.6.2 install test, note 3)
        t = [1000.0]
        view = dict(tray.LightReader.OFF)
        item, opened = make_item(view, clock=lambda: t[0])
        view.update(LIT)                # a new warning comes
        item.state.light.poll()
        p = self.props(item)
        self.assertEqual(p["Status"], ("s", "NeedsAttention"))
        self.assertIn("Stopped: Loop stopped at", p["ToolTip"][1][3])
        item.tick()
        red = tray_linux.ico_pixmaps(tray.tray_icon_path("warning"))[0][2]
        green = tray_linux.ico_pixmaps(tray.tray_icon_path("armed"))[0][2]
        seen = []
        for _ in range(4):      # the icon takes turns, a NewIcon each time
            sigs = [kind(roundtrip(s))[1] for s in item.tick(blink=True)]
            self.assertIn("NewIcon", sigs)
            seen.append(self.props(item)["IconPixmap"][1][0][2])
            t[0] += 1
        self.assertEqual(seen, [green, red, green, red])
        dim = tray_linux.ico_pixmaps(tray.tray_icon_path("warning-dim"))[0][2]
        t[0] += tray.BLINK_FOR            # after the start: red and faded red take turns until acknowledged
        seen = []
        for _ in range(4):
            item.tick(blink=True)
            seen.append(self.props(item)["IconPixmap"][1][0][2])
        self.assertEqual(seen, [dim, red, dim, red])
        labels = [r[1] for r in item.rows]
        self.assertEqual(labels[2:4], ["Acknowledge 2 alerts", "Open the alert"])
        # a left click opens the newest alert
        self.assertEqual(kind(call(item, tray_linux.SNI_PATH, tray_linux.SNI_IFACE, "Activate", "ii", (0, 0))[0])[0],
                         "method_return")
        self.assertEqual(opened, [UI + "/#alert/9"])
        # Acknowledge: the light goes out, the status, icon and menu say so at the next tick
        ack = next(r[0] for r in item.rows if r[2] == "ack")
        call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (ack, "clicked", ("s", ""), 0))
        sigs = [kind(roundtrip(s))[1] for s in item.tick(blink=True)]
        self.assertIn("NewStatus", sigs)
        self.assertIn("LayoutUpdated", sigs)
        self.assertEqual(self.props(item)["Status"], ("s", "Active"))
        self.assertNotIn("Open the alert", [r[1] for r in item.rows])
        self.assertEqual([kind(roundtrip(s))[1] for s in item.tick(blink=True)], [])     # unlit: no more blinking

    def test_layout_status_line_greyed_then_the_windows_rows(self):
        item, opened = make_item()
        (r,) = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "GetLayout", "iias", (0, -1, []))
        rev, (root, props, children) = r.body
        self.assertEqual((root, props["children-display"]), (0, ("s", "submenu")))
        rows = [c[1] for c in children]
        self.assertEqual(rows[0][1], {"label": ("s", "Gorilla Warden: running"), "enabled": ("b", False)})
        self.assertEqual(rows[1][1], {"type": ("s", "separator")})
        self.assertEqual([x[1].get("label", (None, None))[1] for x in rows[2:]],
                         [lb for lb, _ in tray.MENU])
        dash = rows[2][0]
        call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (dash, "clicked", ("i", 0), 0))
        self.assertEqual(opened, [UI])
        (g,) = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "GetGroupProperties", "aias", ([dash, 4242], []))
        self.assertEqual(g.body[0], [(dash, {"label": ("s", "Open dashboard")})])
        (e,) = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "EventGroup", "a(isvu)",
                    ([(dash, "clicked", ("i", 0), 0), (4242, "clicked", ("i", 0), 0)],))
        self.assertEqual(e.body[0], [4242])
        self.assertEqual(len(opened), 2)

    def test_about_to_show_rebuilds_only_when_changed(self):
        item, _ = make_item()
        (r,) = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "AboutToShow", "i", (0,))
        self.assertEqual(r.body, (False,))
        item.state.light.light = dict(LIT)
        out = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "AboutToShow", "i", (0,))
        self.assertEqual(out[0].body, (True,))
        self.assertEqual(kind(out[1]), ("signal", "LayoutUpdated"))
        self.assertEqual(out[1].body[0], item.revision)

    def test_ids_stay_with_their_action_when_the_light_adds_rows(self):
        # a menu shown before the light changed: its Quit must stay Quit, never the row now in that place
        view = dict(tray.LightReader.OFF)
        item, opened = make_item(view)
        before = {a: i for i, _, a in item.rows if a}
        item.state.light.light = dict(LIT)
        item.tick()
        after = {a: i for i, _, a in item.rows if a}
        self.assertIn("ack", after)
        self.assertEqual({a: after[a] for a in before}, before)
        self.assertEqual(len({r[0] for r in item.rows}), len(item.rows))        # no id twice, separators included
        call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (before["open"], "clicked", ("s", ""), 0))
        self.assertEqual(opened, [UI])
        self.assertFalse(item.state.quit)
        # and back: Acknowledge's id from the lit menu now clicks nothing
        ack = after["ack"]
        item.state.light.light = dict(tray.LightReader.OFF)
        item.tick()
        (r,) = call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (ack, "clicked", ("s", ""), 0))
        self.assertEqual(kind(r)[0], "error")
        self.assertEqual({a: i for i, _, a in item.rows if a}, before)

    def test_actions_run_one_at_a_time_in_order(self):
        done, order = threading.Event(), []
        w = tray_linux.ActionWorker()
        w.put(lambda: (time.sleep(0.05), order.append(1)))
        w.put(lambda: 1 / 0)        # a failing action doesn't end the worker
        w.put(lambda: (order.append(2), done.set()))
        self.assertTrue(done.wait(5))
        self.assertEqual(order, [1, 2])

    def test_underscores_are_literal(self):
        self.assertEqual(tray_linux.menu_label("Connect my_agent"), "Connect my__agent")

    def test_quit_and_errors(self):
        item, _ = make_item()
        quit_id = next(r[0] for r in item.rows if r[2] == "quit")
        call(item, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (quit_id, "clicked", ("s", ""), 0))
        self.assertTrue(item.state.quit)
        for args, err in (((tray_linux.SNI_PATH, tray_linux.SNI_IFACE, "Nope"), "UnknownMethod"),
                          (("/elsewhere", tray_linux.SNI_IFACE, "Activate", "ii", (0, 0)), "UnknownObject"),
                          ((tray_linux.SNI_PATH, tray_linux.PROPS_IFACE, "Get", "ss", (tray_linux.SNI_IFACE, "X")),
                           "UnknownProperty"),
                          ((tray_linux.SNI_PATH, tray_linux.PROPS_IFACE, "Set", "ssv",
                            (tray_linux.SNI_IFACE, "Status", ("s", "x"))), "PropertyReadOnly"),
                          ((tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu", (4242, "clicked", ("s", ""), 0)),
                           "UnknownId")):
            (r,) = call(item, *args)
            self.assertEqual(kind(r)[0], "error", args)
            self.assertTrue(kind(r)[1].endswith(err), (args, kind(r)))

    def test_introspection_is_valid_xml(self):
        import xml.etree.ElementTree as ET
        item, _ = make_item()
        for path in (tray_linux.SNI_PATH, tray_linux.MENU_PATH, "/"):
            (r,) = call(item, path, tray_linux.INTRO_IFACE, "Introspect")
            ET.fromstring(r.body[0])

    def test_a_failing_action_answers_an_error_not_a_crash(self):
        item, _ = make_item()
        item.state.act = lambda a: (_ for _ in ()).throw(RuntimeError("boom"))
        (r,) = call(item, tray_linux.SNI_PATH, tray_linux.SNI_IFACE, "SecondaryActivate", "ii", (0, 0))
        self.assertEqual(kind(r), ("error", "org.freedesktop.DBus.Error.Failed"))


BUS_CONF = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:dir={dir}</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/>
<allow own="*"/></policy></busconfig>"""


@unittest.skipIf(jeepney is None or not sys.platform.startswith("linux") or not shutil.which("dbus-daemon"),
                 "needs a dbus-daemon (Linux)")
class RealBusTest(unittest.TestCase):
    """The loop on a private session bus: registers with the watcher, answers the host's calls, Quit ends it."""

    def setUp(self):
        from jeepney.io.blocking import open_dbus_connection
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conf = os.path.join(tmp.name, "bus.conf")
        with open(conf, "w") as f:
            f.write(BUS_CONF.format(dir=tmp.name))
        self.daemon = subprocess.Popen(["dbus-daemon", f"--config-file={conf}", "--nofork", "--print-address=1"],
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(self.daemon.wait, 10)
        self.addCleanup(self.daemon.terminate)
        self.addCleanup(self.daemon.stdout.close)
        self.addr = self.daemon.stdout.readline().strip()
        self.host = open_dbus_connection(self.addr)
        self.addCleanup(self.host.close)

    def host_call(self, dest, path, iface, member, sig=None, body=()):
        from jeepney import DBusAddress, new_method_call
        return self.host.send_and_get_reply(
            new_method_call(DBusAddress(path, bus_name=dest, interface=iface), member, sig, body), timeout=5)

    def wait_register(self, deadline_s=5.0):
        from jeepney import HeaderFields, MessageType, new_method_return
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            try:
                m = self.host.receive(timeout=0.2)
            except TimeoutError:
                continue
            if (m.header.message_type == MessageType.method_call
                    and m.header.fields.get(HeaderFields.member) == "RegisterStatusNotifierItem"):
                self.host.send(new_method_return(m))
                return m.body[0], m.header.fields[HeaderFields.sender]
        self.fail("no RegisterStatusNotifierItem")

    def test_registers_answers_and_quits(self):
        from jeepney.bus_messages import DBus
        from jeepney.io.blocking import open_dbus_connection
        view = dict(LIT)
        item, opened = make_item(view)
        conn = open_dbus_connection(self.addr)
        self.addCleanup(conn.close)
        done = threading.Event()
        logs = []

        def loop():
            try:
                tray_linux.serve(conn, item, log=logs.append)
            finally:
                done.set()
        # the watcher appears after the tray started: the tray registers when it does
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        time.sleep(0.3)
        self.assertEqual(self.host.send_and_get_reply(DBus().RequestName(tray_linux.WATCHER, 4), timeout=5).body[0], 1)
        name, sender = self.wait_register()
        self.assertTrue(name.startswith("org.kde.StatusNotifierItem-"), name)
        self.assertIn("no tray on this desktop", logs[0])
        props = self.host_call(name, tray_linux.SNI_PATH, tray_linux.PROPS_IFACE, "GetAll", "s",
                               (tray_linux.SNI_IFACE,)).body[0]
        self.assertEqual(props["Status"], ("s", "NeedsAttention"))
        self.host_call(sender, tray_linux.SNI_PATH, tray_linux.SNI_IFACE, "Activate", "ii", (0, 0))
        self.assertEqual(opened, [UI + "/#alert/9"])
        rev, layout = self.host_call(name, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "GetLayout", "iias",
                                     (0, -1, [])).body
        quit_id = next(c[1][0] for c in layout[2] if c[1][1].get("label") == ("s", "Quit tray icon (Gorilla Warden keeps running)"))
        self.host_call(name, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu",
                       (quit_id, "clicked", ("s", ""), 0))
        self.assertTrue(done.wait(5), "the loop didn't end at Quit")

    def test_a_forged_signal_neither_ends_nor_reregisters_the_tray(self):
        from jeepney import DBusAddress, HeaderFields, new_signal
        from jeepney.bus_messages import DBus
        from jeepney.io.blocking import open_dbus_connection
        item, _ = make_item()
        conn = open_dbus_connection(self.addr)
        self.addCleanup(conn.close)
        stop, done = threading.Event(), threading.Event()
        self.addCleanup(stop.set)
        threading.Thread(target=lambda: (tray_linux.serve(conn, item, log=lambda s: None, stop=stop), done.set()),
                         daemon=True).start()
        time.sleep(0.3)
        self.host.send_and_get_reply(DBus().RequestName(tray_linux.WATCHER, 4), timeout=5)
        self.wait_register()        # the bus's own NameOwnerChanged: the real one
        bus_iface = DBusAddress("/org/freedesktop/DBus", bus_name=conn.unique_name, interface="org.freedesktop.DBus")
        for sig, body in (("s", ("x",)), ("sss", (tray_linux.WATCHER, "", ":1.99"))):   # malformed; and not from the bus
            forged = new_signal(bus_iface, "NameOwnerChanged", sig, body)
            forged.header.fields[HeaderFields.destination] = conn.unique_name     # sent to the tray directly
            self.host.send(forged)
        try:
            m = self.wait_register(deadline_s=1.0)
        except AssertionError:
            m = None
        self.assertIsNone(m, "a peer's forged NameOwnerChanged made the tray register")
        self.assertFalse(done.is_set())
        name = self.host_call(conn.unique_name, tray_linux.SNI_PATH, tray_linux.PROPS_IFACE, "Get", "ss",
                              (tray_linux.SNI_IFACE, "Status")).body[0]
        self.assertEqual(name, ("s", "Active"))

    def test_run_keeps_connections_in_the_given_data_folder(self):
        from unittest import mock
        from jeepney.bus_messages import DBus
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        made = []

        class Conn(tray.Connector):
            def __init__(self, port, env=None, state_dir=None):
                made.append(state_dir)
                super().__init__(port, env, state_dir)
        self.host.send_and_get_reply(DBus().RequestName(tray_linux.WATCHER, 4), timeout=5)
        done = threading.Event()
        with mock.patch.object(tray_linux, "Connector", Conn):
            threading.Thread(target=lambda: (tray_linux.run("http://127.0.0.1:1", "http://127.0.0.1:1",
                                                            bus=self.addr, log_dir=tmp.name), done.set()),
                             daemon=True).start()
            name, _ = self.wait_register()
            self.assertEqual(made, [tmp.name])
            rev, layout = self.host_call(name, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "GetLayout", "iias",
                                         (0, -1, [])).body
            quit_id = next(c[1][0] for c in layout[2] if c[1][1].get("label") == ("s", "Quit tray icon (Gorilla Warden keeps running)"))
            self.host_call(name, tray_linux.MENU_PATH, tray_linux.MENU_IFACE, "Event", "isvu",
                           (quit_id, "clicked", ("s", ""), 0))
            self.assertTrue(done.wait(10))
        self.assertTrue(os.path.exists(os.path.join(tmp.name, "tray.log")))



class SystemServiceNoticesTest(unittest.TestCase):
    """The system service (its own account) can't reach the desktop: the tray shows its notices (as on Windows)."""

    def test_only_for_the_system_service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        published = lambda: (PROXY, UI)     # noqa: E731
        self.assertTrue(tray_linux.for_system_service(tmp.name, published))
        self.assertFalse(tray_linux.for_system_service(tmp.name, lambda: None))       # no system service
        with open(os.path.join(tmp.name, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write("")
        # a per-user install of its own: its service sends its notices itself (no double pop-ups)
        self.assertFalse(tray_linux.for_system_service(tmp.name, published))

    def test_new_notices_shown_each_on_its_own_thread(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        answers = [{"boot": "b", "last": 3, "notices": []},
                   {"boot": "b", "last": 5, "notices": [
                       {"id": 4, "kind": "loop", "title": "Loop stopped", "text": "coder: same request 6 times"},
                       {"id": 5, "kind": "limit", "title": "Limit passed", "text": "coder: $2.10 of $2.00"}]}]
        reader = tray.NoticeReader(UI, fetch=lambda url: answers.pop(0))
        started = []
        log = tray.TrayLog(tmp.name)
        start = lambda fn, args: started.append((fn, args))     # noqa: E731
        self.assertEqual(tray_linux.show_notices(reader, "send", log, start), 0)    # the first answer: start point
        self.assertEqual(tray_linux.show_notices(reader, "send", log, start), 2)
        self.assertEqual(started, [("send", ("Loop stopped", "coder: same request 6 times", True, 4)),
                                   ("send", ("Limit passed", "coder: $2.10 of $2.00", False, 5))])

    def test_dashboard_down_is_logged_not_shown(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def down(url):
            raise OSError("refused")
        reader = tray.NoticeReader(UI, fetch=down)
        started = []
        self.assertEqual(tray_linux.show_notices(reader, "send", tray.TrayLog(tmp.name),
                                                 lambda fn, args: started.append(args)), 0)
        self.assertEqual(started, [])
        with open(os.path.join(tmp.name, "tray.log"), encoding="utf-8") as f:
            self.assertIn("can't read notices", f.read())


if __name__ == "__main__":
    unittest.main()
