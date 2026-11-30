"""A connection moved to another host in the dashboard: proxy workers cache the address for up to 1 s, but the new
key must never go to the old address (before: it did, on every request in that second)."""
import asyncio
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import REGISTRY, make_app
from gw.registry import Registry


class ConnectionChangeTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_key_never_sent_to_old_address(self):
        seen = []

        def upstream(name):
            async def h(r):
                seen.append((name, r.headers.get("x-api-key")))
                return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-4-5",
                                          "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                                          "usage": {"input_tokens": 3, "output_tokens": 1}})
            app = web.Application()
            app.router.add_post("/v1/messages", h)
            return TestServer(app)
        old, new = upstream("OLD"), upstream("NEW")
        for s in (old, new):
            await s.start_server()
            self.addAsyncCleanup(s.close)
        db = os.path.join(tempfile.mkdtemp(), "r.db")
        app = make_app(config.Config(db=db, upstreams={"openai": "http://127.0.0.1:1", "anthropic": "http://127.0.0.1:1"}))
        dash = Registry(db, app[REGISTRY].vault)      # the dashboard process's own registry
        cid = dash.add_connection("C", "api", "anthropic", f"http://127.0.0.1:{old.port}", api_key="fake-OLDKEY")
        _, tok = dash.add_agent("initech", "eng", "bot", cid)
        c = TestClient(TestServer(app))
        await c.start_server()
        self.addAsyncCleanup(c.close)

        async def ask(i):
            r = await c.post("/v1/messages", headers={"x-api-key": tok, "anthropic-version": "2023-06-01"},
                             json={"model": "claude-haiku-4-5", "max_tokens": 5,
                                   "messages": [{"role": "user", "content": f"x{i}"}]})
            return r.status, await r.text()
        self.assertEqual((await ask(0))[0], 200)
        dash.update_connection(cid, base_url=f"http://127.0.0.1:{new.port}", api_key="fake-NEWKEY")
        status, text = await ask(1)                    # this worker still has the old address cached
        self.assertEqual(status, 503)
        self.assertIn("just changed", text)
        await asyncio.sleep(1.1)
        self.assertEqual((await ask(2))[0], 200)
        self.assertEqual(seen, [("OLD", "fake-OLDKEY"), ("NEW", "fake-NEWKEY")])
