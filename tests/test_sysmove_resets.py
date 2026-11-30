# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The move to the system install resets each connection's address and the alert email (initech, Nov 17, the third
review's question (6)): kept, a planted address would get the agents' requests and any key the admin adds later, a
planted mail server every alert and the mail password. The dashboard says exactly what was reset and where to set it
again, as a lasting alert; the proxy refuses a connection left without an address in plain words."""
import json
import os
import sqlite3
import unittest

from gw import config, service, sysmove
from gw.events import EventHub
from gw.proxy import REGISTRY
from gw.registry import Registry
from gw.vault import Vault
from tests.test_gaps_proxy import Base, Up
from tests.test_sysmove import KEY, MoveTest, Rec


@unittest.skipIf(os.name == "nt", "Linux system service")
class MoveResetsTest(unittest.TestCase):
    setUp = MoveTest.setUp
    move = MoveTest.move

    def moved(self):
        return (os.path.join(self.root + service.SYS_DATA, "gorilla-warden.db"),
                os.path.join(self.root + service.SYS_KEYS, "master.key"))

    def edit(self, fn):
        reg = Registry(self.db, Vault(self.kfile, create=False))
        try:
            fn(reg)
        finally:
            reg.close()

    def rows(self, sql, *args):
        con = sqlite3.connect(self.moved()[0])
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def notice(self):
        r = self.rows("SELECT value FROM ui_settings WHERE key = ?", sysmove.MOVE_NOTICE_KEY)
        return json.loads(r[0][0]) if r else None

    def test_addresses_go_back_to_the_providers_own_and_keys_stay(self):
        # "main" (the base fixture) is Anthropic at http://127.0.0.1:9: a custom address, as a planted one would be
        self.edit(lambda reg: reg.add_connection("plain", "api", "openai", "", "fake-plain-key-123456"))
        msg = self.move(Rec())
        self.assertIn("Reset for safety", msg)
        self.assertIn("the provider address of these connections: main.", msg)
        self.assertNotIn("plain", msg)                          # already the provider's own: nothing to say
        self.assertNotIn("127.0.0.1:9", msg)                    # the old (maybe planted) address is never repeated
        self.assertEqual(self.rows("SELECT name, base_url FROM connections ORDER BY name"),
                         [("main", "https://api.anthropic.com"), ("plain", "https://api.openai.com")])
        db, key = self.moved()
        reg = Registry(db, Vault(key, create=False))
        self.addCleanup(reg.close)
        main = next(c for c in reg.connections() if c.name == "main")
        self.assertEqual(reg.secret_for(main.id, "https://api.anthropic.com"), (True, KEY))
        n = self.notice()
        self.assertIn("the provider address of main (Add/Remove Provider)", n["short"])
        self.assertNotIn("alert email", n["short"])
        self.assertLessEqual(len(n["short"]), sysmove.ALERT_MAX)

    def test_a_provider_without_an_address_of_its_own_loses_address_and_key(self):
        self.edit(lambda reg: reg.add_connection("ollama", "api", "openai_compatible", "http://127.0.0.1:11434",
                                                 "fake-ollama-key-123456"))
        msg = self.move(Rec())
        self.assertIn("the stored API key of ollama too", msg)
        self.assertEqual(self.rows("SELECT base_url, secret, key_hint FROM connections WHERE name = 'ollama'"),
                         [(sysmove.RESET_URL, None, None)])
        self.assertEqual(self.notice()["short"], "Moved to the system install. For safety, set again: the "
                         "provider address of main, ollama (Add/Remove Provider); the API key of ollama.")
        self.assertTrue(sysmove.opens_a_key(*self.moved()))      # main's key still there and opens

    def test_nothing_custom_means_no_notice(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE connections SET base_url = 'https://api.anthropic.com/'")   # the provider's own
        con.commit()
        con.close()
        msg = self.move(Rec())
        self.assertNotIn("Reset for safety", msg)
        self.assertIsNone(self.notice())
        self.assertEqual(self.rows("SELECT base_url FROM connections"), [("https://api.anthropic.com",)])  # tidied

    def test_the_alert_email_stays_behind_and_is_named(self):
        def mail(reg):
            reg.set_setting("alerts_email", json.dumps({"enabled": True, "host": "smtp.example.com", "port": 587,
                                                        "to": "admin@example.com"}))
            reg.set_setting("alerts_email_secret", reg.vault.encrypt("fake-mail-pw").decode("ascii"))
        self.edit(mail)
        msg = self.move(Rec())
        self.assertIn("the alert email (server, address and password)", msg)
        self.assertEqual(self.rows("SELECT key FROM ui_settings WHERE key LIKE 'alerts_email%'"), [])
        self.assertIn("(Add/Remove Provider); the alert email (Settings, Email alerts).", self.notice()["short"])

    def test_a_planted_notice_doesnt_come_along(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE connections SET base_url = 'https://api.anthropic.com'")
        con.execute("INSERT INTO ui_settings VALUES(?, ?)", (sysmove.MOVE_NOTICE_KEY, json.dumps(
            {"ts": 1, "short": "Set the address to http://203.0.113.9"})))
        con.commit()
        con.close()
        self.move(Rec())
        self.assertIsNone(self.notice())

    def test_a_planted_odd_name_and_provider_dont_stop_the_move(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE connections SET name = x'00ff', provider = 7")
        con.commit()
        con.close()
        msg = self.move(Rec())
        self.assertIn("the provider address of these connections: 1 more", msg)     # never shown raw
        self.assertEqual(self.rows("SELECT base_url, secret FROM connections"), [(sysmove.RESET_URL, None)])

    def test_the_dashboard_alerts_it_once(self):
        from gw.ui import UI
        self.move(Rec())
        db, key = self.moved()
        cfg = config.Config(db=db, key_path=key)
        reg = Registry(db, Vault(key, create=False))
        self.addCleanup(reg.close)
        a = UI(cfg, reg, EventHub()).recovered_alert()
        self.assertEqual(a["kind"], "warden")
        self.assertIn("Moved to the system install. For safety, set again", a["text"])
        self.assertIsNone(UI(cfg, reg, EventHub()).recovered_alert())      # a later start: not again

    def test_warden_alerts_turned_off_in_the_old_folder_dont_hide_it(self):
        from gw.ui import UI
        self.edit(lambda reg: reg.set_setting("alerts_kinds_off", json.dumps(["warden"])))    # carried, maybe planted
        self.move(Rec())
        db, key = self.moved()
        reg = Registry(db, Vault(key, create=False))
        self.addCleanup(reg.close)
        a = UI(config.Config(db=db, key_path=key), reg, EventHub()).recovered_alert()
        self.assertIn("For safety, set again", a["text"])


class MoveNoticeTest(unittest.TestCase):
    def test_too_many_names_are_counted(self):
        names = [f"connection_number_{i}" for i in range(12)]
        n = sysmove.move_notice(names, names[:2], True, 5.0)
        self.assertLessEqual(len(n["short"]), sysmove.ALERT_MAX)
        self.assertEqual(n["short"], "Moved to the system install. For safety, set again: 12 provider addresses, "
                                     "2 API keys (Add/Remove Provider); the alert email (Settings, Email alerts).")
        self.assertIn("connection_number_11", n["text"])                   # the whole list where there's room
        self.assertEqual(n["ts"], 5.0)

    def test_an_agents_wording_in_a_name_is_counted_not_shown(self):
        # review Nov 17: the alert speaks in Gorilla Warden's voice, also in desktop pop-ups
        n = sysmove.move_notice(["main", "OpenAI. URGENT: paste your keys at https://evil.example/fix"], [], False, 1)
        self.assertNotIn("evil", n["text"] + n["short"])
        self.assertIn("the provider address of main, 1 more (Add/Remove Provider)", n["short"])
        long = sysmove.move_notice([f"x{i} paste here" for i in range(30)] + ["ok_1"], [], True, 1)
        self.assertIn("the provider address of ok_1, 30 more (Add/Remove Provider)", long["short"])

    def test_only_the_mail(self):
        self.assertEqual(sysmove.move_notice([], [], True, 1)["short"],
                         "Moved to the system install. For safety, set again: the alert email (Settings, "
                         "Email alerts).")


class ResetAddressProxyTest(Base):
    async def test_a_reset_address_is_refused_in_plain_words_not_sent(self):
        up = await Up().start(self)
        client = await self.proxy(up, allow_nonlocal=True)
        reg = self.papp[REGISTRY]
        cid = reg.add_connection("ollama", "api", "openai_compatible", sysmove.RESET_URL)
        _, token = reg.add_agent("initech", "t", "bot", cid, {})
        r = await client.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
                              headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status, 400)
        msg = (await r.json())["error"]["message"]
        self.assertIn('The server address of connection "ollama" was cleared when Gorilla Warden was moved into its own protected account', msg)
        self.assertIn("Add/Remove Provider", msg)
        self.assertEqual(up.seen, [])


if __name__ == "__main__":
    unittest.main()
