# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Outgoing TLS goes through the OS verifier (gw/tls.py, truststore). On a fresh Windows the root behind
api.anthropic.com wasn't in the store until another program fetched it, and Python's own context never fetches
(test PC, Oct 18), so every provider request failed with "certificate isn't trusted"."""
import asyncio
import builtins
import datetime
import os
import re
import ssl
import sys
import tempfile
import unittest
from unittest import mock

from gw import tls

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# loopback only (http to this Warden's own admission process and proxy): no TLS involved
LOCAL_SESSIONS = {("ui.py", "async with aiohttp.ClientSession() as s:"),
                  ("ui.py", "async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:")}


class TLSContext(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, tls, "_ctx", None)
        self.addCleanup(setattr, tls, "_by_os", False)
        tls._ctx, tls._by_os = None, False

    def test_os_verifier_checks_certificates_and_names(self):
        import truststore
        ctx = tls.client_context()
        if sys.platform in ("win32", "darwin"):
            self.assertIsInstance(ctx, truststore.SSLContext)
        else:    # Linux: truststore's CA search, loaded once (test_linux_ca_list_loaded_once)
            self.assertGreater(ctx.cert_store_stats()["x509_ca"] + len(ctx.get_ca_certs()), 0)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertIs(tls.client_context(), ctx)    # one shared context

    def test_without_truststore_pythons_default_context(self):
        real = builtins.__import__

        def no_truststore(name, *a, **k):
            if name == "truststore":
                raise ImportError(name)
            return real(name, *a, **k)
        with mock.patch("builtins.__import__", no_truststore):
            ctx = tls.client_context()
        self.assertNotIn("truststore", type(ctx).__module__)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_every_outgoing_client_uses_it(self):
        """Each aiohttp session or connector in gw/ that can reach another computer passes tls.client_context(), and
        nothing else makes its own default context (alert email included)."""
        missing = []
        gw = os.path.join(ROOT, "gw")
        for dirpath, _, files in os.walk(gw):
            for fn in files:
                if not fn.endswith(".py") or fn == "tls.py":
                    continue
                with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                    src = f.read()
                rel = os.path.relpath(os.path.join(dirpath, fn), gw)
                if "create_default_context" in src:
                    missing.append((rel, "ssl.create_default_context"))
                for m in re.finditer(r"aiohttp\.ClientSession\(", src):
                    line_start = src.rfind("\n", 0, m.start()) + 1
                    stmt = src[line_start:src.find("\n", m.end())].strip()
                    head = src[m.start():m.start() + 200]
                    if (rel, stmt) not in LOCAL_SESSIONS and "tls.client_context()" not in head:
                        missing.append((rel, stmt))
        self.assertEqual(missing, [])

    def test_start_up_line_names_the_verifier(self):
        self.assertEqual(tls.verifier(), "the operating system")    # harness/bundle_smoke.py expects this
        tls._ctx, tls._by_os = ssl.create_default_context(), False
        self.assertIn("truststore isn't installed", tls.verifier())

    @unittest.skipIf(sys.platform in ("win32", "darwin"), "Windows and macOS don't use truststore's private search")
    def test_linux_without_the_private_search_falls_back(self):
        """A truststore version without `_openssl._configure_context` starts on Python's own context (the banner
        and bundle smoke then say so) instead of failing at start."""
        import truststore    # noqa: F401 (loads truststore._openssl)
        mod = sys.modules["truststore._openssl"]
        self.addCleanup(setattr, mod, "_configure_context", mod._configure_context)
        del mod._configure_context
        ctx = tls.client_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertIn("truststore isn't installed", tls.verifier())

    @unittest.skipIf(sys.platform in ("win32", "darwin"), "Windows and macOS ask the OS on every connection")
    def test_linux_ca_list_loaded_once(self):
        """truststore's Linux context re-ran its CA search (reloading the whole CA file) for every new connection:
        2.9 ms on the event loop each time. Now it runs once, when the context is made."""
        import truststore    # its __init__ drops the names of its submodules: reach them through sys.modules
        api, openssl = sys.modules["truststore._api"], sys.modules["truststore._openssl"]
        calls = []
        real = openssl._configure_context

        def counted(ctx):
            calls.append(1)
            return real(ctx)
        with mock.patch.object(openssl, "_configure_context", counted), \
                mock.patch.object(api, "_configure_context", counted):
            ctx = tls.client_context()
            for _ in range(5):
                ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="api.anthropic.com")
        self.assertEqual(len(calls), 1)
        self.assertEqual(tls.verifier(), "the operating system")


def _make_certs(folder):
    """A throwaway CA and a server certificate for 'localhost' signed by it (PEM files in folder)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = (x509.CertificateBuilder().subject_name(name("gw test CA")).issuer_name(name("gw test CA"))
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(name("localhost")).issuer_name(ca.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = {k: os.path.join(folder, k + ".pem") for k in ("ca", "cert", "key")}
    with open(paths["ca"], "wb") as f:
        f.write(ca.public_bytes(serialization.Encoding.PEM))
    with open(paths["cert"], "wb") as f:
        f.write(leaf.public_bytes(serialization.Encoding.PEM))
    with open(paths["key"], "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return paths


@unittest.skipIf(sys.platform in ("win32", "darwin"),
                 "there the OS checks (CryptoAPI, Security framework): checked on the test PC and by bundle smoke")
class LinuxContextChecks(unittest.TestCase):
    """The context made once on Linux still checks: a local TLS server whose CA isn't trusted is refused, the same
    server is accepted once its CA is added, and a wrong name is refused."""

    def setUp(self):
        self.addCleanup(setattr, tls, "_ctx", None)
        self.addCleanup(setattr, tls, "_by_os", False)
        tls._ctx, tls._by_os = None, False
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.paths = _make_certs(d.name)

    def _connect(self, ctx, hostname):
        async def run():
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(self.paths["cert"], self.paths["key"])
            server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0, ssl=server_ctx)
            port = server.sockets[0].getsockname()[1]
            try:
                _r, w = await asyncio.wait_for(asyncio.open_connection(
                    "127.0.0.1", port, ssl=ctx, server_hostname=hostname), 10)
                w.close()
            finally:
                server.close()
                await server.wait_closed()
        asyncio.run(run())

    def test_untrusted_refused_trusted_accepted_wrong_name_refused(self):
        ctx = tls.client_context()
        with self.assertRaises(ssl.SSLCertVerificationError):
            self._connect(ctx, "localhost")
        ctx.load_verify_locations(cafile=self.paths["ca"])
        self._connect(ctx, "localhost")
        with self.assertRaises(ssl.SSLCertVerificationError):
            self._connect(ctx, "api.anthropic.com")


if __name__ == "__main__":
    unittest.main()
