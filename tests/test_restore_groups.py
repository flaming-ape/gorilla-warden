# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The initech's MacBook, Nov 18: `sudo … admin reset-password --type-password` saved the password, then crashed
"ValueError: too many groups" in as_owner's exit; the installer's password step crashed in the same place before
its window. macOS: getgroups() lists more groups than setgroups() takes (16)."""
import os
import unittest
from unittest import mock

from gw import admin


def mac_setgroups(groups):
    if len(groups) > 16:
        raise ValueError("too many groups")      # what Python raises on macOS (NGROUPS_MAX 16)


@unittest.skipIf(os.name == "nt", "POSIX")
class RestoreGroupsTest(unittest.TestCase):
    def test_more_than_setgroups_takes_falls_back_to_initgroups(self):
        got = []
        admin.restore_groups(list(range(20)), setgroups=mac_setgroups, initgroups=lambda n, g: got.append((n, g)))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1], 0)                  # root's own name and group, as at login

    def test_a_list_it_takes_is_set_as_is(self):
        set_, init = [], []
        admin.restore_groups([0, 1, 2], setgroups=set_.append, initgroups=lambda *a: init.append(a))
        self.assertEqual((set_, init), ([[0, 1, 2]], []))

    def test_as_owner_exit_survives_a_mac_group_list(self):
        o = admin.as_owner.__new__(admin.as_owner)
        o.st, o.groups = mock.Mock(st_uid=501, st_gid=20), list(range(20))
        init = []
        with mock.patch("os.seteuid"), mock.patch("os.setegid"), mock.patch("os.setgroups", mac_setgroups), \
                mock.patch("os.initgroups", lambda n, g: init.append(g), create=True):
            self.assertFalse(o.__exit__(None, None, None))
        self.assertEqual(init, [0])


if __name__ == "__main__":
    unittest.main()
