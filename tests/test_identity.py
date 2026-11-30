# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Who a request is counted as, and which limits it meets: batch jobs and other pass-through calls can't get past an
agent's policy, a registered name can't be dodged by a variant of it, job caps are per agent, the report shows the
limits the proxy applies, and a lowercase "bearer" agent token is still recognised (and never forwarded)."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, report
from gw.proxy import ENGINE, REGISTRY, make_app as proxy_app

KEY = "fake-stored-key-123"
CHAT = {"model": "claude-haiku-4-5", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}


class IdentityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def any_call(request):
            self.seen.append((request.method, request.path, dict(request.headers)))
            if request.path.endswith("/messages"):
                return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-4-5",
                                          "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                          "usage": {"input_tokens": 1000, "output_tokens": 10}})
            if request.path.endswith("/chat/completions"):
                return web.json_response({"id": "c", "object": "chat.completion", "model": "gpt-5", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 10}})
            return web.json_response({"id": "batch_1"})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", any_call)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"
        self.db = os.path.join(tempfile.mkdtemp(), "r.db")
        cfg = config.Config(db=self.db, test_mode=True, upstreams={"openai": self.up, "anthropic": self.up})
        self.app = proxy_app(cfg)
        self.reg = self.app[REGISTRY]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.cid = self.reg.add_connection("Claude API", "api", "anthropic", self.up, api_key=KEY)

    async def test_dashboard_session_cookie_is_not_forwarded(self):
        # the browser sends the dashboard's sign-in cookie (host-only: every port of 127.0.0.1) with any same-site
        # request to the proxy port, e.g. from a page another local user serves on 127.0.0.1:9000. It must never be
        # passed on to the provider, or to whatever listens at a connection's address
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid)
        hdr = {"x-api-key": token, "anthropic-version": "2023-06-01", "Cookie": "gw_session=s3cret-session; other=1"}
        r = await self.client.post("/v1/messages", json=CHAT, headers=hdr)
        self.assertEqual(r.status, 200)
        await self.client.get("/a/initech/bot/v1/models", headers={"anthropic-version": "2023-06-01",
                                                              "Cookie": "gw_session=s3cret-session"})
        self.assertEqual(len(self.seen), 2)
        for _, _, h in self.seen:
            self.assertNotIn("s3cret-session", json.dumps(h))
        self.assertEqual(self.seen[0][2].get("Cookie"), "other=1")     # other cookies go on unchanged

    def rows(self, cols="agent, status, rules"):
        engine = self.app[ENGINE]
        engine.store.flush()
        return sqlite3.connect(self.db).execute(f"SELECT {cols} FROM requests ORDER BY id").fetchall()

    async def test_batch_jobs_cant_get_past_a_model_policy_or_blocking_limits(self):
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid,
                                      {"allowed_models": ["claude-haiku-4-5"], "on_limit": "block"})
        batch = {"requests": [{"custom_id": "1", "params": {**CHAT, "model": "claude-opus-5-5"}}]}
        r = await self.client.post("/v1/messages/batches", json=batch,
                                   headers={"x-api-key": token, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 403)
        self.assertIn("batch", (await r.json())["error"]["message"])
        self.assertEqual(self.seen, [])                 # the stored key never went out with it
        # a warn-only agent without a model list: batch jobs aren't on the default pass-through list (audit the reviewer
        # F-005), so refused unless its allowed_paths lists them; then passed on (logged, unmetered)
        _, free = self.reg.add_agent("initech", "eng", "free", self.cid)
        r = await self.client.post("/v1/messages/batches", json=batch,
                                   headers={"x-api-key": free, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 403)
        self.assertIn("allowed_paths", (await r.json())["error"]["message"])
        _, free = self.reg.add_agent("initech", "eng", "batcher", self.cid, {"allowed_paths": ["POST /v1/messages/batches"]})
        r = await self.client.post("/v1/messages/batches", json=batch,
                                   headers={"x-api-key": free, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 200)

    async def test_a_batch_path_with_doubled_slashes_is_still_a_batch_job(self):
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid, {"on_limit": "block"})
        body = json.dumps({"requests": []}).encode()
        for path in ("//v1/messages/batches", "/v1//messages/batches/", "/a/initech/bot//v1/batches"):
            # sent raw: aiohttp's client reads "//v1/..." as a host name
            reader, writer = await asyncio.open_connection("127.0.0.1", self.client.server.port)
            writer.write(f"POST {path} HTTP/1.1\r\nHost: x\r\nx-api-key: {token}\r\nanthropic-version: 2023-06-01\r\n"
                         f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                         .encode() + body)
            status = (await reader.read()).split(b"\r\n", 1)[0]
            writer.close()
            self.assertIn(b" 403 ", status, path)
        self.assertEqual(self.seen, [])

    async def test_a_batch_path_in_other_letter_case_is_still_a_batch_job(self):
        # the allowed-paths check ignores letter case, so the batch check must too: an agent with blocking limits
        # whose allowed_paths lists batch jobs sent "/V1/Messages/Batches" past the batch refusal with the stored key
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid,
                                      {"on_limit": "block", "allowed_paths": ["POST /v1/messages/batches",
                                                                              "POST /v1/batches"]})
        h = {"x-api-key": token, "anthropic-version": "2023-06-01"}
        for path in ("/V1/Messages/Batches", "/v1/MESSAGES/batches", "/V1/batches"):
            r = await self.client.post(path, json={"requests": []}, headers=h)
            self.assertEqual(r.status, 403, path)
            self.assertIn("batch job", (await r.json())["error"]["message"], path)
        self.assertEqual(self.seen, [])

    async def test_other_posts_meet_the_agents_limits(self):
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid, {"on_limit": "block", "max_tokens_per_hour": 500})
        h = {"x-api-key": token, "anthropic-version": "2023-06-01"}
        self.assertEqual((await self.client.post("/v1/messages", json=CHAT, headers=h)).status, 200)
        self.app[ENGINE].store.flush()
        self.assertEqual((await self.client.post("/v1/messages", json=CHAT, headers=h)).status, 429)
        r = await self.client.post("/v1/files", data=b"x" * 100, headers=h)   # no model in it
        self.assertEqual(r.status, 429)
        self.assertEqual((await self.client.get("/v1/models", headers=h)).status, 200)   # reading a list is free

    async def test_a_name_variant_is_the_registered_agent(self):
        aid, _ = self.reg.add_agent("initech", "eng", "pathy", None)
        self.reg.update_agent(aid, enabled=False)
        h = {"x-api-key": "fake-own-key-1", "anthropic-version": "2023-06-01"}
        for path in ("/a/initech/pathy", "/a/initech/Pathy", "/a/initech/pathy%20", "/a/INITECH/PATHY"):
            r = await self.client.post(path + "/v1/messages", json=CHAT, headers=h)
            self.assertEqual(r.status, 403, path)

    async def test_job_caps_are_per_agent(self):
        _, t3 = self.reg.add_agent("initech", "eng", "bot3", self.cid)
        _, t2 = self.reg.add_agent("initech", "eng", "bot2", self.cid, {"on_limit": "block", "max_job_tokens": 1500})
        h = {"anthropic-version": "2023-06-01", "X-GW-Job": "J2"}
        self.assertEqual((await self.client.post("/v1/messages", json=CHAT, headers={**h, "x-api-key": t3})).status, 200)
        self.assertEqual((await self.client.post("/v1/messages", json=CHAT, headers={**h, "x-api-key": t3})).status, 200)
        self.app[ENGINE].store.flush()
        r = await self.client.post("/v1/messages", json=CHAT, headers={**h, "x-api-key": t2})
        self.assertEqual(r.status, 200)                 # bot3's 2,020 tokens in "J2" aren't bot2's

    async def test_report_shows_the_limits_set_in_the_dashboard(self):
        _, token = self.reg.add_agent("initech", "eng", "bot", self.cid, {"max_tokens_per_hour": 2000})
        await self.client.post("/v1/messages", json=CHAT, headers={"x-api-key": token, "anthropic-version": "2023-06-01"})
        self.app[ENGINE].store.flush()
        text = report.report(self.db, None, 24)
        self.assertIn("% of tokens/hour", text)
        self.assertNotIn("limits: none set", text)

    async def test_lowercase_bearer_agent_token(self):
        cid = self.reg.add_connection("OpenAI", "api", "openai", self.up, api_key=KEY)
        _, token = self.reg.add_agent("initech", "eng", "oai", cid)
        r = await self.client.post("/v1/chat/completions", headers={"authorization": f"bearer {token}"},
                                   json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)
        sent = self.seen[-1][2].get("Authorization", "")
        self.assertNotIn(token, sent)                    # the agent token never reaches the provider
        self.assertEqual(sent, f"Bearer {KEY}")
        self.assertEqual(self.rows("agent")[-1], ("oai",))


if __name__ == "__main__":
    unittest.main()
