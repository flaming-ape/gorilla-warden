# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The daily check (gw/updatecheck.py): signed manifest only, nothing sent, prices applied safely."""
import base64
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from gw import config, pricing, updatecheck
from gw.registry import Registry
from gw.vault import Vault

SK = Ed25519PrivateKey.generate()
KEYS = {"test-1": SK.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()}
NOW = 1_800_000_000          # after pricing.TABLE_DATE
ROW = {"provider": "anthropic", "input": 7.0, "output": 30.0, "cache_read": 0.7, "cache_write": 8.75,
       "min_cache_tokens": 1024}


def payload(**kw) -> dict:
    p = {"format": 1, "issued": NOW, "expires": NOW + 7 * 86400,
         "versions": [{"version": "0.6.0", "urgency": "normal", "rollout": 100, "notes": "Nothing for you to do.",
                       "downloads": [{"os": "windows", "url": "https://example.invalid/gw.exe", "sha256": "a" * 64}]}],
         "prices": {"claude-sonnet-5-5": ROW}}
    p.update(kw)
    return p


def sign(p, key=SK, kid="test-1") -> bytes:
    body = json.dumps(p).encode()
    return json.dumps({"key": kid, "payload": base64.b64encode(body).decode(),
                       "sig": base64.b64encode(key.sign(body)).decode()}).encode()


def reg():
    d = tempfile.mkdtemp()
    return Registry(os.path.join(d, "r.db"), Vault(os.path.join(d, "k")))


class VerifyTest(unittest.TestCase):
    def test_price_table_keeps_the_long_prompt_card(self):
        """A signed table without long-prompt fields (from before make_manifest wrote them): applying it dropped Haiku
        5.5's second rate card, so prompts over 100K tokens were priced at a fifth. A table may also carry them."""
        row = {"provider": "anthropic", "input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125}
        p = updatecheck.prices_from({"prices": {"claude-haiku-5-5": row}})["claude-haiku-5-5"]
        self.assertEqual((p.long_from, p.long_mult), (100_000, 5.0))
        p = updatecheck.prices_from({"prices": {"claude-haiku-5-5": {**row, "long_from": 200_000, "long_mult": 2.0}}})
        self.assertEqual((p["claude-haiku-5-5"].long_from, p["claude-haiku-5-5"].long_mult), (200_000, 2.0))
        good = payload()
        good["prices"] = {"claude-haiku-5-5": {**row, "long_from": 100_000, "long_mult": 5.0}}
        updatecheck.verify(sign(good), KEYS)
        for bad in ({"long_from": -1}, {"long_mult": 0.5}, {"long_from": 1.5}):
            good["prices"] = {"claude-haiku-5-5": {**row, **bad}}
            with self.assertRaises(ValueError, msg=bad):
                updatecheck.verify(sign(good), KEYS)

    def test_good_file(self):
        self.assertEqual(updatecheck.verify(sign(payload()), KEYS)["issued"], NOW)

    def test_refused(self):
        env = json.loads(sign(payload()))
        env["payload"] = base64.b64encode(json.dumps(payload(prices={})).encode()).decode()   # changed contents
        cases = {"changed": json.dumps(env).encode(),
                 "other key": sign(payload(), Ed25519PrivateKey.generate()),
                 "unknown key id": sign(payload(), kid="nope"),
                 "not json": b"<html>",
                 "nan price": sign(payload(prices={"m": {**ROW, "input": float("nan")}})),
                 "negative price": sign(payload(prices={"m": {**ROW, "output": -1}})),
                 "bad provider": sign(payload(prices={"m": {**ROW, "provider": "evil"}})),
                 "extra field": sign(payload(prices={"m": {**ROW, "note": "x"}})),
                 "bad model name": sign(payload(prices={"<script>": ROW})),
                 "http download": sign(payload(versions=[{"version": "0.6.0", "downloads": [
                     {"os": "linux", "url": "http://x/y", "sha256": "a" * 64}]}])),
                 "bad version": sign(payload(versions=[{"version": "1.0.0-beta"}])),
                 "expires before issued": sign(payload(expires=NOW - 1))}
        deep = b"[" * 100_000   # nested this deep, json raised RecursionError instead of a plain refusal
        cases.update({"envelope nested too deep": deep, "payload nested too deep": json.dumps(
            {"key": "test-1", "payload": base64.b64encode(deep).decode(), "sig": base64.b64encode(SK.sign(deep)).decode()})})
        for name, raw in cases.items():
            with self.subTest(name), self.assertRaises(updatecheck.ManifestError):
                updatecheck.verify(raw, KEYS)

    def test_release_build_refuses_a_plain_download_from_this_computer(self):
        """Test builds may download over plain http from the same computer (initech, Nov 23, option B, test builds only);
        the real program never does: https only, this computer included."""
        for url in ("http://127.0.0.1:8799/gorilla-warden-9.9.9-macos-arm64.pkg", "http://localhost:8799/x.zip",
                    "http://[::1]:8799/x.exe"):
            raw = sign(payload(versions=[{"version": "9.9.9", "downloads": [
                {"os": "macos", "url": url, "sha256": "a" * 64}]}]))
            with self.subTest(url), self.assertRaises(updatecheck.ManifestError):
                updatecheck.verify(raw, KEYS)

    def test_release_constants_are_the_real_ones(self):
        """A test build changes gw/updatecheck.py (keys, list address, the local-download exception) on a branch
        that is never merged. This test fails on such a branch, so the gate stops it from reaching main, which
        releases are built from."""
        self.assertEqual(updatecheck.RELEASE_KEYS, {
            "gw-1": "c1cc25c6743ac8074655fe91b0865cf4d05fea638850dd836519269fc1af27fc",
            "gw-2": "22c321a684d7a82d5a1c96465f88ea7ec4672ae47205bf4932f0e7b779d28c00"})
        self.assertEqual(updatecheck.MANIFEST_URL,
                         "https://raw.githubusercontent.com/flaming-ape/gorilla-warden/update-file/manifest.json")
        self.assertEqual(updatecheck.RELEASE_MANIFEST_URL,
                         "https://github.com/flaming-ape/gorilla-warden/releases/latest/download/manifest.json")
        self.assertEqual(updatecheck.RELEASE_PAGE, "https://github.com/flaming-ape/gorilla-warden/releases/latest")
        with open(updatecheck.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("PROOF BUILD", src)
        self.assertNotIn("TEST BUILD", src)
        self.assertNotIn("http://127.0.0.1:8799", src)

    def test_no_key_built_in_means_no_check(self):
        with self.assertRaises(updatecheck.ManifestError):
            updatecheck.verify(sign(payload()), {})
        self.assertFalse(updatecheck.available({}))


class StoredTest(unittest.TestCase):
    def tearDown(self):
        pricing.set_overrides({})
        updatecheck._applied[0] = None

    def test_newer_kept_older_and_expired_refused(self):
        r = reg()
        updatecheck.accept(r, sign(payload()), NOW, KEYS)
        with self.assertRaisesRegex(updatecheck.ManifestError, "older"):
            updatecheck.accept(r, sign(payload(issued=NOW - 10)), NOW, KEYS)
        with self.assertRaisesRegex(updatecheck.ManifestError, "expired"):
            updatecheck.accept(r, sign(payload(issued=NOW + 1, expires=NOW + 2)), NOW + 3, KEYS)
        updatecheck.accept(r, sign(payload(issued=NOW + 5)), NOW + 5, KEYS)
        self.assertEqual(updatecheck.stored(r, KEYS)["issued"], NOW + 5)

    def test_prices_applied_and_checked_again(self):
        r = reg()
        before = pricing.price_of("claude-sonnet-5-5")
        updatecheck.accept(r, sign(payload()), NOW, KEYS)
        self.assertEqual(updatecheck.apply_stored(r, KEYS), 1)
        p = pricing.price_of("claude-sonnet-5-5-20261001")        # dated snapshot too
        self.assertEqual((p.input, p.output), (7.0, 30.0))
        self.assertAlmostEqual(pricing.cost("claude-sonnet-5-5", pricing.Usage(input=1_000_000)), 7.0)
        self.assertEqual(pricing.price_of("claude-haiku-4-5"), pricing.PRICES["claude-haiku-4-5"])  # others unchanged
        # the stored copy is tampered with on disk: this process stops using it
        env = json.loads(r.get_setting("manifest"))
        env["payload"] = base64.b64encode(json.dumps(payload(prices={"claude-sonnet-5-5": {**ROW, "input": 0}}))
                                          .encode()).decode()
        r.set_setting("manifest", json.dumps(env))
        self.assertEqual(updatecheck.apply_stored(r, KEYS), 0)
        self.assertEqual(pricing.price_of("claude-sonnet-5-5"), before)

    def test_kept_table_made_before_an_announced_change_does_not_hide_it(self):
        # a table issued Nov 2026 with Argon at its November price; from Dec 1 the scheduled rise applies
        r = reg()
        nov = 1795000000
        argon = {"provider": "google", "input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.0}
        updatecheck.accept(r, sign(payload(issued=nov, expires=nov + 86400, prices={"gemini-4-argon": argon})),
                           nov, KEYS)
        self.assertEqual(updatecheck.apply_stored(r, KEYS), 1)
        self.assertEqual(pricing.price_of("gemini-4-argon", nov).input, 2.0)
        self.assertEqual(pricing.price_of("gemini-4-argon", 1796083200).input, 4.0)

    def test_table_older_than_the_build_is_ignored(self):
        r = reg()
        old = pricing.TABLE_DATE - 86400
        updatecheck.accept(r, sign(payload(issued=old, expires=old + 10)), old, KEYS)
        self.assertEqual(updatecheck.apply_stored(r, KEYS), 0)
        self.assertEqual(pricing.price_of("claude-sonnet-5-5"), pricing.PRICES["claude-sonnet-5-5"])


class ReviewTest(unittest.TestCase):
    """Defects found by the review of the first version (each failed on it)."""
    def tearDown(self):
        pricing.set_overrides({})
        updatecheck._applied[0] = None

    def test_bom_cannot_wipe_the_kept_file(self):
        r = reg()
        updatecheck.accept(r, sign(payload(issued=NOW + 5)), NOW + 5, KEYS)
        with self.assertRaises(updatecheck.ManifestError):
            updatecheck.accept(r, b"\xef\xbb\xbf" + sign(payload(issued=NOW + 6)), NOW + 6, KEYS)
        with self.assertRaises(updatecheck.ManifestError):
            updatecheck.accept(r, sign(payload(issued=NOW + 6)).decode().encode("utf-16"), NOW + 6, KEYS)
        self.assertEqual(updatecheck.stored(r, KEYS)["issued"], NOW + 5)
        with self.assertRaisesRegex(updatecheck.ManifestError, "older"):
            updatecheck.accept(r, sign(payload()), NOW + 6, KEYS)

    def test_huge_numbers_and_trailing_newlines_refused(self):
        for p in (payload(issued=10**400), payload(prices={"m": {**ROW, "input": 10**400}}),
                  payload(prices={"gpt-5\n": ROW}), payload(versions=[{"version": "0.6.0\n"}])):
            with self.subTest(p), self.assertRaises(updatecheck.ManifestError):
                updatecheck.verify(sign(p), KEYS)

    def test_future_issue_date_refused(self):
        r = reg()
        with self.assertRaisesRegex(updatecheck.ManifestError, "future"):
            updatecheck.accept(r, sign(payload(issued=NOW + 3 * 86400, expires=NOW + 9 * 86400)), NOW, KEYS)
        updatecheck.accept(r, sign(payload()), NOW, KEYS)          # later real files still accepted

    def test_zero_price_refused(self):
        """A signed table could price a model at 0, and dollar caps stopped applying to it. Cache rates may be 0."""
        for k in ("input", "output"):
            with self.subTest(k), self.assertRaises(updatecheck.ManifestError):
                updatecheck.verify(sign(payload(prices={"claude-sonnet-5-5": {**ROW, k: 0}})), KEYS)
        updatecheck.verify(sign(payload(prices={"m": {**ROW, "cache_read": 0, "cache_write": 0}})), KEYS)

    def test_expired_list_offers_no_update(self):
        """The dashboard offered an update from an expired kept list (gw/updater.py pick() skips it); its prices
        still count."""
        r = reg()
        updatecheck.accept(r, sign(payload(expires=NOW + 86400)), NOW, KEYS)
        with mock.patch.object(updatecheck, "current_version", return_value="0.5.0"), \
                mock.patch("time.time", return_value=NOW + 3600):
            self.assertEqual(updatecheck.summary(r, "w1", keys=KEYS)["offer"]["version"], "0.6.0")
        with mock.patch.object(updatecheck, "current_version", return_value="0.5.0"), \
                mock.patch("time.time", return_value=NOW + 2 * 86400):
            s = updatecheck.summary(r, "w1", keys=KEYS)
        self.assertIsNone(s["offer"])
        self.assertEqual(s["prices"], 1)

    def test_list_dated_ahead_does_not_block_correct_ones(self):
        """A list issued up to SKEW_S ahead was kept, then every correct list for up to a day was refused as
        "older". Replays of lists older than a properly dated kept one are still refused."""
        r = reg()
        updatecheck.accept(r, sign(payload(issued=NOW + 80000, expires=NOW + 9 * 86400)), NOW, KEYS)
        updatecheck.accept(r, sign(payload(issued=NOW + 3600)), NOW + 3700, KEYS)     # fetched after signing
        self.assertEqual(updatecheck.stored(r, KEYS)["issued"], NOW + 3600)
        with self.assertRaisesRegex(updatecheck.ManifestError, "older"):
            updatecheck.accept(r, sign(payload(issued=NOW + 3500)), NOW + 7200, KEYS)

    def test_applied_cache_follows_the_keys(self):
        r = reg()
        updatecheck.accept(r, sign(payload()), NOW, KEYS)
        self.assertEqual(updatecheck.apply_stored(r, KEYS), 1)
        self.assertEqual(updatecheck.apply_stored(r, {}), 0)


class OfferTest(unittest.TestCase):
    def test_offer(self):
        p = updatecheck._check(payload(versions=[
            {"version": "0.6.0", "rollout": 100, "notes": "a"}, {"version": "0.7.0", "rollout": 0, "notes": "b"},
            {"version": "0.5.1", "rollout": 100}]))
        self.assertEqual(updatecheck.offer(p, "0.5.0", "w1")["version"], "0.6.0")       # 0.7.0 at 0%
        self.assertIsNone(updatecheck.offer(p, "0.6.0", "w1"))
        self.assertIsNone(updatecheck.offer(p, None, "w1"))                             # source checkout
        p["versions"][1]["urgency"] = "urgent"                                          # urgent: everyone
        self.assertEqual(updatecheck.offer(p, "0.5.0", "w1")["urgency"], "urgent")

    def test_rollout_slice_is_about_its_share(self):
        n = sum(updatecheck.in_rollout(f"w{i}", "0.6.0", 10) for i in range(4000))
        self.assertTrue(300 < n < 500, n)
        self.assertEqual(updatecheck.in_rollout("w1", "0.6.0", 10), updatecheck.in_rollout("w1", "0.6.0", 10))


class FetchTest(unittest.IsolatedAsyncioTestCase):
    """The request itself: one plain GET that says nothing about the install."""
    async def asyncSetUp(self):
        self.seen = []
        self.body = sign(payload(issued=int(time.time()), expires=int(time.time()) + 86400))

        async def manifest(request):
            self.seen.append((request.method, request.path_qs, dict(request.headers), await request.read()))
            return web.Response(body=self.body)

        async def redirect(request):
            raise web.HTTPFound("/manifest.json")

        async def to_plain(request):
            raise web.HTTPFound("http://example.invalid/manifest.json")
        app = web.Application()
        app.router.add_get("/manifest.json", manifest)
        app.router.add_get("/latest", redirect)
        app.router.add_get("/plain", to_plain)
        self.srv = TestClient(TestServer(app))
        await self.srv.start_server()
        self.r = reg()

    async def asyncTearDown(self):
        await self.srv.close()

    async def test_sends_nothing_about_the_install(self):
        self.r.set_setting("ui_secret_canary", "canary")
        st = await updatecheck.check_once(self.r, str(self.srv.make_url("/latest")), KEYS)
        self.assertIsNone(st["error"])
        self.assertEqual(len(self.seen), 1)
        method, path, headers, body = self.seen[0]
        self.assertEqual((method, path, body), ("GET", "/manifest.json", b""))
        self.assertEqual(headers.get("User-Agent"), updatecheck.USER_AGENT)
        self.assertLessEqual(set(headers), {"Host", "User-Agent", "Accept", "Accept-Encoding"})
        self.assertNotIn("canary", json.dumps(headers))
        self.assertIsNotNone(updatecheck.stored(self.r, KEYS))

    async def test_https_redirect_to_this_computer_refused(self):
        """Plain http to 127.0.0.1 was allowed on every hop, so an https server could redirect the check to a
        local service. Only a local http start address may use it."""
        from yarl import URL
        asked = []

        class Resp:
            def __init__(self, url):
                self.url, self.status, self.headers = URL(url), 302, {"Location": "http://127.0.0.1:8780/api/x"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Session:
            def get(self, url, **kw):
                asked.append(url)
                return Resp(url)
        with self.assertRaisesRegex(updatecheck.ManifestError, "https"):
            await updatecheck.fetch(Session(), "https://mirror.example/m.json")
        self.assertEqual(asked, ["https://mirror.example/m.json"])

    async def test_failures_recorded_in_plain_english(self):
        self.body = b"x" * (updatecheck.MAX_BYTES + 10)
        st = await updatecheck.check_once(self.r, str(self.srv.make_url("/manifest.json")), KEYS)
        self.assertIn("larger", st["error"])
        st = await updatecheck.check_once(self.r, str(self.srv.make_url("/missing")), KEYS)
        # plain words, the number only on the Advanced line (the initech's Windows check, Nov 21)
        self.assertEqual(st["error"], "no update information was found")
        self.assertEqual(st["error_advanced"], "the update server answered HTTP 404")
        self.assertEqual(updatecheck.summary(self.r, "w")["error_advanced"], "the update server answered HTTP 404")
        st = await updatecheck.check_once(self.r, "http://example.invalid/m.json", KEYS)
        self.assertIn("https", st["error"])
        st = await updatecheck.check_once(self.r, str(self.srv.make_url("/plain")), KEYS)   # refused before the hop
        self.assertIn("https", st["error"])
        self.assertIsNone(updatecheck.stored(self.r, KEYS))
        self.assertFalse(updatecheck.due(self.r, time.time()))     # a failed try still waits a day

    async def test_no_numbers_in_the_plain_line(self):
        async def boom(request):
            return web.Response(status=503)
        app = web.Application()
        app.router.add_get("/m.json", boom)
        async with TestClient(TestServer(app)) as c:
            st = await updatecheck.check_once(self.r, str(c.make_url("/m.json")), KEYS)
        self.assertEqual((st["error"], st["error_advanced"]),
                         ("the update server didn't answer as expected", "the update server answered HTTP 503"))
        st = await updatecheck.check_once(self.r, "http://127.0.0.1:9/m.json", KEYS)    # nothing listens
        self.assertEqual(st["error"], "couldn't reach the update server")
        self.assertTrue(st["error_advanced"])
        self.assertNotRegex(st["error"], r"\d|Error")
        r = reg()                                    # a success clears both
        r.set_setting("updates_status", json.dumps({"error": "x", "error_advanced": "y"}))
        st = await updatecheck.check_once(r, str(self.srv.make_url("/manifest.json")), KEYS)
        self.assertEqual((st["error"], st["error_advanced"]), (None, None))

    def test_an_old_saved_404_shows_in_todays_words(self):
        r = reg()
        r.set_setting("updates_status", json.dumps({"last_try": NOW, "error": "the update server answered 404"}))
        s = updatecheck.summary(r, "w")
        self.assertEqual((s["error"], s["error_advanced"]),
                         ("no update information was found", "the update server answered HTTP 404"))
        r.set_setting("updates_status", json.dumps({"last_try": NOW, "error": "the update server answered 500"}))
        self.assertEqual(updatecheck.summary(r, "w")["error"], "the update server didn't answer as expected")

    def test_due(self):
        r = reg()
        self.assertTrue(updatecheck.due(r, NOW))
        r.set_setting("updates_status", json.dumps({"last_try": NOW}))
        self.assertFalse(updatecheck.due(r, NOW + 3600))
        self.assertTrue(updatecheck.due(r, NOW + 86400))


class AddressesTest(unittest.IsolatedAsyncioTestCase):
    """1.1 #11: the branch copy first, the newest release's copy when the branch's can't be had; a mirror alone."""
    async def asyncSetUp(self):
        self.good = sign(payload(issued=int(time.time()), expires=int(time.time()) + 86400))
        self.seen, self.answers = [], {}

        async def h(request):
            self.seen.append(request.path)
            a = self.answers.get(request.path, 404)
            return web.Response(status=a) if isinstance(a, int) else web.Response(body=a)
        app = web.Application()
        app.router.add_get("/{name}", h)
        self.srv = TestServer(app)
        await self.srv.start_server()
        self.addAsyncCleanup(self.srv.close)
        base = f"http://127.0.0.1:{self.srv.port}"
        for name, path in (("MANIFEST_URL", "/branch"), ("RELEASE_MANIFEST_URL", "/release")):
            pt = mock.patch.object(updatecheck, name, base + path)
            pt.start()
            self.addCleanup(pt.stop)
        self.r = reg()

    def test_addresses(self):
        self.assertEqual(updatecheck.addresses(), (updatecheck.MANIFEST_URL, updatecheck.RELEASE_MANIFEST_URL))
        self.assertEqual(updatecheck.addresses(updatecheck.MANIFEST_URL), updatecheck.addresses())
        self.assertEqual(updatecheck.addresses("https://mirror.example/m.json"), ("https://mirror.example/m.json",))

    async def test_branch_copy_used_release_not_asked(self):
        self.answers = {"/branch": self.good, "/release": self.good}
        st = await updatecheck.check_once(self.r, updatecheck.MANIFEST_URL, KEYS)
        self.assertIsNone(st["error"])
        self.assertEqual(self.seen, ["/branch"])

    async def test_release_copy_when_branch_missing(self):
        self.answers = {"/release": self.good}
        st = await updatecheck.check_once(self.r, updatecheck.MANIFEST_URL, KEYS)
        self.assertIsNone(st["error"])
        self.assertEqual(self.seen, ["/branch", "/release"])
        self.assertIsNotNone(updatecheck.stored(self.r, KEYS))

    async def test_release_copy_when_branch_copy_not_ours(self):
        self.answers = {"/branch": sign(payload(), key=Ed25519PrivateKey.generate()), "/release": self.good}
        st = await updatecheck.check_once(self.r, updatecheck.MANIFEST_URL, KEYS)
        self.assertIsNone(st["error"])
        self.assertEqual(updatecheck.stored(self.r, KEYS)["issued"], json.loads(
            base64.b64decode(json.loads(self.good)["payload"]))["issued"])

    async def test_both_fail_first_failure_said(self):
        self.answers = {"/release": b"not a signed file"}
        st = await updatecheck.check_once(self.r, updatecheck.MANIFEST_URL, KEYS)
        self.assertEqual(st["error"], "no update information was found")    # the branch's 404, not the release's
        self.assertEqual(self.seen, ["/branch", "/release"])
        self.assertIsNone(updatecheck.stored(self.r, KEYS))

    async def test_mirror_alone(self):
        self.answers = {"/mirror": self.good}
        st = await updatecheck.check_once(self.r, f"http://127.0.0.1:{self.srv.port}/mirror", KEYS)
        self.assertIsNone(st["error"])
        self.assertEqual(self.seen, ["/mirror"])
        self.answers = {"/release": self.good}
        st = await updatecheck.check_once(self.r, f"http://127.0.0.1:{self.srv.port}/mirror", KEYS)
        self.assertEqual(self.seen, ["/mirror", "/mirror"])          # a failing mirror never falls back to GitHub


class ConfigTest(unittest.TestCase):
    def load(self, text):
        p = os.path.join(tempfile.mkdtemp(), "c.toml")
        with open(p, "w") as f:
            f.write(text)
        return config.load(p)

    def test_settings(self):
        c = self.load('[updates]\ncheck = "off"\nurl = "https://mirror.example/m.json"\n')
        self.assertEqual((c.updates_check, c.updates_url), ("off", "https://mirror.example/m.json"))
        self.assertEqual(config.load(None).updates_check, "notify")
        for bad in ('check = "never"', 'url = "http://mirror.example/m.json"', 'url = "https://u:p@x/m"'):
            with self.subTest(bad), self.assertRaises(config.ConfigError):
                self.load(f"[updates]\n{bad}\n")


if __name__ == "__main__":
    unittest.main()


class TestWardensNeverDownloadTest(unittest.IsolatedAsyncioTestCase):
    """The check is built in (Nov 16): an installed dashboard downloads the file; a test Warden (the unit tests,
    any harness with GW_NO_DESKTOP_ALERTS) never reaches GitHub."""

    async def run_loop(self, env: dict) -> list:
        import asyncio
        from gw import ui as ui_mod, updater
        from gw.events import EventHub
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "q.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(reg.close)
        u = ui_mod.UI(cfg, reg, EventHub())
        self.addCleanup(u.db.close)
        calls = []

        async def check_once(reg, url, **kw):
            calls.append(url)
            return {}
        app = web.Application()
        with mock.patch.dict(os.environ, env), mock.patch.object(updatecheck, "check_once", check_once), \
                mock.patch.object(u, "_installs", return_value=False), \
                mock.patch.object(updater, "service_data_dir", return_value=None):
            for k in updatecheck.TEST_SWITCHES:
                if not env.get(k):
                    os.environ.pop(k, None)
            await u.update_check(app)
            await asyncio.sleep(0.2)
            app["update_check"].cancel()
        return calls

    async def test_installed_downloads_test_does_not(self):
        self.assertTrue(updatecheck.available())          # the release keys are built in
        self.assertEqual(await self.run_loop({}), [updatecheck.MANIFEST_URL])
        self.assertEqual(await self.run_loop({"GW_NO_UPDATE_CHECK": "1"}), [])
        self.assertEqual(await self.run_loop({"GW_NO_DESKTOP_ALERTS": "1"}), [])
        self.assertTrue(os.environ.get("GW_NO_UPDATE_CHECK"))   # tests/__init__.py; restored after each run
