# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Config values that loaded before but broke later (review, Oct 7): every one must be a one-line start-up
error (ConfigError), never a traceback, a crash at request time, or a limit that silently never applies."""
import glob
import json
import os
import tempfile
import unittest

from gw import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigValidationTest(unittest.TestCase):
    def load(self, text):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "gw.toml")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return config.load(p)

    def refused(self, text, *words):
        with self.assertRaises(config.ConfigError) as e:
            self.load(text)
        for w in words:
            self.assertIn(w, str(e.exception))
        return str(e.exception)

    def test_settings_saved_with_a_bom_load(self):
        """Probe round 31: Notepad on Windows 10 before 1903 (still in LTSC 2019) saves an edited UTF-8 file with a
        byte-order mark, and the key path written there holds the user's name (C:/Users/Ana María/...). The BOM
        made the whole file "not valid TOML", so the app didn't start after a hand edit."""
        key = "C:/Users/Ana Mar\u00eda O'Brien/AppData/Local/GorillaWarden/keys/master-0123456789ab.key"
        c = self.load("\ufeff[server]\nport = 8791\nkey_path = " + json.dumps(key, ensure_ascii=False) + "\n")
        self.assertEqual((c.port, c.key_path), (8791, key))
        d = tempfile.mkdtemp()      # saved as "ANSI" (cp1252) instead: a plain message, not a codec error
        p = os.path.join(d, "gw.toml")
        with open(p, "wb") as f:
            f.write(b'[server]\nkey_path = "C:/Users/Mar\xeda/k.key"\n')
        with self.assertRaises(config.ConfigError) as e:
            config.load(p)
        self.assertIn("line 2 isn't UTF-8", str(e.exception))

    def test_nan_inf_and_negative_numbers_are_errors(self):
        # max_wait_s = nan stopped the proxy's event loop at the first queued request ("cannot convert float NaN
        # to integer" in the selector); inf kept cached answers forever; -1 refused every queued request at once
        for sec, key in (("server", "keep_days"), ("rules", "exact_cache_ttl_s"), ("admission", "max_wait_s")):
            for v in ("nan", "inf", "-inf", "-1"):
                self.refused(f"[{sec}]\n{key} = {v}\n", key, "0 or more")
        self.assertEqual(self.load("[admission]\nmax_wait_s = 0\n").admission_max_wait_s, 0)

    def test_provider_wait(self):
        # Dec 2: how long a silent provider is waited for; 0 would give up on every request at once
        self.assertIsNone(self.load("").provider_wait_s)
        self.assertEqual(self.load("[server]\nprovider_wait_s = 1800\n").provider_wait_s, 1800.0)
        self.assertEqual(self.load("[server]\nprovider_wait_s = 90.5\n").provider_wait_s, 90.5)
        for v in ("nan", "inf", "-1", "0", "0.5"):
            self.refused(f"[server]\nprovider_wait_s = {v}\n", "provider_wait_s", "1 or more")
        self.refused('[server]\nprovider_wait_s = "600"\n', "provider_wait_s")

    def test_machine_caps(self):
        c = self.load("[machine]\nmax_usd_per_day = 100.0\nmax_tokens_per_hour = 5000000\n")
        self.assertEqual((c.machine.max_usd_per_day, c.machine.max_tokens_per_hour), (100.0, 5000000))
        self.assertIsNone(self.load("").machine.max_usd_per_day)
        self.refused("[machine]\nmax_usd_per_dya = 1\n", "[machine]", "max_usd_per_dya")
        self.refused("[machine]\nmax_usd_per_day = -1\n", "max_usd_per_day")
        self.refused('[machine]\non_limit = "block"\n', "on_limit")    # follows each agent's on_limit

    def test_upstream_must_be_an_http_address(self):
        self.refused('[upstreams]\nopenai = 5\n', "[upstreams] openai", "http://127.0.0.1:8791")   # was AttributeError
        self.refused('[upstreams]\nopenai = "ftp://127.0.0.1:8791"\n', "openai")
        self.refused('[upstreams]\nopenai = "api.example.com"\nallow_nonlocal = true\n', "openai")
        msg = self.refused('[upstreams]\nopenai = "ftp://u:secret@127.0.0.1"\n', "openai")
        self.assertNotIn("secret", msg)
        msg = self.refused('[upstreams]\nopenai = "fake-key-pasted-here"\n', "openai")   # a key on the wrong line
        self.assertNotIn("fake-key-pasted", msg)
        c = self.load('[upstreams]\nopenai = "http://[::1]:8791"\nanthropic = "https://localhost"\n')
        self.assertEqual(c.upstreams["openai"], "http://[::1]:8791")

    def test_upstream_trailing_slash_dropped(self):
        """Before, "http://127.0.0.1:8791/" was kept as written and the request's path appended to it: every
        request went to //v1/chat/completions, which the server answered with 404."""
        c = self.load('[upstreams]\nopenai = "http://127.0.0.1:8791/"\nanthropic = "http://127.0.0.1:8791//"\n')
        self.assertEqual((c.upstreams["openai"], c.upstreams["anthropic"]),
                         ("http://127.0.0.1:8791", "http://127.0.0.1:8791"))

    def test_agent_names_that_never_match_are_errors(self):
        # limits under these names were never applied: the lookup only tries tenant/agent, tenant/* and */*
        for name in ("initech", "*/coder", "/coder", "initech/"):
            self.refused(f'[agents."{name}"]\nmax_usd_per_day = 1.0\non_limit = "block"\n', name, "<tenant>/<agent>")
        c = self.load('[agents."initech/*"]\n[agents."*/*"]\n[agents."initech/coder"]\n[agents."initech/team/bot"]\n')
        self.assertEqual(sorted(c.agents), ["*/*", "initech/*", "initech/coder", "initech/team/bot"])   # X-GW-Agent: team/bot

    def test_allowed_hosts_are_host_names(self):
        # compared with the Host header's name, port taken off: these loaded and never matched (1 became "1")
        for v in ('["warden.lan:8780"]', '["http://warden.lan"]', '[1]', '[""]', '[{a = 1}]'):
            self.refused(f"[ui]\nallowed_hosts = {v}\n", "allowed_hosts", "host names")
        self.assertEqual(self.load('[ui]\nallowed_hosts = ["Warden.LAN"]\n').ui_allowed_hosts, ["warden.lan"])

    def test_names_differing_only_in_case_or_spaces_are_errors(self):
        # names match ignoring case (Config.canonical): "initech/bot" capped at $1 and "Initech/Bot" uncapped were one agent
        # whose cap depended on how it spelt its name; "initech/bot " never matched (header names arrive trimmed)
        self.refused('[agents."initech/bot"]\nmax_usd_per_day = 1.0\n[agents."Initech/Bot"]\n', "initech/bot", "Initech/Bot", "case")
        self.refused('[agents."initech/*"]\n[agents."INITECH/*"]\n', "case")
        self.refused('[tenants."initech"]\nmax_usd_per_day = 1.0\n[tenants."Initech"]\n', "case")
        self.refused('[agents."initech/bot "]\nmax_usd_per_day = 1.0\n', "spaces")
        self.refused('[tenants." initech"]\nmax_usd_per_day = 1.0\n', "spaces")
        c = self.load('[agents."initech/bot"]\n[agents."initech/*"]\n[agents."initech/my bot"]\n[tenants."initech"]\n')
        self.assertEqual(len(c.agents), 3)

    def test_empty_host_or_database_is_an_error(self):
        # host "" listens on every network; db "" is a throwaway database per process (limits not shared)
        for sec, key in (("server", "host"), ("server", "db"), ("ui", "host")):
            self.refused(f'[{sec}]\n{key} = ""\n', f"[{sec}] {key}")

    def test_shipped_examples_still_load(self):
        files = glob.glob(os.path.join(ROOT, "examples", "*.toml"))
        self.assertTrue(files)
        for p in files:
            try:
                config.load(p)
            except config.ConfigError as e:
                if "is not local" not in str(e):     # examples for real providers need allow_nonlocal
                    raise


class LocalUrlTest(unittest.TestCase):
    def test_ipv6_hosts_get_brackets(self):
        """Probe round 19: with ui_host "::1" the app printed and opened http://::1:8780, and with "::" it opened
        127.0.0.1, where nothing answers (asyncio listens on IPv6 only there)."""
        self.assertEqual(config.local_url("::1", 8780), "http://[::1]:8780")
        self.assertEqual(config.local_url("::", 8780), "http://[::1]:8780")
        self.assertEqual(config.local_url("0.0.0.0", 8790), "http://127.0.0.1:8790")
        self.assertEqual(config.local_url("127.0.0.1", 8790), "http://127.0.0.1:8790")
        self.assertEqual(config.local_url("fd00::5", 8790), "http://[fd00::5]:8790")


class UpstreamTrailingSlashTest(unittest.IsolatedAsyncioTestCase):
    async def test_request_reaches_the_chat_path(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from gw.proxy import make_app

        async def chat(_r):
            return web.json_response({"id": "x", "object": "chat.completion", "model": "gpt-5-mini",
                                      "choices": [{"index": 0, "finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": "ok"}}],
                                      "usage": {"prompt_tokens": 3, "completion_tokens": 1}})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        up = TestServer(app)
        await up.start_server()
        self.addAsyncCleanup(up.close)
        d = tempfile.mkdtemp()
        p = os.path.join(d, "gw.toml")
        with open(p, "w", encoding="utf-8") as f:
            f.write(f'[server]\ndb = {json.dumps(os.path.join(d, "t.db"))}\ntest_mode = true\n'
                    f'[upstreams]\nopenai = "http://127.0.0.1:{up.port}/"\n')
        client = TestClient(TestServer(make_app(config.load(p))))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        r = await client.post("/v1/chat/completions", headers={"Authorization": "Bearer fake-slash-1"},
                              json={"model": "gpt-5-mini", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status, 200)


if __name__ == "__main__":
    unittest.main()
