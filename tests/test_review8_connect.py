# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Initech, Nov 15 (review 7, note 4): Programs on this computer. A program Gorilla Warden can tell signs in with a
subscription gets no Connect button in a build without pass-through: grayed, "Function Awaiting Providers' Approval"
and a link to Add an agent. One it can't tell about is asked in GW's own dialog, Cancel the default. Only whether a
sign-in or key is set is looked at, never its value."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from gw import connect

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class SignsInTest(unittest.TestCase):
    def env(self, environ=None):
        self.home = tempfile.mkdtemp()
        return connect.Env(home=self.home, environ=environ or {}, plat="linux")

    def test_claude_code(self):
        e = self.env()
        self.assertIsNone(connect.signs_in("claude-code", e))                      # nothing set up: can't tell
        write(f"{self.home}/.claude/.credentials.json", json.dumps({"claudeAiOauth": {"accessToken": "fake-x"}}))
        self.assertEqual(connect.signs_in("claude-code", e), "subscription")
        write(f"{self.home}/.claude/settings.json", json.dumps({"env": {"ANTHROPIC_API_KEY": "fake-k"}}))
        self.assertEqual(connect.signs_in("claude-code", e), "key")               # a key set wins over the sign-in
        write(f"{self.home}/.claude/settings.json", json.dumps({"apiKeyHelper": "/bin/echo"}))
        self.assertEqual(connect.signs_in("claude-code", e), "key")
        write(f"{self.home}/.claude/settings.json", json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1/a"}}))
        self.assertEqual(connect.signs_in("claude-code", e), "subscription")

    def test_claude_code_account_file_and_environment(self):
        e = self.env()
        write(f"{self.home}/.claude.json", json.dumps({"oauthAccount": {"emailAddress": "x"}}))   # macOS: Keychain + this
        self.assertEqual(connect.signs_in("claude-code", e), "subscription")
        e = connect.Env(home=self.home, environ={"ANTHROPIC_API_KEY": "fake-k"}, plat="linux")
        self.assertEqual(connect.signs_in("claude-code", e), "key")
        # a settings file it can't read may hold a key: can't tell (asked in the dialog)
        write(f"{self.home}/.claude/settings.json", "{not json")
        self.assertIsNone(connect.signs_in("claude-code", connect.Env(home=self.home, environ={}, plat="linux")))

    def test_codex(self):
        e = self.env()
        self.assertIsNone(connect.signs_in("codex", e))
        write(f"{self.home}/.codex/auth.json", json.dumps({"auth_mode": "chatgpt", "tokens": {"id_token": "fake"}}))
        self.assertEqual(connect.signs_in("codex", e), "subscription")
        write(f"{self.home}/.codex/config.toml", 'preferred_auth_method = "apikey"\n')
        self.assertEqual(connect.signs_in("codex", e), "key")
        os.remove(f"{self.home}/.codex/config.toml")
        write(f"{self.home}/.codex/auth.json", json.dumps({"OPENAI_API_KEY": "fake-k", "tokens": None}))
        self.assertEqual(connect.signs_in("codex", e), "key")
        os.remove(f"{self.home}/.codex/auth.json")
        self.assertEqual(connect.signs_in("codex", connect.Env(home=self.home, environ={"OPENAI_API_KEY": "fake"}, plat="linux")), "key")

    def test_other_programs_and_detect(self):
        e = self.env()
        self.assertIsNone(connect.signs_in("hermes", e))                 # forwarded: the dashboard's own path
        self.assertEqual(connect.signs_in("python-apps", e), "key")     # the SDKs send an API key
        write(f"{self.home}/.claude/.credentials.json", json.dumps({"claudeAiOauth": {"accessToken": "fake-x"}}))
        progs = {p["kind"]: p for p in connect.detect(e, 8790, {})}
        self.assertEqual(progs["claude-code"]["signin"], "subscription")
        self.assertNotIn("fake-x", json.dumps(progs))                 # presence only: no value comes out


def node(js):
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class PageTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            self.js = f.read()

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_which_programs_are_grayed_or_asked(self):
        fns = "\n".join(l for l in self.js.splitlines() if l.startswith(("const signinRefused", "const signinBlocked", "const signinWarned")))
        out = node("let STATE = {};\n" + fns + """
            const r = [];
            for (const subs of [{available: false}, {available: true, on: false}, {available: true, on: true}])
              for (const signin of ["subscription", "key", null]) { STATE.subscriptions = subs; r.push([signinBlocked({signin}), signinWarned({signin})]); }
            console.log(JSON.stringify(r));""")
        self.assertEqual(out, [[True, True], [False, False], [False, True],      # release build: grayed / connect / ask
                               [False, True], [False, False], [False, True],     # built in, switched off: ask
                               [False, False], [False, False], [False, False]])  # switched on: nothing to warn
        self.assertIn('<span class="awaiting">${AWAITING}</span> · <a href="#" data-ob-add>Add an agent with an API key</a>', self.js)
        self.assertIn('go("connections", "add")', self.js)
        # the grayed row has no Connect button
        row = self.js[self.js.index("const awaiting = !p.connected"):self.js.index('}).join("") + `<div class="check" role="status" id="onboard-out">')]
        self.assertLess(row.index('awaiting ? `<span class="ob-await"'), row.index('data-ob="connect"'))


if __name__ == "__main__":
    unittest.main()


class DashboardNotes(unittest.IsolatedAsyncioTestCase):
    """Over HTTP, as the page uses them: Known limits accepted at sign-in (note 2) and Programs › Disconnect leaving
    the agent "Not connected" (note 4)."""
    async def asyncSetUp(self):
        import shutil
        from unittest import mock
        from aiohttp.test_utils import TestClient, TestServer
        from gw import config
        from gw.registry import Registry
        from gw.store import Store
        from gw.ui import make_ui_app
        from gw.vault import Vault
        from tests import uiauth
        self.uiauth = uiauth
        self.d = tempfile.mkdtemp(prefix="gw-review8-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.cfg = config.Config(db=os.path.join(self.d, "data", "u.db"))
        os.makedirs(os.path.dirname(self.cfg.db))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(self.d, "k")))
        real = connect.Env
        p = mock.patch.object(connect, "Env", lambda: real(home=self.home, environ={"PATH": ""}, plat="linux"))
        p.start()
        self.addCleanup(p.stop)
        self.cl = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.cl.start_server()
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

    async def asyncTearDown(self):
        await self.cl.close()

    async def j(self, method, path, body=None):
        return await self.uiauth.call(self.cl, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    async def test_tray_light_carries_mode_and_blink(self):
        r = await self.cl.get("/local/light")
        d = await r.json()
        self.assertEqual((r.status, d["mode"], d["blink"]), (200, "on", True))
        await self.j("POST", "/api/alerts", {"desktop": True, "kinds": [], "blink": False})
        await self.j("POST", "/api/mode", {"mode": "off"})
        d = await (await self.cl.get("/local/light")).json()
        self.assertEqual((d["mode"], d["blink"]), ("off", False))

    async def test_known_limits_accepted_with_their_version(self):
        from gw.ui import known_limits_version
        st, d = await self.j("GET", "/api/known-limits")
        self.assertEqual((st, d["accepted"]), (200, None))                 # first sign-in: not accepted yet
        items = ["Spend limits. One.", "Subscriptions: not supported yet. Two."]
        st, d = await self.j("POST", "/api/known-limits/accept", {"items": items})
        self.assertEqual(st, 200, d)
        rec = d["accepted"]
        self.assertEqual((rec["items"], rec["version"]), (items, known_limits_version(items)))
        self.assertEqual(len(rec["version"]), 16)
        self.assertGreater(rec["ts"], 0)
        self.assertEqual((await self.j("GET", "/api/known-limits"))[1]["accepted"], rec)
        for bad in ({}, {"items": []}, {"items": [1]}, {"items": "x"}):
            self.assertEqual((await self.j("POST", "/api/known-limits/accept", bad))[0], 400, bad)

    async def test_disconnected_program_leaves_its_agent_not_connected(self):
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})
        self.assertEqual(st, 200, r)
        st, r = await self.j("POST", "/api/onboard/disconnect", {"kind": "claude-code"})
        self.assertEqual(st, 200, r)
        self.assertEqual([a.name for a in self.reg.agents()], ["claude-code"])          # still listed
        st, f = await self.j("GET", "/api/flow")
        ag = {a["key"]: a for a in f["agents"]}["default/claude-code"]
        self.assertTrue(ag["unlinked"])
        self.assertIn("default/claude-code", f["fleet"]["grey"]["keys"])                # the Not Connected group
        self.assertEqual(f["fleet"]["counts"]["not_connected"], 1)
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})   # connected again: cleared
        self.assertEqual(st, 200, r)
        st, f = await self.j("GET", "/api/flow")
        self.assertFalse({a["key"]: a for a in f["agents"]}["default/claude-code"]["unlinked"])


class NoBrowserPopups(unittest.TestCase):
    def test_no_alert_confirm_or_prompt(self):
        """The initech's review 8, note 5: no browser pop-ups anywhere in the app; GW's own dialog instead."""
        import re
        with open(os.path.join(ROOT, "gw", "static", "app.js"), encoding="utf-8") as f:
            code = "\n".join(l for l in f.read().splitlines() if not l.lstrip().startswith("//"))
        # a call, not the words "alert(s)" in a sentence
        self.assertEqual(re.findall(r"(?<![\w.$ ])(?:window\.)?(?:alert|confirm|prompt)\((?!s\))", code), [])
        self.assertEqual(re.findall(r"(?:^|[=(!&|?:;{]\s*)(?:await\s+)?(?:window\.)?(?:alert|confirm|prompt)\(", code), [])
        self.assertIn('const alertDlg = (text, title = "Gorilla Warden") => confirmDlg(title, text, "OK", {alone: true});', code)


class TrayTest(unittest.TestCase):
    """The initech's review 8, note 7: the tray menu (Windows, Mac and Linux share TrayState)."""
    def state(self, progs, light=None, confirm=None):
        from gw import tray

        class Conn:
            def programs(self):
                return progs
        told, opened = [], []

        class Light:
            def __init__(self, d):
                self.light, self.lit = d, False
        st = tray.TrayState("http://p", "http://u", opener=opened.append, prober=lambda u: True, connector=Conn(),
                            tell=lambda t, x: told.append(x), confirm=confirm,
                            light=Light(light) if light is not None else None)
        st.running = True
        st.connected = []
        st._change = lambda action, agent=None: st.connected.append(action)
        return st, told, opened

    def prog(self, kind, signin, label=None):
        return {"kind": kind, "label": label or kind, "connected": False, "found": True, "problem": None,
                "sends_here": False, "forward": False, "signin": signin}

    def test_names(self):
        from gw import tray
        labels = [l for l, a in tray.MENU if l]
        self.assertIn("Check status now", labels)
        self.assertIn("Quit tray icon (Gorilla Warden keeps running)", labels)
        self.assertNotIn("Check now", labels)

    def test_status_line(self):
        from gw import tray
        self.assertEqual(tray.status_line(True, {"mode": "on", "level": "warning", "count": 2}), "Gorilla Warden: Armed · 2 warnings")
        self.assertEqual(tray.status_line(True, {"mode": "on", "level": "caution", "count": 1}), "Gorilla Warden: Armed · 1 warning")
        self.assertEqual(tray.status_line(True, {"mode": "on", "level": "ok", "count": 0}), "Gorilla Warden: Armed · all clear")
        self.assertEqual(tray.status_line(True, {"mode": "off", "level": "warning", "count": 3}), "Gorilla Warden: Disarmed · Watch only")
        self.assertEqual(tray.status_line(True, None), "Gorilla Warden: running")       # a dashboard from before
        self.assertIn("NOT running", tray.status_line(False, {"mode": "on"}))
        self.assertEqual(tray.tooltip(True, {"mode": "off", "level": "ok"}), "Gorilla Warden: Disarmed · Watch only")

    def test_connect_rows_follow_the_dashboard(self):
        from unittest import mock
        from gw import tray
        progs = [self.prog("claude-code", "subscription", "Claude Code"), self.prog("codex", None, "Codex CLI"),
                 self.prog("python-apps", "key", "Python apps")]
        asked = []
        st, told, opened = self.state(progs, confirm=lambda t, x: asked.append(x) or False)
        with mock.patch.object(tray, "subscriptions_built", lambda: False):
            rows = st.menu()
            self.assertIn(("Connect Claude Code: Function Awaiting Providers' Approval", ""), rows)   # grayed
            self.assertIn(("    Add an agent with an API key...", "add-agent"), rows)
            self.assertNotIn(("Connect Claude Code", "connect:claude-code"), rows)
            st.act("add-agent"); self.assertEqual(opened, ["http://u/#connections"])
            st.act("connect:claude-code")                      # never connected, even by its action name
            self.assertEqual(st.connected, []); self.assertIn("Function Awaiting Providers' Approval", told[-1])
            st.act("connect:codex")                            # can't tell: asked, Cancel = nothing
            self.assertEqual((st.connected, len(asked)), ([], 1)); self.assertIn("Connect Codex CLI anyway?", asked[0])
            st.act("connect:python-apps")                      # an API key: no question
            self.assertEqual((st.connected, len(asked)), (["connect:python-apps"], 1))
            st2, told2, _ = self.state(progs, confirm=lambda t, x: True)
            st2.act("connect:codex"); self.assertEqual(st2.connected, ["connect:codex"])
            st3, told3, _ = self.state(progs, confirm=None)    # no way to ask on this desktop: the dashboard
            st3.act("connect:codex"); self.assertEqual(st3.connected, []); self.assertIn("from the dashboard", told3[-1])
            self.assertIn("Function Awaiting", tray.link_refusal("connect", progs[0]))      # the Windows link too
            self.assertIsNone(tray.link_refusal("connect", progs[1]))


class UninstallTest(unittest.TestCase):
    """The initech's review 8, note 9: the uninstaller disconnects every program first, and asks before deleting the data."""
    def test_windows_uninstaller(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        sec = nsi[nsi.index('Section "un.${APP}" SecUnApp'):nsi.index("SectionEnd", nsi.index('Section "un.${APP}" SecUnApp'))]
        self.assertLess(sec.index("connect disconnect --all"), sec.index("Call un.RemoveService"))
        self.assertLess(sec.index("connect disconnect --all"), sec.index("Call un.RequestKeyPurge"))
        self.assertNotIn("MUI_UNPAGE_COMPONENTS", nsi)
        self.assertIn("!define MUI_PAGE_CUSTOMFUNCTION_LEAVE un.AskDeleteData\n!insertmacro MUI_UNPAGE_CONFIRM", nsi)
        ask = nsi[nsi.index("Function un.AskDeleteData"):nsi.index("FunctionEnd", nsi.index("Function un.AskDeleteData"))]
        self.assertIn('MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also delete your saved keys, limits and history?', ask)
        # plain words (initech, Nov 18): Yes can't be undone; the folder only on the Advanced line
        self.assertIn("This can't be undone.", ask)
        self.assertIn("$\\r$\\n$\\r$\\nAdvanced: kept in $APPDATA\\GorillaWarden.", ask)
        self.assertIn("/SD IDNO IDYES deleteData", ask)
        self.assertIn("SectionSetFlags ${SecUnData} ${SF_SELECTED}", ask)


class AppIconTest(unittest.TestCase):
    """The initech's review 8, note 8: the app icon is the orange ape head (packaging/make_app_icon.py), every size."""
    def test_sizes_and_colour(self):
        import struct
        from gw.tray_linux import ico_pixmaps
        path = os.path.join(ROOT, "gw", "static", "gorilla-warden.ico")
        with open(path, "rb") as f:
            d = f.read()
        n = struct.unpack("<HHH", d[:6])[2]
        ents = [struct.unpack("<BBBBHHII", d[6 + 16 * i:22 + 16 * i]) for i in range(n)]
        self.assertEqual([e[0] or 256 for e in ents], [16, 20, 24, 32, 40, 48, 64, 128, 256])
        self.assertTrue(all(e[5] == 32 and d[e[7]:e[7] + 4] == b"\x28\x00\x00\x00" for e in ents))   # 32-bit BMP
        for w, h, argb in ico_pixmaps(path):
            px = [argb[i:i + 4] for i in range(0, len(argb), 4)]
            orange = sum(1 for a, r, g, b in px if a > 200 and r > 150 and r > g > b and r - b > 80)
            green = sum(1 for a, r, g, b in px if a > 200 and g > 150 and r < 120)
            self.assertGreater(orange, w * h // 100, w)          # the orange head, at every size
            self.assertEqual(green, 0, w)                       # no green gauge left
            # Initech, Nov 17 (preview v2): no box: the corners are transparent, the middle of the head is filled black
            for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
                self.assertEqual(px[y * w + x][0], 0, (w, x, y))
            if w >= 32:
                a, r, g, b = px[(h * 35 // 100) * w + w // 2]   # the forehead, between the brows and the crown
                self.assertTrue(a > 240 and max(r, g, b) < 60, (w, a, r, g, b))

    def test_toast_icon_is_a_transparent_png(self):
        import struct
        import zlib
        with open(os.path.join(ROOT, "gw", "static", "toast-icon.png"), "rb") as f:
            d = f.read()
        self.assertEqual(d[:8], b"\x89PNG\r\n\x1a\n")
        w, h, depth, ctype = struct.unpack(">IIBB", d[16:26])
        self.assertEqual((w, h, depth, ctype), (128, 128, 8, 6))      # RGBA: transparent outside the head
        raw, i = b"", 8
        while i < len(d):
            n, kind = struct.unpack(">I4s", d[i:i + 8])
            if kind == b"IDAT":
                raw += d[i + 8:i + 8 + n]
            i += 12 + n
        rows = zlib.decompress(raw)
        # the top-left pixel's alpha: stored as is whatever the row's filter (nothing left of or above it)
        self.assertEqual(rows[1 + 3], 0)                                # the corner is see-through: no box


class TrayIconStateTest(unittest.TestCase):
    """The initech's review 8, note 8: green Armed, red with a warning (blinking a few seconds when new), yellow Disarmed even
    with alerts, grey when not running; "Blink on new warnings" (on by default)."""
    def make(self, view, running=True):
        from gw import tray
        t = [100.0]

        def fetch(url, post=None):
            return dict(view)
        lr = tray.LightReader("http://u", fetch=fetch, clock=lambda: t[0])
        lr.poll()
        st = tray.TrayState("http://p", "http://u", prober=lambda u: running, light=lr)
        st.refresh()
        return st, lr, t

    def test_states(self):
        from gw import tray
        view = {"level": "ok", "count": 0, "last": 0, "mode": "on", "boot": "b"}
        st, lr, t = self.make(view)
        self.assertEqual(st.icon_name(), "armed")
        view.update(level="warning", count=1, last=5)
        lr.poll()
        self.assertTrue(st.blinking())
        self.assertEqual([st.icon_name(b) for b in (True, False)], ["armed", "warning"])   # the blink's two turns
        t[0] += tray.BLINK_FOR          # after the start: red and faded red until acknowledged (0.6.2 test, note 3)
        self.assertTrue(st.blinking())
        self.assertFalse(st.blink_start())
        self.assertEqual([st.icon_name(b) for b in (True, False)], ["warning-dim", "warning"])
        t[0] += 3600                    # an hour later: still blinking
        self.assertEqual(st.icon_name(True), "warning-dim")
        view.update(mode="off", count=2, last=6)        # Disarmed: yellow even with a new alert, no blink
        lr.poll()
        self.assertEqual((st.icon_name(True), st.blinking()), ("watch", False))
        view.update(mode="on", count=3, last=7, blink=False)    # "Blink on new warnings" off: solid red at once
        lr.poll()
        self.assertEqual((st.icon_name(True), st.blinking()), ("warning", False))
        st2, _, _ = self.make(view, running=False)
        self.assertEqual(st2.icon_name(), "off")

    def test_blink_setting_saved(self):
        from gw import alerts

        class Reg(dict):
            def get_setting(self, k):
                return self.get(k)

            def set_setting(self, k, v):
                self[k] = v
        reg = Reg()
        self.assertTrue(alerts.settings(reg)["blink"])                        # on by default
        alerts.save_settings(reg, True, list(alerts.DEFAULT_KINDS), False)
        self.assertFalse(alerts.settings(reg)["blink"])
        alerts.save_settings(reg, True, list(alerts.DEFAULT_KINDS))           # not sent: left as it is
        self.assertFalse(alerts.settings(reg)["blink"])
        with self.assertRaises(ValueError):
            alerts.save_settings(reg, True, [], "yes")
