# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
""""Test connection" (gw/conntest.py) and the agent check the setup wizard polls. A stub upstream stands in
for the provider's model list; the frozen fake provider is not changed."""
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

H = {"X-GW-UI": "1"}
GOOD = "fake-good-key-1234"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ConnTestTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen_headers = []

        async def models(request):
            self.seen_headers.append(dict(request.headers))
            if request.headers.get("x-api-key") == GOOD and request.headers.get("anthropic-version"):
                return web.json_response({"data": [{"id": "m1"}, {"id": "m2"}]})
            if request.headers.get("Authorization") in (f"Bearer {GOOD}", None):
                if "x-api-key" not in request.headers:
                    return web.json_response({"object": "list", "data": [{"id": "llama"}]})
            return web.json_response({"error": "bad key"}, status=401)

        async def google_models(request):   # Google's native list: "models", one page at a time
            if request.headers.get("x-goog-api-key") == GOOD:
                return web.json_response({"models": [{"name": "models/gemini-2.5-flash"}] * 50,
                                          "nextPageToken": "page2"})
            return web.json_response({"error": {"code": 400, "message": "API key not valid"}}, status=400)

        up = web.Application()
        up.router.add_get("/v1/models", models)
        up.router.add_get("/v1beta/models", google_models)
        up.router.add_get("/v1beta/openai/models", models)
        self.up = TestServer(up, host="127.0.0.1")
        await self.up.start_server()
        self.base = f"http://127.0.0.1:{self.up.port}"

        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

    async def asyncTearDown(self):
        await self.c.close()
        await self.up.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, H)

    async def conn(self, **kw) -> int:
        st, r = await self.j("POST", "/api/connections", {"kind": "api", "name": kw.pop("name", "c"), **kw})
        self.assertEqual(st, 200, r)
        return r["id"]

    async def probe(self, cid) -> dict:
        st, r = await self.j("POST", f"/api/connections/{cid}/test", {})
        self.assertEqual(st, 200, r)
        self.assertNotIn(GOOD, json.dumps(r))
        return r

    async def test_good_key(self):
        cid = await self.conn(provider="anthropic", base_url=self.base, api_key=GOOD)
        r = await self.probe(cid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["models"], 2)
        self.assertIn("The key works", r["message"])

    async def test_google_native_list_is_counted(self):
        # Google lists models under "models", 50 to a page: counted, and "50+" while there's a next page
        cid = await self.conn(provider="google", base_url=self.base, api_key=GOOD)
        r = await self.probe(cid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["models"], 50)
        self.assertIn("The key works. 50+ models available.", r["message"])

    async def test_stored_key_does_not_follow_a_new_host(self):
        # re-pointing a connection at another host, then pressing Test, would send the stored key there
        cid = await self.conn(provider="anthropic", base_url=self.base, api_key=GOOD)
        other = f"http://127.0.0.1:{free_port()}"
        st, r = await self.j("PATCH", f"/api/connections/{cid}", {"base_url": other})
        self.assertEqual(st, 400)
        self.assertIn("API key entered again", r["error"])
        st, r = await self.j("PATCH", f"/api/connections/{cid}", {"base_url": self.base + "/"})   # same host: fine
        self.assertEqual(st, 200, r)
        st, r = await self.j("PATCH", f"/api/connections/{cid}", {"base_url": other, "api_key": "fake-new-key-1"})
        self.assertEqual(st, 200, r)

    async def test_redirect_not_followed_with_key(self):
        got = []

        async def catch(request):
            got.append(dict(request.headers))
            return web.json_response({"data": []})
        sink = web.Application()
        sink.router.add_get("/v1/models", catch)
        sink_srv = TestServer(sink, host="localhost")
        await sink_srv.start_server()
        self.addAsyncCleanup(sink_srv.close)

        async def bounce(request):
            raise web.HTTPTemporaryRedirect(f"http://localhost:{sink_srv.port}/v1/models")
        hop = web.Application()
        hop.router.add_get("/v1/models", bounce)
        hop_srv = TestServer(hop, host="127.0.0.1")
        await hop_srv.start_server()
        self.addAsyncCleanup(hop_srv.close)
        cid = await self.conn(provider="anthropic", base_url=f"http://127.0.0.1:{hop_srv.port}", api_key=GOOD)
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertEqual(got, [])

    async def test_endless_answer_is_not_buffered(self):
        """Before: the whole answer was read into memory (about 9 GB in 5 s from a local server streaming forever)."""
        async def endless(request):
            resp = web.StreamResponse()
            await resp.prepare(request)
            await resp.write(b"[")
            for _ in range(200):          # 12.8 MB, well past the 1 MB cap
                await resp.write(b"1," * 32768)
            await resp.write(b"1]")
            return resp
        app = web.Application()
        app.router.add_get("/v1/models", endless)
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        cid = await self.conn(provider="anthropic", base_url=f"http://127.0.0.1:{srv.port}", api_key=GOOD)
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertIn("unexpected", r["message"])

    async def test_deeply_nested_answer_is_a_plain_result(self):
        """Before: 200k '[' made json.loads raise RecursionError, which escaped the check: a 500 instead of a message."""
        app = web.Application()
        app.router.add_get("/v1/models", lambda r: web.Response(body=b"[" * 200000, content_type="application/json"))
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        cid = await self.conn(provider="openai_compatible", base_url=f"http://127.0.0.1:{srv.port}")
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertIn("unexpected", r["message"])

    async def test_key_with_a_line_break(self):
        """A key pasted across a line wrap: before, it was saved, and the test blamed the address (aiohttp refused the
        header before anything was sent). Now saving refuses it; one saved earlier gets a message about the key."""
        st, r = await self.j("POST", "/api/connections", {"kind": "api", "name": "c", "provider": "anthropic",
                                                           "base_url": self.base, "api_key": "fake-abc\ndef"})
        self.assertEqual(st, 400)
        self.assertIn("one line", r["error"])
        cid = await self.conn(provider="anthropic", base_url=self.base, api_key=GOOD)
        st, r = await self.j("PATCH", f"/api/connections/{cid}", {"api_key": "fake-abc def"})
        self.assertEqual(st, 400)
        self.assertIn("one line", r["error"])
        self.reg.db.execute("UPDATE connections SET secret=? WHERE id=?", (self.reg.vault.encrypt("fake-abc\ndef"), cid))
        self.reg.db.commit()
        n = len(self.seen_headers)
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertIn("paste the key again on one line", r["message"])
        self.assertEqual(len(self.seen_headers), n)

    async def test_wrong_key(self):
        cid = await self.conn(provider="anthropic", base_url=self.base, api_key="fake-wrong-key-9999")
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)
        self.assertIn("rejected the API key", r["message"])

    async def test_tls_failure_is_named(self):
        cid = await self.conn(provider="openai_compatible", base_url=self.base.replace("http://", "https://"))
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertIn("secure connection", r["message"])
        self.assertIn("TLS", r["advanced"])

    async def test_keyless_local_server(self):
        cid = await self.conn(provider="openai_compatible", base_url=self.base)
        r = await self.probe(cid)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("Authorization", self.seen_headers[-1])

    async def test_address_with_v1_suffix_works(self):
        # it failed with a "without /v1" hint; the /v1 is now dropped when the connection is saved
        cid = await self.conn(provider="openai_compatible", base_url=self.base + "/v1")
        r = await self.probe(cid)
        self.assertTrue(r["ok"], r)

    async def test_address_with_its_own_version(self):
        # Gemini's OpenAI-compatible address: its model list is .../v1beta/openai/models, not .../openai/v1/models
        cid = await self.conn(provider="openai_compatible", base_url=self.base + "/v1beta/openai")
        r = await self.probe(cid)
        self.assertTrue(r["ok"], r)

    async def test_nothing_listening(self):
        cid = await self.conn(provider="openai_compatible", base_url=f"http://127.0.0.1:{free_port()}")
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertIn("Is the model server running", r["message"])

    async def test_real_provider_refused_unless_allowed(self):
        cid = await self.conn(provider="openai", api_key="fake-x")      # https://api.openai.com
        r = await self.probe(cid)
        self.assertFalse(r["ok"])
        self.assertNotIn("allow_nonlocal", r["message"])     # plain words; the setting on the Advanced line (Nov 18)
        self.assertIn("settings file", r["message"])
        self.assertIn("allow_nonlocal", r["advanced"])
        self.assertEqual(self.seen_headers, [])

    async def test_subscription_is_explained_not_called(self):
        self.cfg.allow_subscriptions = True
        cid = await self.conn(kind="subscription", provider="anthropic", plan="Max")
        r = await self.probe(cid)
        self.assertIsNone(r["ok"])
        self.assertIn("Run the agent once", r["message"])

    async def test_address_probe_for_an_agent_without_a_key(self):
        """The wizard's skip path (the initech's Sandbox test, #5): 'Test the address' sends a free token count through
        the agent's own address with no key; the provider asking for a key means the route works."""
        answer = {}

        async def count(request):
            self.assertNotIn("x-api-key", request.headers)
            return web.json_response({"error": {"message": answer["msg"]}}, status=answer["status"])

        px = web.Application()
        px.router.add_post("/a/initech/bot/v1/messages/count_tokens", count)
        srv = TestServer(px, host="127.0.0.1")
        await srv.start_server()
        try:
            self.cfg.port = srv.port
            st, a = await self.j("POST", "/api/agents", {"tenant": "initech", "team": "t", "name": "bot"})
            answer.update(status=401, msg="x-api-key header is required")
            st, r = await self.j("POST", f"/api/agents/{a['id']}/probe")
            self.assertTrue(r["ok"], r)
            self.assertIn("The address works", r["message"])
            answer.update(status=403, msg="Gorilla Warden can't add agent bot: ...")
            st, r = await self.j("POST", f"/api/agents/{a['id']}/probe")
            self.assertFalse(r["ok"], r)
            self.assertIn("HTTP 403", r["message"])
        finally:
            await srv.close()
        self.cfg.port = free_port()
        st, r = await self.j("POST", f"/api/agents/{a['id']}/probe")
        self.assertFalse(r["ok"])
        self.assertIn("didn't reach Gorilla Warden", r["message"])

    async def test_agent_check(self):
        st, a = await self.j("POST", "/api/agents", {"tenant": "initech", "team": "t", "name": "bot"})
        st, r = await self.j("GET", f"/api/agents/{a['id']}/check")
        self.assertFalse(r["seen"])
        db = sqlite3.connect(self.cfg.db)
        now = time.time()
        db.execute("INSERT INTO requests(ts, tenant, team, agent, model, status) VALUES(?,?,?,?,?,?)",
                   (now - 100, "initech", "t", "bot", "m-old", 200))
        db.execute("INSERT INTO requests(ts, tenant, team, agent, model, status) VALUES(?,?,?,?,?,?)",
                   (now, "initech", "t", "bot", "-", 404))          # pass-through probe, not a model request
        db.commit()
        st, r = await self.j("GET", f"/api/agents/{a['id']}/check")
        self.assertTrue(r["seen"] and r["ok"], r)
        self.assertIn("m-old", r["message"])
        st, r = await self.j("GET", f"/api/agents/{a['id']}/check?since={now - 50}")
        self.assertFalse(r["seen"])
        db.execute("INSERT INTO requests(ts, tenant, team, agent, model, status, error) VALUES(?,?,?,?,?,?,?)",
                   (now + 1, "initech", "t", "bot", "m-new", 401, "invalid x"))
        db.commit()
        st, r = await self.j("GET", f"/api/agents/{a['id']}/check?since={now - 50}")
        self.assertTrue(r["seen"])
        self.assertFalse(r["ok"])
        self.assertNotIn("HTTP", r["message"])            # plain English (the initech's 0.6.3 install check, note a)
        self.assertIn("refused the API key", r["message"])
        db.execute("INSERT INTO requests(ts, tenant, team, agent, model, status, error) VALUES(?,?,?,?,?,?,?)",
                   (now + 2, "initech", "t", "bot", "m-new", 502, "upstream connection error: ClientConnectorError"))
        db.commit()
        st, r = await self.j("GET", f"/api/agents/{a['id']}/check?since={now - 50}")
        self.assertIn("couldn't connect to the provider", r["message"])
        self.assertNotIn("ClientConnectorError", r["message"])
        db.close()


if __name__ == "__main__":
    unittest.main()


class OpenModelListTest(unittest.IsolatedAsyncioTestCase):
    """OpenRouter's /api/v1/models (and Ollama's, vLLM's without --api-key) answer anyone: a 200 there doesn't
    show that the key works, so Test connection mustn't say it does."""

    async def asyncSetUp(self):
        async def models(request):
            return web.json_response({"object": "list", "data": [{"id": "m1"}]})
        up = web.Application()
        up.router.add_get("/api/v1/models", models)
        self.up = TestServer(up, host="127.0.0.1")
        await self.up.start_server()

    async def asyncTearDown(self):
        await self.up.close()

    async def test_keyless_connection_to_a_server_that_wants_a_key(self):
        """vLLM started with --api-key answers 401 to a keyless request: the connection has no key, so "rejected
        the API key ... check that the key is complete" sent the user looking for a key problem that isn't there."""
        from types import SimpleNamespace
        from gw import conntest
        locked = web.Application()
        locked.router.add_get("/v1/models", lambda r: web.json_response({"error": "unauthorized"}, status=401))
        srv = TestServer(locked, host="127.0.0.1")
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        conn = SimpleNamespace(kind="api", provider="openai_compatible", base_url=f"http://127.0.0.1:{srv.port}")
        r = await conntest.check(conn, None, allow_nonlocal=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 401)
        self.assertNotIn("rejected the API key", r["message"])
        self.assertIn("has none", r["message"])

    async def test_wrong_key_on_an_open_model_list_is_not_called_working(self):
        from types import SimpleNamespace
        from gw import conntest
        conn = SimpleNamespace(kind="api", provider="openai_compatible",
                               base_url=f"http://127.0.0.1:{self.up.port}/api")
        r = await conntest.check(conn, "fake-revoked-key-0000", allow_nonlocal=False)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("The key works", r["message"])
        self.assertIs(r.get("key_checked"), False)
        self.assertNotIn("fake-revoked-key-0000", json.dumps(r))
