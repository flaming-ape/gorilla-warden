# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Review of secret handling (vault, tokens, passwords), 2026-10-06."""
import base64
import hashlib
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import REGISTRY, STORE, make_app
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import PBKDF2_ROUNDS, Vault

H = {"X-GW-UI": "1"}


class TokenNextToOwnKeyTest(unittest.IsolatedAsyncioTestCase):
    async def test_gw_token_is_recognised_and_never_forwarded(self):
        """`Authorization: Bearer gw-…` plus `x-api-key: <own key>` (both env vars set for Claude Code): the
        Anthropic adapter's x-api-key was found first, so the token was ignored and sent to the provider."""
        seen = []

        async def any_call(request):
            seen.append(dict(request.headers))
            return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": "m",
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 1, "output_tokens": 1}})
        a = web.Application()
        a.router.add_route("*", "/{tail:.*}", any_call)
        up = TestServer(a, host="127.0.0.1")
        await up.start_server()
        self.addAsyncCleanup(up.close)
        url = f"http://127.0.0.1:{up.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        app = make_app(config.Config(db=os.path.join(d.name, "p.db"), test_mode=True,
                                     upstreams={"openai": url, "anthropic": url}))
        reg = app[REGISTRY]
        cid = reg.add_connection("C", "api", "anthropic", url, api_key="fake-stored-9999")
        _, tok = reg.add_agent("initech", "eng", "bot", cid)
        c = TestClient(TestServer(app))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
        for hdrs in ({"Authorization": f"Bearer {tok}", "x-api-key": "fake-own-key"},
                     {"x-api-key": tok, "Authorization": "Bearer fake-own-key"}):
            r = await c.post("/v1/messages", json=body, headers={**hdrs, "anthropic-version": "2023-06-01"})
            self.assertEqual(r.status, 200)
            sent = {k.lower(): v for k, v in seen[-1].items()}
            self.assertFalse(any(tok in v for v in sent.values()))
            self.assertFalse(any("fake-own-key" in v for v in sent.values()))
            self.assertEqual(sent.get("x-api-key"), "fake-stored-9999")   # the token's connection key


class EchoedKeyTest(unittest.IsolatedAsyncioTestCase):
    async def test_stored_key_echoed_in_an_error_is_hidden(self):
        """A server that echoes the request's key in its error ("Incorrect API key provided: sk-…") showed the
        stored key to an agent that only has its gw- token: forwarded and passed-through requests alike."""
        async def any_call(request):
            cred = request.headers.get("x-api-key") or request.headers.get("Authorization", "")[7:]
            return web.json_response({"error": {"type": "authentication_error",
                                                "message": f"Incorrect API key provided: {cred}" + " pad" * 5000}},
                                     status=401)
        a = web.Application()
        a.router.add_route("*", "/{tail:.*}", any_call)
        up = TestServer(a, host="127.0.0.1")
        await up.start_server()
        self.addAsyncCleanup(up.close)
        url = f"http://127.0.0.1:{up.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        app = make_app(config.Config(db=os.path.join(d.name, "p.db"), test_mode=True,
                                     upstreams={"openai": url, "anthropic": url}))
        reg = app[REGISTRY]
        key = "fake-stored-key-0123456789"
        toks = {}
        for prov in ("anthropic", "openai"):
            cid = reg.add_connection(prov, "api", prov, url, api_key=key)
            toks[prov] = reg.add_agent("initech", "eng", f"bot-{prov}", cid)[1]
        c = TestClient(TestServer(app))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        msg = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
        calls = [("POST", "/v1/messages", msg, {"x-api-key": toks["anthropic"], "anthropic-version": "2023-06-01"}),
                 ("POST", "/v1/messages", {**msg, "stream": True},
                  {"x-api-key": toks["anthropic"], "anthropic-version": "2023-06-01"}),
                 ("GET", "/v1/models", None, {"x-api-key": toks["anthropic"], "anthropic-version": "2023-06-01"}),
                 ("POST", "/v1/chat/completions", msg, {"Authorization": f"Bearer {toks['openai']}"}),
                 ("GET", "/v1/models", None, {"Authorization": f"Bearer {toks['openai']}"})]
        for method, path, body, hdrs in calls:
            r = await c.request(method, path, json=body, headers=hdrs)
            text = await r.text()
            self.assertEqual(r.status, 401, path)
            self.assertTrue("Incorrect API key provided: [hidden]" in text and key not in text, (method, path))
        app[STORE].flush()
        errors = app[STORE].db.execute("SELECT error FROM requests").fetchall()
        self.assertEqual(len(errors), len(calls))
        self.assertFalse(any(key in (e or "") for (e,) in errors))


class PasswordHashUpgradeTest(unittest.IsolatedAsyncioTestCase):
    async def test_old_hash_is_upgraded_at_sign_in(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = config.Config(db=os.path.join(d.name, "u.db"))
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d.name, "k")))
        c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        salt = b"0123456789abcdef"
        dk = hashlib.pbkdf2_hmac("sha256", b"correct horse", salt, 1000)
        reg.set_setting("admin_password", f"pbkdf2$1000${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}")
        r = await c.post("/api/login", json={"password": "correct horse"}, headers=H)
        self.assertEqual(r.status, 200)
        stored = reg.get_setting("admin_password")
        self.assertTrue(stored.startswith(f"pbkdf2${PBKDF2_ROUNDS}$"))
        self.assertGreaterEqual(PBKDF2_ROUNDS, 600_000)
        await c.post("/api/logout", json={}, headers=H)
        r = await c.post("/api/login", json={"password": "correct horse"}, headers=H)   # the new hash works
        self.assertEqual(r.status, 200)
        self.assertEqual(reg.get_setting("admin_password"), stored)                    # and isn't redone

    async def test_upgrade_never_overwrites_a_reset(self):
        """The upgrade checked "unchanged meanwhile" and then wrote, as two statements: a reset-password from
        another process between them was overwritten with the old password's new hash."""
        import sqlite3
        from unittest import mock
        import gw.ui as ui_mod
        from gw.vault import hash_password
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = config.Config(db=os.path.join(d.name, "u.db"))
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d.name, "k")))
        self.addCleanup(reg.close)
        c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        salt = b"0123456789abcdef"
        dk = hashlib.pbkdf2_hmac("sha256", b"correct horse", salt, 1000)
        reg.set_setting("admin_password", f"pbkdf2$1000${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}")
        reset = hash_password("reset by the cli")
        state = {"hashed": False, "reset": False}
        real_hash, real_get = ui_mod.hash_password, reg.get_setting

        def hp(pw):
            state["hashed"] = True
            return real_hash(pw)

        def get(key):
            v = real_get(key)
            if state["hashed"] and not state["reset"]:     # the reset lands just after the next read
                state["reset"] = True
                con = sqlite3.connect(cfg.db)
                con.execute("UPDATE ui_settings SET value = ? WHERE key='admin_password'", (reset,))
                con.commit()
                con.close()
            return v
        with mock.patch.object(ui_mod, "hash_password", hp), mock.patch.object(reg, "get_setting", get):
            await c.post("/api/login", json={"password": "correct horse"}, headers=H)
        self.assertTrue(state["reset"])
        self.assertEqual(real_get("admin_password"), reset)


if __name__ == "__main__":
    unittest.main()
