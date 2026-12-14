# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""[server] outbound_proxy: a company's web proxy for Warden's own outgoing connections (providers, Test connection,
the daily check). Addresses on this computer never use it; without the setting nothing changes."""
import asyncio
import json
import os
import tempfile
import types
import unittest

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from gw import config, conntest, tls, updatecheck
from gw.proxy import make_app as proxy_app

KEY = "fake-outbound-proxy-123"
BODY = {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]}
ANSWER = {"id": "c1", "object": "chat.completion", "model": "gpt-5",
          "choices": [{"index": 0, "message": {"role": "assistant", "content": "via the proxy"},
                       "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}}


class FakeWebProxy:
    """A forward proxy that answers itself: records each request line, answers absolute-form requests like a
    provider would, and CONNECT with `connect_status` (407: sign-in required)."""

    def __init__(self, connect_status: int = 407):
        self.lines: list[str] = []
        self.auth: list[str] = []
        self.models: list = []     # the model each JSON request body asked for
        self.connect_status = connect_status

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def close(self):
        self.server.close()
        await self.server.wait_closed()

    async def handle(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            self.lines.append(head[0])
            headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in head[1:] if h)}
            self.auth.append(headers.get("authorization", ""))
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            if body:
                self.models.append(json.loads(body).get("model"))
            if head[0].startswith("CONNECT "):
                status, body = self.connect_status, b""
            elif conntest.NOT_A_KEY in headers.get("authorization", ""):
                status, body = 401, b'{"error": {"message": "bad key"}}'
            elif head[0].startswith("GET "):
                status, body = 200, b'{"object": "list", "data": [{"id": "gpt-5"}]}'
            else:
                status, body = 200, json.dumps(ANSWER).encode()
            writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                         "Connection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


class ConfigTest(unittest.TestCase):
    def load(self, value: str) -> config.Config:
        return config.load("gw.toml", data=f"[server]\noutbound_proxy = {json.dumps(value)}\n".encode())

    def test_default_is_none(self):
        self.assertIsNone(config.load("gw.toml", data=b"").outbound_proxy)

    def test_http_address_accepted(self):
        self.assertEqual(self.load("http://10.1.2.3:3128").outbound_proxy, "http://10.1.2.3:3128")
        self.assertEqual(self.load("http://webproxy/").outbound_proxy, "http://webproxy/")

    def test_bad_addresses_refused_without_echo(self):
        for bad in ("https://10.1.2.3:3128", "socks5://10.1.2.3:1080", "10.1.2.3:3128", "http://",
                    "http://u:s3cret@10.1.2.3:3128", "http://10.1.2.3:3128/path", "http://10.1.2.3:99999",
                    "http://10.1.2.3:3128?token=s3cret", "http://10.1.2.3:3128/?s3cret", "http://10.1.2.3:3128#s3cret",
                    "http://10.1.2.3:3128?", "http://10.1.2.3:3128/;s3cret"):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError) as e:
                self.load(bad)
            self.assertIn("outbound_proxy must be an address like", str(e.exception))
            self.assertNotIn("s3cret", str(e.exception))
        with self.assertRaises(config.ConfigError):
            config.load("gw.toml", data=b"[server]\noutbound_proxy = 3128\n")


class ProxyLabelTest(unittest.TestCase):
    def test_start_up_line_shows_only_host_and_port(self):
        self.assertEqual(tls.proxy_label("http://10.1.2.3:3128"), "10.1.2.3:3128")
        self.assertEqual(tls.proxy_label("http://webproxy/"), "webproxy:80")
        self.assertEqual(tls.proxy_label("http://[fd00::1]:8080"), "[fd00::1]:8080")

    def test_app_banner_uses_the_label(self):
        import inspect
        from gw import app
        src = inspect.getsource(app)
        self.assertEqual(src.count("Outbound proxy: {tls.proxy_label(cfg.outbound_proxy)}"), 2)
        self.assertNotIn("Outbound proxy: {cfg.outbound_proxy}", src)


class ProxyForTest(unittest.TestCase):
    def test_local_addresses_skip_the_proxy(self):
        p = "http://10.1.2.3:3128"
        for url in ("http://127.0.0.1:8791/v1/x", "http://localhost:11434", "http://[::1]:8791", "http://127.9.9.9",
                    "http://LOCALHOST./v1", "http://box.localhost:8080"):
            with self.subTest(url=url):
                self.assertIsNone(tls.proxy_for(url, p))
        for url in ("https://api.anthropic.com/v1/messages", "https://10.0.0.7/v1", "http://ollama.lan:11434"):
            with self.subTest(url=url):
                self.assertEqual(tls.proxy_for(url, p), p)
        self.assertIsNone(tls.proxy_for("https://api.anthropic.com", None))


class ForwardingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.web_proxy = await FakeWebProxy().start()
        self.addAsyncCleanup(self.web_proxy.close)

    async def warden(self, up: str, proxy: str | None, **kw):
        cfg = config.Config(db=os.path.join(tempfile.mkdtemp(), "t.db"), test_mode=True, allow_nonlocal=True,
                            upstreams={"openai": up, "anthropic": up}, outbound_proxy=proxy, **kw)
        client = TestClient(TestServer(proxy_app(cfg)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def ask(self, client):
        r = await client.post("/t/initech/team/a/v1/chat/completions", json=BODY,
                              headers={"Authorization": f"Bearer {KEY}"})
        return r.status, await r.json()

    async def test_provider_request_goes_through_the_proxy(self):
        # never resolved here: only the proxy is asked for it
        client = await self.warden("http://provider.invalid", self.web_proxy.url)
        status, data = await self.ask(client)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["choices"][0]["message"]["content"], "via the proxy")
        self.assertEqual(self.web_proxy.lines, ["POST http://provider.invalid/v1/chat/completions HTTP/1.1"])
        self.assertEqual(self.web_proxy.auth, [f"Bearer {KEY}"])

    async def test_other_paths_go_through_the_proxy(self):
        client = await self.warden("http://provider.invalid", self.web_proxy.url)
        r = await client.get("/t/initech/team/a/v1/models", headers={"Authorization": f"Bearer {KEY}"})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.web_proxy.lines, ["GET http://provider.invalid/v1/models HTTP/1.1"])

    async def test_routed_try_goes_through_the_proxy(self):
        client = await self.warden("http://provider.invalid", self.web_proxy.url, routing=True,
                                   route_map={"gpt-5": "gpt-5-mini"},
                                   agents={"initech/a": config.AgentCfg(routing="always")})
        status, _ = await self.ask(client)
        self.assertEqual(status, 200)
        # the cheaper model's try came through the proxy (without it, only the fallback to gpt-5 would)
        self.assertEqual(self.web_proxy.models[0], "gpt-5-mini")

    async def test_local_upstream_skips_the_proxy(self):
        local = await FakeWebProxy().start()     # answers absolute- and origin-form requests alike
        self.addAsyncCleanup(local.close)
        client = await self.warden(local.url, self.web_proxy.url)
        status, _ = await self.ask(client)
        self.assertEqual(status, 200)
        self.assertEqual(self.web_proxy.lines, [])
        self.assertEqual(local.lines, ["POST /v1/chat/completions HTTP/1.1"])

    async def test_proxy_sign_in_and_proxy_down_are_named(self):
        client = await self.warden("https://provider.invalid", self.web_proxy.url)
        status, data = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertEqual(self.web_proxy.lines, ["CONNECT provider.invalid:443 HTTP/1.1"])
        self.assertIn("proxy server refused the connection to the provider at provider.invalid because it "
                      "wants a sign-in", data["error"]["message"])
        self.assertIn("\nAdvanced: HTTP 407", data["error"]["message"])
        url = self.web_proxy.url
        await self.web_proxy.close()
        client = await self.warden("https://provider.invalid", url)
        status, data = await self.ask(client)
        self.assertEqual(status, 502)
        self.assertIn(f"through your network's proxy server ({url[7:]})", data["error"]["message"])


class ConnTestAndDailyCheckTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.web_proxy = await FakeWebProxy().start()
        self.addAsyncCleanup(self.web_proxy.close)

    async def test_connection_test_goes_through_the_proxy(self):
        conn = types.SimpleNamespace(kind="api", provider="openai", base_url="http://provider.invalid/v1")
        res = await conntest.check(conn, KEY, True, timeout=10, proxy=self.web_proxy.url)
        self.assertTrue(res["ok"], res)
        self.assertEqual([ln.split()[1] for ln in self.web_proxy.lines], ["http://provider.invalid/v1/models"] * 2)

    async def test_connection_test_names_the_proxy(self):
        conn = types.SimpleNamespace(kind="api", provider="openai", base_url="https://provider.invalid/v1")
        res = await conntest.check(conn, KEY, True, timeout=10, proxy=self.web_proxy.url)
        self.assertFalse(res["ok"])
        self.assertIn("proxy server refused the connection to provider.invalid: it asks for a sign-in", res["message"])
        self.assertNotIn("HTTP", res["message"])
        self.assertEqual(res["advanced"], "the outbound proxy answered HTTP 407")

    async def test_daily_check_goes_through_the_proxy(self):
        with self.assertRaises(aiohttp.ClientHttpProxyError):     # both built-in addresses, each through it
            await updatecheck.fetch_list(proxy=self.web_proxy.url)
        self.assertEqual(self.web_proxy.lines, ["CONNECT raw.githubusercontent.com:443 HTTP/1.1",
                                                "CONNECT github.com:443 HTTP/1.1"])

    async def test_update_download_goes_through_the_proxy(self):
        path = os.path.join(tempfile.mkdtemp(), "update.zip")
        with self.assertRaises(aiohttp.ClientHttpProxyError):
            await updatecheck.download("https://github.com/x/y/releases/download/v1/a.zip", path, "0" * 64,
                                       proxy=self.web_proxy.url)
        self.assertEqual(self.web_proxy.lines, ["CONNECT github.com:443 HTTP/1.1"])
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
