# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Dashboard sign-in by bearer token and the one-time setup link (docs/design-dashboard-signin.md, test list)."""
import asyncio
import contextlib
import io
import os
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import config, setup, ui as ui_mod
from gw.events import EventHub
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

H = {"X-GW-UI": "1"}
PW = "long-enough-1"


def fresh_db(d: str) -> tuple[config.Config, Registry]:
    cfg = config.Config(db=os.path.join(d, "u.db"))
    Store(cfg.db).close()
    return cfg, Registry(cfg.db, Vault(os.path.join(d, "k")))


class SigninTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.d = tempfile.mkdtemp()
        self.cfg, self.reg = fresh_db(self.d)
        self.app = make_ui_app(self.cfg, self.reg, EventHub())
        self.ui = self.app["ui"]
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def other(self) -> TestClient:
        """A second client on the same server with nothing kept (no token, no cookies)."""
        o = TestClient(self.c.server)
        self.addAsyncCleanup(o.close)
        return o

    async def setup_with(self, token, password=PW, client=None):
        body = {"password": password}
        if token is not None:
            body["setup_token"] = token
        return await (client or self.c).post("/api/setup", json=body, headers=H)

    # ---------------------------------------------------------------- setup token
    async def test_a_newer_link_made_during_setup_ends_this_one(self):
        # review of the sign-in branch: it was "400 already set up" with no password set
        tok = uiauth.setup_token(self.cfg.db)
        real = ui_mod.hash_password

        def hash_and_remint(pw):
            uiauth.setup_token(self.cfg.db)
            return real(pw)
        with mock.patch.object(ui_mod, "hash_password", hash_and_remint):
            r = await self.setup_with(tok)
        self.assertEqual(r.status, 403)
        self.assertIn("newer", (await r.json())["error"])
        self.assertIsNone(self.reg.get_setting("admin_password"))

    async def test_setup_deletes_the_redirect_page(self):
        # it holds the link's token in clear text; once the password is set it is spent (audit pack review, Oct 17)
        page = setup.page_path(self.cfg.db)
        with open(page, "w") as f:
            f.write("old link")
        self.assertEqual((await self.setup_with("not-the-token")).status, 403)
        self.assertTrue(os.path.exists(page))               # a refused attempt leaves it
        self.assertEqual((await self.setup_with(uiauth.setup_token(self.cfg.db))).status, 200)
        self.assertFalse(os.path.exists(page))

    async def test_setup_needs_the_current_setup_token(self):
        self.assertEqual((await self.setup_with(None)).status, 403)
        self.assertEqual((await self.setup_with("")).status, 403)
        self.assertEqual((await self.setup_with("not-the-token")).status, 403)
        old = uiauth.setup_token(self.cfg.db)
        new = uiauth.setup_token(self.cfg.db)              # a newer link replaces the older one
        r = await self.setup_with(old)
        self.assertEqual(r.status, 403)
        self.assertIn("setup-link", (await r.json())["error"])
        self.assertIsNone(self.reg.get_setting("admin_password"))
        self.assertTrue((await (await self.c.get("/api/session")).json())["setup_needed"])
        r = await self.setup_with(new)
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["token"])

    async def test_setup_token_must_be_text(self):
        self.assertEqual((await self.setup_with(["x"])).status, 400)
        self.assertIsNone(self.reg.get_setting("admin_password"))

    async def test_wrong_setup_tokens_count_as_failed_logins(self):
        for i in range(5):
            self.assertEqual((await self.setup_with(f"guess-{i}")).status, 403, i)
        r = await self.setup_with("guess-5")
        self.assertEqual(r.status, 429)
        self.assertGreater(int(r.headers["Retry-After"]), 0)
        # the right token must wait too: guessing can't go on at full speed
        self.assertEqual((await self.setup_with(uiauth.setup_token(self.cfg.db))).status, 429)
        self.assertIsNone(self.reg.get_setting("admin_password"))

    async def test_setup_token_cleared_after_success(self):
        tok = uiauth.setup_token(self.cfg.db)
        self.assertIsNotNone(self.reg.get_setting(setup.KEY))
        r = await self.setup_with(tok)
        self.assertEqual(r.status, 200)
        uiauth.keep(self.c, await r.json())
        self.assertIsNone(self.reg.get_setting(setup.KEY))
        self.assertEqual((await self.setup_with(tok, "takeover-123")).status, 400)    # already set up
        s = await (await self.c.get("/api/session")).json()
        self.assertEqual(s, {"setup_needed": False, "signed_in": True})            # no setup_hint any more

    async def test_session_offers_a_setup_hint_before_setup(self):
        s = await (await self.c.get("/api/session")).json()
        self.assertEqual((s["setup_needed"], s["signed_in"]), (True, False))
        self.assertIn("setup-link", s["setup_hint"])

    # ---------------------------------------------------------------- no cookies
    async def test_no_set_cookie_anywhere(self):
        r = await uiauth.sign_up(self.c, self.cfg.db)
        self.assertEqual(r.status, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        r = await self.c.post("/api/password", json={"current": PW, "new": "brand-new-pw"}, headers=H)
        self.assertEqual(r.status, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        uiauth.keep(self.c, await r.json())
        r = await self.c.post("/api/logout", json={}, headers=H)
        self.assertEqual(r.status, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        r = await self.c.post("/api/login", json={"password": "brand-new-pw"}, headers=H)
        self.assertEqual(r.status, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertEqual(len(self.c.session.cookie_jar), 0)

    async def test_leftover_cookie_gives_no_access_and_is_deleted(self):
        r = await uiauth.sign_up(self.c, self.cfg.db)
        tok = (await r.json())["token"]
        o = await self.other()
        r = await o.get("/api/state", headers={"Cookie": f"gw_session={tok}"})       # even a live token
        self.assertEqual(r.status, 401)
        self.assertIn("gw_session=", r.headers["Set-Cookie"])
        self.assertIn("max-age=0", r.headers["Set-Cookie"].lower())
        r = await o.get("/api/session", headers={"Cookie": "gw_session=old-cookie-session"})
        self.assertFalse((await r.json())["signed_in"])
        self.assertIn("gw_session=", r.headers["Set-Cookie"])
        r = await o.get("/api/session", headers={"Cookie": "other=1"})
        self.assertNotIn("Set-Cookie", r.headers)                 # only our own old cookie is deleted

    # ---------------------------------------------------------------- the bearer header
    async def test_bearer_accepted_other_schemes_refused(self):
        tok = (await (await uiauth.sign_up(self.c, self.cfg.db)).json())["token"]
        o = await self.other()
        for auth, want in ((f"Bearer {tok}", 200), (f"bearer {tok}", 200), (tok, 401), (f"Basic {tok}", 401),
                           (f"Token {tok}", 401), ("Bearer ", 401), ("Bearer wrong-token", 401), ("", 401)):
            r = await o.get("/api/state", headers={"Authorization": auth} if auth else {})
            self.assertEqual(r.status, want, auth.replace(tok, "<tok>"))
        r = await o.get("/api/session", headers={"Authorization": f"Bearer {tok}"})
        self.assertTrue((await r.json())["signed_in"])

    async def test_logout_ends_the_token(self):
        tok = (await (await uiauth.sign_up(self.c, self.cfg.db)).json())["token"]
        self.assertEqual((await self.c.get("/api/state")).status, 200)
        self.assertEqual((await self.c.post("/api/logout", json={}, headers=H)).status, 200)
        o = await self.other()
        self.assertEqual((await o.get("/api/state", headers={"Authorization": f"Bearer {tok}"})).status, 401)
        self.assertEqual((await self.c.get("/api/state")).status, 401)

    # ---------------------------------------------------------------- export ticket
    async def test_export_ticket(self):
        o = await self.other()
        self.assertEqual((await o.post("/api/export-ticket", json={"days": 7}, headers=H)).status, 401)
        await uiauth.sign_up(self.c, self.cfg.db)
        self.assertEqual((await self.c.post("/api/export-ticket", json={"days": 7})).status, 403)   # CSRF header

        async def ticket(days=None):
            r = await self.c.post("/api/export-ticket", json={} if days is None else {"days": days}, headers=H)
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")
            return (await r.json())["ticket"]
        t = await ticket(7)
        self.assertEqual((await o.get("/api/export.csv?days=7")).status, 401)            # no ticket, no header
        self.assertEqual((await o.get("/api/export.csv?days=7&ticket=made-up")).status, 401)
        r = await o.get(f"/api/export.csv?days=7&ticket={t}")
        self.assertEqual(r.status, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertEqual((await o.get(f"/api/export.csv?days=7&ticket={t}")).status, 401)  # single use
        t = await ticket(7)
        self.assertEqual((await o.get(f"/api/export.csv?days=30&ticket={t}")).status, 401)  # only for its days
        t = await ticket()
        self.assertEqual((await o.get(f"/api/export.csv?ticket={t}")).status, 200)          # default 30 days
        self.assertEqual((await self.c.post("/api/export-ticket", json=[7], headers=H)).status, 400)
        t = (await (await self.c.post("/api/export-ticket", json={"days": 0}, headers=H)).json())["ticket"]
        self.assertEqual((await o.get(f"/api/export.csv?ticket={t}")).status, 401)          # 0 isn't "no days"
        one = {"agent": "initech/coder", "from": "2026-10-01", "to": "2026-10-02"}
        r = await self.c.post("/api/export-ticket", json=one, headers=H)
        t = (await r.json())["ticket"]
        self.assertEqual((await o.get(f"/api/export.csv?agent=initech/ops&from=2026-10-01&to=2026-10-02&ticket={t}")).status,
                         401)                                                               # only for its agent
        t = (await (await self.c.post("/api/export-ticket", json=one, headers=H)).json())["ticket"]
        self.assertEqual((await o.get(f"/api/export.csv?agent=initech/coder&from=2026-10-01&to=2026-10-02&ticket={t}")).status,
                         200)
        with mock.patch.object(ui_mod, "TICKET_TTL", -1.0):                                # expired
            t = await ticket(7)
        self.assertEqual((await o.get(f"/api/export.csv?days=7&ticket={t}")).status, 401)
        t = await ticket(7)
        real = time.time
        with mock.patch.object(ui_mod.time, "time", lambda: real() + ui_mod.TICKET_TTL + 1):
            self.assertEqual((await o.get(f"/api/export.csv?days=7&ticket={t}")).status, 401)
        t = await ticket(7)
        self.assertEqual((await o.get(f"/api/state?ticket={t}")).status, 401)              # only for the export
        self.assertEqual((await o.post(f"/api/export.csv?days=7&ticket={t}", headers=H)).status, 401)

    # ---------------------------------------------------------------- live stream
    async def test_stream_stops_after_logout(self):
        self.ui.STREAM_CHECK_S = 0.2
        await uiauth.sign_up(self.c, self.cfg.db)
        r = await self.c.get("/api/flow/stream")
        self.assertEqual(r.status, 200)
        await r.content.readline()
        await self.c.post("/api/logout", json={}, headers=H)
        await asyncio.wait_for(r.read(), 3)                    # the server ends the stream

    async def test_stream_needs_the_header(self):
        await uiauth.sign_up(self.c, self.cfg.db)
        o = await self.other()
        self.assertEqual((await o.get("/api/flow/stream")).status, 401)


class SessionsClearedOnceTest(unittest.IsolatedAsyncioTestCase):
    async def test_cookie_sessions_cleared_at_first_start_only(self):
        d = tempfile.mkdtemp()
        cfg, reg = fresh_db(d)
        reg.db.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
        reg.db.execute("INSERT INTO ui_sessions VALUES('cookie-era', ?)", (time.time() + 3600,))
        self.assertIsNone(reg.get_setting("sessions"))
        make_ui_app(cfg, reg)
        self.assertEqual(reg.db.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 0)
        self.assertEqual(reg.get_setting("sessions"), "bearer")
        reg.db.execute("INSERT INTO ui_sessions VALUES('bearer-era', ?)", (time.time() + 3600,))
        make_ui_app(cfg, reg)                                     # a later start keeps everyone signed in
        self.assertEqual(reg.db.execute("SELECT token_hash FROM ui_sessions").fetchall(), [("bearer-era",)])


class SetupLinkCliTest(unittest.IsolatedAsyncioTestCase):
    def data_dir(self) -> str:
        d = tempfile.mkdtemp()
        q = lambda p: p.replace("\\", "/")
        with open(os.path.join(d, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(f'[server]\ndb = "{q(os.path.join(d, "gorilla-warden.db"))}"\n'
                    f'key_path = "{q(os.path.join(d, "master.key"))}"\n')
        return d

    @staticmethod
    def run_cli(argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = setup.main(argv)
        return code, out.getvalue().strip(), err.getvalue()

    async def test_setup_link(self):
        d = self.data_dir()
        code, first, _ = self.run_cli(["--data-dir", d])
        self.assertEqual(code, 0)
        self.assertRegex(first, r"^http://127\.0\.0\.1:8780/#setup=[A-Za-z0-9_-]{20,}$")
        code, second, _ = self.run_cli(["--data-dir", d])
        self.assertEqual(code, 0)
        self.assertNotEqual(first, second)
        self.assertEqual(self.run_cli(["--config", os.path.join(d, "gorilla-warden.toml")])[0], 0)   # a third
        code, link, _ = self.run_cli(["--data-dir", d])
        cfg = config.load(os.path.join(d, "gorilla-warden.toml"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        try:
            for old in (first, second):                       # each new link ends the ones before
                r = await c.post("/api/setup", json={"password": PW, "setup_token": old.split("#setup=")[1]},
                                 headers=H)
                self.assertEqual(r.status, 403)
            r = await c.post("/api/setup", json={"password": PW, "setup_token": link.split("#setup=")[1]},
                             headers=H)
            self.assertEqual(r.status, 200)
        finally:
            await c.close()
        code, out, err = self.run_cli(["--data-dir", d])
        self.assertEqual((code, out), (1, ""))                  # the password is set: no link
        self.assertIn("Reset password" if os.name == "nt" else "reset-password", err)    # plain words, Nov 18

    def test_browser_that_cant_open_is_not_a_traceback(self):
        d = self.data_dir()
        with mock.patch.object(setup, "open_link", side_effect=PermissionError(13, "Permission denied")):
            code, out, err = self.run_cli(["--data-dir", d, "--open"])
        self.assertEqual(code, 1)
        self.assertRegex(out, r"#setup=")                       # the link is still there to paste
        self.assertIn("Couldn't open the browser (Permission denied)", err)
        self.assertNotIn("Traceback", err)

    def test_no_settings_file(self):
        code, out, err = self.run_cli(["--data-dir", os.path.join(tempfile.mkdtemp(), "typo")])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no Gorilla Warden settings", err)

    def test_ui_host_in_the_link(self):
        cfg = config.Config(db="x.db")
        self.assertEqual(setup.ui_host(cfg), "127.0.0.1")
        cfg.ui_host, cfg.ui_allowed_hosts = "0.0.0.0", ["warden.lan", "other.lan"]
        self.assertEqual(setup.ui_host(cfg), "warden.lan")     # all addresses: the name it's reached by
        self.assertEqual(setup.link(cfg, "T"), f"http://warden.lan:{cfg.ui_port}/#setup=T")
        cfg.ui_host = "::"
        self.assertEqual(setup.ui_host(cfg), "warden.lan")
        cfg.ui_allowed_hosts = []
        with mock.patch.object(setup.socket, "gethostname", return_value="DeskTop"):
            self.assertEqual(setup.ui_host(cfg), "desktop")
        cfg.ui_host = "::1"
        self.assertEqual(setup.ui_host(cfg), "[::1]")
        cfg.ui_host = "192.168.1.20"
        self.assertEqual(setup.ui_host(cfg), "192.168.1.20")


if __name__ == "__main__":
    unittest.main()


class OpenLinkTest(unittest.TestCase):
    """The link's token must not sit on a command line (any local user can read /proc/<pid>/cmdline): the browser
    gets a private redirect page instead, except with a sandboxed browser that can't read the data folder."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(self.d, "u.db"))
        self.url = "http://127.0.0.1:8780/#setup=secret-tok"

    @unittest.skipIf(os.name == "nt", "Windows opens the link itself")
    def test_browser_gets_a_private_redirect_page(self):
        with mock.patch("webbrowser.open") as w, mock.patch.object(setup, "sandboxed_browser", return_value=False):
            setup.open_link(self.cfg, self.url)
        arg = w.call_args[0][0]
        self.assertTrue(arg.startswith("file://"))
        self.assertNotIn("secret-tok", arg)
        page = os.path.join(self.d, "open-setup.html")
        self.assertEqual(os.stat(page).st_mode & 0o777, 0o600)
        self.assertIn('url=http://127.0.0.1:8780/#setup=secret-tok"', open(page).read())

    @unittest.skipIf(os.name == "nt", "no symlinks needed on Windows")
    def test_a_planted_link_is_replaced_not_written_through(self):
        target = os.path.join(self.d, "elsewhere")
        open(target, "w").close()
        os.symlink(target, os.path.join(self.d, "open-setup.html"))
        with mock.patch("webbrowser.open"), mock.patch.object(setup, "sandboxed_browser", return_value=False):
            setup.open_link(self.cfg, self.url)
        self.assertEqual(open(target).read(), "")
        self.assertFalse(os.path.islink(os.path.join(self.d, "open-setup.html")))

    @unittest.skipIf(os.name == "nt", "Windows opens the link itself")
    def test_sandboxed_browser_gets_a_private_page_in_downloads_never_the_link(self):
        # audit 2, F-001: a snap/flatpak default browser used to get the link itself, token and all, on its command line
        dl = tempfile.mkdtemp()
        with mock.patch("webbrowser.open") as w, mock.patch.object(setup, "sandboxed_browser", return_value=True), \
                mock.patch.object(setup, "downloads_dir", return_value=dl):
            setup.open_link(self.cfg, self.url)
        arg = w.call_args[0][0]
        self.assertTrue(arg.startswith("file://"), arg)
        self.assertNotIn("secret-tok", arg)
        (folder,) = os.listdir(dl)
        self.assertTrue(folder.startswith("gorilla-warden-setup-"))
        d = os.path.join(dl, folder)
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        page = os.path.join(d, "setup.html")
        self.assertEqual(os.stat(page).st_mode & 0o777, 0o600)
        self.assertIn("secret-tok", open(page).read())
        setup.remove_page(self.cfg.db)          # setup succeeded: the copy in Downloads goes too
        self.assertEqual(os.listdir(dl), [])
        self.assertFalse(os.path.exists(os.path.join(self.d, setup.WHERE)))

    @unittest.skipIf(os.name == "nt", "Windows opens the link itself")
    def test_the_link_is_never_on_a_command_line(self):
        dl = tempfile.mkdtemp()
        for sandboxed in (False, True):
            with mock.patch("webbrowser.open") as w, mock.patch.object(setup, "sandboxed_browser", return_value=sandboxed), \
                    mock.patch.object(setup, "downloads_dir", return_value=dl):
                setup.open_link(self.cfg, self.url)
            self.assertNotIn("secret-tok", str(w.call_args_list), sandboxed)

    @unittest.skipIf(os.name == "nt", "Windows opens the link itself")
    def test_no_page_means_the_plain_address_not_the_link(self):
        with mock.patch("webbrowser.open") as w, mock.patch.object(setup, "sandboxed_browser", return_value=True), \
                mock.patch.object(setup, "downloads_dir", return_value=os.path.join(self.d, "missing")):
            with self.assertRaises(OSError):
                setup.open_link(self.cfg, self.url)
        w.assert_not_called()

    @unittest.skipIf(os.name == "nt", "no symlinks needed on Windows")
    def test_remove_page_never_follows_a_planted_note(self):
        victim = tempfile.mkdtemp(prefix="gorilla-warden-setup-")
        open(os.path.join(victim, "setup.html"), "w").close()
        link = os.path.join(self.d, "gorilla-warden-setup-x")
        os.symlink(victim, link)
        with open(os.path.join(self.d, setup.WHERE), "w") as f:
            f.write(link)
        setup.remove_page(self.cfg.db)
        self.assertTrue(os.path.exists(os.path.join(victim, "setup.html")))

    @unittest.skipUnless(os.name != "nt", "Linux check")
    def test_snap_and_flatpak_count_only_when_really_installed(self):
        snap, flat = tempfile.mkdtemp(), tempfile.mkdtemp()
        for n in ("firefox_firefox.desktop", ):
            open(os.path.join(snap, n), "w").close()
        open(os.path.join(flat, "org.mozilla.firefox.desktop"), "w").close()
        for out, want in (("firefox_firefox.desktop\n", True), ("org.mozilla.firefox.desktop\n", True),
                          ("firefox.desktop\n", False), ("google-chrome.desktop\n", False),
                          ("brave_browser.desktop\n", False),            # looks like a snap, isn't one
                          ("com.example.web.browser.desktop\n", False),  # looks like a flatpak, isn't one
                          ("../firefox_firefox.desktop\n", False), ("\n", False)):
            with mock.patch.object(setup.sys, "platform", "linux"), \
                    mock.patch.object(setup, "SNAP_APPS", snap), mock.patch.object(setup, "FLATPAK_APPS", (flat,)), \
                    mock.patch.object(setup.subprocess, "run", return_value=mock.Mock(stdout=out)):
                self.assertEqual(setup.sandboxed_browser(), want, out)
