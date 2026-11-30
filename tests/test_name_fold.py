# SPDX-License-Identifier: Apache-2.0
"""Audit F-017: tenant and agent names written with lookalike letters (fullwidth, Cyrillic, a combining accent, an
invisible character) must match the configured or registered name they look like, not start a fresh allowance.
The proxy-level check (a blocked config agent reached by each variant) is in tests/test_passthrough_usage.py."""
import os
import tempfile
import unittest

from gw import config
from gw.config import fold_name


class FoldNameTest(unittest.TestCase):
    def test_variants_fold_to_the_plain_name(self):
        for v in ("bot", "Bot", " BOT ", "bot​", "bоt", "ｂｏｔ", "bot́",
                  "вot", "βοτ"):
            self.assertEqual(fold_name(v), "bot", repr(v))

    def test_different_names_stay_different(self):
        for v in ("bot2", "bo", "robot", "b0t", "bat"):
            self.assertNotEqual(fold_name(v), "bot", repr(v))


class RegisteredLookalikeTest(unittest.TestCase):
    def test_registered_agent_found_by_a_lookalike_name(self):
        from gw.registry import Registry
        from gw.vault import Vault
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reg = Registry(os.path.join(tmp.name, "r.db"), Vault(os.path.join(tmp.name, "k")))
        self.addCleanup(reg.close)     # runs before the folder's cleanup
        aid, _ = reg.add_agent("initech", "t", "bot", None)
        for tenant, name in (("initech", "bоt"), ("ｉｎｉｔｅｃｈ", "bot"), ("initech", "bot́")):
            hit = reg.by_name(tenant, name)
            self.assertIsNotNone(hit, (tenant, name))
            self.assertEqual(hit[0].id, aid)
        self.assertIsNone(reg.by_name("initech", "bot2"))


class ConfigTenantLookalikeTest(unittest.TestCase):
    def test_lookalike_tenant_is_the_configured_tenant(self):
        cfg = config.Config(tenants={"initech": config.TenantCfg()})
        self.assertEqual(cfg.canonical("ｉｎｉｔｅｃｈ", "a"), ("initech", "a"))
        self.assertEqual(cfg.canonical("initеch", "a"), ("initech", "a"))      # Cyrillic e
        self.assertEqual(cfg.canonical("kent", "a"), ("kent", "a"))          # another name: kept as written


if __name__ == "__main__":
    unittest.main()
