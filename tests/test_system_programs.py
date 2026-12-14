# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 17: Programs on this computer on a Linux/macOS system install looks like the Windows page: the same rows
and statuses (Claude Code and Codex grayed with "Function Awaiting Providers' Approval" and the Add an agent link when
the user's tray found a subscription sign-in), each row saying "Connect from the ape icon" instead of a Connect button,
The initech's line in place of the two that contradicted each other, and the terminal command on its own small line.

The system service can't read anyone's home (ProtectHome), so each user's tray sends what the Windows tray leaves in
programs.json to POST /local/programs (gw/tray.py ProgramsSender, gw/ui.py local_programs)."""
import json
import os
import shutil
import socket
import tempfile
import time
import unittest
from unittest import mock

from gw import tray, ui as gw_ui
from aiohttp.test_utils import TestClient, TestServer

from gw import config
from gw.registry import Registry
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRAY = {"X-GW-Tray": "1"}


def report(user="initech", **over):
    rep = {"user": user,
           "programs": {"claude-code": {"found": True, "signin": "subscription", "connected": False},
                        "codex": {"found": True, "signin": "subscription", "connected": False},
                        "python-apps": {"found": True, "signin": "key", "connected": True}},
           "agents": {"python-apps": {"tenant": "default", "agent": "python-apps", "ts": 1000.0}}}
    rep.update(over)
    return rep


class UIBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        d = tempfile.mkdtemp(prefix="gw-sysprog-")
        self.addCleanup(shutil.rmtree, d, True)
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        from gw.store import Store
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.c = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None, headers=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, headers if headers is not None else {"X-GW-UI": "1"})


@unittest.skipIf(os.name == "nt", "the system install's routes are 404 on Windows by design")
class EndpointTest(UIBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for p in (mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: True)),
                  mock.patch.object(gw_ui, "peer_user", lambda port, ip: None)):     # the name the tray gives
            p.start()
            self.addCleanup(p.stop)
        self.assertEqual((await self.j("POST", "/api/setup", {"password": "long-enough-1"}))[0], 200)

    async def onboard(self):
        st, ob = await self.j("GET", "/api/onboard")
        self.assertEqual(st, 200)
        return ob

    async def test_rows_like_windows_without_links(self):
        ob = await self.onboard()
        self.assertFalse(ob["available"])
        self.assertTrue(ob["system"])
        self.assertEqual(ob["reason"], gw_ui.SYSTEM_CONNECT_TEXT)
        self.assertTrue(ob["reason"].startswith("On Mac and Linux, Gorilla Warden runs in its own protected account"))
        kinds = [l["kind"] for l in ob["links"]]
        self.assertIn("claude-code", kinds)
        self.assertIn("codex", kinds)
        for l in ob["links"]:
            self.assertNotIn("connect", l)          # no gorilla-warden:// link: the ape icon's menu connects
            self.assertNotIn("disconnect", l)
            self.assertIsNone(l["signin"])          # no tray has reported yet

    async def test_tray_report_grays_and_shows_connected(self):
        self.assertEqual((await self.j("POST", "/local/programs", report(), headers=TRAY))[0], 200)
        ob = await self.onboard()
        signin = {l["kind"]: l["signin"] for l in ob["links"]}
        self.assertEqual((signin["claude-code"], signin["codex"], signin["python-apps"]),
                         ("subscription", "subscription", "key"))
        # the connected program's status comes from its agent name and the request log, as on Windows
        prog = {p["kind"]: p for p in ob["progress"]}
        self.assertEqual(set(prog), {"python-apps"})
        self.assertEqual((prog["python-apps"]["agent"], prog["python-apps"]["user"]), ("default/python-apps", "initech"))
        self.assertIsNone(prog["python-apps"]["ok_ts"])
        # a second report from the same user replaces the first
        self.assertEqual((await self.j("POST", "/local/programs", report(agents={}), headers=TRAY))[0], 200)
        self.assertEqual((await self.onboard())["progress"], [])

    async def test_refusals(self):
        self.assertEqual((await self.j("POST", "/local/programs", report(), headers={}))[0], 403)   # no tray header
        self.assertEqual((await self.j("POST", "/local/programs", report(user="../x"), headers=TRAY))[0], 400)
        self.assertEqual((await self.j("POST", "/local/programs", {"user": "initech"}, headers=TRAY))[0], 400)
        self.assertEqual((await self.j("POST", "/local/programs", report(programs=[]), headers=TRAY))[0], 400)
        big = report(junk="x" * (gw_ui.UI.SYS_REPORT_MAX + 10))
        self.assertEqual((await self.j("POST", "/local/programs", big, headers=TRAY))[0], 413)
        with mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: False)):
            self.assertEqual((await self.j("POST", "/local/programs", report(), headers=TRAY))[0], 404)
        self.assertEqual((await self.onboard())["progress"], [])

    async def test_a_report_arriving_in_pieces_is_read_whole(self):
        import asyncio
        body = json.dumps(report()).encode()

        async def slowly():           # the body comes in three pieces (one read() gives only what has arrived)
            for i in range(3):
                yield body[i * len(body) // 3:(i + 1) * len(body) // 3]
                await asyncio.sleep(0.05)
        r = await self.c.post("/local/programs", data=slowly(), headers={**TRAY, "Content-Type": "application/json"})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual({p["kind"] for p in (await self.onboard())["progress"]}, {"python-apps"})

    async def test_a_report_without_a_stated_length_over_the_limit_is_refused(self):
        async def endless():
            for _ in range(gw_ui.UI.SYS_REPORT_MAX // 4096 + 2):
                yield b" " * 4096
        r = await self.c.post("/local/programs", data=endless(), headers={**TRAY, "Content-Type": "application/json"})
        self.assertEqual(r.status, 413)

    async def test_only_known_kinds_and_words_kept(self):
        rep = report(programs={"claude-code": {"found": "yes", "signin": "a-token-value", "connected": 1},
                               "not-a-program": {"found": True}},
                     agents={"python-apps": {"agent": "g", "ts": "soon"}, "codex": {"agent": "c" * 200, "ts": 1.0},
                             "nope": {"agent": "x", "ts": 1.0}})
        self.assertEqual((await self.j("POST", "/local/programs", rep, headers=TRAY))[0], 200)
        ob = await self.onboard()
        self.assertIsNone({l["kind"]: l["signin"] for l in ob["links"]}["claude-code"])
        self.assertNotIn("a-token-value", json.dumps(ob))
        self.assertEqual(ob["progress"], [])

    async def test_linux_user_is_the_connections_not_the_reports(self):
        # on Linux the user is the one whose process holds the connection (peer_user); "" (not found) is refused
        with mock.patch.object(gw_ui, "peer_user", lambda port, ip: "alice"):
            self.assertEqual((await self.j("POST", "/local/programs", report(user="bob"), headers=TRAY))[0], 200)
        self.assertEqual({p["user"] for p in (await self.onboard())["progress"]}, {"alice"})
        with mock.patch.object(gw_ui, "peer_user", lambda port, ip: ""):
            self.assertEqual((await self.j("POST", "/local/programs", report(user="bob"), headers=TRAY))[0], 400)

    async def test_users_kept_are_capped(self):
        with mock.patch.object(gw_ui.UI, "SYS_REPORT_USERS", 3):
            for n in range(5):
                self.assertEqual((await self.j("POST", "/local/programs", report(user=f"u{n}"), headers=TRAY))[0], 200)
        users = {p["user"] for p in (await self.onboard())["progress"]}
        self.assertEqual(users, {"u2", "u3", "u4"})


class WindowsUnchangedTest(unittest.TestCase):
    def test_windows_page_keeps_its_links(self):
        ui = gw_ui.UI.__new__(gw_ui.UI)
        ui._sys_reports = {}
        ui.user_lists_root = lambda: "C:\\Users"
        ui._connect_dirs = lambda: [(None, tempfile.gettempdir())]
        with mock.patch.object(gw_ui.UI, "_system_account", staticmethod(lambda user=None: False)):
            links = ui.tray_links()
        self.assertTrue(links)
        self.assertTrue(all(l["connect"].startswith("gorilla-warden://connect/") for l in links))


@unittest.skipIf(os.name == "nt", "Linux/macOS only")
class PeerUserTest(unittest.TestCase):
    def test_fake_proc_rows(self):
        import pwd
        me = pwd.getpwuid(os.getuid())
        d = tempfile.mkdtemp(prefix="gw-proc-")
        self.addCleanup(shutil.rmtree, d, True)
        head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        with open(os.path.join(d, "tcp"), "w") as f:
            f.write(head)
            f.write(f"   0: 0100007F:C350 0100007F:224C 01 00000000:00000000 00:00000000 00000000 {me.pw_uid} 0 1 1\n")
            f.write("   1: 0100007F:C351 0100007F:224C 06 00000000:00000000 00:00000000 00000000 0 0 1 1\n")
        with open(os.path.join(d, "tcp6"), "w") as f:
            f.write(head)
            f.write(f"   0: 00000000000000000000000001000000:C352 00000000000000000000000001000000:224C 01 "
                    f"00000000:00000000 00:00000000 00000000 {me.pw_uid} 0 1 1\n")
        self.assertEqual(gw_ui.peer_user(0xC350, "127.0.0.1", proc=d), me.pw_name)
        self.assertEqual(gw_ui.peer_user(0xC351, "127.0.0.1", proc=d), "")      # not established
        self.assertEqual(gw_ui.peer_user(0xC352, "::1", proc=d), me.pw_name)
        self.assertEqual(gw_ui.peer_user(0xC353, "127.0.0.1", proc=d), "")      # not there: refused
        self.assertIsNone(gw_ui.peer_user(0xC350, "127.0.0.1", proc=os.path.join(d, "none")))   # no /proc (macOS)

    @unittest.skipUnless(os.path.exists("/proc/net/tcp"), "Linux /proc")
    def test_real_connection(self):
        import pwd
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        cli = socket.create_connection(srv.getsockname())
        conn, peer = srv.accept()
        try:
            self.assertEqual(gw_ui.peer_user(peer[1], peer[0]), pwd.getpwuid(os.getuid()).pw_name)
        finally:
            for s in (conn, cli, srv):
                s.close()


class SenderTest(unittest.TestCase):
    def state(self, agents=None):
        d = tempfile.mkdtemp(prefix="gw-tray-")
        self.addCleanup(shutil.rmtree, d, True)
        if agents is not None:
            with open(os.path.join(d, "connected.json"), "w", encoding="utf-8") as f:
                json.dump({"agents": agents}, f)

        class Conn:
            state_dir = d

            def programs(self):
                return [{"kind": "claude-code", "label": "Claude Code", "found": True, "signin": "subscription",
                         "connected": False},
                        {"kind": "python-apps", "label": "Python apps", "found": True, "signin": "key", "connected": True}]
        return tray.TrayState("http://p", "http://127.0.0.1:8780", prober=lambda u: True, connector=Conn())

    def test_report_has_no_values_and_the_agent_names(self):
        st = self.state({"python-apps": {"tenant": "default", "agent": "python-apps", "ts": 1234.5, "changes": [
                            {"file": "/home/user/.python-apps/settings.json", "old": "secret-ish"}]},
                         "codex": {"pending": True, "agent": "codex"}})
        rep = tray.system_report(st, "initech")
        self.assertEqual(rep["user"], "initech")
        self.assertEqual(rep["programs"]["claude-code"], {"label": "Claude Code", "found": True,
                                                          "signin": "subscription", "connected": False})
        self.assertEqual(rep["agents"], {"python-apps": {"tenant": "default", "agent": "python-apps", "ts": 1234.5}})
        self.assertNotIn("secret-ish", json.dumps(rep))
        self.assertNotIn("/home/user", json.dumps(rep))

    def test_sends_every_30_s_and_logs_a_failure_once(self):
        now, sent, lines = [100.0], [], []

        def post(url, post=None):
            sent.append((url, post["user"]))
            if len(sent) == 2:
                raise OSError("dashboard answered HTTP/1.0 503")
            return {"ok": True}

        class Log:
            def write(self, line, once=False):
                lines.append(line)
        s = tray.ProgramsSender(self.state({}), "http://127.0.0.1:8780", tlog=Log(), user="initech", post=post,
                                clock=lambda: now[0])
        self.assertTrue(s.tick())
        self.assertFalse(s.tick())                      # not again within 30 s
        now[0] += tray.REPORT_EVERY_S
        self.assertFalse(s.tick())                      # failed: logged, the tray goes on
        now[0] += tray.REPORT_EVERY_S
        self.assertTrue(s.tick())
        self.assertEqual(sent, [("http://127.0.0.1:8780/local/programs", "initech")] * 3)
        self.assertEqual(len(lines), 1)
        self.assertIn("503", lines[0])

    def test_pollers_send_only_for_the_system_service(self):
        for name in ("tray_linux.py", "tray_mac.py"):
            with open(os.path.join(ROOT, "gw", name), encoding="utf-8") as f:
                src = f.read()
            i = src.index("if for_system_service(")
            self.assertIn("programs = ProgramsSender(state, ui_url, tlog", src[i:i + 300], name)
            self.assertIn("args=(state, tlog, stop, notices, programs)", src, name)
            self.assertIn("programs.tick()", src[src.index("def poller("):], name)


class PageTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            self.js = f.read()
        body = self.js[self.js.index("function trayLinks(ob)"):]
        self.body = body[:body.index("\n}\n")]

    def test_system_rows(self):
        self.assertIn("Connect from the ape icon", self.body)
        # the connected row names its user plainly (initech, Nov 17), Windows as before
        self.assertIn('${ob.system ? `for user ${esc(p.user)}` : `(${esc(p.user)})`}', self.body)
        self.assertIn("Advanced: in a terminal, run <code>gorilla-warden connect &lt;program&gt;</code>", self.body)
        self.assertIn("ob.system", self.body)
        self.assertIn('if (sub) sub.classList.toggle("hidden", !!ONBOARD.system);', self.js)
        # the Windows intro: numbered steps (the initech's standing order, Nov 18)
        self.assertIn("<li>Click <b>Connect</b> next to the program.</li><li>If Windows asks, let it open Gorilla Warden.</li>", self.body)
        self.assertIn("<li>Click <b>Yes</b> when the ape icon asks to confirm.</li></ol>", self.body)

    def test_add_an_agent_link_works_on_every_page_kind(self):
        self.assertIn('ev.target.closest("#onboard [data-ob-add]")', self.js)


if __name__ == "__main__":
    unittest.main()
