# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A role process whose supervisor was killed outright (kill -9, OOM killer) stops by itself (exit_with_parent),
even when its SIGTERM does nothing (a blocked event loop never runs aiohttp's handler). Such an orphan used to
keep the shared port forever: the next start refused with "already running" and nothing restarted it."""
import os
import signal
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r"""
import os, signal, time
import gw.app
gw.app.ORPHAN_KILL_S = 1.0
signal.signal(signal.SIGTERM, lambda *a: None)    # stands in for a loop too blocked to shut down
gw.app.exit_with_parent()
print("ready", flush=True)
time.sleep(60)
"""

# the supervisor stand-in: starts the role process with its own pid, then waits to be killed
MIDDLE = r"""
import os, subprocess, sys, time
p = subprocess.Popen([sys.executable, "-c", sys.argv[1]], env={**os.environ, "GW_SUPERVISOR_PID": str(os.getpid())},
                     stdout=subprocess.PIPE, text=True)
print(p.pid, p.stdout.readline().strip(), flush=True)
time.sleep(60)
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:     # a zombie not reaped yet has exited
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


@unittest.skipIf(os.name == "nt", "Windows ties role processes to the supervisor with a job object instead")
class OrphanExits(unittest.TestCase):
    def test_orphan_that_ignores_sigterm_still_exits(self):
        env = {**os.environ, "PYTHONPATH": ROOT}
        env.pop("GW_SUPERVISOR_PID", None)
        mid = subprocess.Popen([sys.executable, "-c", MIDDLE, CHILD], env=env, cwd=ROOT, stdout=subprocess.PIPE, text=True)
        self.addCleanup(mid.stdout.close)
        self.addCleanup(lambda: mid.poll() is None and (mid.kill(), mid.wait()))
        pid_s, ready = mid.stdout.readline().split()
        child = int(pid_s)
        self.addCleanup(lambda: alive(child) and os.kill(child, signal.SIGKILL))
        self.assertEqual(ready, "ready")
        mid.kill()
        mid.wait()
        end = time.monotonic() + 10      # 1 s to notice + 1 s grace; it used to live on (60 s here, forever in use)
        while alive(child) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(alive(child), "orphaned role process still running")


if __name__ == "__main__":
    unittest.main()
