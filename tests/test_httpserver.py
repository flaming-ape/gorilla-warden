# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Connections that never finish their first request's headers are closed (gw/httpserver.py). Before, aiohttp kept
them open forever: a local program could hold thousands, each a file handle, on the proxy, dashboard or admission
port."""
import asyncio
import time
import unittest
from unittest import mock

from aiohttp import web, web_server
from aiohttp.test_utils import TestServer

from gw import httpserver
from gw.admission import Admission, make_admission_app

FAST = 0.4      # shortened deadline for the tests


async def ok(r):
    return web.Response(text="ok")


class HeaderDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        httpserver.install()
        p = mock.patch.object(httpserver.HeaderDeadlineHandler, "header_timeout_s", FAST)
        p.start()
        self.addCleanup(p.stop)
        app = web.Application()
        app.router.add_get("/", ok)
        self.srv = TestServer(app, keepalive_timeout=30)
        await self.srv.start_server()
        self.addAsyncCleanup(self.srv.close)

    async def open(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.srv.port)
        self.addCleanup(w.close)
        return r, w

    async def closed_after(self, r, limit):
        """Seconds until the server closes the connection (reads EOF), or None if still open after `limit`."""
        t0 = time.monotonic()
        try:
            while True:
                data = await asyncio.wait_for(r.read(65536), limit)
                if not data:
                    return time.monotonic() - t0
        except asyncio.TimeoutError:
            return None

    async def test_silent_connection_is_closed(self):
        r, w = await self.open()
        t = await self.closed_after(r, FAST * 5)
        self.assertIsNotNone(t, "a connection that sent nothing was kept open")

    async def test_trickled_headers_are_closed(self):
        r, w = await self.open()
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n")
        try:
            for _ in range(6):                   # one header line now and then, never the blank line
                await asyncio.sleep(FAST / 3)
                w.write(b"X-A: b\r\n")
                await w.drain()
        except ConnectionError:
            return                               # closed by the server while trickling
        self.assertIsNotNone(await self.closed_after(r, FAST * 3), "a connection trickling headers was kept open")

    async def test_prompt_request_works_and_keeps_alive(self):
        r, w = await self.open()
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        head = await asyncio.wait_for(r.readuntil(b"ok"), 2)
        self.assertIn(b"200 OK", head)
        # past the header deadline, the kept-alive connection is still open and serves a second request
        await asyncio.sleep(FAST * 2)
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        head = await asyncio.wait_for(r.readuntil(b"ok"), 2)
        self.assertIn(b"200 OK", head)

    async def test_request_sent_late_but_within_deadline_works(self):
        # a 2 s deadline here, the request after 0.2 s: a loaded Windows runner overslept FAST / 2 past FAST
        # (gate Oct 13 12:01, suite 1.7x slower than usual) and the connection was rightly closed
        self.enterContext(mock.patch.object(httpserver.HeaderDeadlineHandler, "header_timeout_s", FAST * 5))
        r, w = await self.open()
        await asyncio.sleep(FAST / 2)
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        body = await asyncio.wait_for(r.read(), 2)
        self.assertIn(b"200 OK", body)

    async def test_slow_handler_is_not_cut(self):
        """The deadline is for the headers only: a request whose answer takes longer still gets it."""
        async def slow(r):
            await asyncio.sleep(FAST * 3)
            return web.Response(text="late")
        app = web.Application()
        app.router.add_get("/", slow)
        srv = TestServer(app)
        await srv.start_server()
        self.addAsyncCleanup(srv.close)
        r, w = await asyncio.open_connection("127.0.0.1", srv.port)
        self.addCleanup(w.close)
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertIn(b"late", await asyncio.wait_for(r.read(), 5))

    async def test_malformed_header_line_is_not_logged(self):
        """aiohttp's parse error quotes the bad line as received, key and all: it went into the service log."""
        for line in (b"x-api-key: fake-SECRET-123456\x01", b"Authorization Bearer fake-SECRET-123456"):
            with self.assertLogs("aiohttp.server", "DEBUG") as logs:
                r, w = await self.open()
                w.write(b"POST / HTTP/1.1\r\nHost: x\r\n" + line + b"\r\nContent-Length: 0\r\n\r\n")
                self.assertIn(b"400", await asyncio.wait_for(r.read(), 5))
            text = "\n".join(logs.output) + "".join(
                str(rec.exc_info[1]) for rec in logs.records if rec.exc_info)
            self.assertNotIn("SECRET", text)
            self.assertIn("malformed HTTP request", text)


class Http10UnframedTest(unittest.IsolatedAsyncioTestCase):
    """An HTTP/1.0 client asking for keep-alive got a streamed answer (no length; HTTP/1.0 has no chunks) on a
    connection aiohttp left open: it waited for the end until its own timeout (the connection probe, Oct 16)."""
    async def asyncSetUp(self):
        async def streamed(r):
            sr = web.StreamResponse()
            await sr.prepare(r)
            await sr.write(b"part")
            return sr
        app = web.Application()
        httpserver.close_unframed_http10(app)
        app.router.add_get("/s", streamed)
        app.router.add_get("/", ok)

        async def empty(r):   # a passed-through 304: complete at its headers
            sr = web.StreamResponse(status=304)
            await sr.prepare(r)
            return sr
        app.router.add_get("/e", empty)
        self.srv = TestServer(app, keepalive_timeout=30)
        await self.srv.start_server()
        self.addAsyncCleanup(self.srv.close)

    async def ask(self, path, version, until_close=False, method="GET"):
        r, w = await asyncio.open_connection("127.0.0.1", self.srv.port)
        self.addCleanup(w.close)
        w.write(f"{method} {path} HTTP/{version}\r\nHost: x\r\nConnection: keep-alive\r\n\r\n".encode())
        return await asyncio.wait_for(r.read() if until_close else r.read(300), 2)

    async def test_streamed_answer_ends_with_the_connection(self):
        data = await self.ask("/s", "1.0", until_close=True)    # times out if the connection stays open
        self.assertTrue(data.startswith(b"HTTP/1.0 200"))
        self.assertTrue(data.endswith(b"\r\n\r\npart"))

    async def test_framed_answers_keep_alive(self):
        self.assertIn(b"Connection: keep-alive", (await self.ask("/", "1.0")).split(b"\r\n\r\n")[0])  # has a length
        self.assertIn(b"Transfer-Encoding: chunked", await self.ask("/s", "1.1"))

    async def test_answers_without_a_body_keep_alive(self):
        """Their headers already say keep-alive (review of the first version: they were closed anyway)."""
        for path, method in (("/e", "GET"), ("/s", "HEAD")):
            r, w = await asyncio.open_connection("127.0.0.1", self.srv.port)
            self.addCleanup(w.close)
            for _ in range(2):   # the same connection answers twice
                w.write(f"{method} {path} HTTP/1.0\r\nHost: x\r\nConnection: keep-alive\r\n\r\n".encode())
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 2)
                self.assertIn(b"Connection: keep-alive", head, (path, method))


class InstalledByEveryListenerTest(unittest.TestCase):
    def test_app_factories_install_it(self):
        with mock.patch.object(web_server, "RequestHandler", httpserver.RequestHandler):
            make_admission_app(Admission(1.0), "s")
            self.assertIs(web_server.RequestHandler, httpserver.HeaderDeadlineHandler)
        import inspect
        from gw import proxy, ui
        self.assertIn("httpserver.install()", inspect.getsource(proxy.make_app))
        self.assertIn("httpserver.install()", inspect.getsource(ui.make_ui_app))
        self.assertIn("httpserver.close_unframed_http10(app)", inspect.getsource(proxy.make_app))
        self.assertIn("httpserver.close_unframed_http10(app)", inspect.getsource(ui.make_ui_app))
        # the single-process app (Windows default) sets the same 75 s keep-alive as web.run_app (aiohttp's
        # own default is ~1 h), which is what closes a stall in a later request's headers
        from gw import app
        self.assertIn("keepalive_timeout=75", inspect.getsource(app.serve))

    def test_aiohttp_still_builds_handlers_from_the_module_name(self):
        """If an aiohttp upgrade stops looking RequestHandler up per connection, install() silently does nothing."""
        import inspect
        self.assertIn("RequestHandler(self, loop=self._loop", inspect.getsource(web_server.Server.__call__))
        self.assertEqual(httpserver.HEADER_TIMEOUT_S, 15.0)


if __name__ == "__main__":
    unittest.main()
