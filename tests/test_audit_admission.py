# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit findings in shared admission (audit F-005, F-007, F-008, Nov 2): partial outages, small limits in a
fallback, and proven error answers from the shared process."""
import asyncio
import contextlib
import inspect
import io
import sys
import time
import unittest
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from gw import admission as A
from gw.admission import Admission, AdmissionClient, make_admission_app
from tests.waits import async_until


class FallbackSmallLimitsTest(unittest.IsolatedAsyncioTestCase):
    """F-007: a fallback's share of a small provider limit was rounded down to 0, which reads as "no limits": the
    fallback let every request through (probe: limit 1 a minute, share 0.5 -> rpm 0, gated False, 20 of 20 admitted)."""

    async def check(self, headers, share, rpm, itpm):
        adm = Admission(0.2, share=share)
        adm.observe("acct", {**headers, A.RESPONSE_MARKER: "1"})
        acc = adm.accounts["acct"]
        self.assertEqual((acc.rpm, acc.itpm), (rpm, itpm))
        self.assertTrue(acc.gated())
        self.assertFalse(acc.no_limits)
        ok = 0
        for _ in range(5):
            r = await adm.admit("acct", "initech/t", 100, max_wait=0.05)
            ok += bool(r.get("ok"))
            if r.get("ticket"):
                adm.settle(r["ticket"], 100, None)
        self.assertLessEqual(ok, 1)          # gated: at most the one request the bucket has room for

    async def test_requests_only(self):
        await self.check({"gw-req-limit": "1", "gw-req-left": "1"}, 0.5, 1, 0)
        await self.check({"gw-req-limit": "2", "gw-req-left": "2"}, 1 / 3, 1, 0)

    async def test_tokens_only(self):
        await self.check({"gw-tok-limit": "1", "gw-tok-left": "1"}, 0.5, 0, 1)

    async def test_both(self):
        await self.check({"gw-req-limit": "1", "gw-req-left": "1", "gw-tok-limit": "1", "gw-tok-left": "1"},
                         0.25, 1, 1)
        await self.check({"gw-req-limit": "2", "gw-req-left": "2", "gw-tok-limit": "30000", "gw-tok-left": "30000"},
                         1 / 3, 1, 10000)

    async def test_no_limit_reported_stays_ungated(self):
        adm = Admission(0.2, share=0.5)
        adm.observe("acct", {A.RESPONSE_MARKER: "1"})
        self.assertEqual((adm.accounts["acct"].rpm, adm.accounts["acct"].itpm), (0, 0))
        self.assertTrue(adm.accounts["acct"].no_limits)


DAY = {"tenant:initech:*:day": {"usd": 0.30, "tokens": None}}


class ProvenErrorAnswerTest(unittest.IsolatedAsyncioTestCase):
    """F-008: a proven error answer (500) from the shared process read as "no answer": that request used the fallback
    with the proxy still "up", nothing was logged, no recovery check ran, and the releases kept meanwhile waited for
    some later outage (probe: 3 calls, down False, no recovery check, 3 kept calls never sent, no warning)."""

    async def asyncSetUp(self):
        self.adm = Admission()
        self.srv = TestServer(make_admission_app(self.adm, "x"))
        await self.srv.start_server()
        self.addAsyncCleanup(self.srv.close)
        self.s = aiohttp.ClientSession()
        self.addAsyncCleanup(self.s.close)
        self.c = AdmissionClient(f"http://127.0.0.1:{self.srv.port}", "x", self.s, 1.0, share=0.5)
        self.addCleanup(self.c.close)

    def broken(self, *names):
        """Make these Admission methods fail in the shared process (its answer: a proven 500); returns the undo."""
        saved = {n: getattr(self.adm, n) for n in names}

        def boom(*a, **k):
            raise RuntimeError("test")

        async def aboom(*a, **k):
            raise RuntimeError("test")
        for n in names:
            setattr(self.adm, n, aboom if inspect.iscoroutinefunction(saved[n]) else boom)
        return lambda: [setattr(self.adm, n, f) for n, f in saved.items()]

    async def test_error_answer_marks_down_warns_and_recovers(self):
        fix = self.broken("reserve", "admit")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            t = await self.c.admit("acct", "initech/t", 100)
            self.assertTrue(t["ok"] and t["ticket"] < 0)        # the fallback took it, as before
            self.assertTrue(self.c.down)                         # was: still "up"
            self.assertIsNotNone(self.c._probe)                  # was: no recovery check
            self.assertIn("admission process unreachable", out.getvalue())   # was: nothing logged
            r = await self.c.reserve(DAY, 0.10, 100)
            self.assertTrue(r["ok"] and r["reservation"] < 0)
            fix()
            self.assertTrue(await async_until(lambda: not self.c.down, timeout=5))
        self.assertEqual(len(self.c._unsent), 0)                 # kept calls sent once it answers again
        self.assertIn("reachable again", out.getvalue())

    async def test_release_answered_with_an_error_is_sent_again(self):
        r = await self.c.reserve(DAY, 0.10, 100)
        self.assertGreater(r["reservation"], 0)
        self.assertEqual(len(self.adm.inflight["tenant:initech:*:day"]), 1)
        fix = self.broken("release")
        with contextlib.redirect_stdout(io.StringIO()):
            await self.c.release(r["reservation"], r["scopes"], 0.05, 100)
            self.assertTrue(self.c.down)
            self.assertEqual([p for p, _ in self.c._unsent], ["/release"])   # was: dropped, held for 15 minutes
            fix()
            self.assertTrue(await async_until(lambda: not self.c.down, timeout=5))
        self.assertNotIn("tenant:initech:*:day", self.adm.inflight)            # the release arrived

    async def test_a_queued_call_that_always_fails_is_dropped_not_kept_forever(self):
        r = await self.c.reserve(DAY, 0.10, 100)
        self.broken("release")                                    # never fixed
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await self.c.release(r["reservation"], r["scopes"], 0.05, 100)
            self.assertTrue(self.c.down)
            self.assertTrue(await async_until(lambda: not self.c.down, timeout=5))   # not stuck on the fallback
        self.assertEqual(len(self.c._unsent), 0)
        self.assertIn("answered a queued /release with error 500: dropped it", out.getvalue())

    async def test_a_proven_refusal_is_still_just_no_answer(self):
        """A 4xx with the proof is a refusal of that one call, not an outage: the proxy stays up."""
        async def refuse(request):
            _, nonce, _ = request.headers[A.AUTH_HEADER].split(":")
            proof = A.reply_proof(A.channel_key("x", "admission"), nonce, "i1")
            return web.json_response({"error": "no"}, status=409,
                                     headers={A.PROOF_HEADER: proof, A.INSTANCE_HEADER: "i1"})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", refuse)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", self.s, 1.0, share=0.5)
        self.addCleanup(c.close)
        r = await c.reserve(DAY, 0.10, 100)
        self.assertTrue(r["ok"] and r["reservation"] < 0)
        self.assertFalse(c.down)


DOLLAR = {"tenant:initech:*:day": {"usd": 1.00, "tokens": None}}


def fill(reserve, scopes=DOLLAR, usd=0.10):
    """How many $0.10 holds go through before a refusal."""
    n = 0
    while reserve(scopes, usd, 100).get("ok"):
        n += 1
    return n


class PartialOutageTest(unittest.IsolatedAsyncioTestCase):
    """F-005: one proxy on its fallback while another still uses the shared process: together they held
    (1 + share) x what's left (probe: $1.50 held on $1.00 left with 2 proxies, $1.30 with 3)."""

    def test_shared_process_counts_a_silent_proxys_share_as_held(self):
        # a request's own estimate counts in the shared process too (audit F-001): $0.10 holds fill 2/3 of $1 six
        # times, not seven
        for proxies, fallback_n, shared_n in ((2, 5, 5), (3, 3, 6)):
            share = 1 / proxies
            shared = Admission()
            for i in range(1, proxies):                 # every proxy but the first is heard from
                shared.heard(f"p{i}", share)
            na = fill(Admission(share=share).reserve)    # the first: on its fallback
            nb = fill(shared.reserve)
            self.assertEqual((na, nb), (fallback_n, shared_n))
            self.assertLessEqual(0.10 * (na + nb), 1.00 + 1e-9)  # was 1.50 and 1.30

    def test_all_heard_nothing_changes_and_silence_counts_after_SILENT_S(self):
        shared = Admission()
        shared.heard("a", 0.5)
        shared.heard("b", 0.5)
        self.assertEqual(fill(shared.reserve), 10)       # nobody on a fallback: the whole remaining, as before
        shared = Admission()
        shared.heard("a", 0.5)
        shared.heard("b", 0.5)
        later = time.monotonic() + A.SILENT_S + 0.5
        with mock.patch("gw.admission.time.monotonic", lambda: later):
            shared.heard("b", 0.5)                       # a: silent for longer than SILENT_S
            self.assertEqual(fill(shared.reserve), 5)
        self.assertEqual(Admission().reserve(DOLLAR, 1.0, 1)["ok"], True)   # no proxy ever said: the whole $1

    def test_a_replaced_proxy_stops_counting(self):
        shared = Admission()
        shared.heard("old", 0.5)
        later = time.monotonic() + A.SILENT_S + 0.5
        with mock.patch("gw.admission.time.monotonic", lambda: later):
            shared.heard("b", 0.5)
            shared.heard("new", 0.5)                     # the restarted worker (a new id)
            self.assertEqual(fill(shared.reserve), 10)

    async def test_two_proxies_end_to_end(self):
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        url = f"http://127.0.0.1:{srv.port}"
        async with aiohttp.ClientSession() as sa, aiohttp.ClientSession() as sb:
            a, b = AdmissionClient(url, "x", sa, share=0.5), AdmissionClient(url, "x", sb, share=0.5)
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            a.start()
            b.start()
            self.assertTrue(await async_until(lambda: {a.owner, b.owner} <= set(adm.proxies), timeout=3))
            self.assertEqual(adm._absent(), 0.0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                a.url = "http://127.0.0.1:9"                 # a can't reach it any more; b still can
                t = time.monotonic()
                held_a = []
                while (r := await a.reserve(DOLLAR, 0.10, 100))["ok"]:
                    held_a.append(r)
                waited = time.monotonic() - t
                self.assertTrue(a.down)
                self.assertGreater(waited, A.SILENT_S - 0.6)  # its first fallback hold waited for the silence
                # Windows answers a connect to a closed local port only after ~2 s of retries (Linux/macOS: at
                # once), so each of the two 1-s connect tries runs to its limit there. Windows never runs the
                # shared admission process (one proxy, no shared port); this checks the logic only.
                self.assertLess(waited, A.SILENT_S + 1.5 + (2.0 if sys.platform == "win32" else 0.0))
                self.assertEqual(adm._absent(), 0.5)
                held_b = []
                while (r := await b.reserve(DOLLAR, 0.10, 100))["ok"]:
                    held_b.append(r)
                self.assertEqual((len(held_a), len(held_b)), (5, 5))   # $1.00 on $1.00 (was 5 + 10: $1.50)
                a.url = url                                  # back: a's fallback holds move to the shared process
                self.assertTrue(await async_until(lambda: not a.down and a._synced == a.instance, timeout=5))
                self.assertTrue(await async_until(lambda: adm._absent() == 0.0, timeout=3))
                self.assertEqual(len(adm.inflight["tenant:initech:*:day"]), 10)
                self.assertFalse((await b.reserve(DOLLAR, 0.10, 100))["ok"])   # still $1.00 held in all
                for r in held_a:
                    await a.release(r["reservation"], r["scopes"], 0.0, 0)
                self.assertTrue(await async_until(lambda: len(adm.inflight["tenant:initech:*:day"]) == 5, timeout=3))

    async def test_one_stale_connection_doesnt_put_the_proxy_on_its_fallback(self):
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s, share=0.5)
            self.addCleanup(c.close)
            real, calls = c._call, []

            async def flaky(*a, **k):
                calls.append(a[1])
                if len(calls) == 1:
                    raise aiohttp.ServerDisconnectedError()      # a pooled connection the process had closed
                return await real(*a, **k)
            c._call = flaky
            r = await c.reserve(DOLLAR, 0.10, 100)
            self.assertGreater(r["reservation"], 0)              # was: fallback (negative) and marked down
            self.assertFalse(c.down)
            self.assertEqual(calls, ["/reserve", "/reserve"])

            async def slow(*a, **k):
                calls.append(a[1])
                raise aiohttp.SocketTimeoutError()
            c._call, calls[:] = slow, []
            with contextlib.redirect_stdout(io.StringIO()):
                await c.admit("acct", "initech/t", 100)
            self.assertTrue(c.down)
            self.assertEqual(calls, ["/admit"])                  # a timeout is not tried again (hang: ~2 s)


if __name__ == "__main__":
    unittest.main()
