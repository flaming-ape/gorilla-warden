# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A start whose ports are taken (usually: Gorilla Warden already running) stops with a plain message
instead of joining the running copy's shared port and crash-looping its dashboard."""
import os
import socket
import subprocess
import sys
import tempfile
import errno
import unittest
from unittest import mock

from gw import app, config as config_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_ports(n: int) -> list[int]:
    """n different free ports: all held open while picking, so the OS can't hand out the same one twice
    (CI #118: proxy and dashboard both got 48575, and the clash check answered instead of the busy-port one)."""
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


class BusyPorts(unittest.TestCase):
    def setUp(self):
        self.cfg = config_mod.Config()
        self.cfg.port, self.cfg.ui_port, self.cfg.admission_port = free_ports(3)

    def test_free_ports_pass(self):
        self.assertEqual(app.busy_ports(self.cfg, 2), [])

    def test_listening_port_is_reported(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.cfg.port))
            s.listen()
            self.assertEqual(app.busy_ports(self.cfg, 2), [self.cfg.port])

    def test_ports_that_clash_with_each_other(self):
        self.cfg.admission_port = None
        self.cfg.ui_port = self.cfg.port - 1           # internal admission port = ui + 1 = the proxy's
        msg = app.port_clash(self.cfg, 2, "gw.toml")     # every system, Windows too since Nov 23 (2 proxies)
        self.assertIn(f"proxy port and the internal admission port are both {self.cfg.port}", msg)
        self.assertIsNone(app.port_clash(self.cfg, 1, "gw.toml"))      # one process: no admission port
        self.cfg.ui_port = self.cfg.port
        self.assertIn("proxy port and the dashboard port", app.port_clash(self.cfg, 1, "gw.toml"))

    def test_busy_internal_port_is_explained(self):
        self.cfg.admission_port = None
        self.assertIn("internal; the dashboard port + 1", app.busy_message([self.cfg.ui_port + 1], self.cfg, "x"))

    def test_start_stops_with_plain_message(self):
        home = tempfile.mkdtemp(prefix="gw-busy-")
        path = os.path.join(home, "gw.toml")
        with open(path, "w") as f:
            f.write(f'[server]\nport = {self.cfg.port}\ndb = "{home}/gw.db"\nkey_path = "{home}/master.key"\n'
                    f'[ui]\nport = {self.cfg.ui_port}\n'      # admission: a free port, not the default ui_port + 1
                    f'[admission]\nport = {self.cfg.admission_port}\n'.replace("\\", "/"))
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.cfg.ui_port))
            s.listen()
            r = subprocess.run([sys.executable, "-m", "gw.app", "--config", path, "--no-browser"], cwd=ROOT,
                               capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"port {self.cfg.ui_port} is already in use", r.stderr)
        self.assertIn("probably already running", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_windows_service_body_fails_with_plain_message(self):
        ddir = tempfile.mkdtemp(prefix="gw-busy-svc-")
        with open(os.path.join(ddir, "gorilla-warden.toml"), "w") as f:
            f.write(f'[server]\nport = {self.cfg.port}\ndb = "{ddir}/gw.db"\nkey_path = "{ddir}/master.key"\n'
                    f'[ui]\nport = {self.cfg.ui_port}\n'
                    # the service runs 2 proxies (every system since Nov 23), so it checks the internal admission
                    # port too: one picked free with the others, not dashboard + 1 (some other test's port at times)
                    f'[admission]\nport = {self.cfg.admission_port}\n'.replace("\\", "/"))
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.cfg.port))
            s.listen()
            with self.assertRaisesRegex(RuntimeError, f"port {self.cfg.port} is already in use"):
                app.run_service(ddir, stop_event=None)

    def bind_raising(self, err):
        def bind(addr):
            if addr[1] == self.cfg.port:
                raise err
        return mock.patch.object(socket.socket, "bind", side_effect=bind)

    def test_other_bind_failures_are_not_called_busy(self):
        # each was "port ... already in use, Gorilla Warden is probably already running"
        free = self.cfg.port
        unknown = "isn't a name or address this computer knows"
        cases = [(lambda e: mock.patch.object(socket, "getaddrinfo", side_effect=e),
                  [(socket.gaierror(-2, "Name or service not known"), unknown),
                   (UnicodeError("label too long"), unknown),
                   (TypeError("encoding of hostname failed"), unknown)]),
                 (self.bind_raising,
                  [(OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"), "isn't an address of this computer"),
                   (OSError(errno.ENOBUFS, "No buffer space available"), "No buffer space available")])]
        if os.name != "nt":
            cases.append((self.bind_raising, [(OSError(errno.EACCES, "Permission denied"),
                                               "ports below 1024 need administrator rights")]))
        for patcher, errs in cases:
            for err, want in errs:
                self.cfg.port = 80 if "1024" in want else free
                with self.subTest(err=err), patcher(err):
                    self.assertEqual(app.busy_ports(self.cfg, 2), [])
                    msg = app.bind_problem(self.cfg, 2, "gw.toml")
                    self.assertIn(want, msg)
                    self.assertIn(f"{self.cfg.host}:{self.cfg.port} ([server] host and port in gw.toml)", msg)
        self.cfg.port = free
        with self.bind_raising(OSError(errno.EADDRINUSE, "Address already in use")):
            self.assertEqual(app.busy_ports(self.cfg, 2), [self.cfg.port])
            self.assertIsNone(app.bind_problem(self.cfg, 2, "gw.toml"))
        self.assertIsNone(app.bind_problem(self.cfg, 2, "gw.toml"))

    def test_name_with_only_an_ipv6_address(self):
        # was checked with an IPv4 socket and refused, though the server (asyncio) binds what the name resolves to
        try:
            with socket.socket(socket.AF_INET6) as s:
                s.bind(("::1", 0))
        except OSError:
            self.skipTest("no IPv6 loopback on this machine")
        self.cfg.host = "v6.only.test"
        v6 = lambda host, port, *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]
        with mock.patch.object(socket, "getaddrinfo", side_effect=v6):
            self.assertEqual(app.busy_ports(self.cfg, 2), [])
            self.assertIsNone(app.bind_problem(self.cfg, 2, "gw.toml"))
            with socket.socket(socket.AF_INET6) as s:      # and in use there is still in use
                s.bind(("::1", self.cfg.port))
                s.listen()
                self.assertEqual(app.busy_ports(self.cfg, 2), [self.cfg.port])

    def test_access_denied_on_windows_is_a_reserved_port(self):
        # Windows answers a port it reserved (Hyper-V, WSL), or one held for exclusive use, with 10013; a running
        # Gorilla Warden gives 10048, so "probably already running" would send the user the wrong way
        e = OSError(10013, "An attempt was made to access a socket in a way forbidden by its access permissions")
        with self.bind_raising(e):
            self.assertEqual(app.busy_ports(self.cfg, 2), [])
            msg = app.bind_problem(self.cfg, 2, "gw.toml")
            if os.name == "nt":
                self.assertIn(f"Windows has reserved port {self.cfg.port}", msg)
                self.assertIn("excludedportrange", msg)
            else:
                self.assertIn("An attempt was made", msg)
        with mock.patch.object(app.os, "name", "nt"):        # the check itself, here too
            self.assertTrue(app._win_denied(e))
            self.assertFalse(app._win_denied(OSError(10048, "in use")))

    def test_start_with_unknown_host_says_so(self):
        home = tempfile.mkdtemp(prefix="gw-badhost-")
        path = os.path.join(home, "gw.toml")
        # not ASCII and a label too long for idna: Python can't encode it, so no resolver is asked, on any OS (an
        # ASCII name goes to the system resolver, which may send a query). Was a traceback (TypeError)
        host = "é" + "a" * 64 + ".example"
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'[server]\nhost = "{host}"\nport = {self.cfg.port}\ndb = "{home}/gw.db"\n'
                    f'key_path = "{home}/master.key"\n[ui]\nport = {self.cfg.ui_port}\n'
                    f'[admission]\nport = {self.cfg.admission_port}\n'.replace("\\", "/"))
        r = subprocess.run([sys.executable, "-m", "gw.app", "--config", path, "--no-browser"], cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't a name or address this computer knows", r.stderr)
        self.assertNotIn("already in use", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
