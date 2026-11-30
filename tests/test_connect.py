import io
import json
import os
import shutil
import stat
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from unittest import mock

from gw import connect as c
from tests import uiauth


class FakeReg:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.broadcasts = 0

    def get(self, name):
        return dict(self.values[name]) if name in self.values else None

    def set(self, name, value, typ=None):
        self.values[name] = {"value": value, "type": 1 if typ is None else typ}

    def delete(self, name):
        del self.values[name]

    def broadcast(self):
        self.broadcasts += 1


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-connect-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        self.state = os.path.join(self.d, "state")
        os.makedirs(self.home)
        self.env = c.Env(home=self.home, environ={"PATH": ""}, plat="linux")

    def write(self, rel, text, mode=None):
        p = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", newline="", encoding="utf-8") as f:      # utf-8: Windows' default would refuse a BOM
            f.write(text)
        if mode:
            os.chmod(p, mode)
        return p

    def read(self, rel):
        with open(os.path.join(self.home, rel), newline="", encoding="utf-8") as f:
            return f.read()


class ClaudeCode(Base):
    ADDR = "http://127.0.0.1:8790/a/default/claude-code"

    def test_no_settings_file_connect_then_disconnect_leaves_nothing(self):
        os.makedirs(os.path.join(self.home, ".claude"))
        found = {d["kind"]: d for d in c.detect(self.env)}["claude-code"]
        self.assertTrue(found["found"])
        self.assertFalse(found["sends_here"])
        rec = c.connect("claude-code", self.env, self.state)
        self.assertEqual(json.loads(self.read(".claude/settings.json")), {"env": {"ANTHROPIC_BASE_URL": self.ADDR}})
        self.assertTrue({d["kind"]: d for d in c.detect(self.env)}["claude-code"]["sends_here"])
        self.assertTrue(os.path.isfile(os.path.join(rec["backup"], "manifest.json")))
        out = c.disconnect("claude-code", self.env, self.state)
        self.assertEqual([r["result"] for r in out["results"]], ["restored"])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    def test_keeps_other_settings_and_later_user_edits(self):
        orig = {"model": "opus", "env": {"FOO": "1"}, "permissions": {"allow": ["Bash(ls)"]}}
        self.write(".claude/settings.json", json.dumps(orig), mode=0o600)
        c.connect("claude-code", self.env, self.state)
        doc = json.loads(self.read(".claude/settings.json"))
        self.assertEqual(doc["env"], {"FOO": "1", "ANTHROPIC_BASE_URL": self.ADDR})
        if os.name != "nt":      # Windows has no permission bits (read-only or not)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.home, ".claude/settings.json")).st_mode), 0o600)
        doc["model"] = "sonnet"      # the user edits the file while connected
        doc["env"]["BAR"] = "2"
        self.write(".claude/settings.json", json.dumps(doc))
        c.disconnect("claude-code", self.env, self.state)
        self.assertEqual(json.loads(self.read(".claude/settings.json")),
                         {"model": "sonnet", "env": {"FOO": "1", "BAR": "2"}, "permissions": {"allow": ["Bash(ls)"]}})

    def test_warden_address_set_by_hand_counts_as_here(self):
        # e.g. a gw- token setup: the root address, no /a/ path; connecting again would replace a working setup
        for url, here in [("http://127.0.0.1:8790/v1", True), ("http://localhost:8790", True),
                          ("http://[::1]:8790/v1", True), ("http://127.0.0.1:8791/v1", False),
                          ("https://corp.example:8790/v1", False), ("http://[bad", False)]:
            self.write(".claude/settings.json", json.dumps({"env": {"ANTHROPIC_BASE_URL": url}}))
            d = {x["kind"]: x for x in c.detect(self.env)}["claude-code"]
            self.assertEqual(d["sends_here"], here, url)
            self.assertEqual(d["other_address"], None if here else url)

    def test_previous_address_is_reported_and_put_back(self):
        self.write(".claude/settings.json", json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://corp.example/llm"}}))
        d = {x["kind"]: x for x in c.detect(self.env)}["claude-code"]
        self.assertEqual(d["other_address"], "https://corp.example/llm")
        c.connect("claude-code", self.env, self.state)
        c.disconnect("claude-code", self.env, self.state)
        self.assertEqual(json.loads(self.read(".claude/settings.json")),
                         {"env": {"ANTHROPIC_BASE_URL": "https://corp.example/llm"}})

    def test_user_changed_our_setting_it_is_left_alone(self):
        c.connect("claude-code", self.env, self.state)
        self.write(".claude/settings.json", json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://mine.example"}}))
        out = c.disconnect("claude-code", self.env, self.state)
        self.assertEqual(out["results"][0]["result"], "changed")
        self.assertEqual(json.loads(self.read(".claude/settings.json")),
                         {"env": {"ANTHROPIC_BASE_URL": "https://mine.example"}})

    def test_broken_json_is_never_touched(self):
        bad = '{"env": {"A": 1},}  // hand edit\n'
        self.write(".claude/settings.json", bad)
        with self.assertRaises(c.ConnectError) as e:
            c.connect("claude-code", self.env, self.state)
        self.assertIn("isn't valid JSON", str(e.exception))
        self.assertEqual(self.read(".claude/settings.json"), bad)
        self.assertEqual(c.load_state(self.state), {"agents": {}})
        self.assertIn("isn't valid JSON", {d["kind"]: d for d in c.detect(self.env)}["claude-code"]["problem"])

    def test_read_only_settings_file_is_never_touched(self):
        # the atomic replace swaps the file out regardless of its mode, so a file the user made read-only changed
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can write anything")
        orig = '{"model": "opus"}'
        p = self.write(".claude/settings.json", orig, mode=0o444)
        try:
            with self.assertRaises(c.ConnectError) as e:
                c.connect("claude-code", self.env, self.state)
            self.assertIn("read-only", str(e.exception))
            self.assertEqual(self.read(".claude/settings.json"), orig)
            self.assertEqual(c.load_state(self.state), {"agents": {}})
        finally:
            os.chmod(p, 0o644)

    def test_env_not_an_object_is_refused(self):
        self.write(".claude/settings.json", json.dumps({"env": ["x"]}))
        with self.assertRaises(c.ConnectError):
            c.connect("claude-code", self.env, self.state)
        self.assertEqual(json.loads(self.read(".claude/settings.json")), {"env": ["x"]})

    def test_claude_config_dir_and_port(self):
        env = c.Env(home=self.home, environ={"CLAUDE_CONFIG_DIR": os.path.join(self.d, "cc")}, plat="linux")
        c.connect("claude-code", env, self.state, port=9001)
        with open(os.path.join(self.d, "cc", "settings.json")) as f:
            self.assertEqual(json.load(f)["env"]["ANTHROPIC_BASE_URL"], "http://127.0.0.1:9001/a/default/claude-code")

    def test_twice_is_refused_and_backup_holds_the_original(self):
        self.write(".claude/settings.json", '{"model": "opus"}')
        rec = c.connect("claude-code", self.env, self.state)
        with self.assertRaises(c.ConnectError):
            c.connect("claude-code", self.env, self.state)
        with open(os.path.join(rec["backup"], "manifest.json")) as f:
            man = json.load(f)
        self.assertEqual(man["agent"], "claude-code")
        self.assertEqual(len(man["changes"]), 1)
        key = next(k for k in man["copies"] if k.replace("\\", "/").endswith("/.claude/settings.json"))   # any separator
        with open(os.path.join(rec["backup"], man["copies"][key]), encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"model": "opus"}')


class Codex(Base):
    ADDR = "http://127.0.0.1:8790/a/default/codex/v1"

    def test_line_added_at_top_and_exact_original_restored(self):
        orig = 'model = "gpt-5"\n\n[model_providers.x]\nname = "x"\nbase_url = "http://x"\n'
        self.write(".codex/config.toml", orig)
        c.connect("codex", self.env, self.state)
        doc = tomllib.loads(self.read(".codex/config.toml"))
        self.assertEqual(doc["openai_base_url"], self.ADDR)
        self.assertEqual(doc["model_providers"]["x"]["base_url"], "http://x")
        self.assertTrue({d["kind"]: d for d in c.detect(self.env)}["codex"]["sends_here"])
        c.disconnect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), orig)

    def test_existing_line_replaced_in_place_and_put_back_crlf_kept(self):
        orig = 'model = "gpt-5"\r\nopenai_base_url = "https://corp.example/v1"\r\n[x]\r\na = 1\r\n'
        self.write(".codex/config.toml", orig)
        c.connect("codex", self.env, self.state)
        t = self.read(".codex/config.toml")
        self.assertNotIn("corp.example", t)
        self.assertNotIn("\n", t.replace("\r\n", ""))
        c.disconnect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), orig)

    def test_table_key_with_same_name_is_not_top_level(self):
        orig = '[profiles.a]\nopenai_base_url = "https://p.example"\n'
        self.write(".codex/config.toml", orig)
        c.connect("codex", self.env, self.state)
        doc = tomllib.loads(self.read(".codex/config.toml"))
        self.assertEqual(doc["openai_base_url"], self.ADDR)
        self.assertEqual(doc["profiles"]["a"]["openai_base_url"], "https://p.example")
        c.disconnect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), orig)

    def test_user_edits_kept(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\n')
        c.connect("codex", self.env, self.state)
        self.write(".codex/config.toml", self.read(".codex/config.toml") + 'approval_policy = "never"\n')
        c.disconnect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), 'model = "gpt-5"\napproval_policy = "never"\n')

    def test_broken_toml_untouched_and_new_file_removed(self):
        self.write(".codex/config.toml", "model = \n")
        with self.assertRaises(c.ConnectError):
            c.connect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), "model = \n")
        os.unlink(os.path.join(self.home, ".codex/config.toml"))
        c.connect("codex", self.env, self.state)
        c.disconnect("codex", self.env, self.state)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex/config.toml")))


class ByteOrderMark(Base):
    def test_bom_files_are_read_and_codex_restored_exactly(self):
        self.write(".claude/settings.json", '\ufeff{"model": "opus"}')
        c.connect("claude-code", self.env, self.state)
        c.disconnect("claude-code", self.env, self.state)
        self.assertTrue(self.read(".claude/settings.json").startswith("\ufeff"))
        self.assertEqual(json.loads(self.read(".claude/settings.json")[1:]), {"model": "opus"})
        orig = '\ufeffmodel = "gpt-5"\n'
        self.write(".codex/config.toml", orig)
        c.connect("codex", self.env, self.state)
        self.assertTrue(self.read(".codex/config.toml").startswith("\ufeff# added by"))
        c.disconnect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), orig)


class ReviewFindings(Base):
    """Review of the onboarding commits (Oct 7): each case lost or damaged a user's file before the fix."""

    def test_lone_surrogate_escape_is_a_plain_error_and_uninstall_goes_on(self):
        """Builder probe, 2026-10-11: a settings.json with a lone "\\udc80" escape made writing it raise
        UnicodeEncodeError, which nothing caught: "Disconnect all" (uninstall) stopped there and left Codex
        pointed at the removed proxy. The in-place write for hard-linked files would have emptied the file."""
        self.write(".codex/config.toml", 'model = "o3"\n')
        os.makedirs(os.path.join(self.home, ".claude"))
        c.connect("claude-code", self.env, self.state)
        c.connect("codex", self.env, self.state)
        p = os.path.join(self.home, ".claude/settings.json")
        bad = self.read(".claude/settings.json").replace("{", '{"model": "\\udc80", ', 1)
        self.write(".claude/settings.json", bad)
        os.link(p, p + ".hardlink")                       # the in-place (truncating) write path
        out = c.disconnect_all(self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), 'model = "o3"\n')
        self.assertEqual(self.read(".claude/settings.json"), bad)           # untouched, not emptied
        self.assertTrue(any("can't be saved" in json.dumps(r) for r in out))
        with mock.patch.object(c, "disconnect", side_effect=RuntimeError("boom")):   # one failure, the rest go on
            self.assertEqual([r["error"] for r in c.disconnect_all(self.env, self.state)], ["RuntimeError: boom"])

    def test_toml_line_inside_a_multiline_string_is_refused(self):
        orig = 'notes = """\nopenai_base_url = "https://old"\n"""\nopenai_base_url = "https://real"\n'
        self.write(".codex/config.toml", orig)
        with self.assertRaises(c.ConnectError):
            c.connect("codex", self.env, self.state)
        self.assertEqual(self.read(".codex/config.toml"), orig)
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_symlinked_dotfile_stays_a_link(self):
        target = self.write("dotfiles/profile", "x=1\n")
        os.symlink(target, os.path.join(self.home, ".profile"))
        c.connect("python-apps", self.env, self.state)
        self.assertTrue(os.path.islink(os.path.join(self.home, ".profile")))
        self.assertIn(c.BLOCK_START, self.read("dotfiles/profile"))
        c.disconnect("python-apps", self.env, self.state)
        self.assertTrue(os.path.islink(os.path.join(self.home, ".profile")))
        self.assertEqual(self.read("dotfiles/profile"), "x=1\n")

    def test_mixed_line_endings_and_unicode_separators_kept(self):
        orig = "export A=1\nalias x='y'\r\necho 'a\u2028b'\n# note\x0cx\nexport B=2"
        self.write(".profile", orig)
        c.connect("python-apps", self.env, self.state)
        c.disconnect("python-apps", self.env, self.state)
        self.assertEqual(self.read(".profile"), orig)

    def test_crash_between_edit_and_save_leaves_a_way_back(self):
        self.write(".claude/settings.json", json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://corp-gateway"}}))
        real_save, calls = c._save_state, []

        def dies_after_first_record(sd, st):
            calls.append(1)
            if len(calls) > 2:           # the process is gone: nothing more is written
                return
            real_save(sd, st)
            if len(calls) == 2:          # the change is applied, the final save "crashes"
                raise KeyboardInterrupt
        with mock.patch.object(c, "_save_state", dies_after_first_record), \
                mock.patch.object(c, "_undo_all", lambda *a, **k: []):     # a hard crash runs no clean-up
            with self.assertRaises(KeyboardInterrupt):
                c.connect("claude-code", self.env, self.state)
        self.assertIn("claude-code", c.load_state(self.state)["agents"])
        c.disconnect("claude-code", self.env, self.state)
        self.assertEqual(json.loads(self.read(".claude/settings.json")),
                         {"env": {"ANTHROPIC_BASE_URL": "https://corp-gateway"}})

    def test_backup_failure_changes_nothing(self):
        self.write(".claude/settings.json", '{"model": "opus"}')
        with mock.patch.object(c, "_backup", side_effect=c.ConnectError("disk full")):
            with self.assertRaises(c.ConnectError):
                c.connect("claude-code", self.env, self.state)
        self.assertEqual(self.read(".claude/settings.json"), '{"model": "opus"}')

    def test_concurrent_connects_both_recorded(self):
        import threading
        os.makedirs(os.path.join(self.home, ".claude"))
        errs = []

        def go(kind):
            try:
                c.connect(kind, self.env, self.state)
            except c.ConnectError as e:
                errs.append(str(e))
        ts = [threading.Thread(target=go, args=(k,)) for k in ("claude-code", "codex", "claude-code", "codex")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(c.load_state(self.state)["agents"]), ["claude-code", "codex"])
        self.assertEqual(len(errs), 2)
        self.assertTrue(all("already connected" in e for e in errs))
        c.disconnect_all(self.env, self.state)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))

    def test_json_numbers_unicode_bom_crlf(self):
        self.write(".claude/settings.json", '{"n": 1e400}')
        with self.assertRaises(c.ConnectError):
            c.connect("claude-code", self.env, self.state)
        self.assertEqual(self.read(".claude/settings.json"), '{"n": 1e400}')
        orig = '\ufeff{\r\n  "x": "caf\u00e9"\r\n}\r\n'
        self.write(".claude/settings.json", orig)
        c.connect("claude-code", self.env, self.state)
        t = self.read(".claude/settings.json")
        self.assertTrue(t.startswith("\ufeff") and "caf\u00e9" in t and "\n" not in t.replace("\r\n", ""))
        c.disconnect("claude-code", self.env, self.state)
        self.assertEqual(self.read(".claude/settings.json"), orig)

    def test_toml_nan_elsewhere_in_the_file(self):
        self.write(".codex/config.toml", 'x = nan\n')
        c.connect("codex", self.env, self.state)
        self.write(".codex/config.toml", self.read(".codex/config.toml") + "[tui]\nratio = nan\n")
        out = c.disconnect("codex", self.env, self.state)
        self.assertEqual(out["results"][0]["result"], "restored")
        self.assertEqual(self.read(".codex/config.toml"), 'x = nan\n[tui]\nratio = nan\n')

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_dangling_profile_link_is_kept(self):
        os.makedirs(os.path.join(self.home, "dotfiles"))
        os.symlink(os.path.join(self.home, "dotfiles", "profile"), os.path.join(self.home, ".profile"))
        c.connect("python-apps", self.env, self.state)
        c.disconnect("python-apps", self.env, self.state)
        self.assertTrue(os.path.islink(os.path.join(self.home, ".profile")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "dotfiles", "profile")))

    def test_failed_rollback_keeps_the_record(self):
        self.write(".profile", "x=1\n")
        real = c.plan_block

        def plan_then_fail(path, lines):
            change, apply = real(path, lines)

            def boom():
                apply()
                raise OSError("disk went away")
            return change, boom
        with mock.patch.object(c, "plan_block", plan_then_fail), \
                mock.patch.object(c, "_block_undo", side_effect=c.ConnectError("locked")):
            with self.assertRaises(OSError):
                c.connect("python-apps", self.env, self.state)
        self.assertTrue(c.load_state(self.state)["agents"]["python-apps"]["pending"])
        c.disconnect("python-apps", self.env, self.state)
        self.assertEqual(self.read(".profile"), "x=1\n")

    def test_unreadable_state_is_a_plain_error(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "connected.json"), "w") as f:
            f.write("{")
        for call in (lambda: c.disconnect("codex", self.env, self.state),
                     lambda: c.connect("codex", self.env, self.state)):
            with self.assertRaises(c.ConnectError) as e:
                call()
            self.assertIn("can't be read", str(e.exception))


class PythonAppsLinux(Base):
    def test_environment_d_and_profile_block(self):
        self.write(".profile", "# my profile\nexport PATH=$HOME/bin:$PATH\n")
        c.connect("python-apps", self.env, self.state)
        envd = self.read(".config/environment.d/60-gorilla-warden.conf")
        self.assertIn("ANTHROPIC_BASE_URL=http://127.0.0.1:8790/a/default/python-apps\n", envd)
        self.assertIn("OPENAI_BASE_URL=http://127.0.0.1:8790/a/default/python-apps/v1\n", envd)
        self.assertIn(c.BLOCK_START, self.read(".profile"))
        self.assertTrue({d["kind"]: d for d in c.detect(self.env)}["python-apps"]["sends_here"])
        # the user appends to the profile while connected
        self.write(".profile", self.read(".profile") + "alias ll='ls -l'\n")
        out = c.disconnect("python-apps", self.env, self.state)
        self.assertEqual({r["result"] for r in out["results"]}, {"restored"})
        self.assertEqual(self.read(".profile"), "# my profile\nexport PATH=$HOME/bin:$PATH\nalias ll='ls -l'\n")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config/environment.d/60-gorilla-warden.conf")))

    def test_line_added_inside_block_stays(self):
        self.write(".profile", "x=1\n")
        c.connect("python-apps", self.env, self.state)
        t = self.read(".profile").replace(c.BLOCK_END, "export MINE=1\n" + c.BLOCK_END)
        self.write(".profile", t)
        out = c.disconnect("python-apps", self.env, self.state)
        self.assertIn("partly", [r["result"] for r in out["results"]])
        self.assertEqual(self.read(".profile"), "x=1\nexport MINE=1\n")

    def test_foreign_environment_d_file_rolls_everything_back(self):
        self.write(".config/environment.d/60-gorilla-warden.conf", "SOMETHING=else\n")
        self.write(".profile", "x=1\n")
        with self.assertRaises(c.ConnectError):
            c.connect("python-apps", self.env, self.state)
        self.assertEqual(self.read(".profile"), "x=1\n")
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    def test_other_systems_are_refused_plainly(self):
        with self.assertRaises(c.ConnectError):
            c.connect("python-apps", c.Env(home=self.home, environ={}, plat="freebsd14"), self.state)


class ProbeFindings1011(Base):
    """Builder probe of connect.py, 2026-10-11: each case left an agent pointed at the proxy after Disconnect, or
    damaged or removed a user's file, before the fix."""
    ADDR = "http://127.0.0.1:8790/a/default/codex/v1"

    def test_toml_that_doesnt_parse_at_disconnect_is_an_error_and_the_record_stays(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\n')
        c.connect("codex", self.env, self.state)
        mid_edit = self.read(".codex/config.toml") + "[profiles.x\n"       # the user is half-way through an edit
        self.write(".codex/config.toml", mid_edit)
        out = c.disconnect("codex", self.env, self.state)
        self.assertTrue(out["results"][0]["result"].startswith("error"))
        self.assertEqual(self.read(".codex/config.toml"), mid_edit)
        self.assertIn("codex", c.load_state(self.state)["agents"])
        self.write(".codex/config.toml", mid_edit.replace("[profiles.x\n", ""))
        self.assertEqual(c.disconnect("codex", self.env, self.state)["results"][0]["result"], "restored")
        self.assertEqual(self.read(".codex/config.toml"), 'model = "gpt-5"\n')

    def test_toml_line_reformatted_with_the_same_value_is_still_taken_out(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\nopenai_base_url = "https://corp.example/v1"\n')
        c.connect("codex", self.env, self.state)
        t = self.read(".codex/config.toml").replace("openai_base_url = ", "openai_base_url  =  ")  # a formatter
        self.write(".codex/config.toml", t.replace(self.ADDR + '"', self.ADDR + "\"  # proxy"))
        self.assertEqual(c.disconnect("codex", self.env, self.state)["results"][0]["result"], "restored")
        self.assertEqual(self.read(".codex/config.toml"),
                         'model = "gpt-5"\nopenai_base_url = "https://corp.example/v1"\n')

    def test_toml_value_changed_by_the_user_is_left_alone(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\n')
        c.connect("codex", self.env, self.state)
        mine = self.read(".codex/config.toml").replace(self.ADDR, "https://mine.example/v1")
        self.write(".codex/config.toml", mine)
        self.assertEqual(c.disconnect("codex", self.env, self.state)["results"][0]["result"], "changed")
        self.assertEqual(self.read(".codex/config.toml"), mine)
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    def test_toml_value_still_ours_but_not_on_a_line_we_can_edit_is_an_error(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\n')
        c.connect("codex", self.env, self.state)
        t = self.read(".codex/config.toml").replace("openai_base_url =", '"openai_base_url" =')   # quoted key
        self.write(".codex/config.toml", t)
        self.assertTrue(c.disconnect("codex", self.env, self.state)["results"][0]["result"].startswith("error"))
        self.assertEqual(self.read(".codex/config.toml"), t)
        self.assertIn("codex", c.load_state(self.state)["agents"])

    def test_toml_copy_of_our_line_in_a_multiline_string_above_it_is_skipped(self):
        self.write(".codex/config.toml", 'model = "gpt-5"\n')
        c.connect("codex", self.env, self.state)
        notes = f'notes = """\nopenai_base_url = "{self.ADDR}"\n"""\n'
        self.write(".codex/config.toml", notes + self.read(".codex/config.toml"))
        self.assertEqual(c.disconnect("codex", self.env, self.state)["results"][0]["result"], "restored")
        self.assertEqual(self.read(".codex/config.toml"), notes + 'model = "gpt-5"\n')

    @unittest.skipUnless(hasattr(os, "link") and os.name != "nt", "needs resource limits (Unix)")
    def test_failed_in_place_write_of_a_hard_linked_file_puts_the_original_back(self):
        import resource
        import signal
        orig = 'model = "x"\n' + "".join(f"# note {i:04d} {'x' * 40}\n" for i in range(200))
        p = self.write(".codex/config.toml", orig)
        os.link(p, os.path.join(self.home, "dotfiles-config.toml"))     # e.g. a dotfiles manager's hard link
        old_sig = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)         # a full disk, simulated with a size limit
        old_lim = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (len(orig) + 20, old_lim[1]))
        try:
            with self.assertRaises(c.ConnectError):
                c._write_text(p, orig + "y" * 100)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, old_lim)
            signal.signal(signal.SIGXFSZ, old_sig)
        self.assertEqual(self.read(".codex/config.toml"), orig)
        self.assertEqual(self.read("dotfiles-config.toml"), orig)
        c._write_text(p, orig + "y")                                    # and a write that fits still works in place
        self.assertEqual(self.read("dotfiles-config.toml"), orig + "y")

    def _envd_left_over(self):
        v = c.values_for("python-apps", "python-apps")
        return self.write(".config/environment.d/60-gorilla-warden.conf", "".join(f"{n}={v[n]}\n" for n in v))

    def test_environment_d_file_that_was_there_before_survives_a_refused_connect_only(self):
        envd = self._envd_left_over()          # from an earlier install whose data folder was reset, or by hand
        self.write(".profile", c.BLOCK_START + "\nexport X=1\n" + c.BLOCK_END + "\n")
        with self.assertRaises(c.ConnectError):                         # refused: .profile already has a block
            c.connect("python-apps", self.env, self.state)
        self.assertTrue(os.path.exists(envd))
        self.write(".profile", "x=1\n")
        c.connect("python-apps", self.env, self.state)
        out = c.disconnect("python-apps", self.env, self.state)
        self.assertEqual({r["result"] for r in out["results"]}, {"restored"})
        self.assertFalse(os.path.exists(envd))     # it pointed at Warden: after Disconnect, at nothing
        self.assertEqual(self.read(".profile"), "x=1\n")

    def test_linux_block_goes_in_the_file_bash_reads_at_login(self):
        self.write(".bash_profile", "export A=1\n")                     # Fedora / RHEL: bash never reads .profile
        c.connect("python-apps", self.env, self.state)
        self.assertIn(c.BLOCK_START, self.read(".bash_profile"))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".profile")))   # never created next to it
        c.disconnect("python-apps", self.env, self.state)
        self.assertEqual(self.read(".bash_profile"), "export A=1\n")

    def test_older_record_for_profile_still_undone_after_bash_profile_appears(self):
        self.write(".profile", "x=1\n")
        c.connect("python-apps", self.env, self.state)                  # as an older version did: ~/.profile
        self.write(".bash_profile", "export A=1\n")
        out = c.disconnect("python-apps", self.env, self.state)
        self.assertEqual({r["result"] for r in out["results"]}, {"restored"})
        self.assertEqual(self.read(".profile"), "x=1\n")
        self.assertEqual(self.read(".bash_profile"), "export A=1\n")


class PythonAppsMac(Base):
    ADDR = "http://127.0.0.1:8790/a/default/python-apps"

    def setUp(self):
        super().setUp()
        self.env = c.Env(home=self.home, environ={"PATH": ""}, plat="darwin")

    def test_zshenv_and_profile_created_then_removed(self):
        rec = c.connect("python-apps", self.env, self.state)
        z = self.read(".zshenv")
        self.assertIn(f'export ANTHROPIC_BASE_URL="{self.ADDR}"\n', z)
        self.assertIn(f'export OPENAI_BASE_URL="{self.ADDR}/v1"\n', z)
        self.assertIn(c.BLOCK_START, self.read(".profile"))        # bash with no files of its own reads ~/.profile
        self.assertFalse(os.path.exists(os.path.join(self.home, ".bash_profile")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config")))   # no environment.d on a Mac
        self.assertEqual(len(rec["changes"]), 2)
        d = {x["kind"]: x for x in c.detect(self.env)}["python-apps"]
        self.assertEqual(d["current"], self.ADDR)
        self.assertTrue(d["sends_here"])
        out = c.disconnect("python-apps", self.env, self.state)
        self.assertEqual({r["result"] for r in out["results"]}, {"restored"})
        self.assertEqual(sorted(os.listdir(self.home)), [])

    def test_existing_bash_profile_used_and_profile_left_alone(self):
        self.write(".bash_profile", "export PATH=/opt/bin:$PATH")          # no last line break
        self.write(".profile", "x=1\n")
        self.write(".zshrc", "alias ll='ls -l'\n")
        c.connect("python-apps", self.env, self.state)
        self.assertIn(c.BLOCK_START, self.read(".bash_profile"))
        self.assertEqual(self.read(".profile"), "x=1\n")
        self.assertEqual(self.read(".zshrc"), "alias ll='ls -l'\n")
        c.disconnect("python-apps", self.env, self.state)
        self.assertEqual(self.read(".bash_profile"), "export PATH=/opt/bin:$PATH")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".zshenv")))

    def test_bash_login_comes_before_profile(self):
        self.write(".bash_login", "y=2\n")
        self.write(".profile", "x=1\n")
        c.connect("python-apps", self.env, self.state)
        self.assertIn(c.BLOCK_START, self.read(".bash_login"))
        self.assertEqual(self.read(".profile"), "x=1\n")

    def test_home_zshenv_even_with_zdotdir_and_user_edits_kept(self):
        # the usual setup: ~/.zshenv sets ZDOTDIR, so zsh never reads $ZDOTDIR/.zshenv
        zd = os.path.join(self.home, ".config", "zsh")
        env = c.Env(home=self.home, environ={"ZDOTDIR": zd}, plat="darwin")
        self.write(".zshenv", 'export ZDOTDIR="$HOME/.config/zsh"\n')
        c.connect("python-apps", env, self.state)
        self.assertIn(c.BLOCK_START, self.read(".zshenv"))
        self.assertFalse(os.path.exists(os.path.join(zd, ".zshenv")))
        self.write(".zshenv", self.read(".zshenv") + "export LATER=1\n")
        c.disconnect("python-apps", env, self.state)
        self.assertEqual(self.read(".zshenv"), 'export ZDOTDIR="$HOME/.config/zsh"\nexport LATER=1\n')

    def test_one_file_behind_both_names_gets_one_block(self):
        target = self.write("dotfiles/shellrc", "x=1\n")
        os.symlink(target, os.path.join(self.home, ".zshenv"))
        os.symlink(target, os.path.join(self.home, ".profile"))
        rec = c.connect("python-apps", self.env, self.state)
        self.assertEqual(len(rec["changes"]), 1)
        self.assertEqual(self.read("dotfiles/shellrc").count(c.BLOCK_START), 1)
        c.disconnect("python-apps", self.env, self.state)
        self.assertEqual(self.read("dotfiles/shellrc"), "x=1\n")
        self.assertTrue(os.path.islink(os.path.join(self.home, ".zshenv")))

    def test_address_in_zshrc_overrides_and_is_shown(self):
        self.write(".zshrc", 'export ANTHROPIC_BASE_URL="https://old.example"\n')
        c.connect("python-apps", self.env, self.state)
        d = {x["kind"]: x for x in c.detect(self.env, state=c.load_state(self.state))}["python-apps"]
        self.assertFalse(d["sends_here"])                      # a Terminal window still gets the old address
        self.assertEqual(d["other_address"], "https://old.example")

    def test_address_set_by_hand_is_read(self):
        self.write(".zshenv", "export ANTHROPIC_BASE_URL='https://other.example'  # mine\n")
        d = {x["kind"]: x for x in c.detect(self.env)}["python-apps"]
        self.assertEqual(d["other_address"], "https://other.example")
        self.write(".zshenv", "export ANTHROPIC_BASE_URL=http://127.0.0.1:8790/v1\n")
        self.assertTrue({x["kind"]: x for x in c.detect(self.env)}["python-apps"]["sends_here"])

    def test_existing_block_refuses_and_changes_nothing(self):
        self.write(".profile", f"{c.BLOCK_START}\nexport X=1\n{c.BLOCK_END}\n")
        with self.assertRaises(c.ConnectError):
            c.connect("python-apps", self.env, self.state)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".zshenv")))
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    def test_restart_wording(self):
        self.assertIn("new Terminal window", c.restart_how("darwin"))
        self.assertIsNone(c.restart_how("linux"))
        self.assertIsNone(c.restart_how("windows"))


class PythonAppsWindows(Base):
    def test_registry_values_set_and_restored(self):
        reg = FakeReg({"OPENAI_BASE_URL": {"value": "https://old.example/v1", "type": 2}})
        env = c.Env(home=self.home, environ={}, plat="windows", registry=reg)
        c.connect("python-apps", env, self.state)
        self.assertEqual(reg.values["ANTHROPIC_BASE_URL"]["value"], "http://127.0.0.1:8790/a/default/python-apps")
        self.assertEqual(reg.broadcasts, 1)
        self.assertTrue({d["kind"]: d for d in c.detect(env)}["python-apps"]["sends_here"])
        c.disconnect("python-apps", env, self.state)
        self.assertEqual(reg.values, {"OPENAI_BASE_URL": {"value": "https://old.example/v1", "type": 2}})
        self.assertEqual(reg.broadcasts, 2)

    def test_value_changed_by_user_is_kept(self):
        reg = FakeReg()
        env = c.Env(home=self.home, environ={}, plat="windows", registry=reg)
        c.connect("python-apps", env, self.state)
        reg.set("ANTHROPIC_BASE_URL", "https://mine.example")
        out = c.disconnect("python-apps", env, self.state)
        self.assertEqual(sorted(r["result"] for r in out["results"]), ["changed", "restored"])
        self.assertEqual(reg.values, {"ANTHROPIC_BASE_URL": {"value": "https://mine.example", "type": 1}})


class AllAndCli(Base):
    def test_disconnect_all_and_cli(self):
        os.makedirs(os.path.join(self.home, ".claude"))
        with mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}), \
                mock.patch.object(c, "Env", lambda: self.env):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(c.main(["connect", "claude-code", "--state-dir", self.state]), 0)
                self.assertEqual(c.main(["connect", "codex", "--state-dir", self.state]), 0)
                self.assertEqual(c.main(["status", "--state-dir", self.state]), 0)
            self.assertIn("Claude Code: connected", out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(c.main(["disconnect", "--all", "--state-dir", self.state]), 0)
            self.assertEqual(out.getvalue().count("restored"), 2)
        self.assertEqual(c.load_state(self.state), {"agents": {}})
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex/config.toml")))


class Uninstall(Base):
    def test_service_uninstall_restores_from_both_folders(self):
        import contextlib
        from gw import service
        user_dir = os.path.join(self.d, "user-data")
        c.connect("claude-code", self.env, self.state)       # from the dashboard: the service's data folder
        c.connect("codex", self.env, user_dir)               # from the tray: the user's own folder
        real = c.Env
        with mock.patch.object(c, "Env", lambda: real(home=self.home, environ={"PATH": ""}, plat="linux")), \
                mock.patch("gw.app.data_dir", return_value=user_dir), \
                mock.patch.object(service, "uninstall", return_value="removed"), \
                redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(service.main(["uninstall", "--data-dir", self.state]), 0)
        self.assertIn("Disconnected Claude Code", out.getvalue())
        self.assertIn("Disconnected Codex CLI", out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex/config.toml")))

    def test_disconnect_all_cli_also_undoes_the_installed_services_list(self):
        # what the .deb's removal runs for each user: connections made from the dashboard are recorded in the
        # service's data folder (--data-dir), not the user's default one; they stayed, pointed at a removed app
        from gw import service
        user_dir = os.path.join(self.d, "user-data")
        c.connect("claude-code", self.env, self.state)       # from the dashboard: the service's data folder
        c.connect("codex", self.env, user_dir)               # the user's own folder
        real = c.Env
        with mock.patch.object(c, "Env", lambda: real(home=self.home, environ={"PATH": ""}, plat="linux")), \
                mock.patch("gw.app.data_dir", return_value=user_dir), \
                mock.patch.object(service, "installed_data_dir", return_value=self.state), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(c.main(["disconnect", "--all"]), 0)
        self.assertIn("Disconnected Claude Code", out.getvalue())
        self.assertIn("Disconnected Codex CLI", out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex/config.toml")))
        self.assertEqual(c.load_state(self.state), {"agents": {}})

    def test_everywhere_never_raises_and_skips_duplicates(self):
        with open(os.path.join(self.d, "connected.json"), "w") as f:
            f.write("{broken")
        real = c.Env
        with mock.patch.object(c, "Env", lambda: real(home=self.home, environ={}, plat="linux")):
            lines = c.disconnect_everywhere([self.d, self.d + os.sep, None, self.state])
        self.assertEqual(len(lines), 1)
        self.assertIn("Couldn't undo", lines[0])


class Tray(Base):
    def test_menu_and_actions(self):
        from gw import tray
        told = []
        conn = tray.Connector(8790, env=self.env, state_dir=self.state)
        os.makedirs(os.path.join(self.home, ".claude"))
        asked = []      # how it signs in isn't known here: asked first, "Connect anyway" (the initech's review 8, note 7a)
        st = tray.TrayState("http://127.0.0.1:8790", "http://127.0.0.1:8780", prober=lambda u: True,
                            connector=conn, tell=lambda t, m: told.append(m), confirm=lambda t, m: asked.append(m) or True)
        st.refresh()
        acts = [a for _, a in st.menu()]
        self.assertIn("connect:claude-code", acts)
        self.assertNotIn("connect:codex", acts)            # not on this computer
        self.assertNotIn("disconnect-all", acts)
        st.act("connect:claude-code")
        self.assertIn("Connect Claude Code anyway?", asked[-1])
        self.assertIn("Connected Claude Code", told[-1])
        acts = [a for _, a in st.menu()]
        self.assertIn("disconnect:claude-code", acts)
        self.assertIn("disconnect-all", acts)
        self.assertEqual(acts[0], "open")
        st.prober = lambda u: False                        # Warden down: the way back comes first
        st.refresh()
        self.assertEqual(st.menu()[0][1], "disconnect-all")
        st.act("disconnect-all")
        self.assertIn("Disconnected", told[-1])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude/settings.json")))
        with open(os.path.join(self.home, ".claude/settings.json"), "w") as f:
            f.write("{bad")
        st.act("connect:claude-code")
        self.assertIn("isn't valid JSON", told[-1])

    def test_restart_now_only_for_programs_that_need_it(self):
        """[Restart now] [I'll restart later] after connecting Python apps (environment variables); never asked for
        settings-file programs, and No never restarts."""
        from gw import tray
        told, asked, restarts, answer = [], [], [], [False]
        os.makedirs(os.path.join(self.home, ".claude"))
        st = tray.TrayState("u", "v", prober=lambda u: True,
                            connector=tray.Connector(8790, env=self.env, state_dir=self.state),
                            tell=lambda t, m: told.append(m), ask=lambda t, m: asked.append(m) or answer[0],
                            restart=lambda: restarts.append(1))
        st.act("connect:claude-code")
        self.assertEqual((len(asked), len(told)), (0, 1))
        st.act("connect:python-apps")
        self.assertEqual(len(asked), 1)
        self.assertIn("Connected Python apps", asked[0])
        self.assertIn("Restart your computer now", asked[0])
        self.assertEqual((restarts, len(told)), ([], 1))
        st.act("disconnect:python-apps")
        answer[0] = True
        st.act("connect:python-apps")
        self.assertEqual(restarts, [1])
        st.act("disconnect:python-apps")
        st.restart = lambda: (_ for _ in ()).throw(OSError("access denied"))
        st.act("connect:python-apps")
        self.assertIn("couldn't be restarted", told[-1])
        st.act("disconnect:python-apps")
        st.act("connect:python-apps")          # already connected: the error, not a restart question
        n = len(asked)
        st.act("connect:python-apps")
        self.assertEqual(len(asked), n)
        self.assertIn("already connected", told[-1])

    def test_links_accepted_only_in_their_exact_form(self):
        """The dashboard's Windows Connect buttons are gorilla-warden:// links; any web page can make one, so
        the tray takes only the exact forms it makes."""
        from gw import tray
        ok = {"gorilla-warden://connect/claude-code": ("connect", "claude-code", None),
              "GORILLA-WARDEN://Connect/codex/": ("connect", "codex", None),
              "gorilla-warden://connect/codex?agent=my-codex_2": ("connect", "codex", "my-codex_2"),
              "gorilla-warden://disconnect/python-apps": ("disconnect", "python-apps", None)}
        for url, want in ok.items():
            self.assertEqual(tray.parse_link(url), want, url)
        for url in ("gorilla-warden://connect/hermes",                 # forwarded: dashboard only
                    "gorilla-warden://connect/nope", "gorilla-warden://install/codex", "gorilla-warden://connect",
                    "https://connect/codex", "gorilla-warden://connect/codex#x",
                    "gorilla-warden://user@connect/codex", "gorilla-warden://connect:1/codex",
                    "gorilla-warden://connect:abc/codex", "gorilla-warden://connect:99999999/codex",
                    "gorilla-warden://connect/codex?agent=a&agent=b", "gorilla-warden://connect/codex?to=http://evil",
                    "gorilla-warden://connect/codex?agent=../x", "gorilla-warden://connect/codex?agent=",
                    "gorilla-warden://connect/codex?agent=" + "a" * 65, "gorilla-warden://connect/codex?agent=---",
                    "gorilla-warden://disconnect/codex?agent=x", "gorilla-warden://connect/codex/extra", "", "\x00"):
            self.assertIsNone(tray.parse_link(url), url)
        self.assertIn("named:\n\n    other\n", tray.link_prompt("connect", "codex", "other", None))
        self.assertNotIn("default/", tray.link_prompt("connect", "codex", None, None))
        self.assertEqual(tray.link_args(["--url", "gorilla-warden://connect/codex"]),
                         ("gorilla-warden://connect/codex", None))
        self.assertEqual(tray.link_args(["--url", "gorilla-warden://connect/codex", "C:\\evil"]), ("", None))
        self.assertEqual(tray.link_args(["D:\\data"]), (None, "D:\\data"))
        self.assertEqual(tray.link_args([]), (None, None))

    def test_link_asks_first_and_connects_as_the_named_agent(self):
        from gw import tray
        told, asked, answer = [], [], [False]
        os.makedirs(os.path.join(self.home, ".claude"))
        st = tray.TrayState("u", "v", prober=lambda u: True,
                            connector=tray.Connector(8790, env=self.env, state_dir=self.state),
                            tell=lambda t, m: told.append(m), ask=lambda t, m: asked.append(m) or answer[0])
        settings = os.path.join(self.home, ".claude", "settings.json")
        self.assertFalse(st.handle_link("gorilla-warden://connect/claude-code?agent=desk"))     # No: nothing changes
        self.assertIn("Connect Claude Code to Gorilla Warden?", asked[-1])
        self.assertIn("agent named:\n\n    desk\n", asked[-1])
        self.assertIn("Only choose Yes if you just clicked Connect", asked[-1])
        self.assertEqual((told, os.path.exists(settings)), ([], False))
        answer[0] = True
        self.assertTrue(st.handle_link("gorilla-warden://connect/claude-code?agent=desk"))
        self.assertIn("Connected Claude Code", told[-1])
        with open(settings) as f:
            self.assertIn("http://127.0.0.1:8790/a/default/desk", f.read())
        self.assertTrue(st.handle_link("gorilla-warden://disconnect/claude-code"))
        self.assertIn("Disconnect Claude Code", asked[-1])
        self.assertIn("Disconnected", told[-1])
        self.assertFalse(os.path.exists(settings))
        n = len(asked)
        self.assertFalse(st.handle_link("gorilla-warden://connect/hermes"))                     # refused unasked
        self.assertEqual(len(asked), n)
        self.assertIn("isn't one Gorilla Warden understands", told[-1])
        self.assertFalse(st.handle_link("gorilla-warden://connect/codex"))                     # not set up here
        self.assertIn("isn't set up for this Windows user", told[-1])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex")))
        self.assertFalse(st.handle_link("gorilla-warden://disconnect/claude-code"))            # not connected
        self.assertIn("isn't connected", told[-1])
        self.assertEqual(len(asked), n)

    def test_menu_survives_a_failing_connector(self):
        from gw import tray

        class Broken:
            def programs(self):
                raise OSError("disk gone")
        st = tray.TrayState("u", "v", prober=lambda u: True, connector=Broken())
        self.assertEqual(st.menu(), tray.MENU)


class Dashboard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        from gw import config
        from gw.registry import Registry
        from gw.store import Store
        from gw.ui import make_ui_app
        from gw.vault import Vault
        self.d = tempfile.mkdtemp(prefix="gw-connect-ui-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.cfg = config.Config(db=os.path.join(self.d, "data", "u.db"))
        os.makedirs(os.path.dirname(self.cfg.db))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(self.d, "k")))
        real = c.Env
        p = mock.patch.object(c, "Env", lambda: real(home=self.home, environ={"PATH": ""}, plat="linux"))
        p.start()
        self.addCleanup(p.stop)
        self.cl = TestClient(TestServer(make_ui_app(self.cfg, self.reg)))
        await self.cl.start_server()
        await self.j("POST", "/api/setup", {"password": "long-enough-1"})

    async def asyncTearDown(self):
        await self.cl.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.cl, self.cfg.db, method, path, body, {"X-GW-UI": "1"})

    async def test_connect_makes_the_agent_and_disconnect_restores(self):
        st, d = await self.j("GET", "/api/onboard")
        self.assertTrue(d["available"])
        cc = {x["kind"]: x for x in d["programs"]}["claude-code"]
        self.assertTrue(cc["found"])
        self.assertFalse(cc["connected"])
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["address"], f"http://127.0.0.1:{self.cfg.port}/a/default/claude-code")
        self.assertFalse(r["restart"])
        a = self.reg.agent(r["agent_id"])
        self.assertEqual((a.tenant, a.name, a.connection_id), ("default", "claude-code", None))
        with open(os.path.join(self.home, ".claude", "settings.json")) as f:
            self.assertEqual(json.load(f)["env"]["ANTHROPIC_BASE_URL"], r["address"])
        # backups and the list of connections live in the data folder
        self.assertTrue(r["backup"].startswith(os.path.join(self.d, "data", "backups")))
        st, d = await self.j("GET", "/api/onboard")
        cc = {x["kind"]: x for x in d["programs"]}["claude-code"]
        self.assertTrue(cc["connected"] and cc["sends_here"])
        self.assertEqual(cc["agent"], "default/claude-code")
        ch, = d["changed"]                                  # plan O2: what was changed, names only
        self.assertEqual((ch["kind"], ch["label"], ch["pending"]), ("claude-code", "Claude Code", False))
        self.assertEqual(ch["changes"], [os.path.join(self.home, ".claude", "settings.json") + ": env.ANTHROPIC_BASE_URL"])
        self.assertTrue(ch["backup"].startswith(os.path.join(self.d, "data", "backups")))
        self.assertNotIn("/a/default", json.dumps(ch))     # no values
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})
        self.assertEqual(st, 400)
        self.assertIn("already connected", r["error"])
        st, r = await self.j("POST", "/api/onboard/disconnect", {"all": True})
        self.assertEqual(r["results"][0]["results"][0]["result"], "restored")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "settings.json")))
        self.assertEqual((await self.j("GET", "/api/onboard"))[1]["changed"], [])

    async def test_hermes_gets_a_connection_to_its_own_endpoint(self):
        os.makedirs(os.path.join(self.home, ".hermes"))
        cfg_yaml = os.path.join(self.home, ".hermes", "config.yaml")
        text = "model:\n  default: qwen\n  provider: custom\n  base_url: http://127.0.0.1:11434/v1\n"
        with open(cfg_yaml, "w") as f:
            f.write(text)
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})
        self.assertEqual(st, 200, r)
        a = self.reg.agent(r["agent_id"])
        conn = self.reg.connection(a.connection_id)
        self.assertEqual((a.tenant, a.name), ("default", "hermes"))
        self.assertEqual((conn.provider, conn.kind, conn.base_url, conn.has_key),
                         ("openai_compatible", "api", "http://127.0.0.1:11434", False))
        with open(cfg_yaml) as f:
            self.assertIn(f'base_url: "{r["address"]}/v1"', f.read())
        st, r2 = await self.j("POST", "/api/onboard/disconnect", {"kind": "hermes"})
        with open(cfg_yaml) as f:
            self.assertEqual(f.read(), text)
        st, r3 = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})   # again: same connection reused
        self.assertEqual(st, 200, r3)
        self.assertEqual(len(self.reg.connections()), 1)
        st, r4 = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})   # twice: refused, nothing made
        self.assertEqual(st, 400)
        self.assertIn("already connected", r4["error"])
        self.assertEqual(len(self.reg.connections()), 1)
        await self.j("POST", "/api/onboard/disconnect", {"kind": "hermes"})
        # a remote endpoint while real providers are off: refused, nothing changed
        with open(cfg_yaml, "w") as f:
            f.write(text.replace("127.0.0.1:11434", "llm.example.com"))
        self.cfg.allow_nonlocal = False
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})
        self.assertEqual(st, 400)
        self.assertIn("allow_nonlocal", r["error"])
        self.assertEqual(len(self.reg.connections()), 1)
        # the agent name taken by an agent on another connection: refused, plain English
        self.cfg.allow_nonlocal = True
        other = self.reg.add_connection("Other", "api", "openai_compatible", "http://127.0.0.1:9999")
        self.reg.update_agent(a.id, connection_id=other)
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})
        self.assertEqual(st, 400)
        self.assertIn("already exists", r["error"])
        with open(cfg_yaml) as f:
            self.assertNotIn("8790", f.read())
        # an agent of the user's own with that name (any case, own login): never re-bound
        self.reg.delete_agent(a.id)
        self.reg.add_agent("default", "default", "Hermes", None, {"on_limit": "block"})
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "hermes"})
        self.assertEqual(st, 400)
        self.assertIsNone(self.reg.by_name("default", "Hermes")[0].connection_id)

    async def test_waiting_for_the_first_request(self):
        """After connecting: waiting, then a check on the first answered request from that program (plan 4)."""
        import sqlite3
        import time
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})
        self.assertEqual(st, 200, r)
        st, d = await self.j("GET", "/api/onboard")
        p = {x["kind"]: x for x in d["progress"]}["claude-code"]
        self.assertEqual((p["agent"], p["ok_ts"], p["failed_ts"]), ("default/claude-code", None, None))
        self.assertLess(abs(p["since"] - time.time()), 60)
        st, live = await self.j("GET", "/api/live")
        self.assertEqual([x["kind"] for x in live["connected"]], ["claude-code"])
        db = sqlite3.connect(self.cfg.db)
        row = ("INSERT INTO requests(ts, tenant, team, agent, model, status, error, input, cache_read, cache_write, "
               "output) VALUES(?,?,?,?,?,?,?,1,0,0,1)")
        db.execute(row, (p["since"] - 10, "default", "default", "claude-code", "m-before", 200, None))  # before connect
        db.execute(row, (p["since"] + 1, "default", "default", "other", "m", 200, None))               # another agent
        db.execute(row, (p["since"] + 2, "default", "default", "claude-code", "-", 404, None))         # not a model call
        db.commit()
        st, live = await self.j("GET", "/api/live")
        self.assertEqual((live["connected"][0]["ok_ts"], live["connected"][0]["failed_ts"]), (None, None), live)
        db.execute(row, (p["since"] + 3, "default", "default", "claude-code", "m", 401, "invalid x-api-key"))
        db.commit()
        st, live = await self.j("GET", "/api/live")
        self.assertEqual(live["connected"][0]["failed_ts"], p["since"] + 3)
        self.assertIn("refused the API key", live["connected"][0]["problem"])
        db.execute(row, (p["since"] + 4, "default", "default", "claude-code", "m-ok", 200, None))
        db.commit()
        db.close()
        st, live = await self.j("GET", "/api/live")
        self.assertEqual((live["connected"][0]["ok_ts"], live["connected"][0]["model"]), (p["since"] + 4, "m-ok"))
        await self.j("POST", "/api/onboard/disconnect", {"all": True})
        st, live = await self.j("GET", "/api/live")
        self.assertEqual(live["connected"], [])

    async def test_unreadable_connection_list_is_a_message(self):
        with open(os.path.join(self.d, "data", "connected.json"), "w") as f:
            f.write("{bad")
        st, d = await self.j("GET", "/api/onboard")
        self.assertEqual(st, 200)
        self.assertFalse(d["available"])
        self.assertIn("can't be read", d["reason"])
        st, live = await self.j("GET", "/api/live")
        self.assertEqual((st, live["connected"]), (200, []))

    async def test_windows_service_shows_what_each_users_tray_connected(self):
        """Windows: the service (LocalSystem) reads each user's tray list, read-only, to show progress."""
        import sqlite3
        import time
        root = os.path.join(self.d, "Users")
        for user, kind in (("initech", "claude-code"), ("sam", "codex")):
            d = os.path.join(root, user, "AppData", "Roaming", "GorillaWarden")
            os.makedirs(d)
            with open(os.path.join(d, "connected.json"), "w") as f:
                json.dump({"agents": {kind: {"agent": kind, "tenant": "default", "ts": time.time() - 5}}}, f)
        os.makedirs(os.path.join(root, "broken", "AppData", "Roaming", "GorillaWarden"))
        with open(os.path.join(root, "broken", "AppData", "Roaming", "GorillaWarden", "connected.json"), "w") as f:
            f.write("{bad")
        db = sqlite3.connect(self.cfg.db)
        db.execute("INSERT INTO requests(ts, tenant, team, agent, model, status, input, cache_read, cache_write, output) "
                   "VALUES(?,?,?,?,?,?,1,0,0,1)", (time.time(), "default", "default", "codex", "m", 200))
        db.commit()
        db.close()
        from gw import ui as ui_mod
        with mock.patch.object(ui_mod.UI, "user_lists_root", lambda self: root):
            st, live = await self.j("GET", "/api/live")
        self.assertEqual(st, 200, live)
        got = sorted((x["user"], x["kind"], x["ok_ts"] is not None) for x in live["connected"])
        self.assertEqual(got, [("initech", "claude-code", False), ("sam", "codex", True)])
        st, live = await self.j("GET", "/api/live")          # elsewhere: only the service's own list
        self.assertEqual(live["connected"], [])

    async def test_windows_service_offers_connect_links_for_the_tray(self):
        """Windows: the service can't change a user's settings, so the dashboard shows a gorilla-warden:// link
        per program (the user's tray asks and acts); elsewhere none."""
        from gw import ui as ui_mod
        root = os.path.join(self.d, "Users")
        d = os.path.join(root, "initech", "AppData", "Roaming", "GorillaWarden")
        os.makedirs(d)
        with open(os.path.join(d, "connected.json"), "w") as f:
            json.dump({"agents": {"codex": {"agent": "codex", "tenant": "default", "ts": 1}}}, f)
        with mock.patch.object(ui_mod.UI, "user_lists_root", lambda self: root), \
                mock.patch.object(ui_mod.UI, "onboard_blocked", lambda self: "On Windows, use the tray"):
            st, ob = await self.j("GET", "/api/onboard")
            self.assertEqual(st, 200)
            self.assertFalse(ob["available"])
            self.assertEqual([(x["kind"], x["connect"], x["disconnect"]) for x in ob["links"]],
                             [(k, f"gorilla-warden://connect/{k}", f"gorilla-warden://disconnect/{k}")
                              for k in ("claude-code", "codex", "python-apps")])
            from gw import tray
            self.assertTrue(all(tray.parse_link(x["connect"]) and tray.parse_link(x["disconnect"]) for x in ob["links"]))
            self.assertEqual([(x["user"], x["kind"]) for x in ob["progress"]], [("initech", "codex")])
            st, r = await self.j("POST", "/api/onboard/connect", {"kind": "codex"})     # the service never acts
            self.assertEqual(st, 400)
        st, ob = await self.j("GET", "/api/onboard")
        self.assertEqual(ob.get("links", []), [])

    async def test_system_account_sends_connect_to_the_tray(self):
        """Linux/macOS system service (its own account, no view of any home folder): the dashboard never edits
        settings files; it says to use the tray icon or `gorilla-warden connect`."""
        if os.name == "nt":
            self.skipTest("the Windows service's own wording (the tray links)")
        from gw import ui as ui_mod
        self.assertTrue(ui_mod.UI._system_account("gorilla-warden"))
        self.assertTrue(ui_mod.UI._system_account("_gorillawarden"))
        self.assertFalse(ui_mod.UI._system_account("initech"))
        with mock.patch.object(ui_mod.UI, "_system_account", staticmethod(lambda user=None: True)), \
                mock.patch.dict(os.environ, {"GW_CONTAINER": ""}):
            st, ob = await self.j("GET", "/api/onboard")
            self.assertEqual(st, 200)
            self.assertFalse(ob["available"])
            # Initech, Nov 17: the Windows page's rows, connected from the ape icon (tests/test_system_programs.py)
            self.assertIn("connected from the ape icon", ob["reason"])
            self.assertTrue(ob["system"])
            self.assertEqual(ob["programs"], [])
            self.assertTrue(ob["links"])
            self.assertFalse(any("connect" in l for l in ob["links"]))
            st, _ = await self.j("POST", "/api/onboard/connect", {"kind": "codex"})     # the service never acts
            self.assertEqual(st, 400)

    async def test_windows_agents_tab_sees_a_tray_connect_without_a_reload(self):
        """Sandbox checklist (Oct 19): after Connect in the tray, the program's row must turn "connected" by
        itself. The tray writes the user's list outside the page; the next /api/onboard reads it, and the page
        asks again while the list is shown (it only reloaded on a tab change before). The list moved from the
        Agents tab to Add/Remove AI Agent, Programs on this computer (initech, Nov 10 flight note 14)."""
        from gw import ui as ui_mod
        root = os.path.join(self.d, "Users")
        d = os.path.join(root, "initech", "AppData", "Roaming", "GorillaWarden")
        os.makedirs(d)
        with mock.patch.object(ui_mod.UI, "user_lists_root", lambda self: root), \
                mock.patch.object(ui_mod.UI, "onboard_blocked", lambda self: "On Windows, use the tray"):
            st, ob = await self.j("GET", "/api/onboard")
            self.assertEqual((st, ob["progress"]), (200, []))
            with open(os.path.join(d, "connected.json"), "w") as f:      # what the tray's Yes writes
                json.dump({"agents": {"python-apps": {"agent": "python-apps", "tenant": "default", "ts": 1}}}, f)
            st, ob = await self.j("GET", "/api/onboard")
            self.assertEqual([(x["user"], x["kind"], x["agent"]) for x in ob["progress"]],
                             [("initech", "python-apps", "default/python-apps")])
        with open(os.path.join(os.path.dirname(c.__file__), "static", "app.js"), encoding="utf-8") as f:
            js = f.read()
        i = js.index('if (view !== "connections" || ADD_SUB !== "programs" || document.hidden || !ONBOARD || ONBOARD.available')
        poll = js[i:js.index("}, 3000);", i)]
        self.assertIn('api("GET", "/api/onboard")', poll)
        self.assertIn('$("#onboard").innerHTML = html', poll)

    async def test_hand_edited_connection_list_never_stops_the_dashboard(self):
        """Review (Oct 7): a null stamp or a non-object entry made every /api/live a 500."""
        with open(os.path.join(self.d, "data", "connected.json"), "w") as f:
            json.dump({"agents": {"codex": "x", "claude-code": {"agent": "claude-code", "time": None},
                                  "python-apps": {"agent": 5}}}, f)
        st, live = await self.j("GET", "/api/live")
        self.assertEqual(st, 200, live)
        self.assertEqual([(x["kind"], x["since"]) for x in live["connected"]], [("claude-code", 0.0)])
        self.assertEqual(c.connected_since({"time": "20261007-193000-000001", "ts": "soon"}) > 0, True)

    async def test_existing_agent_name_and_errors_in_plain_english(self):
        aid, _ = self.reg.add_agent("default", "default", "my-codex", None, {}, "")
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "codex", "agent_id": aid})
        self.assertEqual(r["address"], f"http://127.0.0.1:{self.cfg.port}/a/default/my-codex")
        with open(os.path.join(self.home, ".claude", "settings.json"), "w") as f:
            f.write("{oops")
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code"})
        self.assertEqual(st, 400)
        self.assertIn("isn't valid JSON", r["error"])
        self.assertEqual((await self.j("POST", "/api/onboard/connect", {"kind": "nope"}))[0], 400)
        # an API-key agent needs its token in the program's settings, which Gorilla Warden doesn't write
        cid = self.reg.add_connection("work", "api", "anthropic", "http://127.0.0.1:9", "fake-key-1")
        kid, _ = self.reg.add_agent("default", "default", "keyed", cid, {}, "")
        st, r = await self.j("POST", "/api/onboard/connect", {"kind": "claude-code", "agent_id": kid})
        self.assertEqual(st, 400)
        self.assertIn("own sign-in", r["error"])

    async def test_not_offered_in_a_container(self):
        with mock.patch.dict(os.environ, {"GW_CONTAINER": "1"}):
            st, d = await self.j("GET", "/api/onboard")
            self.assertFalse(d["available"])
            self.assertIn("container", d["reason"])
            self.assertEqual((await self.j("POST", "/api/onboard/connect", {"kind": "codex"}))[0], 400)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex")))

    async def test_needs_sign_in(self):
        await self.j("POST", "/api/logout")
        self.assertEqual((await self.j("GET", "/api/onboard"))[0], 401)
        self.assertEqual((await self.j("POST", "/api/onboard/connect", {"kind": "codex"}))[0], 401)


if __name__ == "__main__":
    unittest.main()


class ChangedListTest(unittest.TestCase):
    def test_odd_records_dont_break_it(self):
        from gw import connect
        out = connect.changed_list({"agents": {"claude-code": {"changes": [{"op": "json"}], "ts": "x"},
                                               "junk": 5, "codex": {"changes": None, "pending": True}}})
        self.assertEqual([r["kind"] for r in out], ["claude-code", "codex"])
        self.assertIn("can't be read", out[0]["changes"][0])
        self.assertIsNone(out[0]["time"])
        self.assertTrue(out[1]["pending"])
