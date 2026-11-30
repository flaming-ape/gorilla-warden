# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Alerts by email through the user's own mail server (plan D6, free core). Off until the user fills it in.

The one outgoing connection here goes to the mail server the user typed in (Settings tab, Alerts), never anywhere
else; it carries the alert's short line (kind, agent name, what happened) and this computer's name. TLS is required
(STARTTLS or SSL, certificate checked) unless the server is on this computer. The password is kept encrypted with the
same master key as the API keys and is never sent back to the browser.
"""
import ipaddress
import json
import re
import smtplib
import socket
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import alerts, tls

SECURITY = ("starttls", "ssl", "none")
PER_HOUR = 12                     # emails at most per hour (alerts already come once per agent and kind per period)
TIMEOUT_S = 20                    # each connect or read
DEADLINE_S = 60                   # the whole send: a server answering byte by byte never hits the per-read timeout
# plain addresses only: no comments, groups, quotes or control characters, which would change who gets the email
_ADDR = re.compile(r"^[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_HOST = re.compile(r"^[A-Za-z0-9.-]+$|^[0-9A-Fa-f:.]+$")


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def load(reg) -> dict:
    """Settings without the password: {"enabled", "host", "port", "security", "user", "from", "to", "has_password"}."""
    try:
        d = json.loads(reg.get_setting("alerts_email") or "{}")
        d = d if isinstance(d, dict) else {}
    except ValueError:
        d = {}
    out = {"enabled": bool(d.get("enabled")), "host": str(d.get("host") or ""), "port": int(d.get("port") or 587),
           "security": d.get("security") if d.get("security") in SECURITY else "starttls",
           "user": str(d.get("user") or ""), "from": str(d.get("from") or ""), "to": [str(x) for x in d.get("to") or []]}
    out["has_password"] = reg.get_setting("alerts_email_secret") is not None
    return out


# The initech's plain words (Nov 18: S26, S27)
PASSWORD_UNREADABLE = ("The saved email password can't be read any more (Gorilla Warden's stored keys changed, for "
                       "example after a move or restore). Enter the email password again, then click Save.")
SETTINGS_UNREADABLE = "These email settings couldn't be read. Reload the page and enter them again."


def save(reg, d: dict) -> dict:
    """Check and keep the settings. `password`: a new one, "" to keep the stored one, None to remove it."""
    if not isinstance(d, dict):
        raise ValueError(SETTINGS_UNREADABLE)
    enabled = d.get("enabled")
    host = str(d.get("host") or "").strip()
    if host.startswith("[") and host.endswith("]"):     # [::1] as typed in a URL: smtplib wants it bare
        host = host[1:-1]
    security = d.get("security")
    user, frm = str(d.get("user") or "").strip(), str(d.get("from") or "").strip()
    to = d.get("to")
    to = [x.strip() for x in (to.split(",") if isinstance(to, str) else to or []) if str(x).strip()]
    try:
        port = int(d.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not isinstance(enabled, bool):
        raise ValueError(SETTINGS_UNREADABLE)
    if enabled or host:
        if not host or len(host) > 253 or not _HOST.match(host):
            raise ValueError("Enter the mail server's name, e.g. smtp.example.com")
        if not 1 <= port <= 65535:
            raise ValueError("Enter the mail server's port (usually 587, or 465 for SSL)")
        if security not in SECURITY:
            raise ValueError("Choose how to connect: STARTTLS, SSL or none")
        if security == "none" and not _loopback(host):
            raise ValueError("Without encryption the password and alerts would cross the network in the clear: "
                             "only allowed for a mail server on this computer. Choose STARTTLS or SSL.")
        if not _ADDR.match(frm):
            raise ValueError("Enter the address the alerts come from, e.g. warden@example.com")
        if not to or len(to) > 5 or not all(_ADDR.match(x) for x in to):
            raise ValueError("Enter one to five addresses to send to, separated by commas")
        if any(c in user for c in "\r\n") or len(user) > 256:
            raise ValueError(SETTINGS_UNREADABLE)
    pw = d.get("password", "")
    if pw is not None and not isinstance(pw, str):
        raise ValueError(SETTINGS_UNREADABLE)
    old = load(reg)
    if pw == "" and old["has_password"] and user and (host.lower(), user) != (old["host"].lower(), old["user"]):
        # as for API keys (gw/registry.py): the stored password never follows a changed server or user
        raise ValueError("The mail server or user name changed: enter the password again")
    reg.set_setting("alerts_email", json.dumps({"enabled": enabled, "host": host, "port": port or 587,
                                                "security": security if security in SECURITY else "starttls",
                                                "user": user, "from": frm, "to": to}))
    if pw is None:
        reg.set_setting("alerts_email_secret", None)
    elif pw:
        reg.set_setting("alerts_email_secret", reg.vault.encrypt(pw).decode("ascii"))
    return load(reg)


def _password(reg) -> str | None:
    blob = reg.get_setting("alerts_email_secret")
    return reg.vault.decrypt(blob.encode("ascii")) if blob else None


def settings_for_send(reg) -> dict:
    """The settings and password, read on the caller's thread (the registry's connection isn't for other threads)."""
    return {**load(reg), "password": _password(reg)}


def _hello_name() -> str:
    """This machine's own name if it's a valid host name (no DNS lookup), else "localhost"."""
    import re
    import socket
    name = socket.gethostname()
    return name if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", name or "") else "localhost"


def send(c: dict, subject: str, body: str, smtp=smtplib, deadline: float = DEADLINE_S) -> None:
    """Send one email with settings `c` (settings_for_send). Raises OSError / smtplib.SMTPException / ValueError."""
    if not c["host"] or not c["to"]:
        raise ValueError("email isn't set up yet: fill in the mail server and addresses, then Save")
    msg = EmailMessage()
    msg["Subject"] = " ".join(subject.split())[:200]
    msg["From"], msg["To"] = c["from"], ", ".join(c["to"])
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain="gorilla-warden.local")
    msg.set_content(body)
    ctx = tls.client_context()
    # the name for HELLO: without one, smtplib looks up this machine's full DNS name first, which can take seconds
    # (CI's macOS runners: the alert email missed the test's wait) or hang on a machine with broken reverse DNS
    name = _hello_name()
    # made without a host so the deadline below also covers connecting and the server's greeting
    if c["security"] == "ssl":
        s = smtp.SMTP_SSL(timeout=TIMEOUT_S, context=ctx, local_hostname=name)
    else:
        s = smtp.SMTP(timeout=TIMEOUT_S, local_hostname=name)
    # smtplib takes the TLS server name (STARTTLS and SSL alike) from the host given when it's made, which is none
    # here: without this the certificate's name can't be checked and every send failed with "check_hostname
    # requires server_hostname" (initech, Oct 18, a real mail provider; broken since the deadline change, Oct 12)
    s._host = c["host"]
    late = threading.Event()

    def cut():          # the plain socket's shutdown wakes a blocked read on every OS (TLS's own would race it)
        late.set()
        sock = getattr(s, "sock", None)
        if isinstance(sock, socket.socket):
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass
    timer = threading.Timer(deadline, cut)
    timer.daemon = True
    timer.start()
    try:
        with s:         # closes the socket however it ends, a failed connect included
            s.connect(c["host"], c["port"])
            if late.is_set():       # the TLS handshake (before the socket is reachable) ran past the deadline
                raise TimeoutError
            if c["security"] == "starttls":
                s.starttls(context=ctx)
            if c["user"] and c["password"]:
                s.login(c["user"], c["password"])
            s.send_message(msg)
    except (OSError, smtplib.SMTPException):
        if late.is_set():
            raise TimeoutError(f"the mail server didn't finish within {deadline:g} s") from None
        raise
    finally:
        timer.cancel()


def _plain_error(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "the mail server refused the user name or password"
    if isinstance(e, smtplib.SMTPNotSupportedError) and "AUTH" in str(e).upper():
        return "the mail server doesn't accept a user name and password here; leave them empty, or check the port"
    if isinstance(e, smtplib.SMTPNotSupportedError):
        return "the mail server doesn't offer STARTTLS; try SSL (usually port 465)"
    if isinstance(e, ssl.SSLCertVerificationError):
        return "the mail server's certificate couldn't be verified"
    if isinstance(e, ssl.SSLError):
        return "secure connection failed (wrong port for this kind of encryption?)"
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "the mail server refused the address to send to"
    if isinstance(e, TimeoutError) and "didn't finish" in str(e):
        return "the mail server answered too slowly (no reply within a minute); check the server and port"
    if isinstance(e, (TimeoutError, ConnectionRefusedError)) or "timed out" in str(e):
        return "couldn't reach the mail server (address, port or firewall)"
    if isinstance(e, socket.gaierror):     # errno differs: -2/-3 Linux, 8 macOS, 11001/11004 Windows
        return "the mail server's name couldn't be found"
    if isinstance(e, UnicodeError):    # smtplib logs in in ASCII; str(e) would show a password character
        return ("the user name or password has a character the mail server can't take "
                "(only plain ASCII letters, digits and symbols work for the login)")
    if isinstance(e, ValueError):
        return str(e)[:200]
    return ("The mail server didn't accept the email. Check the settings above, or ask your email provider.\n"
            f"Advanced: {type(e).__name__}: {str(e)[:160]}")


class Mailer:
    """Sends alerts by email in the background, at most PER_HOUR an hour; keeps the last result for the dashboard."""

    def __init__(self, reg, machine=lambda: "", clock=time.time, smtp=smtplib):
        self.reg, self.machine, self.clock, self.smtp = reg, machine, clock, smtp
        self.sent: list[float] = []
        self.status = {"last_ok": None, "last_error": None, "last_try": None, "skipped": 0}
        self._lock = threading.Lock()

    def alert(self, a: dict) -> bool:
        """Queue an email for alert `a` if email is on and the hourly cap allows. Returns True if queued."""
        try:
            if not load(self.reg)["enabled"]:     # off: no password decrypted
                return False
        except Exception:
            return False
        try:
            c = settings_for_send(self.reg)
        except Exception:       # shown on the dashboard: else email looks on and working while every alert is dropped
            self.status.update(last_try=self.clock(), last_error=PASSWORD_UNREADABLE)
            return False
        now = self.clock()
        with self._lock:
            self.sent = [t for t in self.sent if 0 <= now - t < 3600]    # a clock set back drops the "future" ones
            if len(self.sent) >= PER_HOUR:
                self.status["skipped"] += 1
                return False
            self.sent.append(now)
        try:
            machine = self.machine()
        except Exception:
            machine = ""
        where = f" on {machine}" if machine else ""
        subject = f"Gorilla Warden{where}: {a['title']}" + (f" ({alerts.agent_words(a['agent'])})" if a.get("agent") else "")
        body = (f"{a['title']}\n\n{a.get('full') or a['text']}\n\nWhen: {formatdate(a['ts'], localtime=True)}\nComputer: "
                f"{machine or 'this computer'}\n\nDetails are on the Gorilla Warden dashboard. To change or turn "
                f"off these emails: dashboard, Settings tab, Alerts.\n")
        threading.Thread(target=self._send, args=(c, subject, body), daemon=True).start()
        return True

    def test(self) -> str | None:
        """Send a test email now (blocking; call from a thread). Returns None or a plain-English error."""
        return self._send(self._test_settings, "Gorilla Warden: test email", "This is a test from Gorilla Warden. "
                          "Alerts will arrive like this.\n")

    def prepare_test(self) -> None:
        """Read the settings for test() (on the caller's thread). ValueError in plain words."""
        try:
            self._test_settings = settings_for_send(self.reg)
        except Exception:
            raise ValueError(PASSWORD_UNREADABLE)

    def _send(self, c, subject, body):
        self.status["last_try"] = self.clock()
        try:
            send(c, subject, body, smtp=self.smtp)
        except Exception as e:      # never fatal: shown on the dashboard
            err = self.status["last_error"] = _plain_error(e)
            return err      # not read back: an alert email succeeding meanwhile would make this test say "sent"
        self.status.update(last_ok=self.clock(), last_error=None)
        return None
