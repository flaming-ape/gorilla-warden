# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-018: the 80% "nearing" caution was read from logged usage only, so usage that went from under
80% straight past the limit (20 requests at once on a 20,000-token limit) was blocked with no caution first. A
request admitted against a stopping limit is now flagged nearing when logged usage and the other requests already in
flight (each at its longest possible answer) together reach 80%."""
import asyncio

from gw.proxy import ENGINE, _near_in_flight
from tests.test_audit_money import Base, body


class NearInFlightTest(Base):
    async def test_concurrent_requests_raise_the_caution_before_the_block(self):
        await self.start({"initech/*": {"on_limit": "block"}}, tenants={"initech": {"max_tokens_per_hour": 20000}})
        engine = self.app[ENGINE]
        events = []
        real = engine.hub.publish
        engine.hub.publish = lambda e: events.append(e) or real(e)
        engine.store.flush()
        rs = await asyncio.gather(*(self.client.post(f"/t/initech/team/a{i}/v1/messages", json=body(max_tokens=1500),
                                                      headers={"x-api-key": "fake-near", "anthropic-version": "2023-06-01",
                                                               "X-Test-Clock": "1000"}) for i in range(20)))
        for r in rs:
            await r.read()
        near = [e["near"] for e in events if e.get("type") == "done" and e.get("near")]
        self.assertTrue(near, [e for e in events if e.get("type") == "done"][:3])
        self.assertIn("in flight", near[0])
        self.assertIn('owner "initech"', near[0])

    def test_words_and_thresholds(self):
        sc = {"tenant:initech:*:hour": {"tokens": 10000, "usd": None, "cap_tokens": 20000, "cap_usd": None}}
        self.assertIsNone(_near_in_flight(sc, {"tenant:initech:*:hour": [0.0, 5000]}, 0.0, 1000))    # 75%: its own not counted
        msg = _near_in_flight(sc, {"tenant:initech:*:hour": [0.0, 6000]}, 0.0, 1000)                  # 80%
        self.assertIn("80% used or held by requests in flight (16,000 of 20,000 tokens", msg)
        self.assertIsNone(_near_in_flight(sc, {"tenant:initech:*:hour": [0.0, 0]}, 0.0, 9000))       # alone: guard's job
        self.assertIsNone(_near_in_flight(sc, None, 0.0, 1000))
        usd = {"agent:initech:a:day": {"tokens": None, "usd": 0.5, "cap_tokens": None, "cap_usd": 1.0}}
        self.assertIn("$0.8000 of $1.0000", _near_in_flight(usd, {"agent:initech:a:day": [0.3, 0]}, 0.1, 0))
