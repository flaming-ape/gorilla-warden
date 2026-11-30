# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""On a fresh install the service makes the master key ONCE, before it starts any of its processes (dashboard,
admission, proxies), so they never race to create it (initech, Nov 26: prove it, after a Windows 1,000-agent run whose
harness started the processes itself and hit "can't use the master key file (Permission denied)").

Two places do it, both checked here on a fresh data folder:
  - run_service (the Windows service body): master_key_problem() makes the key before supervise() is called;
  - supervise() (every start that runs the processes: the service, a start from the Start menu or a terminal):
    open_vault() before the first child process is started.
The key is kept in a file here (the OS secure store is switched off for tests); the order is the same for it.

The store is switched off by replacing gw.vault's store lookup, not only by PYTHON_KEYRING_BACKEND: keyring picks its
store once per process, so on GitHub's Mac and Windows, where an earlier test had already picked the real one, the
setting was ignored and the key went to the Keychain / Credential Manager (gate 20261126-2005; reproduced on the
Windows test PC with the store picked first)."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from gw import app, config as config_mod, vault
from gw.vault import key_dir


class _FirstChild(Exception):
    pass


class KeyBeforeChildren(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-keyfirst-")
        self.addCleanup(shutil.rmtree, self.d, True)
        env = {"GW_TEST_KEY_DIR": os.path.join(self.d, "keys"), "GW_NO_DESKTOP_ALERTS": "1",
               "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(vault, "_os_store", return_value=None)       # the OS store, however keyring was set up
        p.start()
        self.addCleanup(p.stop)
        self.ddir = os.path.join(self.d, "data")

    def key_files(self):
        """The master key files (not the lock file beside one), each with a key in it."""
        k = key_dir()
        names = sorted(n for n in os.listdir(k) if n.endswith(".key")) if os.path.isdir(k) else []
        return [n for n in names if os.path.getsize(os.path.join(k, n)) > 0]

    def config_on_free_ports(self) -> str:
        """The default settings with ports nothing else uses: on macOS and Windows supervise() opens the agents' port
        itself before its first child, and a test machine with Gorilla Warden installed already has 8790 (Nov 26)."""
        import socket
        path = app.ensure_config(self.ddir)
        ports = []
        while len(ports) < 2:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                p = s.getsockname()[1]
            with socket.socket() as s2:     # the admission process takes the dashboard's port + 1
                try:
                    s2.bind(("127.0.0.1", p + 1))
                except OSError:
                    continue
            ports.append(p)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        text = text.replace("port = 8790", f"port = {ports[0]}", 1).replace("port = 8780", f"port = {ports[1]}", 1)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def run_service_seen(self, **patches):
        seen = {}

        def fake_supervise(path, cfg, workers, open_browser, stop_event=None, log=None, **kw):
            seen["keys at supervise"] = self.key_files()

        out, err = sys.stdout, sys.stderr
        try:
            with mock.patch.object(app, "port_clash", return_value=None), \
                    mock.patch.object(app, "exposure_problem", return_value=None), \
                    mock.patch.object(app, "busy_ports", return_value=[]), \
                    mock.patch.object(app, "bind_problem", return_value=None), \
                    mock.patch.object(app, "publish"), \
                    mock.patch.object(app, "supervise", side_effect=fake_supervise), \
                    mock.patch.multiple(app, **patches) if patches else mock.patch.object(app, "WORKERS", app.WORKERS):
                self.assertEqual(self.key_files(), [])                 # a fresh install: no key yet
                app.run_service(self.ddir, None)
        finally:
            sys.stdout, sys.stderr = out, err                           # run_service sends print() to its log
        return seen.get("keys at supervise")

    def test_the_service_makes_the_key_before_it_starts_anything(self):
        self.assertEqual(len(self.run_service_seen()), 1)              # made before supervise() ran

    def test_control_without_the_key_step_the_test_sees_no_key(self):
        """The check above can fail: with the key step switched off, supervise() is reached with no key."""
        self.assertEqual(self.run_service_seen(master_key_problem=mock.Mock(return_value=None)), [])

    def test_supervise_makes_the_key_before_its_first_child(self):
        path = self.config_on_free_ports()
        cfg = config_mod.load(path)
        seen = []

        def first_child(*a, **kw):
            seen.append(self.key_files())
            raise _FirstChild()

        self.assertEqual(self.key_files(), [])
        with mock.patch("subprocess.Popen", side_effect=first_child), \
                mock.patch.object(app, "_windows_job", return_value=None):
            with self.assertRaises(_FirstChild):
                app.supervise(path, cfg, 2, False)
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]), 1, seen)                          # the key was there when the first child started

    def test_control_supervise_without_its_key_step(self):
        """The check above can fail: with supervise's own key step switched off, the first child starts with no key."""
        path = self.config_on_free_ports()
        cfg = config_mod.load(path)
        seen = []

        def first_child(*a, **kw):
            seen.append(self.key_files())
            raise _FirstChild()

        with mock.patch("subprocess.Popen", side_effect=first_child), \
                mock.patch.object(app, "_windows_job", return_value=None), \
                mock.patch("gw.vault.open_vault", return_value=None):
            with self.assertRaises(_FirstChild):
                app.supervise(path, cfg, 2, False)
        self.assertEqual(seen, [[]])


if __name__ == "__main__":
    unittest.main()
