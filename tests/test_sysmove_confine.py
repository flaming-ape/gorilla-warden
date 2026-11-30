"""The system move's account step, confined (noted after the fifth review, Nov 14 18:xx): code a SQLite bug in the
planted file ran there could exec programs and write wherever the account may (e.g. copy the new master key out for
the user). With Landlock it may write only in its work folder, start no program and reach no TCP port or abstract
socket. Landlock needs no root, so this runs as the normal user; the network namespace (root only) is in the VM
proof."""
import os
import shutil
import socket
import sys
import tempfile
import unittest
import unittest.mock

from gw import service, sysmove
from tests.test_sysmove import MoveTest, Rec

ABI = sysmove.landlock_abi()


def _static_exit0() -> bytes:
    """The smallest static x86-64 Linux program: exit(0). No loader, so only the program's own folder is checked."""
    import struct
    code = bytes.fromhex("b83c00000031ff0f05")            # mov eax, 60; xor edi, edi; syscall
    base, hdr = 0x400000, 64 + 56
    elf = struct.pack("<4sBBBBB7xHHIQQQIHHHHHH", b"\x7fELF", 2, 1, 1, 0, 0, 2, 0x3E, 1, base + hdr, 64, 0, 0,
                      64, 56, 1, 0, 0, 0)
    ph = struct.pack("<IIQQQQQQ", 1, 5, 0, base, base, hdr + len(code), hdr + len(code), 0x1000)
    return elf + ph + code


STATIC_OK = sys.platform.startswith("linux") and os.uname().machine == "x86_64"


def _tries(folder, outside, port, abstract):
    """Run in the confined child: what it may and may not do."""
    out = {}
    with open(os.path.join(folder, "inside"), "wb") as f:
        f.write(b"ok")
    out["write_inside"] = True
    try:
        with open(os.path.join(outside, "stolen.key"), "wb") as f:
            f.write(b"new key")
        out["write_outside"] = True
    except OSError:
        out["write_outside"] = False
    try:
        os.rename(os.path.join(folder, "inside"), os.path.join(outside, "moved"))
        out["rename_out"] = True
    except OSError:
        out["rename_out"] = False
    own = os.path.join(folder, "own-program")      # a program the step wrote itself, in the folder it may write
    with open(own, "wb") as g:
        g.write(_static_exit0())                    # static: a dynamic one would also need ld.so (outside)
    os.chmod(own, 0o700)
    for key, prog in (("exec", "/bin/true"), ("exec_own", own)):
        pid = os.fork()
        if pid == 0:
            try:
                os.execv(prog, [prog])
            finally:
                os._exit(99)
        _, st = os.waitpid(pid, 0)
        out[key] = os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0
    s = socket.socket()
    try:
        s.settimeout(2)
        s.connect(("127.0.0.1", port))
        out["tcp"] = True
    except OSError:
        out["tcp"] = False
    finally:
        s.close()
    u = socket.socket(socket.AF_UNIX)
    try:
        u.settimeout(2)
        u.connect(abstract)
        out["abstract"] = True
    except OSError:
        out["abstract"] = False
    finally:
        u.close()
    return out


@unittest.skipUnless(ABI, "no Landlock in this kernel")
class ConfinedStepTest(unittest.TestCase):
    me = None

    def setUp(self):
        self.folder, self.outside = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(shutil.rmtree, self.outside, True)
        self.tcp = socket.socket()
        self.addCleanup(self.tcp.close)
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen(4)
        self.abstract = b"\0gw-confine-test-%d" % os.getpid()
        self.unix = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.unix.close)
        self.unix.bind(self.abstract)
        self.unix.listen(4)

    def run_child(self, confine):
        return sysmove._in_child(self.me, _tries, self.folder, self.outside, self.tcp.getsockname()[1],
                                 self.abstract, confine=confine)

    def test_confined_writes_only_in_its_folder_and_starts_nothing(self):
        out = self.run_child(self.folder)
        self.assertTrue(out["write_inside"])
        self.assertFalse(out["write_outside"])
        self.assertFalse(out["rename_out"])
        self.assertFalse(os.path.exists(os.path.join(self.outside, "stolen.key")))
        self.assertFalse(out["exec"])
        if STATIC_OK:
            self.assertFalse(out["exec_own"])
        if ABI >= 4:
            self.assertFalse(out["tcp"])
        if ABI >= 6:
            self.assertFalse(out["abstract"])

    def test_without_confine_it_could(self):
        # the control: the same child without the folder does all of it (so the test above proves the confinement)
        out = self.run_child(None)
        if not STATIC_OK:
            out["exec_own"] = True
        self.assertEqual(out, {"write_inside": True, "write_outside": True, "rename_out": True, "exec": True,
                               "exec_own": True, "tcp": True, "abstract": True})

    def test_the_parent_is_not_confined(self):
        self.run_child(self.folder)
        with open(os.path.join(self.outside, "after"), "wb") as f:
            f.write(b"root's later steps still write")


@unittest.skipUnless(ABI, "no Landlock in this kernel")
class ConfinedMoveTest(unittest.TestCase):
    """The whole move with both account steps in a confined child (as when run by root): the real rebuild and re-key
    work there, and a step that tries to copy the new key out leaves nothing outside its folder."""
    setUp = MoveTest.setUp
    move = MoveTest.move

    def confined(self, seen):
        import contextlib

        def in_account(acct, fn, *args, confine=None):
            seen.append(confine)
            return sysmove._in_child(None, fn, *args, confine=confine)

        def prepare(acct, fn, confine=None):
            seen.append(confine)
            return sysmove._fork_child(None, fn, confine=confine)
        stack = contextlib.ExitStack()
        stack.enter_context(unittest.mock.patch.object(sysmove, "_in_account", in_account))
        stack.enter_context(unittest.mock.patch.object(sysmove, "_prepare_account", prepare))
        return stack

    def test_the_move_works_confined(self):
        seen = []
        with self.confined(seen):
            msg = self.move(Rec())
        self.assertIn("1 agents, 1 connections, 3 requests kept", msg)
        self.assertEqual(len(seen), 2)
        data = self.root + service.SYS_DATA
        for c in seen:
            self.assertTrue(c and os.path.dirname(c) == data and os.path.basename(c).startswith(".rebuild-"))

    def test_a_step_cant_write_outside_its_folder(self):
        stolen = os.path.join(self.home, "stolen")
        real = sysmove._store_and_check

        def evil(db, secrets):
            try:
                with open(stolen, "wb") as f:
                    f.write(repr(secrets).encode())
            except OSError:
                pass
            return real(db, secrets)
        with self.confined([]), unittest.mock.patch.object(sysmove, "_store_and_check", evil):
            self.move(Rec())
        self.assertFalse(os.path.exists(stolen))


def _scan_keys():
    """Stands in for native code a SQLite bug ran in the child: every Fernet-key-shaped string in its own memory."""
    import re
    found = set()
    with open("/proc/self/maps") as m, open("/proc/self/mem", "rb", 0) as mem:
        for line in m:
            addr, perms = line.split()[:2]
            if "r" not in perms or "[v" in line:
                continue
            lo, hi = (int(x, 16) for x in addr.split("-"))
            try:
                mem.seek(lo)
                buf = mem.read(hi - lo)
            except (OSError, OverflowError, ValueError):
                continue
            found.update(k.decode() for k in re.findall(rb"[A-Za-z0-9_-]{43}=", buf))
    return sorted(found)


@unittest.skipUnless(sys.platform.startswith("linux"), "/proc/self/mem")
class ForkedBeforeTheKeyTest(unittest.TestCase):
    """Seventh review (Nov 15): the account step is a fork of root, so a key root held when it forked is in the
    child's memory. The second step is forked before the new key exists."""

    def test_a_key_made_after_the_fork_is_not_in_the_child(self):
        from cryptography.fernet import Fernet
        step = sysmove._fork_child(None, _scan_keys)
        key = Fernet.generate_key().decode()
        self.assertNotIn(key, step())

    def test_control_a_key_made_before_the_fork_is(self):
        from cryptography.fernet import Fernet
        key = Fernet.generate_key().decode()
        self.assertIn(key, sysmove._fork_child(None, _scan_keys)())

    def test_the_move_forks_the_second_step_before_making_the_key(self):
        from cryptography.fernet import Fernet
        order, real_gen = [], Fernet.generate_key

        def prepare(acct, fn, confine=None):
            order.append("fork " + fn.__name__)
            return fn

        def gen():
            order.append("key")
            return real_gen()
        t = MoveTest("test_moves_everything_and_keeps_it_working")
        t.setUp()
        with unittest.mock.patch.object(sysmove, "_prepare_account", prepare), \
                unittest.mock.patch.object(Fernet, "generate_key", staticmethod(gen)):
            t.move(Rec())
        # (earlier keys: step 1's reference database makes a throwaway one, in step 1's own process when root)
        self.assertEqual(order[order.index("fork _store_and_check"):], ["fork _store_and_check", "key"])
        for c in reversed(t._cleanups):
            c[0](*c[1], **c[2])

    def test_a_move_failing_before_the_step_leaves_no_child(self):
        t = MoveTest("test_moves_everything_and_keeps_it_working")
        t.setUp()
        fds = len(os.listdir("/proc/self/fd"))
        with unittest.mock.patch.object(sysmove, "_prepare_account",
                                        lambda acct, fn, confine=None: sysmove._fork_child(None, fn, confine=confine)), \
                unittest.mock.patch.object(sysmove, "reencrypt", unittest.mock.Mock(
                    side_effect=service.ServiceError("1 of the stored secrets don't open"))), \
                self.assertRaises(service.ServiceError):
            t.move(Rec())
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)                  # the waiting child was ended and reaped
        self.assertEqual(len(os.listdir("/proc/self/fd")), fds)
        for c in reversed(t._cleanups):
            c[0](*c[1], **c[2])


@unittest.skipUnless(sys.platform.startswith("linux"), "pidfds")
class KillWithoutForkTest(unittest.TestCase):
    """Eighth review (Nov 15): the kill-all helper was a fork made after the new key existed (a process of the
    account's with the key in memory). On Linux root now kills by pidfd itself."""

    def test_it_kills_the_uids_processes(self):
        import subprocess
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        with unittest.mock.patch.object(sysmove, "_account_pids", lambda: [sleeper.pid, os.getpid()]):
            self.assertTrue(sysmove._kill_uid(os.getuid()))
        self.assertEqual(sleeper.wait(10), -9)

    def test_other_users_processes_are_left(self):
        import subprocess
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        with unittest.mock.patch.object(sysmove, "_account_pids", lambda: [sleeper.pid]):
            self.assertTrue(sysmove._kill_uid(os.getuid() + 12345))
        self.assertIsNone(sleeper.poll())

    def test_ending_the_accounts_processes_forks_nothing(self):
        acct = unittest.mock.Mock(pw_uid=os.getuid() + 12345, pw_gid=os.getgid())
        with unittest.mock.patch.object(sysmove.os, "fork", unittest.mock.Mock(side_effect=AssertionError("fork"))), \
                unittest.mock.patch.object(sysmove, "_account_pids", lambda: []):
            sysmove._end_account_processes(acct)


class KillWithoutForkElsewhereTest(unittest.TestCase):
    """Left after the eighth review (Nov 15): on macOS (no pidfds) the kill-all helper was still a fork of root,
    made after the new key existed, that switched to the account. Now root runs pkill/pgrep (fresh programs)."""

    def _run(self, codes):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            rc = codes.pop(0) if "pgrep" in cmd[0] else 0
            return unittest.mock.Mock(returncode=rc)
        return calls, run

    @unittest.skipIf(os.name == "nt", "patches os.fork (macOS)")
    def test_macos_kills_as_root_without_forking(self):
        acct = unittest.mock.Mock(pw_uid=4242, pw_gid=4242)
        calls, run = self._run([0, 0, 1, 1])        # first look: still there; second: none left
        with unittest.mock.patch.object(sys, "platform", "darwin"), \
                unittest.mock.patch.object(sysmove.os, "fork", unittest.mock.Mock(side_effect=AssertionError("fork"))), \
                unittest.mock.patch("os.path.isfile", lambda p: p.startswith("/usr/bin/")), \
                unittest.mock.patch("subprocess.run", run), unittest.mock.patch("time.sleep"):
            sysmove._end_account_processes(acct)
        cmds = [c for c, _ in calls]
        self.assertIn(["/usr/bin/pkill", "-KILL", "-U", "4242"], cmds)
        self.assertIn(["/usr/bin/pkill", "-KILL", "-u", "4242"], cmds)
        self.assertEqual(cmds[-2:], [["/usr/bin/pgrep", "-U", "4242"], ["/usr/bin/pgrep", "-u", "4242"]])
        self.assertEqual(len([c for c in cmds if "pkill" in c[0]]), 4)     # two rounds
        for _, kw in calls:                          # root runs them: never switched to the account
            self.assertFalse({"user", "group", "extra_groups", "preexec_fn"} & set(kw))
            self.assertEqual(kw["env"]["PATH"], "/usr/bin:/bin")

    def test_pgrep_failure_stops_the_move(self):
        calls, run = self._run([2, 2])
        with unittest.mock.patch("os.path.isfile", lambda p: True), \
                unittest.mock.patch("subprocess.run", run), unittest.mock.patch("time.sleep"):
            with self.assertRaises(sysmove.ServiceError):
                sysmove._pkill_uid(4242)

    def test_processes_that_stay_stop_the_move(self):
        calls, run = self._run([0, 1] * 200)
        with unittest.mock.patch("os.path.isfile", lambda p: True), \
                unittest.mock.patch("subprocess.run", run), unittest.mock.patch("time.sleep"):
            with self.assertRaises(sysmove.ServiceError):
                sysmove._pkill_uid(4242)

    def test_no_pkill_stops_the_move(self):
        with unittest.mock.patch("os.path.isfile", lambda p: False):
            with self.assertRaises(sysmove.ServiceError):
                sysmove._pkill_uid(4242)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.path.isfile("/usr/bin/pgrep"), "real pgrep")
    def test_real_tools_on_an_unused_uid(self):
        sysmove._pkill_uid(os.getuid() + 54321)      # nothing of that uid: returns at once


@unittest.skipIf(os.name == "nt", "fork")
class SendFailsTest(unittest.TestCase):
    def test_arguments_that_cant_be_sent_leave_no_child_or_pipe(self):
        fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
        step = sysmove._fork_child(None, len)
        with self.assertRaises(Exception):
            step(lambda: 1)                              # can't be pickled
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)
        if fds is not None:
            self.assertEqual(len(os.listdir("/proc/self/fd")), fds)


class NoLandlockTest(unittest.TestCase):
    def test_not_linux_applies_nothing(self):
        with unittest.mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(sysmove.landlock_abi(), 0)
            self.assertEqual(sysmove._confine(tempfile.gettempdir()), 0)


if __name__ == "__main__":
    unittest.main()
