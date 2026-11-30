# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Warden raises its own open-file limit at start (gw/httpserver.raise_open_file_limit). Each request in flight holds
two sockets in a proxy process; macOS starts programs at 256 open files and systemd services at 1,024. 1,000 agents
on Warden started at 256: 397 of ~8,100 requests failed (502), p99 78 s; with the raise: 0 of 14,969 (Nov 21,
evidence 20261121-094009 / -094231)."""
import os
import subprocess
import sys
import unittest
from unittest import mock

from gw import httpserver

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INF = -1    # stands in for resource.RLIM_INFINITY


class FakeResource:
    RLIMIT_NOFILE = 7
    RLIM_INFINITY = INF

    def __init__(self, soft, hard, refuse_above=None):
        self.limit = (soft, hard)
        self.refuse_above = refuse_above     # macOS: a soft limit above kern.maxfilesperproc is EINVAL
        self.calls = []

    def getrlimit(self, which):
        assert which == self.RLIMIT_NOFILE
        return self.limit

    def setrlimit(self, which, value):
        assert which == self.RLIMIT_NOFILE
        self.calls.append(value)
        if self.refuse_above is not None and value[0] > self.refuse_above:
            raise ValueError("current limit exceeds maximum limit")
        self.limit = value


def run_with(res):
    with mock.patch.dict(sys.modules, {"resource": res}):
        return httpserver.raise_open_file_limit()


class RaiseOpenFileLimit(unittest.TestCase):
    def test_mac_default_hard_unlimited(self):
        res = FakeResource(256, INF)
        self.assertEqual(run_with(res), (256, 65536))
        self.assertEqual(res.limit, (65536, INF))       # the hard limit is left as it was

    def test_mac_refuses_above_maxfilesperproc_falls_back_to_open_max(self):
        res = FakeResource(256, INF, refuse_above=10240)
        self.assertEqual(run_with(res), (256, 10240))
        self.assertEqual(res.calls, [(65536, INF), (10240, INF)])

    def test_systemd_service(self):
        res = FakeResource(1024, 524288)
        self.assertEqual(run_with(res), (1024, 65536))

    def test_never_above_hard(self):
        res = FakeResource(256, 4096)
        self.assertEqual(run_with(res), (256, 4096))
        self.assertEqual(res.limit, (4096, 4096))

    def test_never_lowered(self):
        for soft, hard in ((524288, 524288), (65536, INF), (INF, INF), (4096, 4096)):
            res = FakeResource(soft, hard)
            self.assertIsNone(run_with(res), (soft, hard))
            self.assertEqual(res.calls, [])
            self.assertEqual(res.limit, (soft, hard))

    def test_everything_refused_leaves_it(self):
        res = FakeResource(256, INF, refuse_above=300)
        self.assertIsNone(run_with(res))
        self.assertEqual(res.limit, (256, INF))

    def test_windows_has_no_resource_module(self):
        with mock.patch.dict(sys.modules, {"resource": None}):     # import resource -> ImportError
            self.assertIsNone(httpserver.raise_open_file_limit())

    def test_entry_points_call_it(self):
        import inspect
        from gw import app, proxy
        for mod in (app, proxy):
            src = inspect.getsource(mod.main)
            self.assertIn("httpserver.raise_open_file_limit()", src, mod.__name__)
        # in gw.app before the role processes, the single-process mode or the Windows service start
        src = inspect.getsource(app.main)
        at = src.index("httpserver.raise_open_file_limit()")
        for later in ("winservice.dispatch", "run_proxy(", "supervise(", "asyncio.run(serve("):
            self.assertLess(at, src.index(later), later)


@unittest.skipIf(os.name == "nt", "Windows: no open-file limit for sockets")
class RealProcess(unittest.TestCase):
    def test_real_limit_raised_and_inherited(self):
        """A real process started at 256 (as on macOS) raises its own limit, and a child it starts has it too."""
        code = ("import resource, subprocess, sys\n"
                "from gw import httpserver\n"
                "print(httpserver.raise_open_file_limit())\n"
                "child = subprocess.run([sys.executable, '-c', 'import resource; "
                "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])'], capture_output=True, text=True)\n"
                "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0], child.stdout.strip())\n")

        def start_at_256():
            import resource
            hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
            resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))

        import resource
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**os.environ, "PYTHONPATH": ROOT},
                             preexec_fn=start_at_256, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        first, second = out.stdout.strip().split("\n")
        mine, childs = (int(x) for x in second.split())
        expect = 65536 if hard == resource.RLIM_INFINITY else min(65536, hard)
        if sys.platform == "darwin":
            self.assertGreaterEqual(mine, min(expect, httpserver.OPEN_FILES_MAC_CAP))
        else:
            self.assertEqual(mine, expect)
        self.assertEqual(first, f"(256, {mine})")
        self.assertEqual(childs, mine)


if __name__ == "__main__":
    unittest.main()
