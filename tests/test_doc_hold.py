# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-015, first burst (measured Nov 11): a stop-mode $1 limit, 20 requests sent at once with the same
900k-token document by file id, each reserved at the fixed 25k estimate: $34.20 spent (34x the limit). Now the first
request sizes the document and the agent's others sending it wait for its answer, then reserve at the billed size:
the overshoot is at most that one request's document."""
import asyncio
from unittest import mock

from aiohttp import web

from gw.pricing import price_of
from gw.proxy import ENGINE
from tests.test_audit_money import Base
from tests.test_upstream_errors import ProductionServer

DOC_TOKENS = 900_000
DOC_USD = DOC_TOKENS * price_of("claude-sonnet-5-5").input / 1e6     # one request's document: $1.80


def doc(file_id="file_big"):
    return {"type": "document", "source": {"type": "file", "file_id": file_id}}


def body(text="summarise it", file_id="file_big"):
    return {"model": "claude-sonnet-5-5", "max_tokens": 10,
            "messages": [{"role": "user", "content": [doc(file_id), {"type": "text", "text": text}]}]}


class Upstream(Base):
    """An Anthropic stand-in answering after 0.3 s: 900k input tokens for a request with a document."""
    fail_first = False

    def upstream_app(self):
        self.calls = 0

        async def answer(request):
            b = await request.json()
            self.calls += 1
            n = self.calls
            await asyncio.sleep(0.3)
            if self.fail_first and n == 1:
                return web.json_response({"type": "error", "error": {"type": "overloaded_error",
                                                                     "message": "busy"}}, status=529)
            has_doc = any(isinstance(c, dict) and c.get("type") == "document"
                          for m in b["messages"] for c in (m["content"] if isinstance(m["content"], list) else []))
            return web.json_response({"id": f"msg_{n}", "type": "message", "role": "assistant", "model": b["model"],
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": DOC_TOKENS if has_doc else 20, "output_tokens": 10}})
        app = web.Application()
        app.router.add_post("/v1/messages", answer)
        return app

    async def burst(self, n, **kw):
        return await asyncio.gather(*[self.send(body(f"turn {i}", **kw)) for i in range(n)])

    def spent(self):
        return sum(r[0] for r in self.rows("SELECT cost_usd FROM requests WHERE status = 200"))


class DocHoldTest(Upstream):

    async def test_burst_with_one_document_passes_the_limit_by_one_document_at_most(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 1.0}})
        rs = await self.burst(20)
        self.assertEqual(sum(r.status == 200 for r in rs), 1)
        self.assertLessEqual(self.spent(), 1.0 + DOC_USD + 0.01)    # was 34x the limit
        self.assertEqual(self.calls, 1)
        rules = [r[0] for r in self.rows("SELECT rules FROM requests WHERE status != 200")]
        self.assertTrue(rules and all("doc_hold" in x for x in rules))
        self.assertTrue(all("queued:" in x for x in rules))   # a deliberate wait: out of Warden's own time
        self.assertFalse(self.app[ENGINE].doc_probes)

    async def test_held_requests_go_on_at_the_billed_size_when_it_fits(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 10.0}})
        engine = self.app[ENGINE]
        reserved = []
        real = engine.adm.reserve

        async def spy(scopes, usd, tokens, *a, **k):
            reserved.append(tokens)
            return await real(scopes, usd, tokens, *a, **k)
        engine.adm.reserve = spy
        rs = await self.burst(8)
        # $10 holds five 900k documents ($1.80 each); the rest are refused, not sent. Four when the first's row is
        # still being committed as the others reserve (its cost counted logged and held for that moment: the known
        # momentary double count, on the safe side)
        self.assertIn(sum(r.status == 200 for r in rs), (4, 5))
        self.assertLessEqual(self.spent(), 10.0)
        self.assertLess(min(reserved), 30000)                  # the first: the fixed estimate
        self.assertEqual(sum(t >= 800_000 for t in reserved), len(reserved) - 1)   # the others: the billed size

    async def test_different_documents_are_not_held_behind_each_other(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 100.0}})
        rs = await asyncio.gather(*[self.send(body(f"t{i}", file_id=f"file_{i}")) for i in range(4)])
        self.assertTrue(all(r.status == 200 for r in rs))
        self.assertFalse(any("doc_hold" in r[0] for r in self.rows("SELECT rules FROM requests")))

    async def test_warn_mode_agent_is_never_held(self):
        await self.start({"initech/a": {"on_limit": "warn", "max_usd_per_hour": 1.0}})
        rs = await self.burst(5)
        self.assertTrue(all(r.status == 200 for r in rs))
        self.assertEqual(self.calls, 5)
        self.assertFalse(any("doc_hold" in r[0] for r in self.rows("SELECT rules FROM requests")))

    async def test_known_document_is_not_held_again(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 100.0}})
        self.assertEqual((await self.send(body("first"))).status, 200)
        rs = await self.burst(3)
        self.assertTrue(all(r.status == 200 for r in rs))
        self.assertFalse(any("doc_hold" in r[0] for r in self.rows("SELECT rules FROM requests")))


class DocHoldFailedProbeTest(Upstream):
    fail_first = True

    async def test_the_next_held_request_sizes_it_when_the_first_fails(self):
        await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 1.0}})
        rs = await self.burst(6)
        self.assertEqual(sum(r.status == 200 for r in rs), 1)
        self.assertEqual(self.calls, 2)
        self.assertLessEqual(self.spent(), 1.0 + DOC_USD + 0.01)
        self.assertFalse(self.app[ENGINE].doc_probes)


class DocHoldHangUpTest(Upstream):
    async def test_agent_hanging_up_while_held_is_logged_and_not_sent(self):
        # served as gw.app does (no handler cancellation): the hold itself must notice the hang-up
        with mock.patch("tests.test_audit_money.TestServer", ProductionServer):
            await self.start({"initech/a": {"on_limit": "block", "max_usd_per_hour": 100.0}})
        first = asyncio.ensure_future(self.send(body("first")))
        await asyncio.sleep(0.1)
        second = asyncio.ensure_future(self.send(body("second")))
        await asyncio.sleep(0.1)
        second.cancel()          # the agent gives up while held behind the first
        self.assertEqual((await first).status, 200)
        for _ in range(40):
            rows = self.rows("SELECT status, error FROM requests")
            if len(rows) == 2:
                break
            await asyncio.sleep(0.05)
        self.assertIn((499, "agent closed the connection while held in the queue"), rows)
        self.assertEqual(self.calls, 1)
