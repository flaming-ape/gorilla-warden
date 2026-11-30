# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The channels between Gorilla Warden's own processes (review 2026-10-06): proxy -> admission process, proxy ->
dashboard event relay, and what the relay's plan-usage numbers can do to the dashboard."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.admission import Admission, AdmissionClient, channel_key, make_admission_app, sign_call
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests.waits import async_until

SECRET = "per-start-secret"


class AdmissionPortSquatterTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_program_on_the_admission_port_is_not_trusted(self):
        """Another local user's program that takes the admission port (while the process restarts, or before it
        starts) used to receive the supervisor's secret in every call and have its "ok" believed: a budget with
        nothing left let requests through. Now its answers count as "unreachable" (the proxy's own admission
        decides) and the secret never goes on the wire."""
        seen = []

        async def anything(r):
            seen.append(dict(r.headers))
            return web.json_response({"ok": True, "reservation": 7, "ticket": 1, "waited": 0.0, "scopes": []})
        app = web.Application()
        app.router.add_route("*", "/{p:.*}", anything)
        imp = TestServer(app)
        await imp.start_server()
        self.addAsyncCleanup(imp.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{imp.port}", SECRET, s)
            r = await c.reserve({"agent:initech:a:day": {"usd": 0.0, "tokens": None}}, 0.5, 100)   # nothing left
            self.assertFalse(r["ok"])
            self.assertTrue(c.down)                       # the proxy's own admission took over
            self.assertFalse(await c.ping())
        self.assertTrue(seen)
        self.assertFalse(any(SECRET in v for h in seen for v in h.values()))

    async def test_captured_calls_cant_be_reused(self):
        """What such a program captures must not open the real process: not the raw secret, not a replay, not the
        same signature with another body, not an old call, not the dashboard relay's header."""
        adm = Admission()
        adm.note_limits("acct", {"gw-req-limit": "1000"})
        srv = TestServer(make_admission_app(adm, SECRET))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        base = f"http://127.0.0.1:{srv.port}"
        key = channel_key(SECRET, "admission")
        good = json.dumps({"account": "acct", "headers": {"gw-req-limit": "1000", "gw-req-left": "900"}}).encode()
        evil = json.dumps({"account": "acct", "headers": {"gw-req-limit": "1000", "gw-req-left": "0"}}).encode()
        auth = sign_call(key, "POST", "/limits", good)[0]
        ct = {"Content-Type": "application/json"}
        from gw.events import relay_token
        with mock.patch("gw.admission.time.time", return_value=time.time() - 120):
            old = sign_call(key, "POST", "/limits", evil)[0]
        async with aiohttp.ClientSession() as s:
            for hdr, body in ((SECRET, evil), (relay_token(SECRET), evil), (auth, evil), (old, evil),
                              ("1:2:3", evil), ("é:ÿ:x", evil), ("", evil)):
                async with s.post(base + "/limits", data=body, headers={"X-GW-Admission": hdr, **ct}) as r:
                    self.assertEqual(r.status, 403, hdr)
            self.assertGreater(adm.accounts["acct"].req, 900)
            async with s.post(base + "/limits", data=good, headers={"X-GW-Admission": auth, **ct}) as r:
                self.assertEqual(r.status, 200)       # the genuine call, once
            async with s.post(base + "/limits", data=good, headers={"X-GW-Admission": auth, **ct}) as r:
                self.assertEqual(r.status, 403)       # replayed
            async with s.get(base + "/stats", headers={"X-GW-Admission": SECRET}) as r:
                self.assertEqual(r.status, 403)
            c = AdmissionClient(base, SECRET, s)      # the real proxies still get through
            self.assertTrue(await c.ping())
            self.assertGreater((await c.admit("acct", "A", 10))["ticket"], 0)
            self.assertFalse(c.down)


def _nonces(app):
    """The admission app's set of seen nonces (inside its check function)."""
    for route in app.router.routes():
        for cell in route.handler.__closure__ or ():
            f = cell.cell_contents
            if getattr(f, "__name__", "") == "check":
                return next(c.cell_contents for c in f.__closure__ if isinstance(c.cell_contents, dict))
    raise AssertionError("no nonce set")


class _Clock:
    """The time module as gw.admission sees it, with its wall clock fixed and its monotonic clock given."""
    def __init__(self, wall: float, mono):
        self._wall, self._mono = wall, mono

    def time(self):
        return self._wall

    def monotonic(self):
        return self._mono()

    def __getattr__(self, name):
        return getattr(time, name)


class AdmissionChannelReview2Test(unittest.IsolatedAsyncioTestCase):
    """Second review of the signed admission channel (2026-10-06)."""

    async def _server(self):
        adm = Admission()
        adm.note_limits("acct", {"gw-req-limit": "1000"})
        app = make_admission_app(adm, SECRET)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        return adm, app, f"http://127.0.0.1:{srv.port}"

    async def test_nonce_set_stays_bounded_after_the_clock_steps_back(self):
        """The seen-nonce set was pruned by wall-clock time: after the clock stepped back (NTP, by hand) nothing was
        pruned until it caught up again, so the set kept every call (an hour back at ~1,000 calls/s: millions)."""
        _, app, base = await self._server()
        real_mono, t0 = time.monotonic(), time.time()
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(base, SECRET, s)
            # gw.admission's own clock only: patching time.monotonic itself froze the event loop's clock too (its
            # timers stop; asyncio's debug timing saw a 200 s step, Windows gate log Oct 14 12:13)
            with mock.patch("gw.admission.time", _Clock(t0, time.monotonic)):
                for _ in range(20):
                    self.assertTrue(await c.ping())
            with mock.patch("gw.admission.time", _Clock(t0 - 3600, lambda: real_mono + 200)):
                for _ in range(20):
                    self.assertTrue(await c.ping())       # calls still work across the step
        self.assertLessEqual(len(_nonces(app)), 20)

    async def test_junk_timestamp_is_refused_not_an_error(self):
        """A timestamp too big for a float (OverflowError, not ValueError) gave a 500 instead of a 403."""
        _, _, base = await self._server()
        async with aiohttp.ClientSession() as s:
            async with s.get(base + "/ping", headers={"X-GW-Admission": "9" * 400 + ":n:m"}) as r:
                self.assertEqual(r.status, 403)

    async def test_the_same_call_sent_twice_at_once_is_accepted_once(self):
        """The nonce was looked up before the body was read and recorded after: two copies of one signed call arriving
        together both passed."""
        adm, _, base = await self._server()
        body = json.dumps({"account": "acct", "headers": {"gw-req-limit": "1000"}, "pad": "x" * 900_000}).encode()
        auth = sign_call(channel_key(SECRET, "admission"), "POST", "/limits", body)[0]
        import asyncio

        async def send(s):
            async with s.post(base + "/limits", data=body,
                              headers={"X-GW-Admission": auth, "Content-Type": "application/json"}) as r:
                return r.status
        async with aiohttp.ClientSession() as s1, aiohttp.ClientSession() as s2:
            got = await asyncio.gather(send(s1), send(s2))
        self.assertEqual(sorted(got), [200, 403])

    async def test_unproven_error_answers_count_as_unreachable(self):
        """A program on the admission port that answers 403 (or 500) to everything had each call quietly use the
        fallback while the proxy stayed "up": no warning, no recovery check, and settles/releases of the real
        process's tickets were dropped instead of kept for it."""
        async def refuse(r):
            return web.json_response({"error": "forbidden"}, status=403)
        app = web.Application()
        app.router.add_route("*", "/{p:.*}", refuse)
        imp = TestServer(app)
        await imp.start_server()
        self.addAsyncCleanup(imp.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{imp.port}", SECRET, s)
            await c.release(5, {"agent:initech:a:day": {"usd": 0.0, "tokens": None}}, 0.1, 10)
            self.assertTrue(c.down)
            self.assertEqual(len(c._unsent), 1)       # sent to the real process when it answers again

    async def test_genuine_error_answer_is_not_taken_for_an_impostor(self):
        """The real process failing on one call (a bad body) is still the real process: the proxy goes back to it.
        (Since the audit's F-008, Nov 2: its error answer counts as an outage, warning and recovery check included;
        it used to leave the proxy "up" and use the fallback for that call without a word.)"""
        _, _, base = await self._server()
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(base, SECRET, s)
            self.addCleanup(c.close)
            self.assertIsNone(await c._post("/settle", {"ticket": "not a number"}))
            self.assertTrue(c.down)
            self.assertTrue(await async_until(lambda: not c.down, timeout=5))   # the real process: back on it
            self.assertGreater((await c.admit("acct", "A", 10))["ticket"], 0)


class RelaySecretTest(unittest.IsolatedAsyncioTestCase):
    async def test_relay_doesnt_send_or_accept_the_raw_secret(self):
        """The relay header was the supervisor's secret itself, the same one that opened the admission process: a
        program on the dashboard port (while the dashboard restarts) got both channels."""
        from gw.events import EventHub, EventRelay, relay_token
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        hub = EventHub()
        with mock.patch.dict(os.environ, {"GW_RELAY_SECRET": SECRET}):
            c = TestClient(TestServer(make_ui_app(cfg, reg, hub)))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        ev = json.dumps([{"type": "limits", "connection": "sub", "ts": 1.0,
                          "anthropic-ratelimit-unified-5h-utilization": "0.5"}]).encode()
        r = await c.post("/internal/events", data=ev, headers={"X-GW-Relay": SECRET})
        self.assertEqual(r.status, 403)
        self.assertEqual(hub.conn_limits, {})
        self.assertNotEqual(EventRelay("http://x", SECRET).secret, SECRET)
        r = await c.post("/internal/events", data=ev, headers={"X-GW-Relay": relay_token(SECRET)})
        self.assertEqual(r.status, 200)
        self.assertIn("sub", hub.conn_limits)


class PlanNumbersTest(unittest.TestCase):
    def test_non_finite_plan_usage_doesnt_break_the_dashboard_json(self):
        """A plan-usage header of "nan" or "inf" (parsed by float()) went into the dashboard's flow data as NaN /
        Infinity, which a browser's JSON.parse refuses: the whole data-flow window stopped updating."""
        for u, reset in (("nan", "1700000000"), ("inf", "1700000000"), ("0.4", "inf"), ("0.4", "nan")):
            w = providers.plan_windows_any({"anthropic-ratelimit-unified-5h-utilization": u,
                                            "anthropic-ratelimit-unified-5h-reset": reset})
            json.dumps(w, allow_nan=False)               # raises on NaN / Infinity
        w = providers.plan_windows_any({"anthropic-ratelimit-unified-5h-utilization": "0.4",
                                        "anthropic-ratelimit-unified-5h-reset": "inf"})
        self.assertEqual(w, [{"label": "5-hour window", "used": 0.4, "reset": None}])


if __name__ == "__main__":
    unittest.main()
