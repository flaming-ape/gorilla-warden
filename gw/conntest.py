# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
""""Test connection": checks a saved connection by asking the provider for its model list.

The model list is read-only and free (no tokens are used). The call goes only to the connection's own
address, only when the admin presses the button, and follows the same rule as the proxy: real
(non-local) providers are refused unless allow_nonlocal is on. Keys are never logged or returned;
messages are plain English for the setup wizard and the Connections page.
"""
import asyncio
import json
from urllib.parse import urlparse

import aiohttp

from . import config as config_mod
from . import providers, tls
from .providers.catalog import CATALOG

TIMEOUT_S = 10.0
MAX_BODY = 1 << 20      # a model list is a few kB


async def _read_capped(r) -> bytes:
    """Never buffer an endless answer: the dashboard process would run out of memory."""
    raw = bytearray()
    async for chunk in r.content.iter_chunked(64 << 10):
        raw += chunk
        if len(raw) > MAX_BODY:
            raise ValueError("answer too large")
    return bytes(raw)


NOT_A_KEY = "gw-test-connection-not-a-key"


async def _open_list(url: str, headers: dict, timeout: float, proxy: str | None = None) -> bool:
    """Does the model list also answer to a made-up key? Then a 200 with the real key doesn't show that it works."""
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls.client_context()),
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url, headers=headers, allow_redirects=False, proxy=tls.proxy_for(url, proxy)) as r:
                return r.status == 200
    except (asyncio.TimeoutError, aiohttp.ClientError):
        return False


def _result(ok: bool, message: str, **extra) -> dict:
    return {"ok": ok, "message": message, **extra}


async def check(conn, key: str | None, allow_nonlocal: bool, timeout: float = TIMEOUT_S,
                proxy: str | None = None) -> dict:
    """conn: a registry Connection; key: its decrypted API key (or None); proxy: [server] outbound_proxy."""
    if conn.kind == "subscription":
        return _result(None, "Subscription logins can't be tested from here: they belong to the agent, not to "
                             "Gorilla Warden. Run the agent once and check that its status turns green.")
    preset = CATALOG.get(conn.provider, {})
    base = (conn.base_url or "").rstrip("/")
    host = urlparse(base).hostname
    if not base or not host:
        return _result(False, "This connection has no server address. Edit it and enter one.",
                       advanced="for a local model server, for example http://127.0.0.1:11434")
    local = host in config_mod.LOCAL_HOSTS
    if not allow_nonlocal and not local:
        return _result(False, f"Real providers are switched off in this installation, so {host} can't be "
                              "reached. They can be turned on in the settings file.",
                       advanced="allow_nonlocal = true under [upstreams] in config.toml")
    if not key and not preset.get("key_optional"):
        return _result(False, "This connection has no API key. Edit it and paste the key from your provider's "
                              "console.")
    if key and any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in key):   # saved before keys were checked
        return _result(False, "The saved API key contains a line break, space or tab, so it can't be sent. "
                              "Edit the connection and paste the key again on one line.")
    adapter = providers.get(preset.get("fmt", ""))
    url = providers.upstream_url(base, adapter.models_path)
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls.client_context()),
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url, headers=adapter.probe_headers(key or ""), allow_redirects=False,
                             proxy=tls.proxy_for(url, proxy)) as r:
                status = r.status
                body = json.loads(await _read_capped(r)) if status == 200 else None
    except asyncio.TimeoutError:
        return _result(False, f"{host} didn't answer within {timeout:g} seconds. Check the address, "
                              "or try again if the provider is busy.")
    except aiohttp.ClientProxyConnectionError as e:     # before ClientConnectorError: it's a subclass
        return _result(False, f"Couldn't reach your network's proxy server on the way to {host}. "
                              "Check the proxy server's address in the settings file.",
                       advanced=f"[server] outbound_proxy ({e.host}:{e.port})")
    except aiohttp.ClientHttpProxyError as e:
        return _result(False, f"Your network's proxy server refused the connection to {host}"
                              + (": it asks for a sign-in, which Gorilla Warden doesn't support" if e.status == 407
                                 else "") + ". Ask your network admin to allow this address.",
                       advanced=f"the outbound proxy answered HTTP {e.status}")
    except aiohttp.ClientSSLError:      # before ClientConnectorError: it's a subclass
        return _result(False, f"The secure connection to {host} failed: its certificate isn't trusted on this "
                              "computer (a company network that inspects traffic can cause this), or the address "
                              "should start with 'http:' rather than 'https:'.",
                       advanced="TLS certificate check failed")
    except aiohttp.ClientConnectorError:
        hint = "Is the model server running on this computer?" if local else \
            "Check the address and that this computer is online."
        return _result(False, f"Couldn't reach {host}. {hint}")
    except (aiohttp.ClientError, ValueError, RecursionError) as e:     # RecursionError: JSON nested too deep
        return _result(False, f"{host} answered with something unexpected. "
                              "Check that the address is the provider's API address.", advanced=type(e).__name__)
    if status == 200:
        # OpenAI and Anthropic list models under "data"; Google's native API under "models", a page at a time
        # (nextPageToken: there are more than this page shows)
        models = (body.get("data") if "data" in body else body.get("models")) if isinstance(body, dict) else None
        n = len(models) if isinstance(models, list) else None
        more = n is not None and isinstance(body.get("nextPageToken"), str) and bool(body["nextPageToken"])
        listed = (f"{n}{'+' if more else ''} model{'' if n == 1 and not more else 's'} available." if n is not None
                  else "The server answered.")
        if key and await _open_list(url, adapter.probe_headers(NOT_A_KEY), timeout, proxy):
            # some servers list their models whatever the key (OpenRouter, Ollama, vLLM without --api-key): a 200 then
            # says nothing about the key, and "The key works" would pass a wrong or revoked one
            return _result(True, f"Connected. {listed} This server shows its model list whatever key is sent, so the "
                                 "key couldn't be checked here: it is checked on the agent's first request.",
                           models=n, key_checked=False)
        return _result(True, "Connected. " + ("The key works. " if key else "") + listed, models=n)
    if status in (401, 403) and not key:   # a local server started with an API key (vLLM --api-key, LiteLLM)
        return _result(False, f"{host} answered but wants an API key, and this connection has none. "
                              "Edit the connection and paste the key the server was started with.", status=status,
                       advanced=f"HTTP {status}")
    if status in (401, 403):
        return _result(False, f"{host} answered but rejected the API key. Check that the key is "
                              "complete, active, and belongs to this provider.", status=status, advanced=f"HTTP {status}")
    if status == 404:
        return _result(False, f"{host} answered but has no model list at this address. The address may be "
                              "wrong: use the server's base address, without /v1 at the end.", status=status,
                       advanced=f"HTTP 404 for {adapter.models_path}")
    if status == 429:
        return _result(False, f"{host} is limiting how often this key can be used right now. Wait a minute and "
                              "test again.", status=status, advanced="HTTP 429")
    if status >= 500:
        return _result(False, f"{host} had a problem on its side. This isn't your settings; try again shortly.",
                       status=status, advanced=f"HTTP {status}")
    return _result(False, f"{host} gave an answer Gorilla Warden didn't expect. Check the address and key.",
                   status=status, advanced=f"HTTP {status}")
