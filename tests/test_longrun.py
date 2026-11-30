"""Long-running stability: state kept per agent, team or account name must not grow for good."""
import os
import tempfile
import time
import unittest

from gw import config, events
from gw.proxy import Ctx, Engine
from gw.store import Store
from gw.pricing import Usage


class EngineNamesKeptTest(unittest.TestCase):
    def test_agent_named_per_session_does_not_grow_the_engine(self):
        """An agent named per session (X-GW-Agent: session-<n>) kept two estimate entries and an "already let
        through" entry per name in the Engine, in every proxy, for as long as it ran."""
        d = tempfile.mkdtemp()
        st = Store(os.path.join(d, "s.db"))
        self.addCleanup(st.close)
        eng = Engine(config.Config(db=st.path), st)
        n = events.AGENTS_KEPT + 50
        now = time.time()
        msgs = [{"role": "user", "content": "hi"}]
        for i in range(n):
            for later in (False, True):
                body = {"model": "claude-haiku-4-5", "messages": msgs + ([{"role": "assistant", "content": "x"}] if later else [])}
                ctx = Ctx(fmt="anthropic", tenant="initech", team="t", agent=f"s{i}", job="-", stream=False,
                          orig_model="claude-haiku-4-5", now=now, t0=0.0, body=body, orig=body)
                eng._learn(ctx, "claude-haiku-4-5", Usage(1000, 0, 0, 10))
            self.assertIsNone(eng._check_new_agent(ctx))
            if i % 100 == 0:   # an agent seen all along stays known
                ctx.agent = "steady"
                eng._learn(ctx, "claude-haiku-4-5", Usage(1000, 0, 0, 77))
                self.assertIsNone(eng._check_new_agent(ctx))
        self.assertLessEqual(len(eng.learn), 2 * events.AGENTS_KEPT)
        self.assertLessEqual(len(eng._active), events.AGENTS_KEPT)
        self.assertIn("initech/steady#later", eng.learn)
        self.assertIn(("initech", "steady"), eng._active)
        self.assertNotIn("initech/s0#first", eng.learn)


class PruneSeenTest(unittest.TestCase):
    def test_prune_drops_agents_and_account_limits_unused_for_over_30_days(self):
        """agents_seen (a row per agent name ever seen) and account_limits (a row per credential and model; a
        subscription's sign-in token changes every few hours) were never pruned, though only the last 30 days
        are ever read."""
        from gw.store import prune
        d = tempfile.mkdtemp()
        path = os.path.join(d, "s.db")
        st = Store(path)
        now = time.time()
        st.db.execute("INSERT INTO agents_seen VALUES('initech','old','t',?,?)", (now - 90 * 86400, now - 32 * 86400))
        st.db.execute("INSERT INTO agents_seen VALUES('initech','new','t',?,?)", (now - 90 * 86400, now - 29 * 86400))
        st.db.execute("INSERT INTO account_limits VALUES('a1','{}',?)", (now - 32 * 86400,))
        st.db.execute("INSERT INTO account_limits VALUES('a2','{}',?)", (now - 29 * 86400,))
        st.db.commit()
        st.close()
        done = prune(path, 0, now=now)
        self.assertEqual((done["agents_seen"], done["account_limits"]), (1, 1))
        st = Store(path)
        self.addCleanup(st.close)
        self.assertEqual(st.active_counts(now), (1, 1))
        self.assertTrue(st.is_active("initech", "new", now))
        self.assertEqual(st.db.execute("SELECT account FROM account_limits").fetchall(), [("a2",)])


if __name__ == "__main__":
    unittest.main()
