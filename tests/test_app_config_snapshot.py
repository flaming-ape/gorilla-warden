"""A process the supervisor restarts (crash, hang) uses the settings the app started with, not a hand edit
made since (probe round 34b): it read the file again, so after an edit it ran with another database, port or
limits than the other processes, and an edit with a typo kept it failing at start (one proxy down for good)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from gw import app, config


class ConfigSnapshotTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.path = os.path.join(d, "gorilla-warden.toml")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(f"[server]\nport = 18001\ndb = {json.dumps(os.path.join(d, 'a.db'))}\n")

    def edit(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_restarted_process_keeps_the_settings_it_started_with(self):
        snap = app.config_snapshot(self.path)
        self.edit("[server]\nport = 18002\n")
        with mock.patch.dict(os.environ, snap):
            self.assertEqual(app.role_config(self.path).port, 18001)
        self.edit("[server]\nport = nope\n")    # a typo saved while running
        with mock.patch.dict(os.environ, snap):
            self.assertEqual(app.role_config(self.path).port, 18001)

    def test_a_settings_file_too_big_for_an_environment_variable_is_read_from_the_file(self):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("#" * app.CONFIG_SNAPSHOT_MAX + "\n")
        snap = app.config_snapshot(self.path)
        self.assertEqual(snap, {"GW_CONFIG_DATA": ""})
        with mock.patch.dict(os.environ, snap):
            self.assertEqual(app.role_config(self.path).port, 18001)

    def test_without_a_snapshot_the_file_is_read(self):
        with mock.patch.dict(os.environ, {"GW_CONFIG_DATA": ""}):
            self.assertEqual(app.role_config(self.path).port, 18001)
            self.edit("[server]\nport = nope\n")
            with self.assertRaises(config.ConfigError):
                app.role_config(self.path)
