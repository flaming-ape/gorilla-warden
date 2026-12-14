# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Gorilla Warden: start the proxy and the admin UI together.

    python -m gw.app                 # uses the per-user data folder
    python -m gw.app --data-dir DIR  # or a folder of your choice
    python -m gw.app --config FILE   # or an explicit config file

First start writes a config file into the data folder. Data folder:
  Windows  %APPDATA%\\GorillaWarden
  macOS    ~/Library/Application Support/GorillaWarden
  Linux    ~/.local/share/gorilla-warden (or $XDG_DATA_HOME)
"""
import argparse
import asyncio
import json
import os
import re
import signal
import sqlite3
import sys
import webbrowser

if sys.version_info < (3, 11):
    sys.exit("Gorilla Warden needs Python 3.11 or newer.")

from aiohttp import web  # noqa: E402

from . import alerts, config as config_mod, features, httpserver, settingscopy, tls  # noqa: E402
from .proxy import ENGINE, REGISTRY, make_app  # noqa: E402
from .store import private_path  # noqa: E402
from .ui import make_ui_app  # noqa: E402
from .vault import key_dir, write_key_file  # noqa: E402

DEFAULT_CONFIG = """# Gorilla Warden settings. Agents, connections, keys and limits are managed
# in the web UI; this file only holds server settings.

[server]
host = "127.0.0.1"     # proxy address agents send to; "0.0.0.0" lets other computers use it
port = 8790
db = "{db}"
key_path = "{key}"     # master key for stored API keys: kept OUTSIDE the data folder; back it up separately

[subscriptions]
enabled = false        # route subscription (Claude login / OAuth) traffic; off by default; builds without it (every beta build) refuse sign-ins whatever this says

[ui]
host = "127.0.0.1"     # the admin UI is only reachable from this computer
port = 8780

[upstreams]            # where agents without a connection are sent
anthropic = "https://api.anthropic.com"
openai = "https://api.openai.com"
google = "https://generativelanguage.googleapis.com"
allow_nonlocal = true

[rules]                # lossless bloat trimming + loop stop (the on/off switch is in the UI)
cache_markers = true
trim = true
loop_detect = true
loop_threshold = 6
"""


def data_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
        return os.path.join(base, "GorillaWarden")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/GorillaWarden")
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "gorilla-warden")


def toml_str(path: str) -> str:
    """A path for a "..." TOML string: Windows backslashes as "/"; a quote or control character in a folder name
    escaped (a '"' made a settings file that wouldn't load, so the app couldn't start); JSON's escapes are TOML's."""
    return json.dumps(path.replace("\\", "/"), ensure_ascii=False)[1:-1]


def ensure_config(ddir: str) -> str:
    # a relative --data-dir was written as a relative db path: started from another folder (or by --config), it
    # opened or made another, empty database there
    ddir = os.path.abspath(ddir)
    os.makedirs(ddir, exist_ok=True)
    private_path(ddir, 0o700)
    path = os.path.join(ddir, "gorilla-warden.toml")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(default_config().format(db=toml_str(os.path.join(ddir, "gorilla-warden.db")),
                                            key=toml_str(os.path.join(key_dir(), key_name(ddir)))))
    return path


def key_tag(folder: str) -> str:
    """12 hex characters naming a data folder's own master key file (master-<tag>.key)."""
    import hashlib
    return hashlib.sha256(os.path.normcase(os.path.abspath(folder)).encode()).hexdigest()[:12]


def key_name(folder: str) -> str:
    """The master key file a data folder gets (new folders, and the key move of older ones): the default
    folder's is master.key; any other folder gets its own, so that uninstall --purge of one install never
    deletes the key another install's stored API keys are locked with."""
    from .service import default_data_dir
    own = {os.path.normcase(os.path.abspath(d)) for d in (data_dir(), default_data_dir())}
    return "master.key" if os.path.normcase(os.path.abspath(folder)) in own else f"master-{key_tag(folder)}.key"


def setup_link(cfg, open_browser: bool) -> str | None:
    """Before the dashboard password is set: a one-time setup link (gw/setup.py) to open instead of the plain
    address, so the first visitor isn't just any local program. Made only when this start opens a browser, or in a
    container (printed to the container log): a service restart must not end the link the installer opened."""
    if not (open_browser or os.environ.get("GW_CONTAINER")):
        return None
    from . import setup
    try:
        return setup.mint_link(cfg)
    except (sqlite3.Error, OSError):
        return None


def open_dashboard(cfg, link: str | None, ui_url: str) -> None:
    if link:
        from . import setup
        try:
            setup.open_link(cfg, link)
            return
        except OSError:
            pass         # the redirect page can't be written: the plain address (the page then gives the hint)
    webbrowser.open(ui_url)


async def serve(cfg, open_browser: bool):
    proxy_app = make_app(cfg)
    ui_app = make_ui_app(cfg, proxy_app[REGISTRY], proxy_app[ENGINE].hub)
    ui_app["ui"].alerts.sender = alerts.desktop_sender(config_mod.local_url(cfg.ui_host, cfg.ui_port))
    runners = []
    for app, host, port in ((proxy_app, cfg.host, cfg.port), (ui_app, cfg.ui_host, cfg.ui_port)):
        # keepalive as web.run_app (aiohttp's own default is ~1 h); requests in flight get FINISH_S at a stop, as in
        # the role processes (aiohttp's own 60 s outlasts every service manager's stop)
        runner = web.AppRunner(app, access_log=None, keepalive_timeout=75, shutdown_timeout=FINISH_S)
        await runner.setup()
        if app is proxy_app and host == "127.0.0.1" and httpserver.holds_v6_loopback():
            for sock in httpserver.listen_sockets(host, port):     # [::1] too (httpserver.holds_v6_loopback)
                await web.SockSite(runner, sock).start()
        else:
            await web.TCPSite(runner, host, port).start()
        runners.append(runner)
    ui_url = config_mod.local_url(cfg.ui_host, cfg.ui_port)
    print(f"Gorilla Warden is running.\n  Dashboard: {ui_url}\n"
          f"  Agents send to: {config_mod.local_url(cfg.host, cfg.port)}\n"
          f"  Data: {os.path.dirname(os.path.abspath(cfg.db))}\n"
          f"  Certificates: checked by {tls.verifier()}\n"
          + (f"  Outbound proxy: {tls.proxy_label(cfg.outbound_proxy)}\n" if cfg.outbound_proxy else "") + "Press Ctrl+C to stop.",
          flush=True)
    link = setup_link(cfg, open_browser)
    if link:
        print(f"  First-run setup (one-time link): {link}", flush=True)
    if open_browser:
        open_dashboard(cfg, link, ui_url)
    stop = asyncio.Event()
    try:
        # SIGTERM (systemd, launchd, docker stop, kill) stops it the way Ctrl+C does: requests in flight finish and
        # the log rows still queued are written. Without it the process died at once, losing the rows of requests
        # answered in the last moments (seen Nov 2: a request answered ~0.1 s before the stop had no row)
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    except (NotImplementedError, AttributeError, RuntimeError):     # Windows: no SIGTERM from outside; Ctrl+C
        pass
    try:
        await stop.wait()
    finally:
        for r in runners:
            await r.cleanup()


WORKERS = 2     # proxy processes on one port, every system (Windows since Nov 23: httpserver.port_sharing "share")
# A role process stopping waits this long for requests in flight (a stream from a stuck provider never ends), then
# cuts them and writes its log rows. aiohttp waits it twice when a handler is stuck (for the request, then for the
# cut): its own 60 s made that 120 s, so the supervisor killed the process first and lost those rows. 2 x 4 s plus the
# rest of the shutdown fits inside STOP_WAIT_S.
FINISH_S = 4.0
STOP_WAIT_S = 12.0      # the supervisor's wait for its children, all together, before killing them. A whole stop
                        # must fit the service managers: systemd TimeoutStopSec=20 (gw/service.py), launchd ~20 s
# A role process's stop, worst case (reviewed Oct 13 after two red gates on stop timing):
#   requests in flight      FINISH_S, then cut and FINISH_S again for a handler slow to end  8.0 s (timers)
#   log rows (Store.close)  a lock-wait slice already running (Store.LOCK_SLICE_S) + the kept file  0.1 s + file
#                           (measured 0.10 s, at most 0.11 s with every core busy: KeptAtShutdownTest)
#   budget releases         after the rows are safe; holds left over expire anyway              <= 2.0 s
#   process exit            sessions, files                                                     well under 1 s
# Measured end to end (tests/test_stop_time.py, a stuck stream and a locked database): 8.2 s, 8.3 s with every
# core busy; it was 10.1 s (a 1 s lock slice, then a second 1 s try), 1.9 s from the kill. Now ~3.7 s of room, and
# Store.close waits for the rows rather than a timer. Shortening FINISH_S would cut agents' requests, not make the
# rows safer.
ORPHAN_KILL_S = STOP_WAIT_S + 3   # a role process left without its supervisor: SIGTERM, then this long to stop


def stop_on_pipe_close(app: web.Application) -> web.Application:
    """Windows: the supervisor asks a role process to stop by closing its stdin (see supervise); shut down
    the way SIGTERM does elsewhere, so in-flight requests finish and the request log is flushed. Also ends
    the process if the supervisor is gone."""
    if os.environ.get("GW_STOP_PIPE") != "1" or sys.stdin is None:
        return app
    import threading

    def graceful_exit():
        raise web.GracefulExit()

    async def start(app):
        loop = asyncio.get_running_loop()

        def watch():
            try:
                while sys.stdin.buffer.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            try:
                loop.call_soon_threadsafe(graceful_exit)
            except RuntimeError:        # already shutting down
                pass
        threading.Thread(target=watch, daemon=True, name="stop-pipe").start()
    app.on_startup.append(start)
    return app


def stop_once(app: web.Application) -> web.Application:
    """Linux/macOS: only the first SIGINT/SIGTERM starts the shutdown; later ones are ignored. A stop often
    reaches a role process twice: from the terminal (Ctrl+C goes to the whole group) or systemd (stop signals the
    whole cgroup), then from the supervisor's terminate(). aiohttp's own handler raised again mid-shutdown and
    cut off the requests it was waiting for. The supervisor still kills a process that doesn't end in time."""
    if os.name == "nt":
        return app
    import signal

    async def start(app):
        loop = asyncio.get_running_loop()
        asked = []

        def stop():
            if not asked:
                asked.append(True)
                raise web.GracefulExit()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)     # replaces aiohttp's (run_app removes it after its cleanup)
    app.on_startup.append(start)
    return app


def heartbeat(app: web.Application) -> web.Application:
    """Tell the supervisor this process's event loop still runs: rewrite a counter in the file it named
    (GW_HEARTBEAT) every GW_HEARTBEAT_S seconds, from the loop itself, so a blocked or deadlocked loop goes
    silent and Watchdog restarts the process. A file works the same on every OS."""
    path = os.environ.get("GW_HEARTBEAT")
    if not path:
        return app

    async def start(app):
        app["heartbeat"] = asyncio.get_running_loop().create_task(beat(path, float(os.environ.get("GW_HEARTBEAT_S", 2))))

    async def stop(app):
        app["heartbeat"].cancel()
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app


async def beat(path: str, every: float) -> None:
    n = 0
    while True:
        n += 1
        try:
            with open(path, "w", encoding="ascii") as f:
                f.write(str(n))
        except OSError:
            pass
        await asyncio.sleep(every)


def beat_folder(tmp: str | None = None) -> str:
    """A new folder for the roles' heartbeat files, named with the supervisor's pid. A supervisor that was killed
    (SIGKILL, power cut with a disk-backed temp folder) never removes its folder, so the start removes those whose
    supervisor is gone. A live one's (another instance, another user's) is left alone."""
    import re
    import shutil
    import tempfile
    from .updater import _alive
    tmp = tmp or tempfile.gettempdir()
    try:
        names = os.listdir(tmp)
    except OSError:
        names = []
    for n in names:
        m = re.fullmatch(r"gw-beat-(\d+)-.+", n)
        if m and int(m.group(1)) != os.getpid() and not _alive(int(m.group(1))):
            shutil.rmtree(os.path.join(tmp, n), ignore_errors=True)
    return tempfile.mkdtemp(prefix=f"gw-beat-{os.getpid()}-", dir=tmp)


class Watchdog:
    """The supervisor's side of heartbeat(): a role whose counter hasn't changed for `limit` seconds is hung (its
    event loop is blocked: it would keep its share of a shared port's new connections and answer none). Measured
    on the supervisor's own monotonic clock, never the file times; a gap in the supervisor's own ticks (a laptop
    asleep, the supervisor not scheduled) starts every count again, so a resume doesn't look like a hang. Before
    its first beat a role gets 4 x limit (imports and database set-up on a slow disk)."""
    PAUSE = 5.0     # the supervisor ticks every 0.1 s; a longer gap means it wasn't running
    GRACE = 5.0     # after terminate(), before kill()

    def __init__(self, limit: float, folder: str):
        self.limit, self.folder = limit, folder
        self.seen: dict[str, tuple] = {}      # name -> (last counter read or None, when it changed)
        self.last_tick = None

    def path(self, name: str) -> str:
        return os.path.join(self.folder, name.replace(" ", "-") + ".beat")

    def started(self, name: str, now: float) -> None:
        try:
            os.remove(self.path(name))
        except OSError:
            pass
        self.seen[name] = (None, now)

    def hung(self, now: float) -> list[str]:
        if self.last_tick is not None and now - self.last_tick > min(self.PAUSE, self.limit / 2):
            self.seen = {name: (old, now) for name, (old, _) in self.seen.items()}
        self.last_tick = now
        out = []
        for name, (old, since) in self.seen.items():
            try:
                with open(self.path(name), encoding="ascii") as f:
                    cur = f.read()
            except OSError:
                cur = ""
            if cur and cur != old:
                self.seen[name] = (cur, now)
            elif now - since > (self.limit if old else 4 * self.limit):
                out.append(name)
        return out


def run_proxy(cfg, reuse_port: bool):
    socks = httpserver.inherited_sockets()   # the supervisor's one listening socket (port_sharing() "socket"/"share")
    app = heartbeat(stop_on_pipe_close(stop_once(make_app(cfg))))
    if socks:
        httpserver.run_app_on(app, socks, shutdown_timeout=FINISH_S)
    elif cfg.host == "127.0.0.1" and httpserver.holds_v6_loopback():
        # one proxy (--workers 1), or each of Linux's "reuseport" proxies: [::1] too, as the shared port does
        # (httpserver.holds_v6_loopback)
        web.run_app(app, sock=httpserver.listen_sockets(cfg.host, cfg.port, reuse_port=reuse_port), print=None,
                    access_log=None, shutdown_timeout=FINISH_S)
    else:
        web.run_app(app, host=cfg.host, port=cfg.port, reuse_port=reuse_port, print=None, access_log=None,
                    shutdown_timeout=FINISH_S)


def run_ui(cfg):
    from .events import EventHub
    from .registry import Registry
    from .store import Store
    from .vault import Vault, open_vault
    Store(cfg.db, take_kept=False).close()   # make sure the log tables exist before the dashboard reads them
    registry = Registry(cfg.db, open_vault(cfg))
    ui_app = make_ui_app(cfg, registry, EventHub())
    ui_app["ui"].alerts.sender = alerts.desktop_sender(config_mod.local_url(cfg.ui_host, cfg.ui_port))
    web.run_app(heartbeat(stop_on_pipe_close(stop_once(ui_app))), host=cfg.ui_host, port=cfg.ui_port, print=None, access_log=None,
                shutdown_timeout=FINISH_S)


def run_admission(cfg):
    """One process that every proxy worker asks before sending (fair share, in-flight budgets)."""
    from .admission import Admission, make_admission_app
    web.run_app(heartbeat(stop_on_pipe_close(stop_once(make_admission_app(Admission(cfg.admission_max_wait_s),
                                                               os.environ.get("GW_RELAY_SECRET", ""))))),
                host="127.0.0.1", port=admission_port(cfg), print=None, access_log=None, shutdown_timeout=FINISH_S)


def exit_with_parent() -> None:
    """Linux/macOS: a role process stops by itself once its supervisor is gone. If the supervisor is killed
    outright (kill -9, outside systemd/launchd, which would clean up the group), the children kept the ports and
    served on with nothing to restart them, and the next start refused with "already running". Windows ties
    them to the supervisor with a job object instead."""
    want = os.environ.get("GW_SUPERVISOR_PID")
    if os.name == "nt" or not want:
        return
    import signal
    import threading
    import time

    def watch():
        while os.getppid() == int(want):
            time.sleep(1)
        os.kill(os.getpid(), signal.SIGTERM)   # aiohttp shuts down cleanly on SIGTERM
        # a blocked loop never runs that handler: it kept the shared port with nothing to restart it, and the next
        # start refused with "already running". A clean stop takes up to STOP_WAIT_S; past that, go anyway
        time.sleep(ORPHAN_KILL_S)
        os.kill(os.getpid(), signal.SIGKILL)
    threading.Thread(target=watch, daemon=True, name="exit-with-parent").start()


def admission_port(cfg) -> int:
    return cfg.admission_port or cfg.ui_port + 1


def migrate_key(config_path: str, cfg) -> None:
    """Older installs kept the master key inside the data folder, next to the database it unlocks. Move it
    to key_dir(): copy it there owner-only, check it still decrypts a stored secret, point the config at
    it, and only then delete the old copy. Runs once, in the parent process, before anything opens it."""
    import re
    if os.environ.get("GW_MASTER_KEY") or not cfg.key_path:
        return
    old = os.path.abspath(cfg.key_path)
    data = os.path.dirname(os.path.abspath(cfg.db))
    if os.path.dirname(old) != data or not os.path.exists(old):
        return
    with open(old, "rb") as f:
        key = f.read().strip()
    # master.key may already belong to another install of this user (another data folder, a test run): then
    # this folder's key gets a name of its own instead of refusing to start (which a service would retry forever).
    # A folder other than the default one goes to its own name straight away, as new folders do (key_name):
    # taking master.key would hand it to the default folder made later, whose purge would then delete it
    names = dict.fromkeys((key_name(data), f"master-{key_tag(data)}.key"))
    for new in (os.path.join(key_dir(), n) for n in names):
        if not os.path.exists(new):
            write_key_file(new, key)
            break
        with open(new, "rb") as f:
            if f.read().strip() == key:
                break
    else:
        sys.exit(f"Could not move the master key: {new} already exists with a different key. "
                 f"The key in use is still {old}; remove {new} if no other Gorilla Warden uses it, then start again.")
    from .registry import Registry
    from .vault import Vault
    try:
        Registry(cfg.db, Vault(new)).check_secrets()   # every stored key must still decrypt
    except Exception as e:
        sys.exit(f"Moved master key failed its check ({e}); the original is still at {old}.")
    with open(config_path, encoding="utf-8") as f:
        text = f.read()
    q = toml_str(new)
    text, n = re.subn(r'(?m)^[ \t]*key_path[ \t]*=.*$',    # TOML allows the line indented
                      lambda _m: f'key_path = "{q}"     # master key for stored API keys: kept OUTSIDE the data folder; '
                      'back it up separately', text)
    if n != 1:
        sys.exit(f"Could not update key_path in {config_path}; the key is at {new} and {old}.")
    tmp = config_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:    # a crash mid-write must not leave a cut-off config
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, config_path)
    except OSError as e:   # Windows: an editor or antivirus has the file open
        sys.exit(f"Could not update {config_path} ({e.strerror or e}); close any program that has it open and start "
                 f"again. The master key is still at {old}.")
    os.remove(old)
    cfg.key_path = new
    print(f"Moved the master key out of the data folder to {new}.", flush=True)


def _windows_job():
    """Windows: a job object that closes with this process, so the children never outlive the supervisor
    (orphans would keep the ports and make the restarted service fail). None elsewhere or without pywin32."""
    if os.name != "nt":
        return None
    try:
        import win32job
    except ImportError:
        return None
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    return job


def config_snapshot(path: str) -> dict:
    """The settings file as the supervisor started with it, for its processes (environment variable). A process
    restarted later (crash, hang) read the file again: after a hand edit it ran with other settings than the
    others (another database, port or limits), and an edit with a typo kept it failing at start (probe 34b).
    Edits take effect at the next start of the whole app, for every process at once."""
    import base64
    try:
        with open(path, "rb") as f:
            snap = base64.b64encode(f.read()).decode("ascii")
    except OSError:
        snap = ""
    if len(snap) > CONFIG_SNAPSHOT_MAX:
        snap = ""       # Windows limits one environment variable to 32,767 characters: past it no process could start
    return {"GW_CONFIG_DATA": snap}     # "" (never an inherited copy from another start): the file then


CONFIG_SNAPSHOT_MAX = 24_000


def role_config(path: str):
    """A role process's settings: the supervisor's snapshot if there is one, else the file."""
    import base64
    snap = os.environ.get("GW_CONFIG_DATA")
    return config_mod.load(path, data=base64.b64decode(snap) if snap else None)


def supervise(path: str, cfg, workers: int, open_browser: bool, stop_event=None, log=None,
              stop_pipe: bool = os.name == "nt"):
    """Run `workers` proxy processes (sharing the agents' port: httpserver.port_sharing) and one dashboard
    process; restart any that exits. Agents' SDKs retry dropped connections, so a crashed worker is
    usually invisible to them; with one worker the restart is the protection.

    Stopping: on Windows terminate() is TerminateProcess, so a child would lose its in-flight requests and
    the usage rows not yet written. There (stop_pipe) each child gets a stdin pipe and shuts down cleanly when
    it closes (run_role_app); terminate() is only the fallback. `log`: a file for the children's output (the
    Windows service, which has no console)."""
    import secrets
    import signal
    import subprocess
    import time
    # Create (or find) the master key here, once, before any child starts: the dashboard and the proxies
    # would otherwise race to create it on a fresh install (gw/vault.py _creation_lock is the second guard).
    try:
        from .vault import open_vault
        open_vault(cfg)
    except Exception as e:   # a child will report the same problem in plain English; don't block the start
        print(f"master key not ready yet: {e}", flush=True)
    secret = secrets.token_urlsafe(32)
    env = {**os.environ, "GW_RELAY_SECRET": secret, "GW_SUPERVISOR_PID": str(os.getpid()),
           "GW_EVENT_RELAY": f"http://127.0.0.1:{cfg.ui_port}/internal/events", **config_snapshot(path)}
    from .service import app_root, self_cmd
    base = self_cmd() + ["--config", path]
    cwd = app_root()        # python -m gw.app needs the app folder (a service may start us anywhere)
    specs = [("dashboard", base + ["--role", "ui"])]
    if cfg.admission and workers > 1:   # one process: it keeps the admission state itself
        env["GW_ADMISSION"] = f"http://127.0.0.1:{admission_port(cfg)}"
        env["GW_WORKERS"] = str(workers)    # each proxy's share of the limits if it must fall back
        specs.append(("admission", base + ["--role", "admission"]))
    specs += [
        (f"proxy {i + 1}", base + ["--role", "proxy"] + (["--shared-port"] if workers > 1 else []))
        for i in range(workers)]
    # port_sharing() "socket" (macOS) or "share" (Windows): the agents' port, bound once here, accepted from by
    # every proxy; "socket" passes its file number, "share" a copy for each proxy's process id on its stdin
    shared_socks = []
    sharing = httpserver.port_sharing() if workers > 1 else None
    socket_mode = sharing in ("socket", "share")

    def open_shared():
        shared_socks[:] = httpserver.listen_sockets(cfg.host, cfg.port)
        env[httpserver.LISTEN_FDS_ENV] = (httpserver.FROM_STDIN if sharing == "share"
                                          else ",".join(str(s.fileno()) for s in shared_socks))

    def close_shared():
        for s in shared_socks:
            s.close()
        shared_socks.clear()
    if socket_mode:
        open_shared()
    procs: dict[str, subprocess.Popen] = {}
    restarts: dict[str, list] = {name: [] for name, _ in specs}
    due: dict[str, float] = {}      # crash-looping roles -> when to start them again
    stopping = False

    job = _windows_job()

    out = {"stdout": log, "stderr": subprocess.STDOUT} if log is not None else {}
    if log is not None and os.name == "nt":
        out["creationflags"] = subprocess.CREATE_NO_WINDOW     # a service has no desktop to show consoles on
    if stop_pipe:
        env["GW_STOP_PIPE"] = "1"

    import shutil
    watchdog = Watchdog(cfg.hang_restart_s, beat_folder()) if cfg.hang_restart_s > 0 else None
    killing: dict[str, float] = {}      # hung roles asked to stop -> when; killed outright after GRACE

    def spawn(name, cmd):
        if socket_mode and name.startswith("proxy") and not shared_socks:
            # closed while every proxy was crash-looping (below): open it again for the one starting now
            try:
                open_shared()
            except OSError as e:
                print(f"{name} can't start: the agents' port {cfg.port} can't be opened again ({e}); retrying in 5 s",
                      flush=True)
                due[name] = time.monotonic() + 5
                return
            print(f"The agents' port {cfg.port} is open again.", flush=True)
        child_env = env
        if watchdog is not None:
            watchdog.started(name, time.monotonic())
            child_env = {**env, "GW_HEARTBEAT": watchdog.path(name),
                         "GW_HEARTBEAT_S": str(min(2.0, watchdog.limit / 10))}
        give = bool(shared_socks) and name.startswith("proxy")
        fds = {"pass_fds": [s.fileno() for s in shared_socks]} if give and sharing == "socket" else {}
        if not give:
            child_env = {k: v for k, v in child_env.items() if k != httpserver.LISTEN_FDS_ENV}
        by_stdin = give and sharing == "share"
        old = procs.get(name)
        if old is not None and old.stdin is not None:     # the exited one's pipe: not left open at every restart
            try:
                old.stdin.close()
            except OSError:
                pass
        procs[name] = p = subprocess.Popen(cmd, env=child_env, cwd=cwd,
                                           stdin=subprocess.PIPE if stop_pipe or by_stdin else None, **out, **fds)
        if job is not None:
            import win32job
            win32job.AssignProcessToJobObject(job, int(p._handle))
        if by_stdin:    # a copy only this process id can use, on a pipe only it reads; a fresh one at every start
            try:
                p.stdin.write(httpserver.share_line(shared_socks, httpserver.share_target(p.pid)))
                p.stdin.flush()
            except OSError as e:    # it died at once, or its interpreter never showed: the loop below restarts it
                print(f"{name} couldn't be given the agents' port ({e}); restarting", flush=True)
                p.kill()            # still waiting for the line, it would never serve: a new start, a new copy

    def stop(*_):
        nonlocal stopping
        stopping = True

    if stop_event is None:      # a Windows service stops us through stop_event instead (not the main thread)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
    for name, cmd in specs:
        spawn(name, cmd)
    from . import bugreport
    ddir = os.path.dirname(os.path.abspath(cfg.db))
    ui_url = config_mod.local_url(cfg.ui_host, cfg.ui_port)
    print(f"Gorilla Warden is running ({workers} proxy process{'es' if workers > 1 else ''} + dashboard).\n"
          f"  Dashboard: {ui_url}\n  Agents send to: {config_mod.local_url(cfg.host, cfg.port)}\n"
          f"  Data: {os.path.dirname(os.path.abspath(cfg.db))}\n"
          f"  Certificates: checked by {tls.verifier()}\n"
          + (f"  Outbound proxy: {tls.proxy_label(cfg.outbound_proxy)}\n" if cfg.outbound_proxy else "") + "Press Ctrl+C to stop.",
          flush=True)
    link = setup_link(cfg, open_browser)
    if link:
        print(f"  First-run setup (one-time link): {link}", flush=True)
    if open_browser:
        time.sleep(1.5)
        open_dashboard(cfg, link, ui_url)
    try:
        while not stopping and not (stop_event and stop_event.is_set()):
            time.sleep(0.1)
            if watchdog is not None:
                now = time.monotonic()
                for name in watchdog.hung(now):
                    if name not in killing and procs[name].poll() is None:
                        print(f"{name} stopped responding for {watchdog.limit:g} s; restarting", flush=True)
                        killing[name] = now
                        procs[name].terminate()     # a blocked loop can't run aiohttp's SIGTERM handler: kill() below
                for name, since in killing.items():
                    if now - since > watchdog.GRACE and procs[name].poll() is None:
                        procs[name].kill()
            for name, cmd in specs:
                p = procs[name]
                if p.poll() is None or stopping or (stop_event and stop_event.is_set()):
                    continue
                now = time.monotonic()      # not the wall clock: a clock change mustn't stretch the crash count
                if name in due:             # crash loop: waiting to retry this one; the others are still watched
                    if now < due[name]:
                        continue
                    del due[name]
                    spawn(name, cmd)
                    continue
                code = "hung" if killing.pop(name, None) is not None else p.returncode
                restarts[name] = [t for t in restarts[name] if now - t < 60] + [now]
                if len(restarts[name]) in (1, 11):   # for the dashboard's report offer: not every crash-loop turn
                    bugreport.record_crash(ddir, name.split()[0], code)
                if len(restarts[name]) > 10:   # crash loop: something is wrong; slow down and say so
                    print(f"{name} keeps exiting (code {code}); retrying in 5 s", flush=True)
                    due[name] = now + 5     # not a wait here: it held up the restart of every other process
                    if shared_socks and all(n in due for n, _ in specs if n.startswith("proxy")):
                        # no proxy left to accept: with the port still open, agents' connections would wait in
                        # the kernel's queue until their own timeout (minutes) instead of being refused at once,
                        # and the tray's check would say Warden is running
                        close_shared()
                        print(f"No proxy process is running: the agents' port {cfg.port} is closed until one starts "
                              "again, so agents are refused at once instead of waiting.", flush=True)
                    continue
                else:
                    print(f"{name} exited (code {p.returncode}); restarting", flush=True)
                spawn(name, cmd)
    finally:
        if stop_pipe:       # ask first: each child finishes its requests and writes its log rows
            for p in procs.values():
                try:
                    p.stdin.close()
                except OSError:
                    pass
            deadline = time.monotonic() + 15
            for p in procs.values():
                try:
                    p.wait(max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        # one deadline for all: a wait each added up (4 stuck proxies took 40 s, past systemd's 20 s)
        deadline = time.monotonic() + STOP_WAIT_S
        for p in procs.values():
            try:
                p.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(2)
                except subprocess.TimeoutExpired:
                    pass
        for p in procs.values():    # a "share" proxy's pipe without the stop pipe (tests): not left open
            if p.stdin is not None and not p.stdin.closed:
                try:
                    p.stdin.close()
                except OSError:
                    pass
        close_shared()
        if watchdog is not None:
            shutil.rmtree(watchdog.folder, ignore_errors=True)
        codes = ", ".join(f"{name} {p.returncode}" for name, p in procs.items())
        print(f"Stopped. (exit codes: {codes})", flush=True)     # 0 = shut down cleanly


def _bind_tries(cfg, workers: int) -> list[tuple[str, str, int, Exception | None]]:
    """(setting, host, port, the error binding it gave or None) for each port this start needs."""
    need = [("[server]", cfg.host, cfg.port), ("[ui]", cfg.ui_host, cfg.ui_port)]
    if cfg.admission and workers > 1:
        need.append(("[admission]", "127.0.0.1", admission_port(cfg)))
    return [(where, host, port, _bind_error(host, port)) for where, host, port in need]


def _bind_error(host: str, port: int) -> Exception | None:
    """Bind every address the host stands for, as asyncio's create_server (aiohttp's run_app) will: a name that
    has only an IPv6 address (ip6-localhost) was checked with an IPv4 socket and refused, though Warden would
    have started; "localhost" listens on ::1 too."""
    import socket
    try:
        infos = socket.getaddrinfo(host or None, port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
    except (OSError, UnicodeError, TypeError) as e:     # TypeError: a non-ASCII name idna can't encode
        return e
    for af, socktype, proto, _, addr in dict.fromkeys(infos):
        try:
            s = socket.socket(af, socktype, proto)
        except OSError:          # a family this machine doesn't have: asyncio skips it too
            continue
        try:
            if os.name != "nt":   # like aiohttp: ignore TIME_WAIT leftovers (on Windows this flag would steal)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if af == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)    # as asyncio: no dual stack
            s.bind(addr)
        except OSError as e:
            return e
        finally:
            s.close()
    return None


def _in_use(e) -> bool:
    """Another program listens there (a running Gorilla Warden: asyncio sets no exclusive-use flag on Windows,
    so a second copy gets 10048 there too)."""
    import errno
    import socket
    if not isinstance(e, OSError) or isinstance(e, socket.gaierror):
        return False
    return e.errno in (errno.EADDRINUSE, 10048) or getattr(e, "winerror", None) == 10048


def _win_denied(e) -> bool:
    """Windows' access denied (10013): a port in a range Windows reserved (Hyper-V, WSL, Docker) or one
    another program holds for its exclusive use."""
    return os.name == "nt" and isinstance(e, OSError) and (getattr(e, "winerror", None) == 10013 or e.errno == 10013)


def busy_ports(cfg, workers: int) -> list[int]:
    """Ports this start needs that another program already listens on. Checked before starting, because
    the proxies share their port (SO_REUSEPORT): a second copy run by the same user would otherwise join
    the running one's port and split its agents' traffic, while its dashboard crash-looped."""
    return [port for _, _, port, e in _bind_tries(cfg, workers) if e is not None and _in_use(e)]


def bind_problem(cfg, workers: int, path: str) -> str | None:
    """A port this start can't listen on for a reason other than another program using it. Each of these
    was reported as "port ... already in use, Gorilla Warden is probably already running", which sent the user
    looking for a second copy: a host name that doesn't resolve, an address this computer no longer has (its
    network address changed), a port below 1024 without administrator rights."""
    import errno
    import socket
    for where, host, port, e in _bind_tries(cfg, workers):
        if e is None or _in_use(e):
            continue
        start = f"Gorilla Warden can't start: it can't listen on {host}:{port} ({where} host and port in {path})"
        if isinstance(e, (socket.gaierror, UnicodeError, TypeError)):
            return (f"{start}: {host!r} isn't a name or address this computer knows. Use 127.0.0.1 (this "
                    "computer only) or one of this computer's own addresses.")
        if e.errno in (errno.EADDRNOTAVAIL, 10049) or getattr(e, "winerror", None) == 10049:
            return (f"{start}: {host} isn't an address of this computer (has its network address changed?). Use "
                    "127.0.0.1 (this computer only) or one of this computer's own addresses.")
        if _win_denied(e):
            return (f"{start}: Windows has reserved port {port}, or another program keeps it for itself. Use "
                    "another port (\"netsh interface ipv4 show excludedportrange protocol=tcp\" lists the reserved "
                    "ones).")
        if e.errno == errno.EACCES and port < 1024:
            return f"{start}: ports below 1024 need administrator rights. Use a port above 1024."
        return f"{start}: {e.strerror or e}."
    return None


def port_clash(cfg, workers: int, path: str) -> str | None:
    """Two of the ports this start needs are the same (e.g. the dashboard one below the proxy: the internal
    admission port is dashboard + 1). It used to pass the busy check and then fail and restart forever."""
    names = [("proxy", cfg.port), ("dashboard", cfg.ui_port)]
    if cfg.admission and workers > 1:
        names.append(("internal admission", admission_port(cfg)))
    for i, (a, pa) in enumerate(names):
        for b, pb in names[i + 1:]:
            if pa == pb:
                extra = (" The internal admission port is the dashboard port + 1 unless [admission] port is set."
                         if "admission" in b else "")
                return (f"Gorilla Warden can't start: the {a} port and the {b} port are both {pa}.{extra} "
                        f"Give them different ports in {path}.")
    return None


def exposure_problem(cfg, path: str) -> str | None:
    """The dashboard set to listen where other computers can reach it, without [ui] tls_handled (audit F-006,
    Initech, Nov 2): it has no HTTPS of its own, so its password, setup link and sign-ins would cross the network as
    plain text. Refused before anything starts."""
    if not config_mod.ui_exposed(cfg) or cfg.ui_tls_handled:
        return None
    return (f"Gorilla Warden can't start: the dashboard is set to listen on {cfg.ui_host or 'every address'} "
            f"([ui] host in {path}), which other computers can reach, and it has no HTTPS of its own: its "
            "password and sign-ins would cross the network as plain text. Either set host = \"127.0.0.1\" under "
            "[ui] (only this computer), or put HTTPS in front of it (a reverse proxy; or a container whose port "
            "is published on 127.0.0.1 only) and add tls_handled = true under [ui].")


def busy_message(busy: list[int], cfg, path: str) -> str:
    label = lambda p: (f"{p} (internal; the dashboard port + 1 unless [admission] port is set)"
                       if p == admission_port(cfg) and p not in (cfg.port, cfg.ui_port) else str(p))
    ports = (f"port {label(busy[0])} is" if len(busy) == 1 else
             f"ports {', '.join(map(label, busy[:-1]))} and {label(busy[-1])} are")
    return (f"Gorilla Warden can't start: {ports} already in use. Gorilla Warden is probably already "
            f"running: open http://127.0.0.1:{cfg.ui_port} to check. To run a second copy, give it "
            f"other ports in {path}.")


def db_problem(cfg) -> str | None:
    """The database can't be opened or made at all (its folder missing or not writable, a full disk): every
    process failed at start with a traceback, and the supervisor said "running" and restarted them forever. A
    locked or read-only database is not a problem here: Warden starts and says so on the dashboard."""
    import sqlite3
    folder = os.path.dirname(os.path.abspath(cfg.db))
    if not os.path.exists(cfg.db):
        # never made here: an empty file would hide a cut-off settings recovery (no database + .restoring) from
        # settingscopy.recover, and it would start with no settings
        if os.path.isdir(folder):
            import tempfile
            try:    # a file really written: a full disk or a read-only mount too, which access() doesn't see
                with tempfile.TemporaryFile(dir=folder) as f:
                    f.write(b"x" * 4096)
                    f.flush()
                    os.fsync(f.fileno())
                return None
            except OSError:
                pass
        why = "doesn't exist" if not os.path.isdir(folder) else "can't be written to (permissions, or a full disk)"
        return (f"the database {cfg.db} can't be opened or created: its folder {folder} {why}. "
                "Fix the folder, or set another db path in the settings file.")
    try:
        c = sqlite3.connect(cfg.db, timeout=1)    # it exists: nothing is created
        try:
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        finally:
            c.close()
    except sqlite3.Error as e:
        if getattr(e, "sqlite_errorname", "") != "SQLITE_CANTOPEN":
            return None
        why = "doesn't exist" if not os.path.isdir(folder) else "can't be written to (permissions, or a full disk)"
        return (f"the database {cfg.db} can't be opened or created: its folder {folder} {why}. "
                "Fix the folder, or set another db path in the settings file.")
    return None


def master_key_problem(cfg, create: bool = True) -> str | None:
    """Before any process starts: the master key must open the API keys already stored. A data folder moved or
    restored without its key used to get a new key quietly; every stored key then failed on each request
    (the agent got a bare 500) and two processes could race to write the new key. Also makes the key here,
    once, for a new install. None = fine, else a plain-English message."""
    import sqlite3
    from .registry import Registry
    from .vault import StoreUnavailable, open_vault
    stored = 0
    if os.path.exists(cfg.db):
        try:
            db = sqlite3.connect(cfg.db)
            try:
                stored = db.execute("SELECT COUNT(*) FROM connections WHERE secret IS NOT NULL").fetchone()[0]
            finally:
                db.close()
        except sqlite3.DatabaseError as e:
            if "no such table" not in str(e):
                return (f"The database {cfg.db} is damaged or isn't a Gorilla Warden database ({e}). Move it "
                        f"aside to start fresh (its settings and history are lost), or restore a backup.")
    try:
        vault = open_vault(cfg, create=create and not stored)
    except RuntimeError as e:
        if not stored or isinstance(e, StoreUnavailable):   # the key is fine, only out of reach for now
            return str(e)
        return (f"{e}\nYour {stored} saved API key(s) were locked with that master key. Put it back (copy master.key "
                f"from the old computer or backup), or move the database {cfg.db} aside and add the keys again.")
    if stored:
        try:
            Registry(cfg.db, vault).check_secrets()
        except ValueError:
            return (f"The master key ({vault.where}) doesn't open the {stored} API key(s) saved in {cfg.db}: "
                    "they were saved with another key. Put the original master key back, or move the database "
                    "aside and add the keys again.")
    return None


def default_config() -> str:
    """The settings file for a new install. A build without subscription pass-through (every release build: API keys
    only) leaves out the [subscriptions] section, which does nothing there (initech, Nov 12 evening: no subscription
    words in a release build)."""
    if features.SUBSCRIPTIONS:
        return DEFAULT_CONFIG
    return re.sub(r"\[subscriptions\]\n[^\n]*\n\n", "", DEFAULT_CONFIG)


def subscription_notice(cfg, path: str) -> str | None:
    """Releases before 0.5 passed sign-in (subscription) traffic through with no setting for it; now it is off
    unless `[subscriptions] enabled = true`. An install upgraded with such traffic in its recent history would
    see those agents refused with no word at start-up: say so, once per start. None = nothing to say."""
    import sqlite3
    import time
    if (cfg.allow_subscriptions and features.SUBSCRIPTIONS) or not os.path.exists(cfg.db):
        return None
    try:
        # percent-encoded: a "#", "?" or "%" in a folder name (da#ta) cut or changed the path, so the note was
        # never shown and an empty database was made at the cut-off path (probe round 31). SQLite decodes %XX on
        # every platform, so a Windows path (C:\..., \\server\share) comes through as written.
        from urllib.parse import quote
        con = sqlite3.connect(f"file:{quote(os.path.abspath(cfg.db), safe='/')}?mode=ro", uri=True)
        try:
            try:    # switched on in the dashboard: nothing to say (a build without pass-through refuses them anyway)
                if features.SUBSCRIPTIONS and (con.execute("SELECT value FROM ui_settings WHERE key='subscriptions'").fetchone() or [""])[0] == "on":
                    return None
            except sqlite3.Error:
                pass
            n = con.execute("SELECT COUNT(*) FROM requests WHERE billing = 'subscription' AND status = 200 AND ts > ?",
                            (time.time() - 30 * 86400,)).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not n:
        return None
    if not features.SUBSCRIPTIONS:      # no switch to point at (and no subscription words) in a release build
        return (f"Note: {n} request(s) in the last 30 days came from an agent signed in to its provider account "
                f"instead of using an API key. This version of Gorilla Warden works with API keys only, so those "
                f"agents will now be refused. Add them with an API key on the dashboard (Add/Remove AI Agent).")
    return (f"Note: {n} request(s) in the last 30 days came from a subscription (sign-in) login, "
            f"but subscription pass-through is switched off, so those agents will now be refused. "
            f"To keep them working: 1. Open the Gorilla Warden dashboard. 2. Go to Settings, Subscriptions. 3. Switch "
            f"on Subscription pass-through.\nAdvanced: or add [subscriptions] enabled = true to {path} and restart.")


def _windows() -> bool:
    return os.name == "nt"


def publish(cfg, service_body: bool = False) -> None:
    """The service's addresses where every user's tray reads them (gw/service.py publish_addresses). The trays of
    the Linux/macOS system service decide from these that they serve it (tray_linux.for_system_service): only
    then do they report each user's programs, offer Set dashboard password (macOS) and take Update now. The initech's
    MacBook, Nov 18: only the Windows service body published them, so on a Mac none of that appeared. A per-user
    install has no such folder it may write: nothing happens there.
    On Windows only the service body publishes (service_body=True): there the addresses go to HKLM, and a zip, a
    scratch copy or a dev start run as an administrator would otherwise point the installed tray at its ports."""
    if _windows() and not service_body:
        return
    try:
        from .service import publish_addresses
        publish_addresses(config_mod.local_url(cfg.host, cfg.port), config_mod.local_url(cfg.ui_host, cfg.ui_port))
    except (ImportError, OSError):
        pass    # the trays then read the defaults, as before


def run_service(ddir: str, stop_event):
    """Windows service body (gw/winservice.py): the supervisor, stopped through stop_event. Busy ports are
    an error exit (logged in the Event Log), so Windows' restart actions retry instead of the service
    showing "running" while its processes fail."""
    path = ensure_config(ddir)
    cfg = config_mod.load(path)
    problem = port_clash(cfg, WORKERS, path)
    if problem:
        raise RuntimeError(problem)
    problem = exposure_problem(cfg, path)
    if problem:
        raise RuntimeError(problem)
    busy = busy_ports(cfg, WORKERS)
    if busy:
        raise RuntimeError(busy_message(busy, cfg, path))
    problem = bind_problem(cfg, WORKERS, path)
    if problem:
        raise RuntimeError(problem)
    problem = db_problem(cfg)
    if problem:
        raise RuntimeError(problem)
    problem, recovered = settingscopy.recover(cfg.db)
    if problem:
        raise RuntimeError(problem)
    # the log is open before the master key is read or made, so a retried key read is logged there (initech, Nov 26)
    log = open_service_log(ddir)
    sys.stdout = sys.stderr = NeverRaise(log)    # a service has no console: print() went nowhere
    migrate_key(path, cfg)   # after recover: it reads the database
    problem = master_key_problem(cfg)
    if problem:
        raise RuntimeError(problem)
    note = subscription_notice(cfg, path)
    publish(cfg, service_body=True)
    for n in (recovered, note, config_mod.exposure_warning(cfg)):
        if n:
            print(n, flush=True)
    try:
        supervise(path, cfg, WORKERS, False, stop_event, log=log)
    finally:
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
        log.close()


SERVICE_LOG = "gorilla-warden.log"
SERVICE_LOG_MAX = 5 * 1024 * 1024


class NeverRaise:
    """stdout/stderr whose writes never raise. Log files sit on the data disk (the Windows service's, macOS's
    launchd log): when it filled up, print() raised OSError, and one print in the supervisor's restart loop
    stopped the whole service, one in a proxy's request-log writer stopped all logging. The lines are lost;
    the dashboard still says what's wrong with the disk."""

    def __init__(self, f):
        self._f = f

    def write(self, s):
        try:
            return self._f.write(s)
        except (OSError, ValueError):
            return len(s)

    def flush(self):
        try:
            self._f.flush()
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self._f, name)


def open_service_log(ddir: str):
    """The Windows service's log (its own messages and its processes' output: crashes, restarts, dropped
    log rows), in the data folder. Over 5 MB at start, it is renamed .1 (replacing the older one). Not rotated
    while the service runs: the processes write to the inherited handle, which Windows won't let us rename. What
    goes in is small (start-up, restarts, warnings; no line per request), so one run stays small."""
    path = os.path.join(ddir, SERVICE_LOG)
    try:
        if os.path.getsize(path) > SERVICE_LOG_MAX:
            os.replace(path, path + ".1")
    except OSError:
        pass
    return open(path, "a", encoding="utf-8", errors="replace", buffering=1)


def main():
    for name in ("stdout", "stderr"):     # every process: the supervisor, its children, the single-process mode
        f = getattr(sys, name)
        if f is not None and not isinstance(f, NeverRaise):
            setattr(sys, name, NeverRaise(f))
    if sys.argv[1:2] == ["service"]:        # gorilla-warden service install | uninstall | status
        from . import service
        sys.exit(service.main(sys.argv[2:]))
    if sys.argv[1:2] == ["update"]:         # gorilla-warden update apply (automatic updates' switch; gw/updater.py)
        from . import updater
        sys.exit(updater.main(sys.argv[2:]))
    if sys.argv[1:2] == ["admin"]:          # gorilla-warden admin list | add-agent | reset-password ... (gw/admin.py)
        from . import admin
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        sys.exit(admin.main())
    if sys.argv[1:2] == ["setup-link"]:     # gorilla-warden setup-link [--open]: one-time first-run link (gw/setup.py)
        from . import setup
        sys.exit(setup.main(sys.argv[2:]))
    if sys.argv[1:2] == ["connect"]:        # gorilla-warden connect status | connect <program> | disconnect --all
        from . import connect
        sys.exit(connect.main(sys.argv[2:]))
    if sys.argv[1:2] == ["tray"]:           # tray icon for the signed-in user (gw/tray.py, gw/tray_linux.py, gw/tray_mac.py)
        if sys.platform.startswith("linux"):
            from . import tray, tray_linux
            ddir = sys.argv[2] if len(sys.argv) > 2 else None      # the user's own folder on Linux: its log goes there
            return sys.exit(tray_linux.run(*tray.urls(ddir), log_dir=ddir))
        if sys.platform == "darwin":
            from . import tray, tray_mac
            ddir = sys.argv[2] if len(sys.argv) > 2 else None      # the LaunchAgent passes the service's folder
            return sys.exit(tray_mac.run(*tray.urls(ddir), log_dir=ddir))
        if os.name != "nt":
            sys.exit("The tray icon is for Windows, macOS and Linux.")
        import ctypes
        ctypes.windll.kernel32.FreeConsole()    # the zip install's entry; installers use gorilla-warden-tray.exe
        from . import tray
        return tray.main(sys.argv[2:])
    ap = argparse.ArgumentParser(description="Gorilla Warden: spend and usage control for your AI agents")
    ap.add_argument("--config", help="config file (default: the one in the data folder)")
    ap.add_argument("--data-dir", help=f"data folder (default: {data_dir()})")
    ap.add_argument("--no-browser", action="store_true", help="don't open the dashboard in a browser")
    ap.add_argument("--workers", type=int, default=WORKERS,
                    help="proxy processes (default 2). 0 = everything in one process")
    ap.add_argument("--role", choices=["proxy", "ui", "admission"], help=argparse.SUPPRESS)
    ap.add_argument("--shared-port", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--windows-service", action="store_true", help=argparse.SUPPRESS)  # started by Windows
    ap.add_argument("--windows-switch-resume", action="store_true", help=argparse.SUPPRESS)  # gw/updater_win.py
    a = ap.parse_args()
    httpserver.raise_open_file_limit()     # before any role process starts: they inherit it
    if a.windows_switch_resume:
        from . import winservice
        from .service import default_data_dir
        return winservice.dispatch_resume(a.data_dir or default_data_dir())
    if a.windows_service:
        from . import winservice
        from .service import default_data_dir
        return winservice.dispatch(a.data_dir or default_data_dir())
    from . import service as service_mod
    problem = service_mod.service_account_problem()     # the system service with extra groups won't run (audit 2, F-002)
    if problem:
        sys.exit(problem)
    try:
        path = a.config or ensure_config(a.data_dir or data_dir())
    except OSError as e:
        sys.exit(f"Gorilla Warden can't create or use its data folder {a.data_dir or data_dir()}: "
                 f"{e.strerror or e}. Choose another folder with --data-dir, or fix the folder's permissions.")
    try:
        cfg = role_config(path) if a.role else config_mod.load(path)
    except config_mod.ConfigError as e:
        sys.exit(f"Gorilla Warden can't start: {e}")
    except OSError as e:    # --config naming a missing or unreadable file was a traceback
        sys.exit(f"Gorilla Warden can't start: can't read the settings file {path}: {e.strerror or e}")
    if not a.role:          # parent only: the role processes start after this and read the updated config
        clash = port_clash(cfg, a.workers, path)
        if clash:
            sys.exit(clash)
        problem = exposure_problem(cfg, path)
        if problem:
            sys.exit(problem)
        busy = busy_ports(cfg, a.workers)   # before the key move: never change a running install's files
        if busy:
            sys.exit(busy_message(busy, cfg, path))
        problem = bind_problem(cfg, a.workers, path)
        if problem:
            sys.exit(problem)
        problem = db_problem(cfg)
        if problem:
            sys.exit(f"Gorilla Warden can't start: {problem}")
        problem, recovered = settingscopy.recover(cfg.db)   # before any process opens the database
        if problem:
            sys.exit(f"Gorilla Warden can't start: {problem}")
        if recovered:
            print(recovered, flush=True)
        migrate_key(path, cfg)   # after recover: it reads the database
        problem = master_key_problem(cfg)
        if problem:
            sys.exit(f"Gorilla Warden can't start: {problem}")
        note = subscription_notice(cfg, path)
        if note:
            print(note, flush=True)
        publish(cfg)          # the Linux/macOS system service (the Windows one: run_service)
        if config_mod.exposure_warning(cfg):
            print(config_mod.exposure_warning(cfg), flush=True)
        from .guard import reservation_warnings
        # a config agent's format follows the path it calls, so any model may come without an answer length: all
        # are checked (the dashboard skips those its connection's format always sets)
        for key, ac in cfg.agents.items():   # Initech, Nov 5, #5 fix 1: checked against the entry's model list
            for w in reservation_warnings(ac, ac.allowed_models):
                print(f"[agents.\"{key}\"]: " + w.replace("choose an answer cap below", "set answer_cap"), flush=True)
    if a.role:
        exit_with_parent()
    try:
        if a.role == "proxy":
            run_proxy(cfg, a.shared_port)
        elif a.role == "ui":
            run_ui(cfg)
        elif a.role == "admission":
            run_admission(cfg)
        elif a.workers <= 0:
            asyncio.run(serve(cfg, not a.no_browser))
        else:
            supervise(path, cfg, a.workers, not a.no_browser)
    except KeyboardInterrupt:
        print("Stopped.")
    except OSError as e:
        sys.exit(f"Gorilla Warden couldn't start: another program may be using port {cfg.port} or {cfg.ui_port}. "
                 f"Close that program, then start Gorilla Warden again.\nDetails: {e}")


if __name__ == "__main__":
    main()
