# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The master key lives outside the data folder; older installs are migrated safely."""
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class KeyLocationTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.data = os.path.join(self.home, "data")
        self.env = {**os.environ, "XDG_CONFIG_HOME": os.path.join(self.home, "cfg"),
                    "XDG_DATA_HOME": os.path.join(self.home, "xdgdata"),
                    "LOCALAPPDATA": os.path.join(self.home, "localappdata")}   # Windows: key_dir() lives here
        self.keys = (os.path.join(self.home, "localappdata", "GorillaWarden", "keys") if os.name == "nt"
                     else os.path.join(self.home, "cfg", "gorilla-warden"))
        self.env.pop("GW_MASTER_KEY", None)

    def py(self, code):
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r.stdout

    def test_new_install_keeps_key_outside_data_folder(self):
        out = self.py(f"from gw import app, config\np = app.ensure_config({self.data!r})\n"
                      "c = config.load(p)\nprint(c.key_path)")
        key = out.strip()
        self.assertFalse(key.startswith(self.data))
        self.assertTrue(key.replace("/", os.sep).startswith(self.keys))

    def test_relative_data_folder_is_stored_absolute(self):
        """Probe round 20: `--data-dir gwdata` wrote db = "gwdata/gorilla-warden.db"; the same settings file used
        from any other folder (--config, the admin CLI, a service) opened or made a different, empty database."""
        out = self.py(f"import os\nfrom gw import app, config\nos.chdir({self.home!r})\n"
                      "p = os.path.abspath(app.ensure_config('data'))\nos.chdir('/')\nprint(config.load(p).db)")
        # realpath: on macOS the temp folder /var/... is a link to /private/var/..., and the child's
        # abspath('data') after chdir names the real one
        want = os.path.join(os.path.realpath(self.home), "data", "gorilla-warden.db")
        self.assertEqual(os.path.normcase(os.path.realpath(out.strip())), os.path.normcase(want))

    @unittest.skipIf(os.name == "nt", "a quote can't be in a Windows folder name")
    def test_quote_in_data_folder_name(self):
        """Probe round 20: a data folder named with a '"' (allowed on Linux/macOS) wrote a settings file that
        wasn't valid TOML, so Gorilla Warden couldn't start there."""
        self.data = os.path.join(self.home, 'my "gw" data')
        out = self.py(f"from gw import app, config\nprint(config.load(app.ensure_config({self.data!r})).db)")
        self.assertEqual(out.strip(), os.path.join(self.data, "gorilla-warden.db"))

    @unittest.skipIf(os.name == "nt", "owner-only file modes are a Linux/macOS check")
    def test_data_folder_and_database_owner_only(self):
        # the database holds the admin password hash, cached prompts and answers, and usage history
        os.makedirs(self.data, mode=0o775)
        db = os.path.join(self.data, "gorilla-warden.db")
        open(db, "w").close()
        os.chmod(db, 0o644)                                  # an install from before this check
        self.py(f"from gw import app, config\nfrom gw.registry import Registry\nfrom gw.store import Store\n"
                f"from gw.vault import Vault\np = app.ensure_config({self.data!r})\nc = config.load(p)\n"
                f"Store(c.db).close()\nRegistry(c.db, Vault(c.key_path)).set_setting('x', '1')")
        self.assertEqual(stat.S_IMODE(os.stat(self.data).st_mode), 0o700)
        for f in os.listdir(self.data):
            if f.startswith("gorilla-warden.db"):
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.data, f)).st_mode), 0o600, f)
        fresh = os.path.join(self.home, "fresh.db")
        self.py(f"from gw.store import Store\nStore({fresh!r}).close()")
        self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode), 0o600)

    def test_old_install_migrated_and_secrets_still_decrypt(self):
        os.makedirs(self.data)
        old = os.path.join(self.data, "master.key")
        cfgp = os.path.join(self.data, "gorilla-warden.toml")
        with open(cfgp, "w") as f:
            q = lambda x: x.replace("\\", "/")              # TOML-safe on Windows, as the app writes paths
            f.write(f'[server]\ndb = "{q(self.data)}/gorilla-warden.db"\nkey_path = "{q(old)}"     # old style\n')
        self.py(f"from gw.registry import Registry\nfrom gw.vault import Vault\n"
                f"r = Registry({self.data + '/gorilla-warden.db'!r}, Vault({old!r}))\n"
                "r.add_connection('Anthropic', 'api', 'anthropic', 'http://127.0.0.1:1', 'fake-secret-1234', '', '')")
        out = self.py(f"from gw import app, config\nc = config.load({cfgp!r})\napp.migrate_key({cfgp!r}, c)\n"
                      f"from gw.registry import Registry\nfrom gw.vault import Vault\n"
                      f"c2 = config.load({cfgp!r})\nr = Registry(c2.db, Vault(c2.key_path))\n"
                      "print(c2.key_path); print(r.secret(r.connections()[0].id))")
        new, secret = out.strip().splitlines()[-2:]
        self.assertEqual(secret, "fake-secret-1234")
        self.assertFalse(os.path.exists(old))                       # old copy removed only after the check
        self.assertFalse(new.startswith(self.data))
        if os.name != "nt":                                         # Windows: the per-user folder's ACL applies
            self.assertEqual(stat.S_IMODE(os.stat(new).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(new)).st_mode), 0o700)
        out2 = self.py(f"from gw import app, config\nc = config.load({cfgp!r})\napp.migrate_key({cfgp!r}, c)\nprint('again ok')")
        self.assertIn("again ok", out2)                              # second start: nothing to do

    def _old_install(self, port=None):
        """A data folder as releases up to 0.4.1 left it: master.key inside, one stored API key."""
        os.makedirs(self.data)
        old = os.path.join(self.data, "master.key")
        cfgp = os.path.join(self.data, "gorilla-warden.toml")
        q = lambda x: x.replace("\\", "/")
        ports = f'host = "127.0.0.1"\nport = {port}\n' if port else ""
        ui = f'[ui]\nhost = "127.0.0.1"\nport = {port + 1}\n' if port else ""
        with open(cfgp, "w") as f:
            f.write(f'[server]\n{ports}db = "{q(self.data)}/gorilla-warden.db"\nkey_path = "{q(old)}"     # old style\n{ui}')
        self.py(f"from gw.registry import Registry\nfrom gw.vault import Vault\n"
                f"r = Registry({self.data + '/gorilla-warden.db'!r}, Vault({old!r}))\n"
                "r.add_connection('Anthropic', 'api', 'anthropic', 'http://127.0.0.1:1', 'fake-secret-1234', '', '')")
        return old, cfgp

    def test_migration_beside_another_installs_key(self):
        """master.key in the key folder may belong to another install of the same user (a second data folder,
        a test run). The upgrade refused to start (a service retries that forever) and told the user to remove
        "the other" key, which would break the other install. Now this folder's key gets a name of its own."""
        old, cfgp = self._old_install()
        os.makedirs(self.keys)
        other = os.path.join(self.keys, "master.key")
        with open(other, "wb") as f:
            f.write(b"another-install-key")
        out = self.py(f"from gw import app, config\nc = config.load({cfgp!r})\napp.migrate_key({cfgp!r}, c)\n"
                      f"from gw.registry import Registry\nfrom gw.vault import Vault\n"
                      f"c2 = config.load({cfgp!r})\nr = Registry(c2.db, Vault(c2.key_path))\n"
                      "print(c2.key_path); print(r.secret(r.connections()[0].id))")
        new, secret = out.strip().splitlines()[-2:]
        self.assertEqual(secret, "fake-secret-1234")
        self.assertNotEqual(os.path.basename(new), "master.key")
        self.assertTrue(new.replace("/", os.sep).startswith(self.keys))
        with open(other, "rb") as f:
            self.assertEqual(f.read(), b"another-install-key")          # the other install's key is untouched
        self.assertFalse(os.path.exists(old))
        self.assertIn("again ok", self.py(f"from gw import app, config\nc = config.load({cfgp!r})\n"
                                          f"app.migrate_key({cfgp!r}, c)\nprint('again ok')"))

    def test_running_install_is_not_changed_by_a_second_start(self):
        """Starting the new version while the old one still runs on the same folder used to move its key and
        rewrite its config first, and only then say "already running"."""
        import socket
        socks = []
        for _ in range(20):                       # two neighbouring free ports: proxy and dashboard
            a = socket.socket()
            a.bind(("127.0.0.1", 0))
            port = a.getsockname()[1]
            b = socket.socket()
            try:
                b.bind(("127.0.0.1", port + 1))
            except OSError:
                a.close(); b.close()
                continue
            socks = [a, b]
            break
        self.assertTrue(socks)
        for x in socks:
            x.listen()
        try:
            old, cfgp = self._old_install(port)
            with open(cfgp) as f:
                before = f.read()
            r = subprocess.run([sys.executable, "-m", "gw.app", "--config", cfgp, "--no-browser", "--workers", "0"],
                               cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        finally:
            for x in socks:
                x.close()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already in use", r.stderr + r.stdout)
        self.assertTrue(os.path.exists(old))                             # the running install's files as they were
        with open(cfgp) as f:
            self.assertEqual(f.read(), before)

    def test_subscription_history_noted_when_switched_off(self):
        """Up to 0.4.1 sign-in (subscription) traffic passed with no setting; now it's off unless enabled. An
        upgraded install with such traffic is told at start-up instead of finding its agents refused."""
        import time
        os.makedirs(self.data)
        db = os.path.join(self.data, "g.db")
        self.py(f"from gw.store import Store\ns = Store({db!r})\n"
                f"s.log({{'ts': {time.time()}, 'tenant': 'initech', 'agent': 'cc', 'status': 200, 'billing': 'subscription'}})\n"
                "s.close()")
        from gw import app, config
        c = config.Config(db=db)
        self.assertIn("[subscriptions]", app.subscription_notice(c, "x.toml"))
        c.allow_subscriptions = True
        self.assertIsNone(app.subscription_notice(c, "x.toml"))
        self.assertIsNone(app.subscription_notice(config.Config(db=os.path.join(self.data, "none.db")), "x.toml"))

    def test_release_build_notice_and_settings_file_have_no_subscription_words(self):
        """Initech, Nov 12 evening: a release build (API keys only) says nothing about subscriptions. The upgrade note
        pointed at a "Subscription pass-through" switch such a build doesn't have; the new settings file carried a
        [subscriptions] section that does nothing there."""
        import time
        from gw import app, config, features
        self.addCleanup(setattr, features, "SUBSCRIPTIONS", features.SUBSCRIPTIONS)
        features.SUBSCRIPTIONS = False
        os.makedirs(self.data)
        db = os.path.join(self.data, "g.db")
        self.py(f"from gw.store import Store\ns = Store({db!r})\n"
                f"s.log({{'ts': {time.time()}, 'tenant': 'initech', 'agent': 'cc', 'status': 200, 'billing': 'subscription'}})\n"
                "s.close()")
        c = config.Config(db=db)
        c.allow_subscriptions = True                   # a settings file that says so changes nothing in this build
        note = app.subscription_notice(c, "x.toml")
        self.assertIn("This version of Gorilla Warden works with API keys only", note)
        self.assertNotRegex(note, r"(?i)subscri")
        self.assertNotRegex(app.default_config(), r"(?i)subscri")
        self.assertIn("[ui]", app.default_config())
        features.SUBSCRIPTIONS = True
        self.assertIn("[subscriptions]", app.default_config())

    def test_subscription_notice_with_uri_characters_in_folder(self):
        """Probe round 31: the read-only check opened f"file:{db}?mode=ro" as a URI. A data folder named like
        "da#ta" cut the path at "#" (and "?mode=ro" with it), "%41" was decoded to "A": the note was never shown
        and a stray empty database was created next to the folder."""
        import time
        folder = os.path.join(self.home, "Ana María O'Brien", "da#ta %41")
        os.makedirs(folder)
        db = os.path.join(folder, "g.db")
        self.py(f"from gw.store import Store\ns = Store({db!r})\n"
                f"s.log({{'ts': {time.time()}, 'tenant': 'initech', 'agent': 'cc', 'status': 200, 'billing': 'subscription'}})\n"
                "s.close()")
        from gw import app, config
        before = sorted(os.listdir(os.path.dirname(folder)))
        self.assertIn("[subscriptions]", app.subscription_notice(config.Config(db=db), "x.toml"))
        self.assertEqual(sorted(os.listdir(os.path.dirname(folder))), before)      # nothing created beside it

    def test_env_key_overrides_file(self):
        from cryptography.fernet import Fernet
        k = Fernet.generate_key().decode()
        self.env["GW_MASTER_KEY"] = k
        out = self.py("from gw.vault import Vault\nv = Vault('/nonexistent/should-not-be-created')\n"
                      "print(v.decrypt(v.encrypt('x')), v.where)")
        self.assertIn("x GW_MASTER_KEY environment variable", out)
        self.assertFalse(os.path.exists("/nonexistent/should-not-be-created"))


if __name__ == "__main__":
    unittest.main()


class FakeKeyring:
    """Stand-in for the `keyring` package (an OS secure store) so the logic is tested on any machine."""
    def __init__(self, usable=True):
        import types
        self.data = {}
        backend = type("FakeBackend", (), {"priority": 5 if usable else 0})()
        fail = types.ModuleType("keyring.backends.fail")
        fail.Keyring = type("Keyring", (), {})
        backends = types.ModuleType("keyring.backends")
        backends.fail = fail
        self.mod = types.ModuleType("keyring")
        self.mod.backends = backends
        self.mod.get_keyring = lambda: backend
        self.mod.get_password = lambda s, a: self.data.get((s, a))
        self.mod.set_password = lambda s, a, v: self.data.__setitem__((s, a), v)
        self.modules = {"keyring": self.mod, "keyring.backends": backends, "keyring.backends.fail": fail}


class OsStoreTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        env = mock.patch.dict(os.environ)                   # put GW_MASTER_KEY back for the tests after this one
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GW_MASTER_KEY", None)
        self.kr = FakeKeyring()
        self.p = mock.patch.dict(sys.modules, self.kr.modules)
        self.p.start()
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        self.p.stop()

    def test_key_file_moved_into_the_os_store_and_still_works(self):
        from gw.vault import Vault
        path = os.path.join(self.dir, "master.key")
        v1 = Vault(path, "file")
        blob = v1.encrypt("fake-provider-key")
        v2 = Vault(path, "os")                               # moves the file's key into the store
        self.assertFalse(os.path.exists(path))
        self.assertEqual(len(self.kr.data), 1)
        self.assertEqual(v2.decrypt(blob), "fake-provider-key")
        self.assertIn("OS secure store", v2.where)
        self.assertEqual(Vault(path, "os").decrypt(blob), "fake-provider-key")   # next start: from the store

    def test_damaged_key_file_or_store_entry_is_named_and_kept(self):
        """An empty key file was moved into the store and deleted, the message blamed the store, and the next start
        made a new key. Now the file stays and is named; a damaged store entry is named with what to do."""
        from gw.vault import SERVICE, Vault, _account
        path = os.path.join(self.dir, "master.key")
        open(path, "wb").close()
        for _ in range(2):
            with self.assertRaises(RuntimeError) as e:
                Vault(path, "os")
            self.assertIn(f"{path} is damaged", str(e.exception))
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.kr.data, {})
        os.remove(path)
        self.kr.data[(SERVICE, _account(path))] = "garbage"
        with self.assertRaises(RuntimeError) as e:
            Vault(path, "os")
        self.assertIn("OS secure store (", str(e.exception))
        self.assertIn("Delete that entry", str(e.exception))

    def test_auto_keeps_the_file_on_linux_and_uses_the_store_on_mac_and_windows(self):
        from unittest import mock
        from gw import vault
        with mock.patch.object(vault.sys, "platform", "linux"), mock.patch.object(vault.os, "name", "posix"):
            self.assertEqual(vault.choose_store("auto"), "file")
        with mock.patch.object(vault.sys, "platform", "darwin"):
            self.assertEqual(vault.choose_store("auto"), "os")
        with mock.patch.object(vault.sys, "platform", "win32"), mock.patch.object(vault.os, "name", "nt"):
            self.assertEqual(vault.choose_store("auto"), "os")

    def test_unusable_store_is_a_clear_error_and_auto_falls_back(self):
        from unittest import mock
        from gw import vault
        bad = FakeKeyring(usable=False)
        with mock.patch.dict(sys.modules, bad.modules), mock.patch.object(vault.sys, "platform", "darwin"):
            self.assertEqual(vault.choose_store("auto"), "file")
            with self.assertRaises(RuntimeError) as e:
                vault.Vault(os.path.join(self.dir, "k"), "os")
            self.assertIn('key_store = "file"', str(e.exception))

    def test_store_that_refuses_is_a_plain_message_and_no_new_key(self):
        """Windows test PC, Oct 14: started over an SSH key login, Credential Manager raised WinError 1312 and the
        start was a raw traceback. Now it is the plain message every other key problem gets, and nothing changes:
        no new key is made and a key file being moved in stays where it is."""
        from gw import app
        from gw.vault import Vault
        refused = OSError(1312, "A specified logon session does not exist. It may already have been terminated")

        def refuse(*a):
            raise refused
        path = os.path.join(self.dir, "master.key")
        self.kr.mod.get_password = refuse
        with self.assertRaises(RuntimeError) as e:
            Vault(path, "os")
        msg = str(e.exception)
        self.assertIn("refused to give Gorilla Warden its master key", msg)
        self.assertIn("logon session does not exist", msg)
        self.assertIn("without a password", msg)
        self.assertIn('key_store = "file"', msg)
        self.assertFalse(os.path.exists(path))                 # no key file made instead
        cfg = type("Cfg", (), {"db": os.path.join(self.dir, "gw.db"), "key_path": path, "key_store": "os"})()
        self.assertIn("refused to give Gorilla Warden its master key", app.master_key_problem(cfg))   # not raised

        # reads work but writes are refused: the key file being moved in is kept, the store stays empty
        self.kr.mod.get_password = lambda s, a: self.kr.data.get((s, a))
        self.kr.mod.set_password = refuse
        Vault(path, "file")
        with open(path, "rb") as f:
            before = f.read()
        with self.assertRaises(RuntimeError) as e:
            Vault(path, "os")
        self.assertIn("refused to give Gorilla Warden its master key", str(e.exception))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.kr.data, {})



class SecretServiceTest(unittest.TestCase):
    """Linux key_store = "os": keyring asks the desktop to unlock a locked keyring (or to create a missing default
    one) and waits with no time limit, so a start before anyone signed in hung for good (GNOME Keyring in a private
    D-Bus session, 2026-10-16; harness/real_secret_service.py runs the real thing). Now checked first, without a
    prompt, with a time limit; the keyring itself is never asked while it is locked."""
    def setUp(self):
        import types
        from unittest import mock
        from gw import vault
        env = mock.patch.dict(os.environ)                   # put GW_MASTER_KEY back for the tests after this one
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GW_MASTER_KEY", None)
        self.dir = tempfile.mkdtemp()
        self.kr = FakeKeyring()
        self.kr.mod.get_keyring = lambda: type("Keyring", (), {"__module__": "keyring.backends.SecretService",
                                                               "priority": 5})()
        self.asked = []
        get = self.kr.mod.get_password
        self.kr.mod.get_password = lambda s, a: self.asked.append(a) or get(s, a)
        self.state, self.paths = "unlocked", []
        ss = types.ModuleType("secretstorage")
        ss.ItemNotFoundException = type("ItemNotFoundException", (Exception,), {})
        test = self

        class Conn:
            def close(self):
                pass

        class Collection:
            def __init__(self, conn, path=None):
                test.paths.append(path)
                if test.state == "missing":
                    raise ss.ItemNotFoundException("Item does not exist!")

            def is_locked(self):
                if test.state == "hangs":
                    time.sleep(2)
                return test.state == "locked"
        ss.dbus_init, ss.Collection = Conn, Collection
        for p in (mock.patch.dict(sys.modules, {**self.kr.modules, "secretstorage": ss}),
                  mock.patch.object(vault.sys, "platform", "linux"),
                  mock.patch.object(vault, "LINUX_STORE_WAIT_S", 0.3)):
            p.start()
            self.addCleanup(p.stop)

    def test_unlocked_keyring_is_used(self):
        from gw.vault import Vault
        path = os.path.join(self.dir, "master.key")
        blob = Vault(path, "os").encrypt("fake-provider-key")
        self.assertEqual(Vault(path, "os").decrypt(blob), "fake-provider-key")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(len(self.kr.data), 1)

    def test_locked_missing_or_silent_keyring_is_a_plain_message_without_asking_it(self):
        from gw.vault import StoreUnavailable, Vault, delete_os_key
        path = os.path.join(self.dir, "master.key")
        for state, words in (("locked", "is locked"), ("missing", "no default keyring"),
                             ("hangs", "no answer in 0.3 s")):
            self.state = state
            t = time.monotonic()
            with self.assertRaises(StoreUnavailable) as e:
                Vault(path, "os")
            self.assertIn(words, str(e.exception))
            self.assertLess(time.monotonic() - t, 1.5)
            self.assertFalse(delete_os_key(path))             # uninstall --purge doesn't wait either
            self.assertEqual(self.asked, [], state)
            self.assertFalse(os.path.exists(path))            # no key file made instead

    def test_chained_backends_and_the_preferred_collection_are_checked(self):
        """keyring chains backends when more than one is usable, and uses a set preferred collection instead of
        the default: the check found neither, so a locked keyring there still hung (review, Oct 16)."""
        from gw.vault import StoreUnavailable, Vault
        ss = type("Keyring", (), {"__module__": "keyring.backends.SecretService", "priority": 5,
                                  "preferred_collection": "/org/freedesktop/secrets/collection/work"})()
        other = type("Keyring", (), {"__module__": "keyrings.alt.file", "priority": 1})()
        chain = type("ChainerBackend", (), {"__module__": "keyring.backends.chainer", "priority": 10,
                                            "backends": [other, ss]})()
        self.kr.mod.get_keyring = lambda: chain
        self.state = "locked"
        with self.assertRaises(StoreUnavailable):
            Vault(os.path.join(self.dir, "master.key"), "os")
        self.assertEqual(self.paths, ["/org/freedesktop/secrets/collection/work"])
        self.assertEqual(self.asked, [])

    def test_saved_keys_out_of_reach_get_no_advice_to_replace_the_key(self):
        """With API keys saved, a key that can't be read got "put master.key back, or move the database aside and
        add the keys again". For a locked keyring (or Windows Credential Manager refusing an SSH sign-in) the key
        is fine: setting the database aside would lose settings and history for nothing."""
        import sqlite3
        from gw import app
        db = os.path.join(self.dir, "gw.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE connections (id INTEGER, secret BLOB)")
        conn.execute("INSERT INTO connections VALUES (1, x'00')")
        conn.commit()
        conn.close()
        cfg = type("Cfg", (), {"db": db, "key_path": os.path.join(self.dir, "master.key"), "key_store": "os"})()
        self.state = "locked"
        msg = app.master_key_problem(cfg)
        self.assertIn("is locked", msg)
        self.assertNotIn("aside", msg)
        self.state = "unlocked"                                # a key really missing still gets the advice
        self.assertIn("aside", app.master_key_problem(cfg))

class StartupKeyCheckTest(unittest.TestCase):
    """A data folder without the master key its API keys were saved with doesn't start (it used to make a new
    key, and every stored key then failed on each request)."""
    setUp, py = KeyLocationTest.setUp, KeyLocationTest.py
    SETUP = ("from gw import app, config\nfrom gw.registry import Registry\nfrom gw.store import Store\n"
             "from gw.vault import open_vault, choose_store\n")

    def setup_install(self):
        self.py(self.SETUP + f"p = app.ensure_config({self.data!r})\nc = config.load(p)\nc.key_store = 'file'\n"
                "assert app.master_key_problem(c) is None\nStore(c.db).close()\n"
                "Registry(c.db, open_vault(c)).add_connection('OpenAI', 'api', 'openai', api_key='fake-k')\n"
                "assert app.master_key_problem(c) is None\nprint(c.key_path)")
        return self.py(self.SETUP + f"c = config.load(app.ensure_config({self.data!r}))\nprint(c.key_path)").strip()

    def problem(self):
        return self.py(self.SETUP + f"c = config.load(app.ensure_config({self.data!r}))\nc.key_store = 'file'\n"
                       "print(app.master_key_problem(c))").strip()

    def test_missing_key_is_refused_not_replaced(self):
        key = self.setup_install()
        os.remove(key)
        msg = self.problem()
        self.assertIn("saved API key(s) were locked with that master key", msg)
        self.assertFalse(os.path.exists(key))                 # no new key made

    def test_wrong_key_is_refused(self):
        key = self.setup_install()
        from cryptography.fernet import Fernet
        with open(key, "wb") as f:
            f.write(Fernet.generate_key())
        self.assertIn("doesn't open the 1 API key(s)", self.problem())

    def test_damaged_key_file_is_a_plain_message(self):
        """An empty key file (a crash while it was written) was a ValueError traceback at every start."""
        key = self.setup_install()
        open(key, "wb").close()
        msg = self.problem()
        self.assertIn("is damaged (empty or not a valid key)", msg)
        self.assertNotIn("Traceback", msg)

    def test_damaged_database(self):
        os.makedirs(self.data)
        self.py(f"from gw import app\napp.ensure_config({self.data!r})")
        with open(os.path.join(self.data, "gorilla-warden.db"), "wb") as f:
            f.write(os.urandom(4096))
        self.assertIn("is damaged", self.problem())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "permission check")
    def test_data_folder_not_writable(self):
        ro = os.path.join(self.home, "ro")
        os.makedirs(ro, mode=0o500)
        r = subprocess.run([sys.executable, "-m", "gw.app", "--data-dir", os.path.join(ro, "sub"), "--no-browser"],
                           cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("can't create or use its data folder", r.stderr)


# where the key is kept is what this checks: a GW_MASTER_KEY set on the machine (the Windows test PC sets one,
# since an SSH logon can't use Credential Manager) overrides it; "" reads as not set
@mock.patch.dict(os.environ, {"GW_MASTER_KEY": ""})
class KeyCreationRaceTest(unittest.TestCase):
    """Two processes (dashboard and proxy) start together on a fresh install. Without serialising key creation
    each could create its own key; in the OS store the second overwrote the first, and API keys saved by the
    process holding the lost key could never be read back (macOS CI, 2026-10-07)."""

    def _race(self, store):
        import threading
        from unittest import mock
        from gw import vault
        path = os.path.join(tempfile.mkdtemp(), "keys", "master.key")
        kr = FakeKeyring()
        slow_get, slow_set = kr.mod.get_password, kr.mod.set_password

        def get(s, a):                      # widen the window between "not there" and "store mine"
            v = slow_get(s, a)
            time.sleep(0.05)
            return v

        def set_(s, a, v):
            time.sleep(0.05)
            slow_set(s, a, v)
        kr.mod.get_password, kr.mod.set_password = get, set_
        results = []
        with mock.patch.dict(sys.modules, kr.modules):
            def opener():
                v = vault.Vault(path, store)
                results.append(v.encrypt("fake-key"))
            ts = [threading.Thread(target=opener) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            final = vault.Vault(path, store)
            for blob in results:            # what each process encrypted is readable with the key that stayed
                self.assertEqual(final.decrypt(blob), "fake-key")

    def test_os_store_creation_is_serialised(self):
        self._race("os")

    def test_file_creation_is_serialised(self):
        self._race("file")

    def test_key_file_never_seen_half_written(self):
        """The key file was created empty, then written: a process starting in that moment read an empty key
        ("damaged") and stopped; a full disk or crash before the write left it empty for every later start."""
        import threading
        from unittest import mock
        from gw import vault
        path = os.path.join(tempfile.mkdtemp(), "keys", "master.key")
        real, inside, go = os.fdopen, threading.Event(), threading.Event()

        def slow(fd, *a):
            inside.set()
            go.wait(5)
            return real(fd, *a)
        errors = []
        with mock.patch.object(vault.os, "fdopen", slow):
            t = threading.Thread(target=lambda: vault.Vault(path))
            t.start()
            self.assertTrue(inside.wait(5))
            starter = threading.Thread(target=lambda: errors.append(self._try(vault, path)))
            starter.start()
            time.sleep(0.1)
            go.set()
            t.join()
            starter.join()
        self.assertEqual(errors, [None])

        path2 = os.path.join(tempfile.mkdtemp(), "keys", "master.key")

        def full(fd, *a):
            os.close(fd)
            raise OSError(28, "No space left on device")
        with mock.patch.object(vault.os, "fdopen", full):
            with self.assertRaises(RuntimeError):
                vault.Vault(path2)
        v = vault.Vault(path2)               # the next start makes the key, not "damaged"
        self.assertEqual(v.decrypt(v.encrypt("fake-key")), "fake-key")
        self.assertEqual(sorted(os.listdir(os.path.dirname(path2))), ["master.key", "master.key.lock"])

    @unittest.skipIf(os.name == "nt", "owner-only file modes are a Linux/macOS check")
    def test_restored_key_file_made_owner_only(self):
        """A key file put back from a backup with cp gets the umask's mode (0644): readable by every account."""
        from gw import vault
        path = os.path.join(tempfile.mkdtemp(), "keys", "master.key")
        vault.Vault(path)
        os.chmod(path, 0o644)
        vault.Vault(path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    @unittest.skipIf(os.name == "nt" or os.getuid() == 0, "file modes; root reads anything")
    def test_unreadable_key_file_is_a_plain_message(self):
        """A key file (or folder) left by a run with sudo belongs to root: every start was a PermissionError
        traceback instead of a message saying what to do."""
        from gw import app, vault
        d = tempfile.mkdtemp()
        path = os.path.join(d, "keys", "master.key")
        vault.Vault(path)
        os.chmod(path, 0)
        cfg = type("C", (), {"db": os.path.join(d, "gw.db"), "key_path": path, "key_store": "file"})()
        try:
            problem = app.master_key_problem(cfg)
            self.assertIn("can't use the master key file", problem or "")
            os.chmod(os.path.dirname(path), 0o500)
            cfg.key_path = os.path.join(d, "keys", "other.key")
            self.assertIn("Permission denied", app.master_key_problem(cfg) or "")
        finally:
            os.chmod(os.path.dirname(path), 0o700)
            os.chmod(path, 0o600)

    @staticmethod
    def _try(vault, path):
        try:
            vault.Vault(path)
        except RuntimeError as e:
            return str(e)
        return None
