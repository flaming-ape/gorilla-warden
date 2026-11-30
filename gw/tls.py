# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The TLS settings for Gorilla Warden's own outgoing connections (providers, the connection test, the daily check,
alert email): certificates are checked by the operating system's own verifier, through truststore.

Python's default context only reads the root certificates already in the OS store. On Windows that store fills on
demand: Windows downloads a root the first time its own TLS meets a site that needs it. On a fresh Windows (a new PC,
Windows Sandbox) the root behind api.anthropic.com (GlobalSign Root CA) was missing until another program reached a
site under it, so every provider request failed with "certificate isn't trusted" (test PC, Oct 18: Windows logged
event 4097 when curl fetched it; truststore fetched the missing roots of two other sites the same way). On macOS the
bundled OpenSSL doesn't read the Keychain at all. truststore asks Windows (CryptoAPI) and macOS (Security framework)
directly, so their root updates, company roots and revocation policy apply; on Linux it reads the system's CA file.

On Linux truststore only finds the system's CA file and leaves the check to OpenSSL, but it reloads that file for
every new connection: 2.9 ms on the event loop each time, against 0 with a context loaded once (the dev machine, Oct 18;
Windows' own check takes 1.2 ms). So on Linux its CA search runs once, into a plain context with the same settings;
a root added to the system later counts after a restart, as with Python's own context before.

The same connections go through `[server] outbound_proxy` when it's set (proxy_for)."""
import ipaddress
import ssl
import sys
from urllib.parse import urlparse

_ctx: ssl.SSLContext | None = None
_by_os = False


def client_context() -> ssl.SSLContext:
    """One shared client context (contexts are safe to share; making one loads the CA list). Without truststore
    (a source install that didn't get it), Python's default context, as before."""
    global _ctx, _by_os
    if _ctx is None:
        try:
            import truststore
            if sys.platform in ("win32", "darwin"):
                _ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            else:
                _ctx = _system_ca_context()
            _by_os = True
        except (ImportError, AttributeError):    # AttributeError: a truststore without the private name used below
            _ctx = ssl.create_default_context()
    return _ctx


def _system_ca_context() -> ssl.SSLContext:
    """Linux and other Unix: truststore's own search for the system's CA file (Python's compiled-in path first, then
    the usual distribution paths; a bundled OpenSSL may point elsewhere), run once. Same settings as truststore's
    context: certificate and name required, no extra strict flags."""
    from truststore import _openssl    # pinned version (requirements.txt); tests/test_tls.py checks the name
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with _openssl._configure_context(ctx):
        pass
    return ctx


def verifier() -> str:
    """Who checks certificates, for the start-up lines (a bundle built without truststore falls back silently;
    harness/bundle_smoke.py fails on this line)."""
    client_context()
    return "the operating system" if _by_os else "Python's own list (truststore isn't installed)"


def proxy_label(proxy: str) -> str:
    """What start-up lines show of `[server] outbound_proxy`: only its host and port, never the whole address
    (reviewer, Oct 18). The settings check already refuses a user name, password, path, ?query or #fragment."""
    p = urlparse(proxy)
    host = p.hostname or "?"
    host = f"[{host}]" if ":" in host else host
    try:
        port = p.port or 80
    except ValueError:
        port = "?"
    return f"{host}:{port}"


def proxy_for(url: str, proxy: str | None) -> str | None:
    """The `[server] outbound_proxy` to send a request to `url` through: None when there is none, or when `url` is
    on this computer (the test stand-in, a local model server), which a company proxy can't reach."""
    if not proxy:
        return None
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        return None if ipaddress.ip_address(host).is_loopback else proxy
    except ValueError:
        return proxy
