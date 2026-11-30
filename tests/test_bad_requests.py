# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-010: a request refused before it could be read (not JSON, not an object, too deep, too large) was
answered but never logged, so a broken agent sending garbage in a loop showed up nowhere (request log, dashboard,
`gw.report --harm`), and a body over 64 MB got aiohttp's plain-text 413 instead of the provider's error shape."""
import json
import sqlite3
import unittest

from gw import harm
from gw.proxy import TOKEN_PREFIX
from tests import test_guard
from tests.test_guard import KEY
from tests.test_odd_answers import DEEP

HEAD = {"x-api-key": KEY, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}


class BadRequestLogTest(unittest.IsolatedAsyncioTestCase):
    start, asyncTearDown = test_guard.GuardTest.start, test_guard.GuardTest.asyncTearDown   # not its tests

    def rows(self, sql):
        self.app[test_guard.STORE].flush()
        db = sqlite3.connect(self.db)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    async def post(self, data, path="/t/initech/team/a/v1/messages", headers=HEAD):
        r = await self.client.post(path, data=data, headers=headers)
        return r.status, r.headers.get("Content-Type", ""), await r.read()

    async def test_each_refusal_is_answered_in_shape_and_logged_with_its_cause(self):
        await self.start({})
        cases = [(b"[1, 2]", 400), (b"{not json", 400), (b"", 400),
                 (('{"model": "claude-haiku-5-5", "messages": ' + DEEP + '}').encode(), 400)]
        for data, want in cases:
            status, ctype, body = await self.post(data)
            self.assertEqual(status, want, data[:20])
            self.assertTrue(ctype.startswith("application/json"))
            self.assertEqual(json.loads(body)["type"], "error")
        rows = self.rows("SELECT tenant, agent, model, status, rules, error, cost_usd FROM requests ORDER BY id")
        self.assertEqual(len(rows), len(cases))
        for (tenant, agent, model, status, rules, error, cost), (_, want) in zip(rows, cases):
            self.assertEqual((tenant, agent, model, status, rules, cost), ("initech", "a", "-", want, "bad_request", 0))
            self.assertTrue(error.startswith("bad request: "), error)
        self.assertIn("not valid JSON", rows[1][5])
        self.assertIn("nested too deeply", rows[3][5])

    async def test_over_64_mb_is_a_413_in_the_providers_shape_and_logged(self):
        await self.start({})
        status, ctype, body = await self.post(b'{"model": "' + b"x" * (65 * 1024 * 1024) + b'"}')
        self.assertEqual(status, 413)
        self.assertTrue(ctype.startswith("application/json"))
        err = json.loads(body)["error"]
        self.assertEqual(err["type"], "request_too_large")
        self.assertIn("64 MB", err["message"])
        self.assertEqual(self.rows("SELECT status, rules FROM requests"), [(413, "bad_request")])
        status, _, body = await self.post(b"x" * (65 * 1024 * 1024), path="/t/initech/team/a/v1/chat/completions",
                                          headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual((status, json.loads(body)["error"]["type"]), (413, "invalid_request_error"))

    async def test_an_unknown_agent_token_is_refused_and_not_logged(self):
        await self.start({})
        status, _, _ = await self.post(b"{not json", path="/v1/messages",
                                       headers={**HEAD, "x-api-key": TOKEN_PREFIX + "nope"})
        self.assertEqual(status, 400)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM requests"), [(0,)])

    async def test_harm_report_names_the_agents_own_requests(self):
        await self.start({})
        for _ in range(3):
            await self.post(b"{not json")
        self.rows("SELECT 1")       # flushed
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        text = "\n".join(harm.section(db, 0, 1e12))
        self.assertIn("refused 0; failed requests: the agent's own request: HTTP 400 x3", text)
        self.assertNotIn("Warden internal", text)
        self.assertIn("own time per forwarded request (0)", text)
