# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-020: after the shared admission process was killed and restarted, it started each account from the
provider's last remaining count with none of the requests still running, so it let too many through and agents got
the provider's 429s (S14 evidence: 15-22 per crash run, 0 without one). The wave refused came right after the
proxies' fallbacks had let one through that the restarted process never heard of. Proxies now re-register their
unsettled rate tickets and what their fallback admitted since the provider's latest headers, and the account's
buckets are set from those headers less them, whichever proxy's headers arrive last (S14 crash: 1, 0, 0)."""
import unittest

import aiohttp
from aiohttp.test_utils import TestServer

from gw.admission import Admission, AdmissionClient, make_admission_app

H = {"gw-req-limit": "20", "gw-req-left": "20", "gw-tok-limit": "100000", "gw-tok-left": "100000"}


class HoldTicketsTest(unittest.TestCase):
    def test_restored_tickets_come_off_the_remaining_count(self):
        adm = Admission()
        adm.observe("acct", H)
        acc = adm.accounts["acct"]
        self.assertEqual((acc.req, acc.tok), (20, 100000))
        adm.hold_tickets([[11, "acct", 1000], [12, "acct", 2000], ["bad"]])
        self.assertEqual((acc.req, acc.tok), (18, 97000))
        adm.observe("acct", H)              # another proxy's last headers, after: still counted
        self.assertEqual((acc.req, acc.tok), (18, 97000))
        adm.hold_tickets([[11, "acct", 1000]])      # known already: not counted twice
        self.assertEqual(acc.req, 18)
        adm.settle(11, 900, {})
        adm.observe("acct", H)
        self.assertEqual((acc.req, acc.tok), (19, 98000))


class ClientReregistersTicketsTest(unittest.IsolatedAsyncioTestCase):
    async def test_restarted_process_gets_the_running_tickets(self):
        srv = TestServer(make_admission_app(Admission(), "x"))
        await srv.start_server()
        port = srv.port
        s = aiohttp.ClientSession()
        self.addAsyncCleanup(s.close)
        c = AdmissionClient(f"http://127.0.0.1:{port}", "x", s, 1.0, share=0.5)
        self.addCleanup(c.close)
        await c.note_limits("acct", H)                            # limits known: no cold-start hold
        tickets = [(await c.admit("acct", "initech/t", 1000))["ticket"] for _ in range(4)]
        self.assertTrue(all(t > 0 for t in tickets))
        await c.settle(tickets[0], 1000, H, account="acct")       # one ended: the provider's latest headers
        self.assertEqual(sorted(c._open), sorted(tickets[1:]))
        await srv.close()
        fresh = Admission()                                       # the restarted process: knows nothing
        srv2 = TestServer(make_admission_app(fresh, "x"), port=port)
        await srv2.start_server()
        self.addAsyncCleanup(srv2.close)
        # while it was away, this proxy's fallback let 2 more through, after the provider's latest headers
        for _ in range(2):
            self.assertTrue((await c.local.admit("acct", "initech/t", 500))["ok"])
        await c._reregister()
        acc = fresh.accounts["acct"]
        self.assertEqual(acc.req, 20 - 3 - 2)                     # was 20: neither was counted
        self.assertEqual(acc.tok, 100000 - 3000 - 1000)
        c.close()
        await s.close()         # before the servers: an open keep-alive connection holds their close for 10 s


if __name__ == "__main__":
    unittest.main()
