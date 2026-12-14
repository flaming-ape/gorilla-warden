# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""1.1 #22 (initech, Dec 2): Google-format requests without a connection went to the test stand-in's 127.0.0.1:8791,
because the shipped settings file named real addresses for anthropic and openai only. New installs now get
Google's real address, and so does a settings file written by an earlier version (allow_nonlocal = true, a real
anthropic or openai address, no google line). A test file pointing the other formats at a local stand-in keeps
the local default, so no test traffic goes to Google."""
import os
import unittest

from gw import app, config

GOOGLE = "https://generativelanguage.googleapis.com"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# the [upstreams] section every settings file written by 0.6.x and 0.7.0 has
OLD_SHIPPED = b'[upstreams]\nanthropic = "https://api.anthropic.com"\nopenai = "https://api.openai.com"\n' \
              b'allow_nonlocal = true\n'


def load(text: bytes):
    return config.load("gw.toml", data=text)   # the name only labels errors; data is the content


class GoogleDefaultTest(unittest.TestCase):
    def test_new_install_file_names_google(self):
        for text in (app.DEFAULT_CONFIG, app.default_config()):
            filled = text.format(db="gw.db", key="master.key")
            self.assertIn(f'google = "{GOOGLE}"', filled)
            self.assertEqual(load(filled.encode()).upstreams,
                             {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
                              "google": GOOGLE})

    def test_docker_file_names_google(self):
        with open(os.path.join(ROOT, "packaging", "docker", "gorilla-warden.toml"), "rb") as f:
            self.assertEqual(load(f.read()).upstreams["google"], GOOGLE)

    def test_file_from_an_earlier_version_gets_google(self):
        self.assertEqual(load(OLD_SHIPPED).upstreams["google"], GOOGLE)
        # only one real address (the other a stand-in or left out), a trailing "/": still a real-provider file
        for up in (b'anthropic = "https://api.anthropic.com/"\n',
                   b'openai = "https://api.openai.com"\nanthropic = "http://127.0.0.1:8791"\n'):
            self.assertEqual(load(b"[upstreams]\n" + up + b"allow_nonlocal = true\n").upstreams["google"], GOOGLE)

    def test_own_google_line_is_kept(self):
        own = OLD_SHIPPED + b'google = "http://127.0.0.1:9999"\n'
        self.assertEqual(load(own).upstreams["google"], "http://127.0.0.1:9999")

    def test_test_files_keep_the_local_stand_in(self):
        for text in (b"",                                                   # no [upstreams] at all
                     b'[upstreams]\nanthropic = "http://127.0.0.1:8791"\nopenai = "http://127.0.0.1:8791"\n'
                     b'allow_nonlocal = true\n',                           # stand-in, nonlocal allowed
                     b'[upstreams]\nanthropic = "http://127.0.0.1:8791"\n',
                     b'[upstreams]\nallow_nonlocal = true\n'):               # no real address named
            self.assertEqual(load(text).upstreams["google"], "http://127.0.0.1:8791", text)


if __name__ == "__main__":
    unittest.main()
