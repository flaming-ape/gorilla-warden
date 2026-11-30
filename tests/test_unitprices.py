# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Images, speech and transcription are counted and priced (initech, Nov 2; gw/unitprices.py). Before, a pass-through
image answer was logged with 0 tokens and $0 at any size (an auditor, and the auditor's probe:
a/probe.py, 1 MB and 5 MB gpt-image-1 answers reporting 50 in / 6,240 out), and speech
and transcription likewise, so none of them met a token or dollar limit."""
import json
import os
import sqlite3
import tempfile
import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, unitprices
from gw.proxy import ENGINE, make_app as proxy_app

AUTH = {"Authorization": "Bearer fake-own-key"}
IMG_USAGE = {"input_tokens": 50, "output_tokens": 6240, "total_tokens": 6290,
             "input_tokens_details": {"text_tokens": 50, "image_tokens": 0}}
IMG_USD = (50 * 5.00 + 6240 * 40.00) / 1e6      # gpt-image-1: text in $5, image out $40 per million


class CountTest(unittest.TestCase):
    def c(self, *a):
        return unitprices.count(*a)

    def test_images_by_tokens(self):
        u, usd, est = self.c("image", "gpt-image-1", {"prompt": "x"}, {"data": [{}], "usage": IMG_USAGE}, None)
        self.assertEqual((u.input, u.output, est), (50, 6240, False))
        self.assertAlmostEqual(usd, IMG_USD)
        # an input image at its own rate; a text part of the output at the text-out rate (gpt-image-1.5: $8 / $10)
        usage = {"input_tokens": 300, "output_tokens": 1000, "input_tokens_details": {"text_tokens": 100, "image_tokens": 200},
                 "output_tokens_details": {"text_tokens": 40, "image_tokens": 960}}
        _, usd, _ = self.c("image", "gpt-image-1.5-2025-12-16", {}, {"usage": usage}, None)   # a dated snapshot
        self.assertAlmostEqual(usd, (100 * 5 + 200 * 8 + 960 * 32 + 40 * 10) / 1e6)
        # no breakdown of the input: at the dearer input rate (the safe side)
        _, usd, _ = self.c("image", "gpt-image-1-mini", {}, {"usage": {"input_tokens": 100, "output_tokens": 0}}, None)
        self.assertAlmostEqual(usd, 100 * 2.50 / 1e6)
        # streamed (image_generation.completed's usage)
        _, usd, _ = self.c("image", "gpt-image-1", {}, None, IMG_USAGE)
        self.assertAlmostEqual(usd, IMG_USD)

    def test_images_per_image(self):
        ans4 = {"data": [{}] * 4}
        self.assertAlmostEqual(self.c("image", "gpt-image-1", {"quality": "high", "size": "1024x1024"}, ans4, None)[1],
                               4 * 0.167)
        self.assertAlmostEqual(self.c("image", "gpt-image-1", {"quality": "low", "size": "1536x1024"}, ans4, None)[1],
                               4 * 0.016)
        # "auto" or missing quality and size: the dearest (the safe side)
        self.assertAlmostEqual(self.c("image", "gpt-image-1-mini", {"quality": "auto"}, ans4, None)[1], 4 * 0.052)
        # the answer's own quality and size win over the request's
        ans = {"data": [{}], "quality": "medium", "size": "1024x1024"}
        self.assertAlmostEqual(self.c("image", "gpt-image-1.5", {"quality": "auto"}, ans, None)[1], 0.034)
        # xAI: flat per image, aliases included; the count from the answer, else the request's n
        self.assertAlmostEqual(self.c("image", "grok-imagine-image", {"n": 4}, ans4, None)[1], 0.08)
        self.assertAlmostEqual(self.c("image", "grok-imagine-image-pro", {"n": 2}, None, None)[1], 0.10)
        # not confirmed: unpriced
        self.assertIsNone(self.c("image", "dall-e-3", {"n": 4}, ans4, None)[1])
        self.assertIsNone(self.c("image", "gpt-image-2", {}, ans4, None)[1])     # token rows only
        self.assertIsNone(self.c("image", "imagen-x", {}, {"usage": IMG_USAGE}, None)[1])

    def test_speech(self):
        u, usd, est = self.c("speech", "tts-1", {"input": "hello world"}, None, None)
        self.assertAlmostEqual(usd, 11 * 15.00 / 1e6)
        self.assertTrue(est)
        self.assertAlmostEqual(self.c("speech", "tts-1-hd", {"input": "x" * 1000}, None, None)[1], 1000 * 30 / 1e6)
        u, usd, est = self.c("speech", "gpt-4o-mini-tts", {"input": "hi"}, None, {"input_tokens": 14, "output_tokens": 101})
        self.assertAlmostEqual(usd, (14 * 0.60 + 101 * 12.00) / 1e6)
        self.assertEqual((u.input, u.output, est), (14, 101, False))
        self.assertIsNone(self.c("speech", "gpt-4o-mini-tts", {"input": "hi"}, None, None)[1])   # audio only: no count

    def test_transcription(self):
        self.assertAlmostEqual(self.c("transcription", "whisper-1", {}, {"text": "hi", "duration": 90}, None)[1], 0.009)
        self.assertAlmostEqual(self.c("transcription", "whisper-1", {}, {"text": "hi", "usage": {"type": "duration",
                                                                                             "seconds": 30}}, None)[1], 0.003)
        self.assertAlmostEqual(self.c("transcription", "gpt-transcribe", {}, {"duration": 60.0}, None)[1], 0.0045)
        u, usd, _ = self.c("transcription", "gpt-4o-transcribe", {}, {"text": "hi", "usage": {
            "type": "tokens", "input_tokens": 14, "input_token_details": {"audio_tokens": 14}, "output_tokens": 45}}, None)
        self.assertAlmostEqual(usd, (14 * 2.50 + 45 * 10.00) / 1e6)
        self.assertEqual((u.input, u.output), (14, 45))
        self.assertIsNone(self.c("transcription", "whisper-1", {}, None, None)[1])   # text answer: no duration
        self.assertIsNone(self.c("transcription", "whisper-1", {}, {"duration": "x"}, None)[1])

    def test_odd_values_never_fail(self):
        for odd in (None, "x", [1], {"a": 1}, True, -3, float("nan")):
            for what in ("image", "speech", "transcription"):
                self.c(what, "gpt-image-1", {"n": odd, "input": odd, "quality": odd if not isinstance(odd, (list, dict)) else None},
                       {"data": odd, "usage": odd, "duration": odd}, None)

    def test_form_fields_across_chunks(self):
        form = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.mp3"\r\n\r\n' + b"\0" * 5000 + \
            b'\r\n--b\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-1\r\n--b--\r\n'
        f = unitprices.FormFields()
        for i in range(0, len(form), 7):
            f.feed(form[i:i + 7])
        self.assertEqual(f.fields, {"model": "whisper-1"})

    def test_kind(self):
        self.assertEqual(unitprices.kind("/v1/images/generations"), "image")
        self.assertEqual(unitprices.kind("/V1/Audio/Speech"), "speech")
        self.assertEqual(unitprices.kind("/v1/v1/audio/translations"), "transcription")
        self.assertIsNone(unitprices.kind("/v1/embeddings"))
        self.assertTrue(unitprices.priced("gpt-image-1") and unitprices.priced("tts-1") and unitprices.priced("whisper-1"))
        self.assertFalse(unitprices.priced("dall-e-3"))


class UnitPricedProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def img(r):
            body = await r.json()
            # the auditor's stand-in: one image of `bytes` base64 characters, usage at the end
            return web.Response(body=json.dumps({"created": 1, "data": [{"b64_json": "A" * body.get("bytes", 1000)}],
                                                 "usage": IMG_USAGE}).encode(), content_type="application/json")

        async def speech(r):
            await r.read()
            return web.Response(body=b"\0" * 1000, content_type="audio/mpeg")

        async def transcribe(r):
            fields = {}
            async for part in await r.multipart():
                fields[part.name] = (await part.read()).decode("latin-1")
            self.forms.append({k: v for k, v in fields.items() if k != "file"} | {"file_len": len(fields.get("file", ""))})
            if fields["model"] == "whisper-1":
                return web.json_response({"text": "hello there", "duration": 90.0})
            return web.json_response({"text": "hello there", "usage": {"type": "tokens", "input_tokens": 14,
                                                                     "output_tokens": 45, "total_tokens": 59}})
        self.forms = []
        app = web.Application(client_max_size=64 << 20)
        app.router.add_post("/v1/images/generations", img)
        app.router.add_post("/v1/audio/speech", speech)
        app.router.add_post("/v1/audio/transcriptions", transcribe)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        self.up = f"http://127.0.0.1:{up.port}"
        await self.start()

    async def start(self, agents=None):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True,
                            upstreams={"openai": self.up, "anthropic": self.up}, agents=agents or {})
        self.client = TestClient(TestServer(proxy_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def rows(self):
        engine = self.client.server.app[ENGINE]
        engine.store.flush()
        db = sqlite3.connect(engine.cfg.db)
        try:
            return db.execute("SELECT model, status, input, output, cost_usd, priced, rules FROM requests ORDER BY id").fetchall()
        finally:
            db.close()

    async def test_auditors_images_counted_at_any_size(self):
        for size in (1 << 20, 5 << 20):     # 5 MB: over the 4 MB the whole answer is kept for (F-003)
            r = await self.client.post("/t/initech/team/img/v1/images/generations", headers=AUTH,
                                       json={"model": "gpt-image-1", "prompt": "x", "bytes": size})
            self.assertEqual(len((await r.json())["data"][0]["b64_json"]), size)    # passed on unchanged
        rows = self.rows()
        self.assertEqual([r[:4] for r in rows], [("gpt-image-1", 200, 50, 6240)] * 2)
        for r in rows:
            self.assertAlmostEqual(r[4], IMG_USD)
            self.assertEqual(r[5], 1)

    async def test_speech_and_transcription(self):
        r = await self.client.post("/t/initech/team/voice/v1/audio/speech", headers=AUTH,
                                   json={"model": "tts-1", "input": "hello world", "voice": "alloy"})
        self.assertEqual(len(await r.read()), 1000)
        for model in ("whisper-1", "gpt-4o-transcribe"):
            form = aiohttp.FormData()
            form.add_field("file", b"\0" * 200_000, filename="a.mp3", content_type="audio/mpeg")   # before the model
            form.add_field("model", model)
            form.add_field("response_format", "verbose_json" if model == "whisper-1" else "json")
            r = await self.client.post("/t/initech/team/voice/v1/audio/transcriptions", data=form, headers=AUTH)
            self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([f["file_len"] for f in self.forms], [200_000, 200_000])   # the upload arrived whole
        (m1, _, i1, _, c1, p1, r1), (m2, _, _, o2, c2, p2, _), (m3, _, i3, o3, c3, p3, _) = self.rows()
        self.assertEqual((m1, i1, p1), ("tts-1", int(11 / 3.5), 1))
        self.assertAlmostEqual(c1, 11 * 15 / 1e6)
        self.assertIn("usage_estimated", r1)
        self.assertEqual((m2, p2), ("whisper-1", 1))
        self.assertAlmostEqual(c2, 0.009)
        self.assertEqual((m3, i3, o3, p3), ("gpt-4o-transcribe", 14, 45, 1))
        self.assertAlmostEqual(c3, (14 * 2.5 + 45 * 10) / 1e6)

    async def test_counts_toward_dollar_and_token_limits(self):
        # a call reserves its largest possible image first ($0.25, or 6,240 output tokens; audit F-002): limits that
        # fit one call but not two
        await self.start({"initech/img": config.AgentCfg(on_limit="block", max_usd_per_day=0.30),
                          "initech/tok": config.AgentCfg(on_limit="block", max_tokens_per_hour=7000)})
        statuses = []
        for agent in ("img", "img", "tok", "tok"):
            r = await self.client.post(f"/t/initech/team/{agent}/v1/images/generations", headers=AUTH,
                                       json={"model": "gpt-image-1", "prompt": "x"})
            statuses.append(r.status)
            self.client.server.app[ENGINE].store.flush()
        # $0.25 spent of $0.30 a day, 6,290 tokens of 7,000 an hour: the next one wouldn't fit
        self.assertEqual(statuses, [200, 429, 200, 429])

    async def test_unconfirmed_model_unpriced(self):
        await self.client.post("/t/initech/team/img/v1/images/generations", headers=AUTH,
                               json={"model": "dall-e-3", "prompt": "x"})
        await self.client.post("/t/initech/team/img/v1/audio/speech", headers=AUTH,
                               json={"model": "gpt-4o-mini-tts", "input": "hi", "voice": "alloy"})
        rows = self.rows()
        self.assertEqual([(r[0], r[2], r[3], r[4], r[5]) for r in rows],
                         [("dall-e-3", 50, 6240, 0.0, 0), ("gpt-4o-mini-tts", 0, 0, 0.0, 0)])


if __name__ == "__main__":
    unittest.main()
