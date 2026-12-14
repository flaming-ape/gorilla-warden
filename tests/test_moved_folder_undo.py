"""The fixer's audit F-002 (f844cca7, Dec 8): does uninstall undo an agent whose settings folder was moved
(CLAUDE_CONFIG_DIR, CODEX_HOME, HERMES_HOME), when the uninstall gives each user an empty environment (Windows
every-user: environ={}; Linux/macOS system uninstall: env -i HOME=...)?

It does: connect() records the settings file's full path in the list of connections, and disconnect undoes each
recorded change at that path; the environment is not read again. These tests keep it that way: a connect made with
a moved folder, undone with no environment at all, puts the moved file back and never touches the usual folder."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from gw import connect as c
from tests.test_connect import FakeReg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ORIGINAL = {"claude-code": '{"theme": "dark"}\n', "codex": 'model = "o4"\n',
            "hermes": "model:\n  provider: custom\n  base_url: http://127.0.0.1:11434/v1\n  default: qwen\n"}
VAR = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "hermes": "HERMES_HOME"}


class MovedFolder(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-moved-")
        self.addCleanup(shutil.rmtree, self.d, True)

    def connect_moved(self, kind, home, state_dir, plat, registry=None):
        """kind connected while its folder is moved (inside home, as a person would); returns the moved file."""
        moved = os.path.join(home, "Documents", "agent-settings", kind)
        os.makedirs(moved)
        path = os.path.join(moved, c.AGENTS[kind]["file"])
        with open(path, "w", encoding="utf-8") as f:
            f.write(ORIGINAL[kind])
        env = c.Env(home=home, environ={VAR[kind]: moved}, plat=plat, registry=registry)
        fw = c.forward_target(kind, env) if c.AGENTS[kind].get("forward") else None
        c.connect(kind, env, state_dir, forward_to=fw)
        with open(path, encoding="utf-8") as f:
            self.assertIn("127.0.0.1:8790", f.read(), f"{kind} wasn't pointed at Gorilla Warden")
        return path

    def assert_put_back(self, kind, path, home):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("127.0.0.1:8790", text, f"{kind}: the moved file still points at Gorilla Warden")
        if kind == "claude-code":       # JSON is written back as JSON: same content, its own layout
            import json
            self.assertEqual(json.loads(text), json.loads(ORIGINAL[kind]))
        else:
            self.assertEqual(text, ORIGINAL[kind])
        self.assertFalse(os.path.lexists(os.path.join(home, c.AGENTS[kind]["dir"])),
                         f"{kind}: the usual folder was created or changed")

    def test_disconnect_with_no_environment_puts_the_moved_file_back(self):
        for kind in ("claude-code", "codex", "hermes"):
            with self.subTest(kind=kind):
                home = os.path.join(self.d, kind, "home")
                sd = os.path.join(self.d, kind, "state")
                path = self.connect_moved(kind, home, sd, "linux")
                outs = c.disconnect_all(c.Env(home=home, environ={}, plat="linux"), sd)
                self.assertEqual([r["result"] for o in outs for r in o["results"]], ["restored"], outs)
                self.assert_put_back(kind, path, home)
                self.assertEqual(c.load_state(sd), {"agents": {}})

    def test_windows_every_user_puts_a_moved_folder_back(self):
        """The Windows uninstaller's every-user step (environ={}, the user's own registry settings)."""
        users, regs = [], {}
        for i, kind in enumerate(("claude-code", "codex")):
            profile = os.path.join(self.d, "Users", f"u{i}")
            regs[profile] = FakeReg({})
            self.connect_moved(kind, profile, os.path.join(profile, "AppData", "Roaming", "GorillaWarden"),
                               "windows", regs[profile])
            users.append((f"S-1-5-21-1-2-3-{1001 + i}", profile))
        import contextlib
        lines = c.disconnect_every_user(users=users, hive=lambda sid, p: contextlib.nullcontext(regs[p]))
        for (_, profile), kind in zip(users, ("claude-code", "codex")):
            path = os.path.join(profile, "Documents", "agent-settings", kind, c.AGENTS[kind]["file"])
            self.assert_put_back(kind, path, profile)
        self.assertEqual(sum("back to how it was" in line for line in lines), 2, lines)

    @unittest.skipIf(os.name == "nt", "env -i is the Linux/macOS system uninstall's way of running as the user")
    def test_the_uninstall_command_with_only_home_puts_the_moved_folder_back(self):
        """What system_disconnect_all / _mac_disconnect run as each user: `connect disconnect --all` with only HOME,
        USER, LOGNAME and PATH (here with --state-dir, so nothing outside this test's folder is read)."""
        home = os.path.join(self.d, "home")
        sd = os.path.join(self.d, "state")
        paths = {k: self.connect_moved(k, home, sd, sys.platform if sys.platform == "darwin" else "linux")
                 for k in ("claude-code", "codex")}
        r = subprocess.run([sys.executable, "-m", "gw.app", "connect", "disconnect", "--all", "--state-dir", sd],
                           cwd=ROOT, env={"HOME": home, "USER": "u", "LOGNAME": "u", "PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count(": restored"), 2, r.stdout + r.stderr)
        for kind, path in paths.items():
            self.assert_put_back(kind, path, home)


if __name__ == "__main__":
    unittest.main()
