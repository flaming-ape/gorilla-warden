# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The Google adapter (not registered yet) through the whole proxy, registered for this test only: an agent token
in x-goog-api-key, the model in the URL, a plain and a streamed answer, usage and price logged, the stored key sent
instead of the token, and a stuck agent stopped by the loop stop in Google's error shape."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers
from gw.providers.catalog import CATALOG
from gw.providers.google import GoogleAdapter
from gw.proxy import ENGINE, REGISTRY, make_app

REAL = "fake-google-stored-key"
MODEL = "gemini-2.5-flash"


def answer(parts, **usage):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": usage, "modelVersion": MODEL}


class GoogleProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (mock.patch.dict(providers.ADAPTERS, {"google": GoogleAdapter()}),
                  mock.patch.dict(CATALOG, {"google": {"label": "Google Gemini (Gemini API)", "fmt": "google",
                                                       "base_url": "https://generativelanguage.googleapis.com"}}),
                  mock.patch.object(providers, "AUTH_HEADERS", providers.AUTH_HEADERS | {"x-goog-api-key"})):
            p.start()
            self.addCleanup(p.stop)
        self.seen = []

        async def up(request):
            self.seen.append((request.path, request.query_string, request.headers.get("x-goog-api-key"),
                              request.headers.get("Authorization"), (await request.json() if request.can_read_body else None)))
            if request.path.lower().endswith(":streamgeneratecontent") and request.query.get("alt") != "sse":
                return web.json_response([answer([{"text": "Hel"}]), answer([{"text": "lo"}], promptTokenCount=40)])
            alt = request.query.get("alt") or request.query.get("$alt")
            if not request.path.lower().endswith(":streamgeneratecontent") and alt == "sse":
                return web.Response(body=b"data: " + json.dumps(answer([{"text": "Hello"}], promptTokenCount=40,
                                    candidatesTokenCount=2)).encode() + b"\r\n\r\n", content_type="text/event-stream")
            if not request.path.lower().endswith(":streamgeneratecontent") and alt == "proto":
                return web.Response(body=b"\x0a\x05Hello", content_type="application/x-protobuf")
            if request.path.lower().endswith(":streamgeneratecontent"):
                r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await r.prepare(request)
                for c in (answer([{"text": "Hel"}]) | {"candidates": [{"content": {"parts": [{"text": "Hel"}]}}]},
                          answer([{"text": "lo"}], promptTokenCount=40, candidatesTokenCount=2, thoughtsTokenCount=3)):
                    await r.write(b"data: " + json.dumps(c).encode() + b"\r\n\r\n")
                await r.write_eof()
                return r
            return web.json_response(answer([{"text": "Hello"}], promptTokenCount=40, candidatesTokenCount=2))
        upapp = web.Application()
        upapp.router.add_route("*", "/{tail:.*}", up)
        self.up = TestServer(upapp)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        url = f"http://127.0.0.1:{self.up.port}"
        self.cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                                 upstreams={"openai": url, "anthropic": url, "google": url}, loop_detect=True)
        self.app = make_app(self.cfg)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        reg = self.app[REGISTRY]
        cid = reg.add_connection("Gemini", "api", "google", url, REAL)
        self.token = reg.add_agent("initech", "coders", "gemini-cli", cid, {})[1]

    def rows(self):
        self.app[ENGINE].store.flush()
        db = sqlite3.connect(self.cfg.db)
        try:
            return db.execute("SELECT fmt, agent, model, stream, status, input, output, priced, cost_usd, rules "
                              "FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def post(self, path, body):
        return await self.client.post(path, json=body, headers={"x-goog-api-key": self.token})

    async def test_plain_and_streamed(self):
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        r = await self.post(f"/v1beta/models/{MODEL}:generateContent", body)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["candidates"][0]["content"]["parts"], [{"text": "Hello"}])
        r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse&key={self.token}", body)
        self.assertEqual(r.status, 200)
        self.assertIn(b'"lo"', await r.read())
        self.assertEqual([(p, q, k, a, b) for p, q, k, a, b in self.seen],
                         [(f"/v1beta/models/{MODEL}:generateContent", "", REAL, None, body),
                          (f"/v1beta/models/{MODEL}:streamGenerateContent", "alt=sse", REAL, None, body)])
        rows = self.rows()
        self.assertEqual([r[:7] for r in rows], [("google", "gemini-cli", MODEL, 0, 200, 40, 2),
                                                 ("google", "gemini-cli", MODEL, 1, 200, 40, 5)])
        self.assertTrue(all(r[7] and r[8] > 0 for r in rows), rows)       # priced from the google rows

    async def test_token_in_query(self):
        """`?key=<agent token>` (the docs' curl form) identifies the agent like the header; the provider never sees
        the token in the URL, and gets the stored key in the header instead. Pass-through calls too."""
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        r = await self.client.post(f"/v1beta/models/{MODEL}:generateContent?key={self.token}", json=body)
        self.assertEqual(r.status, 200, await r.text())
        r = await self.client.post(f"/v1beta/models/{MODEL}:countTokens?key={self.token}&x=1", json=body)
        self.assertEqual(r.status, 200, await r.text())
        r = await self.client.get(f"/v1beta/models?key={self.token}&pageSize=50")
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([(p, q, k) for p, q, k, *_ in self.seen],
                         [(f"/v1beta/models/{MODEL}:generateContent", "", REAL),
                          (f"/v1beta/models/{MODEL}:countTokens", "x=1", REAL),
                          ("/v1beta/models", "pageSize=50", REAL)])
        rows = self.rows()
        self.assertEqual([(r[0], r[1]) for r in rows], [("google", "gemini-cli")] * 3)
        self.assertNotIn(self.token, json.dumps(rows))
        # an unknown token in the query is refused as in the header, and not passed on
        r = await self.client.get("/v1beta/models?key=gw-not-a-token")
        self.assertEqual(r.status, 401)
        self.assertEqual(len(self.seen), 3)

    async def test_other_formats_keep_their_query(self):
        """An OpenAI-format agent with a stored key: a `key=` that isn't a Gorilla Warden token is its own query
        parameter and goes on unchanged; a token in it is still never passed on."""
        reg = self.app[REGISTRY]
        cid = reg.add_connection("OpenAI", "api", "openai", f"http://127.0.0.1:{self.up.port}", "fake-openai-key")
        tok = reg.add_agent("initech", "coders", "codex", cid, {})[1]
        for q, sent in (("key=abc&x=1", "key=abc&x=1"), (f"key={self.token}&x=1", "x=1")):
            r = await self.client.get(f"/v1/models?{q}", headers={"Authorization": "Bearer " + tok})
            self.assertEqual(r.status, 200, await r.text())
            self.assertEqual(self.seen[-1][:2], ("/v1/models", sent))
            self.assertEqual(self.seen[-1][3], "Bearer fake-openai-key")

    async def test_own_key_in_query_kept_and_never_recorded(self):
        """A path-named agent's own `?key=` is its credential: forwarded unchanged (no stored key replaces it).
        Neither it nor an agent token sent in the query ends up in the database file or Warden's log
        (audit/KEYS.md; aiohttp's access log, which would print the URL, is off in every Warden process)."""
        own = "fake-google-agents-own-key"
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        # Warden's log is what its processes print (gw/app.py sends stdout and stderr to the log file); the test's
        # servers keep aiohttp's access log on, Warden's processes don't (access_log=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            r = await self.client.post(f"/a/initech/own-key/v1beta/models/{MODEL}:generateContent?key={own}", json=body)
            self.assertEqual(r.status, 200, await r.text())
            r = await self.client.post(f"/v1beta/models/{MODEL}:generateContent?key={self.token}", json=body)
            self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([(p, q, k) for p, q, k, *_ in self.seen],
                         [(f"/v1beta/models/{MODEL}:generateContent", f"key={own}", None),
                          (f"/v1beta/models/{MODEL}:generateContent", "", REAL)])
        self.assertEqual([(r[0], r[1]) for r in self.rows()], [("google", "own-key"), ("google", "gemini-cli")])
        self.app[ENGINE].store.flush()
        folder = os.path.dirname(self.cfg.db)
        for name in os.listdir(folder):          # the database and its -wal / -shm files
            with open(os.path.join(folder, name), "rb") as f:
                data = f.read()
            self.assertNotIn(own.encode(), data, name)
            self.assertNotIn(self.token.encode(), data, name)
        self.assertNotIn(own, out.getvalue())
        self.assertNotIn(self.token, out.getvalue())

    async def test_google_account_signin_refused(self):
        """Gemini CLI's "Sign in with Google" (initech, Oct 30): a Google-account bearer token on a Gemini API route,
        or a Code Assist call (CODE_ASSIST_ENDPOINT pointed here), is refused with what to do instead, logged,
        and never reaches the provider. The token isn't recorded."""
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        signin = {"Authorization": "Bearer ya29.fake-google-account-token"}
        for path in (f"/a/initech/gcli/v1beta/models/{MODEL}:generateContent",
                     "/a/initech/gcli/v1internal:streamGenerateContent?alt=sse",
                     "/a/initech/gcli/v1internal:loadCodeAssist"):
            r = await self.client.post(path, json=body, headers=signin)
            self.assertEqual(r.status, 403, path)
            self.assertIn("Use Gemini API Key", await r.text())
        self.assertEqual(self.seen, [])
        self.assertTrue(all("blocked:account_signin" in (r[9] or "") for r in self.rows()), self.rows())
        self.app[ENGINE].store.flush()
        with open(self.cfg.db, "rb") as f:
            self.assertNotIn(b"ya29.", f.read())
        # a Google-account token is refused next to an API key too, and on every format (audit HAL-004, HAL-010;
        # before, these three went through)
        self.assertIsNotNone(providers.refused_signin(f"/v1beta/models/{MODEL}:generateContent", "google",
                                                      {**signin, "x-goog-api-key": "k"}))
        self.assertIsNotNone(providers.refused_signin(f"/v1beta/models/{MODEL}:generateContent", "google", signin,
                                                      "key=k"))
        self.assertIsNotNone(providers.refused_signin("/v1/chat/completions", "openai", signin))
        self.assertIsNotNone(providers.refused_signin("/v1/messages", "anthropic", {}, "access_token=ya29.x"))
        # an API key in the header or the query next to another bearer is not a sign-in
        other = {"Authorization": "Bearer something-else"}
        self.assertIsNone(providers.refused_signin(f"/v1beta/models/{MODEL}:generateContent", "google",
                                                   {**other, "x-goog-api-key": "k"}))
        self.assertIsNone(providers.refused_signin(f"/v1beta/models/{MODEL}:generateContent", "google", other,
                                                   "key=k"))
        self.assertIsNone(providers.refused_signin("/v1/chat/completions", "openai", other))
        # ...but not a key the proxy doesn't read (another spelling) or an empty one: those are still a sign-in
        for headers, query in (({**other, "x-goog-api-key": " "}, ""), (other, "key="), (other, "KEY=k"),
                               (other, "api_key=k"), ({**signin, "x-goog-api-key": " "}, ""), (signin, "key="),
                               (signin, "KEY=k"), (signin, "api_key=k")):
            self.assertIsNotNone(providers.refused_signin(f"/v1beta/models/{MODEL}:generateContent", "google",
                                                          headers, query), (headers, query))

    async def test_google_account_token_refused_everywhere_and_leftover_bearer_dropped(self):
        """Audit HAL-004 / HAL-010: a Google-account token next to an API key, or on an OpenAI-format path, was
        forwarded; and on a Google-format call any leftover bearer went upstream with the agent's own key. Now the
        token is refused on every path, and a Google-format call forwards no Authorization header at all."""
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        gpath = f"/a/initech/gcli/v1beta/models/{MODEL}:generateContent"
        ya29 = {"Authorization": "Bearer ya29.fake-google-account-token"}
        for path, hdrs, b in ((gpath, {**ya29, "x-goog-api-key": "fake-agent-own-key"}, body),
                              (gpath + "?key=fake-agent-own-key", ya29, body),
                              ("/a/initech/gcli/v1/chat/completions", ya29,
                               {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]})):
            r = await self.client.post(path, json=b, headers=hdrs)
            self.assertEqual(r.status, 403, path)
        self.assertEqual(self.seen, [])
        leftover = {"Authorization": "Bearer fake-leftover-login"}
        r = await self.client.post(gpath, json=body, headers={**leftover, "x-goog-api-key": "fake-agent-own-key"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(self.seen[-1][2:4], ("fake-agent-own-key", None))
        r = await self.client.post(f"/v1beta/models/{MODEL}:generateContent", json=body,
                                   headers={**leftover, "x-goog-api-key": self.token})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(self.seen[-1][2:4], (REAL, None))

    async def test_stream_without_alt_sse_refused(self):
        """Without alt=sse Google streams one JSON array; Warden asks the provider for events and passes events on,
        so that agent would get an answer it can't read, already paid for. Refused before anything is sent, in
        Google's error shape, logged with its rule; the same with alt=sse goes through."""
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        for q in ("", "?alt=json"):
            r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent{q}", body)
            self.assertEqual(r.status, 400, await r.text())
            err = (await r.json())["error"]
            self.assertEqual((err["code"], err["status"]), (400, "INVALID_ARGUMENT"))
            self.assertIn("alt=sse", err["message"])
            self.assertEqual(r.headers.get("x-should-retry"), "false")
        self.assertEqual(self.seen, [])
        rows = self.rows()
        self.assertEqual([(r[3], r[4], r[5], r[6]) for r in rows], [(1, 400, 0, 0)] * 2)
        self.assertTrue(all("blocked:stream_form" in r[9] for r in rows), rows)
        r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse", body)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(len(self.seen), 1)
        # switched off (plain pass-through): sent as asked, and the agent gets the array it asked for
        self.app[REGISTRY].set_mode("off")
        r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent", body)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([c["candidates"][0]["content"]["parts"][0]["text"] for c in await r.json()], ["Hel", "lo"])
        self.assertEqual(self.seen[-1][1], "")

    async def test_answer_forms_warden_cannot_read_refused(self):
        """generateContent asking for SSE or protobuf (alt=sse, alt=proto, or Google's other spelling $alt) went out,
        came back to the agent as asked, and was logged with 0 tokens and charged to no budget. Refused before
        anything is sent; JSON (no alt, alt=json, json with options) goes through and is counted. $alt=sse on a
        stream is the same as alt=sse, and only alt=sse goes to the provider."""
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        for q in ("?alt=sse", "?alt=proto", "?$alt=proto", "?alt=json&$alt=sse"):
            r = await self.post(f"/v1beta/models/{MODEL}:generateContent{q}", body)
            self.assertEqual(r.status, 400, q)
            self.assertIn("JSON only", (await r.json())["error"]["message"])
        r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse&$alt=proto", body)
        self.assertEqual(r.status, 400)
        self.assertEqual(self.seen, [])
        for q in ("", "?alt=json", "?$alt=json;enum-encoding=int"):
            r = await self.post(f"/v1beta/models/{MODEL}:generateContent{q}", body)
            self.assertEqual(r.status, 200, q)
        r = await self.post(f"/v1beta/models/{MODEL}:streamGenerateContent?$alt=sse", body)
        self.assertEqual(r.status, 200)
        self.assertIn(b'"lo"', await r.read())
        self.assertEqual([q for _p, q, *_ in self.seen], ["", "alt=json", "$alt=json;enum-encoding=int", "alt=sse"])
        rows = self.rows()
        self.assertEqual([(r[4], r[5], r[6]) for r in rows], [(400, 0, 0)] * 5 + [(200, 40, 2)] * 3 + [(200, 40, 5)])
        self.assertTrue(all("blocked:stream_form" in r[9] for r in rows[:5]), rows)

    async def test_other_api_versions_are_chat_calls(self):
        # Google serves the same calls under /v1 and /v1alpha: before, those went out as pass-throughs (no loop stop,
        # no model policy, logged with no tokens)
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        for v in ("v1", "v1alpha"):
            r = await self.post(f"/{v}/models/{MODEL}:generateContent", body)
            self.assertEqual(r.status, 200, await r.text())
            r = await self.post(f"/{v}/models/{MODEL}:streamGenerateContent?alt=sse", body)
            self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([(p, q, b) for p, q, _k, _a, b in self.seen],
                         [(f"/{v}/models/{MODEL}:{m}", q, body) for v in ("v1", "v1alpha")
                          for m, q in (("generateContent", ""), ("streamGenerateContent", "alt=sse"))])
        self.assertEqual([r[3:7] for r in self.rows()], [(0, 200, 40, 2), (1, 200, 40, 5)] * 2)
        contents = [{"role": "user", "parts": [{"text": "Fix a.py"}]}]
        for _ in range(6):
            contents += [{"role": "model", "parts": [{"functionCall": {"name": "run", "args": {"cmd": "make"}}}]},
                         {"role": "user", "parts": [{"functionResponse": {"name": "run",
                                                                          "response": {"error": "make: not found"}}}]}]
        r = await self.post(f"/v1/models/{MODEL}:generateContent", {"contents": contents})
        self.assertEqual(r.status, 400, await r.text())
        self.assertIn("loop_halt", self.rows()[-1][9])

    async def test_unrouted_google_calls_metered_and_under_the_model_policy(self):
        # an address the adapter doesn't route (here the method in other letter case) is passed through, but its
        # usageMetadata is counted, and a model named in the URL is under the agent's model policy
        body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
        r = await self.post(f"/v1beta/models/{MODEL}:GenerateContent", body)
        self.assertEqual(r.status, 200, await r.text())
        r = await self.post(f"/v1beta/models/{MODEL}:StreamGenerateContent?alt=sse", body)
        self.assertEqual(r.status, 200, await r.text())
        rows = self.rows()
        self.assertEqual([(r[2], r[4], r[5], r[6]) for r in rows], [(MODEL, 200, 40, 2), (MODEL, 200, 40, 5)])
        self.assertTrue(all(r[9].startswith("passthrough:") and "usage_estimated" not in r[9] for r in rows), rows)
        reg = self.app[REGISTRY]
        cid = reg.add_connection("Gemini 2", "api", "google", f"http://127.0.0.1:{self.up.port}", REAL)
        token = reg.add_agent("initech", "coders", "strict", cid, {"on_limit": "block", "allowed_models": [MODEL]})[1]
        n = len(self.seen)
        r = await self.client.post("/v1beta/models/gemini-2.5-pro:embedContent", json=body,
                                   headers={"x-goog-api-key": token})
        self.assertEqual(r.status, 403, await r.text())
        self.assertEqual(len(self.seen), n)
        r = await self.client.post(f"/v1beta/models/{MODEL}:embedContent", json=body, headers={"x-goog-api-key": token})
        self.assertEqual(r.status, 200, await r.text())

    async def test_batch_jobs_refused_where_limits_block(self):
        """Google's Batch API runs the job and bills it later, so Warden can't meter it or hold it to limits: refused
        for an agent with blocking limits or a model list, as OpenAI and Anthropic batches are; passed on (and
        logged) for one that only warns and lists it in allowed_paths (audit F-005: batches aren't on the
        default pass-through list, so without it they're refused too)."""
        body = {"batch": {"displayName": "b", "inputConfig": {"requests": {"requests": []}}}}
        reg = self.app[REGISTRY]
        cid = reg.add_connection("Gemini 2", "api", "google", f"http://127.0.0.1:{self.up.port}", REAL)
        block = reg.add_agent("initech", "coders", "blocker", cid, {"on_limit": "block"})[1]
        for path in (f"/v1beta/models/{MODEL}:batchGenerateContent", f"/v1//models/{MODEL}:asyncBatchEmbedContent/",
                     f"/V1BETA/Models/{MODEL}:BatchGenerateContent"):   # letter case, as the allowed-paths check
            r = await self.client.post(path, json=body, headers={"x-goog-api-key": block})
            self.assertEqual(r.status, 403, path)
            self.assertIn("batch job", (await r.json())["error"]["message"])
        self.assertEqual(self.seen, [])
        self.assertTrue(all("blocked:batch" in r[9] for r in self.rows()), self.rows())
        r = await self.post(f"/v1beta/models/{MODEL}:batchGenerateContent", body)   # warns only, not allowed
        self.assertEqual(r.status, 403, await r.text())
        self.assertIn("allowed_paths", (await r.json())["error"]["message"])
        self.assertEqual(self.seen, [])
        warn = reg.add_agent("initech", "coders", "batcher", cid, {"allowed_paths": ["POST /v1beta/models"]})[1]
        r = await self.client.post(f"/v1beta/models/{MODEL}:batchGenerateContent", json=body,
                                   headers={"x-goog-api-key": warn})   # warns only, allowed: passed on
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(len(self.seen), 1)
        r = await self.client.post(f"/v1beta/models/{MODEL}:countTokens", json=body, headers={"x-goog-api-key": block})
        self.assertEqual(r.status, 200, await r.text())   # not a batch

    async def test_stuck_agent_stopped(self):
        contents = [{"role": "user", "parts": [{"text": "Fix a.py"}]}]
        for _ in range(6):
            contents += [{"role": "model", "parts": [{"functionCall": {"name": "run", "args": {"cmd": "make"}}}]},
                         {"role": "user", "parts": [{"functionResponse": {"name": "run",
                                                                          "response": {"error": "make: not found"}}}]}]
        r = await self.post(f"/v1beta/models/{MODEL}:generateContent", {"contents": contents})
        self.assertEqual(r.status, 400, await r.text())
        err = (await r.json())["error"]
        self.assertEqual((err["code"], err["status"]), (400, "INVALID_ARGUMENT"))
        self.assertEqual(self.seen, [])
        self.assertIn("loop_halt", self.rows()[0][9])


if __name__ == "__main__":
    unittest.main()

