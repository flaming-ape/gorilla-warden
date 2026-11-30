"""Email alerts through the user's own mail server (gw/alertmail.py): settings checks, the stored password, sending
to a local stand-in SMTP server, the hourly cap and plain-English errors."""
import json
import os
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import alertmail, config
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

H = {"X-GW-UI": "1"}
GOOD = {"enabled": True, "host": "127.0.0.1", "port": 2525, "security": "none", "user": "", "from": "gw@example.com",
        "to": "me@example.com", "password": ""}


class FakeSMTP(socketserver.ThreadingTCPServer):
    """Just enough SMTP for smtplib: keeps each message's DATA."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        self.messages = []
        super().__init__(("127.0.0.1", 0), self.Handler)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            w = lambda line: self.wfile.write(line.encode() + b"\r\n")
            w("220 fake ESMTP")
            data = None
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                if data is not None:
                    if line in (b".\r\n", b".\n"):
                        self.server.messages.append(b"".join(data).decode())
                        data = None
                        w("250 queued")
                    else:
                        data.append(line)
                    continue
                cmd = line[:4].upper()
                if cmd == b"EHLO":
                    w("250 fake")
                elif cmd == b"DATA":
                    data = []
                    w("354 go")
                elif cmd == b"QUIT":
                    w("221 bye")
                    return
                else:
                    w("250 ok")


class TLSFakeSMTP(FakeSMTP):
    """FakeSMTP behind TLS with a test CA's certificate for 'localhost': `starttls` upgrades after STARTTLS (587),
    `ssl` from the first byte (465). Keeps the AUTH line's arrival, never its content."""

    def __init__(self, mode, server_ctx):
        self.mode, self.server_ctx, self.authed, self.tls_seen = mode, server_ctx, 0, 0
        super().__init__()

    def handle_error(self, request, client_address):     # the refused handshakes of test_wrong_name_refused
        pass

    class Handler(socketserver.StreamRequestHandler):
        def setup(self):
            if self.server.mode == "ssl":
                self.request = self.server.server_ctx.wrap_socket(self.request, server_side=True)
                self.server.tls_seen += 1
            super().setup()

        def handle(self):
            w = lambda line: (self.wfile.write(line.encode() + b"\r\n"), self.wfile.flush())
            w("220 fake ESMTP")
            data, secure = None, self.server.mode == "ssl"
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                if data is not None:
                    if line in (b".\r\n", b".\n"):
                        self.server.messages.append(b"".join(data).decode())
                        data = None
                        w("250 queued")
                    else:
                        data.append(line)
                    continue
                cmd = line[:8].upper()
                if cmd.startswith(b"EHLO"):
                    w("250-fake")
                    w("250 STARTTLS" if not secure else "250 AUTH PLAIN LOGIN")
                elif cmd.startswith(b"STARTTLS"):
                    w("220 go ahead")
                    self.request = self.server.server_ctx.wrap_socket(self.request, server_side=True)
                    self.rfile, self.wfile = self.request.makefile("rb"), self.request.makefile("wb")
                    self.server.tls_seen += 1
                    secure = True
                elif cmd.startswith(b"AUTH"):
                    self.server.authed += secure
                    w("235 ok")
                elif cmd.startswith(b"DATA"):
                    data = []
                    w("354 go")
                elif cmd.startswith(b"QUIT"):
                    w("221 bye")
                    return
                else:
                    w("250 ok")


class TLSSendTest(unittest.TestCase):
    """STARTTLS and SSL with a real TLS handshake and the certificate's name checked (initech, Oct 18: every send to
    a real mail provider's server failed with "check_hostname requires server_hostname"; the other tests stand in for smtplib)."""

    def setUp(self):
        import ssl
        from tests.test_tls import _make_certs
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        paths = _make_certs(d.name)
        self.server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_ctx.load_cert_chain(paths["cert"], paths["key"])
        # like tls.client_context(): names and certificates checked; trusts only the test CA (the OS store can't
        # take it on Windows and macOS)
        self.client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.client_ctx.load_verify_locations(cafile=paths["ca"])
        self.assertTrue(self.client_ctx.check_hostname)

    def serve(self, mode):
        srv = TLSFakeSMTP(mode, self.server_ctx)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def settings(self, srv, security, host="localhost"):
        return {"host": host, "port": srv.server_address[1], "security": security, "user": "initech",
                "password": "fake-mail-pass", "from": "gw@example.com", "to": ["me@example.com"]}

    def test_starttls_and_ssl_send_with_the_name_checked(self):
        for security in ("starttls", "ssl"):
            with self.subTest(security=security), mock.patch.object(alertmail.tls, "client_context",
                                                                    return_value=self.client_ctx):
                srv = self.serve(security)
                alertmail.send(self.settings(srv, security), "Loop stopped", "body", deadline=20)
                self.assertEqual((srv.tls_seen, srv.authed, len(srv.messages)), (1, 1, 1))

    def test_wrong_name_refused(self):
        import ssl
        for security in ("starttls", "ssl"):
            with self.subTest(security=security), mock.patch.object(alertmail.tls, "client_context",
                                                                    return_value=self.client_ctx):
                srv = self.serve(security)
                # the certificate is for 'localhost', not 127.0.0.1: the name check is on, not skipped
                with self.assertRaises(ssl.SSLCertVerificationError):
                    alertmail.send(self.settings(srv, security, host="127.0.0.1"), "Loop stopped", "body",
                                   deadline=20)
                self.assertEqual((srv.authed, srv.messages), (0, []))


def registry():
    d = tempfile.mkdtemp()
    cfg = config.Config(db=os.path.join(d, "u.db"))
    from gw.store import Store
    Store(cfg.db).close()
    return cfg, Registry(cfg.db, Vault(os.path.join(d, "k")))


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.cfg, self.reg = registry()

    def test_checks(self):
        bad = [{"security": "none", "host": "smtp.example.com"},          # password in the clear over the network
               {"from": "x\r\nBcc: a@b.co"}, {"to": "a@b.co\r\nBcc: c@d.co"}, {"to": ",".join(["a@b.co"] * 6)},
               {"to": ""}, {"host": "smtp.example.com\r\nX"}, {"port": 0}, {"security": "tls13"}, {"enabled": "yes"},
               {"user": "a\nb"}, {"password": 5}]
        for change in bad:
            with self.assertRaises(ValueError, msg=change):
                alertmail.save(self.reg, {**GOOD, **change})
        self.assertEqual(alertmail.load(self.reg)["host"], "")               # nothing kept from a refused save
        for host in ("localhost", "127.0.0.1", "::1", "[::1]"):
            alertmail.save(self.reg, {**GOOD, "host": host})

    def test_password_encrypted_kept_removed(self):
        alertmail.save(self.reg, {**GOOD, "security": "starttls", "host": "smtp.example.com", "user": "u",
                                  "password": "s3cret-pw"})
        raw = self.reg.get_setting("alerts_email_secret")
        self.assertNotIn("s3cret", raw)
        self.assertNotIn("s3cret", json.dumps(alertmail.load(self.reg)))
        self.assertTrue(alertmail.load(self.reg)["has_password"])
        alertmail.save(self.reg, {**GOOD, "password": ""})                  # empty: keep it
        self.assertEqual(alertmail._password(self.reg), "s3cret-pw")
        alertmail.save(self.reg, {**GOOD, "password": None})                # None: remove it
        self.assertFalse(alertmail.load(self.reg)["has_password"])

    def test_password_never_follows_a_new_server_or_user(self):
        # review: saving a new host with an empty password sent the stored one to it
        base = {**GOOD, "security": "starttls", "host": "smtp.good.example", "user": "initech"}
        alertmail.save(self.reg, {**base, "password": "s3cret"})
        for change in ({"host": "evil.attacker.example"}, {"user": "other"}):
            with self.assertRaises(ValueError):
                alertmail.save(self.reg, {**base, **change, "password": ""})
        alertmail.save(self.reg, {**base, "port": 465, "security": "ssl", "password": ""})   # same server: kept
        self.assertEqual(alertmail._password(self.reg), "s3cret")
        alertmail.save(self.reg, {**base, "host": "evil.attacker.example", "password": "new"})   # typed again: fine

    def test_addresses_that_would_change_the_recipients(self):
        for to in ("a(b@y.example, me@x.example", "x:y@x.example", "a\x00b@x.example", "é@x.example",
                   "a@b@x.example", "a b@x.example", "a@x..example"):
            with self.assertRaises(ValueError, msg=to):
                alertmail.save(self.reg, {**GOOD, "to": to})

    def test_bracketed_ipv6_stored_bare(self):
        self.assertEqual(alertmail.save(self.reg, {**GOOD, "host": "[::1]"})["host"], "::1")
        for host in ("[::1", "::1]"):
            with self.assertRaises(ValueError):
                alertmail.save(self.reg, {**GOOD, "host": host})

    def test_unknown_mail_server_name_on_every_os(self):
        """macOS reports an unknown name as errno 8, which got the raw error instead of the plain one."""
        import socket
        for errno in (-2, 8, 11001):
            self.assertEqual(alertmail._plain_error(socket.gaierror(errno, "not known")),
                             "the mail server's name couldn't be found")

    def test_plain_error_for_no_auth(self):
        import smtplib
        self.assertIn("doesn't accept a user name", alertmail._plain_error(
            smtplib.SMTPNotSupportedError("SMTP AUTH extension not supported by server.")))
        self.assertIn("STARTTLS", alertmail._plain_error(smtplib.SMTPNotSupportedError("STARTTLS extension not supported")))

    def test_no_decrypt_while_off(self):
        alertmail.save(self.reg, {**GOOD, "enabled": False, "user": "u", "password": "pw"})
        with mock.patch.object(self.reg.vault, "decrypt", side_effect=AssertionError("decrypted")):
            self.assertFalse(alertmail.Mailer(self.reg).alert({"title": "t", "text": "x", "ts": 0, "agent": "a"}))

    # where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
    # since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
    @mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
    def test_unreadable_password_shown_not_silent(self):
        """Probe round 13: with a new master key (key file lost or restored) every alert email was dropped while
        the dashboard showed email on and no error."""
        alertmail.save(self.reg, {**GOOD, "user": "u", "password": "pw"})
        self.reg.vault = Vault(os.path.join(tempfile.mkdtemp(), "k2"))
        m = alertmail.Mailer(self.reg)
        self.assertFalse(m.alert({"title": "t", "text": "x", "ts": 0, "agent": "a"}))
        self.assertIn("can't be read", m.status["last_error"])

    def test_off_and_empty_is_fine(self):
        self.assertEqual(alertmail.save(self.reg, {"enabled": False})["enabled"], False)


class SendTest(unittest.TestCase):
    def setUp(self):
        self.cfg, self.reg = registry()
        self.srv = FakeSMTP()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        alertmail.save(self.reg, {**GOOD, "port": self.srv.server_address[1]})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def wait(self, n):
        for _ in range(1000):          # up to 10 s: CI runners can be slow
            if len(self.srv.messages) >= n:
                return
            time.sleep(0.01)

    def alert(self, i=1):
        return {"id": i, "ts": time.time(), "kind": "loop", "agent": "default/coder", "title": "Loop stopped",
                "text": "default/coder was repeating the same request; Gorilla Warden stopped it."}

    def test_alert_email(self):
        m = alertmail.Mailer(self.reg, machine=lambda: "initech-desktop")
        self.assertTrue(m.alert(self.alert()))
        self.wait(1)
        msg = self.srv.messages[0]
        self.assertIn('Subject: Gorilla Warden on initech-desktop: Loop stopped ("coder")', msg)
        self.assertIn("To: me@example.com", msg)
        self.assertIn("was repeating the same request", msg)
        for _ in range(1000):
            if m.status["last_ok"]:
                break
            time.sleep(0.01)
        self.assertIsNone(m.status["last_error"])

    def test_alert_email_has_the_full_text(self):
        import email.policy
        a = dict(self.alert(), text="short…", full="default/coder was repeating the same request. " + "more " * 80 + "END")
        self.assertTrue(alertmail.Mailer(self.reg).alert(a))
        self.wait(1)
        body = email.message_from_string(self.srv.messages[0], policy=email.policy.default).get_content()
        self.assertIn(a["full"], " ".join(body.split()))
        self.assertNotIn("short…", body)

    def test_hourly_cap_and_off(self):
        now = [1000.0]
        m = alertmail.Mailer(self.reg, clock=lambda: now[0])
        sent = [m.alert(self.alert(i)) for i in range(alertmail.PER_HOUR + 3)]
        self.assertEqual(sent.count(True), alertmail.PER_HOUR)
        self.assertEqual(m.status["skipped"], 3)
        now[0] += 3601
        self.assertTrue(m.alert(self.alert()))
        alertmail.save(self.reg, {**GOOD, "enabled": False, "port": self.srv.server_address[1]})
        now[0] += 3601
        self.assertFalse(m.alert(self.alert()))

    def test_clock_set_back_does_not_stop_emails(self):
        """Probe round 10: emails sent while the wall clock was ahead counted against the hourly cap until the
        clock caught up again (hours with no alert emails after NTP set the clock back)."""
        now = [1000.0 + 6 * 3600]
        m = alertmail.Mailer(self.reg, clock=lambda: now[0])
        for i in range(alertmail.PER_HOUR):
            m.alert(self.alert(i))
        now[0] -= 6 * 3600
        self.assertTrue(m.alert(self.alert()))
        self.wait(alertmail.PER_HOUR + 1)

    def test_plain_errors(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        alertmail.save(self.reg, {**GOOD, "port": port})
        m = alertmail.Mailer(self.reg)
        m.prepare_test()
        self.assertEqual(m.test(), "couldn't reach the mail server (address, port or firewall)")

    def test_non_ascii_password_never_shown(self):
        fake = mock.MagicMock()
        fake.SMTP.return_value.login.side_effect = lambda u, p: (u + p).encode("ascii")   # as smtplib's AUTH does
        alertmail.save(self.reg, {**GOOD, "host": "smtp.example.com", "security": "starttls", "port": 587,
                                  "user": "u", "password": "p\u00e4ssw\u00f6rd"})
        with self.assertRaises(UnicodeError) as cm:
            alertmail.send(alertmail.settings_for_send(self.reg), "s", "b", smtp=fake)
        msg = alertmail._plain_error(cm.exception)
        self.assertNotIn("\\xe4", msg)
        self.assertNotIn("position", msg)
        self.assertIn("ASCII", msg)

    def test_tls_paths_use_a_verifying_context(self):
        fake = mock.MagicMock()
        alertmail.save(self.reg, {**GOOD, "host": "smtp.example.com", "security": "starttls", "port": 587,
                                  "user": "u", "password": "pw"})
        alertmail.send(alertmail.settings_for_send(self.reg), "s", "b", smtp=fake)
        conn = fake.SMTP.return_value
        ctx = conn.starttls.call_args[1]["context"]
        self.assertTrue(ctx.check_hostname)
        conn.login.assert_called_once_with("u", "pw")
        alertmail.save(self.reg, {**GOOD, "host": "smtp.example.com", "security": "ssl", "port": 465})
        alertmail.send(alertmail.settings_for_send(self.reg), "s", "b", smtp=fake)
        self.assertTrue(fake.SMTP_SSL.call_args[1]["context"].check_hostname)


class DeadlineTest(unittest.TestCase):
    """A mail server answering byte by byte never hits the 20 s per-read timeout; the whole send has a deadline."""

    def trickler(self, greet_fully: bool):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def run():
            conn, _ = srv.accept()
            with conn:
                try:
                    if greet_fully:
                        conn.sendall(b"220 slow ESMTP\r\n")
                        conn.recv(1024)                     # EHLO: the answer never ends
                        conn.sendall(b"250-")
                    while not stop.wait(0.05):
                        conn.sendall(b"x")
                except OSError:
                    pass
        threading.Thread(target=run, daemon=True).start()
        return srv.getsockname()[1]

    def test_a_trickling_server_is_cut_at_the_deadline(self):
        for greet_fully in (False, True):           # stuck in the greeting (connect) and later (EHLO)
            port = self.trickler(greet_fully)
            c = {**GOOD, "port": port, "to": ["me@example.com"], "password": None}
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError) as cm:
                alertmail.send(c, "s", "b", deadline=0.5)
            self.assertLess(time.monotonic() - t0, 5)       # was: until the server stopped (forever here)
            self.assertIn("too slowly", alertmail._plain_error(cm.exception))

    def test_a_normal_send_leaves_no_timer_behind(self):
        srv = FakeSMTP()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        alertmail.send({**GOOD, "port": srv.server_address[1], "to": ["me@example.com"], "password": None}, "s", "b")
        self.assertEqual(len(srv.messages), 1)
        for t in [t for t in threading.enumerate() if isinstance(t, threading.Timer)]:
            t.join(1)                                   # cancelled: ends at once, not after DEADLINE_S
            self.assertFalse(t.is_alive())


class EndpointTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg, self.reg = registry()
        self.app = make_ui_app(self.cfg, self.reg)
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()
        await uiauth.sign_up(self.c, self.cfg.db)
        self.srv = FakeSMTP()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    async def asyncTearDown(self):
        await self.c.close()
        self.srv.shutdown()
        self.srv.server_close()

    async def j(self, method, path, body=None):
        r = await self.c.request(method, path, json=body, headers=H)
        return r.status, json.loads(await r.read() or b"{}")

    async def test_save_test_and_alerts_by_email(self):
        st, d = await self.j("POST", "/api/alerts/email", {**GOOD, "host": "smtp.example.com"})
        self.assertEqual(st, 400)
        self.assertIn("in the clear", d["error"])                          # the plain reason, not "malformed"
        st, d = await self.j("POST", "/api/alerts/email", {**GOOD, "port": self.srv.server_address[1], "password": "pw-1"})
        self.assertEqual(st, 200)
        self.assertNotIn("pw-1", json.dumps(d))
        self.assertTrue(d["email"]["has_password"])
        st, d = await self.j("POST", "/api/alerts/email/test", {})
        self.assertEqual((st, d), (200, {"ok": True, "error": None}))
        self.app["ui"].alerts.on_event({"type": "done", "agent": "t/a", "outcome": "blocked", "reason": "over budget"})
        for _ in range(1000):
            if len(self.srv.messages) >= 2:
                break
            time.sleep(0.01)
        self.assertIn('"a" (owner "t"): over budget', self.srv.messages[1])

    async def test_test_before_setup_is_plain(self):
        st, d = await self.j("POST", "/api/alerts/email/test", {})
        self.assertEqual(st, 200)
        self.assertFalse(d["ok"])
        self.assertIn("isn't set up yet", d["error"])
        self.assertNotIn("ValueError", d["error"])

    async def test_needs_sign_in(self):
        await self.c.post("/api/logout", headers=H)
        self.assertEqual((await self.j("POST", "/api/alerts/email/test", {}))[0], 401)


if __name__ == "__main__":
    unittest.main()
