"""Alerts (plan D6): made from live events and the dashboard's health checks, shown on the dashboard, as desktop
notifications, and by the Windows tray through /local/notices."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from gw import alerts, config
from gw.events import EventHub
from gw.registry import Registry
from gw.tray import NoticeReader
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.waits import until

H = {"X-GW-UI": "1"}


class FakeReg:
    def __init__(self):
        self.s = {}

    def get_setting(self, k):
        return self.s.get(k)

    def set_setting(self, k, v):
        self.s[k] = v


def done(agent="t/a", outcome="loop", reason=""):
    return {"type": "done", "id": 1, "agent": agent, "outcome": outcome, "reason": reason, "status": 200,
            "tokens": 5, "cost": 0.5}


class BookTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.sent = []
        self.reg = FakeReg()
        self.book = alerts.AlertBook(self.reg, clock=lambda: self.now)

    def test_event_outcomes(self):
        self.assertEqual(self.book.on_event(done(outcome="loop"))["kind"], "loop")
        self.assertEqual(self.book.on_event(done(outcome="blocked", reason="over 3M tokens/hour"))["text"],
                         '"a" (owner "t"): over 3M tokens/hour')
        self.assertIn("still go through", self.book.on_event(done(outcome="warn"))["text"])
        self.assertIsNone(self.book.on_event(done(outcome="ok")))
        self.assertIsNone(self.book.on_event(done(outcome="error")))
        self.assertIsNone(self.book.on_event({"type": "start", "agent": "t/a"}))

    def test_quiet_period_per_kind_and_agent(self):
        self.assertIsNotNone(self.book.on_event(done(outcome="warn")))
        self.assertIsNone(self.book.on_event(done(outcome="warn")))            # every request past the limit: once
        self.assertIsNotNone(self.book.on_event(done(agent="t/b", outcome="warn")))
        self.assertIsNotNone(self.book.on_event(done(outcome="loop")))
        self.now += alerts.QUIET_S["limit"] - 1
        self.assertIsNone(self.book.on_event(done(outcome="warn")))
        self.now += 2
        self.assertIsNotNone(self.book.on_event(done(outcome="warn")))

    def test_clock_set_back_does_not_silence_alerts(self):
        """Probe round 10: an alert sent while the wall clock was ahead (NTP then sets it back a few hours) made
        every later alert of that kind and agent fall "inside" the quiet period until the clock caught up."""
        self.now += 6 * 3600
        self.assertIsNotNone(self.book.on_event(done(outcome="loop")))
        self.now -= 6 * 3600
        self.assertIsNotNone(self.book.on_event(done(outcome="loop")))
        self.assertIsNone(self.book.on_event(done(outcome="loop")))          # the quiet period still holds after

    def test_kinds_off_and_back_on(self):
        alerts.save_settings(self.reg, True, ["loop"])
        self.book.changed()
        self.assertIsNone(self.book.on_event(done(outcome="blocked")))
        alerts.save_settings(self.reg, True, list(alerts.KINDS))
        self.book.changed()
        self.assertIsNotNone(self.book.on_event(done(outcome="blocked")))   # a refused kind didn't start a quiet period

    def test_settings_validated(self):
        for desktop, kinds in ((1, []), (True, "loop"), (True, ["loop", "spam"]), (None, None)):
            with self.assertRaises(ValueError):
                alerts.save_settings(self.reg, desktop, kinds)
        self.reg.s["alerts_kinds_off"] = "{not json"
        self.assertEqual(alerts.settings(self.reg)["kinds"], list(alerts.KINDS))

    def test_desktop_sender_only_when_on(self):
        got = []
        self.book.sender = lambda t, x, *rest: got.append((t, x))
        self.book.on_event(done(outcome="loop"))
        alerts.save_settings(self.reg, False, list(alerts.KINDS))
        self.book.changed()
        self.book.on_event(done(agent="t/b", outcome="loop"))
        for _ in range(1000):
            if got:
                break
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(len(got), 1)
        # the pop-up says when it happened (a banner can wait on an idle screen: Oct 18); the dashboard keeps the plain title
        at = time.strftime("%H:%M", time.localtime(self.now))
        self.assertEqual(got[0][0], f"Loop stopped at {at}")
        self.assertEqual(len(self.book.items), 2)          # still listed on the dashboard
        self.assertEqual(self.book.items[0]["title"], "Loop stopped")

    def test_desktop_notices_capped_per_hour(self):
        """Probe round 13: agents named per run (X-GW-Agent) past a shared block-mode limit each made a new alert,
        so 2000 of them popped 2000 desktop notifications (one thread each); the quiet times also never emptied."""
        got = []
        self.book.sender = lambda t, x, *rest: got.append(t)
        for i in range(2000):
            self.book.on_event(done(agent=f"t/run-{i}", outcome="blocked"))
        self.assertTrue(until(lambda: len(got) >= alerts.DESKTOP_PER_HOUR))
        self.assertEqual(len(got), alerts.DESKTOP_PER_HOUR)
        self.assertEqual(len(self.book.items), alerts.KEEP)            # all still made, the dashboard keeps the last
        self.now += 3601
        self.book.on_event(done(agent="t/later", outcome="blocked"))
        self.assertTrue(until(lambda: len(got) >= alerts.DESKTOP_PER_HOUR + 1))
        self.assertEqual(len(got), alerts.DESKTOP_PER_HOUR + 1)
        self.assertEqual(len(self.book._last), 1)                      # the expired quiet times were dropped

    def test_problem_once_per_spell(self):
        self.assertIsNotNone(self.book.problem("storage", True, "disk full"))
        self.assertIsNone(self.book.problem("storage", True, "disk full"))
        self.book.problem("storage", False, "")
        self.now += alerts.QUIET_S["warden"] + 1
        self.assertIsNotNone(self.book.problem("storage", True, "disk full"))
        self.assertIsNotNone(self.book.problem("admission", True, "down"))   # another problem: its own alert

    def test_problem_suppressed_at_start_alerts_later(self):
        # review: a spell that began inside the quiet period (or with the kind off) was marked open and never alerted
        self.assertIsNotNone(self.book.problem("storage", True, "x"))
        self.book.problem("storage", False, "")
        self.now += 60
        self.assertIsNone(self.book.problem("storage", True, "x"))         # quiet period
        self.now += alerts.QUIET_S["warden"]
        self.assertIsNotNone(self.book.problem("storage", True, "x"))      # still going on: now it alerts
        alerts.save_settings(self.reg, True, ["loop"])
        self.book.changed()
        self.assertIsNone(self.book.problem("admission", True, "x"))
        alerts.save_settings(self.reg, True, list(alerts.KINDS))
        self.book.changed()
        self.assertIsNotNone(self.book.problem("admission", True, "x"))    # turned on during the spell

    def test_kind_off_reads_settings_rarely(self):
        # review: a kind turned off read the registry twice on every matching request event
        alerts.save_settings(self.reg, True, [])
        self.book.changed()
        calls = []
        get = self.reg.get_setting
        self.reg.get_setting = lambda k: (calls.append(k), get(k))[1]
        for i in range(100):
            self.book.on_event(done(outcome="blocked"))
        self.assertLessEqual(len(calls), 3)        # one reading of the three settings (blink: review 8, note 8)

    def test_update_offer_once_per_version_across_restarts(self):
        offer = {"version": "0.6.0", "urgency": "urgent", "notes": "Fixes a crash."}
        a = self.book.update_offer(offer)
        self.assertEqual((a["kind"], a["title"]), ("update", "New Gorilla Warden version"))
        self.assertIn("0.6.0 is available (urgent fix)", a["text"])
        self.assertIsNone(self.book.update_offer(offer))
        again = alerts.AlertBook(self.reg, clock=lambda: self.now)          # dashboard restarted
        self.assertIsNone(again.update_offer(offer))
        self.assertIsNotNone(again.update_offer({"version": "0.6.1"}))
        self.assertIsNotNone(again.update_offer({"version": "0.6.1", "urgency": "urgent"}))   # re-issued as urgent
        self.assertIsNone(again.update_offer(None))

    def test_a_new_kind_starts_on_for_saved_settings(self):
        alerts.save_settings(self.reg, True, ["loop", "blocked", "limit", "warden", "update"])
        with mock.patch.object(alerts, "DEFAULT_KINDS", alerts.KINDS + ("future",)), \
                mock.patch.object(alerts, "KINDS", alerts.KINDS + ("future",)):
            self.assertIn("future", alerts.settings(self.reg)["kinds"])

    def test_text_clipped_no_newlines(self):
        a = self.book.on_event(done(outcome="blocked", reason="x\n" * 500))
        self.assertLessEqual(len(a["text"]), alerts.MAX_REASON)
        self.assertNotIn("\n", a["text"])

    def test_full_text_kept_for_email(self):
        # Initech, Oct 21: a loop email ended "...while the agent repeated ca…"; pop-ups stay short, emails don't
        reason = "the same tool result 21 times while the agent repeated calls " + "word " * 60 + "END"
        a = self.book.on_event(done(outcome="loop", reason=reason))
        self.assertLessEqual(len(a["text"]), alerts.MAX_REASON)
        self.assertTrue(a["full"].endswith("END"))
        self.assertIn("Gorilla Warden stopped it.", a["full"])
        self.assertLessEqual(len(self.book.on_event(done(outcome="blocked", agent="t/z", reason="y " * 5000))["full"]),
                             alerts.MAX_FULL)

    def test_notices_since_and_restart(self):
        for i in range(8):
            self.book.on_event(done(agent=f"t/{i}", outcome="loop"))
        d = alerts.notices_since(self.book, 0, self.book.boot)
        self.assertEqual((d["last"], len(d["notices"]), d["more"]), (8, 5, 3))
        self.assertEqual(set(d["notices"][0]), {"id", "ts", "kind", "title", "text"})   # nothing else leaves
        self.assertEqual(d["notices"][0]["title"],         # the tray's pop-up also says when
                         f"Loop stopped at {time.strftime('%H:%M', time.localtime(d['notices'][0]['ts']))}")
        self.assertEqual(alerts.notices_since(self.book, 8, self.book.boot)["notices"], [])
        self.assertEqual(len(alerts.notices_since(self.book, 8, "old-boot")["notices"]), 5)
        self.assertEqual(alerts.notices_since(self.book, "junk", None)["last"], 8)
        alerts.save_settings(self.reg, False, list(alerts.KINDS))
        self.book.changed()
        d = alerts.notices_since(self.book, 0, self.book.boot)
        self.assertEqual((d["notices"], d["desktop"]), ([], False))

    def test_hub_listener_never_breaks_publish(self):
        hub = EventHub()
        seen = []
        hub.listeners += [lambda e: 1 / 0, seen.append]
        hub.publish(done())
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(hub.recent), 1)


class SenderTest(unittest.TestCase):
    def setUp(self):
        # a harness module imported earlier in the run sets the quiet switch (tests/test_quiet_harness.py): these
        # tests are about a real install, so start each one without it
        quiet = mock.patch.dict(os.environ)
        quiet.start()
        self.addCleanup(quiet.stop)
        os.environ.pop("GW_NO_DESKTOP_ALERTS", None)

    def test_none_in_container_or_windows(self):
        with mock.patch.dict(os.environ, {"GW_CONTAINER": "1"}):
            self.assertIsNone(alerts.desktop_sender())
        with mock.patch.object(alerts.sys, "platform", "win32"):
            self.assertIsNone(alerts.desktop_sender())
        with mock.patch.dict(os.environ, {"GW_NO_DESKTOP_ALERTS": "1"}), \
                mock.patch.object(alerts.sys, "platform", "linux"):
            self.assertIsNone(alerts.desktop_sender())      # test instances (demo dry run) stay off the screen

    def test_linux_needs_notify_send_and_a_bus(self):
        env = {k: v for k, v in os.environ.items() if k not in ("GW_CONTAINER", "DBUS_SESSION_BUS_ADDRESS")}
        env["XDG_RUNTIME_DIR"] = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(alerts.sys, "platform", "linux"), \
                mock.patch.object(alerts.shutil, "which", return_value="/usr/bin/notify-send"):
            self.assertIsNone(alerts.desktop_sender())                     # no session bus: nobody to show it to
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/x"
            send = alerts.desktop_sender()
            with mock.patch.object(alerts.subprocess, "run") as run:
                send("Loop stopped", "-rf $(boom)")
            argv = run.call_args[0][0]
            self.assertEqual(argv[-3:], ["--", "Loop stopped", "-rf $(boom)"])   # arguments, after "--"; no shell
            self.assertNotIn("shell", run.call_args[1])
            with mock.patch.object(alerts.subprocess, "run") as run:    # the body is markup there: shown as typed
                send("Request blocked", 'agent <a href="http://x">ok</a> & co')
            self.assertEqual(run.call_args[0][0][-1], 'agent &lt;a href="http://x"&gt;ok&lt;/a&gt; &amp; co')
            with mock.patch.object(alerts.subprocess, "run") as run:    # a stop: kept on screen until dismissed
                send("Loop stopped", "t/a", True)
            self.assertEqual(run.call_args[0][0][-4:], ["--urgency=critical", "--", "Loop stopped", "t/a"])
            self.assertNotIn("--urgency=critical", argv)                 # the plain one stays plain
        with mock.patch.object(alerts.shutil, "which", return_value=None), \
                mock.patch.object(alerts.sys, "platform", "linux"):
            self.assertIsNone(alerts.desktop_sender())

    def test_macos_passes_text_as_arguments(self):
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(alerts.sys, "platform", "darwin"), \
                mock.patch.object(alerts.shutil, "which", return_value="/usr/bin/osascript"):
            os.environ.pop("GW_CONTAINER", None)
            send = alerts.desktop_sender()
            with mock.patch.object(alerts.subprocess, "run") as run:
                send('a" & do shell script "x', "b")
            argv = run.call_args[0][0]
            self.assertEqual(argv[-2:], ['a" & do shell script "x', "b"])
            self.assertTrue(all('do shell' not in a for a in argv[:-2]))

    def test_sender_never_raises(self):
        with mock.patch.object(alerts.sys, "platform", "linux"), \
                mock.patch.object(alerts.shutil, "which", return_value="/nonexistent/notify-send"), \
                mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}):
            os.environ.pop("GW_CONTAINER", None)
            alerts.desktop_sender()("t", "x")


class EndpointTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.hub = EventHub()
        self.app = make_ui_app(self.cfg, self.reg, self.hub)
        self.ui = self.app["ui"]
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)

    async def test_events_become_notices_for_this_computer(self):
        self.hub.publish(done(outcome="loop"))
        st, d = await self.j("GET", "/local/notices?after=0")     # no sign-in
        self.assertEqual(st, 200)
        self.assertEqual([n["kind"] for n in d["notices"]], ["loop"])
        self.assertNotIn("cost", json.dumps(d))

    async def test_notices_refused_from_other_computers(self):
        req = make_mocked_request("GET", "/local/notices", transport=mock.Mock(
            get_extra_info=lambda k, *a: ("192.168.1.9", 5000) if k == "peername" else None))
        resp = await self.ui.local_notices(req)
        self.assertEqual(resp.status, 403)

    async def test_notices_refused_through_a_local_reverse_proxy(self):
        # review: nginx / tailscale serve / ssh -L on this computer connect from 127.0.0.1 too
        for h in ({"X-Forwarded-For": "203.0.113.9"}, {"Forwarded": "for=203.0.113.9"}, {"X-Real-IP": "1.2.3.4"},
                  {"X-Forwarded-Proto": "https"}):
            self.assertEqual((await self.j("GET", "/local/notices", headers=h))[0], 403, h)
        self.ui.cfg.ui_allowed_hosts = ["warden.lan"]
        self.assertEqual((await self.j("GET", "/local/notices", headers={"Host": "warden.lan"}))[0], 403)
        self.assertEqual((await self.j("GET", "/local/notices", headers={"Host": "localhost:1"}))[0], 200)

    async def test_notices_refused_for_other_host_names(self):
        st, _ = await self.j("GET", "/local/notices", headers={"Host": "evil.example"})
        self.assertEqual(st, 421)                                  # DNS rebinding: the host check comes first

    async def test_settings_need_sign_in_and_round_trip(self):
        self.assertEqual((await self.j("GET", "/api/alerts"))[0], 401)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, d = await self.j("POST", "/api/alerts", {"desktop": False, "kinds": ["loop", "warden"]})
        self.assertEqual((st, d["settings"]), (200, {"desktop": False, "kinds": ["loop", "warden"], "blink": True}))
        self.assertEqual((await self.j("POST", "/api/alerts", {"desktop": True, "kinds": ["nope"]}))[0], 400)
        st, s = await self.j("GET", "/api/state")
        self.assertEqual(s["alerts"]["settings"]["kinds"], ["loop", "warden"])
        self.hub.publish(done(outcome="loop"))
        st, live = await self.j("GET", "/api/live")
        self.assertEqual([a["kind"] for a in live["alerts"]], ["loop"])
        self.assertEqual(live["alerts_boot"], self.ui.alerts.boot)

    async def test_health_alerts(self):
        self.ui.admission.update(configured=True, up=False, since=time.time() - 1)
        self.ui.check_health()
        self.assertEqual(len(self.ui.alerts.items), 0)             # a restart blip: no alert
        self.ui.admission["since"] = time.time() - 30
        self.ui.check_health()
        self.ui.check_health()
        self.hub.storage["w1"] = {"type": "storage", "error": "disk I/O error", "ts": time.time()}
        self.ui.check_health()
        self.assertEqual([a["kind"] for a in self.ui.alerts.items], ["warden", "warden"])
        self.assertIn("disk I/O error", self.ui.alerts.items[-1]["text"])


class NoticeReaderTest(unittest.TestCase):
    def test_first_answer_only_sets_the_start(self):
        answers = [{"boot": "b1", "last": 4, "notices": [{"title": "old", "text": "x"}]},
                   {"boot": "b1", "last": 6, "notices": [{"title": "Loop stopped", "text": "t/a"}], "more": 2},
                   OSError("down"),
                   {"boot": "b2", "last": 1, "notices": [{"title": "Request blocked", "text": "t/b"}]}]
        urls = []

        def fetch(url):
            urls.append(url)
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        r = NoticeReader("http://127.0.0.1:8780/", fetch=fetch)
        self.assertEqual(r.poll(), [])
        self.assertEqual(r.poll(), [("Loop stopped", "t/a"), ("Gorilla Warden", "2 more alerts: see the dashboard.")])
        self.assertIn("after=4", urls[1])
        self.assertEqual(r.poll(), [])                             # dashboard down: nothing, cursor kept
        self.assertEqual(r.poll(), [("Request blocked", "t/b")])
        self.assertIn("after=6&boot=b1", urls[3])
        self.assertTrue(urls[0].startswith("http://127.0.0.1:8780/local/notices?"))

    def test_real_fetch_against_the_dashboard(self):
        import asyncio
        import threading
        from aiohttp import web
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(cfg.db).close()
        app = make_ui_app(cfg, Registry(cfg.db, Vault(os.path.join(d, "k"))), EventHub())
        loop = asyncio.new_event_loop()
        runner = web.AppRunner(app)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", 0)
        loop.run_until_complete(site.start())
        port = runner.addresses[0][1]
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        try:
            r = NoticeReader(f"http://127.0.0.1:{port}")
            self.assertEqual(r.poll(), [])
            self.assertEqual(r.boot, app["ui"].alerts.boot)
            loop.call_soon_threadsafe(app["ui"].alerts.on_event, done(outcome="loop"))
            self.assertTrue(until(lambda: len(app["ui"].alerts.items) >= 1))
            self.assertRegex(" ".join(t for t, _ in r.poll()), r"^Loop stopped at \d\d:\d\d$")     # with its time (Oct 18)
            with self.assertRaises(OSError):
                NoticeReader._fetch(f"http://127.0.0.1:{port}/api/alerts?")    # 401 is not an answer
        finally:
            asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
            loop.call_soon_threadsafe(loop.stop)
            t.join(5)

    def test_pop_ups_capped_per_hour_like_other_systems(self):
        """Linux and macOS show at most DESKTOP_PER_HOUR pop-ups an hour (AlertBook.add); on Windows the tray shows
        them, and showed every alert: agents with a new name per run past a shared limit made 6 toasts every 5 s."""
        from gw import alerts as alerts_mod
        now, last = [0.0], [0]

        def fetch(url):
            last[0] += 5
            return {"boot": "b", "last": last[0], "more": 3,
                    "notices": [{"title": "Limit passed", "text": f"a{i}"} for i in range(5)]}
        r = NoticeReader("http://127.0.0.1:8780", fetch=fetch, clock=lambda: now[0])
        r.poll()
        shown = []
        for _ in range(20):
            now[0] += 5
            shown += r.poll()
        self.assertEqual(len(shown), alerts_mod.DESKTOP_PER_HOUR)
        self.assertIn("more alerts", shown[-1][1])           # the last one says there are more
        now[0] += 3600
        self.assertEqual(len(r.poll()), 6)                    # an hour later: shown again

    def test_bad_answer_is_ignored(self):
        r = NoticeReader("http://127.0.0.1:8780", fetch=lambda u: {"last": "x"})
        self.assertEqual(r.poll(), [])
        self.assertIsNone(r.after)


if __name__ == "__main__":
    unittest.main()
