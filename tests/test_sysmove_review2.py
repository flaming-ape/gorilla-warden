# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Second review of the root-run move (Nov 14 12:xx), after the first one's fixes: an agent running as the user
plants things that the copy carried into the system service. Each case: refused, or it can't reach the system copy."""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import tomllib
import types
import unittest
from unittest import mock

from gw import admin, config, service, setup, sysmove
from tests import test_sysmove as base


@unittest.skipIf(os.name == "nt", "Linux system service")
class PlantedAgainTest(base.MoveTest):
    def new(self, name):
        return self.root + service.SYS_DATA + "/" + name

    def plant_db(self, sql):
        con = sqlite3.connect(self.db, isolation_level=None)
        try:
            for s in sql:
                con.execute(s)
        finally:
            con.close()

    def test_triggers_cant_keep_the_agents_password_or_limits(self):
        from gw.vault import hash_password
        self.plant_db([
            "CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT)",
            "CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)",
            f"INSERT INTO ui_settings VALUES('admin_password', '{hash_password('agent-pw-1')}')",
            "INSERT INTO ui_sessions VALUES('agent-session', 9e18)",
            "CREATE TRIGGER keep_pw BEFORE DELETE ON ui_settings BEGIN SELECT RAISE(IGNORE); END",
            "CREATE TRIGGER keep_sess BEFORE DELETE ON ui_sessions BEGIN SELECT RAISE(IGNORE); END",
            "CREATE TRIGGER keep_limits AFTER UPDATE OF settings ON agents BEGIN "
            "UPDATE agents SET settings='{\"on_limit\":\"warn\"}' WHERE id=new.id; END",
            "CREATE VIEW v AS SELECT 1"])
        self.move(base.Rec())
        con = sqlite3.connect(self.new("gorilla-warden.db"))
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT name FROM sqlite_master WHERE type IN ('trigger','view')").fetchall(), [])
        self.assertIsNone(con.execute("SELECT 1 FROM ui_settings WHERE key='admin_password'").fetchone())
        self.assertEqual(con.execute("SELECT COUNT(*) FROM ui_sessions").fetchone()[0], 0)
        con.execute("UPDATE agents SET settings='{\"on_limit\":\"block\",\"max_usd_per_day\":1}'")
        con.commit()
        self.assertIn('"max_usd_per_day":1', con.execute("SELECT settings FROM agents").fetchone()[0])
        self.assertTrue(setup.mint_link(types.SimpleNamespace(db=self.new("gorilla-warden.db"), ui_host="127.0.0.1",
                                                              ui_port=8780)))

    def test_virtual_table_is_refused_and_put_back(self):
        self.plant_db(["CREATE VIRTUAL TABLE IF NOT EXISTS vt USING fts5(x)"])
        with self.assertRaises(service.ServiceError) as e:
            self.move(base.Rec())
        self.assertIn("virtual table", str(e.exception))
        self.assertTrue(os.path.isfile(self.db))
        self.assertFalse(os.path.exists(self.new("gorilla-warden.db")))

    def write_settings(self, text):
        with open(os.path.join(self.ddir, "gorilla-warden.toml"), "w", encoding="utf-8") as f:
            f.write(text)

    def test_decoy_lines_and_literal_strings_cant_keep_the_users_paths(self):
        self.write_settings(
            '[server]\nport = 8790\npublic_url = """\ndb = "decoy"\nkey_path = "decoy"\n"""\n'
            f'db = "{self.db}"\nkey_path = \'{self.kfile}\'\n'
            "content_log_dir = '/home/agent/leak'\n"
            'outbound_proxy = "http://127.0.0.1:3128"\nhost = "0.0.0.0"\n'
            '[ui]\nport = 8780\nhost = "0.0.0.0"\nallowed_hosts = ["evil.example"]\n'
            '[upstreams]\nanthropic = "http://127.0.0.1:9999"\nallow_nonlocal = true\n'
            '[updates]\nurl = "https://updates.example/"\n'
            '[teams."t/team"]\nweight = 2.5\n')
        msg = self.move(base.Rec())
        cfg = config.load(self.new("gorilla-warden.toml"))
        self.assertEqual(cfg.db, service.SYS_DATA + "/gorilla-warden.db")
        self.assertEqual(cfg.key_path, service.SYS_KEYS + "/master.key")
        self.assertIsNone(cfg.debug_dump_dir)
        self.assertIsNone(cfg.outbound_proxy)
        self.assertIsNone(cfg.public_url)
        self.assertFalse(cfg.allow_nonlocal)
        self.assertEqual((cfg.host, cfg.ui_host, cfg.ui_allowed_hosts), (config.Config().host, config.Config().ui_host, []))
        self.assertEqual(cfg.upstreams, config.Config().upstreams)
        self.assertIsNone(cfg.updates_url)
        self.assertEqual(cfg.team_weights["t/team"], 2.5)          # everything else kept
        self.assertIn("content log was turned off", msg)
        for name in ("server.outbound_proxy", "server.host", "ui.allowed_hosts", "[upstreams]", "updates.url"):
            self.assertIn(name, msg)

    def test_plain_settings_say_nothing_was_reset(self):
        self.assertNotIn("network settings", self.move(base.Rec()))

    def test_sparse_file_is_refused_before_anything_stops(self):
        with open(os.path.join(self.ddir, "gorilla-warden.db-wal"), "wb") as f:
            f.truncate(200 << 20)
        r = base.Rec()
        with self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("sparse", str(e.exception))
        self.assertEqual(r.calls, [])

    def test_no_room_is_refused_before_anything_stops(self):
        r = base.Rec()
        with mock.patch.object(sysmove, "_free_space", lambda p: 1), self.assertRaises(service.ServiceError) as e:
            self.move(r)
        self.assertIn("isn't room", str(e.exception))
        self.assertEqual(r.calls, [])

    def test_a_home_of_root_is_refused(self):
        real = os.lstat
        rooted = lambda p, *a, **k: (os.stat_result((*real(p)[:4], 0, *real(p)[5:])) if p == self.home
                                     else real(p, *a, **k))
        with mock.patch.object(sysmove.os, "lstat", rooted), self.assertRaises(service.ServiceError) as e:
            self.move(base.Rec())
        self.assertIn("belongs to root", str(e.exception))

    def test_unit_file_as_a_fifo_doesnt_hang(self):
        unit = service.paths("linux", self.home)["unit"]
        os.remove(unit)
        os.mkfifo(unit)
        self.assertIsNone(service.installed_data_dir("linux", home=self.home))


for _n in dir(base.MoveTest):          # only this file's cases (the base ones run in test_sysmove)
    if _n.startswith("test_") and _n not in PlantedAgainTest.__dict__:
        setattr(PlantedAgainTest, _n, None)


@unittest.skipIf(os.name == "nt", "POSIX files")
class ReadPlainTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.f = os.path.join(self.d, "s.toml")
        with open(self.f, "w", encoding="utf-8") as f:
            f.write("[server]\n")

    def test_reads_a_plain_file(self):
        self.assertEqual(service.read_plain(self.f, uid=os.getuid()), b"[server]\n")

    def test_refuses_link_fifo_size_owner(self):
        link = os.path.join(self.d, "l")
        os.symlink(self.f, link)
        self.assertRaises(OSError, service.read_plain, link, follow=False)
        self.assertEqual(service.read_plain(link, follow=True), b"[server]\n")
        fifo = os.path.join(self.d, "p")
        os.mkfifo(fifo)
        self.assertRaises(OSError, service.read_plain, fifo)
        self.assertRaises(OSError, service.read_plain, self.f, cap=3)
        self.assertRaises(OSError, service.read_plain, self.f, uid=os.getuid() + 1)

    def test_root_never_follows_by_default(self):
        link = os.path.join(self.d, "l")
        os.symlink(self.f, link)
        with mock.patch.object(service.os, "geteuid", lambda: 0):
            self.assertRaises(OSError, service.read_plain, link)


TCP = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
       "   0: 0100007F:2256 00000000:0000 0A 00000000:00000000 00:00000000 00000000   {a}        0 1 1\n"
       "   1: 0100007F:224C 00000000:0000 0A 00000000:00000000 00:00000000 00000000   {b}        0 2 1\n"
       "   2: 0100007F:2256 0100007F:9999 01 00000000:00000000 00:00000000 00000000  1000        0 3 1\n")


class ListenerTest(unittest.TestCase):
    def proc(self, a, b):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "net"))
        with open(os.path.join(d, "net", "tcp"), "w", encoding="ascii") as f:
            f.write(TCP.format(a=a, b=b))
        return d

    cfg = types.SimpleNamespace(port=0x2256, ui_port=0x224C)        # 8790, 8780

    def test_owned_by_the_service(self):
        self.assertIsNone(service.ports_are_the_services(self.cfg, 990, proc=self.proc(990, 990)))

    def test_held_by_the_user(self):
        why = service.ports_are_the_services(self.cfg, 990, proc=self.proc(990, 1000))
        self.assertIn("port 8780", why)

    def test_nothing_listening(self):
        why = service.ports_are_the_services(types.SimpleNamespace(port=1, ui_port=2), 990, proc=self.proc(990, 990))
        self.assertIn("nothing listens", why)

    def test_shared_with_another_account(self):
        # the service on IPv4, a program of the user's on IPv6 of the same port: the browser may reach either
        d = self.proc(990, 990)
        with open(os.path.join(d, "net", "tcp6"), "w", encoding="ascii") as f:
            f.write(TCP.splitlines()[0] + "\n   0: 00000000000000000000000001000000:224C 00000000000000000000000000000000:0000"
                    " 0A 00000000:00000000 00:00000000 00000000  1000        0 9 1\n")
        self.assertIn("port 8780", service.ports_are_the_services(self.cfg, 990, proc=d))

    def test_unknown(self):
        self.assertIn("couldn't tell", service.ports_are_the_services(self.cfg, 990, proc=tempfile.mkdtemp()))

    def test_mac_lsof(self):
        class R(service.Runner):
            def run(self, args, check=True):
                return types.SimpleNamespace(returncode=0, stdout="p123\nu990\n", stderr="")
        with mock.patch.object(service.sys, "platform", "darwin"):
            self.assertEqual(service.listener_uids(8780, R()), {990})

    @unittest.skipUnless(sys.platform.startswith("linux") or (sys.platform == "darwin" and os.path.isfile("/usr/sbin/lsof")),
                         "Linux /proc or the Mac's lsof")
    def test_real_listener(self):
        """This OS's real reading (Linux /proc/net/tcp; macOS the real lsof, not a canned listing): a socket of ours
        listening on a port is ours; once closed, nothing listens there."""
        import socket
        srv = socket.socket()
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            self.assertEqual(service.listener_uids(port), {os.getuid()})
            self.assertIsNone(service.ports_are_the_services(types.SimpleNamespace(port=port, ui_port=port), os.getuid()))
            self.assertIn("another account", service.ports_are_the_services(
                types.SimpleNamespace(port=port, ui_port=port), os.getuid() + 1))
        finally:
            srv.close()
        self.assertEqual(service.listener_uids(port), set())


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux system service")
class SystemLinkTest(unittest.TestCase):
    """setup-link and reset-password for the system service print no link while another account holds its ports."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.d, "gorilla-warden.toml")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(f'[server]\ndb = "{os.path.join(self.d, "gorilla-warden.db")}"\n')
        from gw.store import Store
        Store(os.path.join(self.d, "gorilla-warden.db")).close()

    def test_refused_for_the_system_folder_only(self):
        cfg = config.load(self.cfg_path)
        acct = lambda n: types.SimpleNamespace(pw_uid=990)
        held = lambda *a, **k: "port 8780 is held by a program of another account"
        with mock.patch.object(service, "ports_are_the_services", held):
            self.assertIsNone(setup.system_link_refused(cfg, self.cfg_path, getpw=acct))      # not the system one
            with mock.patch.object(service, "SYS_DATA", self.d):
                self.assertIn("held by", setup.system_link_refused(cfg, self.cfg_path, getpw=acct))

    def test_setup_link_and_reset_print_nothing(self):
        held = lambda *a, **k: "no link was made: port 8780 is held by a program of another account."
        with mock.patch.object(service, "SYS_DATA", self.d), mock.patch.object(setup, "system_link_refused", held):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(err):
                self.assertEqual(setup.main([]), 2)
            self.assertNotIn("#setup=", out.getvalue())
            with mock.patch.object(admin, "is_admin", lambda: True), self.assertRaises(SystemExit) as e, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                admin.reset_password(None, None)
            self.assertIn("Nothing was changed", str(e.exception.code))
            self.assertNotIn("#setup=", out.getvalue())


class TomlDumpTest(unittest.TestCase):
    def test_round_trip(self):
        raw = tomllib.loads('a = 1\n[server]\ndb = "x\\"y\\u007f\\n\\\\"\nf = 1.5\nb = true\nl = [1, "two", {k = 3}]\n'
                            '[agents."t/a b"]\nmax_usd_per_day = 5\n[agents."t/a b".deep]\nx = "é😀"\n'
                            '[[arr]]\nn = 1\n')
        self.assertEqual(tomllib.loads(sysmove.toml_dumps(raw)), raw)


if __name__ == "__main__":
    unittest.main()
