# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
import json
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth
from tests.waits import async_until

H = {"X-GW-UI": "1"}


class UITest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # test_keys_never_returned checks where the key is kept: a GW_MASTER_KEY set on the machine (the Windows
        # test PC sets one, since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
        env = mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()  # create the requests table
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None, headers=H):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers)

    async def test_setup_login_and_csrf(self):
        st, s = await self.j("GET", "/api/session")
        self.assertEqual(s, {"setup_needed": True, "signed_in": False, "setup_hint": s.get("setup_hint"),
                             "setup_by_dialog": False})
        self.assertIn("setup-link", s["setup_hint"])
        self.assertEqual((await self.j("GET", "/api/state"))[0], 401)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "short"}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "takeover-123"}))[0], 400)
        self.assertEqual((await self.j("GET", "/api/state"))[0], 200)                     # session token works
        self.assertEqual((await self.j("GET", "/api/session"))[1], {"setup_needed": False, "signed_in": True})
        self.assertEqual((await self.j("POST", "/api/mode", {"mode": "off"}, headers={}))[0], 403)  # no CSRF header
        await self.j("POST", "/api/logout", {})
        self.assertEqual((await self.j("GET", "/api/state"))[0], 401)
        self.assertEqual((await self.j("POST", "/api/login", {"password": "wrong-password"}))[0], 401)
        self.assertEqual((await self.j("POST", "/api/login", {"password": "long-enough-1"}))[0], 200)

    async def test_this_machine_shown_and_renamed(self):
        self.assertEqual((await self.j("POST", "/api/warden", {"machine": "desk"}))[0], 401)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        w = (await self.j("GET", "/api/state"))[1]["warden"]
        self.assertRegex(w["warden_id"], r"^[0-9a-f]{32}$")
        self.assertFalse(w["machine_renamed"])
        self.assertEqual((await self.j("POST", "/api/warden", {"machine": "desk"}, headers={}))[0], 403)  # CSRF
        st, w2 = await self.j("POST", "/api/warden", {"machine": " Initech's desk "})
        self.assertEqual((st, w2["machine"], w2["warden_id"]), (200, "Initech's desk", w["warden_id"]))
        st, err = await self.j("POST", "/api/warden", {"machine": "x" * 65})
        self.assertEqual(st, 400)
        self.assertEqual((await self.j("GET", "/api/state"))[1]["warden"]["machine"], "Initech's desk")
        self.assertEqual((await self.j("POST", "/api/warden", {"machine": ""}))[1]["machine"], w["machine"])

    async def test_usage_export_csv(self):
        import calendar
        import csv
        import io
        import time
        from gw.store import Store
        self.assertEqual((await self.c.get("/api/export.csv")).status, 401)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st = Store(self.cfg.db)
        now = time.time()
        for ts, agent in ((now - 40 * 86400, "old"), (now - 60, "=HYPERLINK(1)"), (now - 30, "coder")):
            st.log({"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": "-", "model": "m", "status": 200,
                    "input": 10, "cache_read": 0, "cache_write": 0, "output": 2, "cost_usd": 0.01, "rules": "",
                    "error": "provider said: SECRET PROMPT TEXT", "billing": "api"})
        st.flush(); st.close()
        r = await self.c.get("/api/export.csv?days=30")
        self.assertEqual(r.status, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        body = (await r.read()).decode()
        self.assertNotIn("SECRET", body)
        rows = list(csv.DictReader(io.StringIO(body)))
        self.assertEqual([x["agent"] for x in rows], ["'=HYPERLINK(1)", "coder"])   # no formula; 40-day row left out
        self.assertEqual((rows[1]["input"], rows[1]["job"], rows[1]["cost_usd"]), ("10", "-", "0.01"))
        self.assertRegex(rows[1]["warden_id"], r"^[0-9a-f]{32}$")
        self.assertRegex(rows[1]["time_utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(list(rows[1])[:3], ["time_utc", "time_local", "machine"])
        self.assertEqual(rows[1]["time_local"],     # the same moment on this computer's clock
                         time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(
                             calendar.timegm(time.strptime(rows[1]["time_utc"], "%Y-%m-%dT%H:%M:%SZ")))))
        for bad in ("0", "nan", "x", "4000"):
            self.assertEqual((await self.c.get(f"/api/export.csv?days={bad}")).status, 400)
        r = await self.c.get("/api/export.csv?days=0.0001")   # nothing in range: just the header line
        self.assertEqual((await r.read()).decode().count("\r\n"), 1)

    async def test_usage_export_csv_one_agent_and_dates(self):
        import calendar
        import csv
        import io
        import time
        from gw.store import Store
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st = Store(self.cfg.db)
        day = lambda d: calendar.timegm(time.strptime(d, "%Y-%m-%d"))
        for ts, tenant, agent in ((day("2026-10-01") - 1, "initech", "coder"), (day("2026-10-01"), "initech", "coder"),
                                  (day("2026-10-02") + 3600, "initech", "ops"), (day("2026-10-03") - 1, "initech", "coder"),
                                  (day("2026-10-03"), "initech", "coder"), (day("2026-10-02"), "casey", "coder")):
            st.log({"ts": ts, "tenant": tenant, "team": "t", "agent": agent, "job": "-", "model": "m", "status": 200,
                    "input": 1, "cache_read": 0, "cache_write": 0, "output": 1, "cost_usd": 0.0, "rules": "",
                    "billing": "api"})
        st.flush(); st.close()

        async def got(q):
            r = await self.c.get("/api/export.csv?" + q)
            self.assertEqual(r.status, 200, q)
            return [(x["tenant"], x["agent"], x["time_utc"]) for x in csv.DictReader(io.StringIO((await r.read()).decode()))]
        # both days included, midnight to midnight UTC
        self.assertEqual(await got("from=2026-10-01&to=2026-10-02"), [
            ("initech", "coder", "2026-10-01T00:00:00Z"), ("casey", "coder", "2026-10-02T00:00:00Z"),
            ("initech", "ops", "2026-10-02T01:00:00Z"), ("initech", "coder", "2026-10-02T23:59:59Z")])
        self.assertEqual(await got("from=2026-10-01&to=2026-10-02&agent=initech/coder"), [
            ("initech", "coder", "2026-10-01T00:00:00Z"), ("initech", "coder", "2026-10-02T23:59:59Z")])
        self.assertEqual(len(await got("to=2026-10-01&agent=initech/coder")), 2)     # no start: from the beginning
        self.assertEqual(len(await got("from=2026-10-03")), 1)                    # no end: to now
        self.assertEqual(await got("agent=casey/coder&days=3650"), [("casey", "coder", "2026-10-02T00:00:00Z")])
        self.assertEqual(await got("agent=initech/nobody&days=3650"), [])
        for bad in ("from=2026-13-01", "to=yesterday", "from=2026-10-03&to=2026-10-01", "agent=coder", "agent=/x",
                    "agent=initech/"):
            self.assertEqual((await self.c.get("/api/export.csv?" + bad)).status, 400, bad)
        # the dashboard sends its own computer's midnights as since/until (the initech's Nov 10 flight note 13): a day that
        # starts at 01:00 UTC (a UTC-1 zone) takes the 01:00 line and leaves the 00:00 ones out
        self.assertEqual(await got(f"since={day('2026-10-02') + 3600}&until={day('2026-10-03') + 3600}"), [
            ("initech", "ops", "2026-10-02T01:00:00Z"), ("initech", "coder", "2026-10-02T23:59:59Z"), ("initech", "coder", "2026-10-03T00:00:00Z")])
        self.assertEqual(len(await got(f"until={day('2026-10-01')}&agent=initech/coder")), 1)
        for bad in ("since=soon", "until=nan", "since=inf", f"since={day('2026-10-03')}&until={day('2026-10-01')}"):
            self.assertEqual((await self.c.get("/api/export.csv?" + bad)).status, 400, bad)

    async def test_no_session_cookie_even_behind_tls_proxy(self):
        """Sessions were cookies (Secure behind a TLS proxy); a cookie reaches every port on 127.0.0.1, so now there
        is none, plain HTTP or HTTPS. A leftover gw_session from an earlier version gives no access, and its deletion
        matches how it was set (Secure over HTTPS) so the browser really drops it."""
        r = await uiauth.sign_up(self.c, self.cfg.db)
        self.assertEqual(r.status, 200)
        self.assertNotIn("Set-Cookie", r.headers)
        for proto in ("https", "HTTPS, http"):
            r = await self.c.post("/api/login", json={"password": "long-enough-1"},
                                  headers={**H, "X-Forwarded-Proto": proto})
            self.assertEqual(r.status, 200)
            self.assertNotIn("Set-Cookie", r.headers)
            self.assertTrue((await r.json())["token"])
        tok = (await r.json())["token"]
        for proto, secure in (("https", True), ("http", False)):
            r = await self.c.get("/api/state", headers={"X-Forwarded-Proto": proto, "Authorization": "",
                                                        "Cookie": f"gw_session={tok}"})
            self.assertEqual(r.status, 401)                   # even a live token is no use as a cookie
            self.assertIn("gw_session=", r.headers["Set-Cookie"])
            self.assertEqual("secure" in r.headers["Set-Cookie"].lower(), secure)
        r = await self.c.post("/api/logout", json={}, headers={**H, "X-Forwarded-Proto": "https",
                                                               "Cookie": f"gw_session={tok}"})
        self.assertEqual(r.status, 200)
        self.assertIn("secure", r.headers["Set-Cookie"].lower())   # the deleting cookie matches the one set

    async def test_dns_rebinding_refused(self):
        # a hostile page re-pointed at 127.0.0.1 sends its own name as Host: it can't set up or sign in
        evil = {**H, "Host": "attacker.example:8780"}
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}, headers=evil))[0], 421)
        self.assertEqual((await self.j("GET", "/api/session", headers={"Host": "attacker.example"}))[0], 421)
        st, s = await self.j("GET", "/api/session")
        self.assertTrue(s["setup_needed"])                                   # still not set up
        for ok in ("localhost:8780", "127.0.0.1:8780", "[::1]:8780", "192.168.1.20:8780"):
            self.assertEqual((await self.j("GET", "/api/session", headers={"Host": ok}))[0], 200, ok)
        self.cfg.ui_allowed_hosts = ["warden.lan"]
        self.assertEqual((await self.j("GET", "/api/session", headers={"Host": "warden.lan:8780"}))[0], 200)
        # a cross-site Origin on a change is refused even with the right Host
        bad = {**H, "Host": "localhost:8780", "Origin": "http://attacker.example"}
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}, headers=bad))[0], 403)
        good = {**H, "Host": "localhost:8780", "Origin": "http://localhost:8780"}
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}, headers=good))[0], 200)

    async def test_favicon_without_signing_in(self):
        r = await self.c.get("/favicon.ico")
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.read())[:4], b"\0\0\1\0")      # ICO header

    async def test_held_setup_cant_replace_password(self):
        """A setup request whose body arrives after the admin's setup once replaced the admin's password."""
        import asyncio
        release = asyncio.Event()
        code = uiauth.setup_token(self.cfg.db)     # even a held request with the valid setup link can't

        async def slow_body():
            yield b'{"password": '        # the client sends its headers with the first chunk
            await release.wait()
            yield ('"attacker-pass-1", "setup_token": "%s"}' % code).encode()
        held = asyncio.ensure_future(self.c.post("/api/setup", data=slow_body(),
                                                 headers={**H, "Content-Type": "application/json"}))
        await asyncio.sleep(0.2)
        r = await self.c.post("/api/setup", json={"password": "admin-pass-1", "setup_token": code}, headers=H)
        self.assertEqual(r.status, 200)
        release.set()
        self.assertEqual((await held).status, 400)
        r = await self.c.post("/api/login", json={"password": "admin-pass-1"}, headers=H)
        self.assertEqual(r.status, 200)

    async def test_malformed_requests_are_400(self):
        """Before: a 500 with a traceback in the log."""
        h = {"X-GW-UI": "1"}
        await uiauth.sign_up(self.c, self.cfg.db, "password123", h)
        for method, path, data in (("PATCH", "/api/agents/abc", "{}"), ("POST", "/api/agents", "not json"),
                                   ("POST", "/api/agents", "[1]"), ("POST", "/api/login", "[1]")):
            with self.subTest(path=path, data=data):
                r = await self.c.request(method, path, data=data, headers={**h, "Content-Type": "application/json"})
                self.assertEqual(r.status, 400)

    async def test_odd_cookie_or_origin_is_refused_not_a_500(self):
        """A session cookie that isn't UTF-8, or an Origin that doesn't parse, was a 500 with a traceback in the
        log (before sign-in, from any local program): now not signed in, and cross-site."""
        import asyncio
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

        async def raw(head: bytes, body: bytes = b"") -> bytes:
            r, w = await asyncio.open_connection(self.c.server.host, self.c.server.port)
            w.write(head + b"Host: 127.0.0.1\r\nConnection: close\r\n\r\n" + body)
            data = await r.read()
            w.close()
            return data.split(b"\r\n")[0]

        for cookie in (b"\xff\xfe", b"\xed\xa0\x80"):
            self.assertIn(b" 401 ", await raw(b"GET /api/state HTTP/1.1\r\nCookie: gw_session=" + cookie + b"\r\n"))
            self.assertIn(b" 401 ", await raw(b"GET /api/state HTTP/1.1\r\nAuthorization: Bearer " + cookie + b"\r\n"))
        for origin in (b"http://\xff", b"http://[::1", b"http://a:99999"):
            self.assertIn(b" 403 ", await raw(b"POST /api/login HTTP/1.1\r\nX-GW-UI: 1\r\nContent-Length: 2\r\n"
                                              b"Origin: " + origin + b"\r\n", b"{}"))

    async def test_no_inline_script_allowed(self):
        """Agent-controlled text (a model name in a "blocked" reason) once reached innerHTML unescaped; with the
        page's script in a file, the CSP can forbid inline script, so markup that slips past esc() can't run."""
        r = await self.c.get("/")
        csp = r.headers["Content-Security-Policy"]
        script_src = next(p for p in csp.split(";") if p.strip().startswith("script-src"))
        self.assertNotIn("unsafe-inline", script_src)
        self.assertNotIn("<script>", await r.text())
        r = await self.c.get("/app.js")      # before signing in, like the page itself
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.headers["Content-Type"])
        self.assertIn("const esc = ", await r.text())

    async def test_proxy_address_shown_to_agents(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        self.assertEqual((await self.j("GET", "/api/state"))[1]["proxy_url"], "http://127.0.0.1:8790")
        self.cfg.public_url = "http://127.0.0.1:18790/"   # e.g. a container published on another host port
        self.assertEqual((await self.j("GET", "/api/state"))[1]["proxy_url"], "http://127.0.0.1:18790")

    async def test_agent_last_request_in_state(self):
        """The agent row turns "Connected" once the agent has sent a request (initech, Oct 19): state carries last_ts."""
        import time
        from gw.store import Store
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        for name in ("bot", "quiet", "old"):
            self.assertEqual((await self.j("POST", "/api/agents", {"tenant": "initech", "team": "t", "name": name}))[0], 200)
        agents = lambda st: {a["name"]: a["last_ts"] for a in st["agents"]}
        self.assertEqual(agents((await self.j("GET", "/api/state"))[1]), {"bot": None, "quiet": None, "old": None})
        st = Store(self.cfg.db)
        now = time.time()
        for ts, agent in ((now - 5, "bot"), (now - 40 * 86400, "old")):     # older than 30 days: not connected now
            st.log({"ts": ts, "tenant": "initech", "team": "t", "agent": agent, "job": "-", "model": "m", "status": 200,
                    "input": 1, "cache_read": 0, "cache_write": 0, "output": 1, "cost_usd": 0.0, "rules": "",
                    "billing": "api"})
        st.flush(); st.close()
        got = agents((await self.j("GET", "/api/state"))[1])
        self.assertAlmostEqual(got.pop("bot"), now - 5, delta=1)
        self.assertEqual(got, {"quiet": None, "old": None})

    async def test_keys_never_returned(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, r = await self.j("POST", "/api/connections", {"kind": "api", "name": "c", "provider": "anthropic",
                                                          "api_key": "sk-ant-SECRET-VALUE-1234"})
        self.assertEqual(st, 200, r)
        st, a = await self.j("POST", "/api/agents", {"tenant": "initech", "team": "t", "name": "bot",
                                                     "connection_id": r["id"], "settings": {"max_tokens_per_hour": 5}})
        self.assertTrue(a["token"].startswith("gw-"))
        st, state = await self.j("GET", "/api/state")
        text = json.dumps(state, ensure_ascii=False)
        self.assertNotIn("SECRET-VALUE", text)
        self.assertNotIn(a["token"], text)
        self.assertIn("…1234", text)
        self.assertEqual(state["key_store"]["kind"], "file")
        self.assertIn("a file only this account can read", state["key_store"]["label"])
        st, live = await self.j("GET", "/api/live")
        self.assertEqual(len(live["minutes"]), 60)
        # the total for all agents comes first: filled in at setup (initech, Nov 16: always covered by a limit)
        self.assertEqual([m["agent"] for m in live["meters"]][:2], ["All agents (total)", "initech/bot"])

    async def test_bad_input_is_a_clear_error(self):
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        st, r = await self.j("POST", "/api/agents", {"tenant": "initech", "name": "has space"})
        self.assertEqual(st, 400)
        self.assertIn("may only contain", r["error"])
        for body in ({"tenant": [], "name": "zz"}, {"tenant": "initech", "team": {}, "name": "zz"}):   # were 500s
            self.assertEqual((await self.j("POST", "/api/agents", body))[0], 400)
        r = await self.c.post("/api/login", data=b"[" * 200000, headers={**H, "Content-Type": "application/json"})
        self.assertEqual(r.status, 400)                      # JSON nested too deep was a 500, before sign-in too


if __name__ == "__main__":
    unittest.main()


class LoginThrottleTest(unittest.IsolatedAsyncioTestCase):
    asyncTearDown, j = UITest.asyncTearDown, UITest.j

    async def asyncSetUp(self):
        await UITest.asyncSetUp(self)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        await self.j("POST", "/api/logout", {})

    async def test_parallel_guesses_dont_queue(self):
        """30 parallel wrong passwords kept the right one waiting 31 s (the failure delay was served under one
        global lock). Now nothing queues: past a few failures an address gets 429 at once."""
        import asyncio
        import time
        t = time.monotonic()
        rs = await asyncio.gather(*(self.j("POST", "/api/login", {"password": f"guess-{i}"}) for i in range(12)))
        # queued, 12 guesses take 12 s or more (1 s each); parallel, about 1 s plus the hashing, which took 4.2 s on
        # CI's Windows runner (Oct 12)
        self.assertLess(time.monotonic() - t, 8)
        codes = [r[0] for r in rs]
        self.assertLessEqual(codes.count(401), 5)
        self.assertEqual(codes.count(401) + codes.count(429), 12)
        for i in range(6):                                   # keep guessing one at a time: refused soon
            if (await self.j("POST", "/api/login", {"password": f"more-{i}"}))[0] == 429:
                break
        r = await self.c.post("/api/login", json={"password": "long-enough-1"}, headers=H)
        self.assertEqual(r.status, 429)                      # this address must wait now
        self.assertGreater(int(r.headers["Retry-After"]), 0)

    async def test_waves_of_parallel_guesses_get_five_checks(self):
        """Guesses already waiting for the check had passed the count, so waves of 4 at a time got about 8
        checked a minute instead of 5. A right password doesn't count as a failure."""
        import asyncio
        self.assertEqual((await self.j("POST", "/api/login", {"password": "long-enough-1"}))[0], 200)
        await self.j("POST", "/api/logout", {})
        codes = []
        for w in range(4):
            rs = await asyncio.gather(*(self.j("POST", "/api/login", {"password": f"g{w}-{i}"}) for i in range(4)))
            codes += [r[0] for r in rs]
        self.assertEqual(codes.count(401), 5)


    async def test_malformed_password_is_not_counted_as_a_guess(self):
        for _ in range(5):
            self.assertEqual((await self.j("POST", "/api/login", {"password": 1}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/login", {"password": "long-enough-1"}))[0], 200)

    def test_network_guessing_cant_lock_out_this_computer(self):
        import time
        ui = self.c.server.app.middlewares[0].__self__
        now = time.monotonic()
        ui._login_fails = {f"10.0.0.{i}": [now] * 2 for i in range(20)}    # 40 failures from the network
        self.assertGreater(ui._login_wait("10.0.0.200", now), 0)            # total cap for other computers
        self.assertEqual(ui._login_wait("loopback", now), 0)               # every 127.x / ::1 address


class StreamAfterLogoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_stream_stops_after_logout(self):
        """The live-event stream was checked only when it opened: it kept sending after logout or expiry."""
        import asyncio
        from unittest import mock
        from gw.events import EventHub
        from gw.ui import UI
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(cfg.db).close()
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        with mock.patch.object(UI, "STREAM_CHECK_S", 0.2):
            c = TestClient(TestServer(make_ui_app(cfg, reg, EventHub())))
            await c.start_server()
            try:
                await uiauth.sign_up(c, cfg.db)
                r = await c.get("/api/flow/stream")
                self.assertEqual(r.status, 200)
                await r.content.readline()
                await c.post("/api/logout", json={}, headers=H)
                await asyncio.wait_for(r.read(), 3)           # the server ends the stream
            finally:
                await c.close()


class RelaySecretTest(unittest.IsolatedAsyncioTestCase):
    async def test_non_ascii_secret_is_refused_not_a_500(self):
        from unittest import mock
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        with mock.patch.dict(os.environ, {"GW_RELAY_SECRET": "s3cret"}):
            c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        try:
            r = await c.post("/internal/events", data=b"[]", headers={"X-GW-Relay": "é"})
            self.assertEqual(r.status, 403)
        finally:
            await c.close()


class PasswordChangeTest(unittest.IsolatedAsyncioTestCase):
    asyncTearDown, j = UITest.asyncTearDown, UITest.j

    async def asyncSetUp(self):
        await UITest.asyncSetUp(self)
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

    async def test_change_signs_out_everyone_else(self):
        other = TestClient(self.c.server)                      # a second browser, signed in
        r = await other.post("/api/login", json={"password": "long-enough-1"}, headers=H)
        self.assertEqual(r.status, 200)
        uiauth.keep(other, await r.json())
        self.assertEqual((await other.get("/api/state")).status, 200)
        self.assertEqual((await self.j("POST", "/api/password", {"current": "nope-nope", "new": "brand-new-pw"}))[0], 403)
        self.assertEqual((await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "short"}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "brand-new-pw"}))[0], 200)
        self.assertEqual((await self.j("GET", "/api/state"))[0], 200)                    # this browser carries on
        self.assertEqual((await other.get("/api/state")).status, 401)                     # the other one is out
        await self.j("POST", "/api/logout", {})
        self.assertEqual((await self.j("POST", "/api/login", {"password": "long-enough-1"}))[0], 401)
        self.assertEqual((await self.j("POST", "/api/login", {"password": "brand-new-pw"}))[0], 200)

    async def test_sign_in_racing_a_change_keeps_no_session(self):
        """A sign-in with the old password that was already in flight (it read the old hash, then waited for the
        check lock) finished after the change had signed everyone out, and its session survived: a leaked password
        signing in in a loop kept the dashboard after the owner changed it."""
        import asyncio
        others = [TestClient(self.c.server) for _ in range(2)]
        change = asyncio.ensure_future(self.j("POST", "/api/password", {"current": "long-enough-1",
                                                                        "new": "brand-new-pw"}))
        lock = self.c.server.app["ui"]._login_lock    # the change holds the check lock; both sign-ins queue behind it
        self.assertTrue(await async_until(lambda: lock.locked() or change.done()))
        logins = [asyncio.ensure_future(o.post("/api/login", json={"password": "long-enough-1"}, headers=H))
                  for o in others]
        self.assertEqual((await change)[0], 200)
        for o, r in zip(others, await asyncio.gather(*logins)):
            tok = (await r.json()).get("token", "") if r.status == 200 else "x"    # a sign-in that got through
            self.assertEqual((await o.get("/api/state", headers={"Authorization": "Bearer " + tok})).status,
                             401)                                       # signed out, however the race went
            await o._session.close()                                     # not o.close(): that stops the server
        self.assertEqual((await self.j("GET", "/api/state"))[0], 200)

    async def test_change_is_all_or_nothing(self):
        """The new password and signing everyone out were two separate commits: a failed sign-out (a lock, a disk
        error) left the new password set and every other browser still signed in."""
        other = TestClient(self.c.server)
        r = await other.post("/api/login", json={"password": "long-enough-1"}, headers=H)
        uiauth.keep(other, await r.json())
        db = self.c.server.app["ui"].db
        db.execute("CREATE TRIGGER no_signout BEFORE DELETE ON ui_sessions BEGIN SELECT RAISE(ABORT, 'disk I/O'); END")
        code, body = await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "brand-new-pw"})
        self.assertEqual(code, 503)
        self.assertIn("not changed", body["error"])
        self.assertFalse(db.in_transaction)
        db.execute("DROP TRIGGER no_signout")
        self.assertEqual((await other.get("/api/state")).status, 200)        # nothing changed: still signed in
        await other._session.close()
        self.assertEqual((await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "brand-new-pw"}))[0], 200)

    async def test_needs_a_session(self):
        await self.j("POST", "/api/logout", {})
        self.assertEqual((await self.j("POST", "/api/password", {"current": "long-enough-1", "new": "brand-new-pw"}))[0], 401)


class ResetPasswordCliTest(unittest.TestCase):
    def test_reset_password_offline(self):
        """Forgotten password: `gorilla-warden admin reset-password` sets a new one without the master key (which
        on Windows is in the service's own store) and signs out every browser."""
        import subprocess
        import sys
        import time
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = tempfile.mkdtemp()
        db = os.path.join(d, "u.db")
        reg = Registry(db, Vault(os.path.join(d, "k")))
        reg.set_setting("admin_password", "old-hash")
        reg.db.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
        reg.db.execute("INSERT INTO ui_sessions VALUES('x', ?)", (time.time() + 3600,))
        cfgp = os.path.join(d, "g.toml")
        with open(cfgp, "w") as f:
            f.write(f'[server]\ndb = "{db.replace(chr(92), "/")}"\nkey_path = "{d.replace(chr(92), "/")}/no-such-key"\n')
        code = ("import getpass, sys\ngetpass.getpass = lambda prompt='': 'reset-pass-99'\n"
                "sys.argv = ['gorilla-warden', 'admin', '--config', sys.argv[1], 'reset-password', '--type-password']\n"
                "from gw import admin\nadmin.is_admin = lambda: True\n"     # the test runs as a normal user
                "from gw import app\napp.main()\n")
        r = subprocess.run([sys.executable, "-c", code, cfgp], cwd=root, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("password changed", r.stdout)
        from gw.vault import check_password
        self.assertTrue(check_password("reset-pass-99", reg.get_setting("admin_password")))
        self.assertEqual(reg.db.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 0)
        self.assertFalse(os.path.exists(os.path.join(d, "no-such-key")))     # no master key made or needed


class ReviewFixesTest(unittest.IsolatedAsyncioTestCase):
    def test_loopback_addresses_share_one_count(self):
        """Rotating through 127.x.y.z addresses gave each its own 5 failures: unthrottled guessing from this computer."""
        from types import SimpleNamespace
        from gw.ui import UI
        keys = {UI._login_key(SimpleNamespace(remote=a)) for a in ("127.0.0.1", "127.0.3.7", "::1", "::ffff:127.9.9.9")}
        self.assertEqual(keys, {"loopback"})
        self.assertEqual(UI._login_key(SimpleNamespace(remote="10.0.0.5")), "10.0.0.5")

    async def test_relay_secret_bad_bytes_refused(self):
        from unittest import mock
        d = tempfile.mkdtemp()
        cfg = config.Config(db=os.path.join(d, "u.db"))
        reg = Registry(cfg.db, Vault(os.path.join(d, "k")))
        with mock.patch.dict(os.environ, {"GW_RELAY_SECRET": "s3cret"}):
            c = TestClient(TestServer(make_ui_app(cfg, reg)))
        await c.start_server()
        try:
            r = await c.post("/internal/events", data=b"[]", headers={"X-GW-Relay": b"\xff\xfe".decode("latin-1")})
            self.assertEqual(r.status, 403)
        finally:
            await c.close()

    def test_reset_password_mistyped_folder_creates_nothing(self):
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = os.path.join(tempfile.mkdtemp(), "typo")
        code = ("import sys\nfrom gw import admin, app\nadmin.is_admin = lambda: True\n"   # as with sudo / UAC
                "sys.argv = ['gorilla-warden', 'admin', 'reset-password', '--data-dir', sys.argv[1]]\napp.main()\n")
        r = subprocess.run([sys.executable, "-c", code, d], cwd=root, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no Gorilla Warden settings", r.stderr)
        self.assertFalse(os.path.exists(d))
        # without administrator approval it stops before looking (Windows CI runners are elevated: not checked there)
        if os.name != "nt" and os.geteuid() != 0:
            r = subprocess.run([sys.executable, "-m", "gw.app", "admin", "reset-password", "--data-dir", d],
                               cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("administrator approval", r.stderr)
            self.assertFalse(os.path.exists(d))


class WriteApiInputTest(unittest.IsolatedAsyncioTestCase):
    """The dashboard's write API answers wrong input with a plain 400 and never stores a state that breaks later
    (review 2026-10-07: a list as notes, a huge id, enabled "false", a port out of range, an agent named "..")."""

    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()
        await uiauth.sign_up(self.c, self.cfg.db)
        self.cid = self.reg.add_connection("Local", "api", "openai_compatible", "http://127.0.0.1:18001",
                                           api_key="fake-key-1")
        self.aid, _ = self.reg.add_agent("initech", "eng", "bot", self.cid, {})

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, H)

    async def test_wrong_types_and_huge_ids_are_400_not_500(self):
        big = "99999999999999999999999"
        conn = {"kind": "api", "name": "x", "provider": "openai_compatible", "base_url": "http://127.0.0.1:1",
                "api_key": "fake-x"}
        for method, path, body in [
                ("POST", "/api/connections", {**conn, "plan": [1]}),
                ("POST", "/api/connections", {**conn, "notes": {"a": 1}}),
                ("PATCH", f"/api/connections/{self.cid}", {"plan": [1]}),
                ("PATCH", f"/api/connections/{self.cid}", {"notes": {"a": 1}}),
                ("PATCH", f"/api/connections/{big}", {"notes": "x"}),
                ("DELETE", f"/api/connections/{big}", None),
                ("POST", "/api/agents", {"tenant": "initech", "name": "a1", "connection_id": [self.cid]}),
                ("POST", "/api/agents", {"tenant": "initech", "name": "a2", "connection_id": int(big)}),
                ("POST", "/api/agents", {"tenant": "initech", "name": "a3", "connection_id": self.cid, "notes": [1]}),
                ("PATCH", f"/api/agents/{self.aid}", {"connection_id": [self.cid]}),
                ("PATCH", f"/api/agents/{self.aid}", {"notes": {"a": 1}}),
                ("PATCH", f"/api/agents/{big}", {"notes": "x"}),
                ("POST", f"/api/agents/{big}/rotate", {}),
                ("DELETE", f"/api/agents/{big}", None)]:
            st, b = await self.j(method, path, body)
            self.assertEqual(st, 400, (method, path, body, b))
        self.assertEqual([c.name for c in self.reg.connections()], ["Local"])
        self.assertEqual([a.name for a in self.reg.agents()], ["bot"])

    async def test_enabled_must_be_true_or_false(self):
        self.reg.update_agent(self.aid, enabled=False)
        for v in ("false", "true", [0], 1):
            st, _ = await self.j("PATCH", f"/api/agents/{self.aid}", {"enabled": v})
            self.assertEqual(st, 400, v)
            self.assertFalse(self.reg.agent(self.aid).enabled, v)     # "false" used to enable it
        self.assertEqual((await self.j("PATCH", f"/api/agents/{self.aid}", {"enabled": True}))[0], 200)
        self.assertTrue(self.reg.agent(self.aid).enabled)

    async def test_base_url_needs_a_host_and_a_valid_port(self):
        conn = {"kind": "api", "provider": "openai_compatible", "api_key": "fake-x"}
        for i, url in enumerate(("http://127.0.0.1:99999", "http://:80/v1", "https://:443")):
            st, b = await self.j("POST", "/api/connections", {**conn, "name": f"c{i}", "base_url": url})
            self.assertEqual(st, 400, (url, b))
            st, b = await self.j("PATCH", f"/api/connections/{self.cid}", {"base_url": url, "api_key": "fake-y"})
            self.assertEqual(st, 400, (url, b))
        self.assertEqual(self.reg.connection(self.cid).base_url, "http://127.0.0.1:18001")
        self.assertEqual(self.reg.secret(self.cid), "fake-key-1")

    async def test_dot_only_names_are_refused(self):
        for name in (".", "..", "..."):
            st, b = await self.j("POST", "/api/agents", {"tenant": "initech", "name": name, "connection_id": self.cid})
            self.assertEqual(st, 400, (name, b))
            st, b = await self.j("POST", "/api/agents", {"tenant": name, "name": "bot2", "connection_id": self.cid})
            self.assertEqual(st, 400, (name, b))
            self.assertEqual((await self.j("PATCH", f"/api/agents/{self.aid}", {"team": name}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/agents", {"tenant": "initech", "name": "v1.2", "team": "a.b"}))[0], 200)

    async def test_blank_api_key_keeps_the_stored_key(self):
        st, _ = await self.j("PATCH", f"/api/connections/{self.cid}", {"api_key": "   "})
        self.assertEqual(st, 200)
        self.assertEqual(self.reg.secret(self.cid), "fake-key-1")    # was replaced by an empty key
        # and blank is no key: the stored key still can't follow the address to another host
        st, _ = await self.j("PATCH", f"/api/connections/{self.cid}", {"base_url": "http://localhost:18002",
                                                                         "api_key": " "})
        self.assertEqual(st, 400)
        self.assertEqual(self.reg.connection(self.cid).base_url, "http://127.0.0.1:18001")

    async def test_base_url_with_query_fragment_or_space_refused(self):
        # the proxy sends to base_url + path: "/v1?a=b" + "/chat/completions" put the path in the query
        conn = {"kind": "api", "provider": "openai_compatible"}
        for i, url in enumerate(("http://127.0.0.1:18001/v1?api-version=1", "http://127.0.0.1:18001/v1#x",
                                 "http://127.0.0.1:18001/v1 x", "http://127.0.0.1:18001/v\x01")):
            st, b = await self.j("POST", "/api/connections", {**conn, "name": f"q{i}", "base_url": url})
            self.assertEqual(st, 400, (url, b))
            st, b = await self.j("PATCH", f"/api/connections/{self.cid}", {"base_url": url})
            self.assertEqual(st, 400, (url, b))
        self.assertEqual(self.reg.connection(self.cid).base_url, "http://127.0.0.1:18001")
        self.assertEqual((await self.j("POST", "/api/connections", {**conn, "name": "ok",
                                       "base_url": " http://127.0.0.1:18001/v1/\n"}))[0], 200)

    async def test_overlong_names_refused(self):
        # an 8200-character name was saved, but its address /a/<tenant>/<name> exceeds aiohttp's request line
        for body in ({"tenant": "initech", "name": "b" * 8200}, {"tenant": "t" * 65, "name": "bot2"},
                     {"tenant": "initech", "name": "bot2", "team": "x" * 65}):
            st, b = await self.j("POST", "/api/agents", {**body, "connection_id": self.cid})
            self.assertEqual(st, 400, (body, b))
        self.assertEqual((await self.j("PATCH", f"/api/agents/{self.aid}", {"team": "x" * 65}))[0], 400)
        self.assertEqual((await self.j("POST", "/api/agents", {"tenant": "t" * 64, "name": "b" * 64}))[0], 200)

    async def test_subscriptions_switch_takes_only_true_or_false(self):
        from gw import features
        if not features.SUBSCRIPTIONS:
            self.skipTest("build without subscription pass-through")
        self.assertEqual((await self.j("POST", "/api/subscriptions", {"on": False}))[0], 200)
        for bad in ("false", "off", [0], 1, None):   # "false" switched pass-through on
            st, b = await self.j("POST", "/api/subscriptions", {"on": bad})
            self.assertEqual(st, 400, (bad, b))
        self.assertEqual(self.reg.get_setting("subscriptions"), "off")


    async def test_build_without_subscriptions_has_no_switch(self):
        """A beta build (--no-subscriptions): the dashboard reports the feature missing, and neither the switch nor
        a subscription connection can turn it on."""
        from gw import features
        self.addCleanup(setattr, features, "SUBSCRIPTIONS", features.SUBSCRIPTIONS)
        features.SUBSCRIPTIONS = False
        st, b = await self.j("GET", "/api/state")
        self.assertEqual((st, b["subscriptions"]), (200, {"available": False, "on": False}))
        self.assertEqual((await self.j("POST", "/api/subscriptions", {"on": True}))[0], 400)
        st, b = await self.j("POST", "/api/connections", {"kind": "subscription", "name": "max", "provider": "anthropic"})
        self.assertEqual(st, 400, b)
        self.assertIn("Function Awaiting Providers' Approval. Use an API key for now", b["error"])
        self.assertIsNone(self.reg.get_setting("subscriptions"))
        # the Subscription plan / use tile is left out (the pass-through card hides on available=False)
        self.assertIs((await self.j("GET", "/api/live"))[1]["tiles"]["subscriptions"], False)

class DailyCheckUITest(UITest):
    async def test_choice_and_state(self):
        from gw import updatecheck
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})
        u = (await self.j("GET", "/api/state"))[1]["updates"]
        self.assertEqual((u["choice"], u["available"], u["offer"], u["installs"]),
                         ("notify", updatecheck.available(), None, False))
        self.assertEqual((await self.j("POST", "/api/updates", {"choice": "off"}, headers={}))[0], 403)   # CSRF
        self.assertEqual((await self.j("POST", "/api/updates", {"choice": "sometimes"}))[0], 400)
        st, u = await self.j("POST", "/api/updates", {"choice": "notify"})
        self.assertEqual((st, u["choice"]), (200, "notify"))
        self.assertEqual(self.reg.get_setting("updates"), "notify")
