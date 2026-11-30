"""Header and body text that isn't valid UTF-8 must not hide spend from the limits or give a 500."""
import asyncio
import json
import unittest

from aiohttp import web

from gw import config
from tests.test_gaps_proxy import Base, Up, amsg, KEY, HAIKU


async def raw_post(port, path, body: bytes, extra: bytes):
    """aiohttp's client won't send a non-UTF-8 header byte, so this speaks HTTP itself."""
    rd, wr = await asyncio.open_connection("127.0.0.1", port)
    head = (f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nx-api-key: {KEY}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n").encode() + extra + b"\r\n"
    wr.write(head + body)
    await wr.drain()
    out = await rd.read()
    wr.close()
    return int(out.split(b" ", 2)[1])


class OddText(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.up = Up()
        self.up.handler = lambda req, body: asyncio.sleep(0, web.json_response(amsg(body["model"], inp=1000, out=1000)))
        await self.up.start(self)

    def body(self, model=HAIKU):
        return json.dumps({"model": model, "max_tokens": 5,
                           "messages": [{"role": "user", "content": "x"}]}).encode()

    async def test_odd_job_byte_counts_toward_day_budget(self):
        client = await self.proxy(self.up, agents={"initech/a": config.AgentCfg(on_limit="block", max_usd_per_day=0.002)})
        codes = [await raw_post(client.server.port, "/t/initech/team/a/v1/messages", self.body(), b"X-GW-Job: j\xff1\r\n")
                 for _ in range(3)]
        self.assertEqual(codes[0], 200)
        self.assertIn(429, codes[1:])
        await asyncio.sleep(0.3)
        self.assertTrue(self.rows("job"))

    async def test_odd_job_byte_with_job_cap_is_answered_and_logged(self):
        client = await self.proxy(self.up, agents={"initech/a": config.AgentCfg(on_limit="block", max_job_cost_usd=1.0)})
        code = await raw_post(client.server.port, "/t/initech/team/a/v1/messages", self.body(), b"X-GW-Job: j\xff1\r\n")
        self.assertEqual(code, 200)
        await asyncio.sleep(0.3)
        self.assertEqual(self.rows("job"), [("j?1",)])

    async def test_odd_tenant_header_and_lone_surrogate_model(self):
        client = await self.proxy(self.up)
        code = await raw_post(client.server.port, "/v1/messages", self.body(), b"X-GW-Tenant: t\xfe\r\n")
        self.assertEqual(code, 200)
        code = await raw_post(client.server.port, "/v1/messages", b'{"model": "claude-haiku-4-5\\ud800", '
                              b'"max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}', b"")
        self.assertEqual(code, 400)
        await asyncio.sleep(0.3)
        # the refused one is logged too, as a bad request (audit F-010; it used to leave no row)
        self.assertEqual(self.rows("tenant"), [("t?",), ("default",)])

    async def test_control_and_invisible_characters_in_names_dont_reach_the_log(self):
        """An agent picks its own name: an escape sequence (rewrites the terminal gw.report prints to), a
        right-to-left override (turns its alerts around) or a zero-width space ("coder\\u200b" looked like
        "coder") must not reach the log, the dashboard or the alerts as is. Control characters show as "?";
        invisible format characters are dropped from names (since Nov 12, audit F-017: "coder\\u200b" is the
        agent "coder", not a new name "coder?" with its own allowance)."""
        client = await self.proxy(self.up)
        model = json.dumps(HAIKU + "\x1b[8m")
        body = b'{"model": %s, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}' % model.encode()
        code = await raw_post(client.server.port, "/a/initech/co%1B%5B8mder%E2%80%AE%E2%80%8B/v1/messages", body, b"")
        self.assertEqual(code, 200)
        await asyncio.sleep(0.3)
        self.assertEqual(self.rows("agent, orig_model"), [("co?[8mder", HAIKU + "?[8m")])

    async def test_lone_surrogates_in_content_and_tool_names(self):
        """Every rule (trim, loop stop, cache, markers) reads these; none may crash on them."""
        client = await self.proxy(self.up)
        body = (b'{"model": "%s", "max_tokens": 5, "tools": [{"name": "t\\udc80", "input_schema": {}}], '
                b'"system": "s\\ud800", "messages": [{"role": "user", "content": "x\\udfff"}, '
                b'{"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "t\\udc80", "input": {"a": "\\ud800"}}]}, '
                b'{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "r\\udc80"}]}]}') % HAIKU.encode()
        for _ in range(2):
            self.assertEqual(await raw_post(client.server.port, "/v1/messages", body, b""), 200)


if __name__ == "__main__":
    unittest.main()
