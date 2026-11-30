# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import asyncio
import time
import unittest
from unittest import mock

from gw.admission import Admission
from tests.waits import async_until


class FairShareTest(unittest.IsolatedAsyncioTestCase):
    async def test_flooding_team_cannot_starve_another(self):
        adm = Admission(max_wait_s=10, window=1.0)     # 1-second window to keep the test fast
        adm.note_limits("acct", {"gw-req-limit": "21"})   # 20 per window after safety
        order = []

        async def one(team, i):
            r = await adm.admit("acct", team, 100)
            if r["ok"]:
                order.append(team)

        flood = [asyncio.create_task(one("A", i)) for i in range(200)]
        self.assertTrue(await async_until(lambda: (a := adm.accounts.get("acct")) is not None and bool(a.queues.get("A"))))   # A is queued when B arrives
        b = [asyncio.create_task(one("B", i)) for i in range(20)]
        await asyncio.gather(*b)
        # measured from B's first grant ("once both teams are queued"): an index-based window assumed B was queued by a
        # fixed grant number, which a slow machine breaks (CI #1, see DECISIONS.md). B gets about half of each refill.
        after = order[order.index("B"):][:40]
        self.assertGreaterEqual(after.count("B"), 18)
        for t in flood:
            t.cancel()

    async def test_weights(self):
        adm = Admission(max_wait_s=10, window=1.0)
        adm.note_limits("acct", {"gw-req-limit": "21"})
        adm.set_weight("acct", "A", 3)
        order = []

        async def one(team):
            if (await adm.admit("acct", team, 100))["ok"]:
                order.append(team)

        tasks = [asyncio.create_task(one("A")) for _ in range(100)] + [asyncio.create_task(one("B")) for _ in range(100)]
        await async_until(lambda: "B" in order and len(order) - order.index("B") >= 40)   # the 40 counted below
        got = order[order.index("B"):][:40]     # after A's opening burst, while both are backlogged
        self.assertGreater(got.count("A"), got.count("B") * 2)   # ~3:1 (weight 3 vs 1)
        self.assertGreater(got.count("B"), 0)
        for t in tasks:
            t.cancel()

    async def _late_team(self, a_weight: float):
        """Team A floods a 400/min account; team B arrives 0.5 s later. Real speed (per-minute limits), so the
        result doesn't depend on how fast the machine is. Returns (B's first wait, A grants between B's arrival and
        B's first grant). The grants are counted when Admission issues them, not when the waiting task resumes: a
        grant issued before B arrived but resumed after it was counted as "before B" (gate Oct 14 07:37, Windows)."""
        adm = Admission(max_wait_s=20)                   # real 60-second window
        adm.note_limits("acct", {"gw-req-limit": "400"})
        log = []                                         # "A"/"B" per grant as issued; "b" when a B request queues
        grant = adm._grant

        def logged(acc, team, tokens, now):
            log.append(team)
            return grant(acc, team, tokens, now)
        adm._grant = logged

        async def one(team, w):
            if team == "B":
                log.append("b")                          # admit queues it without awaiting first
            return await adm.admit("acct", team, 100, w)
        flood = [asyncio.create_task(one("A", a_weight)) for _ in range(1000)]
        await asyncio.sleep(0.5)                         # team A has used the whole allowance and is queued
        self.assertTrue(await async_until(lambda: (a := adm.accounts.get("acct")) is not None and bool(a.queues.get("A"))))   # (a slow runner: not yet at 0.5 s)
        rs = await asyncio.gather(*(one("B", 1.0) for _ in range(5)))
        for t in flood:
            t.cancel()
        self.assertTrue(all(r["ok"] for r in rs))        # queued, not refused
        after = [t for t in log[log.index("b"):] if t != "b"]
        return min(r["waited"] for r in rs), after.index("B")

    async def test_late_team_first_request_within_a_second(self):
        """The initech's requirement (2026-10-04): a late-arriving team gets its share of the next refill within about a
        second, also behind a team with a bigger weight. Measured on 2026-10-08: 0.25 s with 1 A grant first
        (weight 1), 0.40 s with 2-3 (A at weight 3). Before the deficit-ordering fix: 0.40 s / 2 and 0.85 s / 5;
        before the one-request quantum (Oct 4): 1.9 s / 12. The grant counts are the precise check: at most the
        rest of A's current turn (its weight in requests) goes before B. Counted at grant time, this doesn't depend
        on scheduling: 1 and 2 here, also with every core busy; the old ordering gives 2 and 5 (checked 2026-10-14).
        Counted when the tasks resumed, a slow Windows runner saw 5, 5, 5 at weight 3 (gate Oct 14 07:37)."""
        for weight in (1.0, 3.0):
            wait, a_first = await self._late_team(weight)
            self.assertLess(wait, 1.0)                     # The initech's time bound
            self.assertLessEqual(a_first, weight, weight)  # the rest of A's turn at most

    async def test_long_run_shares_follow_the_weights(self):
        """While every team is queued, each gets capacity in proportion to its weight. test_weights looks at only
        40 grants with a loose bound; this measures ~300 grants. It would have caught a candidate fix (practice
        eval 2026-10-08) that rotated the queue on every empty bucket: 3:1 became ~62/38, and with 3:1:1 the
        weight-3 team got the least (32/28/40)."""
        for weights, want in (({"A": 3, "B": 1}, {"A": 0.75, "B": 0.25}),
                              ({"A": 3, "B": 1, "C": 1}, {"A": 0.6, "B": 0.2, "C": 0.2})):
            adm = Admission(max_wait_s=30, window=1.0)   # sped up: ~100 grants a second
            adm.note_limits("acct", {"gw-req-limit": "101"})
            for t, w in weights.items():
                adm.set_weight("acct", t, w)
            order = []

            async def one(team):
                if (await adm.admit("acct", team, 100))["ok"]:
                    order.append(team)
            # 400 queued per team is plenty for ~300 grants; waits for the grants rather than a fixed time, so a
            # slow runner only takes longer (CI #1 of this test: 6,000 tasks and a fixed 3 s gave 105 grants)
            tasks = [asyncio.create_task(one(t)) for t in weights for _ in range(400)]
            got = []
            for _ in range(150):                         # at most ~15 s
                await asyncio.sleep(0.1)
                if all(t in order for t in weights):
                    got = order[max(order.index(t) for t in weights):]   # once every team is queued
                    if len(got) >= 250:
                        break
            for t in tasks:
                t.cancel()
            self.assertGreaterEqual(len(got), 250, weights)
            got = got[:250]
            for t, share in want.items():
                self.assertAlmostEqual(got.count(t) / len(got), share, delta=0.05, msg=f"{weights}: {t}")

    async def test_charged_by_the_scarce_limit_only(self):
        """S13 noisy neighbour: team B's new agents look token-heavy before caching kicks in (high estimate,
        small real count), but requests are what runs out. B must still get about half the requests.
        (Charging every request its larger share of either limit gave B 16%.)"""
        adm = Admission(max_wait_s=10, window=1.0)     # S13's limits, scaled to a 1-second window
        adm.note_limits("acct", {"gw-req-limit": "401",
                                 "gw-tok-limit": "1500000"})
        order = []

        async def one(team, est):
            r = await adm.admit("acct", team, est)
            if r["ok"]:
                order.append(team)
                await asyncio.sleep(0.05)               # the model answers
                adm.settle(r["ticket"], 3000)           # what the provider really counted (cache reads excluded)

        tasks = [asyncio.create_task(one("A", 3000)) for _ in range(1500)]
        self.assertTrue(await async_until(lambda: (a := adm.accounts.get("acct")) is not None and bool(a.queues.get("A"))))   # A is queued when B arrives
        tasks += [asyncio.create_task(one("B", 20_000)) for _ in range(1500)]
        await async_until(lambda: "B" in order and len(order) - order.index("B") >= 760)   # the 760 counted below
        # measured from B's first grant, over the next ~two windows: "once both teams are queued". A fixed slice
        # (order[380:1140]) assumed B was queued by grant 380; on a slow CI runner creating 1,500 tasks in asyncio
        # debug mode blocks the loop ~0.35 s, B's first grant came after 511 A-only grants, and the slice counted
        # those (CI #1: 0.38; from B's first grant: 0.50).
        got = order[order.index("B"):][:760]
        self.assertGreater(len(got), 300)
        self.assertGreater(got.count("B") / len(got), 0.4)
        for t in tasks:
            t.cancel()

    async def test_late_team_is_queued_not_refused(self):
        """S13 noisy neighbour, scaled 60x (1-second window): team A floods from the start; team B arrives a
        third of a window later. Without pacing A spent the whole window's allowance before B arrived and
        B's first requests waited past the maximum wait and were refused."""
        medians = []
        for attempt in range(3):
            b_waits, b_refused, lag = await self._noisy_neighbour()
            if b_refused and lag > 20 / 60 / 2 and attempt < 2:
                continue    # the runner, not admission, held the loop for half the max wait: this try measured nothing
            self.assertEqual(b_refused, 0, f"loop lag {lag:.3f} s")
            self.assertEqual(len(b_waits), 20)
            self.assertLess(max(b_waits), 20 / 60)      # none refused: all 20 inside the 20 s max wait, every try
            medians.append(sorted(b_waits)[10])
            if medians[-1] < 0.2:
                break
        # How fast B's first request goes is checked at real speed in test_late_team_first_request_within_a_second:
        # at this 60x speed-up every event-loop delay counts 60 times over (CI #3, Windows: 0.154 s here = ~9 s;
        # gate 2026-10-10 08:14, Windows: 0.265 s, so the margin is on the median, the max only under the max wait).
        # The median is a scheduling measurement: a loaded Windows runner gave 0.2013 (verify 2026-10-14 00:47,
        # suite 659 s), so the best of 3 tries is checked, as for the grant count above.
        self.assertLess(min(medians), 0.2, medians)     # typically well inside (~6 s at half of 380/min; 0.06-0.08 here)

    async def _noisy_neighbour(self):
        # Without asyncio's debug mode (IsolatedAsyncioTestCase turns it on; Warden never runs with it): it records a
        # stack for each of the 2,000 tasks and times every step. Gate 2026-10-18 07:01, Windows: creating them took
        # 0.56 s, the 1,620 timeouts of A's refused requests then held the loop past the 0.33 s max wait and all 20 B
        # requests were refused (here: loop lag 0.14 s with debug mode, 0.004 s without).
        loop = asyncio.get_running_loop()
        debug = loop.get_debug()
        loop.set_debug(False)
        try:
            return await self._noisy_neighbour_run()
        finally:
            loop.set_debug(debug)

    async def _noisy_neighbour_run(self):
        adm = Admission(max_wait_s=20 / 60, window=1.0)
        adm.note_limits("acct", {"gw-req-limit": "400"})
        b_waits, b_refused, lag, done = [], 0, 0.0, False

        async def watch():     # the longest the loop went without running this task (beyond its own 5 ms sleep)
            nonlocal lag
            while not done:
                t = time.monotonic()
                await asyncio.sleep(0.005)
                lag = max(lag, time.monotonic() - t - 0.005)

        async def one(team):
            nonlocal b_refused
            r = await adm.admit("acct", team, 100)
            if team == "B":
                if r["ok"]:
                    b_waits.append(r["waited"])
                else:
                    b_refused += 1

        watcher = asyncio.create_task(watch())
        flood = [asyncio.create_task(one("A")) for _ in range(2000)]
        await asyncio.sleep(20 / 60)
        await asyncio.gather(*(one("B") for _ in range(20)))
        for t in flood:
            t.cancel()
        await asyncio.gather(*flood, return_exceptions=True)
        done = True
        await watcher
        return b_waits, b_refused, lag

    async def test_not_gated_until_limits_known_and_timeout(self):
        adm = Admission(max_wait_s=0.3, window=5.0)
        self.assertTrue((await adm.admit("x", "A", 10))["ok"])          # unknown limits: no gating
        adm.note_limits("x", {"gw-req-limit": "2"})
        self.assertTrue((await adm.admit("x", "A", 10))["ok"])
        r = await adm.admit("x", "A", 10)                                  # window full for 5 s
        self.assertFalse(r["ok"])
        self.assertGreaterEqual(r["retry_after"], 1)

    async def test_underestimate_deducted_and_provider_count_wins(self):
        adm = Admission()
        lim = {"gw-req-limit": "100", "gw-tok-limit": "100000"}
        # the first request goes while the limits are unknown; the second is held until its response
        # shows the limits (cold start), then admitted against them
        t_first = time.time()
        t1 = (await adm.admit("x", "A", 1000))["ticket"]
        second = asyncio.ensure_future(adm.admit("x", "A", 1000))
        await asyncio.sleep(0.05)
        self.assertFalse(second.done())                       # held, not sent ungated
        adm.settle(t1, 1000, {**lim, "gw-req-left": "99",
                              "gw-tok-left": "99000"})
        r2 = await second
        t2 = r2["ticket"]
        self.assertLess(r2["waited"], 1.0)
        acc = adm.accounts["x"]
        refill = (time.time() - t_first) * 100 / 60 + 0.01   # the bucket refills continuously, by design
        self.assertGreaterEqual(acc.req, 98 - 0.01)           # provider saw 1; we sent 1 more since
        self.assertLessEqual(acc.req, 98 + refill)
        # under-estimate: admitted at 1,000 tokens, provider counted 5,000 -> 4,000 more deducted
        t3 = (await adm.admit("x", "A", 1000))["ticket"]
        before = acc.tok
        adm.settle(t3, 5000)
        self.assertAlmostEqual(acc.tok, before - 4000, delta=50)
        # traffic Gorilla Warden doesn't see: the provider reports far less left -> the bucket follows
        adm.settle(t2, 1000, {**lim, "gw-req-left": "10",
                              "gw-tok-left": "20000"})
        self.assertLess(acc.req, 11)
        self.assertLess(acc.tok, 21000)

    async def test_settle_finds_its_ticket_from_the_newest(self):
        # probe round 22: settle and sync looked for the ticket from the oldest of the last minute's requests, so
        # every response cost a scan of all of them. Searched from the newest: the right entry, or none if pruned
        from gw.admission import _Account
        acc, now = _Account(), time.time()
        acc.log.extend((now, t, 100) for t in range(10, 5010, 2))     # ticket order, with gaps
        self.assertEqual(acc.log[acc.find(5008)][1], 5008)
        self.assertEqual(acc.log[acc.find(10)][1], 10)
        self.assertEqual(acc.log[acc.find(4000)][1], 4000)
        for missing in (9, 11, 5009, 6000):
            self.assertIsNone(acc.find(missing))
        adm, lim = Admission(max_wait_s=2), {"gw-req-limit": "1000", "gw-tok-limit": "10000000"}
        adm.settle((await adm.admit("long", "A", 1000))["ticket"], 1000, lim)    # limits known: no cold-start hold
        tickets = [(await adm.admit("long", "A", 1000))["ticket"] for _ in range(300)]
        acc = adm.accounts["long"]
        adm.settle(tickets[100], 4000, {**lim, "gw-req-left": "900", "gw-tok-left": "9000000"})
        self.assertEqual(acc.log[acc.find(tickets[100])][2], 4000)    # the provider's count replaced the estimate
        self.assertLessEqual(acc.req, 900 - 199 + 1)              # minus the 199 admitted after it, unseen by it
        self.assertLessEqual(acc.tok, 9000000 - 199 * 1000 + 50000)
        adm.settle(tickets[-1], 7)
        self.assertEqual(acc.log[-1][2], 7)
        self.assertEqual(sum(e[2] for e in acc.log), 299 * 1000 + 4000 + 7)   # the first one too

    async def test_cold_start_hold_is_short_and_skipped_without_limits(self):
        import gw.admission as A
        adm = Admission()
        old, A.COLD_HOLD_S = A.COLD_HOLD_S, 0.3
        try:
            await adm.admit("slow", "A", 10)                  # first request, response never comes
            t = time.time()
            r = await adm.admit("slow", "A", 10)              # held at most COLD_HOLD_S, then let through
            self.assertTrue(r["ok"])
            self.assertLess(time.time() - t, 0.6)
        finally:
            A.COLD_HOLD_S = old
        t1 = (await adm.admit("local", "A", 10))["ticket"]    # e.g. a local model: response without limits
        adm.observe("local", {"x-gw-response": "1"})
        t = time.time()
        for _ in range(5):
            self.assertTrue((await adm.admit("local", "A", 10))["ok"])
        self.assertLess(time.time() - t, 1.0)                 # never held again (a hold is COLD_HOLD_S, 5 s)

    async def test_cold_start_hold_ends_when_the_probe_gets_no_answer(self):
        """The first request to an account (the probe) settles without limits (the agent hung up, a connection
        error): the next held request becomes the probe at once, instead of every one waiting the full hold
        (3.5 s measured, Oct 15). The rest stay held for the new probe, and never longer than COLD_HOLD_S in all."""
        import gw.admission as A
        adm = Admission()
        old, A.COLD_HOLD_S = A.COLD_HOLD_S, 2.0
        try:
            probe = (await adm.admit("acc", "A", 10))["ticket"]
            t = time.time()
            held = [asyncio.ensure_future(adm.admit("acc", "A", 10)) for _ in range(3)]
            acc = adm.accounts["acc"]
            self.assertTrue(await async_until(lambda: len(acc.cold_waiting) == 3))
            self.assertFalse(any(h.done() for h in held))       # held for the probe's answer
            adm.settle(probe, 0)                                # no headers: it got no answer
            done, _ = await asyncio.wait(held, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            self.assertEqual(len(done), 1)                      # one goes at once: the new probe
            self.assertLess(time.time() - t, 0.5)
            second = done.pop().result()
            self.assertTrue(second["ok"])
            self.assertEqual(acc.probe[0], second["ticket"])
            await asyncio.sleep(0.1)
            self.assertEqual(sum(h.done() for h in held), 1)    # the other two wait for the new probe
            adm.settle(second["ticket"], 5, {"gw-req-limit": "100", "gw-tok-limit": "100000",
                                             "x-gw-response": "1"})
            rest = await asyncio.wait_for(asyncio.gather(*held), 1.0)
            self.assertTrue(all(r["ok"] for r in rest))
            self.assertLess(time.time() - t, 1.0)
            # probes that keep failing: one held request becomes the probe per failure, oldest first, and the
            # ones left over go after the hold, never later
            p = (await adm.admit("bad", "A", 10))["ticket"]
            t = time.time()
            held = [asyncio.ensure_future(adm.admit("bad", "A", 10)) for _ in range(5)]
            acc = adm.accounts["bad"]
            self.assertTrue(await async_until(lambda: len(acc.cold_waiting) == 5))
            for n in range(3):
                adm.settle(acc.probe[0] if n else p, 0)
                self.assertTrue(await async_until(lambda: held[n].done() and acc.probe is not None))
                self.assertEqual(acc.probe[0], held[n].result()["ticket"])
                self.assertFalse(any(h.done() for h in held[n + 1:]))     # one woken per failure
            rs = await asyncio.wait_for(asyncio.gather(*held), A.COLD_HOLD_S + 1)
            self.assertTrue(all(r["ok"] for r in rs))
            self.assertGreater(rs[-1]["waited"], A.COLD_HOLD_S - 0.3)     # the hold, logged as its wait
            self.assertLess(time.time() - t, A.COLD_HOLD_S + 0.5)
            # a request handed the probe as its caller goes away passes it on to the next one held
            p = (await adm.admit("gone", "A", 10))["ticket"]
            acc = adm.accounts["gone"]
            a = asyncio.ensure_future(adm.admit("gone", "A", 10))
            b = asyncio.ensure_future(adm.admit("gone", "A", 10))
            self.assertTrue(await async_until(lambda: len(acc.cold_waiting) == 2))
            adm.settle(p, 0)                                    # handed to a ...
            a.cancel()                                          # ... whose caller goes away before it runs
            with self.assertRaises(asyncio.CancelledError):
                await a
            r = await asyncio.wait_for(b, 1.0)
            self.assertTrue(r["ok"])
            self.assertEqual(acc.probe[0], r["ticket"])
        finally:
            A.COLD_HOLD_S = old

    def test_reservations_cover_in_flight_requests(self):
        adm = Admission()
        scopes = {"tenant:acme:day": {"usd": 0.10, "tokens": None}}
        rs = [adm.reserve(scopes, 0.024, 6000) for _ in range(10)]
        # in flight counts as spent and each request's own estimate must fit (audit F-001): 4 go ($0.096),
        # a 5th would pass $0.10, so it and the rest are refused; never over
        self.assertEqual([r["ok"] for r in rs], [True] * 4 + [False] * 6)
        adm.release(rs[0]["reservation"], rs[0]["scopes"], 0.0, 0)   # finished without spending
        self.assertTrue(adm.reserve(scopes, 0.024, 6000)["ok"])
        # rs[1] spent $0.024; its log row was committed at w. A check that read the log before that
        # must still count it; one that read the log after it already has it in
        # its logged spend, so counting it again would double count (S14's finding).
        import time
        w = time.time()
        adm.release(rs[1]["reservation"], rs[1]["scopes"], 0.024, 6000, written_at=w)
        before = adm.reserve(scopes, 0.024, 6000, read_at=w - 1)
        self.assertAlmostEqual(before["held_usd"], 4 * 0.024)   # 3 in flight + the one not yet in that read
        scopes_after = {"tenant:acme:day": {"usd": 0.10 - 0.024, "tokens": None}}   # the log now has it
        after = adm.reserve(scopes_after, 0.024, 6000, read_at=w + 1)
        self.assertAlmostEqual(after["held_usd"], 3 * 0.024)    # counted once, in the logged spend


if __name__ == "__main__":
    unittest.main()


class AdmissionClientFailureTest(unittest.IsolatedAsyncioTestCase):
    """S14 follow-up: fail open, but degrade gracefully and quickly."""

    async def test_unreachable_falls_back_at_once_with_its_share(self):
        import aiohttp
        from gw.admission import AdmissionClient
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient("http://127.0.0.1:9", "x", s, share=0.5)     # nothing listens on port 9
            t = time.time()
            r = await c.admit("acct", "A", 100)
            self.assertTrue(r["ok"])
            self.assertLess(r["ticket"], 0)                 # fallback ticket
            self.assertLess(time.time() - t, 1.5)
            self.assertTrue(c.down)
            await c.settle(r["ticket"], 100, {"gw-req-limit": "100"}, "acct")
            self.assertEqual(c.local.accounts["acct"].rpm, 50)   # half of the limit with two proxies

    async def test_hung_admission_detected_within_about_2s(self):
        import aiohttp
        from gw.admission import AdmissionClient
        hung = await asyncio.start_server(lambda r, w: asyncio.sleep(3600), "127.0.0.1", 0)   # accepts, never answers
        port = hung.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s)
                t = time.time()
                r = await c.admit("acct", "A", 100)
                took = time.time() - t
                self.assertTrue(r["ok"])
                self.assertLess(r["ticket"], 0)
                self.assertLess(took, 3.0)                  # was up to 120 s
        finally:
            hung.close()

    async def test_long_queue_wait_is_not_mistaken_for_a_hang(self):
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission(max_wait_s=10, window=60.0)
        adm.note_limits("acct", {"gw-req-limit": "60"})   # 1 per second
        adm.accounts["acct"].req = 1.0                                          # bucket nearly empty
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
                rs = await asyncio.gather(*(c.admit("acct", "A", 100) for _ in range(4)))
                self.assertTrue(all(r["ok"] and r["ticket"] > 0 for r in rs))   # all via the shared process
                self.assertFalse(c.down)
                self.assertGreater(max(r["waited"] for r in rs), 2.0)          # someone queued > 2 s silence limit
        finally:
            await srv.close()

    async def test_release_during_outage_is_sent_when_back(self):
        """Before, a release for a shared-process reservation was dropped while the process was marked down (any
        stall over 2 s), so the reservation counted as in flight for 15 minutes and refused requests that fit."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
                scopes = {"agent:initech:a:day": {"usd": 0.45, "tokens": None}}
                r = await c.reserve(scopes, 0.4, 100)   # fits in $0.45 (a request's whole estimate must fit now)
                self.assertGreater(r["reservation"], 0)                 # held by the shared process
                c._mark_down()                                           # a stall while the request runs
                await c.release(r["reservation"], r["scopes"], 0.05, 100)
                for _ in range(100):                                     # the probe finds it back within ~2 s (wait 10 s)
                    if not c.down:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(c.down)
                self.assertEqual(adm.inflight["agent:initech:a:day"], {})   # the release arrived
                self.assertTrue(adm.reserve(scopes, 0.3, 10)["ok"])      # 0.45 - 0.05 spent leaves room
        finally:
            await srv.close()

    async def test_renew_keeps_a_running_hold(self):
        """A renewed hold survives past RESERVATION_TTL_S; one never renewed (a dead proxy's) still expires. Renewal
        goes through the shared process over HTTP, and an unknown id says so (the proxy stops renewing)."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, RESERVATION_TTL_S, make_admission_app
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
                scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
                kept, dead = (await c.reserve(scopes, 0.1, 10)), (await c.reserve(scopes, 0.1, 10))
                held = adm.inflight["agent:initech:a:day"]
                for rid in (kept["reservation"], dead["reservation"]):   # both started 14 min ago
                    usd, tok, _, owner = held[rid]
                    held[rid] = (usd, tok, time.time() - RESERVATION_TTL_S + 60, owner)
                self.assertIs(await c.renew(kept["reservation"], kept["scopes"]), True)
                adm._expire(time.time() + 120)                           # two minutes later
                self.assertEqual(list(adm.inflight["agent:initech:a:day"]), [kept["reservation"]])
                c._live.pop(dead["reservation"])                        # a hold this proxy no longer runs
                self.assertIs(await c.renew(dead["reservation"], dead["scopes"]), False)
                c._mark_down()
                self.assertIsNone(await c.renew(kept["reservation"], kept["scopes"]))   # unreachable: try later
        finally:
            await srv.close()

    def test_parked_holds_count_for_others_not_their_owner(self):
        """A finished request whose row the database couldn't take yet: its hold, parked with the actual cost, still
        counts for the other proxies (they can't see the row) but not for its owner (its held rows count it). A park
        renews it past RESERVATION_TTL_S, and one arriving after the release doesn't add it back."""
        from gw.admission import RESERVATION_TTL_S
        adm = Admission()
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        r = adm.reserve(scopes, 0.1, 10, owner="A")
        rid = r["reservation"]
        self.assertEqual(adm.park([(rid, r["scopes"], 1.2, 99)], "A"), 1)     # cost more than the estimate
        self.assertFalse(adm.reserve(scopes, 0.1, 10, owner="B")["ok"])       # B sees the actual $1.20
        mine = adm.reserve(scopes, 0.1, 10, owner="A")
        self.assertTrue(mine["ok"])                                              # A doesn't count it twice
        adm.release(mine["reservation"], mine["scopes"], 0, 0)
        with mock.patch("time.time", return_value=time.time() + RESERVATION_TTL_S - 60):
            adm.park([(rid, r["scopes"], 1.2, 99)], "A")                        # renewed
        with mock.patch("time.time", return_value=time.time() + RESERVATION_TTL_S + 120):
            adm._swept = 0
            self.assertFalse(adm.reserve(scopes, 0.1, 10, owner="B")["ok"])   # still held
        adm.release(rid, r["scopes"], 1.2, 99)
        self.assertEqual(adm.park([(rid, r["scopes"], 1.2, 99)], "A"), 0)     # late: not added back
        self.assertEqual(adm.inflight.get("agent:initech:a:day", {}), {})

    async def test_park_over_http_and_in_fallback(self):
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                a, b = (AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s) for _ in range(2))
                scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
                r = await a.reserve(scopes, 0.1, 10)
                await a.park([(r["reservation"], r["scopes"], 1.2, 99)])
                self.assertEqual(adm.inflight["agent:initech:a:day"][r["reservation"]][::3], (1.2, a.owner))
                self.assertTrue((await a.reserve(scopes, 0.1, 10))["ok"])
                self.assertFalse((await b.reserve(scopes, 0.1, 10))["ok"])
                a.url = "http://127.0.0.1:9"        # a real outage for a: marked down, the recovery check fails
                a._mark_down()                                          # fallback: its own in-process holds
                f = await a.reserve(scopes, 0.1, 10)
                self.assertLess(f["reservation"], 0)
                await a.park([(f["reservation"], f["scopes"], 0.5, 9)])
                self.assertEqual(a.local.inflight["agent:initech:a:day"][-f["reservation"]][3], a.owner)
                self.assertTrue((await a.reserve(scopes, 0.1, 10))["ok"])   # its own parked hold left out
        finally:
            await srv.close()

    async def test_a_big_park_is_split_and_a_restart_gets_holds_back_parked(self):
        """Review: 2,000 holds a call went over the app's 1 MB limit with long job ids, so the proxy took the shared
        process for down and the rest were never renewed. And after a restart, parked holds came back through /renew
        at their estimate with no owner: their proxy counted them twice."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        srv = TestServer(make_admission_app(adm, "x"))
        await srv.start_server()
        port = srv.port
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s)
                job = "j" * 300
                scopes = {f"{k}:initech:claude-code-builder-agent:{job}": {"usd": 100.0, "tokens": None} for k in "abcdefg"}
                items = []
                for _ in range(2000):
                    r = await c.reserve(scopes, 0.01, 10)
                    items.append((r["reservation"], r["scopes"], 0.02, 20))
                await c.park(items)
                self.assertFalse(c.down)
                self.assertEqual({v[3] for v in adm.inflight[next(iter(scopes))].values()}, {c.owner})
                await srv.close()                                        # the shared process restarts
                adm2 = Admission()
                srv = TestServer(make_admission_app(adm2, "x"), port=port)
                await srv.start_server()
                c._mark_down()
                for _ in range(50):
                    if not c.down:
                        break
                    await asyncio.sleep(0.2)
                self.assertFalse(c.down)
                held = adm2.inflight[next(iter(scopes))]
                self.assertEqual(len(held), 2000)
                self.assertEqual({(v[0], v[3]) for v in held.values()}, {(0.02, c.owner)})   # actual cost, parked
        finally:
            await srv.close()

    def test_ids_differ_across_restarts(self):
        """A late settle or release from before a restart must not match a new request's id."""
        a, b = Admission(), Admission()
        scopes = {"t:day": {"usd": 1.0, "tokens": None}}
        self.assertNotEqual(a.reserve(scopes, 0.1, 1)["reservation"], b.reserve(scopes, 0.1, 1)["reservation"])

    def test_fallback_starts_from_provider_state_and_shares_budgets(self):
        adm = Admission(share=0.5)                       # one of two proxies, falling back
        adm.observe("acct", {"gw-req-limit": "100", "gw-req-left": "10",
                             "gw-tok-limit": "100000",
                             "gw-tok-left": "20000"})
        acc = adm.accounts["acct"]
        self.assertEqual((acc.rpm, acc.itpm), (50, 50000))          # its share of the limits
        self.assertAlmostEqual(acc.req, 5, delta=0.2)               # its share of what's actually left, not full
        self.assertAlmostEqual(acc.tok, 10000, delta=500)
        scopes = {"tenant:bud:day": {"usd": 0.10, "tokens": None}}
        oks = [adm.reserve(scopes, 0.02, 1000)["ok"] for _ in range(5)]
        self.assertEqual(oks, [True, True, False, False, False])     # $0.05 share: 2 fit, the 3rd would pass it
        self.assertTrue(adm.reserve(scopes, 0.005, 1000)["ok"])     # a smaller one still fits

    def test_two_fallback_proxies_stay_within_the_budget(self):
        """S14 (2026-10-07): with "held < share" each of two falling-back proxies could pass its half by one
        request, so together they let a third request through ($0.314 on a $0.311 ceiling)."""
        scopes = {"tenant:bud:day": {"usd": 0.012, "tokens": None}}
        granted = 0.0
        for _ in range(2):                                           # two proxies, each with half of what's left
            adm = Admission(share=0.5)
            while adm.reserve(scopes, 0.0055, 100)["ok"]:
                granted += 0.0055
        self.assertLessEqual(granted, 0.012)                         # was 0.022: each proxy passed its half

    def test_shared_process_never_crosses_the_budget(self):
        # share 1 now also counts the request's own estimate (audit F-001): it used to cross by one request
        adm = Admission()
        scopes = {"tenant:bud:day": {"usd": 0.01, "tokens": None}}
        self.assertEqual([adm.reserve(scopes, 0.006, 10)["ok"] for _ in range(3)], [True, False, False])
        self.assertTrue(adm.reserve(scopes, 0.003, 10)["ok"])        # a smaller one still fits


class AdmissionReviewFixesTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_secret_refuses_everything(self):
        # started by hand without the supervisor's secret: it used to accept any local caller
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import make_admission_app
        srv = TestServer(make_admission_app(Admission(max_wait_s=10), ""))
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{srv.port}/ping", headers={"X-GW-Admission": ""}) as r:
                self.assertEqual(r.status, 403)

    async def test_retry_after_counts_the_token_bucket(self):
        adm = Admission(max_wait_s=0.2, window=60.0)
        adm.note_limits("x", {"gw-tok-limit": "10000"})
        self.assertTrue((await adm.admit("x", "A", 9000))["ok"])
        r = await adm.admit("x", "A", 9000)
        self.assertFalse(r["ok"])
        self.assertGreater(r["retry_after"], 20)       # tokens refill at 10000/min; it said 1 before

    async def test_fallback_wait_is_what_is_left(self):
        adm = Admission(max_wait_s=10, window=60.0)
        adm.note_limits("x", {"gw-req-limit": "2"})
        await adm.admit("x", "A", 1)
        t = time.time()
        r = await adm.admit("x", "A", 1, max_wait=0.3)
        self.assertFalse(r["ok"])
        self.assertLess(time.time() - t, 1.0)

    def test_finished_job_reservations_leave_no_keys(self):
        adm = Admission()
        for job in range(3):
            scopes = {f"job:initech:{job}": {"usd": 1.0, "tokens": None}}
            r = adm.reserve(scopes, 0.01, 10)
            adm.release(r["reservation"], r["scopes"], 0.01, 10)
        refused = adm.reserve({"job:initech:x": {"usd": 0.0, "tokens": None}}, 0.01, 10)
        self.assertFalse(refused["ok"])
        self.assertEqual(dict(adm.inflight), {})


class FairShareReviewTest(unittest.IsolatedAsyncioTestCase):
    """Review of the fair-share scheduler (2026-10-07): each test fails on the code before it."""

    def test_nan_or_inf_weight_refused(self):
        import os, tempfile
        from gw import config
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        try:
            for w in ("nan", "inf"):
                path = os.path.join(d, f"{w}.toml")
                with open(path, "w") as f:
                    f.write(f'[teams."t/a"]\nweight = {w}\n')
                with self.assertRaises(Exception) as e:
                    config.load(path)
                self.assertIn("weight", str(e.exception))
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    async def test_nan_weight_from_a_caller_does_not_starve_others(self):
        adm = Admission(max_wait_s=0.6, window=1.0)
        adm.note_limits("acct", {"gw-req-limit": "60"})
        adm.accounts["acct"].req = 0.0
        order, grant = [], adm._grant
        adm._grant = lambda acc, team, *a: order.append(team) or grant(acc, team, *a)
        rs = await asyncio.gather(*[adm.admit("acct", "A", 1, float("nan")) for _ in range(20)],
                                  *[adm.admit("acct", "B", 1, 1.0) for _ in range(20)])
        b = sum(r["ok"] for r in rs[20:])
        self.assertGreater(b, 0)                    # was 0: every B request refused
        # turns alternate. Not the totals at the deadline: on Windows (15 ms timers) A's waiters, queued first,
        # time out a few grants before B's (CI, Oct 11: 4 apart)
        first = order[:12]
        self.assertGreaterEqual(len(first), 12)
        self.assertLessEqual(abs(first.count("A") - first.count("B")), 2)

    async def test_oversized_estimate_charges_at_most_the_limit(self):
        adm = Admission(max_wait_s=1.0)
        adm.note_limits("acct", {"gw-req-limit": "1000", "gw-tok-limit": "100000"})
        r = await adm.admit("acct", "A", 300_000)
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(adm.accounts["acct"].tok, 0)           # was -200000: every team waited it out
        self.assertEqual(adm.accounts["acct"].log[-1][2], 100_000)

    async def test_one_request_a_minute_account_is_not_shut(self):
        """A limit of 1 request a minute (or a fallback's share of 2 or 3): the cushion left a full bucket too small
        for any request, so every request was refused after the longest wait."""
        for adm in (Admission(max_wait_s=0.3), Admission(max_wait_s=0.3, share=0.5)):
            adm.note_limits("acct", {"gw-req-limit": "3" if adm.share < 1 else "1", "gw-tok-limit": "100000"})
            self.assertEqual(adm.accounts["acct"].rpm, 1)
            self.assertTrue((await adm.admit("acct", "A", 10))["ok"])
            self.assertFalse((await adm.admit("acct", "A", 10))["ok"])     # and that one request is all it gets

    async def test_oversized_estimate_goes_once_the_bucket_is_full_whatever_the_limit(self):
        """A 400k token limit's share for 3 proxies (133333): rounding kept a full bucket from taking an oversized
        request, so it waited 120 s and was refused, every time."""
        adm = Admission(max_wait_s=0.3, share=1 / 3)
        adm.note_limits("acct", {"gw-req-limit": "4000", "gw-tok-limit": "400000"})
        self.assertEqual(adm.accounts["acct"].itpm, 133333)
        self.assertTrue((await adm.admit("acct", "A", 500_000))["ok"])
        self.assertFalse((await adm.admit("acct", "A", 10))["ok"])         # the bucket is spent

    def test_limit_header_with_a_non_ascii_digit_is_ignored(self):
        """'²' passes str.isdigit() but int() refuses it: the ValueError came out of note_limits and settle, and the
        saved limit made every proxy start fail (start-up gives admission the limits learned before)."""
        adm = Admission()
        adm.note_limits("acct", {"gw-req-limit": "²", "gw-tok-limit": "٣¹"})
        self.assertFalse(adm.accounts["acct"].gated())
        adm.note_limits("acct", {"gw-req-limit": "100"})
        adm.settle(adm._grant(adm.accounts["acct"], "A", 10, time.time()), 10, {"gw-req-left": "¹"})
        self.assertEqual(adm.accounts["acct"].rpm, 100)

    async def test_limit_header_with_too_many_digits_is_ignored(self):
        """A limit of 400 digits overflowed a float and one of 5,000 broke int(), both inside settle: the cold-start
        probe never settled, so the account's next request waited the whole 5 s hold."""
        for v in ("9" * 400, "9" * 5000):
            adm = Admission(max_wait_s=10)
            r = await adm.admit("acct", "A", 10)
            adm.settle(r["ticket"], 10, {"gw-req-limit": v, "gw-tok-limit": v, "gw-req-left": v, "x-gw-response": "1"})
            r = await asyncio.wait_for(adm.admit("acct", "A", 10), 1.0)
            self.assertLess(r["waited"], 1.0)
        adm = Admission()       # leading zeros don't count, and 15 digits are still a limit
        adm.note_limits("acct", {"gw-req-limit": "0" * 20 + "4000", "gw-tok-limit": "9" * 15})
        self.assertEqual((adm.accounts["acct"].rpm, adm.accounts["acct"].itpm), (4000, 999_999_999_999_999))

    async def test_cold_start_hold_after_the_clock_went_back(self):
        """Limits unknown and the first request's answer never came; then the wall clock went back an hour. Every
        request waited the whole cold-start hold (5 s) until the clock caught up."""
        adm = Admission(max_wait_s=10)
        self.assertTrue((await adm.admit("acct", "A", 10))["ok"])          # the probe; its answer never comes
        back = time.time() - 3600
        with mock.patch("gw.admission.time.time", lambda: back):
            r = await asyncio.wait_for(adm.admit("acct", "A", 10), 1.0)    # a new probe, at once
            self.assertTrue(r["ok"])

    async def test_reserve_answered_too_late_is_released(self):
        """The shared process made the hold but answered after the proxy's 2 s read timeout: the proxy fell back
        and its later release went only to the fallback, so the shared hold counted for 15 minutes."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        app = make_admission_app(adm, "x")
        slow = {"on": True}

        async def delay(request, response):
            if request.path == "/reserve" and slow["on"]:
                await asyncio.sleep(2.5)
        app.on_response_prepare.append(delay)
        srv = TestServer(app)
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
                scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
                r = await c.reserve(scopes, 0.4, 10)
                self.assertLess(r["reservation"], 0)                    # fell back
                slow["on"] = False
                await c.release(r["reservation"], r["scopes"], 0.0, 0)
                for _ in range(100):
                    if not c.down:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(c.down)
                self.assertFalse(adm.inflight.get("agent:initech:a:day"))   # was {rid: (0.4, ...)}
        finally:
            await srv.close()

    async def test_holds_re_registered_after_admission_restart(self):
        """A restarted admission process knew nothing of requests still running, so each could be overshot."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm1 = Admission()
        srv = TestServer(make_admission_app(adm1, "x"))
        await srv.start_server()
        port = srv.port
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s)
            scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
            r1, r2 = await c.reserve(scopes, 0.7, 10), await c.reserve(scopes, 0.2, 10)
            self.assertGreater(r1["reservation"], 0)
            await srv.close()
            adm2 = Admission()                                              # restarted: empty
            srv = TestServer(make_admission_app(adm2, "x"), port=port)
            await srv.start_server()
            try:
                c._mark_down()                                              # the proxy saw the outage
                for _ in range(100):
                    if not c.down:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(c.down)
                self.assertEqual(set(adm2.inflight["agent:initech:a:day"]), {r1["reservation"], r2["reservation"]})
                self.assertFalse(adm2.reserve({"agent:initech:a:day": {"usd": 0.85, "tokens": None}}, 0.1, 10)["ok"])   # was True
                adm2.inflight.clear()                                       # a restart the proxy didn't notice
                self.assertIs(await c.renew(r1["reservation"], r1["scopes"]), True)
                self.assertIn(r1["reservation"], adm2.inflight["agent:initech:a:day"])
            finally:
                await srv.close()

    async def test_restart_noticed_without_a_call(self):
        """Proxy A makes no call while the admission process restarts: its holds were only re-registered at the next
        renew (5 min), and proxy B passed a budget A's running requests already fill."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        srv = TestServer(make_admission_app(Admission(), "x"))
        await srv.start_server()
        port = srv.port
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        async with aiohttp.ClientSession() as sa, aiohttp.ClientSession() as sb:
            a = AdmissionClient(f"http://127.0.0.1:{port}", "x", sa)
            b = AdmissionClient(f"http://127.0.0.1:{port}", "x", sb)
            # $0.90 running (each request's whole estimate must fit in the budget now: two of $0.60 wouldn't)
            ra, ra2 = await a.reserve(scopes, 0.45, 10), await a.reserve(scopes, 0.45, 10)
            self.assertGreater(ra["reservation"], 0)
            self.assertFalse((await b.reserve(scopes, 0.5, 10))["ok"])
            await srv.close()
            adm2 = Admission()                                              # restarted: empty
            srv = TestServer(make_admission_app(adm2, "x"), port=port)
            await srv.start_server()
            try:
                await asyncio.sleep(0.2)
                self.assertFalse((await b.reserve(scopes, 0.5, 10))["ok"])   # was True
                self.assertEqual(set(adm2.inflight["agent:initech:a:day"]), {ra["reservation"], ra2["reservation"]})
                self.assertFalse(a.down or b.down)
            finally:
                await srv.close()

    async def test_fallback_hold_counted_after_recovery(self):
        """A request reserved in the fallback during an outage and still running when the shared process came back
        wasn't counted there: one more request per such hold got past a block budget."""
        import socket
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s, share=0.5)
            r = await c.reserve(scopes, 0.5, 10)
            self.assertLess(r["reservation"], 0)                        # outage: the fallback's hold
            adm = Admission()
            srv = TestServer(make_admission_app(adm, "x"), port=port)
            await srv.start_server()
            try:
                for _ in range(100):
                    if not c.down:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(c.down)
                adm.heard("other", 0.5)     # the other proxy (share 0.5 = two proxies) is there too (SILENT_S)
                self.assertTrue((await c.reserve(scopes, 0.5, 10))["ok"])
                adm.heard("other", 0.5)
                self.assertFalse((await c.reserve(scopes, 0.5, 10))["ok"])  # was True: $1.50 in flight on $1
                await c.renew(r["reservation"], r["scopes"])
                await c.release(r["reservation"], r["scopes"], 0.4, 8)  # ends the shared process's hold too
                self.assertEqual(len(adm.inflight["agent:initech:a:day"]), 1)
                self.assertEqual([x[1] for x in adm.settled["agent:initech:a:day"]], [0.4])
            finally:
                await srv.close()

    async def test_fallback_hold_made_while_queued_calls_go_out_is_shared(self):
        """Review of the fix above: a fallback hold made while recovery re-sent queued settles wasn't registered."""
        import socket
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        adm = Admission()
        app = make_admission_app(adm, "x")
        slow = asyncio.Event()

        async def delay(request, response):
            if request.path == "/settle":
                slow.set()
                await asyncio.sleep(0.5)
        app.on_response_prepare.append(delay)
        async with aiohttp.ClientSession() as s:
            c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s, share=0.5)
            self.assertLess((await c.reserve(scopes, 0.1, 10))["reservation"], 0)    # outage
            await c.settle(123, 10)                                     # queued for the shared process
            srv = TestServer(app, port=port)
            await srv.start_server()
            try:
                await asyncio.wait_for(slow.wait(), 5)
                r = await c.reserve(scopes, 0.3, 10)                    # still the fallback while it's sent
                self.assertLess(r["reservation"], 0)
                for _ in range(100):
                    if not c.down and len(adm.inflight.get("agent:initech:a:day", {})) == 2:
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual(sorted(v[0] for v in adm.inflight["agent:initech:a:day"].values()), [0.1, 0.3])
            finally:
                c.close()
                await srv.close()

    async def test_restarts_during_a_reserve_are_not_a_budget_block(self):
        """Review: two 'restarted' answers in a row made the proxy use its fallback share while the shared process
        was up, and refuse a request that fits the budget."""
        import aiohttp
        import secrets
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        app = make_admission_app(adm, "x")
        flips = {"n": 2}

        async def restart(request, response):     # the process restarts right after answering
            if flips["n"]:
                flips["n"] -= 1
                adm.instance = secrets.token_hex(8)
        app.on_response_prepare.append(restart)
        srv = TestServer(app)
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s, share=0.25)
                self.assertTrue(await c.ping())
                for i in range(3):      # the other three proxies of four are up and report in (audit F-005)
                    adm.heard(f"other-{i}", 0.25)
                r = await c.reserve({"job:x": {"usd": 1.0, "tokens": None}}, 0.3, 10)
                self.assertTrue(r["ok"])                                # was False: the fallback's $0.25 share
                self.assertGreater(r["reservation"], 0)
                c.close()
        finally:
            await srv.close()

    async def test_close_stops_background_checks(self):
        """Review: after the proxy stopped, the restart check took the closed session for an outage and started the
        recovery check, which ran until the event loop closed."""
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        srv = TestServer(make_admission_app(Admission(), "x"))
        await srv.start_server()
        try:
            s = aiohttp.ClientSession()
            c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
            await c.reserve({"agent:initech:a:day": {"usd": 1.0, "tokens": None}}, 0.1, 10)    # a hold: checks run
            self.assertFalse(c._watch.done())
            c.close()
            await s.close()
            await async_until(c._watch.done)
            self.assertTrue(c._watch.done())
            self.assertFalse(c.down)
            self.assertIsNone(c._probe)
        finally:
            await srv.close()


class ReservationOwnershipTest(unittest.IsolatedAsyncioTestCase):
    """Fresh review of the fair-share fixes (2026-10-07)."""

    def test_late_renew_does_not_bring_back_a_released_hold(self):
        adm = Admission()
        scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
        rid = adm.reserve(scopes, 0.4, 10, rid=777)["reservation"]
        adm.release(rid, list(scopes), 0.4, 10)
        self.assertFalse(adm.renew(rid, list(scopes), 0.4, 10))      # the renew was sent before the release
        self.assertFalse(adm.inflight.get("agent:initech:a:day"))
        self.assertTrue(adm.renew(778, list(scopes), 0.4, 10))       # an unknown, unreleased hold is re-added

    async def test_cancelled_reserve_is_released(self):
        import aiohttp
        from aiohttp.test_utils import TestServer
        from gw.admission import AdmissionClient, make_admission_app
        adm = Admission()
        app = make_admission_app(adm, "x")
        slow = {"on": True}

        async def delay(request, response):
            if request.path == "/reserve" and slow["on"]:
                slow["on"] = False
                await asyncio.sleep(0.5)
        app.on_response_prepare.append(delay)
        srv = TestServer(app)
        await srv.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                c = AdmissionClient(f"http://127.0.0.1:{srv.port}", "x", s)
                scopes = {"agent:initech:a:day": {"usd": 1.0, "tokens": None}}
                t = asyncio.ensure_future(c.reserve(scopes, 0.4, 10))
                self.assertTrue(await async_until(lambda: adm.inflight.get("agent:initech:a:day")))   # the hold exists
                self.assertFalse(t.done())                                # and the answer is late (0.5 s)
                t.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t
                for _ in range(100):
                    if not adm.inflight.get("agent:initech:a:day"):
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(adm.inflight.get("agent:initech:a:day"))    # was held for 15 minutes
        finally:
            await srv.close()


class IdleAccountTest(unittest.IsolatedAsyncioTestCase):
    """Each subscription login is an account of its own and they rotate: admission kept every account it had ever
    seen for as long as it ran. Idle ones are dropped now, their limits kept, so they don't start cold."""

    async def test_idle_account_dropped_and_comes_back_with_its_limits(self):
        adm = Admission(max_wait_s=0.3)
        adm.note_limits("old", {"gw-req-limit": "100", "gw-tok-limit": "50000"})
        adm.note_limits("sub", {"x-gw-response": "1"})                        # a subscription: no per-minute limits
        self.assertTrue(adm.accounts["sub"].no_limits)
        t = adm._grant(adm.accounts["old"], "A", 10, time.time())
        adm.settle(t, 10)
        later = time.time() + 3700
        with mock.patch("gw.admission.time.time", lambda: later):
            adm.accounts["old"].prune(later)                                   # its minute is over
            r = await adm.admit("new", "A", 10)
            self.assertTrue(r["ok"])
            self.assertEqual(set(adm.accounts), {"new"})
            acc = adm.accounts["old"]                                          # back: no probe, no hold
            self.assertEqual((acc.rpm, acc.itpm, acc.req, acc.tok), (100, 50000, 100, 50000))
            self.assertTrue(adm.accounts["sub"].no_limits)
            self.assertTrue(adm.accounts["sub"].learned.is_set())
            r = await asyncio.wait_for(adm.admit("sub", "A", 10), 0.2)
            self.assertTrue(r["ok"])
        later2 = later + 32 * 86400                                            # a month unused: gone for good
        with mock.patch("gw.admission.time.time", lambda: later2):
            for a in ("old", "sub"):
                adm.accounts[a].log.clear()
                adm.accounts[a].pending.clear()
            await adm.admit("new", "A", 10)
            adm._forgot = 0.0
            adm.accounts["new"].log.clear()
            adm.accounts["new"].pending.clear()
            adm.accounts["new"].used = 0
            adm._forget_idle(later2 + 31 * 86400 + 4000)
            self.assertEqual(dict(adm.accounts), {})
            self.assertEqual(adm.accounts.known, {})

    async def test_account_with_work_in_flight_or_queued_is_kept(self):
        adm = Admission(max_wait_s=5)
        adm.note_limits("busy", {"gw-req-limit": "1", "gw-tok-limit": "50000"})
        self.assertTrue((await adm.admit("busy", "A", 10))["ok"])             # unsettled, takes the only request
        waiter = asyncio.ensure_future(adm.admit("busy", "B", 10))             # queued
        self.assertTrue(await async_until(lambda: (a := adm.accounts.get("busy")) is not None and bool(a.queues.get("B"))))
        acc = adm.accounts["busy"]
        acc.used -= 4000
        acc.log.clear()                                                        # even past its minute: still pending
        adm._forgot = 0.0
        adm._forget_idle(time.time())
        self.assertIs(adm.accounts.get("busy"), acc)
        acc.pending.clear()
        adm._forgot = 0.0
        adm._forget_idle(time.time())
        self.assertIs(adm.accounts.get("busy"), acc)                           # the queued request holds it
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter


class TeamWeightChangeTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_changed_team_weight_applies_without_a_restart(self):
        """Admission kept the first weight a proxy sent for a team, so a changed weight only applied after a full
        restart of the shared process."""
        adm = Admission(max_wait_s=0.3)
        await adm.admit("acct", "A", 10, weight=1.0)
        await adm.admit("acct", "A", 10, weight=3.0)
        self.assertEqual(adm.accounts["acct"].weights["A"], 3.0)


class IdleAccountRealUseTest(unittest.IsolatedAsyncioTestCase):
    async def test_accounts_dropped_without_anyone_clearing_their_log(self):
        """Found by the shift's review: an account's log was only cleared by its own next request, so every account
        that had ever sent one stayed (the sweep's own test cleared the logs by hand)."""
        adm = Admission(max_wait_s=0.3)
        adm.note_limits("api1", {"gw-req-limit": "100", "gw-tok-limit": "50000"})
        for a in ("sub1", "api1"):
            r = await adm.admit(a, "A", 10)
            adm.settle(r["ticket"], 10, {"x-gw-response": "1"} if a == "sub1" else None)
        later = time.time() + 7200
        with mock.patch("gw.admission.time.time", lambda: later):
            await adm.admit("other", "A", 10)
            self.assertEqual(set(adm.accounts), {"other"})
            self.assertTrue(adm.accounts["sub1"].no_limits)
