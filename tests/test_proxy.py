# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config
from gw.formats import SSEParser
from gw.proxy import STORE, make_app as proxy_app

KEY = "fake-proxytest-secret-123"


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestServer(fake_app())
        await self.fake.start_server()
        up = f"http://127.0.0.1:{self.fake.port}"
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "t.db")
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": up, "anthropic": up},
                            exact_cache=True, exact_cache_ttl_s=60, routing=True, cache_markers=True, trim=True,
                            loop_detect=True)
        cfg.agents = {"initech/a": config.AgentCfg(exact_cache="always"), "acme/a": config.AgentCfg(exact_cache="always")}
        self.app = proxy_app(cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.fake.close()

    async def post(self, path, body, clock=1000.0, tenant="initech"):
        r = await self.client.post(f"/t/{tenant}/team/a{path}", json=body,
                                   headers={"Authorization": f"Bearer {KEY}", "x-api-key": KEY,
                                            "X-Test-Clock": str(clock)})
        return r, (await r.read())

    def rows(self, sql):
        self.app[STORE].flush()
        return sqlite3.connect(self.db).execute(sql).fetchall()

    async def test_cache_is_per_tenant_and_expires(self):
        body = {"model": "gpt-5", "messages": [{"role": "user", "content": "hello"}]}
        await self.post("/v1/chat/completions", body, tenant="initech")
        r, _ = await self.post("/v1/chat/completions", body, tenant="initech")
        self.assertEqual(r.headers.get("X-GW-Cache"), "hit")
        r, _ = await self.post("/v1/chat/completions", body, tenant="acme")
        self.assertIsNone(r.headers.get("X-GW-Cache"))
        r, _ = await self.post("/v1/chat/completions", body, tenant="initech", clock=1000 + 61)
        self.assertIsNone(r.headers.get("X-GW-Cache"))

    async def test_cache_scoped_by_credential_and_beta_headers(self):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]}

        async def ask(key=KEY, **extra):
            r = await self.client.post("/t/initech/team/a/v1/messages", json=body,
                                       headers={"x-api-key": key, "X-Test-Clock": "1000", **extra})
            await r.read()
            return r.headers.get("X-GW-Cache")
        self.assertIsNone(await ask())
        self.assertEqual(await ask(), "hit")
        self.assertIsNone(await ask(key="fake-other-key-456"))       # another (or a revoked) key: no shared answer
        self.assertIsNone(await ask(**{"anthropic-beta": "output-128k-2025-02-19"}))   # changes what comes back
        body["messages"][0]["content"] = [{"type": "text", "text": "hi"}]
        self.assertIsNone(await ask())
        body["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
        self.assertEqual(await ask(), "hit")                             # a cache hint doesn't change the question

    async def test_no_auth_in_db_and_usage_chunk_stripped(self):
        body = {"model": "gpt-5", "stream": True, "messages": [{"role": "user", "content": "x"}]}
        r, raw = await self.post("/v1/chat/completions", body, tenant="t2")
        datas = [d for _, d in SSEParser().feed(raw)]
        self.assertEqual(datas[-1], "[DONE]")
        self.assertFalse(any('"usage"' in d for d in datas[:-1]))
        self.assertGreater(self.rows("SELECT output FROM requests")[0][0], 0)
        with open(self.db, "rb") as f:
            self.assertNotIn(KEY.encode(), f.read())

    async def test_routing_not_applied_without_opt_in(self):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "x"}]}
        r, data = await self.post("/v1/messages", body, tenant="nobody")
        self.assertEqual(json.loads(data)["model"], "claude-sonnet-5-5")

    def test_nonlocal_upstream_refused(self):
        with self.assertRaises(ValueError):
            config.Config(upstreams={"openai": "https://api.openai.com", "anthropic": "x"}).check()


if __name__ == "__main__":
    unittest.main()


class DeepHealthTest(unittest.IsolatedAsyncioTestCase):
    """/healthz?deep=1, the updater's check of a new version: database readable and every stored key decrypts."""

    async def asyncSetUp(self):
        from gw.proxy import REGISTRY
        self.dir = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(self.dir, "t.db"), test_mode=True)
        self.app = proxy_app(cfg)
        self.reg = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def get(self, q=""):
        r = await self.client.get("/healthz" + q)
        return r.status, await r.json()

    async def test_plain_and_deep_ok(self):
        self.reg.add_connection("k", "api", "anthropic", api_key=KEY)
        self.assertEqual(await self.get(), (200, {"ok": True}))
        status, body = await self.get("?deep=1")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "checks": {"usage_log": True, "agents": True, "keys": True}})
        self.assertNotIn(KEY, json.dumps(body))

    async def test_key_that_cant_be_decrypted(self):
        cid = self.reg.add_connection("k", "api", "anthropic", api_key=KEY)
        self.reg.db.execute("UPDATE connections SET secret=? WHERE id=?", (b"not-a-fernet-token", cid))
        self.reg.db.commit()
        self.assertEqual((await self.get())[0], 200)      # the plain check doesn't look
        status, body = await self.get("?deep=1")
        self.assertEqual(status, 503)
        self.assertFalse(body["ok"])
        self.assertEqual(body["checks"]["keys"], "1 stored key(s) can't be decrypted")

    async def test_unreadable_usage_log(self):
        from gw.proxy import STORE as S
        self.app[S].db.execute("ALTER TABLE requests RENAME TO requests_gone")
        status, body = await self.get("?deep=1")
        self.assertEqual(status, 503)
        self.assertEqual(body["checks"]["usage_log"], "OperationalError")
