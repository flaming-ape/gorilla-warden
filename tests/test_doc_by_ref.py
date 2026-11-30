# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-015: a document sent by file id or URL is estimated at a fixed 25,000 tokens whatever its size,
and nothing learned its real size, so a stop-mode token limit reserved 25k for a 300k-token document request after
request. Now what an agent's requests with such documents were really billed scales the next ones' estimate (up
at once, down slowly; never below the fixed estimate). Still open: the very first requests, sent at once before
any answer, are estimated at the fixed size."""
from aiohttp import web

from gw.proxy import ENGINE
from tests.test_audit_money import Base

DOC = {"type": "document", "source": {"type": "file", "file_id": "file_big"}}


def doc_body(text="summarise it"):
    return {"model": "claude-sonnet-5-5", "max_tokens": 10,
            "messages": [{"role": "user", "content": [DOC, {"type": "text", "text": text}]}]}


class DocByRefTest(Base):
    def upstream_app(self):
        async def answer(request):
            b = await request.json()
            has_doc = any(isinstance(c, dict) and c.get("type") == "document"
                          for m in b["messages"] for c in (m["content"] if isinstance(m["content"], list) else []))
            return web.json_response({"id": "msg_1", "type": "message", "role": "assistant", "model": b["model"],
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 300000 if has_doc else 20, "output_tokens": 10}})
        app = web.Application()
        app.router.add_post("/v1/messages", answer)
        return app

    async def test_reservation_learns_the_documents_real_size(self):
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_hour": 1_000_000}})
        engine = self.app[ENGINE]
        reserved = []
        real = engine.adm.reserve

        async def spy(scopes, usd, tokens, *a, **k):
            reserved.append(tokens)
            return await real(scopes, usd, tokens, *a, **k)
        engine.adm.reserve = spy
        self.assertEqual((await self.send(doc_body())).status, 200)
        self.assertEqual((await self.send(doc_body("and again"))).status, 200)
        self.assertLess(reserved[0], 30000)                 # the first: the fixed estimate
        self.assertGreaterEqual(reserved[1], 290000)        # the next: about what the first was billed
        # three more at 300k each pass 1,000,000 by at most one request (it was 12x with the fixed estimate)
        statuses = [(await self.send(doc_body(f"turn {i}"))).status for i in range(4)]
        self.assertIn(429, statuses)
        logged = sum(r[0] + r[1] for r in self.rows("SELECT input, output FROM requests WHERE status = 200"))
        self.assertLessEqual(logged, 1_000_000 + 300_010)

    async def test_requests_without_documents_are_not_scaled(self):
        await self.start({"initech/a": {"on_limit": "block", "max_tokens_per_hour": 1_000_000}})
        await self.send(doc_body())
        engine = self.app[ENGINE]
        reserved = []
        real = engine.adm.reserve

        async def spy(scopes, usd, tokens, *a, **k):
            reserved.append(tokens)
            return await real(scopes, usd, tokens, *a, **k)
        engine.adm.reserve = spy
        from tests.test_audit_money import body
        self.assertEqual((await self.send(body(text="plain question"))).status, 200)
        self.assertLess(reserved[0], 1000)
