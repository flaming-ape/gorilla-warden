"""A handler cancelled while its request waits in the admission queue leaves the queue (fair-share review,
2026-10-07). Before, the admit task stayed queued, was granted later and never settled."""
import asyncio
import os
import shutil
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, make_app as proxy_app


async def provider(r):
    b = await r.json()
    return web.json_response({"id": "c", "object": "chat.completion", "model": b["model"],
                              "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                           "finish_reason": "stop"}],
                              "usage": {"prompt_tokens": 5, "completion_tokens": 1}})


class QueuedHangupTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_handler_cancels_its_queued_admit(self):
        app = web.Application()
        app.router.add_post("/v1/chat/completions", provider)
        up = TestServer(app)
        await up.start_server()
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        cfg = config.Config(db=os.path.join(d, "t.db"), test_mode=True,
                            upstreams={"openai": f"http://127.0.0.1:{up.port}"},
                            agents={"initech/a": config.AgentCfg(on_limit="block", max_usd_per_day=100.0)})
        client = TestClient(TestServer(proxy_app(cfg)))     # TestServer cancels handlers on hang-up
        await client.start_server()
        try:
            eng = client.server.app[ENGINE]
            cancelled, entered = asyncio.Event(), asyncio.Event()

            async def queued(*a, **k):
                entered.set()
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            eng.adm.admit = queued
            body = {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]}
            for hang_up_after in (0.3, 0.02):         # after the first 0.1 s wait, and during it
                cancelled.clear()
                entered.clear()
                t = asyncio.ensure_future(client.post("/t/initech/team/a/v1/chat/completions",
                                                      headers={"Authorization": "Bearer fake-q-1"}, json=body))
                await asyncio.wait_for(entered.wait(), 2.0)
                await asyncio.sleep(hang_up_after)
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
                await asyncio.wait_for(cancelled.wait(), 2.0)
        finally:
            await client.close()
            await up.close()
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
