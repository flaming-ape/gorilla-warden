import os
import shutil
import types
import tempfile
import unittest

from gw import connect as c

HERMES = """_config_version: 49
# top comment
model:
  # Default model to use
  default: qwen2.5:7b-instruct

  # Inference provider selection: "custom" = any OpenAI-compatible endpoint
  provider: custom
  base_url: http://127.0.0.1:11434/v1   # local Ollama
  api_key: 'not-a-real-key'
  context_length: 65536

database:
  path: state.db
"""
ADDR = "http://127.0.0.1:8790/a/default/hermes/v1"


class YamlEdit(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-yaml-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.p = os.path.join(self.d, "config.yaml")

    def put(self, text):
        with open(self.p, "w", newline="") as f:
            f.write(text)

    def get(self):
        with open(self.p, newline="") as f:
            return f.read()

    def apply(self, value=ADDR):
        rec, go = c.plan_yaml(self.p, ["model", "base_url"], value)
        go()
        return rec

    def test_reads_flat_section(self):
        self.put(HERMES)
        m = c.read_yaml_section(self.p, "model")
        self.assertEqual(m, {"default": "qwen2.5:7b-instruct", "provider": "custom",
                             "base_url": "http://127.0.0.1:11434/v1", "api_key": "not-a-real-key",
                             "context_length": "65536"})
        self.assertEqual(c.read_yaml_section(self.p, "database"), {"path": "state.db"})
        self.assertIsNone(c.read_yaml_section(self.p, "absent"))

    def test_replace_then_undo_is_byte_for_byte(self):
        for nl in ("\n", "\r\n"):
            self.put(HERMES.replace("\n", nl))
            rec = self.apply()
            self.assertEqual(c.read_yaml_section(self.p, "model")["base_url"], ADDR)
            self.assertIn(f'  base_url: "{ADDR}"{nl}', self.get())
            self.assertIn(f"  {c.COMMENT}{nl}", self.get())
            self.assertEqual(rec["before_line"], "  base_url: http://127.0.0.1:11434/v1   # local Ollama")
            self.assertEqual(c._yaml_undo(rec), "restored")
            self.assertEqual(self.get(), HERMES.replace("\n", nl))

    def test_added_when_missing_then_removed(self):
        text = HERMES.replace("  base_url: http://127.0.0.1:11434/v1   # local Ollama\n", "")
        self.put(text)
        rec = self.apply()
        m = c.read_yaml_section(self.p, "model")
        self.assertEqual(m["base_url"], ADDR)
        self.assertEqual(m["provider"], "custom")
        self.assertEqual(c._yaml_undo(rec), "restored")
        self.assertEqual(self.get(), text)

    def test_user_edits_kept_and_changed_address_left_alone(self):
        self.put(HERMES)
        rec = self.apply()
        self.put(self.get().replace("context_length: 65536", "context_length: 32768") + "extra: 1\n")
        self.assertEqual(c._yaml_undo(rec), "restored")
        self.assertEqual(self.get(), HERMES.replace("context_length: 65536", "context_length: 32768") + "extra: 1\n")
        rec = self.apply()
        self.put(self.get().replace(ADDR, "http://elsewhere:1/v1"))   # the user re-pointed it: theirs now
        before = self.get()
        self.assertEqual(c._yaml_undo(rec), "changed")
        self.assertEqual(self.get(), before)

    def test_shapes_it_does_not_edit_are_refused_untouched(self):
        bad = [
            "model: qwen\n",                                     # string form
            "model:\n  base_url: &a http://x/v1\n",              # anchor
            "model:\n  base_url: |\n    http://x/v1\n",          # block scalar
            "model:\n  extra:\n    nested: 1\n",                 # nesting
            "model:\n  a: 1\n   b: 2\n",                         # odd indent
            "model:\n\tbase_url: http://x/v1\n",                 # tab
            "model:\n  base_url: \"unterminated\n",              # bad quote
            "model:\n  a: 1\nmodel:\n  b: 2\n",                  # twice
            "model:\n  a: 1\n  a: 2\n",                          # key twice
            "model: {base_url: http://x/v1}\n",                  # flow
            "model:\n  base_url: [http://x/v1]\n",               # flow sequence
        ]
        for text in bad:
            self.put(text)
            with self.assertRaises(c.ConnectError, msg=text):
                c.plan_yaml(self.p, ["model", "base_url"], ADDR)
            self.assertEqual(self.get(), text)

    def test_no_section_is_refused(self):
        self.put("database:\n  path: x\n")
        with self.assertRaises(c.ConnectError):
            c.plan_yaml(self.p, ["model", "base_url"], ADDR)

    def test_quoted_values(self):
        self.put("model:\n  a: \"x # y\"  # c\n  b: 'it''s'\n  c: plain # note\n")
        self.assertEqual(c.read_yaml_section(self.p, "model"), {"a": "x # y", "b": "it's", "c": "plain"})

    def test_last_line_without_newline(self):
        self.put("model:\n  base_url: http://old/v1")
        rec = self.apply()
        self.assertEqual(c.read_yaml_section(self.p, "model"), {"base_url": ADDR})
        self.assertEqual(c._yaml_undo(rec), "restored")
        self.assertEqual(self.get(), "model:\n  base_url: http://old/v1")
        self.put("model:")
        rec = self.apply()
        self.assertEqual(c.read_yaml_section(self.p, "model"), {"base_url": ADDR})
        self.assertEqual(c._yaml_undo(rec), "restored")
        self.assertEqual(self.get(), "model:\n")



class Hermes(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-hermes-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        self.state = os.path.join(self.d, "state")
        os.makedirs(os.path.join(self.home, ".hermes"))
        self.p = os.path.join(self.home, ".hermes", "config.yaml")
        self.env = c.Env(home=self.home, environ={"PATH": ""}, plat="linux")

    def put(self, text):
        with open(self.p, "w", newline="") as f:
            f.write(text)

    def found(self):
        return {d["kind"]: d for d in c.detect(self.env, 8790, c.load_state(self.state))}.get("hermes")

    def test_custom_provider_connects_and_disconnect_restores(self):
        self.put(HERMES)
        d = self.found()
        self.assertIsNone(d["problem"])
        self.assertEqual(d["other_address"], "http://127.0.0.1:11434/v1")
        self.assertEqual(c.forward_target("hermes", self.env), "http://127.0.0.1:11434")
        with self.assertRaises(c.ConnectError) as e:        # the CLI / tray can't set up the forwarding
            c.connect("hermes", self.env, self.state)
        self.assertIn("dashboard", str(e.exception))
        with self.assertRaises(c.ConnectError) as e:        # the file changed since the dashboard read it
            c.connect("hermes", self.env, self.state, forward_to="http://127.0.0.1:9/")
        self.assertIn("changed while connecting", str(e.exception))
        rec = c.connect("hermes", self.env, self.state, forward_to="http://127.0.0.1:11434")
        self.assertEqual(rec["address"], "http://127.0.0.1:8790/a/default/hermes")
        self.assertEqual(c.read_yaml_section(self.p, "model")["base_url"], ADDR)
        self.assertEqual(c.describe(rec["changes"][0]), f"{self.p}: model.base_url")
        d = self.found()
        self.assertTrue(d["connected"] and d["sends_here"])
        self.assertIsNone(d["problem"])
        out = c.disconnect("hermes", self.env, self.state)
        self.assertEqual([r["result"] for r in out["results"]], ["restored"])
        with open(self.p, newline="") as f:
            self.assertEqual(f.read(), HERMES)

    def test_setups_it_cannot_connect_say_why(self):
        cases = {
            HERMES.replace("provider: custom", "provider: anthropic"): 'provider "anthropic"',
            HERMES.replace("  provider: custom\n", ""): 'provider "auto"',
            HERMES.replace("  base_url: http://127.0.0.1:11434/v1   # local Ollama\n", ""): "no address",
            HERMES.replace("11434/v1", "11434/api"): "ending in /v1",
            HERMES.replace("  api_key:", "  api_mode: codex_responses\n  api_key:"): "api_mode",
            "model: qwen\n": "doesn't edit",
            HERMES.replace("11434/v1", "8790/v1"): "already sends to Gorilla Warden",
            HERMES.replace("11434/v1", "8790/a/default/hermes/v1"): "already sends to Gorilla Warden",
            HERMES.replace("127.0.0.1:11434", ":pw@127.0.0.1:11434"): "plain address",
            HERMES.replace("127.0.0.1:11434", "${OLLAMA_HOST}"): "plain address",
            HERMES.replace("# local Ollama", "# note\r  api_mode: codex_responses"): "doesn't edit",
            HERMES.replace("model:", "---\nmodel:"): "doesn't edit",
            "database:\n  path: x\n": "isn't set up yet",
        }
        for text, why in cases.items():
            self.put(text)
            d = self.found()
            self.assertIn(why, "already sends to Gorilla Warden" if d["sends_here"] else d["problem"] or "", text)
            with self.assertRaises(c.ConnectError):
                c.connect("hermes", self.env, self.state, forward_to="http://127.0.0.1:11434")
            with open(self.p, newline="") as f:
                self.assertEqual(f.read(), text)

    def test_address_overridden_by_its_environment(self):
        self.put(HERMES)
        env = c.Env(home=self.home, environ={"PATH": "", "CUSTOM_BASE_URL": "http://x/v1"}, plat="linux")
        with self.assertRaises(c.ConnectError) as e:
            c.forward_target("hermes", env)
        self.assertIn("CUSTOM_BASE_URL", str(e.exception))
        dotenv = os.path.join(self.home, ".hermes", ".env")
        with open(dotenv, "w") as f:
            f.write("OPENAI_API_KEY=fake-x\n# CUSTOM_BASE_URL=http://old/v1\nCUSTOM_BASE_URL=\n")
        self.assertEqual(c.forward_target("hermes", self.env), "http://127.0.0.1:11434")   # commented / empty
        with open(dotenv, "a") as f:
            f.write("export CUSTOM_BASE_URL=http://x/v1\n")
        self.assertIn("CUSTOM_BASE_URL", self.found()["problem"])

    def test_token_setup_already_sends_here(self):
        # the crew's setup: provider custom, Warden's root address, a gw- token as api_key
        self.put(HERMES.replace("http://127.0.0.1:11434/v1", "http://127.0.0.1:8790/v1"))
        d = self.found()
        self.assertTrue(d["sends_here"])
        self.assertIsNone(d["problem"])

    def test_hermes_home_and_platforms(self):
        other = os.path.join(self.d, "hh")
        os.makedirs(other)
        with open(os.path.join(other, "config.yaml"), "w") as f:
            f.write(HERMES)
        env = c.Env(home=self.home, environ={"PATH": "", "HERMES_HOME": other}, plat="linux")
        self.assertEqual(c.forward_target("hermes", env), "http://127.0.0.1:11434")
        win = c.Env(home=self.home, environ={"PATH": ""}, plat="windows", registry=types.SimpleNamespace(get=lambda n: None))
        self.assertNotIn("hermes", [d["kind"] for d in c.detect(win)])
        with self.assertRaises(c.ConnectError):
            c.connect("hermes", win, self.state, forward_to="http://127.0.0.1:11434")

    def test_not_installed_is_not_found(self):
        os.rmdir(os.path.join(self.home, ".hermes"))
        d = self.found()
        self.assertFalse(d["found"])
        self.assertIsNone(d["problem"])

if __name__ == "__main__":
    unittest.main()
