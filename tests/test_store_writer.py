# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The request-log writer survives a failed write. Before, any error inside its transaction ended the writer thread:
nothing more was logged (so budgets stopped seeing spend), reservations waited 15 minutes to clear, and flush() and
shutdown hung."""
import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest

from gw.store import Store


def row(agent: str, **kw) -> dict:
    return {"ts": time.time(), "tenant": "initech", "team": "t", "agent": agent, "job": "j", "fmt": "openai", "stream": 0,
            "orig_model": "m", "model": "m", "status": 200, "input": 10, "cache_read": 0, "cache_write": 0,
            "output": 1, "cost_usd": 0.01, "rules": "", "priced": 1, **kw}


class StoreWriterTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "w.db")
        self.st = Store(self.path)
        self.addCleanup(self.st.close)

    def agents(self):
        return [a for a, in sqlite3.connect(self.path).execute("SELECT agent FROM requests ORDER BY id")]

    def flush(self):
        t = threading.Thread(target=self.st.flush, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "flush() hung: the writer thread is gone")

    def test_bad_batch_dropped_and_logging_goes_on(self):
        released = []
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.st.log(row("bad", error={"not": "bindable"}), on_written=released.append)
            self.flush()
        self.assertIn("dropped a row the database refuses", err.getvalue())
        self.assertEqual(len(released), 1)            # a reservation waiting on it is still released
        self.st.log(row("good"))
        self.flush()
        self.assertEqual(self.agents(), ["good"])


if __name__ == "__main__":
    unittest.main()
