# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit F-005: which pass-through calls get the stored provider key. Before, every path and method under the
provider did (12 of 12 probe calls went through with the owner's key: listing, downloading and deleting files,
fine-tuning, organization keys and projects, deleting a fine-tuned model, vector stores, an arbitrary PATCH,
batches). Ordinary inference calls are allowed and counted; the rest are refused unless the agent's
allowed_paths lists them (gw/providers/paths.py)."""
import json
import os
import sqlite3
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.providers import paths
from gw.proxy import ENGINE, REGISTRY, make_app
from gw.registry import RegistryError

KEY = "fake-openai-stored-key-123"

# the auditor's probe (c/probe5.py): (method, path, body)
PROBE = [("GET", "/v1/files", None), ("DELETE", "/v1/files/file-owner-secret", None),
         ("GET", "/v1/files/file-owner-secret/content", None),
         ("POST", "/v1/fine_tuning/jobs", {"training_file": "file-x", "model": "gpt-4o-mini"}),
         ("POST", "/v1/images/generations", {"model": "dall-e-3", "prompt": "x", "n": 4}),
         ("POST", "/v1/audio/speech", {"model": "tts-1", "input": "hello", "voice": "alloy"}),
         ("GET", "/v1/organization/api_keys", None), ("POST", "/v1/organization/projects", {"name": "p"}),
         ("DELETE", "/v1/models/ft:gpt-4o-mini:owner", None), ("POST", "/v1/vector_stores", {"name": "v"}),
         ("PATCH", "/v1/whatever/arbitrary", {}),
         ("POST", "/v1/batches", {"input_file_id": "f", "endpoint": "/v1/chat/completions"})]


class PassthroughPathsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def up(r):
            await r.read()
            self.seen.append((r.method, r.path, r.headers.get("Authorization") or r.headers.get("x-api-key")
                              or r.headers.get("x-goog-api-key")))
            if r.path == "/v1/images/generations":
                return web.json_response({"created": 1, "data": [{"url": "x"}] * 4})
            if r.path == "/v1/audio/speech":
                return web.Response(body=b"\0" * 1000, content_type="audio/mpeg")
            return web.json_response({"ok": True, "path": r.path, "method": r.method})
        upapp = web.Application()
        upapp.router.add_route("*", "/{t:.*}", up)
        self.up = TestServer(upapp)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        self.url = f"http://127.0.0.1:{self.up.port}"
        await self.start()

    async def start(self, agents=None):
        url = self.url
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, agents=agents or {},
                                 upstreams={"openai": url, "anthropic": url, "google": url})
        self.app = make_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.reg = self.app[REGISTRY]
        self.conn = self.reg.add_connection("OpenAI fake", "api", "openai", url, KEY)

    def agent(self, name, settings=None, conn=None):
        return self.reg.add_agent("t", "default", name, conn or self.conn, settings or {})[1]

    async def call(self, method, path, body=None, tok=None, headers=None):
        h = headers or {"Authorization": "Bearer " + tok}
        r = await self.client.request(method, path, data=json.dumps(body).encode() if body is not None else None,
                                      headers={**h, "Content-Type": "application/json"})
        return r, await r.read()

    def rows(self):
        self.app[ENGINE].store.flush()
        db = sqlite3.connect(self.cfg.db)
        try:
            return db.execute("SELECT agent, status, model, rules, error FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def test_auditor_probe(self):
        """The probe's 12 calls for a warn-mode agent with no model list (A) and a block-mode one with a model list
        and a $0.01 daily limit (B). Before: A 12 of 12 through, B 9 of 12 (only the model list and the batch
        block stopped any)."""
        tok_a = self.agent("agentA")
        tok_b = self.agent("agentB", {"on_limit": "block", "allowed_models": ["gpt-4o-mini"], "max_usd_per_day": 0.01})
        got = {}
        for who, tok in (("A", tok_a), ("B", tok_b)):
            for m, p, b in PROBE:
                n0 = len(self.seen)
                r, _ = await self.call(m, p, b, tok)
                got[who, m, p] = (r.status, len(self.seen) > n0)
        through = {k: v for k, v in got.items() if v[1]}
        self.assertEqual(sorted(through), [("A", "POST", "/v1/audio/speech"), ("A", "POST", "/v1/images/generations")])
        self.assertEqual({k: v[0] for k, v in through.items()}, {k: 200 for k in through})
        for (who, m, p), (st, _) in got.items():
            if (who, m, p) not in through:
                self.assertEqual(st, 403, (who, m, p))
        self.assertTrue(all(a == "Bearer " + KEY for _, _, a in self.seen))
        rules = {(a, r.split(",")[0]): r for a, _, _, r, _ in self.rows()}
        self.assertEqual(rules["agentA", "passthrough:DELETE /v1/files/file-owner-secret"],
                         "passthrough:DELETE /v1/files/file-owner-secret,blocked:path")
        self.assertEqual(rules["agentA", "passthrough:POST /v1/batches"], "passthrough:POST /v1/batches,blocked:path")
        # B: the block-mode batch refusal stays first; the model list still applies to an allowed call
        self.assertEqual(rules["agentB", "passthrough:POST /v1/batches"], "passthrough:POST /v1/batches,blocked:batch")
        self.assertEqual(rules["agentB", "passthrough:POST /v1/images/generations"],
                         "passthrough:POST /v1/images/generations,blocked:model_not_allowed")
        self.assertEqual(rules["agentB", "passthrough:GET /v1/organization/api_keys"],
                         "passthrough:GET /v1/organization/api_keys,blocked:path")

    async def test_refusal_shape(self):
        tok = self.agent("a")
        r, raw = await self.call("DELETE", "/v1/files/file-x?purpose=all", None, tok)
        self.assertEqual(r.status, 403)
        self.assertEqual(r.headers.get("x-should-retry"), "false")
        msg = json.loads(raw)["error"]["message"]
        self.assertIn("DELETE /v1/files/file-x", msg)
        self.assertIn("allowed_paths", msg)
        self.assertNotIn("purpose", msg)
        (_, st, model, rules, err), = self.rows()
        self.assertEqual((st, model, rules), (403, "-", "passthrough:DELETE /v1/files/file-x,blocked:path"))
        self.assertIn("DELETE /v1/files/file-x", err)
        self.assertNotIn("purpose", err)
        self.assertIn("allowed_paths", err)
        self.assertEqual(self.seen, [])
        # in the agent's own format: Anthropic's error shape for an Anthropic connection
        ac = self.reg.add_connection("Claude fake", "api", "anthropic", self.url, "fake-anthropic-key")
        atok = self.agent("claude", conn=ac)
        r, raw = await self.call("GET", "/v1/organizations/me", None,
                                 headers={"x-api-key": atok, "anthropic-version": "2023-06-01"})
        self.assertEqual(r.status, 403)
        self.assertEqual(json.loads(raw)["type"], "error")
        self.assertEqual(json.loads(raw)["error"]["type"], "permission_error")

    async def test_allowed_paths_setting(self):
        tok = self.agent("a", {"allowed_paths": ["GET /v1/files", "/v1/fine_tuning"]})
        self.assertEqual((await self.call("GET", "/v1/files", None, tok))[0].status, 200)
        self.assertEqual((await self.call("GET", "/v1/files/file-x/content", None, tok))[0].status, 200)
        self.assertEqual((await self.call("DELETE", "/v1/files/file-x", None, tok))[0].status, 403)
        self.assertEqual((await self.call("POST", "/v1/fine_tuning/jobs", {"model": "m"}, tok))[0].status, 200)
        self.assertEqual((await self.call("GET", "/v1/fine_tuning_other", None, tok))[0].status, 403)  # whole segments
        every = self.agent("b", {"allowed_paths": ["*"]})
        for m, p, b in PROBE:
            self.assertEqual((await self.call(m, p, b, every))[0].status, 200, (m, p))

    async def test_allowed_paths_from_config_file_kept(self):
        """Like the other guards (registry.BASE_FIELDS): the config file's value applies to a registered agent
        unless the dashboard sets its own."""
        await self.start({"t/a": config.AgentCfg(allowed_paths=["GET /v1/files"])})
        tok = self.agent("a")
        self.assertEqual((await self.call("GET", "/v1/files", None, tok))[0].status, 200)
        self.assertEqual((await self.call("GET", "/v1/vector_stores", None, tok))[0].status, 403)

    async def test_warden_off_is_a_plain_pass_through(self):
        tok = self.agent("a")
        self.reg.set_mode("off")
        r, _ = await self.call("DELETE", "/v1/files/file-x", None, tok)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.seen, [("DELETE", "/v1/files/file-x", "Bearer " + KEY)])

    async def test_local_model_server_not_checked(self):
        """An OpenAI-compatible connection on this computer (Ollama, vLLM, ...): no billed account behind it, and
        its own API has many paths of its own. A named provider's preset on this computer is checked (above)."""
        local = self.reg.add_connection("Ollama", "api", "openai_compatible", self.url, "fake-local")
        tok = self.agent("a", conn=local)
        for m, p in (("POST", "/api/pull"), ("DELETE", "/api/delete"), ("POST", "/tokenize"), ("GET", "/v1/files")):
            self.assertEqual((await self.call(m, p, {}, tok))[0].status, 200, (m, p))

    async def test_remote_ollama_management_refused(self):
        """Ollama's own API on another computer: inference and model lists only, refused in Ollama's error shape."""
        tok = self.agent("a")
        self.assertEqual((await self.call("GET", "/api/tags", None, tok))[0].status, 200)
        r, raw = await self.call("POST", "/api/pull", {"model": "llama3"}, tok)
        self.assertEqual(r.status, 403)
        self.assertIn("allowed_paths", json.loads(raw)["error"])   # {"error": "message"}

    async def test_agent_own_key_not_checked(self):
        """No stored key added: the agent could make the call without Warden, so Warden adds nothing it didn't have."""
        r, _ = await self.call("GET", "/v1/files", None, headers={"Authorization": "Bearer fake-agents-own"})
        self.assertEqual(r.status, 200)

    async def test_agent_flows_not_refused(self):
        """The calls the supported agents make besides chat (harness/real_*.py, docs/WHAT-IT-DOES.md)."""
        tok = self.agent("codex")
        ac = self.reg.add_connection("Claude fake", "api", "anthropic", self.url, "fake-anthropic-key")
        cc = {"x-api-key": self.agent("claude-code", conn=ac), "anthropic-version": "2023-06-01"}
        gc = self.reg.add_connection("Gemini fake", "api", "google", self.url, "fake-google-key")
        gem = {"x-goog-api-key": self.agent("gemini-cli", conn=gc)}
        calls = [
            # Claude Code: token counting, model list, start-up check
            ("POST", "/v1/messages/count_tokens?beta=true", {"model": "claude-haiku-4-5", "messages": []}, cc),
            ("GET", "/v1/models?beta=true", None, cc), ("GET", "/v1/models/claude-haiku-4-5", None, cc),
            ("GET", "/api/hello", None, cc),
            # Codex CLI (API key): model list, a stored answer read back or resumed, its input token count
            ("GET", "/v1/models?client_version=0.160.0", None, None), ("GET", "/v1/responses/resp_1", None, None),
            ("GET", "/v1/responses/resp_1?stream=true", None, None),
            ("POST", "/v1/responses/resp_1/cancel", {}, None),
            ("POST", "/v1/responses/input_tokens", {"model": "gpt-5", "input": "hi"}, None),
            # OpenAI-format clients (Cline, Continue, Aider, Hermes, Grok CLI): embeddings, legacy completions,
            # moderations, model lists (also /api/v1/models and Ollama's /api/tags, seen on the live instance)
            ("POST", "/v1/embeddings", {"model": "text-embedding-3-small", "input": "x"}, None),
            ("POST", "/v1/completions", {"model": "gpt-3.5-turbo-instruct", "prompt": "x"}, None),
            ("POST", "/v1/moderations", {"input": "x"}, None), ("GET", "/api/v1/models", None, None),
            ("GET", "/api/tags", None, None), ("POST", "/api/show", {"model": "m"}, None), ("GET", "/", None, None),
            ("POST", "/v1/tokenize-text", {"model": "grok-4.3", "text": "x"}, None),
            ("GET", "/v1/language-models", None, None),
            # a different letter case of an allowed call, and a base address ending in /v1
            ("GET", "/V1/Models", None, None), ("GET", "/v1/v1/models", None, None),
            # Gemini CLI: token counting, model list, embeddings
            ("POST", "/v1beta/models/gemini-2.5-flash:countTokens", {"contents": []}, gem),
            ("GET", "/v1beta/models", None, gem), ("GET", "/v1beta/models/gemini-2.5-flash", None, gem),
            ("POST", "/v1beta/models/gemini-embedding-001:embedContent", {"content": {}}, gem),
            ("POST", "/v1/models/gemini-2.5-flash:countTokens", {"contents": []}, gem),
        ]
        for m, p, b, h in calls:
            r, raw = await self.call(m, p, b, tok, headers=h)
            self.assertEqual(r.status, 200, (m, p, raw[:200]))
        # Gemini: only the calls on the list (not tuned-model management, cached contents or the file list)
        for m, p in (("POST", "/v1beta/cachedContents"), ("DELETE", "/v1beta/tunedModels/x"),
                     ("GET", "/v1beta/files"), ("POST", "/v1beta/models/veo-3:predictLongRunning")):
            self.assertEqual((await self.call(m, p, {}, headers=gem))[0].status, 403, (m, p))
        # Anthropic: batches, file list and skills aren't on the list
        for m, p in (("POST", "/v1/messages/batches"), ("GET", "/v1/files"), ("POST", "/v1/skills")):
            self.assertEqual((await self.call(m, p, {}, headers=cc))[0].status, 403, (m, p))

    async def test_setting_checked(self):
        for bad in ("GET /v1/files", ["FETCH /v1/files"], ["v1/files"], ["/v1/files?x=1"], ["/v1/../x"], [3], [""]):
            with self.assertRaises(RegistryError, msg=bad):
                self.agent("x", {"allowed_paths": bad})
        with self.assertRaises(config.ConfigError):
            path = os.path.join(tempfile.mkdtemp(), "c.toml")
            with open(path, "w") as f:
                f.write('[agents."t/a"]\nallowed_paths = ["GET v1"]\n')
            config.load(path)
        self.agent("ok", {"allowed_paths": ["*", "GET /v1/files", "/v1/fine_tuning", "delete /v1/files/"]})


class PathTableTest(unittest.TestCase):
    def test_table(self):
        a = paths.allowed
        self.assertTrue(a("openai", "POST", "/v1/files"))           # an upload to attach to a request
        self.assertFalse(a("openai", "GET", "/v1/files"))           # every file of the account
        self.assertTrue(a("openai", "HEAD", "/v1/models"))
        self.assertFalse(a("openai", "DELETE", "/v1/models/ft:x"))
        self.assertFalse(a("openai", "DELETE", "/v1/responses/resp_1"))
        self.assertFalse(a("openai", "GET", "/v1/chat/completions"))   # the list of every stored answer
        self.assertTrue(a("openai", "GET", "/v1/chat/completions/chatcmpl-1"))
        self.assertFalse(a("openai", "POST", "/v1/realtime/sessions"))   # mints a short-lived key
        self.assertFalse(a("openai", "GET", "/v1/files/x/y/content"))
        self.assertTrue(a("google", "POST", "/v1alpha/models/m:countTokens"))
        self.assertFalse(a("google", "POST", "/v1beta/models/m:batchGenerateContent"))
        self.assertFalse(a("openai", "POST", "/v1beta/models/m:countTokens"))   # each family its own list
        self.assertTrue(a("openai", "DELETE", "/v1/files/x", ["DELETE /v1/files/"]))
        self.assertTrue(a("openai", "GET", "/v1/x", ["/"]))


if __name__ == "__main__":
    unittest.main()
