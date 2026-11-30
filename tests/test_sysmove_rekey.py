# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The upgrade move gives the system service a new master key (noted after the second review, Nov 14 12:xx): the
user's key sat where any program running as the user could copy it, so every stored secret is encrypted again with a
key that never left root's and the service account's folders."""
import os
import sqlite3
import sys
import unittest
import unittest.mock

from gw import service, sysmove
from gw.registry import Registry
from gw.vault import Vault
from tests.test_sysmove import KEY, MacMoveTest, MoveTest, Rec, Keychain

MAIL_PW = "fake-smtp-password-42"


def _secrets(db):
    con = sqlite3.connect(db)
    try:
        conns = [r[0] for r in con.execute("SELECT secret FROM connections WHERE secret IS NOT NULL")]
        mail = con.execute("SELECT value FROM ui_settings WHERE key = 'alerts_email_secret'").fetchone()
        return conns, mail[0] if mail else None
    finally:
        con.close()


@unittest.skipIf(os.name == "nt", "Linux system service")
class RekeyTest(unittest.TestCase):
    setUp = MoveTest.setUp
    move = MoveTest.move

    def mail_secret(self):
        reg = Registry(self.db, Vault(self.kfile, create=False))
        try:
            reg.set_setting("alerts_email_secret", reg.vault.encrypt(MAIL_PW).decode("ascii"))
        finally:
            reg.close()

    def moved(self):
        data, keys = self.root + service.SYS_DATA, self.root + service.SYS_KEYS
        return os.path.join(data, "gorilla-warden.db"), os.path.join(keys, "master.key")

    def test_new_key_opens_every_secret_and_the_old_one_none(self):
        self.mail_secret()
        with open(self.kfile, "rb") as f:
            old = f.read()
        keep = self.kfile + ".agents-copy"          # what an agent could have kept before the move
        with open(keep, "wb") as f:
            f.write(old)
        msg = self.move(Rec())
        self.assertIn("new master key", msg)
        db, key = self.moved()
        with open(key, "rb") as f:
            self.assertNotEqual(f.read().strip(), old.strip())
        new, stale = Vault(key, create=False), Vault(keep, create=False)
        conns, mail = _secrets(db)
        self.assertEqual(len(conns), 1)
        self.assertEqual(new.decrypt(conns[0]), KEY)
        self.assertIsNone(mail)             # the alert email stays behind (initech, Nov 17): set again on the dashboard
        with self.assertRaises(Exception):
            stale.decrypt(conns[0])
        self.assertFalse(sysmove.opens_a_key(db, keep))

    def test_a_secret_the_key_doesnt_open_stops_the_move(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE connections SET secret = ?", (b"gAAAAAplanted-not-a-token",))
        con.commit()
        con.close()
        with self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("don't open with the master key", str(e.exception))
        self.assertIn("Everything was put back", str(e.exception))
        self.assertTrue(os.path.isfile(self.kfile))
        self.assertTrue(os.path.isfile(self.db))
        self.assertEqual(os.listdir(self.root + service.SYS_KEYS), [])

    def test_a_mail_secret_is_left_behind_whatever_it_holds(self):
        # it was re-encrypted and checked until the alert email stopped coming along (initech, Nov 17)
        reg = Registry(self.db, Vault(self.kfile, create=False))
        reg.set_setting("alerts_email_secret", "not-a-token")
        reg.close()
        msg = self.move(Rec())
        self.assertIn("the alert email (server, address and password)", msg)
        self.assertIsNone(_secrets(self.moved()[0])[1])

    def test_a_key_file_that_isnt_a_key_is_refused(self):
        with open(self.kfile, "wb") as f:
            f.write(b"x" * 5000)
        with self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("isn't a Gorilla Warden key", str(e.exception))
        self.assertTrue(os.path.isfile(self.db))

    def test_old_key_still_opening_after_the_move_is_caught(self):
        real = sysmove.reencrypt

        def half(secrets, old, new):         # re-encrypts, then one secret is under the old key all the same
            out = real(secrets, old, new)
            from cryptography.fernet import Fernet
            out["conns"][0][1] = Fernet(old.strip()).encrypt(b"fake-x").decode("ascii")
            return out
        reg = Registry(self.db, Vault(self.kfile, create=False))   # the new key opens this one; the old key "main"
        reg.add_connection("second", "api", "openai", "", "fake-second-key-123456")
        reg.close()
        with unittest.mock.patch.object(sysmove, "reencrypt", half), self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("old master key still opens", str(e.exception))
        self.assertTrue(os.path.isfile(self.kfile))

    def test_what_the_account_stored_must_be_what_root_sent(self):
        real = sysmove.store_secrets

        def swapped(db, secrets):            # a compromised step writes a token of its own choosing
            from cryptography.fernet import Fernet
            return real(db, {**secrets, "conns": [[r, Fernet(Fernet.generate_key()).encrypt(b"x").decode("ascii")]
                                                   for r, _ in secrets["conns"]]})
        with unittest.mock.patch.object(sysmove, "store_secrets", swapped), \
                self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("aren't the ones re-encrypted", str(e.exception))
        self.assertTrue(os.path.isfile(self.kfile))

    def test_an_odd_secret_list_from_the_rebuild_is_refused(self):
        real = sysmove._rebuild

        def odd(db):
            out = real(db)
            out["secrets"]["conns"].append(out["secrets"]["conns"][0])     # the same row twice
            return out
        with unittest.mock.patch.object(sysmove, "_rebuild", odd), self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("unexpected answer", str(e.exception))
        self.assertTrue(os.path.isfile(self.kfile))

    def test_odd_secret_lists_are_refused(self):
        good = {"conns": [[1, "gAAAA"]], "mail": None}
        self.assertTrue(sysmove._secrets_ok(good))
        for bad in ({"conns": [[1, "a"], [1, "b"]], "mail": None}, {"conns": [[True, "a"]], "mail": None},
                    {"conns": [[1, b"a"]], "mail": None}, {"conns": [[1, "a" * (sysmove.SECRET_MAX + 1)]],
                    "mail": None}, {"conns": [], "mail": 5}, {"conns": [[1, "a", 2]], "mail": None},
                    {"conns": [], "mail": None, "x": 1}, {"conns": [[-1, "a"]], "mail": None}):
            with self.subTest(bad=bad):
                self.assertFalse(sysmove._secrets_ok(bad))


@unittest.skipIf(os.name == "nt", "Linux system service")
class FifthReviewTest(unittest.TestCase):
    """Fifth review (Nov 14 18:xx): an account step that runs the attacker's code (a SQLite bug in the planted file)
    could swap in a key of its own; it could exec a setgid program; a failure making the work folder left it there."""
    setUp = MoveTest.setUp
    move = MoveTest.move

    def keys(self):
        return self.root + service.SYS_KEYS

    def test_no_key_is_in_the_system_folders_while_an_account_step_runs(self):
        seen = []
        real_rebuild, real_store = sysmove._rebuild, sysmove._store_and_check
        with open(self.kfile, "rb") as f:
            old = f.read().strip()

        def look(fn):
            def step(db, *args):
                seen.append((os.listdir(self.keys()), sorted(os.listdir(os.path.dirname(db))), repr(args)))
                return fn(db, *args)
            return step
        with unittest.mock.patch.object(sysmove, "_rebuild", look(real_rebuild)), \
                unittest.mock.patch.object(sysmove, "_store_and_check", look(real_store)), \
                unittest.mock.patch.object(sysmove, "reencrypt", self.spy()):
            self.move(Rec())
        self.assertEqual(len(seen), 2)
        for keys, work, args in seen:
            self.assertEqual(keys, [])
            self.assertEqual([n for n in work if not n.startswith("copy.db")], [])
            for k in (old, self.new_key[0]):     # neither key reaches an account step (sixth review, Nov 15)
                self.assertNotIn(k.decode("ascii"), args)
        self.assertEqual(seen[0][2], "()")       # the step that reads the planted file gets nothing at all

    def spy(self):
        real = sysmove.reencrypt
        self.new_key = []

        def keep(secrets, old, new):
            self.new_key.append(new.strip())
            return real(secrets, old, new)
        return keep

    def test_a_key_planted_by_an_account_step_is_refused(self):
        from cryptography.fernet import Fernet
        attacker = Fernet.generate_key()
        real = sysmove._rebuild

        def evil(db):
            with open(os.path.join(self.keys(), "master.key"), "wb") as f:
                f.write(attacker)
            return real(db)
        with unittest.mock.patch.object(sysmove, "_rebuild", evil), self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("appeared during the move", str(e.exception))
        self.assertTrue(os.path.isfile(self.kfile))
        self.assertTrue(os.path.isfile(self.db))

    @unittest.skipUnless(sys.platform.startswith("linux"), "prctl")
    def test_the_account_step_has_no_new_privileges(self):
        self.assertEqual(sysmove._in_child(None, _no_new_privs_flag), "1")

    def test_a_failure_making_the_work_folder_leaves_nothing(self):
        real = os.rename

        def full(src, dst, *a, **k):
            if os.path.basename(dst).startswith("copy.db"):
                raise OSError(28, "No space left on device")
            return real(src, dst, *a, **k)
        with unittest.mock.patch.object(sysmove.os, "rename", full), self.assertRaises(service.ServiceError) as e:
            self.move(Rec())
        self.assertIn("Everything was put back", str(e.exception))
        data = self.root + service.SYS_DATA
        self.assertEqual([n for n in os.listdir(data) if n.startswith(".rebuild-")], [])
        self.assertEqual(os.listdir(self.keys()), [])
        self.assertTrue(os.path.isfile(self.db))


def _no_new_privs_flag():
    with open("/proc/self/status", encoding="ascii") as f:
        return next(line.split()[1] for line in f if line.startswith("NoNewPrivs:"))


@unittest.skipIf(os.name == "nt", "the macOS move (file owners)")
class MacRekeyTest(unittest.TestCase):
    PROG = MacMoveTest.PROG
    setUp = MacMoveTest.setUp
    move = MacMoveTest.move

    def test_keychain_key_is_replaced(self):
        old = next(iter(self.entries.values()))
        self.move(Keychain(self.entries))
        db = os.path.join(self.root + service.MAC_SYS_DATA, "gorilla-warden.db")
        key = os.path.join(self.root + service.MAC_SYS_KEYS, "master.key")
        with open(key, "rb") as f:
            self.assertNotEqual(f.read().strip(), old.encode().strip())
        conns, _ = _secrets(db)
        self.assertEqual(Vault(key, create=False).decrypt(conns[0]), KEY)



if __name__ == "__main__":
    unittest.main()
