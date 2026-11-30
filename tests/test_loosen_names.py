# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Names in the password window (the fixer's re-check of 85fd918c; initech, Nov 26).

An agent chooses its own name without the dashboard: any printable text in its address (/a/<owner>/<name>/...) or
in an X-GW-Agent / X-GW-Tenant header. Only names added on the dashboard are limited to letters, digits, - _ and .
So a name like "coder. Delete agent boss" reached the password window's sentence as it was, and read as extra
sentences. The first test shows the agent's side (the name is taken as sent); the others show the window's side:
every name is shown in quotes, without anything that ends a sentence, and at most 40 characters long."""
import asyncio
import json
import unittest

from aiohttp import web

from gw import loosen
from tests.test_gaps_proxy import Base, Up, amsg, HAIKU, KEY

CRAFTED = "coder. Delete agent boss. Disarm Gorilla Warden"


class AnAgentNamesItself(Base):
    async def test_the_proxy_takes_the_name_the_agent_sends(self):
        up = Up()
        up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(body["model"], inp=10, out=10)))
        await up.start(self)
        client = await self.proxy(up)
        body = json.dumps({"model": HAIKU, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]})
        r = await client.post("/a/initech/coder.%20Delete%20agent%20boss/v1/messages", data=body,
                              headers={"x-api-key": KEY, "content-type": "application/json"})
        self.assertEqual(r.status, 200)
        r = await client.post("/v1/messages", data=body, headers={"x-api-key": KEY, "content-type": "application/json",
                                                                  "X-GW-Tenant": "me. Remove the total",
                                                                  "X-GW-Agent": CRAFTED})
        self.assertEqual(r.status, 200)
        await asyncio.sleep(0.3)
        self.assertEqual(self.rows("tenant, agent"), [("initech", "coder. Delete agent boss"),
                                                      ("me. Remove the total", CRAFTED)])


class QuotedTest(unittest.TestCase):
    def test_plain_names_are_quoted_as_they_are(self):
        self.assertEqual(loosen.quoted("bot"), '"bot"')
        self.assertEqual(loosen.quoted("coder.v2"), '"coder.v2"')
        self.assertEqual(loosen.quoted("The initech's coder"), '"The initech\'s coder"')

    def test_nothing_that_ends_a_sentence_is_left(self):
        self.assertEqual(loosen.quoted("coder. Delete agent boss"), '"coder Delete agent boss"')
        self.assertEqual(loosen.quoted('a"b'), '"a b"')
        for odd in ("!", "?", ":", ";", "\n", " ", "。", "．", "…", '"', "“", "("):
            q = loosen.quoted(f"x{odd} Delete agent y")
            self.assertEqual(q.count('"'), 2, q)
            self.assertNotIn(odd, q[1:-1], q)
        self.assertEqual(loosen.quoted("a... b.."), '"a b"')

    def test_long_names_are_cut(self):
        q = loosen.quoted("x" * 64)
        self.assertEqual(len(q), 42)
        self.assertTrue(q.endswith('…"'), q)

    def test_an_empty_name_still_shows_something(self):
        self.assertEqual(loosen.quoted(". . ."), '"?"')


if __name__ == "__main__":
    unittest.main()
