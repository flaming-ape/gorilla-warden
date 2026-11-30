# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A connection address ending in /v1 (how OpenRouter, Groq and others document their base URLs): the proxy
appends the request's path (/v1/...), so it sent every request to /v1/v1/... and the server answered 404."""
import os
import tempfile
import unittest

from gw.registry import Registry
from gw.vault import Vault


class BaseUrlV1Test(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.reg = Registry(os.path.join(self.d.name, "gw.db"), Vault(os.path.join(self.d.name, "k")))
        self.addCleanup(self.reg.close)      # before the folder goes: Windows can't delete an open database

    def test_trailing_v1_dropped_on_add(self):
        for i, (given, kept) in enumerate([("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434"),
                                           ("https://openrouter.ai/api/v1/", "https://openrouter.ai/api"),
                                           ("http://127.0.0.1:8791/V1", "http://127.0.0.1:8791"),
                                           ("http://127.0.0.1:8791/v10", "http://127.0.0.1:8791/v10"),
                                           ("http://127.0.0.1:8791", "http://127.0.0.1:8791")]):
            cid = self.reg.add_connection(f"c{i}", "api", "openai_compatible", given, "fake-key")
            self.assertEqual(self.reg.connection(cid).base_url, kept, given)

    def test_trailing_v1_dropped_on_edit(self):
        cid = self.reg.add_connection("c", "api", "openai_compatible", "http://127.0.0.1:8791", "fake-key")
        self.reg.update_connection(cid, base_url="http://127.0.0.1:8791/v1")
        self.assertEqual(self.reg.connection(cid).base_url, "http://127.0.0.1:8791")

    def test_capital_scheme_accepted(self):
        # "HTTP://..." (caps lock, a phone's keyboard) was refused with "must start with http://", which it does
        for i, given in enumerate(("HTTP://127.0.0.1:11434", "Http://127.0.0.1:11434/v1")):
            cid = self.reg.add_connection(f"c{i}", "api", "openai_compatible", given, "")
            self.assertEqual(self.reg.connection(cid).base_url, "http://127.0.0.1:11434", given)
        self.reg.update_connection(cid, base_url="HTTPS://127.0.0.1:11434")
        self.assertEqual(self.reg.connection(cid).base_url, "https://127.0.0.1:11434")


class UpstreamUrlTest(unittest.TestCase):
    def test_path_added_to_the_address(self):
        from gw.providers import upstream_url
        for base, path, url in [
                ("http://127.0.0.1:8791", "/v1/messages", "http://127.0.0.1:8791/v1/messages"),
                ("https://openrouter.ai/api", "/v1/chat/completions", "https://openrouter.ai/api/v1/chat/completions"),
                ("https://api.groq.com/openai", "/v1/models", "https://api.groq.com/openai/v1/models"),
                # the address names its API version already: no second one
                ("https://generativelanguage.googleapis.com/v1beta/openai", "/v1/chat/completions",
                 "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
                ("https://generativelanguage.googleapis.com/v1beta/openai/", "/v1/models",
                 "https://generativelanguage.googleapis.com/v1beta/openai/models"),
                ("https://x.example/v1/projects/p/locations/l/endpoints/openapi", "/v1/chat/completions",
                 "https://x.example/v1/projects/p/locations/l/endpoints/openapi/chat/completions"),
                ("https://api.z.ai/api/paas/v4", "/v1/chat/completions", "https://api.z.ai/api/paas/v4/chat/completions"),
                ("http://127.0.0.1:8791/v10", "/v1/responses", "http://127.0.0.1:8791/v10/responses"),
                # a version earlier in the path is something in front of the provider (review, Oct 16)
                ("https://api.cloudflare.com/client/v4/accounts/a/ai", "/v1/chat/completions",
                 "https://api.cloudflare.com/client/v4/accounts/a/ai/v1/chat/completions"),
                ("https://gateway.ai.cloudflare.com/v1/a/g/anthropic", "/v1/messages",
                 "https://gateway.ai.cloudflare.com/v1/a/g/anthropic/v1/messages"),
                ("https://gateway.ai.cloudflare.com/v1/a/g/groq/openai", "/v1/chat/completions",
                 "https://gateway.ai.cloudflare.com/v1/a/g/groq/openai/v1/chat/completions"),
                ("https://x.openai.azure.com/openai/deployments/v1model", "/v1/chat/completions",
                 "https://x.openai.azure.com/openai/deployments/v1model/v1/chat/completions"),
                # not a version segment, or a path that doesn't start with /v1: unchanged
                ("http://127.0.0.1:8791/vendor", "/v1/messages", "http://127.0.0.1:8791/vendor/v1/messages"),
                ("http://v1.example/openai", "/v1/messages", "http://v1.example/openai/v1/messages"),
                ("https://x.example/v1beta/openai", "/v1beta/files", "https://x.example/v1beta/openai/v1beta/files"),
                ("https://x.example/v1beta/openai", "/v10/x", "https://x.example/v1beta/openai/v10/x")]:
            self.assertEqual(upstream_url(base, path), url, (base, path))


if __name__ == "__main__":
    unittest.main()

    def test_connection_name_length_capped(self):
        # a 5000-character name was saved (agent names are capped at 64); the dashboard's cards and lists show it
        from gw.registry import RegistryError
        with self.assertRaises(RegistryError):
            self.reg.add_connection("x" * 101, "api", "openai_compatible", "http://127.0.0.1:8791", "")
        cid = self.reg.add_connection("x" * 100, "api", "openai_compatible", "http://127.0.0.1:8791", "")
        with self.assertRaises(RegistryError):
            self.reg.update_connection(cid, name="y" * 101)
