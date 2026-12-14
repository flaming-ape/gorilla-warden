# SPDX-License-Identifier: Apache-2.0
"""1.1 list #7 (initech, Nov 26): on Windows the agents' port on 127.0.0.1 is also held on [::1], so no other program
can listen on [::1]:<port> and an agent set up with "localhost" reaches Gorilla Warden on either address
(the fixer's re-check of 85fd918c, item 4a: another program could take [::1]:8790 on the test PC)."""
import asyncio
import io
import os
import socket
import unittest
from contextlib import redirect_stderr
from unittest import mock

from aiohttp import ClientSession, web

from gw import app as app_mod, httpserver


def _has_v6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


V6 = _has_v6_loopback()


def _can_bind_v6(port: int) -> bool:
    """Another program's try at [::1]:port (as the fixer's probe: IPv6-only, plain bind)."""
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "IPPROTO_IPV6"):
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind(("::1", port))
        s.listen(1)
        return True
    except OSError:
        return False
    finally:
        s.close()


class DefaultPerSystemTest(unittest.TestCase):
    def test_windows_only_by_default_and_override(self):
        with mock.patch.dict(os.environ, {httpserver.HOLD_V6_ENV: ""}):
            with mock.patch.object(httpserver.os, "name", "nt"):
                self.assertTrue(httpserver.holds_v6_loopback())
            with mock.patch.object(httpserver.os, "name", "posix"):
                self.assertFalse(httpserver.holds_v6_loopback())
        with mock.patch.object(httpserver.os, "name", "posix"), \
                mock.patch.dict(os.environ, {httpserver.HOLD_V6_ENV: "1"}):
            self.assertTrue(httpserver.holds_v6_loopback())
        with mock.patch.object(httpserver.os, "name", "nt"), \
                mock.patch.dict(os.environ, {httpserver.HOLD_V6_ENV: "0"}):
            self.assertFalse(httpserver.holds_v6_loopback())


@unittest.skipUnless(V6, "this machine has no IPv6 loopback")
class ListenSocketsHoldTest(unittest.TestCase):
    def _listen(self, host, port=0, **kw):
        socks = httpserver.listen_sockets(host, port, **kw)
        for s in socks:
            self.addCleanup(s.close)
        return socks

    def test_held_on_both_loopback_addresses_same_port(self):
        socks = self._listen("127.0.0.1", v6_loopback=True)
        self.assertEqual([s.family for s in socks], [socket.AF_INET, socket.AF_INET6])
        port = socks[0].getsockname()[1]
        self.assertEqual(socks[1].getsockname()[:2], ("::1", port))
        self.assertFalse(_can_bind_v6(port), "another program could still listen on [::1]")

    def test_without_it_the_gap_is_there(self):
        # what the fixer showed on the test PC; proves the check above can fail
        socks = self._listen("127.0.0.1", v6_loopback=False)
        self.assertEqual(len(socks), 1)
        self.assertTrue(_can_bind_v6(socks[0].getsockname()[1]))

    def test_only_for_127_0_0_1(self):
        socks = self._listen("::1", v6_loopback=True)
        self.assertEqual(len(socks), 1)
        socks = self._listen("0.0.0.0", v6_loopback=True)
        self.assertEqual(len(socks), 1)

    def test_v6_already_taken_start_goes_on_with_a_note(self):
        first = self._listen("127.0.0.1", v6_loopback=False)[0]
        port = first.getsockname()[1]
        first.close()
        other = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.addCleanup(other.close)
        if hasattr(socket, "IPPROTO_IPV6"):
            other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        other.bind(("::1", port))
        other.listen(1)
        err = io.StringIO()
        with redirect_stderr(err):
            socks = self._listen("127.0.0.1", port, v6_loopback=True)
        self.assertEqual([s.family for s in socks], [socket.AF_INET])
        self.assertIn(f"[::1]:{port}", err.getvalue())
        self.assertIn("use 127.0.0.1, not localhost", err.getvalue())

    def test_no_ipv6_on_the_machine(self):
        real = socket.socket

        def no_v6(family=socket.AF_INET, *a, **kw):
            if family == socket.AF_INET6:
                raise OSError(97, "Address family not supported by protocol")
            return real(family, *a, **kw)
        with mock.patch.object(socket, "socket", side_effect=no_v6), redirect_stderr(io.StringIO()):
            socks = self._listen("127.0.0.1", v6_loopback=True)
        self.assertEqual(len(socks), 1)

    def test_an_agent_sent_to_v6_loopback_reaches_the_server(self):
        socks = self._listen("127.0.0.1", v6_loopback=True)
        port = socks[0].getsockname()[1]

        async def go():
            app = web.Application()
            app.router.add_get("/", lambda r: web.Response(text="warden"))
            runner = web.AppRunner(app)
            await runner.setup()
            try:
                for s in socks:
                    await web.SockSite(runner, s).start()
                async with ClientSession() as c:
                    out = []
                    for host in ("127.0.0.1", "[::1]"):
                        async with c.get(f"http://{host}:{port}/") as r:
                            out.append(await r.text())
                    return out
            finally:
                await runner.cleanup()
        self.assertEqual(asyncio.run(go()), ["warden", "warden"])


class OneProxyPathsTest(unittest.TestCase):
    """--workers 1 (run_proxy without a shared socket): [::1] too when held; the old way otherwise."""

    def _run(self, hold: str, host="127.0.0.1", reuse_port=False):
        cfg = mock.Mock(host=host, port=0)
        calls = []
        ident = lambda a: a     # noqa: E731
        with mock.patch.dict(os.environ, {httpserver.HOLD_V6_ENV: hold}), \
                mock.patch.object(httpserver, "inherited_sockets", return_value=None), \
                mock.patch.object(app_mod, "make_app", return_value="app"), \
                mock.patch.object(app_mod, "heartbeat", ident), mock.patch.object(app_mod, "stop_on_pipe_close", ident), \
                mock.patch.object(app_mod, "stop_once", ident), \
                mock.patch.object(httpserver, "listen_sockets", return_value=["s4", "s6"]) as ls, \
                mock.patch.object(app_mod.web, "run_app", side_effect=lambda *a, **kw: calls.append(kw)):
            app_mod.run_proxy(cfg, reuse_port)
        return calls[0], ls

    def test_held(self):
        kw, ls = self._run("1")
        self.assertEqual(kw.get("sock"), ["s4", "s6"])
        ls.assert_called_once_with("127.0.0.1", 0, reuse_port=False)

    def test_held_by_each_reuseport_proxy(self):
        """Linux's "reuseport" mode: each proxy binds 127.0.0.1 and [::1] itself, both with SO_REUSEPORT."""
        kw, ls = self._run("1", reuse_port=True)
        self.assertEqual(kw.get("sock"), ["s4", "s6"])
        ls.assert_called_once_with("127.0.0.1", 0, reuse_port=True)

    def test_not_held_or_other_host_is_unchanged(self):
        for hold, host, rp in (("0", "127.0.0.1", False), ("0", "127.0.0.1", True), ("1", "0.0.0.0", False),
                               ("1", "0.0.0.0", True)):
            kw, ls = self._run(hold, host, rp)
            self.assertNotIn("sock", kw)
            self.assertEqual((kw["host"], kw["reuse_port"]), (host, rp))
            ls.assert_not_called()


@unittest.skipUnless(hasattr(socket, "SO_REUSEPORT") and os.name != "nt", "SO_REUSEPORT: Linux/macOS only")
class ReusePortHoldTest(unittest.TestCase):
    """Two "reuseport" proxies hold 127.0.0.1 and [::1] on one port together; a plain program can't take [::1]."""

    def test_two_proxies_share_both_and_a_stranger_cannot_take_v6(self):
        if not _has_v6_loopback():
            self.skipTest("no IPv6 loopback on this machine")
        first = httpserver.listen_sockets("127.0.0.1", 0, v6_loopback=True, reuse_port=True)
        for s in first:
            self.addCleanup(s.close)
        port = first[0].getsockname()[1]
        if len(first) < 2:
            self.skipTest("[::1] not available for this port")
        second = httpserver.listen_sockets("127.0.0.1", port, v6_loopback=True, reuse_port=True)
        for s in second:
            self.addCleanup(s.close)
        fams = lambda ss: sorted((s.family, s.getsockname()[1]) for s in ss)     # noqa: E731
        self.assertEqual(fams(first), fams(second))
        self.assertEqual({s.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) != 0 for s in first + second}, {True})
        stranger = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.addCleanup(stranger.close)
        stranger.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with self.assertRaises(OSError):
            stranger.bind(("::1", port))
            stranger.listen(1)

if __name__ == "__main__":
    unittest.main()
