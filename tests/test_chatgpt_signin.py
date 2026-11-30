"""Codex CLI's "Sign in with ChatGPT" is refused like Gemini CLI's Google sign-in (audit HAL-003: only Anthropic
sign-ins were detected, so a ChatGPT login aimed at Warden was forwarded). Fake tokens only."""
import base64
import json
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict

from gw import config, providers
from gw.proxy import REGISTRY, STORE, make_app


def jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'RS256', 'typ': 'JWT'})}.{enc(claims)}.fake-signature"


CHATGPT = jwt({"iss": "https://auth.openai.com", "aud": ["https://api.openai.com/v1"], "sub": "fake"})
CLAIM_ONLY = jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "fake"}})


class DetectTest(unittest.TestCase):
    def test_recognised(self):
        for h in ({"Authorization": f"Bearer {CHATGPT}"}, CIMultiDict({"authorization": f"bearer {CLAIM_ONLY}"}),
                  {"Authorization": "Bearer sk-fake-key-0123456789", "ChatGPT-Account-ID": "fake-acct"}):
            self.assertTrue(providers.chatgpt_signin(h), h)
            self.assertIn("ChatGPT", providers.refused_signin("/v1/chat/completions", "openai", h))

    def test_not_a_chatgpt_login(self):
        for h in ({}, {"Authorization": "Bearer sk-fake-key-0123456789"}, {"Authorization": "Bearer gw-abc.def.ghi"},
                  {"Authorization": f"Bearer {jwt({'iss': 'https://login.example.com'})}"},
                  {"Authorization": f"Bearer {jwt({'iss': 'https://auth.openai.com.evil.example'})}"},
                  {"Authorization": "Bearer eyJhbGciOi.not-base64!.x"},
                  {"Authorization": f"Bearer eyJx.{base64.urlsafe_b64encode(b'[1,2]').decode()}.x"},
                  {"ChatGPT-Account-ID": " "}, {"x-api-key": CHATGPT}):
            self.assertFalse(providers.chatgpt_signin(h), h)


class RefusedThroughProxyTest(unittest.IsolatedAsyncioTestCase):
    async def test_refused_never_forwarded_never_stored(self):
        seen = []

        async def any_call(request):
            seen.append(request.path)
            return web.json_response({"id": "x", "object": "chat.completion", "choices": [],
                                      "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        a = web.Application()
        a.router.add_route("*", "/{tail:.*}", any_call)
        up = TestServer(a, host="127.0.0.1")
        await up.start_server()
        self.addAsyncCleanup(up.close)
        url = f"http://127.0.0.1:{up.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        app = make_app(config.Config(db=os.path.join(d.name, "p.db"), test_mode=True, upstreams={"openai": url}))
        c = TestClient(TestServer(app))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        msg = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "x"}]}
        for path, body, hdrs in (("/a/initech/codex/v1/chat/completions", msg, {"Authorization": f"Bearer {CHATGPT}"}),
                                 ("/a/initech/codex/v1/responses", {"model": "gpt-4o-mini", "input": "x"},
                                  {"Authorization": f"Bearer {CLAIM_ONLY}"}),
                                 ("/a/initech/codex/v1/responses", {"model": "gpt-4o-mini", "input": "x"},
                                  {"Authorization": "Bearer sk-fake-key-0123456789", "ChatGPT-Account-ID": "fake"})):
            r = await c.post(path, json=body, headers=hdrs)
            self.assertEqual(r.status, 403, path)
            self.assertIn("codex login --with-api-key", await r.text())
        self.assertEqual(seen, [])
        r = await c.post("/a/initech/codex/v1/chat/completions", json=msg,
                         headers={"Authorization": "Bearer sk-fake-key-0123456789"})
        self.assertEqual((r.status, seen), (200, ["/v1/chat/completions"]))
        app[STORE].flush()
        rows = app[STORE].db.execute("SELECT status, rules FROM requests ORDER BY rowid").fetchall()
        self.assertEqual([s for s, _ in rows], [403, 403, 403, 200])
        self.assertTrue(all("blocked:account_signin" in (r or "") for _, r in rows[:3]), rows)
        app[STORE].db.commit()
        for name in os.listdir(d.name):
            with open(os.path.join(d.name, name), "rb") as f:
                self.assertNotIn(CHATGPT.split(".")[1].encode(), f.read(), name)


if __name__ == "__main__":
    unittest.main()
