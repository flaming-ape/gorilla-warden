# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A time limit for connections that never finish their first request's headers.

aiohttp keeps a new connection open for as long as the other side likes until a whole request line and its headers
have arrived: its keep-alive timer only starts after a first response. So a local program could open thousands of
connections to the proxy, dashboard or admission port and send nothing (or one byte now and then), each holding a
file handle until the process runs out. Every real client (SDKs, browsers, our own proxies) sends its headers at
once, so a connection that hasn't completed one request within HEADER_TIMEOUT_S is closed.

After a first request, aiohttp's keep-alive timer closes a connection that stalls between or inside the headers of a
later request (it isn't reset by incoming bytes): 75 s, set by web.run_app and by gw.app.serve. Request bodies aren't
covered here: a body arrives after the handler has started, and streamed uploads may legitimately take long.

install() swaps the handler class aiohttp's Server builds for each connection (a module-level name, looked up per
connection; aiohttp is pinned, and tests/test_httpserver.py fails if this stops taking effect)."""
import asyncio
import os
import sys

from aiohttp import web, web_server
from aiohttp.http import HttpVersion11
from aiohttp.http_exceptions import HttpProcessingError
from aiohttp.web_protocol import RequestHandler

HEADER_TIMEOUT_S = 15.0


class HeaderDeadlineHandler(RequestHandler):
    header_timeout_s = HEADER_TIMEOUT_S     # class attribute so tests can shorten it

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self._gw_deadline = self._loop.call_later(self.header_timeout_s, self._gw_header_deadline)

    def _gw_header_deadline(self) -> None:
        self._gw_deadline = None
        if self._request_count == 0 and self.transport is not None:
            self.force_close()

    def log_exception(self, *args, **kw) -> None:
        # a request aiohttp can't parse: its error quotes the offending line as received ("x-api-key: <key>\x01",
        # "Authorization Bearer <key>"), which went into the service log with a traceback. Logged without it (the
        # 400 answer still shows it to the sender, whose own line it is)
        exc = kw.get("exc_info")
        if isinstance(exc, HttpProcessingError):
            remote = args[1] if len(args) > 1 else "?"
            self.logger.error("Error handling request from %s: malformed HTTP request (%s, %s)", remote,
                              type(exc).__name__, exc.code)
            return
        super().log_exception(*args, **kw)

    def connection_lost(self, exc: BaseException | None) -> None:
        h = getattr(self, "_gw_deadline", None)
        if h is not None:
            h.cancel()
            self._gw_deadline = None
        super().connection_lost(exc)


def install() -> None:
    """Make every aiohttp server in this process use HeaderDeadlineHandler. Idempotent."""
    if web_server.RequestHandler is not HeaderDeadlineHandler:
        web_server.RequestHandler = HeaderDeadlineHandler


async def _close_unframed_http10(request: web.BaseRequest, resp: web.StreamResponse) -> None:
    # An HTTP/1.0 client has no chunked encoding: an answer without a length ends when the connection closes. aiohttp
    # (3.14.3) decides that, but keeps the connection open when the client asked for keep-alive, so the client waited
    # for an end that never came (a streamed or passed-through answer). Close it, as HTTP/1.0 requires.
    # An answer that has no body (HEAD, 1xx, 204, 304) is complete at its headers, which already say keep-alive.
    if request.version < HttpVersion11 and not resp.chunked and resp.content_length is None \
            and request.method != "HEAD" and resp.status >= 200 and resp.status not in (204, 304):
        resp.force_close()


def close_unframed_http10(app: web.Application) -> None:
    """Have `app` close an HTTP/1.0 connection after an answer whose length isn't known in advance."""
    app.on_response_prepare.append(_close_unframed_http10)


OPEN_FILES_WANTED = 65536
OPEN_FILES_MAC_CAP = 10240     # macOS OPEN_MAX: the soft limit a process may always set (kern.maxfilesperproc may be lower)


def raise_open_file_limit(want: int = OPEN_FILES_WANTED) -> tuple[int, int] | None:
    """Raise this process's soft open-file limit towards want (never above the hard limit; never lowered). Children
    inherit it, so the supervisor's call covers its proxies, dashboard and admission process. Every request in
    flight holds two sockets in a proxy process (the agent's and the provider's): macOS starts programs at 256 (a
    Terminal and launchd alike), systemd services at 1,024, and past it new agents' connections waited or failed
    (1,000 agents on 4 processes at 256: 389 of 7,992 requests failed, p99 80 s; Nov 21). Windows has no such limit
    for sockets: nothing to do. Returns (old soft, new soft), or None when nothing changed."""
    try:
        import resource
    except ImportError:         # Windows
        return None
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return None
    inf = resource.RLIM_INFINITY
    if soft == inf:
        return None
    for target in (want, OPEN_FILES_MAC_CAP):
        if hard != inf:
            target = min(target, hard)
        if target <= soft:
            return None
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            return soft, target
        except (OSError, ValueError):   # macOS: above kern.maxfilesperproc (EINVAL); try OPEN_MAX
            continue
    return None


LISTEN_FDS_ENV = "GW_LISTEN_FDS"       # listening sockets a proxy process inherits from whoever started it
PORT_SHARING_ENV = "GW_PORT_SHARING"   # "reuseport" or "socket": overrides port_sharing()'s per-OS choice
FROM_STDIN = "stdin"    # LISTEN_FDS_ENV's value on Windows: the sockets come as the first line of stdin (share mode)


def port_sharing() -> str:
    """How several proxy processes share the agents' port.

    "reuseport": each process binds the port itself (SO_REUSEPORT). Linux's kernel spreads new connections across
    them. "socket": whoever starts them (the supervisor) binds the port once and every proxy accepts from that one
    listening socket, taking turns. macOS's kernel very likely doesn't spread SO_REUSEPORT connections (xnu's
    in_pcb.c lookup returns the first match: one process would get every agent; Nov 21, to be confirmed on the Mac
    mini), so macOS uses "socket". GW_PORT_SHARING overrides it (A/B runs, tests).

    "share": Windows (Nov 23: one proxy there saturated at 119 requests a second with 1,000 agents). Windows has
    neither SO_REUSEPORT nor inherited file numbers: the supervisor binds the port once, makes a copy of the socket
    for each proxy's process id (socket.share), and writes it as the first line of that proxy's stdin, a pipe only
    the two of them hold; the proxy rebuilds it (socket.fromshare) and they all accept from it. Always "share" on
    Windows: the override names the other systems' ways, which don't exist there."""
    if os.name == "nt":
        return "share"
    v = os.environ.get(PORT_SHARING_ENV, "").strip().lower()
    if v in ("reuseport", "socket"):
        return v
    return "socket" if sys.platform == "darwin" else "reuseport"


def share_line(socks: list, pid: int) -> bytes:
    """Windows ("share"): the listening sockets copied for process `pid` (socket.share: only that process can
    rebuild them), as one line for its stdin."""
    import base64
    return b",".join(base64.b64encode(s.share(pid)) for s in socks) + b"\n"


def _venv_launcher() -> bool:
    """Windows, run from source in a virtual environment: sys.executable is the venv's python.exe, a launcher that
    starts the real interpreter as its only child (the bundled program has none)."""
    if os.name != "nt" or getattr(sys, "frozen", False):
        return False
    base = getattr(sys, "_base_executable", sys.executable)
    return os.path.normcase(os.path.abspath(base)) != os.path.normcase(os.path.abspath(sys.executable))


def _children(pid: int) -> list[tuple[int, str]]:
    """Windows: (process id, program file name) of every process whose parent is pid (Toolhelp snapshot)."""
    import ctypes
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [w.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)      # TH32CS_SNAPPROCESS
    if not snap or snap == w.HANDLE(-1).value:
        return []
    kids = []
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.th32ParentProcessID == pid:
                kids.append((e.th32ProcessID, e.szExeFile))
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return kids


def _only_child(pid: int, children=None) -> int | None:
    """Windows: the one child of pid running the same program file as this interpreter (a venv launcher's real
    python.exe), or None (none yet, or several). Other children don't count: a launcher started without a console
    gets a console host (conhost.exe) child too, which made this "several" (no answer in 10 s) or, when it showed
    first, the process a socket copy was made for (Nov 23: "the handle is invalid" in the interpreter)."""
    want = os.path.basename(getattr(sys, "_base_executable", sys.executable)).lower()
    kids = [k for k, exe in (children or _children)(pid) if exe.lower() == want]
    return kids[0] if len(kids) == 1 else None


def share_target(pid: int, wait_s: float = 10.0, launcher=None, only_child=None) -> int:
    """The process id a socket copy for the child `pid` must name (share_line): pid itself, or, behind a venv's
    launcher (a source run on Windows; the load harness on the test PC), the interpreter it starts. A copy made
    for the launcher can't be used by the interpreter that reads the pipe."""
    import time
    if not (_venv_launcher() if launcher is None else launcher):
        return pid
    find = only_child or _only_child
    end = time.monotonic() + wait_s
    while True:
        kid = find(pid)
        if kid is not None:
            return kid
        if time.monotonic() >= end:
            raise OSError(f"the interpreter behind the launcher (process {pid}) didn't start")
        time.sleep(0.02)


def sockets_from_line(line: bytes) -> list:
    """The proxy's side of share_line: the listening sockets rebuilt from the supervisor's line."""
    import base64
    import socket
    parts = line.strip().split(b",") if line.strip() else []
    if not parts:
        raise OSError("the supervisor didn't send the agents' port (its stdin closed first)")
    return [socket.fromshare(base64.b64decode(p)) for p in parts]


def holds_v6_loopback() -> bool:
    """Whether the agents' port on 127.0.0.1 is also held on [::1] (listen_sockets). Windows (initech, Nov 26, 1.1
    list #7): with Gorilla Warden on 127.0.0.1:8790 only, another program could listen on [::1]:8790 (the fixer's
    re-check of 85fd918c, item 4a, shown on the test PC), and an agent set up by hand with "localhost" may try ::1
    first and reach that program instead. Linux and macOS have the same gap (same test, Nov 27) but aren't
    decided yet; GW_HOLD_V6_LOOPBACK=1/0 turns it on or off (tests, A/B runs) wherever Gorilla Warden binds the
    port itself (listen_sockets: the shared socket, one proxy, --workers 0, and in Linux's "reuseport" mode each
    proxy's own sockets)."""
    v = os.environ.get(HOLD_V6_ENV, "").strip()
    if v in ("0", "1"):
        return v == "1"
    return os.name == "nt"


HOLD_V6_ENV = "GW_HOLD_V6_LOOPBACK"


def _v6_loopback_socket(port: int, backlog: int, reuse_port: bool = False):
    """A listening socket on [::1]:port (IPv6-only, as listen_sockets' others), or (None, why not): this machine
    has no IPv6, or another program already listens there. Never stops a start: the agents' address
    (127.0.0.1) works either way."""
    import socket
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    except OSError as e:
        return None, e
    try:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if reuse_port:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        if hasattr(socket, "IPPROTO_IPV6"):
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind(("::1", port))
        s.listen(backlog)
    except OSError as e:
        s.close()
        return None, e
    return s, None


def listen_sockets(host: str | None, port: int, backlog: int = 128, v6_loopback: bool | None = None,
                   reuse_port: bool = False) -> list:
    """Bind and listen on every address `host` stands for, as asyncio's create_server (aiohttp's run_app) does:
    one socket per address ("localhost" is 127.0.0.1 and ::1; "" or None every address), SO_REUSEADDR on POSIX,
    IPv6 sockets IPv6-only, aiohttp's backlog. On Windows (no SO_REUSEADDR: there it would let another program
    take the port too) they reach the proxies through share_line.

    host "127.0.0.1" with v6_loopback (default holds_v6_loopback()): also [::1] on the same port, so no other
    program can listen there and an agent sent to "localhost" reaches Gorilla Warden on either address. Best
    effort: if [::1] can't be had, one line says so and the start goes on with 127.0.0.1 alone.

    reuse_port (Linux's "reuseport" mode, POSIX only): every socket also gets SO_REUSEPORT, as aiohttp's
    reuse_port=True gives it, so each proxy binds the same addresses itself and the kernel spreads connections;
    only processes of the same user can join (Linux), as before."""
    import socket
    infos = socket.getaddrinfo(host or None, port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
    socks = []
    try:
        for af, socktype, proto, _, addr in dict.fromkeys(infos):
            try:
                s = socket.socket(af, socktype, proto)
            except OSError:     # a family this machine doesn't have: asyncio skips it too
                continue
            socks.append(s)
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if reuse_port:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            if af == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s.bind(addr)
            s.listen(backlog)
    except BaseException:
        for s in socks:
            s.close()
        raise
    if not socks:
        raise OSError(f"no address to listen on for {host}:{port}")
    if host == "127.0.0.1" and (holds_v6_loopback() if v6_loopback is None else v6_loopback):
        real_port = socks[0].getsockname()[1]      # port 0: the one the system picked for 127.0.0.1
        v6, why = _v6_loopback_socket(real_port, backlog, reuse_port)
        if v6 is not None:
            socks.append(v6)
        else:
            print(f"Note: Gorilla Warden couldn't also listen on [::1]:{real_port} ({why}). Agents set up with "
                  f"127.0.0.1 are not affected; use 127.0.0.1, not localhost.", file=sys.stderr, flush=True)
    return socks


def inherited_sockets() -> list | None:
    """The listening sockets named in GW_LISTEN_FDS (file numbers passed by the supervisor), or None. The variable
    is removed so a program this process starts doesn't take them for its own. On Windows ("stdin"): rebuilt from
    the first line of stdin (share_line), read before anything else reads stdin (the stop pipe's watcher)."""
    v = os.environ.pop(LISTEN_FDS_ENV, "").strip()
    if not v:
        return None
    if v == FROM_STDIN:
        return sockets_from_line(sys.stdin.buffer.readline())
    import socket
    return [socket.socket(fileno=int(fd)) for fd in v.split(",")]


ACCEPT_WAIT_S = 0.25    # how often an accept thread looks at its stop flag while the port is quiet


class AcceptThreadSite(web.BaseSite):
    """Windows ("share"): serve connections that a thread of this process takes from a listening socket shared
    with the other proxy processes.

    The usual way (asyncio's create_server on Windows: one AcceptEx waiting in the I/O completion port at a time)
    gave every connection to ONE process (Nov 23, 1,000 agents: CPU [1.0, 620.1] s): Windows completes the most
    recently posted accept first, and the busy process posts its next one right away. Here each process waits in
    select() until a connection is waiting, then takes it with a non-blocking accept(): every waiting process
    wakes, and whichever gets there first has it. A busy process's thread has to win the GIL back from its event
    loop first (up to sys.getswitchinterval(), 5 ms), so the less busy process usually wins: the work spreads by
    load. The connection then goes to this process's event loop like any other (connect_accepted_socket)."""

    def __init__(self, runner: web.BaseRunner, socks: list) -> None:
        super().__init__(runner)
        self._socks = socks
        self._threads: list = []
        self._tasks: set = set()
        import threading
        self._stopping = threading.Event()

    @property
    def name(self) -> str:
        return ", ".join(f"shared {s.getsockname()[:2]}" for s in self._socks)

    async def start(self) -> None:
        await super().start()
        import threading
        loop = asyncio.get_running_loop()
        for s in self._socks:
            s.setblocking(False)
            t = threading.Thread(target=self._accept_loop, args=(s, loop), name="gw-accept", daemon=True)
            self._threads.append(t)
            t.start()

    def _accept_loop(self, s, loop) -> None:
        import select
        import time
        while not self._stopping.is_set():
            try:
                ready, _, _ = select.select([s], [], [], ACCEPT_WAIT_S)
                if not ready:
                    continue
                conn, _ = s.accept()
            except (BlockingIOError, InterruptedError):     # another process took it first
                continue
            except OSError:
                if self._stopping.is_set() or s.fileno() < 0:
                    return
                time.sleep(0.05)    # out of handles (EMFILE / WSAENOBUFS) or a reset before accept: try again
                continue
            try:
                loop.call_soon_threadsafe(self._serve, conn)
            except RuntimeError:    # the loop has closed: stopping
                conn.close()
                return

    def _serve(self, conn) -> None:
        if self._stopping.is_set():
            conn.close()
            return
        conn.setblocking(False)
        task = asyncio.get_running_loop().create_task(self._connect(conn))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _connect(self, conn) -> None:
        try:
            await asyncio.get_running_loop().connect_accepted_socket(self._runner.server, conn)
        except Exception:
            conn.close()

    async def stop(self) -> None:
        self._stopping.set()        # threads see it within ACCEPT_WAIT_S; the sockets stay open until then
        for t in self._threads:
            await asyncio.to_thread(t.join, 2 * ACCEPT_WAIT_S + 1)
        for s in self._socks:
            s.close()
        self._runner._unreg_site(self)


def run_app_shared(app: web.Application, socks: list, shutdown_timeout: float,
                   keepalive_timeout: float = 75.0) -> None:
    """web.run_app(app, sock=socks, print=None, access_log=None, ...), serving through AcceptThreadSite: the same
    runner settings and the same stop (GracefulExit or Ctrl+C ends the loop, then the runner's cleanup runs)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def main() -> None:
        runner = web.AppRunner(app, handle_signals=True, access_log=None, keepalive_timeout=keepalive_timeout,
                               shutdown_timeout=shutdown_timeout)
        await runner.setup()
        try:
            await AcceptThreadSite(runner, socks).start()
            while True:
                await asyncio.sleep(3600)
        finally:
            await runner.cleanup()

    task = loop.create_task(main())
    try:
        loop.run_until_complete(task)
    except (web.GracefulExit, KeyboardInterrupt):
        pass
    finally:
        try:
            if not task.done():
                task.cancel()
                try:
                    loop.run_until_complete(task)
                except (asyncio.CancelledError, web.GracefulExit, KeyboardInterrupt):
                    pass
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def run_app_on(app: web.Application, socks: list, shutdown_timeout: float) -> None:
    """Serve app on inherited listening sockets: accept threads on Windows ("share"), asyncio's own accept
    elsewhere."""
    if port_sharing() == "share" and os.environ.get(ACCEPT_ENV, "threads") != "asyncio":
        run_app_shared(app, socks, shutdown_timeout)
    else:
        web.run_app(app, sock=socks, print=None, access_log=None, shutdown_timeout=shutdown_timeout)


ACCEPT_ENV = "GW_SHARED_ACCEPT"     # "asyncio": Windows proxies accept the old way (A/B runs)
