# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Reading the master key file right after another process put it in place was refused once on Windows
("Permission denied", a Windows 1,000-agent run on Nov 26 whose two proxies made a new key at the same moment).
Initech, Nov 26: retry briefly (about 2 seconds) and log it whenever a retry happens, so we can see whether it ever fires in
real use. One summary line is logged per read that needed a retry (tries and time), not one per try (initech, Nov 26, after
The fixer's re-check: summary-only is fine).
The refusal is faked here (it couldn't be made to happen again on purpose)."""
import builtins
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

from gw import vault


class KeyReadRetry(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-keyretry-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.path = os.path.join(self.d, "keys", "master.key")
        vault.Vault(self.path, "file")                    # the key, made by "the other process"
        self.real_open = builtins.open

    def refusing(self, times):
        """open() refuses to read the key file `times` times (None: always), as Windows did."""
        left = [times]

        def fake(file, mode="r", *a, **kw):
            if os.path.abspath(str(file)) == os.path.abspath(self.path) and "r" in mode and \
                    (left[0] is None or left[0] > 0):
                if left[0] is not None:
                    left[0] -= 1
                raise PermissionError(13, "Permission denied", str(file))
            return self.real_open(file, mode, *a, **kw)
        return mock.patch("builtins.open", fake)

    def test_a_brief_refusal_is_read_again_and_logged(self):
        err = io.StringIO()
        with self.refusing(3), contextlib.redirect_stderr(err), mock.patch("time.sleep"):
            v = vault.Vault(self.path, "file")              # before the fix: "can't use the master key file"
        self.assertEqual(v.decrypt(v.encrypt("x")), "x")
        log = err.getvalue()
        self.assertIn("master key file", log)
        self.assertIn("read on try 4", log)
        self.assertEqual(log.count("\n"), 1, log)                  # one summary line, not one per try

    def test_no_refusal_logs_nothing(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            vault.Vault(self.path, "file")
        self.assertEqual(err.getvalue(), "")

    def test_a_lasting_refusal_still_stops_after_about_2_seconds(self):
        waited = []
        err = io.StringIO()
        with self.refusing(None), contextlib.redirect_stderr(err), mock.patch("time.sleep", side_effect=waited.append):
            with self.assertRaises(RuntimeError) as e:
                vault.Vault(self.path, "file")
        self.assertIn("can't use the master key file", str(e.exception))
        self.assertIn("Permission denied", str(e.exception))
        self.assertTrue(1.5 <= sum(waited) <= 2.5, sum(waited))
        self.assertIn("still refused", err.getvalue())


class RetryInTheServiceLog(unittest.TestCase):
    """The Windows service makes the key on its first start before any process starts: a retry then is in the
    service's own log (gorilla-warden.log in the data folder)."""

    def test_a_retry_at_the_first_start_is_in_the_service_log(self):
        import sys
        from gw import app
        d = tempfile.mkdtemp(prefix="gw-keyretry-svc-")
        self.addCleanup(shutil.rmtree, d, True)
        ddir = os.path.join(d, "data")
        env = {"GW_TEST_KEY_DIR": os.path.join(d, "keys"), "GW_NO_DESKTOP_ALERTS": "1",
               "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"}
        real_open, left = builtins.open, [2]

        def fake(file, mode="r", *a, **kw):
            if str(file).endswith(".key") and mode == "rb" and left[0] > 0:
                left[0] -= 1
                raise PermissionError(13, "Permission denied", str(file))
            return real_open(file, mode, *a, **kw)

        out, err = sys.stdout, sys.stderr
        try:
            # the OS store off however keyring was set up: keyring picks its store once per process, so the setting
            # in env alone was ignored on GitHub's Mac and Windows after an earlier test (gate 20261126-2005)
            with mock.patch.dict(os.environ, env), mock.patch.object(vault, "_os_store", return_value=None), \
                    mock.patch("builtins.open", fake), mock.patch("time.sleep"), \
                    mock.patch.object(app, "port_clash", return_value=None), \
                    mock.patch.object(app, "exposure_problem", return_value=None), \
                    mock.patch.object(app, "busy_ports", return_value=[]), \
                    mock.patch.object(app, "bind_problem", return_value=None), \
                    mock.patch.object(app, "publish"), mock.patch.object(app, "supervise"):
                app.run_service(ddir, None)
        finally:
            sys.stdout, sys.stderr = out, err
        self.assertEqual(left[0], 0, "the key read wasn't refused: the test didn't run its case")
        with real_open(os.path.join(ddir, app.SERVICE_LOG), encoding="utf-8") as f:
            self.assertIn("was refused for a moment (Permission denied) and was read on try 3", f.read())


if __name__ == "__main__":
    unittest.main()
