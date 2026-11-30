# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's 0.6.2 install test, note 1 (Nov 16): on his Windows workstation Claude Code and Codex CLI, both signed in
with subscriptions, still had an ordinary Connect in the tray and on Programs on this computer.

Causes: the tray program was built after the build's flags file was removed (it thought subscriptions were built in),
and the Windows dashboard (the service, as SYSTEM) never knew how a user's programs sign in. These tests run on every
platform the gate runs (Linux, Windows, macOS); the installed tray on Windows is checked by harness/signin_windows.py
in the installer smoke (bundle-win builds and the release run).
"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from gw import connect
from harness import signin_windows


class WindowsPlacesTest(unittest.TestCase):
    """The exact files signin_windows.py writes on a Windows runner give the answers it expects, read as Windows."""
    def test_cases(self):
        for name, (files, want) in signin_windows.CASES.items():
            home = tempfile.mkdtemp(prefix="gw-signin-")
            self.addCleanup(shutil.rmtree, home, True)
            for rel, obj in files.items():
                p = os.path.join(home, *rel.split("\\"))
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(obj, f)
            env = connect.Env(home=home, environ={}, plat="windows", registry={})
            got = {k: connect.signs_in(k, env) for k in want}
            self.assertEqual(got, want, name)

    def test_places_are_the_documented_ones(self):
        rels = {rel for files, _ in signin_windows.CASES.values() for rel in files}
        self.assertIn(r".claude\.credentials.json", rels)      # %USERPROFILE%\.claude\.credentials.json
        self.assertIn(r".claude.json", rels)                   # %USERPROFILE%\.claude.json (oauthAccount)
        self.assertIn(r".codex\auth.json", rels)               # %USERPROFILE%\.codex\auth.json
        for files, _ in signin_windows.CASES.values():
            text = json.dumps(files)
            for word in ("sk-", "eyJ"):                         # never a real-looking token or key
                self.assertNotIn(word, text)


class ProgramsReportTest(unittest.TestCase):
    def test_report_written_with_gray_rows(self):
        from gw import tray

        class Conn:
            def programs(self):
                return [{"kind": "claude-code", "label": "Claude Code", "connected": False, "found": True,
                         "problem": None, "sends_here": False, "forward": False, "signin": "subscription"},
                        {"kind": "codex", "label": "Codex CLI", "connected": False, "found": True, "problem": None,
                         "sends_here": False, "forward": False, "signin": "key"}]
        d = tempfile.mkdtemp(prefix="gw-rep-")
        self.addCleanup(shutil.rmtree, d, True)
        st = tray.TrayState("http://p", "http://u", prober=lambda u: True, connector=Conn())
        st.running = True
        with mock.patch.object(tray, "subscriptions_built", lambda: False):
            rep = tray.programs_report(st, d, clock=lambda: 5.0)
        with open(os.path.join(d, tray.PROGRAMS_REPORT), encoding="utf-8") as f:
            self.assertEqual(json.load(f), rep)
        self.assertEqual(rep["programs"]["claude-code"]["signin"], "subscription")
        self.assertEqual(rep["programs"]["codex"]["signin"], "key")
        self.assertFalse(rep["subscriptions_built"])
        self.assertIn(f"Connect Claude Code: {tray.AWAITING}", rep["menu"])
        self.assertIn("Connect Codex CLI", rep["menu"])
        self.assertNotIn("fake", json.dumps(rep))


class DashboardLinksTest(unittest.TestCase):
    """The Windows service reads each user's programs.json and gives each Connect link the sign-in."""
    def ui(self, reports):
        from gw.ui import UI
        root = tempfile.mkdtemp(prefix="gw-users-")
        self.addCleanup(shutil.rmtree, root, True)
        dirs = [(None, os.path.join(root, "data"))]
        for user, rep in reports.items():
            d = os.path.join(root, user)
            os.makedirs(d)
            with open(os.path.join(d, "programs.json"), "w", encoding="utf-8") as f:
                f.write(rep if isinstance(rep, str) else json.dumps(rep))
            dirs.append((user, d))
        ui = UI.__new__(UI)
        ui.user_lists_root = lambda: root
        ui._connect_dirs = lambda: dirs
        return {l["kind"]: l["signin"] for l in ui.tray_links()}

    def rep(self, **signins):
        return {"programs": {k.replace("_", "-"): {"found": True, "signin": v} for k, v in signins.items()}}

    def test_one_user(self):
        got = self.ui({"initech": self.rep(claude_code="subscription", codex="subscription")})
        self.assertEqual((got["claude-code"], got["codex"]), ("subscription", "subscription"))

    def test_users_disagree_or_no_report(self):
        got = self.ui({"a": self.rep(claude_code="subscription", codex="key"),
                       "b": self.rep(claude_code="key", codex="key"), "c": "{broken"})
        self.assertEqual((got["claude-code"], got["codex"]), (None, "key"))
        self.assertIsNone(self.ui({})["claude-code"])
        got = self.ui({"a": {"programs": {"codex": {"found": False, "signin": "subscription"}}}})
        self.assertIsNone(got["codex"])         # not set up for that user: says nothing

    def test_page_grays_windows_links(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "gw", "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        body = js[js.index("function trayLinks(ob)"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("signinBlocked(l)", body)
        self.assertIn("${AWAITING}", body)
        self.assertIn("data-ob-add", body)
        self.assertNotIn("gauge", js)


class BuildFlagsTest(unittest.TestCase):
    def test_both_programs_or_neither(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"))
        try:
            import build_bundle
        except ImportError as e:        # PyInstaller isn't installed here
            self.skipTest(str(e))
        finally:
            sys.path.pop(0)
        d = tempfile.mkdtemp(prefix="gw-flags-")
        self.addCleanup(shutil.rmtree, d, True)

        def exes(main, tray):
            for name, has in (("gorilla-warden.exe", main), ("gorilla-warden-tray.exe", tray)):
                with open(os.path.join(d, name), "wb") as f:
                    f.write(b"MZ..." + (build_bundle.FLAGS_MODULE if has else b"") + b"...")
        exes(True, True)
        build_bundle.check_same_flags(d, True)
        exes(False, False)
        build_bundle.check_same_flags(d, False)
        exes(True, False)                       # 0.6.2 as released: the tray without them
        with self.assertRaises(SystemExit):
            build_bundle.check_same_flags(d, True)

    def test_tray_built_inside_the_flags_window(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "packaging", "build_bundle.py"), encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("        PyInstaller.__main__.run(args)"):]
        self.assertLess(block.index("build_tray_exe(dist)"), block.index("os.remove(flags)"))
        self.assertIn("check_same_flags(", block)


if __name__ == "__main__":
    unittest.main()
