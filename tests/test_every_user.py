"""Windows uninstall: every user's connected programs go back (1.1 item #1's Windows fix, initech, Nov 29), not only
those of the administrator running the uninstaller."""
import contextlib
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from gw import connect as c
from tests.test_connect import FakeReg

HERE = os.path.dirname(os.path.abspath(__file__))


class Users(unittest.TestCase):
    """Profile folders as on Windows, each with its own fake registry settings."""
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gw-every-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.regs, self.opened = {}, []

    def user(self, name, connect=()):
        """A profile folder as on Windows; its tray's list and backups in AppData\\Roaming\\GorillaWarden."""
        profile = os.path.join(self.d, "Users", name)
        os.makedirs(os.path.join(profile, ".claude"))
        reg = self.regs.setdefault(name, FakeReg({"OPENAI_BASE_URL": {"value": "https://mine.example/v1", "type": 2}}))
        env = c.Env(home=profile, environ={}, plat="windows", registry=reg)
        for kind in connect:
            c.connect(kind, env, self.state_dir(profile))
        return ("S-1-5-21-1-2-3-" + str(1000 + len(self.regs)), profile)

    @staticmethod
    def state_dir(profile):
        return os.path.join(profile, "AppData", "Roaming", "GorillaWarden")

    def hive(self, sid, profile):
        self.opened.append(os.path.basename(profile))
        return contextlib.nullcontext(self.regs[os.path.basename(profile)])


class EveryUser(Users):
    def test_other_users_files_and_registry_go_back(self):
        bo = self.user("bo", ["claude-code", "python-apps"])
        al = self.user("al", ["claude-code"])
        self.assertIn("ANTHROPIC_BASE_URL", self.regs["bo"].values)
        lines = c.disconnect_every_user(users=[bo, al], hive=self.hive)
        for name in ("bo", "al"):
            self.assertFalse(os.path.exists(os.path.join(self.d, "Users", name, ".claude", "settings.json")))
            self.assertEqual(c.load_state(self.state_dir(os.path.join(self.d, "Users", name))), {"agents": {}})
            self.assertEqual(self.regs[name].values,
                             {"OPENAI_BASE_URL": {"value": "https://mine.example/v1", "type": 2}})
        self.assertTrue(any(line.startswith("Disconnected bo: Claude Code") for line in lines), lines)
        self.assertTrue(any(line.startswith("Disconnected bo: Python apps") for line in lines), lines)
        self.assertTrue(any(line.startswith("Disconnected al: Claude Code") for line in lines), lines)
        self.assertGreaterEqual(self.regs["bo"].broadcasts, 2)

    def test_users_without_connections_are_left_alone(self):
        # no list at all, an empty list, and the uninstalling user's own folder (done just before): no hive opened
        none = self.user("none")
        empty = self.user("empty", ["claude-code"])
        c.disconnect("claude-code", c.Env(home=empty[1], environ={}, plat="windows", registry=self.regs["empty"]),
                     self.state_dir(empty[1]))
        me = self.user("me", ["claude-code"])
        lines = c.disconnect_every_user(users=[none, empty, me], hive=self.hive,
                                        skip_dirs=[self.state_dir(me[1]) + os.sep])
        self.assertEqual((lines, self.opened), ([], []))
        self.assertTrue(os.path.exists(os.path.join(me[1], ".claude", "settings.json")))

    def test_one_users_failure_never_stops_the_others(self):
        bad = self.user("bad", ["claude-code"])
        good = self.user("good", ["claude-code"])

        def hive(sid, profile):
            if profile == bad[1]:
                raise c.ConnectError("their Windows settings couldn't be opened: in use")
            return self.hive(sid, profile)
        lines = c.disconnect_every_user(users=[bad, good], hive=hive)
        self.assertIn("bad: couldn't undo every connection (their Windows settings couldn't be opened: in use)",
                      lines[0])
        self.assertIn(os.path.join(self.state_dir(bad[1]), "backups"), lines[0])
        self.assertTrue(any(line.startswith("Disconnected good: Claude Code") for line in lines), lines)
        self.assertFalse(os.path.exists(os.path.join(good[1], ".claude", "settings.json")))
        self.assertTrue(os.path.exists(os.path.join(bad[1], ".claude", "settings.json")))   # kept, said so

    def test_a_broken_list_or_no_user_list_never_raises(self):
        broken = self.user("broken")
        os.makedirs(self.state_dir(broken[1]))
        with open(os.path.join(self.state_dir(broken[1]), "connected.json"), "w") as f:
            f.write("{broken")
        lines = c.disconnect_every_user(users=[broken], hive=self.hive)
        self.assertEqual(len(lines), 1)
        self.assertIn("broken: couldn't undo every connection", lines[0])
        with mock.patch.object(c, "windows_profiles", side_effect=OSError("access denied")):
            self.assertEqual(c.disconnect_every_user(hive=self.hive),
                             ["Couldn't list this PC's users to disconnect their agents: access denied"])

    def test_cli_runs_it_only_with_the_flag_on_windows(self):
        from gw import service
        calls = []
        with mock.patch.object(c, "disconnect_everywhere", return_value=[]), \
                mock.patch.object(c, "disconnect_every_user", side_effect=lambda **k: calls.append(k) or ["x"]), \
                mock.patch.object(service, "installed_data_dir", return_value=None), \
                mock.patch("gw.app.data_dir", return_value=os.path.join(self.d, "mine")), \
                mock.patch("sys.stdout"):
            self.assertEqual(c.main(["disconnect", "--all"]), 0)
            self.assertEqual(calls, [])
            self.assertEqual(c.main(["disconnect", "--all", "--every-user"]), 0)
            self.assertEqual(calls, [{"skip_dirs": [os.path.join(self.d, "mine")]}] if os.name == "nt" else [])

    def test_uninstaller_asks_for_every_user_before_the_service_goes(self):
        with open(os.path.join(HERE, "..", "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        sec = nsi[nsi.index('Section "un.'):]
        line = 'connect disconnect --all --every-user'
        self.assertIn(line, sec)
        self.assertLess(sec.index(line), sec.index("Call un.RemoveService"))


class FakeProfileList(types.SimpleNamespace):
    """Just enough of winreg for windows_profiles: HKLM\\...\\ProfileList as {SID: ProfileImagePath}."""
    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, profiles):
        super().__init__(profiles=profiles)

    def OpenKey(self, root, path, *a):
        return contextlib.nullcontext(path)

    def EnumKey(self, key, i):
        sids = list(self.profiles)
        if i >= len(sids):
            raise OSError("no more")
        return sids[i]

    def QueryValueEx(self, key, name):
        return (self.profiles[key], 2)


class EntraId(Users):
    """The fixer's audit F-001 (Dec 8; the initech: fix in 0.8.0): Microsoft Entra ID accounts (S-1-12-1-...) were left out, so a
    cloud-only Entra user's agents stayed pointed at Gorilla Warden after uninstall."""
    ENTRA = "S-1-12-1-1111111111-2222222222-3333333333-4444444444"

    def profile_list(self, extra=None):
        os.makedirs(os.path.join(self.d, "Windows", "system32", "config", "systemprofile"), exist_ok=True)
        lst = {"S-1-5-18": os.path.join(self.d, "Windows", "system32", "config", "systemprofile"),
               "S-1-5-80-1-2-3-4-5": os.path.join(self.d, "Windows", "ServiceProfiles"),
               "S-1-12-1-9-9-9-9": os.path.join(self.d, "Users", "gone")}       # no folder: left out
        lst.update(extra or {})
        return mock.patch.dict(sys.modules, {"winreg": FakeProfileList(lst)})

    def test_entra_id_profiles_are_this_pcs_people(self):
        al = self.user("al")
        ent = self.user("entra")
        with self.profile_list({"S-1-5-21-1-2-3-1001": al[1], self.ENTRA: ent[1]}):
            got = c.windows_profiles()
        self.assertEqual(got, [("S-1-5-21-1-2-3-1001", al[1]), (self.ENTRA, ent[1])])

    def test_entra_id_users_agent_is_disconnected_and_folder_deleted(self):
        _, prof = self.user("entra", ["claude-code"])
        settings = os.path.join(prof, ".claude", "settings.json")
        self.assertTrue(os.path.isfile(settings))
        with self.profile_list({self.ENTRA: prof}):
            lines = c.disconnect_every_user(hive=self.hive)
            self.assertFalse(os.path.exists(settings))
            self.assertEqual(c.load_state(self.state_dir(prof)), {"agents": {}})
            self.assertTrue(any(line.startswith("Disconnected entra: Claude Code") for line in lines), lines)
            self.assertEqual(self.opened, ["entra"])
            lines = c.remove_user_folders()
        self.assertFalse(os.path.exists(self.state_dir(prof)))
        self.assertTrue(lines and lines[0].startswith("entra: deleted "), lines)


class FakeWinreg(types.SimpleNamespace):
    """Just enough of winreg for windows_user_hive: nobody is signed in (no HKEY_USERS\\<SID>)."""
    HKEY_USERS = "HKU"

    def OpenKey(self, root, path, *a):
        raise FileNotFoundError(path)


class Hive(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(sys.modules, {"winreg": FakeWinreg()})
        p.start()
        self.addCleanup(p.stop)

    def test_signed_out_user_hive_loaded_and_unloaded(self):
        calls = []
        unload_rc = iter([1, 0])        # the first unload finds a handle still open

        def run(args):
            calls.append(args[1:])
            return types.SimpleNamespace(returncode=0 if args[1] == "load" else next(unload_rc), stdout="", stderr="")
        with mock.patch.object(c.time, "sleep"):
            with c.windows_user_hive("S-1-5-21-9", os.path.join("C:", "Users", "bo"), run=run) as reg:
                self.assertEqual(reg.hive, "GorillaWarden-S-1-5-21-9")
                self.assertEqual(calls, [["load", "HKU\\GorillaWarden-S-1-5-21-9",
                                          os.path.join("C:", "Users", "bo", "NTUSER.DAT")]])
        self.assertEqual(calls[1:], [["unload", "HKU\\GorillaWarden-S-1-5-21-9"]] * 2)

    def test_hive_that_wont_load_says_why(self):
        run = lambda args: types.SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Access is denied.\n")
        with self.assertRaises(c.ConnectError) as e:
            with c.windows_user_hive("S-1-5-21-9", "bo", run=run):
                self.fail("must not get here")
        self.assertIn("Access is denied.", str(e.exception))


if __name__ == "__main__":
    unittest.main()
