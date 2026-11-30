# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Command-line admin for Gorilla Warden (same data as the web UI).

    python -m gw.admin list
    python -m gw.admin add-connection --name "Local Ollama" --kind api --provider openai_compatible \\
                                      --base-url http://127.0.0.1:11434 [--no-key]
    python -m gw.admin add-agent --tenant initech --team pilot --name hermes --connection "Local Ollama" \\
                                 --set on_limit=block --set max_tokens_per_day=2000000
    python -m gw.admin rotate-token --agent initech/hermes
    sudo python -m gw.admin reset-password # forgotten dashboard password (admin only): new setup link
    sudo gorilla-warden admin password-dialog --for USER [--only-if-unset]   # macOS system install: a dialog

API keys are typed at a hidden prompt (never as a command-line argument,
which would land in shell history). Agent tokens are printed once.
"""
import argparse
import getpass
import json
import math
import os
import sqlite3
import subprocess
import sys
import time

from . import config as config_mod
from . import settingscopy
from .app import data_dir, ensure_config, master_key_problem
from .registry import Registry, RegistryError, _fold
from .providers.catalog import CATALOG as PROVIDERS
from .vault import Vault, open_vault


def parse_value(v: str):
    try:
        x = json.loads(v)
    except ValueError:
        return v
    if isinstance(x, float) and not math.isfinite(x):   # 1e999, NaN: stored as Infinity/NaN, which isn't JSON
        raise RegistryError(f"{v!r} is not a usable number")
    return x


def main():
    ap = argparse.ArgumentParser(description="Gorilla Warden admin")
    ap.add_argument("--config")
    ap.add_argument("--data-dir")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    c = sub.add_parser("add-connection")
    c.add_argument("--name", required=True)
    c.add_argument("--kind", choices=["api", "subscription"], required=True)
    c.add_argument("--provider", choices=list(PROVIDERS), required=True)
    c.add_argument("--base-url", default="")
    c.add_argument("--plan", default="")
    c.add_argument("--no-key", action="store_true", help="API connection to a local server that needs no key")
    a = sub.add_parser("add-agent")
    a.add_argument("--tenant", required=True)
    a.add_argument("--team", default="default")
    a.add_argument("--name", required=True)
    a.add_argument("--connection", help="connection name")
    a.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="limit or setting")
    r = sub.add_parser("rotate-token")
    r.add_argument("--agent", required=True, help="tenant/name")
    p = sub.add_parser("reset-password", help="forgotten dashboard password: needs administrator approval (sudo); "
                       "prints a new one-time setup link")
    for x in (p,):   # accepted after the command too: `admin reset-password --data-dir X`
        x.add_argument("--config", dest="sub_config")
        x.add_argument("--data-dir", dest="sub_data_dir")
    p.add_argument("--type-password", action="store_true", help="type the new password here instead of a link")
    p.add_argument("--open", action="store_true", help="Windows: open the new setup link in the browser")
    d = sub.add_parser("password-dialog", help="macOS system install, as root: ask USER for the dashboard password in "
                       "a dialog on their screen and set it (the .pkg at first install; the menu-bar item)")
    d.add_argument("--for", dest="for_user", required=True, metavar="USER")
    d.add_argument("--only-if-unset", action="store_true", help="do nothing (exit 4) when a password is set")
    d.add_argument("--data-dir", dest="sub_data_dir")
    d.add_argument("--within", type=float, metavar="SECONDS", help="every window gone within this time (the Installer)")
    args = ap.parse_args()
    if args.cmd == "password-dialog":
        sys.exit(password_dialog(args.for_user, args.sub_data_dir or args.data_dir, args.only_if_unset,
                                 within=args.within))
    if args.cmd == "reset-password":   # needs no master key (works where the key is in the service's own store)
        return reset_password(args.sub_config or args.config, args.sub_data_dir or args.data_dir, args.type_password,
                              args.open)

    if not args.config and args.cmd in ("list", "rotate-token"):   # these only read: a mistyped folder made a new install
        cfg_path = os.path.join(args.data_dir or data_dir(), "gorilla-warden.toml")
        if not os.path.exists(cfg_path):
            sys.exit(f"error: no Gorilla Warden settings at {cfg_path} (use --data-dir or --config for the right install)")
    try:
        cfg = config_mod.load(args.config or ensure_config(args.data_dir or data_dir()))
    except config_mod.ConfigError as e:
        sys.exit(str(e))
    except OSError as e:    # a mistyped --config was a traceback
        sys.exit(f"error: can't read the settings file {e.filename or args.config}: {e.strerror or e}")
    why = settingscopy.damaged(cfg.db)     # reads only
    if why:
        sys.exit(f"error: the database {cfg.db} is damaged ({why}). Start Gorilla Warden: it recovers the settings from the "
                 "dashboard's copy if there is one, or says what to do.")
    if args.cmd == "add-connection":
        # a key saved under a master key that doesn't open the stored ones leaves no master key that opens all;
        # never make a key here for an existing install (a service's key may be in another account's store)
        problem = master_key_problem(cfg, create=not os.path.exists(cfg.db))
        if problem:
            sys.exit(problem)
    try:    # an existing install already has its key: never make a second one that can't read its stored keys
        vault = open_vault(cfg, create=not os.path.exists(cfg.db))
    except RuntimeError as e:
        sys.exit(str(e))
    try:
        reg = Registry(cfg.db, vault)
    except sqlite3.DatabaseError as e:
        if busy(e):
            sys.exit(busy_message(cfg))
        sys.exit(f"error: the database {cfg.db} is damaged or isn't a Gorilla Warden database. Starting "
                 f"Gorilla Warden recovers its settings from the dashboard's copy, if there is one.\nDetails: {e}")
    try:
        if args.cmd == "list":
            for x in reg.connections():
                print(f"connection {x.id}: {x.name} [{x.kind}, {x.provider}] -> {x.base_url}"
                      + (f" key {x.key_hint}" if x.key_hint else ""))
            for x in reg.agents():
                print(f"agent {x.id}: {x.tenant}/{x.name} team={x.team} connection={x.connection_id} "
                      f"{'enabled' if x.enabled else 'DISABLED'} settings={json.dumps(x.settings)}")
        elif args.cmd == "add-connection":
            key = ""
            if args.kind == "api" and not args.no_key:
                key = ask("API key (hidden): ")
            cid = reg.add_connection(args.name, args.kind, args.provider, args.base_url, key, args.plan)
            print(f"connection {cid} added")
        elif args.cmd == "add-agent":
            conn = None
            if args.connection:
                conn = next((x for x in reg.connections() if x.name == args.connection), None)
                if not conn:
                    raise RegistryError(f"no connection named {args.connection!r}")
            bad = [kv for kv in args.set if "=" not in kv]
            if bad:
                raise RegistryError(f"--set needs KEY=VALUE, got {bad[0]!r}")
            settings = dict(kv.split("=", 1) for kv in args.set)
            aid, token = reg.add_agent(args.tenant, args.team, args.name, conn.id if conn else None,
                                       {k: parse_value(v) for k, v in settings.items()})
            print(f"agent {aid} added")
            if token:
                print(f"token (shown once): {token}")
        elif args.cmd == "rotate-token":
            if "/" not in args.agent:
                raise RegistryError(f"--agent needs tenant/name, got {args.agent!r}")
            tenant, name = args.agent.split("/", 1)
            want = _fold(tenant, name)     # one agent in any case, as everywhere else; but the exact name first, as
            # the proxy does: names may differ only by case, and initech/bot rotated INITECH/BOT's token (listed first)
            agents = reg.agents()
            agent = (next((x for x in agents if (x.tenant, x.name) == (tenant.strip(), name.strip())), None)
                     or next((x for x in agents if _fold(x.tenant, x.name) == want), None))
            if not agent:
                raise RegistryError(f"no agent {args.agent}")
            print(f"new token (shown once): {reg.rotate_token(agent.id)}")
    except RegistryError as e:
        sys.exit(f"error: {e}")
    except sqlite3.DatabaseError as e:
        if busy(e):
            sys.exit(busy_message(cfg))
        sys.exit(f"error: the database {cfg.db} can't be read. Start Gorilla Warden: it recovers the settings "
                 f"from the dashboard's copy if there is one, or says what to do.\nDetails: {e}")


def busy(e: BaseException) -> bool:
    """Another program holds the database's lock (the dashboard writing, a backup); not damage."""
    return isinstance(e, sqlite3.OperationalError) and ("locked" in str(e) or "busy" in str(e))


def busy_message(cfg) -> str:
    # was "damaged or isn't a Gorilla Warden database", which sent people to recover a healthy database
    return (f"error: the database {cfg.db} is busy (another program, such as a running Gorilla Warden, is writing "
            "to it). Try again in a moment.")


def ask(prompt: str) -> str:
    """A hidden prompt; no input (stdin closed) or Ctrl-C was a traceback."""
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        sys.exit("\ncancelled")


def is_admin() -> bool:
    """Running with the computer's administrator approval: root (sudo) on macOS/Linux, an elevated process (the UAC
    "Yes") on Windows. A program running as the normal user, such as a stopped agent, has neither."""
    if os.name == "nt":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (OSError, AttributeError):
            return False
    return os.geteuid() == 0


def admin_needed() -> str:
    """How to get the administrator approval reset-password asks for, in plain words."""
    if os.name == "nt":
        return ("error: resetting the dashboard password needs this computer's administrator approval. Open "
                "\"Gorilla Warden – Reset password\" from the Start menu and click Yes, or run this command in a "
                "Command Prompt opened as administrator. Nothing was changed.")
    return ("error: resetting the dashboard password needs this computer's administrator approval. Run it with "
            "sudo: sudo gorilla-warden admin reset-password. Nothing was changed.")


def sudo_home() -> str | None:
    """macOS/Linux under sudo: the home of the user who ran sudo. sudo gives root's own home, where a per-user
    install's service and data folder aren't."""
    user = os.environ.get("SUDO_USER")
    if os.name == "nt" or os.geteuid() != 0 or not user or user == "root":
        return None
    try:
        import pwd
        return pwd.getpwnam(user).pw_dir
    except (KeyError, ImportError):
        return None


def default_data_dir(home: str | None) -> str:
    """data_dir() for another user's home (the sudo caller's)."""
    if not home:
        return data_dir()
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "GorillaWarden")
    return os.path.join(home, ".local", "share", "gorilla-warden")


class as_owner:
    """As root on macOS/Linux, act as the owner of the data folder while writing to the database: files SQLite makes
    next to it (-wal, -shm, a journal) belong to that account, not root, so the service can still write them.
    Under sudo the folder must be the calling user's or the system service's: its path comes from settings the
    user's programs can write, and root itself writing a database there could change any SQLite file on the computer
    (the Nov 14 review). Without sudo (root's own shell, a container) root's folders are accepted as before."""
    def __init__(self, folder: str):
        self.st = None
        if os.name != "nt" and os.geteuid() == 0:
            st = os.stat(folder)
            if os.environ.get("SUDO_USER") and st.st_uid not in owners_allowed():
                raise PermissionError(f"{folder} belongs to neither {os.environ['SUDO_USER']} nor Gorilla Warden's "
                                      "own account, so nothing was changed there. Use --data-dir for the right "
                                      "install.")
            if st.st_uid != 0:
                self.st = st

    def __enter__(self):
        if self.st:
            self.groups = os.getgroups()
            os.setgroups([])           # root's other groups too: only the owner's rights while writing
            os.setegid(self.st.st_gid)
            os.seteuid(self.st.st_uid)
        return self

    def __exit__(self, *exc):
        if self.st:
            os.seteuid(0)
            os.setegid(0)
            restore_groups(self.groups)
        return False


def restore_groups(groups: list[int], setgroups=None, initgroups=None) -> None:
    """Root's own groups back after acting as an owner. macOS: getgroups() lists every group root is in (more
    than 16 there), but setgroups() takes at most 16, "ValueError: too many groups" (the initech's MacBook, Nov 18: the
    password reset crashed after saving, and the installer's password step crashed before its window). There
    initgroups() gives root its full membership back, as at login."""
    setgroups = setgroups or os.setgroups
    try:
        setgroups(groups)
    except ValueError:
        import pwd
        (initgroups or os.initgroups)(pwd.getpwuid(0).pw_name, 0)


def owners_allowed() -> set[int]:
    """Under sudo: the calling user and the system service's account (Linux or macOS), by user id."""
    import pwd
    from . import service
    out = set()
    for name in (os.environ.get("SUDO_USER"), service.SYS_USER, service.MAC_SYS_USER):
        try:
            if name and name != "root":
                out.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    return out


RESET_TEXT = "Dashboard password reset by an administrator on this computer; every browser signed out"


def reset_password(config_path: str | None, ddir: str | None, typed: bool = False, open_it: bool = False,
                   password: str | None = None) -> None:
    """A forgotten dashboard password (initech, Nov 13). Needs the computer's administrator approval (sudo; the UAC
    "Yes"), so a program running as the normal user, such as a stopped agent, can't reset it, sign in and disarm.
    Clears the password, signs out every browser and prints a new one-time setup link to choose a new one
    (--type-password: type it here instead). Recorded in the Events list. Without --config/--data-dir: the
    installed service's data folder if there is one (on Windows it isn't the per-user default; under sudo it's the
    calling user's), else the default. Never creates anything: a mistyped folder is an error, not a new install."""
    from .vault import hash_password
    from . import setup as setup_mod
    typed = typed or password is not None       # password: chosen in password_dialog's window (macOS)
    if not is_admin():           # before anything is read: the check comes first, whatever the folder
        sys.exit(admin_needed())
    if not config_path:
        from . import service
        if not ddir and service.system_data_dir():
            ddir = service.system_data_dir()          # the system service (its own account; docs/system-account-design.md)
        if not ddir:
            home = sudo_home()
            try:
                ddir = service.installed_data_dir(home=home) if home else service.installed_data_dir()
            except Exception:
                ddir = None
            ddir = ddir or default_data_dir(home)
        config_path = os.path.join(ddir, "gorilla-warden.toml")
    if not os.path.exists(config_path):
        sys.exit(f"error: no Gorilla Warden settings at {config_path} (use --data-dir or --config for the right install)")
    try:
        # one checked read: under sudo a link or FIFO the user's programs put there isn't followed by root
        from . import service
        cfg = config_mod.load(config_path, data=service.read_plain(config_path))
    except config_mod.ConfigError as e:
        sys.exit(str(e))
    except OSError as e:
        sys.exit(f"error: the settings file {config_path} can't be read safely, so nothing was changed. Check that it "
                 f"is there and isn't a link to another file, then try again.\nDetails: {e}")
    refuse = None if typed else setup_mod.system_link_refused(cfg, config_path)
    if refuse:          # before anything is changed
        sys.exit(f"error: {refuse} Nothing was changed.")
    db = cfg.db
    if not os.path.exists(db):
        sys.exit(f"error: no Gorilla Warden database at {db} (use --data-dir or --config for the right install)")
    print(f"Install: {os.path.dirname(os.path.abspath(db))}")
    pw = password
    if typed and pw is None:
        pw = ask("New dashboard password (hidden, at least 8 characters): ")
        if len(pw) < 8:
            sys.exit("error: use at least 8 characters")
        if ask("Again: ") != pw:
            sys.exit("error: the passwords don't match")
    token = None
    try:
        owner = as_owner(os.path.dirname(os.path.abspath(db)))
    except PermissionError as e:
        sys.exit(f"error: {e}")
    with owner:
        con = sqlite3.connect(db, timeout=10, isolation_level=None)
        try:    # a damaged or locked database was a traceback
            # one transaction: the password, signing every browser out, the setup link and the Events row happen
            # together or not at all (as two statements, a lock between them changed the password, kept the
            # sessions and said "not changed")
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT)")
            if typed:
                con.execute("INSERT INTO ui_settings VALUES('admin_password', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (hash_password(pw),))
            else:
                con.execute("DELETE FROM ui_settings WHERE key='admin_password'")
                token = setup_mod.mint_token(con)
            con.execute("CREATE TABLE IF NOT EXISTS ui_sessions(token_hash TEXT PRIMARY KEY, expires REAL)")
            con.execute("DELETE FROM ui_sessions")
            con.execute("CREATE TABLE IF NOT EXISTS user_actions(id INTEGER PRIMARY KEY, ts REAL NOT NULL, "
                        "tenant TEXT NOT NULL, agent TEXT NOT NULL, action TEXT NOT NULL, text TEXT, memory TEXT)")
            con.execute("INSERT INTO user_actions(ts, tenant, agent, action, text) "
                        "VALUES(?, '', '', 'password_reset', ?)", (time.time(), RESET_TEXT))
            con.execute("COMMIT")
        except sqlite3.DatabaseError as e:
            if con.in_transaction:
                con.rollback()
            if busy(e):
                sys.exit(f"error: the database {db} is busy (another program, such as a running Gorilla Warden, "
                         "is writing to it). Try again in a moment; the password is not changed.")
            sys.exit(f"error: the database {db} can't be read; the password is not changed. Start Gorilla "
                     "Warden: it recovers the settings from the dashboard's copy if there is one, or says what to "
                     f"do.\nDetails: {e}")
        finally:
            con.close()
    if typed:
        print("password changed; every browser is signed out")
        return
    print("The password is cleared and every browser is signed out. Your agents, keys, limits and history are "
          "unchanged. Open this one-time link on this computer to choose a new password (a newer link replaces "
          "it):")
    url = setup_mod.link(cfg, token)
    print(url)
    # Windows' Start menu item opens it (setup-link --open does the same as administrator). Never on macOS/Linux:
    # under sudo the browser would run as root
    if open_it and os.name == "nt":
        try:
            setup_mod.open_link(cfg, url)
        except OSError:
            print("Couldn't open the browser; paste the link above into it.", file=sys.stderr)



# --------------------------------------------------------------- macOS: the dashboard password in a dialog (initech, Nov 18)
OSASCRIPT = "/usr/bin/osascript"
# the text is an argument, never part of the script (item 2; item 1 is how long it waits); Cancel and "giving up"
# both end it
DIALOG = ("on run argv",
          'set r to display dialog (item 2 of argv) default answer "" with hidden answer with title "Gorilla Warden" '
          'buttons {"Cancel", "OK"} default button "OK" cancel button "Cancel" giving up after ((item 1 of argv) as integer)',
          'if gave up of r then error number -128', "text returned of r", "end run")
DIALOG_FIRST = ("Choose the password for the Gorilla Warden dashboard (at least 8 characters). You type it to sign in "
                "to the dashboard in your browser.")
DIALOG_AGAIN = "Type the same password again."
DIALOG_SHORT = "Use at least 8 characters. "
DIALOG_DIFFERENT = "The two passwords didn't match. "
DIALOG_TRIES = 3
MIN_WINDOW = 30
DIALOG_DONE = ("The Gorilla Warden dashboard password was set at {}. If you didn't just type it, another program did: "
               "choose a new one from the ape icon in the menu bar (Set dashboard password).")
NOTICE = ("on run argv", 'display alert "Gorilla Warden" message (item 2 of argv) giving up after ((item 1 of argv) as integer)',
          "end run")
DIALOG_WAIT = 600       # seconds a window waits for an answer (the menu item); the Installer's run gives less (--within)
NOTICE_WAIT = 120


def dialog_notice(user: str, uid: int, text: str, run=subprocess.run, wait: int = NOTICE_WAIT) -> None:
    """A note on USER's screen (no answer): shown by root, else as the user, as dialog_ask does (pre-review of Mac
    round 2: when macOS showed the password dialog only as the user, this note silently never showed); nothing if
    it can't be shown."""
    script = []
    for line in NOTICE:
        script += ["-e", line]
    for who in (["/bin/launchctl", "asuser", str(uid), OSASCRIPT],
                ["/bin/launchctl", "asuser", str(uid), "/usr/bin/sudo", "-u", user, OSASCRIPT]):
        try:
            r = run(who + script + [str(int(wait)), text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=wait + 30)
        except (OSError, subprocess.SubprocessError):
            return
        if r.returncode == 0:
            return


def dialog_ask(user: str, uid: int, text: str, run=subprocess.run, wait: int = DIALOG_WAIT) -> str | None:
    """One hidden-answer dialog on USER's screen (their login session); the answer, or None for Cancel, no answer in
    10 minutes, or no dialog. Shown by root in the user's session, so no program running as the user can reach the
    dialog's process (security review, Nov 18); only if macOS won't show root's (not a Cancel: -128), as the user,
    which the Mac round tells apart. The answer comes back to root through a pipe only: never a file, an argument
    or a log line."""
    script = []
    for line in DIALOG:
        script += ["-e", line]
    for who in (["/bin/launchctl", "asuser", str(uid), OSASCRIPT],
                ["/bin/launchctl", "asuser", str(uid), "/usr/bin/sudo", "-u", user, OSASCRIPT]):
        try:
            r = run(who + script + [str(int(wait)), text], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, timeout=wait + 60)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode == 0:
            # which one macOS showed, for the Mac round (never the answer): the Installer's log gets stderr
            print(f"password dialog shown {'by root' if who[3] == OSASCRIPT else 'as ' + user}", file=sys.stderr)
            out = r.stdout[:-1] if r.stdout.endswith("\n") else r.stdout
            return out or None
        if "-128" in (r.stderr or ""):      # Cancel, or no answer in 10 minutes
            return None
    return None


def password_set(ddir: str) -> bool:
    """Is a dashboard password set in this data folder? Read only, as the folder's owner (as_owner: the service
    account owns everything in it and could plant links there), with immutable=1 so SQLite makes or touches no
    -wal/-shm file (security review, Nov 18: root opening a planted -shm hard link would chown and truncate its
    target). Raises OSError / sqlite3.DatabaseError when it can't tell."""
    import stat
    db = os.path.join(ddir, "gorilla-warden.db")
    with as_owner(ddir):
        try:
            st = os.lstat(db)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):        # a link, FIFO or folder planted in its place
            raise OSError(f"{db} is not a plain file")
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=10)
        try:
            return con.execute("SELECT 1 FROM ui_settings WHERE key='admin_password'").fetchone() is not None
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):       # never set up
                return False
            raise
        finally:
            con.close()


def password_dialog(user: str, ddir: str | None = None, only_if_unset: bool = False, ask_one=dialog_ask,
                    set_password=None, mac=None, root=None, notify=None, within: float | None = None,
                    clock=time.monotonic) -> int:
    """Initech, Nov 18 (answer 3a): on the macOS system install the dashboard password is chosen in a dialog that only
    root shows, after the Mac's administrator password (the Installer's own prompt at first install; the menu-bar
    item's administrator dialog later), so no program running as the signed-in user, such as an agent, can set it
    first: no setup link exists for it to read. Asks twice; sets it as reset-password --type-password does (every
    browser signed out, an Events row). Exit: 0 set, 3 not chosen (Cancel, no answer, 3 tries), 4 already set
    (--only-if-unset), 1 can't (not root on a Mac, unknown user, no install).
    within: every window is gone within this many seconds (the Installer stops its script after about 10 minutes and
    then says "The install failed": release run 44587830030, Nov 19, on GitHub's Mac where nobody answers); a window
    gets what's left, and none opens with less than MIN_WINDOW left."""
    import pwd
    mac = sys.platform == "darwin" if mac is None else mac
    root = (os.name != "nt" and os.geteuid() == 0) if root is None else root
    if not (mac and root):
        print("error: password-dialog is for the macOS system install, run as root (the installer, or the menu-bar "
              "item after the administrator password)", file=sys.stderr)
        return 1
    try:
        uid = pwd.getpwnam(user).pw_uid
    except (KeyError, TypeError):
        print(f"error: no user {user!r} on this Mac", file=sys.stderr)
        return 1
    if uid == 0:
        print("error: the dialog goes to the signed-in user, not root", file=sys.stderr)
        return 1
    if not ddir:
        from . import service
        ddir = service.system_data_dir()
    if not ddir or not os.path.exists(os.path.join(ddir, "gorilla-warden.toml")):
        print("error: no Gorilla Warden system install here", file=sys.stderr)
        return 1
    if only_if_unset:
        try:
            if password_set(ddir):
                return 4
        except (OSError, sqlite3.DatabaseError) as e:
            print(f"error: can't tell whether a password is set ({e})", file=sys.stderr)
            return 1
    end = None if within is None else clock() + within

    def wait(most):     # seconds for the next window; None: no time left for one
        if end is None:
            return most
        left = int(end - clock())
        return min(most, left) if left >= MIN_WINDOW else None
    note = ""
    for _ in range(DIALOG_TRIES):
        w = wait(DIALOG_WAIT)
        pw = None if w is None else ask_one(user, uid, note + DIALOG_FIRST, wait=w)
        if pw is None:
            return 3
        if len(pw) < 8:
            note = DIALOG_SHORT
            continue
        w = wait(DIALOG_WAIT)
        again = None if w is None else ask_one(user, uid, DIALOG_AGAIN, wait=w)
        if again is None:
            return 3
        if again != pw:
            note = DIALOG_DIFFERENT
            continue
        (set_password or reset_password)(None, ddir, password=pw)
        # so a password the person didn't type (another program filling the window) gets noticed (review, Nov 18)
        done = DIALOG_DONE.format(time.strftime("%H:%M"))
        w = wait(NOTICE_WAIT)
        if w is None:
            print(f"Gorilla Warden: {done}", file=sys.stderr)       # the Installer's log at least
        else:
            (notify or dialog_notice)(user, uid, done, wait=w)
        return 0
    return 3


if __name__ == "__main__":
    main()
