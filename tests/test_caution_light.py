"""The caution light (beta UI list item 4, initech, Oct 18): alerts kept across a dashboard restart, the light's level
from the unacknowledged ones, acknowledging, and the loopback /local/light for the tray."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from gw import alerts, config, tray
from gw.events import EventHub
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.test_alerts import FakeReg, done

H = {"X-GW-UI": "1"}


class LightTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.now = 1000.0
        self.reg = FakeReg()
        self.dbs = []
        self.book = self.open()

    def open(self):
        book = alerts.AlertBook(self.reg, clock=lambda: self.now, db=os.path.join(self.d, "a.db"))
        self.addCleanup(book.close)
        return book

    def query(self, sql):
        db = sqlite3.connect(os.path.join(self.d, "a.db"), isolation_level=None)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_levels_and_acknowledge(self):
        self.assertEqual(self.book.light(), {"level": "ok", "count": 0, "last": 0, "alert": None})
        self.book.update_offer({"version": "9.0.0"})
        self.assertEqual(self.book.light()["level"], "ok")             # an update offer doesn't light it
        w = self.book.on_event(done(outcome="warn"))
        self.assertEqual((self.book.light()["level"], self.book.light()["alert"]["id"]), ("caution", w["id"]))
        stop = self.book.on_event(done(agent="t/b", outcome="loop"))
        self.book.on_event(done(agent="t/c", outcome="warn"))
        light = self.book.light()
        self.assertEqual((light["level"], light["count"], light["alert"]["id"], light["last"]),
                         ("warning", 3, stop["id"], stop["id"] + 1))
        self.assertNotIn("text", light["alert"])
        self.assertEqual(self.book.ack(stop["id"])["level"], "caution")   # red acknowledged, the later yellow stays
        self.assertEqual(self.book.ack()["level"], "ok")
        self.assertEqual(self.book.ack(1)["level"], "ok")                 # never moves back

    def test_ack_cannot_hide_alerts_yet_to_come(self):
        self.book.on_event(done(outcome="warn"))
        self.book.ack(10 ** 6)
        self.book.on_event(done(outcome="loop"))
        self.assertEqual(self.book.light()["level"], "warning")
        with self.assertRaises(ValueError):
            self.book.ack("x")

    def test_kept_across_a_restart(self):
        a = self.book.on_event(done(outcome="loop"))
        self.book.on_event(done(agent="t/b", outcome="warn"))
        self.book.ack(a["id"])
        self.book.flush()
        again = self.open()
        self.assertEqual([x["id"] for x in again.recent()], [2, 1])
        self.assertEqual(again.get(1)["text"], a["text"])
        self.assertEqual(again.light()["level"], "caution")              # the acknowledgement is kept too
        self.assertEqual(again.on_event(done(agent="t/c", outcome="loop"))["id"], 3)   # ids go on
        # the tray after a restart: only this start's alerts (the kept ones were shown before)
        self.assertEqual([x["id"] for x in again.since(0, "old-boot")], [3])
        self.assertEqual([x["id"] for x in again.since(0, again.boot)], [1, 2, 3])

    def test_only_the_last_100_kept(self):
        for i in range(alerts.KEEP + 5):
            self.book.on_event(done(agent=f"t/{i}", outcome="loop"))
        self.book.flush()
        self.assertEqual(self.query("SELECT COUNT(*), MIN(id) FROM alerts"), [(alerts.KEEP, 6)])
        self.assertEqual(len(self.open().items), alerts.KEEP)

    def test_new_database_after_an_acknowledgement(self):
        self.book.flush()
        self.query("INSERT INTO ui_settings VALUES('alerts_ack', '50')")   # alerts of an earlier database gone
        book = self.open()
        book.on_event(done(outcome="loop"))
        self.assertEqual(book.light()["level"], "warning")

    def test_unwritable_database_still_alerts(self):
        book = alerts.AlertBook(self.reg, clock=lambda: self.now, db=os.path.join(self.d, "no", "such", "a.db"))
        self.addCleanup(book.close)
        self.assertIsNotNone(book.on_event(done(outcome="loop")))
        self.assertEqual(book.ack()["level"], "ok")
        book.flush()

    def test_a_locked_database_never_holds_up_the_caller(self):
        """Review (Oct 18): the writes were on the event loop, with the connection's 10 s wait for a lock."""
        import time
        self.book.flush()
        lock = sqlite3.connect(os.path.join(self.d, "a.db"), isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic()
        self.book.on_event(done(outcome="loop"))
        self.book.ack()
        self.assertLess(time.monotonic() - t0, 0.5)
        lock.execute("COMMIT")
        self.book.flush()
        self.assertEqual(self.query("SELECT kind FROM alerts"), [("loop",)])

    def test_stops_pop_up_as_urgent(self):
        import threading
        got, ev = [], threading.Event()
        self.book.sender = lambda t, x, u=False, i=None: (got.append((t.split(" at ")[0], u)), ev.set())
        for outcome, agent in (("warn", "t/a"), ("loop", "t/b"), ("blocked", "t/c")):
            ev.clear()
            self.book.on_event(done(agent=agent, outcome=outcome))
            self.assertTrue(ev.wait(5))
        self.assertEqual(got, [("Limit passed (warning only)", False), ("Loop stopped", True), ("Request blocked", True)])

    def test_linux_pop_up_open_button(self):
        from unittest import mock
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            out = "Usage ... -A, --action=[NAME=]Text..." if argv[-1] == "--help" else clicked[0]
            return mock.Mock(stdout=out, returncode=0)
        env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}
        which = lambda name: f"/usr/bin/{name}"                       # noqa: E731
        with mock.patch.dict(os.environ, env), mock.patch.object(alerts.sys, "platform", "linux"), \
                mock.patch.object(alerts.shutil, "which", side_effect=which), \
                mock.patch.object(alerts.subprocess, "run", side_effect=run):
            os.environ.pop("GW_CONTAINER", None)
            os.environ.pop("GW_NO_DESKTOP_ALERTS", None)
            send = alerts.desktop_sender("http://127.0.0.1:8780")
            clicked = ["open\n"]
            calls.clear()
            send("Loop stopped at 20:43", "t/a", True, 7)
            self.assertEqual(calls[0][-5:], ["--urgency=critical", "--action=open=Open", "--", "Loop stopped at 20:43", "t/a"])
            self.assertEqual(calls[1], ["/usr/bin/xdg-open", "http://127.0.0.1:8780/#alert/7"])
            clicked = [""]                                              # dismissed: nothing opened
            calls.clear()
            send("Limit passed at 20:44", "t/b", False, 8)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("--urgency=critical", calls[0])
            calls.clear()
            send("x", "y", False, "8; rm -rf ~")                          # only a number makes a link
            self.assertNotIn("--action=open=Open", calls[0])
            clicked = ["open"]
            calls.clear()
            alerts.desktop_sender()("x", "y", True, 9)                  # no dashboard address: no button
            self.assertEqual(len(calls), 1)
            self.assertNotIn("--action=open=Open", calls[0])

    def test_linux_pop_up_without_actions(self):
        from unittest import mock
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return mock.Mock(stdout="Usage: notify-send [OPTION...] <SUMMARY> [BODY]" if argv[-1] == "--help" else "open")
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}), \
                mock.patch.object(alerts.sys, "platform", "linux"), \
                mock.patch.object(alerts.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"), \
                mock.patch.object(alerts.subprocess, "run", side_effect=run):
            os.environ.pop("GW_CONTAINER", None)
            os.environ.pop("GW_NO_DESKTOP_ALERTS", None)
            alerts.desktop_sender("http://127.0.0.1:8780")("x", "y", True, 3)
        self.assertEqual(len(calls), 2)                                 # --help, then the pop-up only
        self.assertNotIn("--action=open=Open", calls[1])

    def test_light_view_link(self):
        self.assertEqual(alerts.light_view(self.book)["url"], "/")
        a = self.book.on_event(done(outcome="loop"))
        v = alerts.light_view(self.book)
        self.assertEqual((v["url"], v["boot"]), (f"/#alert/{a['id']}", self.book.boot))


class DashboardCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.hub = EventHub()
        self.app = make_ui_app(self.cfg, self.reg, self.hub)
        self.ui = self.app["ui"]
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)


class LightEndpointTest(DashboardCase):
    async def test_tray_light_and_acknowledge(self):
        self.hub.publish(done(outcome="loop"))
        st, v = await self.j("GET", "/local/light", headers={})          # no sign-in
        self.assertEqual((st, v["level"], v["url"]), (200, "warning", "/#alert/1"))
        self.assertNotIn("cost", json.dumps(v))
        self.assertEqual((await self.j("POST", "/local/light/ack", {}, headers={}))[0], 403)   # no X-GW-Tray
        # the alert alone: the loop's fleet entry keeps it lit (initech, Nov 4); the tray's Acknowledge sends "fleet"
        st, v = await self.j("POST", "/local/light/ack", {"upto": 1}, headers={"X-GW-Tray": "1"})
        self.assertEqual((st, v["level"], v["fleet"]["red"]), (200, "warning", 1))
        st, v = await self.j("POST", "/local/light/ack", {"upto": 1, "fleet": True}, headers={"X-GW-Tray": "1"})
        self.assertEqual((st, v["level"]), (200, "ok"))
        self.ui.alerts.flush()
        self.assertEqual(self.reg.get_setting("alerts_ack"), "1")

    async def test_tray_light_refused_from_a_web_page_or_proxy(self):
        self.hub.publish(done(outcome="loop"))
        st, _ = await self.j("POST", "/local/light/ack", {}, headers={"X-GW-Tray": "1", "Origin": "https://evil.example"})
        self.assertEqual(st, 403)
        for path, method in (("/local/light", "GET"), ("/local/light/ack", "POST")):
            st, _ = await self.j(method, path, {}, headers={"X-GW-Tray": "1", "X-Forwarded-For": "203.0.113.9"})
            self.assertEqual(st, 403, path)
        self.assertEqual(self.ui.alerts.light()["level"], "warning")

    async def test_dashboard_alert_details_and_ack_need_sign_in(self):
        self.hub.publish(done(outcome="warn"))
        self.assertEqual((await self.j("GET", "/api/alerts/1"))[0], 401)
        self.assertEqual((await self.j("POST", "/api/alerts/ack", {}))[0], 401)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, live = await self.j("GET", "/api/live")
        self.assertEqual(live["light"]["level"], "caution")
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "caution")
        st, d = await self.j("GET", "/api/alerts/1")                      # opening the alert acknowledges it
        # ... but its fleet entry (CAUTION) keeps the light lit until acknowledged there (initech, Nov 4)
        self.assertEqual((st, d["alert"]["kind"], d["light"]["level"], d["light"]["fleet"]),
                         (200, "limit", "caution", {"red": 0, "yellow": 1}))
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"all": True}))[0], 200)
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "ok")
        st, d = await self.j("GET", "/api/alerts/99")
        self.assertEqual(st, 404)
        self.assertIn("last 100", d["error"])
        self.hub.publish(done(agent="t/c", outcome="blocked"))      # Acknowledge all alone: the light's alerts too
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "warning")
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"all": True}))[0], 200)
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "ok")
        self.hub.publish(done(agent="t/b", outcome="blocked"))
        st, d = await self.j("POST", "/api/alerts/ack", {})
        self.assertEqual((st, d["light"]["level"]), (200, "warning"))       # t/b's STOPPED entry
        self.assertEqual((await self.j("POST", "/api/fleet/ack", {"all": True}))[0], 200)
        self.assertEqual((await self.j("GET", "/api/alerts"))[1]["light"]["level"], "ok")
        self.assertEqual((await self.j("POST", "/api/alerts/ack", {"upto": "x"}))[0], 400)

    async def test_kept_across_a_dashboard_restart(self):
        self.hub.publish(done(outcome="loop"))
        self.ui.alerts.flush()
        app2 = make_ui_app(self.cfg, self.reg, EventHub())
        self.addCleanup(app2["ui"].alerts.close)
        self.assertEqual([a["kind"] for a in app2["ui"].alerts.recent()], ["loop"])
        self.assertEqual(app2["ui"].alerts.light()["level"], "warning")


LIT = {"level": "warning", "count": 2, "last": 7, "url": "/#alert/6", "boot": "b",
       "alert": {"id": 6, "kind": "loop", "title": "Loop stopped", "ts": 1792381139.0}}


class TrayLightTest(unittest.TestCase):
    def reader(self, answers, posts=None):
        def fetch(url, post=None):
            if posts is not None and post is not None:
                posts.append((url, post))
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        return tray.LightReader("http://127.0.0.1:8780/", fetch=fetch)

    def test_reader_levels_and_errors(self):
        r = self.reader([dict(LIT), OSError("down"), {"level": "purple"}, {"level": "caution", "url": "/"}])
        self.assertFalse(r.lit)
        self.assertTrue(r.poll())
        self.assertTrue(r.lit)
        self.assertEqual(r.alert_url(), "http://127.0.0.1:8780/#alert/6")
        self.assertTrue(r.poll())                     # dashboard down: unlit, not a stale red
        self.assertFalse(r.lit)
        self.assertIn("OSError", r.error)
        self.assertFalse(r.poll())                    # an unknown level: unlit
        self.assertTrue(r.poll())
        self.assertEqual(r.alert_url(), "http://127.0.0.1:8780/")

    def test_click_goes_only_to_this_dashboard(self):
        for url in ("//evil.example/#alert/1", "http://evil.example/", "javascript:alert(1)"):
            r = self.reader([dict(LIT, url=url)])
            r.poll()
            self.assertEqual(r.alert_url(), "http://127.0.0.1:8780/", url)

    def test_ack_up_to_what_was_shown(self):
        posts = []
        r = self.reader([dict(LIT), {"level": "ok", "count": 0, "last": 0, "alert": None, "url": "/"}], posts)
        r.poll()
        r.ack()
        self.assertEqual(posts, [("http://127.0.0.1:8780/local/light/ack", {"upto": 7, "fleet": True})])
        self.assertFalse(r.lit)

    def test_menu_click_and_tooltip(self):
        opened = []
        r = self.reader([dict(LIT), {"level": "ok", "count": 0, "last": 0, "alert": None, "url": "/"}])
        s = tray.TrayState("http://127.0.0.1:8790", "http://127.0.0.1:8780", opener=opened.append,
                           prober=lambda u: True, light=r)
        s.refresh()
        self.assertEqual(s.menu()[0][1], "open")      # unlit: as before
        r.poll()
        m = s.menu()
        self.assertEqual([a for _, a in m[:3]], ["ack", "alert", None])
        self.assertEqual(m[0][0], "Acknowledge 2 alerts")
        self.assertIn(next(row for row in tray.MENU if row[1] == "report"), m)
        s.click()
        self.assertEqual(opened, ["http://127.0.0.1:8780/#alert/6"])
        tip = tray.tooltip(True, r.light)
        self.assertRegex(tip, r"^Gorilla Warden\. Stopped: Loop stopped at \d\d:\d\d \(\+1 more\)\. Click for details$")
        self.assertLessEqual(len(tray.tooltip(True, dict(LIT, alert=dict(LIT["alert"], title="x" * 300)))), 127)
        # lit only by fleet entries not yet acknowledged (initech, Nov 4): says so, and a click opens the fleet view
        only = {"level": "warning", "count": 2, "last": 0, "alert": None, "url": "/#fleet", "fleet": {"red": 1, "yellow": 1}}
        self.assertEqual(tray.tooltip(True, only), "Gorilla Warden. Stopped: 2 fleet alerts not acknowledged. Click to see them")
        s.act("ack")
        self.assertFalse(s.lit)
        s.click()
        self.assertEqual(opened[-1], "http://127.0.0.1:8780")
        s.running = False                             # not running: not lit, whatever was read last
        r.light = dict(LIT)
        self.assertFalse(s.lit)
        self.assertIn("isn't running", tray.tooltip(False, r.light))

    def test_icons_for_each_state(self):
        """The tray icon by state (the initech's review 8, note 8): the colours of style A, from packaging/make_app_icon.py."""
        from gw.tray_linux import ico_pixmaps

        def main_colour(name):
            px = next(p for w, h, p in ico_pixmaps(tray.tray_icon_path(name)) if w == 32)
            seen = {}
            for i in range(0, len(px), 4):
                a, r, g, b = px[i:i + 4]
                if a > 200 and max(r, g, b) - min(r, g, b) > 60:      # coloured, not the dark features
                    k = "red" if r > 180 and g < 120 else "green" if g > 150 and r < 120 else \
                        "yellow" if r > 200 and g > 160 and b < 100 else "other"
                    seen[k] = seen.get(k, 0) + 1
            return max(seen, key=seen.get) if seen else "grey"
        self.assertEqual({n: main_colour(n) for n in tray.TRAY_ICONS if n != "warning-dim"},
                         {"armed": "green", "warning": "red", "watch": "yellow", "off": "grey"})
        # the slow blink's other turn (the initech's 0.6.2 install test, note 3): the same red head, see-through
        dim = next(p for w, h, p in ico_pixmaps(tray.tray_icon_path("warning-dim")) if w == 32)
        alphas = [dim[i] for i in range(0, len(dim), 4)]
        self.assertTrue(40 < max(alphas) < 110, max(alphas))       # about 30% of solid
        reds = [dim[i + 1] > 180 and dim[i + 2] < 120 for i in range(0, len(dim), 4) if dim[i] > 40]
        self.assertGreater(sum(reds), len(reds) // 2)


class TrayLightAgainstTheDashboardTest(DashboardCase):
    """The tray's own requests (no HTTP library) against the real dashboard: the GET, and the POST with X-GW-Tray."""

    async def test_reader_and_ack(self):
        import asyncio
        r = tray.LightReader(f"http://127.0.0.1:{self.c.port}")
        await asyncio.to_thread(r.poll)
        self.assertFalse(r.lit)
        self.hub.publish(done(outcome="loop"))
        await asyncio.to_thread(r.poll)
        self.assertEqual((r.light["level"], r.alert_url()), ("warning", f"http://127.0.0.1:{self.c.port}/#alert/1"))
        self.hub.publish(done(agent="t/b", outcome="warn"))      # after the poll: not acknowledged by this ack
        await asyncio.to_thread(r.ack)
        self.assertIsNone(r.error)
        self.assertEqual(r.light["level"], "caution")
        self.ui.alerts.flush()
        self.assertEqual(self.reg.get_setting("alerts_ack"), "1")


if __name__ == "__main__":
    unittest.main()
