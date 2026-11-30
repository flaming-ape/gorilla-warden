# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""packaging/make_zip.py: what goes in the zip, and with which file modes."""
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import make_zip  # noqa: E402


class ZipModes(unittest.TestCase):
    def test_modes_do_not_follow_the_build_machine(self):
        # a source tree as a umask of 000 leaves it: everything writable by all
        tmp = tempfile.mkdtemp(prefix="gw-zip-")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "src")
        shutil.copytree(os.path.join(ROOT, "gw"), os.path.join(src, "gw"),
                        ignore=shutil.ignore_patterns("__pycache__", "_build_flags.py"))
        shutil.copytree(os.path.join(ROOT, "packaging"), os.path.join(src, "packaging"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        for f in ("LICENSE", "NOTICE", "EULA.txt"):
            shutil.copy(os.path.join(ROOT, f), src)
        for d, _, fs in os.walk(src):
            for f in fs:
                os.chmod(os.path.join(d, f), 0o777 if f.endswith(".sh") else 0o666)
        out = os.path.join(tmp, "gw.zip")
        with mock.patch.object(make_zip, "ROOT", src):
            make_zip.write_zip(out, "gorilla-warden-x")
        with zipfile.ZipFile(out) as z:
            modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in z.infolist()}
        self.assertIn("gorilla-warden-x/gw/proxy.py", modes)
        self.assertIn("gorilla-warden-x/LICENSE", modes)
        self.assertIn("gorilla-warden-x/EULA.txt", modes)              # audit HAL-012
        bad = {n: oct(m) for n, m in modes.items() if m & 0o022}
        self.assertEqual(bad, {})
        self.assertEqual(modes["gorilla-warden-x/install.sh"], 0o755)
        self.assertEqual(modes["gorilla-warden-x/gw/proxy.py"], 0o644)


class DockerNoSubscriptions(unittest.TestCase):
    """The Dockerfile's GW_NO_SUBSCRIPTIONS argument writes the same flag file as build_bundle.py --no-subscriptions,
    and nothing without it."""

    def _run_line(self):
        with open(os.path.join(ROOT, "Dockerfile")) as f:
            text = f.read().replace("\\\n", " ")
        runs = [ln for ln in text.splitlines() if ln.startswith("RUN ") and "GW_NO_SUBSCRIPTIONS" in ln]
        self.assertEqual(len(runs), 1)
        return runs[0][4:]

    @unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
    def test_build_arg_writes_the_flag_file(self):
        import subprocess
        line = self._run_line()
        for value, want in (("1", make_zip.BUILD_FLAGS_NO_SUBS), ("", None)):
            with tempfile.TemporaryDirectory() as tmp:
                os.makedirs(os.path.join(tmp, "gw"))
                env = dict(os.environ, GW_NO_SUBSCRIPTIONS=value)
                # Relative path, run from the temp folder: a Windows path's backslashes would be eaten by sh.
                subprocess.run(["sh", "-c", line.replace("/app/gw", "gw")], env=env, cwd=tmp, check=True)
                path = os.path.join(tmp, "gw", "_build_flags.py")
                if want is None:
                    self.assertFalse(os.path.exists(path))
                else:
                    with open(path) as f:
                        self.assertEqual(f.read(), want)


if __name__ == "__main__":
    unittest.main()
