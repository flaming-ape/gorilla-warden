# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Group 1 of the audit fixes (initech, Nov 2 decision 3 and Nov 3 item 5).

Audit F-013: an eval run names its model at data_source.model, not at the top level, so a pass-through POST let an
agent allowed only one model start billed work on another. The model list now applies to a model named anywhere
in the body. Audit F-016: PATCH, PUT, DELETE and a GET with a body skipped the limit check, and the usage their
answers reported wasn't counted. Multipart uploads (Nov 3 review): the form's model was read as the bytes went
out, after the checks, and the first `name="model"` seen was taken, one inside an image's bytes too: an agent
allowed only dall-e-2 edited with gpt-image-1, logged as dall-e-2 at $0. The form is now read whole at its own
boundary first, for an agent with a model list or a limit set to stop."""
import os
import sqlite3
import tempfile
import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.proxy import ENGINE, _body_models, make_app as proxy_app
from gw.unitprices import form_fields

AUTH = {"Authorization": "Bearer fake-body-models"}
USAGE = {"prompt_tokens": 100000, "completion_tokens": 100000, "total_tokens": 200000}


class BodyModelsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.got = []

        async def any_call(r):
            if r.content_type.startswith("multipart/"):
                fields = {}
                async for part in await r.multipart():
                    fields[part.name] = (await part.read()).decode("latin-1")
                self.got.append((r.method, r.path, fields.get("model")))
                return web.json_response({"created": 1, "data": [{"b64_json": "AAAA"}]})
            await r.read()
            self.got.append((r.method, r.path, None))
            return web.json_response({"id": "x", "model": "gpt-4o-mini", "usage": USAGE})
        app = web.Application(client_max_size=64 << 20)
        app.router.add_route("*", "/{tail:.*}", any_call)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"

    async def start(self, **agent):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": self.up, "anthropic": self.up, "google": self.up},
                            agents={"initech/a": config.AgentCfg(allowed_paths=["*"], **agent)})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        try:
            return db.execute("SELECT status, model, input, output, rules FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def test_nested_model_is_under_the_model_list(self):
        await self.start(allowed_models=["gpt-4o-mini"])
        r = await self.client.post("/t/initech/team/a/v1/evals/ev1/runs", headers=AUTH,
                                   json={"name": "r", "data_source": {"type": "completions", "model": "o3"}})
        self.assertEqual(r.status, 403, await r.text())
        self.assertIn("o3", (await r.json())["error"]["message"])
        r = await self.client.post("/t/initech/team/a/v1/evals/ev1/runs", headers=AUTH,
                                   json={"name": "r", "data_source": {"type": "completions", "model": "gpt-4o-mini"}})
        self.assertEqual(r.status, 200)
        self.assertEqual([g[1] for g in self.got], ["/v1/evals/ev1/runs"])     # the refused one never went out

    async def test_other_methods_are_checked_and_counted(self):
        await self.start(on_limit="block", max_tokens_per_day=1000)
        r = await self.client.patch("/t/initech/team/a/v1beta/cachedContents/abc?updateMask=ttl", headers=AUTH,
                                    json={"ttl": "3600s"})
        self.assertEqual(r.status, 200)
        rows = self.rows()
        self.assertEqual(rows[-1][2:4], (100000, 100000))     # the usage its answer reported counts
        r = await self.client.delete("/t/initech/team/a/v1/files/file-1", headers=AUTH)
        self.assertEqual(r.status, 429)                       # past the limit: checked like a POST
        r = await self.client.get("/t/initech/team/a/v1/models", headers=AUTH)
        self.assertEqual(r.status, 200)                       # a bare read isn't

    def form(self, model, decoy=True, model2=None):
        f = aiohttp.FormData()
        # the image's bytes carry what looks like a model field (the reviewer's repro), ahead of the real one
        f.add_field("image", b"\x89PNG" + (b'\r\nname="model"\r\n\r\ndall-e-2\r\n' if decoy else b"") + b"\0" * 5000,
                    filename="a.png", content_type="image/png")
        f.add_field("model", model)
        if model2:
            f.add_field("model", model2)
        f.add_field("prompt", "a cat")
        return f

    async def test_multipart_model_is_read_from_the_form(self):
        await self.start(allowed_models=["dall-e-2"])
        r = await self.client.post("/t/initech/team/a/v1/images/edits", headers=AUTH, data=self.form("gpt-image-1"))
        self.assertEqual(r.status, 403, await r.text())
        self.assertIn("gpt-image-1", (await r.json())["error"]["message"])
        r = await self.client.post("/t/initech/team/a/v1/images/edits", headers=AUTH, data=self.form("dall-e-2"))
        self.assertEqual(r.status, 200, await r.text())
        r = await self.client.post("/t/initech/team/a/v1/images/edits", headers=AUTH,
                                   data=self.form("dall-e-2", model2="gpt-image-1"))
        self.assertEqual(r.status, 400)
        self.assertEqual(self.got, [("POST", "/v1/images/edits", "dall-e-2")])   # sent whole, as it came
        self.assertEqual([x[:2] for x in self.rows()], [(403, "gpt-image-1"), (200, "dall-e-2"), (400, "-")])

    async def test_multipart_streams_as_before_without_a_policy(self):
        await self.start()
        r = await self.client.post("/t/initech/team/a/v1/images/edits", headers=AUTH, data=self.form("gpt-image-1"))
        self.assertEqual(r.status, 200)
        self.assertEqual(self.got, [("POST", "/v1/images/edits", "gpt-image-1")])

    def test_body_models(self):
        self.assertEqual(_body_models({"a": [{"model": "x"}, {"b": {"model": "y"}}], "model": ""}), ["x", "y"])
        deep = {}
        cur = deep
        for _ in range(100):
            cur["k"] = {}
            cur = cur["k"]
        cur["model"] = "z"
        self.assertEqual(_body_models(deep), [])     # bounded depth

    def test_form_fields_ignore_file_bytes(self):
        b = (b'--B\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\n\r\n'
             b'x\r\nContent-Disposition: form-data; name="model"\r\n\r\ndall-e-2\r\n\r\n'
             b'--B\r\nContent-Disposition: form-data; name="model"\r\n\r\ngpt-image-1\r\n--B--\r\n')
        self.assertEqual(form_fields(b, "multipart/form-data; boundary=B"), {"model": ["gpt-image-1"]})
        self.assertIsNone(form_fields(b, "multipart/form-data"))


if __name__ == "__main__":
    unittest.main()
