# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's VM proof, Nov 18: the move to the system account failed under real root with "The check of the copied
database stopped unexpectedly". As root, gw/sysmove.py _fork_child gives its child RLIMIT_NPROC 0 (no process, and
on Linux no thread either), but reference_db's Store started its writer thread. The other tests run as a normal
user, where that limit is never set; this one runs the move's tests in a Python whose every forked child gets it."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = """
import os, resource, sys, unittest
os.register_at_fork(after_in_child=lambda: resource.setrlimit(resource.RLIMIT_NPROC, (0, 0)))
r = unittest.TextTestRunner(verbosity=0).run(unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:]))
sys.exit(0 if r.wasSuccessful() and r.testsRun >= len(sys.argv) - 1 else 1)
"""
UNDER_LIMIT = ["tests.test_sysmove_confine.ConfinedMoveTest.test_the_move_works_confined",
               "tests.test_sysmove.MoveTest.test_moves_everything_and_keeps_it_working",
               "tests.test_sysmove.MoveTest.test_refusals_change_nothing",
               "tests.test_sysmove_rebuild.PlantedRebuildTest"]


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux: a thread counts against RLIMIT_NPROC")
class MoveUnderTheRootLimitTest(unittest.TestCase):
    def test_the_move_works_with_no_thread_allowed(self):
        r = subprocess.run([sys.executable, "-c", RUN, *UNDER_LIMIT], cwd=ROOT, capture_output=True, text=True,
                           timeout=300, env={**os.environ, "PYTHONPATH": ROOT})
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])

    def test_reference_db_starts_no_thread(self):
        import tempfile
        import threading
        from gw import sysmove
        with tempfile.TemporaryDirectory() as d:
            before = threading.active_count()
            started = []
            real = threading.Thread.start
            try:
                threading.Thread.start = lambda self: (started.append(self.name), real(self))[1]
                sysmove.reference_db(os.path.join(d, "ref.db"))
            finally:
                threading.Thread.start = real
            self.assertEqual(started, [])
            self.assertEqual(threading.active_count(), before)


if __name__ == "__main__":
    unittest.main()
