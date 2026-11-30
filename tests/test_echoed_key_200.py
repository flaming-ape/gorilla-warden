"""The stored provider key is hidden in every answer, not only errors (audit F-004): a 200 JSON answer with an
error and usage, an error event inside a 200 stream, an ordinary streamed or JSON answer, and pass-through 200s
(the key split across two reads too) passed an echoed key on to an agent that only has its gw- token."""
import asyncio
import json
import os
import random
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import REGISTRY, STORE, KeyHider, hide_stored_key, make_app

KEY = "fake-stored-key-0123456789abcdef"


class KeyHiderTest(unittest.TestCase):
    def test_split_anywhere(self):
        auth = {"Authorization": f"Bearer {KEY}"}
        body = (b"x" * 50 + KEY.encode() + b"y" * 7 + KEY.encode() + b"z" * 3) * 3
        want = hide_stored_key(body, auth)
        self.assertNotIn(KEY.encode(), want)
        rnd = random.Random(7)
        for _ in range(300):
            h, out, i = KeyHider(auth), [], 0
            while i < len(body):
                n = rnd.randint(1, 40)
                out.append(h.feed(body[i:i + n]))
                i += n
            out.append(h.flush())
            self.assertEqual(b"".join(out), want)

    def test_nothing_held_back_unless_it_could_be_a_key(self):
        """A streamed pass-through answer's last event in a read goes out with that read, not with the next one."""
        h = KeyHider({"Authorization": f"Bearer {KEY}"})
        ev = b'data: {"choices": [{"text": "hi"}]}\n\n'
        self.assertEqual(h.feed(ev), ev)
        self.assertEqual(h.feed(b"abc fake-st"), b"abc ")   # could be the key's start: held
        self.assertEqual(h.feed(b"op"), b"fake-stop")        # wasn't
        self.assertEqual(h.flush(), b"")

    def test_no_stored_key_passes_through_untouched(self):
        h = KeyHider({})
        self.assertEqual(h.feed(b"abc"), b"abc")
        self.assertEqual(h.flush(), b"")
        h = KeyHider({"x-api-key": "short"})   # under 8 characters: never treated as a key
        self.assertEqual(h.feed(b"short"), b"short")


def _cred(request):
    return request.headers.get("x-api-key") or request.headers.get("Authorization", "")[7:]


class EchoIn200Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def chat(request):
            body = await request.json()
            k, mode = _cred(request), body.get("model", "")
            if mode == "err200usage":
                return web.json_response({"error": {"message": f"key {k} problem"},
                                          "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5}})
            if body.get("stream"):
                sr = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
                await sr.prepare(request)
                c = {"id": "x", "object": "chat.completion.chunk", "model": "gpt-4o-mini",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": f"you sent {k}"}}]}
                await sr.write(f"data: {json.dumps(c)}\n\n".encode())
                e = {"error": {"message": f"Incorrect API key provided: {k}.", "type": "invalid_request_error"}}
                if mode == "streamerr":
                    await sr.write(f"data: {json.dumps(e)}\n\n".encode())
                await sr.write(b"data: [DONE]\n\n")
                await sr.write_eof()
                return sr
            return web.json_response({"id": "x", "object": "chat.completion", "model": "gpt-4o-mini",
                                      "choices": [{"index": 0, "message": {"role": "assistant", "content": f"you sent {k}"},
                                                   "finish_reason": "stop"}],
                                      "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}})

        async def models(request):   # pass-through, the key split across two writes
            k = _cred(request).encode()
            sr = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
            await sr.prepare(request)
            await sr.write(b'{"object": "list", "data": [], "note": "' + b"p" * 70000 + k[:9])
            await sr.drain()
            await asyncio.sleep(0.05)
            await sr.write(k[9:] + b'"}')
            await sr.write_eof()
            return sr

        a = web.Application()
        a.router.add_post("/v1/chat/completions", chat)
        a.router.add_get("/v1/models", models)
        up = TestServer(a, host="127.0.0.1")
        await up.start_server()
        self.addAsyncCleanup(up.close)
        url = f"http://127.0.0.1:{up.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.app = make_app(config.Config(db=os.path.join(d.name, "p.db"), test_mode=True, upstreams={"openai": url}))
        reg = self.app[REGISTRY]
        cid = reg.add_connection("openai", "api", "openai", url, api_key=KEY)
        self.tok = reg.add_agent("initech", "eng", "bot", cid)[1]
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def test_key_never_reaches_the_agent_or_the_database(self):
        hdrs = {"Authorization": f"Bearer {self.tok}"}
        msg = {"max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
        calls = [("POST", "/v1/chat/completions", {**msg, "model": "err200usage"}),
                 ("POST", "/v1/chat/completions", {**msg, "model": "streamerr", "stream": True}),
                 ("POST", "/v1/chat/completions", {**msg, "model": "gpt-4o-mini", "stream": True}),
                 ("POST", "/v1/chat/completions", {**msg, "model": "gpt-4o-mini"}),
                 ("POST", "/v1/chat/completions", {**msg, "model": "gpt-4o-mini"}),   # again: from the cache
                 ("GET", "/v1/models", None)]
        for method, path, body in calls:
            r = await self.c.request(method, path, json=body, headers=hdrs)
            text = await r.text()
            self.assertEqual(r.status, 200, (path, body))
            self.assertNotIn(KEY, text, (path, body))
            self.assertIn("[hidden]", text, (path, body))
        self.app[STORE].flush()
        db = self.app[STORE].db
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for row in db.execute(f"SELECT * FROM {table}").fetchall():
                self.assertFalse(any(isinstance(v, (str, bytes)) and KEY in (v if isinstance(v, str) else v.decode("utf-8", "replace"))
                                     for v in row), table)


if __name__ == "__main__":
    unittest.main()
