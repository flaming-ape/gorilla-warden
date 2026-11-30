# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's plain-words order (Nov 18), Python-made texts (findings S1-S46). Limit messages name an agent as the dashboard does ("coder", "coder (owner initech)")
and say "(the limit is 10)". The dashboard's plain lines (gw/ui.py limit_words) and the pop-ups (gw/alerts.py) read
the new sentences and still read the old ones ("agent initech/coder ... (limit 10)"), which stay in users' databases."""
import unittest

from gw import alertmail, alerts, guard
from gw.ui import check_words, limit_words
from tests.test_alerts import FakeReg, done


class NewWords(unittest.TestCase):
    def test_agent_names(self):
        # in quotes since Nov 26 (gw/names.py): an agent chooses its own name
        self.assertEqual(guard.agent_label("default", "coder"), '"coder"')
        self.assertEqual(guard.agent_label("initech", "coder"), '"coder" (owner "initech")')
        self.assertEqual(guard.scope_name("tenant", "initech", None), 'all of owner "initech"\'s agents together')
        self.assertEqual(alerts.agent_words("default/coder"), '"coder"')
        self.assertEqual(alerts.agent_words("initech/coder"), '"coder" (owner "initech")')

    def test_no_internal_keys(self):
        why = guard.describe_budget("agent:default:coder:hour", {"cap_tokens": 10, "tokens": 10}, 0.0, 42)
        self.assertEqual(why, '"coder" used 0 tokens in the last hour (the limit is 10); this request may use up to 42 more')
        for text in (why, guard.describe_scope("agent:initech:coder:day"), guard.describe_budget(
                "job:initech:coder:j1", {"cap_usd": 1.0, "usd": 0.0}, 2.0, 0)):
            self.assertNotIn("/", text)
            self.assertNotIn("agent ", text)


class ParsesNewAndOld(unittest.TestCase):
    CASES = [   # (sentence since Nov 26, names in quotes; Nov 18-26 sentence; older sentence; expected plain line)
        ('"coder" used 25 tokens in the last hour (the limit is 10)',
         'coder used 25 tokens in the last hour (the limit is 10)',
         'agent default/coder used 25 tokens in the last hour (limit 10)',
         '"coder" is limited to 10 tokens an hour and has used 25 tokens'),
        ('"coder" (owner "initech") used $1.50 in the last 24 hours (the limit is $2.00); this request may cost up to $0.90 more',
         'coder (owner initech) used $1.50 in the last 24 hours (the limit is $2.00); this request may cost up to $0.90 more',
         'agent initech/coder used $1.50 in the last 24 hours (limit $2.00); this request may cost up to $0.90 more',
         '"coder" is limited to $2.00 a day (used $1.50 so far), and this request could use up to $0.90'),
        ('all of owner "initech"\'s agents together used 5 tokens in the last hour (the limit is 10); this request may use up to 42 more',
         "all of owner initech's agents together used 5 tokens in the last hour (the limit is 10); this request may use up to 42 more",
         'owner initech (all its agents) used 5 tokens in the last hour (limit 10); this request may use up to 42 more',
         'owner "initech"\'s agents together are limited to 10 tokens an hour (used 5 tokens so far), and this request could use up to 42 tokens'),
        ('all agents on this computer used $0.00 in the last 24 hours (the limit is $50.00); this request may cost up to $0.90 more',
         'all agents on this computer used $0.00 in the last 24 hours (the limit is $50.00); this request may cost up to $0.90 more',
         'all agents on this computer used $0.00 in the last 24 hours (limit $50.00); this request may cost up to $0.90 more',
         'all agents on this computer together are limited to $50.00 a day, and this request could use up to $0.90'),
        ('job "j1" of "coder" (owner "initech") used 5 tokens (the limit is 10); this request may use up to 42 more',
         'job j1 of coder (owner initech) used 5 tokens (the limit is 10); this request may use up to 42 more',
         'job j1 of agent initech/coder used 5 tokens (limit 10); this request may use up to 42 more',
         'this job of "coder" is limited to 10 tokens for this job (used 5 tokens so far), and this request could use up to 42 tokens'),
        ('on its own it could use more than the 1-hour limit of "coder" (owner "initech") allows (limit 10 tokens; this request could use up to 128 tokens, $0.0011, counting the longest answer it allows, 100 tokens). Ask a person to raise the limit, or ask for a shorter answer',
         'on its own it could use more than the 1-hour limit of coder (owner initech) allows (limit 10 tokens; this request could use up to 128 tokens, $0.0011, counting the longest answer it allows, 100 tokens). Ask a person to raise the limit, or ask for a shorter answer',
         'this request alone may cost more than the 1-hour limit of agent initech/coder allows (limit 10 tokens; this request may use up to 128 tokens, $0.0011, counting its longest possible answer of 100 tokens); set a smaller max_tokens or ask a human to raise the limit',
         '"coder" is limited to 10 tokens an hour, and this request could use up to 128 tokens'),
        ('on its own it could use more than the 24-hour limit for all of owner "initech"\'s agents together allows (limit $2.00; this request could use up to 128 tokens, $3.0000, counting the longest answer it allows, 100 tokens)',
         "on its own it could use more than the 24-hour limit for all of owner initech's agents together allows (limit $2.00; this request could use up to 128 tokens, $3.0000, counting the longest answer it allows, 100 tokens)",
         'this request alone may cost more than the 24-hour limit of owner initech (all its agents) allows (limit $2.00; this request may use up to 128 tokens, $3.0000, counting its longest possible answer of 100 tokens)',
         'owner "initech"\'s agents together are limited to $2.00 a day, and this request could use up to $3.0000'),
    ]

    def test_limit_words(self):
        for new, mid, old, want in self.CASES:
            for text in (new, mid, old):      # rows logged before Nov 26 keep their words and are still read
                with self.subTest(text=text):
                    self.assertEqual(limit_words("coder", text), want)

    def test_the_proxy_writes_what_is_parsed(self):
        """The sentences above are the ones guard and the proxy write."""
        self.assertEqual(guard.describe_budget("tenant:initech:*:hour", {"cap_tokens": 10, "tokens": 5}, 0.0, 42),
                         self.CASES[2][0])
        self.assertEqual(guard.describe_scope("tenant:initech:*:day"), "the 24-hour limit for all of owner \"initech\"'s "
                                                                   "agents together")
        self.assertEqual(guard.describe_budget("job:initech:coder:j1", {"cap_tokens": 10, "tokens": 5}, 0.0, 42),
                         self.CASES[4][0])

    def test_which_limit_in_pop_ups(self):
        for agent, text, want in (
                ("default/coder", "coder used 25 tokens in the last hour (the limit is 10)", "its 1-hour limit"),
                ("initech/coder", "coder (owner initech) used 25 tokens in the last 24 hours (the limit is 10)",
                 "its 24-hour limit"),
                ("initech/coder", "all of owner initech's agents together used 25 tokens in the last hour (the limit is 10)",
                 "its owner's limit"),
                ("initech/coder", "owner initech (all its agents) used 25 tokens in the last hour (limit 10)",
                 "its owner's limit"),
                ("initech/coder", "job j1 of coder (owner initech) used 5 tokens (the limit is 1; a job limit doesn't reset)",
                 "its job limit")):
            with self.subTest(text=text):
                self.assertIn(want, alerts.popup_text({"kind": "blocked", "agent": agent, "text": text}))

    def test_check_words_points_at_the_right_place(self):
        _, where = check_words("coder", 1, "m", 429, "blocked: " + self.CASES[2][0], "")
        self.assertEqual(where, "all")
        _, where = check_words("coder", 1, "m", 429, "blocked: " + self.CASES[1][0], "")
        self.assertEqual(where, "agent")


class AlertText(unittest.TestCase):
    def test_name_not_said_twice(self):
        book = alerts.AlertBook(FakeReg(), clock=lambda: 1000.0)
        a = book.on_event(done(agent="initech/coder", outcome="blocked",
                               reason='"coder" (owner "initech") used 25 tokens in the last hour (the limit is 10)'))
        self.assertEqual(a["text"], '"coder" (owner "initech") used 25 tokens in the last hour (the limit is 10)')
        # a reason in the words used before names were quoted (Nov 26): still not said twice
        a = book.on_event(done(agent="initech/coder2", outcome="blocked",
                               reason="coder2 (owner initech) used 25 tokens in the last hour (the limit is 10)"))
        self.assertEqual(a["text"], "coder2 (owner initech) used 25 tokens in the last hour (the limit is 10)")
        a = book.on_event(done(agent="default/x", outcome="blocked", reason="it was refused"))
        self.assertEqual(a["text"], '"x": it was refused')

    def test_email_subject_names_the_agent_plainly(self):
        self.assertIs(alertmail.alerts, alerts)
        self.assertEqual(alerts.agent_words("default/coder"), '"coder"')



class HealthAlerts(unittest.TestCase):
    """S21-S23: Warden's own problems, cause and step first, paths and settings on the Advanced line."""
    def test_storage(self):
        from gw.store import storage_problem
        from gw.ui import storage_words
        path = "/home/x/gorilla-warden.db"
        for err, step in (("database or disk is full", "Free some disk space."),
                          ("attempt to write a readonly database", "make Gorilla Warden's folder writable"),
                          ("database is locked", "Close any backup or database program using it.")):
            with self.subTest(err=err):
                text = storage_words(storage_problem(path, Exception(err)))
                main, adv = text.split("\n")
                self.assertIn(step, main)
                self.assertNotIn(path, main)
                self.assertEqual(adv, f"Advanced: {path}")
        text = storage_words(storage_problem(path, Exception("disk I/O error")))
        self.assertTrue(text.split("\n")[1].endswith("disk I/O error"))
        self.assertIn("put back a copy from a backup",
                      storage_words(storage_problem(path, Exception("file is not a database"))))

    def test_admission_down_says_early_not_late(self):
        from gw.ui import ADMISSION_DOWN
        self.assertIn("stopped a little early", ADMISSION_DOWN)
        self.assertNotIn("proxy", ADMISSION_DOWN)

    def test_exposed(self):
        from gw import config
        cfg = config.Config()
        cfg.ui_host = "0.0.0.0"
        main, adv = config.exposure_warning(cfg).split("\n")
        self.assertNotIn("tls_handled", main)
        self.assertIn("0.0.0.0", adv)
        self.assertIn("[ui] tls_handled = true", adv)



class UpdateLines(unittest.TestCase):
    def test_advanced_goes_last(self):
        from gw import updater
        msg = updater.message({"to": "0.7.0", "outcome": "not_started",
                               "reason": "couldn't download version 0.7.0; nothing changed. Check this computer's "
                                         "internet connection, then try again later.\nAdvanced: URLError"})
        self.assertTrue(msg.endswith(".\nAdvanced: URLError"), msg)
        self.assertNotIn("URLError", msg.split("\n")[0])
        msg = updater.message({"to": "0.7.0", "from": "0.6.9", "outcome": "rolled_back", "back_ok": False})
        main, adv = msg.split("\n")
        self.assertIn("Restart the computer", main)
        self.assertEqual(adv, "Advanced, in a terminal: gorilla-warden service check")
        msg = updater.message({"to": "0.7.0", "outcome": "not_started", "resumed": True,
                               "reason": "something went wrong\nAdvanced: OSError"})
        self.assertTrue(msg.endswith("\nAdvanced: OSError; in a terminal: gorilla-warden service check"), msg)


class Registry(unittest.TestCase):
    def test_server_address_and_owner_words(self):
        from gw.registry import RegistryError, check_base_url
        for url, said in (("ftp://x", "The server address must start with http:// or https://"),
                          ("http://x:99999", "The number after the colon in the server address must be 1 to 65535")):
            with self.assertRaises(RegistryError) as e:
                check_base_url(url)
            self.assertEqual(str(e.exception), said)
            self.assertNotIn("base URL", str(e.exception))


if __name__ == "__main__":
    unittest.main()
