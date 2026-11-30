# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
""".githooks/pre-push: a push carrying a commit by an address that isn't one of the project's public ones is
refused (no personal address in a public commit); company and GitHub noreply addresses pass."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(ROOT, ".githooks")
CO = ("Flaming Ape LLC", "noreply@flamingape.ai")


@unittest.skipUnless(shutil.which("git") and shutil.which("sh"), "needs git and sh")
class IdentityHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.remote = os.path.join(self.tmp, "remote.git")
        self.git(["init", "-q", "--bare", "-b", "main", self.remote], self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        self.git(["init", "-q", "-b", "main", self.repo], self.tmp)
        self.git(["config", "core.hooksPath", HOOKS.replace("\\", "/")])
        self.git(["remote", "add", "origin", self.remote])
        self.n = 0

    def git(self, args, cwd=None, env=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True, text=True,
                              env={**self.env, **(env or {})})

    def commit(self, author=CO, committer=CO):
        self.n += 1
        with open(os.path.join(self.repo, f"f{self.n}"), "w", encoding="utf-8") as fh:
            fh.write(str(self.n))
        self.git(["add", "-A"])
        r = self.git(["commit", "-qm", f"c{self.n}"], env={
            "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
            "GIT_COMMITTER_NAME": committer[0], "GIT_COMMITTER_EMAIL": committer[1]})
        self.assertEqual(r.returncode, 0, r.stderr)

    def push(self, *args):
        return self.git(["push", "-q", "origin", *args])

    def test_company_and_noreply_pass(self):
        self.commit()
        self.commit(author=("Ana", "12345+ana@users.noreply.github.com"), committer=("GitHub", "noreply@github.com"))
        r = self.push("main")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_personal_author_refused(self):
        self.commit()
        self.commit(author=("Me", "me@personal.example"))
        r = self.push("main")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("me@personal.example", r.stderr)
        self.assertIn("refused", r.stderr)
        self.assertEqual(self.git(["ls-remote", self.remote]).stdout.strip(), "")       # nothing landed

    def test_personal_committer_refused(self):
        self.commit(committer=("Me", "me@personal.example"))
        self.assertNotEqual(self.push("main").returncode, 0)

    def test_only_new_commits_checked(self):
        self.commit(author=("Old", "old@personal.example"))
        self.assertEqual(self.push("--no-verify", "main").returncode, 0)      # already public: not ours to block
        self.commit()
        r = self.push("main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.git(["switch", "-q", "-c", "topic"])                            # a new branch: only what no remote has
        self.commit()
        r = self.push("topic")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.commit(author=("Me", "me@personal.example"))
        self.assertNotEqual(self.push("topic").returncode, 0)

    def test_deletion_passes(self):
        self.commit()
        self.assertEqual(self.push("main", "main:gone").returncode, 0)
        r = self.push(":gone")
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
