# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Report a problem (gw/bugreport.py, plan 10): keys, tokens, sign-in headers and prompt text never get into a report."""
import json
import os
import signal
import subprocess
import tempfile
import unittest

from gw import bugreport
from tests.test_ui import H, UITest

SECRETS = ["sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "gw-3f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
           "fake-key-for-tests-1234567890", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
           "AKIAABCDEFGHIJKLMNOP1234", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",  # gitleaks:allow (synthetic look-alikes)
           "c2VjcmV0LXRoYXQtaXMtbG9uZy1lbm91Z2gtdG8tYmUtYS1rZXk=", "xai-0123456789abcdefABCDEF"]  # gitleaks:allow


class StripTest(unittest.TestCase):
    def test_keys_tokens_headers_removed(self):
        for s in SECRETS:
            with self.subTest(s):
                out, removed = bugreport.strip(f"upstream 401: invalid key {s} (check it)")
                self.assertNotIn(s, out)
                self.assertNotIn(s[8:20], out)
                self.assertEqual(sum(removed.values()), 1)
        for line in ("Authorization: Bearer abc.def", "x-api-key: whatever123", "cookie=gw_session=abcdef",
                     "Proxy-Authorization: Basic dXNlcjpwYXNz"):
            with self.subTest(line):
                out, removed = bugreport.strip(f"request had {line} in it")
                self.assertEqual(out, "request had [removed] in it")
                self.assertIn("looked like a sign-in header", removed)

    def test_review_leaks(self):
        """Found by the review of b42c170: each of these got through."""
        cases = {
            "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtnFEMI",
            "base64 secret with slashes wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY end": "K7MDENG",
            "proxy https://admin:Hunter2Pass!@proxy.corp.local:3128 refused": "Hunter2Pass",
            '{"api_key": "abcd1234efgh5678"}': "abcd1234efgh5678",  # gitleaks:allow
            '{"apiKey":"abcd1234efgh5678"}': "abcd1234efgh5678",  # gitleaks:allow
            '{"token": "tok123456789"}': "tok123456789",  # gitleaks:allow
            '{"password": "Hunter2Pass!"}': "Hunter2Pass",
            '"client_secret": "GOCSPX-abcdEFGH1234ijkl"': "GOCSPX",  # gitleaks:allow
            "GET /v1?key=ABCdef1234567890xyz&x=1": "ABCdef1234567890xyz",
            "?access_token=ya29.a0AfH6SMBxyz12345": "ya29",  # gitleaks:allow
            "password=Hunter2Pass! next": "Hunter2Pass",
            "Cookie session=8f3a9c1e2b7d4f60a1b2": "8f3a9c1e2b7d4f60a1b2",
            "AccountKey=abc/def+ghi==;": "abc/def+ghi",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAK\nabc\n-----END RSA PRIVATE KEY-----": "MIIBOgIBAAJBAK",
        }
        for text, secret in cases.items():
            with self.subTest(text):
                out, _ = bugreport.strip(text)
                self.assertNotIn(secret, out)
                out, _ = bugreport.strip(text, quotes=False)     # the user's own words too
                self.assertNotIn(secret, out)

    def test_pass_and_url_encoded_headers_removed(self):
        for text, secret in (("db pass=Tr0ub4dor&3 ok", "Tr0ub4dor"),
                             ("GET /x?h=Authorization%3A%20Bearer%20abcdefghij123 HTTP/1.1", "abcdefghij123"),
                             ("q=x-api-key%3Dzzzyyyxxx999&y=1", "zzzyyyxxx999")):
            with self.subTest(text):
                self.assertNotIn(secret, bugreport.strip(text)[0])
        self.assertEqual(bugreport.strip("bypass=on, passed 3 checks"), ("bypass=on, passed 3 checks", {}))

    def test_prefixed_password_names_removed(self):
        """smtp_password=..., DB_PASS: ...: the name rule needed a word boundary right before "password"."""
        for text, secret in (("smtp_password=hunter2xyz failed", "hunter2xyz"), ("SMTP_PASS: hunter2xyz error", "hunter2xyz"),
                             ("error db-password=s3cretpass", "s3cretpass"), ('"alerts_email_secret": "abc12345"', "abc12345")):
            with self.subTest(text):
                out, _ = bugreport.strip(text)
                self.assertNotIn(secret, out)
                self.assertIn(text.split(secret)[0].strip('"'), out)    # the name stays

    def test_master_keys_starting_with_dash_or_underscore_removed(self):
        """About 3% of Fernet keys start with - or _; the mixed-case rule couldn't start a match in them."""
        from cryptography.fernet import Fernet
        keys = ["-sd-PSHrQmIEKSYGLFNEPPdzeWQ7JpblvnxxzV04_EQ=",
                "9YBEoFomkgdC5L-rk-AbqcXN8CY4cd9Il-1n4vpJV6Q=",     # a -rk- inside: was cut there, its head shown
                "Ab3dEfGhIjKlMnOpQr-AIzaSyTuVwXyZ0123456789a=", "_x" + Fernet.generate_key().decode()[2:],
                "--" + Fernet.generate_key().decode()[2:]] + [Fernet.generate_key().decode() for _ in range(2000)]
        for k in keys:
            for text in (k, f"master key {k} read", f"key file: '{k}'"):
                out, _ = bugreport.strip(text)
                self.assertNotIn(k.strip("-_=")[:12], out, text)

    def test_review_overstripping(self):
        for text in ("warning: can't reach https://api.anthropic.com/v1/messages, the agent didn't get an answer in time",
                     "started gorilla-warden-update-1759915824.service",
                     "agent claude-code-desktop-subscription-main over its limit",
                     "wrote /home/user/gorilla-warden-engine/results/replay-20261007-154032.json",
                     '  File "/home/user/.local/lib/gorilla-warden/versions/0.5.0/_internal/gw/updater.py", line 3',
                     "/home/user/Documents/MyProject2026/build/output",
                     # probe round 31: a space in the user's folder name took the file out of every traceback line
                     '  File "C:\\Users\\Ana Mar\u00eda O\'Brien\\Downloads\\gorilla-warden-0.9.1\\gw\\app.py", line 3',
                     '  File "/Users/Jos\u00e9 P\u00e9rez/Library/Application Support/src/gorilla-warden/gw/proxy.py", line 9'):
            with self.subTest(text):
                self.assertEqual(bugreport.strip(text), (text, {}))
        # a long quoted text that merely starts like a path is still taken out (it could be part of a prompt)
        out, _ = bugreport.strip('upstream 400: "/review the billing module so that invoices are rounded half-even"')
        self.assertNotIn("billing", out)

    def test_exception_lines_count_as_problems(self):
        lines = bugreport.problem_lines([      # the filter itself: the log's source differs per OS
            "Traceback (most recent call last):", '  File "x.py", line 1', "sqlite3.OperationalError: locked",
            "ConnectionResetError: peer"])
        self.assertEqual(len(lines), 3)

    def test_prompt_like_quotes_removed_but_not_from_the_users_words(self):
        prompt = '"Please refactor the billing module so that invoices are rounded half-even everywhere"'
        out, removed = bugreport.strip(f"upstream 400: {prompt}")
        self.assertNotIn("billing", out)
        self.assertIn("long quoted text (could be part of a prompt)", removed)
        out, _ = bugreport.strip(f"I saw {prompt}", quotes=False)
        self.assertIn("billing", out)

    def test_ordinary_text_kept(self):
        text = ("2026-10-08T09:41:02-0500 devbox gorilla-warden[1234]: daily check: couldn't reach the update "
                "server (ClientConnectorError) /home/user/.local/lib/gorilla-warden/versions/0.5.0/gorilla-warden "
                "port 8790 version 0.5.0 (abc1234) Ubuntu 24.04 x86_64")
        out, removed = bugreport.strip(text)
        self.assertEqual((out, removed), (text, {}))


class BuildTest(unittest.TestCase):
    def test_report(self):
        lines = bugreport.problem_lines([      # the filter itself: the log's source differs per OS
            "09:00 gorilla-warden[1]: Gorilla Warden is running",
            f"09:01 gorilla-warden[1]: daily check: couldn't reach the update server key {SECRETS[0]}",
            "09:02 gorilla-warden[1]: proxy 1 exited (exit code 1); restarting",
        ])
        self.assertEqual(len(lines), 2, "only problem lines")
        rep = bugreport.build("It stopped after I pasted sk-ant-api03-AbCdEfGhIjKlMnOp1234 by mistake",
                              "me@example.com", lines=lines)
        t = rep["text"]
        self.assertIn("It stopped after I pasted [removed] by mistake", t)
        self.assertIn("Reply to: me@example.com", t)
        self.assertIn("exit code 1", t)
        self.assertNotIn("AbCdEf", t)
        self.assertIn("2 items removed automatically (2 looked like a key, token or password)", t)
        self.assertTrue(rep["file_name"].startswith("gorilla-warden-report-"))

    def test_this_computers_and_the_users_name_replaced(self):
        from unittest import mock
        with mock.patch("socket.gethostname", return_value="alexs-laptop.lan"), \
                mock.patch("getpass.getuser", return_value="alexsmith"):
            removed = {}
            t = bugreport.personal("2026-10-16T19:00 alexs-laptop gorilla-warden[1]: error in /home/alexsmith/x.py, "
                                   "C:\\Users\\Ana María\\AppData\\gw.log and /Users/bob/y as alexsmith on "
                                   "alexs-laptop.lan; a alexsmithy word stays", removed)
        self.assertEqual(t, "2026-10-16T19:00 [this computer] gorilla-warden[1]: error in /home/[user]/x.py, "
                            "C:\\Users\\[user]\\AppData\\gw.log and /Users/[user]/y as [user] on "
                            "[this computer]; a alexsmithy word stays")
        self.assertEqual(removed, {bugreport.PERSONAL: 6})

    def test_addresses_that_say_where_the_user_is_show_only_whether_set(self):
        from gw import config
        cfg = config.Config(db="/home/alexsmith/gw.db")
        cfg.public_url, cfg.ui_allowed_hosts = "http://alexs-macbook.tail1234.ts.net:8790", ["alex-desktop.local"]
        cfg.updates_url = "https://abcdeftoken99@corp-gw.example/x"
        t = "\n".join(bugreport.settings_lines(cfg))
        for s in ("tail1234", "alex-desktop", "abcdeftoken99", "alexsmith"):
            self.assertNotIn(s, t)
        self.assertIn("public_url: set", t)
        self.assertIn("updates_url: set", t)

    def test_escaped_and_network_paths_and_emails_replaced(self):
        # Python's OSError text doubles the backslashes, and a Windows service runs as LocalSystem, so the user's
        # name wouldn't be caught by getuser()
        from unittest import mock
        with mock.patch("getpass.getuser", return_value="PC1$"), mock.patch("socket.gethostname", return_value="pc1"):
            removed = {}
            t = bugreport.personal("PermissionError: [Errno 13] Permission denied: "
                                   "'C:\\\\Users\\\\Ana Maria\\\\.claude\\\\settings.json' and C:/Users/bob/x, "
                                   "share \\\\fileserver\\home\\anam\\gw.log or '\\\\\\\\corp-fs\\\\s\\\\x', "
                                   "mail ana.maria+gw@corp.example.com; https://u:pw@host.example stays for the key rule",
                                   removed)
        for s in ("Ana Maria", "bob", "fileserver", "anam", "corp-fs", "ana.maria", "corp.example.com"):
            self.assertNotIn(s, t)
        self.assertIn("'C:\\\\Users\\\\[user]\\\\.claude\\\\settings.json'", t)
        self.assertIn("C:/Users/[user]/x", t)
        self.assertIn("share \\\\[network path] or '\\\\[network path]'", t)
        self.assertIn("mail [email];", t)
        self.assertIn("https://u:pw@host.example", t)       # strip() then takes the password out
        self.assertEqual(removed, {bugreport.PERSONAL: 5})

    def test_custom_provider_hosts_left_out_of_settings(self):
        from gw import config
        cfg = config.Config()
        cfg.outbound_proxy = "http://proxy.corp-internal.example:3128"
        cfg.upstreams = {"openai": "http://gpu-box.tail1234.ts.net:11434/v1", "anthropic": "http://127.0.0.1:8791"}

        class Conn:
            def __init__(self, name, url):
                self.name, self.provider, self.kind, self.base_url, self.has_key, self.id = \
                    name, "openai_compatible", "api", url, True, name

        class Reg:
            def mode(self): return "on"
            # onboarding names a connection after its address (review, Oct 20: the name showed the host)
            def connections(self): return [Conn("Codex's endpoint (LLM.corp-internal.example)",
                                                "https://llm.corp-internal.example/v1"),
                                           Conn("b", "https://api.anthropic.com"), Conn("c", "")]

            def agents(self):
                class A:
                    tenant, name, team, enabled, settings = "zq7-tenant", "codex", "t", True, {}
                    connection_id = "Codex's endpoint (LLM.corp-internal.example)"
                return [A()]
        t = "\n".join(bugreport.settings_lines(cfg, Reg()))
        for s in ("corp-internal", "gpu-box", "tail1234"):
            self.assertNotIn(s, t)
        self.assertIn("outbound_proxy: set", t)
        self.assertIn("http://[custom host]:11434/v1", t)
        self.assertIn("http://127.0.0.1:8791", t)
        self.assertIn("https://[custom host]/v1", t)
        self.assertIn("https://api.anthropic.com,", t)
        self.assertIn("connection c: openai_compatible, api, none,", t)
        self.assertIn("connection Codex's endpoint ([custom host]): openai_compatible, api, https://[custom host]/v1", t)
        self.assertIn("agent zq7-tenant/codex: team t, connection Codex's endpoint ([custom host]),", t)
        self.assertIn("connection b: ", t)

    def test_no_log_is_fine(self):
        self.assertEqual(bugreport.log_lines(None, run=lambda *a, **k: (_ for _ in ()).throw(OSError())), [])


class OfferTest(unittest.TestCase):
    """The offer after something went wrong (plan 10): once per event, newest first, nothing older than a week."""
    def setUp(self):
        from gw.registry import Registry
        from gw.vault import Vault
        self.d = tempfile.mkdtemp()
        self.reg = Registry(os.path.join(self.d, "u.db"), Vault(os.path.join(self.d, "k")))
        self.addCleanup(self.reg.close)

    def test_nothing_wrong_no_offer(self):
        self.assertIsNone(bugreport.offer(self.reg, self.d))
        self.assertIsNone(bugreport.offer(self.reg, None))

    def test_crash_offered_once(self):
        bugreport.record_crash(self.d, "proxy", 1, now=1000.0)
        bugreport.record_crash(self.d, "dashboard", 3221225477, now=2000.0)    # Windows access violation
        o = bugreport.offer(self.reg, self.d, now=2100.0)
        self.assertEqual(o["key"], "crash:2000.0")
        self.assertIn("(the dashboard) stopped unexpectedly (exit code 3221225477) and was restarted", o["why"])
        self.assertEqual(o["more"], 1)
        bugreport.dismiss(self.reg, self.d, now=2100.0)
        self.assertIsNone(bugreport.offer(self.reg, self.d, now=2100.0), "both events count as asked")
        bugreport.record_crash(self.d, "proxy", 1, now=3000.0)
        o = bugreport.offer(self.reg, self.d, now=3000.0)
        self.assertEqual((o["key"], o["more"]), ("crash:3000.0", 0))
        self.assertIn("the proxy agents send to", o["why"])
        self.assertIsNone(bugreport.offer(self.reg, self.d, now=3000.0 + 8 * 86400), "a week later: not offered")

    def test_stops_are_not_crashes_and_the_list_is_capped(self):
        bugreport.record_crash(self.d, "proxy", -signal.SIGTERM)
        bugreport.record_crash(self.d, "proxy", -signal.SIGINT)
        bugreport.record_crash(self.d, "proxy", 0)
        bugreport.record_crash(self.d, "proxy", 0xC000013A)
        self.assertEqual(bugreport.crashes(self.d), [])
        for i in range(30):
            bugreport.record_crash(self.d, "proxy", -9, now=float(i))
        self.assertEqual([c["ts"] for c in bugreport.crashes(self.d)], [float(i) for i in range(10, 30)])
        with open(os.path.join(self.d, bugreport.CRASHES), "w") as f:
            f.write("{not json")
        self.assertEqual(bugreport.crashes(self.d), [])
        bugreport.record_crash(self.d, "proxy", 1, now=5.0)       # a broken file is started over
        self.assertEqual(len(bugreport.crashes(self.d)), 1)
        bugreport.record_crash(os.path.join(self.d, "missing"), "proxy", 1)    # never raises

    def test_rollback_and_install_error(self):
        self.reg.set_setting("updates_last", json.dumps({"to": "9.9.10", "from": "9.9.9", "outcome": "rolled_back",
                                                          "started": 900.0, "finished": 1000.0}))
        o = bugreport.offer(self.reg, self.d, now=1100.0)
        self.assertEqual(o["key"], "rollback:9.9.10")
        self.assertIn("went back to 9.9.9", o["why"])
        bugreport.dismiss(self.reg, self.d, now=1100.0)
        self.assertIsNone(bugreport.offer(self.reg, self.d, now=1100.0))
        self.reg.set_setting("updates_last", json.dumps({"to": "9.9.12", "outcome": "updated", "finished": 1200.0}))
        self.assertIsNone(bugreport.offer(self.reg, self.d, now=1300.0), "a good update isn't a problem")
        self.reg.set_setting("updates_try", json.dumps({"version": "9.9.11", "ts": 1400.0,
                                                         "error": "the download's checksum didn't match."}))
        o = bugreport.offer(self.reg, self.d, now=1500.0)
        self.assertEqual(o["key"], "install:9.9.11")
        self.assertIn("Installing the update to 9.9.11 didn't work: the download's checksum didn't match.", o["why"])
        bugreport.dismiss(self.reg, self.d, now=1500.0)
        self.reg.set_setting("updates_try", json.dumps({"version": "9.9.11", "ts": 87800.0, "error": "again"}))
        self.assertIsNone(bugreport.offer(self.reg, self.d, now=87900.0), "the daily retry of the same version: asked once")
        self.reg.set_setting("report_offer_seen", "{broken")
        self.assertEqual(bugreport.offer(self.reg, self.d, now=87900.0)["key"], "install:9.9.11")


    def test_an_update_that_was_given_up_on_is_offered_as_a_report(self):
        # cut off too often: maybe left on the unchecked new version (review Nov 18)
        self.reg.set_setting("updates_last", json.dumps({"to": "9.9.10", "from": "9.9.9", "outcome": "gave_up",
                                                          "started": 1000.0, "finished": 1000.0}))
        o = bugreport.offer(self.reg, self.d, now=1100.0)
        self.assertEqual(o["key"], "rollback:9.9.10")
        self.assertIn("couldn't be finished", o["why"])


class ReportUITest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp, asyncTearDown, j = UITest.asyncSetUp, UITest.asyncTearDown, UITest.j

    async def test_endpoint(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        self.reg.add_connection("main", "api", "anthropic", "https://api.anthropic.com", api_key=SECRETS[0])
        self.assertEqual((await self.j("POST", "/api/report", {"what": "x"}, headers={}))[0], 403)   # CSRF
        st, rep = await self.j("POST", "/api/report", {"what": "The dashboard froze", "email": 5})
        self.assertEqual(st, 200)
        self.assertIn("The dashboard froze", rep["text"])
        self.assertIn("(no email given)", rep["text"])
        self.assertNotIn(SECRETS[0], rep["text"])
        self.assertEqual(rep["email_to"], bugreport.REPORT_EMAIL)

    async def test_no_key_token_or_prompt_from_the_database_gets_in(self):
        # the tenant is a name no computer's user has: the report hides this computer's user name, so "initech" failed
        # on a machine whose user is initech (audit 2)
        """Initech, Oct 16: the report holds recent blocked requests and the settings, never keys, tokens or prompts."""
        import time
        from gw.store import Store
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        cid = self.reg.add_connection("main", "api", "anthropic", "https://api.anthropic.com", api_key=SECRETS[0])
        _, token = self.reg.add_agent("zq7-tenant", "eng", "coder", cid, {"on_limit": "block", "max_usd_per_day": 3})
        self.reg.set_setting("alert_email", json.dumps({"smtp_password": "Sm7pPassw0rdSecretValue"}))
        prompt = "PLEASE REFACTOR THE BILLING MODULE zebra1019"
        st = Store(self.cfg.db)
        now = time.time()
        base = {"tenant": "zq7-tenant", "team": "eng", "agent": "coder", "job": "-", "model": "m", "input": 1,
                "cache_read": 0, "cache_write": 0, "output": 1, "cost_usd": 0.0, "billing": "api"}
        st.log({**base, "ts": now - 60, "status": 429, "rules": "blocked:agent_usd_per_day",
                "error": "blocked: agent zq7-tenant/coder used $3.10 in the last 24 hours (limit $3.00)"})
        st.log({**base, "ts": now - 50, "status": 400, "rules": "",
                "error": f'provider said: "{prompt} with key {SECRETS[2]} and more words to make it long"'})
        st.log({**base, "ts": now - 40, "status": 200, "rules": "passthrough:/v1/files/blocked:x", "error": None})
        st.flush(); st.close()
        status, rep = await self.j("POST", "/api/report", {"what": "Blocked too early"})
        self.assertEqual(status, 200)
        t = rep["text"]
        self.assertIn("zq7-tenant/coder HTTP 429 (blocked:agent_usd_per_day): agent zq7-tenant/coder used $3.10 in the last 24 "
                      "hours (limit $3.00); stopped", t)
        self.assertIn("connection main: anthropic, api, https://api.anthropic.com, key stored: yes", t)
        self.assertIn('"max_usd_per_day": 3', t)
        self.assertNotIn("passthrough", t)                   # not a refusal
        for secret in (SECRETS[0], SECRETS[2], token, "Sm7pPassw0rdSecretValue", "zebra1019", "long-enough-1"):
            self.assertNotIn(secret, t)
            self.assertNotIn(secret, json.dumps(rep))
        token_hash = self.reg.db.execute("SELECT token_hash FROM agents").fetchone()[0]
        self.assertNotIn(token_hash, t)

    async def test_offer_in_state_until_answered(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        self.assertIsNone((await self.j("GET", "/api/state"))[1]["report_offer"])
        bugreport.record_crash(os.path.dirname(self.cfg.db), "proxy", 1)
        self.assertIn("the proxy agents send to", (await self.j("GET", "/api/live"))[1]["report_offer"]["why"])
        bugreport.record_crash(os.path.dirname(self.cfg.db), "admission", 1)
        o = (await self.j("GET", "/api/state"))[1]["report_offer"]
        self.assertIn("the shared limit checker", o["why"])
        self.assertEqual((await self.j("POST", "/api/report/offer-seen", {}, headers={}))[0], 403)   # CSRF
        self.assertEqual(await self.j("POST", "/api/report/offer-seen", {}), (200, {"report_offer": None}))
        self.assertIsNone((await self.j("GET", "/api/state"))[1]["report_offer"])
        bugreport.record_crash(os.path.dirname(self.cfg.db), "proxy", 1)
        self.assertIn("the proxy agents send to", (await self.j("GET", "/api/live"))[1]["report_offer"]["why"])


if __name__ == "__main__":
    unittest.main()
