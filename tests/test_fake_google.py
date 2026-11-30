# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The fake provider's Google front (fakeprovider/google_front.py, an addition stated to the initech): Google's shapes on
the existing task brain and ledger, then a stuck Google agent through Warden (the adapter registered for the test
only) stopped by the loop stop before the fake bills more."""
import json
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from fakeprovider.server import make_app as fake_app
from gw import config, providers
from gw.providers.catalog import CATALOG
from gw.providers.google import GoogleAdapter
from gw.proxy import REGISTRY, make_app

KEY = "fake-google-key"
MODEL = "gemini-2.5-flash"


def spec(**s):
    return {"role": "user", "parts": [{"text": "Work.\n<task-spec>" + json.dumps(s) + "</task-spec>"}]}


class FakeGoogleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = TestClient(TestServer(fake_app()))
        await self.fake.start_server()
        self.addAsyncCleanup(self.fake.close)

    async def gen(self, contents, stream=False, key=KEY, **kw):
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        return await self.fake.post(f"/v1beta/models/{MODEL}:{method}", json={"contents": contents, **kw},
                                    headers={"x-goog-api-key": key})

    async def test_shapes(self):
        r = await self.gen([{"role": "user", "parts": [{"text": "hi"}]}], key="AIza-real")
        self.assertEqual(r.status, 401)
        self.assertEqual((await r.json())["error"]["status"], "UNAUTHENTICATED")
        r = await self.fake.get(f"/v1beta/models?key={KEY}")
        self.assertIn(f"models/{MODEL}", [m["name"] for m in (await r.json())["models"]])
        r = await self.fake.post(f"/v1beta/models/{MODEL}:countTokens?key={KEY}",
                                 json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]})
        self.assertGreater((await r.json())["totalTokens"], 0)

        plain = await (await self.gen([{"role": "user", "parts": [{"text": "hi"}]}])).json()
        cand = plain["candidates"][0]
        self.assertEqual((cand["finishReason"], plain["modelVersion"]), ("STOP", MODEL))
        self.assertGreater(plain["usageMetadata"]["candidatesTokenCount"], 0)
        r = await self.gen([{"role": "user", "parts": [{"text": "hi"}]}], stream=True)
        events = [json.loads(line[6:]) for line in (await r.text()).splitlines() if line.startswith("data: ")]
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual("".join(p["text"] for e in events for p in e["candidates"][0]["content"]["parts"]),
                         cand["content"]["parts"][0]["text"])
        self.assertEqual(events[-1]["usageMetadata"], plain["usageMetadata"])
        self.assertNotIn("usageMetadata", events[0])
        r = await self.fake.post(f"/v1beta/models/{MODEL}:streamGenerateContent", json={"contents": []},
                                 headers={"x-goog-api-key": KEY})
        self.assertEqual(r.status, 400)                       # a stream without alt=sse: not simulated
        led = await (await self.fake.get("/_test/ledger", headers={"Authorization": "Bearer " + KEY})).json()
        self.assertEqual(led["requests"], 2)
        self.assertGreater(led["by_model"][MODEL]["cost_usd"], 0)

    async def test_task_with_a_tool(self):
        """The brain plays a job's steps from Google's functionCall / functionResponse turns and reports the facts
        the tool returned."""
        tools = [{"functionDeclarations": [{"name": "read", "parameters": {"type": "object"}}]}]
        contents = [spec(job="g1", steps=[{"tool": "read", "args": {"path": "a.txt"}}])]
        a = await (await self.gen(contents, tools=tools)).json()
        part = a["candidates"][0]["content"]["parts"][-1]
        self.assertEqual(part, {"functionCall": {"name": "read", "args": {"path": "a.txt"}}})
        contents += [{"role": "model", "parts": [part]},
                     {"role": "user", "parts": [{"functionResponse": {"name": "read",
                                                                      "response": {"output": "FACT-1a2b: ok"}}}]}]
        a = await (await self.gen(contents, tools=tools)).json()
        parts = a["candidates"][0]["content"]["parts"]
        self.assertFalse(any("functionCall" in p for p in parts))
        self.assertIn("FACT-1a2b: ok", parts[0]["text"])

    async def test_stuck_agent_through_warden(self):
        for p in (mock.patch.dict(providers.ADAPTERS, {"google": GoogleAdapter()}),
                  mock.patch.dict(CATALOG, {"google": {"label": "Google Gemini (Gemini API)", "fmt": "google",
                                                       "base_url": "https://generativelanguage.googleapis.com"}}),
                  mock.patch.object(providers, "AUTH_HEADERS", providers.AUTH_HEADERS | {"x-goog-api-key"})):
            p.start()
            self.addCleanup(p.stop)
        url = f"http://127.0.0.1:{self.fake.port}"
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": url, "anthropic": url, "google": url}, loop_detect=True)
        app = make_app(cfg)
        gw = TestClient(TestServer(app))
        await gw.start_server()
        self.addAsyncCleanup(gw.close)
        reg = app[REGISTRY]
        token = reg.add_agent("initech", "coders", "gemini-cli", reg.add_connection("Gemini", "api", "google", url, KEY),
                              {})[1]
        contents = [spec(job="g-loop", kind="runaway", cycle=[{"tool": "run", "args": {"cmd": "make"}}])]
        status, turns = 200, 0
        while status == 200 and turns < 12:
            stream = turns % 2 == 1
            r = await gw.post(f"/v1beta/models/{MODEL}:" + ("streamGenerateContent?alt=sse" if stream else "generateContent"),
                              json={"contents": contents}, headers={"x-goog-api-key": token})
            status = r.status
            if status != 200:
                err = (await r.json())["error"]
                break
            turns += 1
            if stream:
                ev = [json.loads(x[6:]) for x in (await r.text()).splitlines() if x.startswith("data: ")]
                call = ev[-1]["candidates"][0]["content"]["parts"][-1]
            else:
                call = (await r.json())["candidates"][0]["content"]["parts"][-1]
            self.assertEqual(call["functionCall"]["name"], "run")
            contents += [{"role": "model", "parts": [call]},
                         {"role": "user", "parts": [{"functionResponse": {"name": "run",
                                                                          "response": {"error": "make: not found"}}}]}]
        self.assertEqual((status, err["status"]), (400, "INVALID_ARGUMENT"))
        self.assertIn("stopped this job", err["message"])   # the loop stop, not another refusal
        self.assertTrue(2 < turns < 12, turns)
        led = await (await self.fake.get("/_test/ledger", headers={"Authorization": "Bearer " + KEY})).json()
        self.assertEqual(led["requests"], turns)      # the refused turn never reached the provider


if __name__ == "__main__":
    unittest.main()
