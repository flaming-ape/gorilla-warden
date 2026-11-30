# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""setup-link --open-for (the macOS .pkg's postinstall, as root): the link goes to the signed-in user's browser
through a page only that user can read; it is never printed and never on a command line."""
import os
import shutil
import stat
import tempfile
import types
import unittest
from unittest import mock

from gw import admin as _admin, setup  # noqa: F401  (gw.admin is patched below; alone, nothing else imports it)


@unittest.skipIf(os.name == "nt", "POSIX")
class OpenForUser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gw-openfor-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ran = []
        self.owners = []
        me = os.getuid()
        self.pw = types.SimpleNamespace(pw_uid=me, pw_gid=os.getgid())

    def open_for(self, url="http://127.0.0.1:8780/#setup=TOKEN", user="alice", pw=None):
        pw = pw or self.pw
        with mock.patch("os.fchown", side_effect=lambda fd, u, g: self.owners.append((stat.S_ISDIR(os.fstat(fd).st_mode), u, g))):
            return setup.open_link_for_user(url, user, runner=self.ran.append, getpw=lambda n: pw, tmpdir=self.tmp)

    def test_page_is_private_and_handed_to_the_user(self):
        page = self.open_for()
        st = os.stat(page)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(page)).st_mode), 0o700)
        self.assertEqual(sorted(self.owners), [(False, self.pw.pw_uid, self.pw.pw_gid), (True, self.pw.pw_uid, self.pw.pw_gid)])
        with open(page) as f:
            self.assertIn("#setup=TOKEN", f.read())

    def test_open_runs_as_the_user_without_the_token(self):
        page = self.open_for()
        self.assertEqual(len(self.ran), 1)
        cmd = self.ran[0]
        self.assertEqual(cmd[:7], ["launchctl", "asuser", str(self.pw.pw_uid), "sudo", "-u", "alice", "-H"])
        self.assertEqual(cmd[7], "open")
        self.assertTrue(cmd[8].startswith("file://") and cmd[8].endswith(os.path.basename(page)))
        self.assertNotIn("TOKEN", " ".join(cmd))

    def test_a_new_folder_each_time(self):
        a, b = self.open_for(), self.open_for()
        self.assertNotEqual(os.path.dirname(a), os.path.dirname(b))

    def test_html_in_the_link_is_escaped(self):
        with open(self.open_for(url='http://x/"><script>')) as f:
            self.assertNotIn("<script>", f.read())

    def test_never_for_root(self):
        with self.assertRaises(OSError):
            self.open_for(pw=types.SimpleNamespace(pw_uid=0, pw_gid=0), user="root")
        self.assertEqual(self.ran, [])


class OpenForRefused(unittest.TestCase):
    def test_only_macos_as_root(self):
        with mock.patch("sys.stderr"), mock.patch.object(setup, "mint_link") as mint:
            with mock.patch("sys.platform", "linux"):
                self.assertEqual(setup.main(["--open-for", "alice"]), 2)
            if os.name != "nt":
                with mock.patch("sys.platform", "darwin"), mock.patch("os.geteuid", return_value=501):
                    self.assertEqual(setup.main(["--open-for", "alice"]), 2)
        mint.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX")
    def test_link_not_printed(self):
        d = tempfile.mkdtemp(prefix="gw-openfor-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "gorilla-warden.toml"), "w") as f:
            f.write("")
        out = []
        with mock.patch("sys.platform", "darwin"), mock.patch("os.geteuid", return_value=0), \
                mock.patch.object(setup, "system_link_refused", return_value=None), \
                mock.patch.object(setup, "mint_link", return_value="http://127.0.0.1:8780/#setup=TOKEN"), \
                mock.patch.object(setup, "open_link_for_user") as op, \
                mock.patch("gw.config.load", return_value=types.SimpleNamespace(db=os.path.join(d, "gw.db"))), \
                mock.patch("gw.admin.as_owner", return_value=mock.MagicMock()), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(setup.main(["--data-dir", d, "--open-for", "alice"]), 0)
        op.assert_called_once_with("http://127.0.0.1:8780/#setup=TOKEN", "alice")
        self.assertNotIn("TOKEN", " ".join(out))


if __name__ == "__main__":
    unittest.main()
