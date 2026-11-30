# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""One-time setup link (docs/design-dashboard-signin.md (b)).

Before the admin password is set, /api/setup needs a setup token, so the first visitor can't be any local program
or user: only whoever can write the data folder can make a link. Each new link replaces the last. The token is in
the URL fragment (`#setup=...`), so it never reaches the server's logs or a Referer; the page sends it in the body.

    gorilla-warden setup-link [--data-dir DIR | --config FILE] [--open]
    sudo gorilla-warden setup-link --open-for USER      # macOS .pkg postinstall: in USER's browser, never printed
"""
import argparse
import html
import os
import pathlib
import secrets
import socket
import sqlite3
import stat
import subprocess
import sys
import webbrowser

from .vault import token_hash

KEY = "setup_token_hash"


def mint_token(con: sqlite3.Connection) -> str:
    """A fresh setup token; older ones stop working. The caller checks that no password is set."""
    tok = secrets.token_urlsafe(24)
    con.execute("CREATE TABLE IF NOT EXISTS ui_settings(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO ui_settings VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (KEY, token_hash(tok)))
    return tok


def password_set(con: sqlite3.Connection) -> bool:
    try:
        return con.execute("SELECT 1 FROM ui_settings WHERE key='admin_password'").fetchone() is not None
    except sqlite3.OperationalError:     # no table yet: a fresh install
        return False


def ui_host(cfg) -> str:
    """The name to put in the link. A dashboard on all addresses (Docker, central gateway) is reached by the name
    in [ui] allowed_hosts, not by a fixed 127.0.0.1: nothing may assume a single machine."""
    if cfg.ui_host not in ("0.0.0.0", "::", ""):
        return f"[{cfg.ui_host}]" if ":" in cfg.ui_host else cfg.ui_host
    return cfg.ui_allowed_hosts[0] if cfg.ui_allowed_hosts else socket.gethostname().lower()


def link(cfg, token: str) -> str:
    return f"http://{ui_host(cfg)}:{cfg.ui_port}/#setup={token}"


def mint_link(cfg) -> str | None:
    """A new setup link for this install, or None if the password is already set."""
    con = sqlite3.connect(cfg.db, timeout=10, isolation_level=None)
    try:
        if password_set(con):
            return None
        return link(cfg, mint_token(con))
    finally:
        con.close()


SNAP_APPS = "/var/lib/snapd/desktop/applications"
FLATPAK_APPS = ("/var/lib/flatpak/exports/share/applications", "~/.local/share/flatpak/exports/share/applications")


def sandboxed_browser() -> bool:
    """Linux: the default browser is a snap or flatpak (Ubuntu's Firefox is a snap). Those can't read hidden folders
    such as ~/.local/share, so the redirect page goes to the user's Downloads folder instead (open_link). True only
    when the browser's desktop file is really installed by snap or flatpak, not on the look of its name (audit 2,
    F-001): either way the link never goes on a command line."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        out = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True,
                             timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if not out.endswith(".desktop") or "/" in out or out.startswith("."):
        return False
    dirs = (SNAP_APPS,) + tuple(os.path.expanduser(d) for d in FLATPAK_APPS)
    return any(os.path.isfile(os.path.join(d, out)) for d in dirs)


def downloads_dir() -> str:
    """The user's Downloads folder (xdg-user-dir), which snap and flatpak browsers may read; else the home folder."""
    home = os.path.expanduser("~")
    try:
        d = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        d = ""
    if not (d and os.path.isabs(d) and os.path.isdir(d) and d != home):
        d = os.path.join(home, "Downloads")
    return d if os.path.isdir(d) else home


PAGE = "open-setup.html"


def page_path(db: str) -> str:
    """open_link's redirect page, next to the database (in the data folder)."""
    return os.path.join(os.path.dirname(os.path.abspath(db)), PAGE)


WHERE = "open-setup.where"      # sandboxed browsers: the folder (in Downloads) that holds the page, for remove_page


def remove_page(db: str) -> None:
    """Delete the redirect page once the password is set: its link is spent, and it held the token in clear text.
    Also the copy made for a snap or flatpak browser (its folder is named in WHERE, next to the database)."""
    try:
        os.unlink(page_path(db))
    except OSError:
        pass
    where = os.path.join(os.path.dirname(os.path.abspath(db)), WHERE)
    try:
        with open(where, encoding="utf-8") as f:
            d = f.read().strip()
        os.unlink(where)
    except OSError:
        return
    try:
        st = os.lstat(d)
    except OSError:
        return
    # only a folder this program made: its name, a real folder, this user's (root never follows a user's note)
    if os.path.basename(d).startswith("gorilla-warden-setup-") and stat.S_ISDIR(st.st_mode) and \
            st.st_uid == getattr(os, "geteuid", lambda: st.st_uid)():
        try:
            os.unlink(os.path.join(d, "setup.html"))
        except OSError:
            pass
        try:
            os.rmdir(d)
        except OSError:
            pass


def _write_page(page: str, url: str) -> None:
    fd = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    u = html.escape(url, quote=True)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={u}">'
                f'<title>Gorilla Warden setup</title><p><a href="{u}">Open the Gorilla Warden setup page</a></p>\n')


def open_link(cfg, url: str) -> bool:
    """Open the link in the browser without putting its token on a command line: on Linux and macOS any local user
    can read every process's arguments (/proc/<pid>/cmdline, ps), and a browser started for the link keeps it there.
    The browser gets a redirect page in the private (0700) data folder instead, as Jupyter does. A snap or flatpak
    browser can't read that folder: it gets the page in a new private (0700) folder in the user's Downloads (audit 2,
    F-001: it used to get the link itself). If no page can be written, OSError: the caller opens the plain address.
    On Windows other users can't read a process's command line, and the service's data folder is for administrators
    only."""
    import tempfile
    if os.name == "nt":
        return webbrowser.open(url)
    if sandboxed_browser():
        remove_page(cfg.db)       # an older copy's folder
        d = tempfile.mkdtemp(prefix="gorilla-warden-setup-", dir=downloads_dir())     # 0700, new
        page = os.path.join(d, "setup.html")
        _write_page(page, url)
        where = os.path.join(os.path.dirname(os.path.abspath(cfg.db)), WHERE)
        try:
            os.unlink(where)
        except FileNotFoundError:
            pass
        fd = os.open(where, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(d)
        return webbrowser.open(pathlib.Path(page).as_uri())
    page = page_path(cfg.db)
    try:
        os.unlink(page)      # a file left by another user or a link in its place is replaced, not written through
    except FileNotFoundError:
        pass
    _write_page(page, url)
    return webbrowser.open(pathlib.Path(page).as_uri())


MAC_PROGRAM = "/Library/GorillaWarden/app/gorilla-warden"     # the .pkg's (packaging/make_macos_pkg.py APP)


def sudo_command() -> str:
    """The command to name after `sudo`: on a Mac the root-owned program, never /usr/local/bin's link (the user's
    folder on a Homebrew Mac: an agent running as the user could put its own program there and get root)."""
    return MAC_PROGRAM if sys.platform == "darwin" else "gorilla-warden"


def open_link_for_user(url: str, user: str, runner=None, getpw=None, tmpdir: str | None = None) -> str:
    """macOS .pkg postinstall (root, no terminal): open the link in the signed-in user's browser. Never printed: the
    Installer writes a script's output to /var/log/install.log, which every administrator account can read. The token
    stays off every command line too (ps): root makes a new 0700 folder, writes the redirect page in it with
    O_EXCL|O_NOFOLLOW, hands both to the user on their open handles (no path a user could swap in between), then runs
    `open` as the user on the page's path. Returns the page's path."""
    import pwd
    import tempfile
    pw = (getpw or pwd.getpwnam)(user)
    if pw.pw_uid == 0:
        raise OSError(f"{user} is root; the link is opened only in an ordinary user's browser")
    # /private/tmp, not root's $TMPDIR (/var/folders/.../T is root's 0700: the user's browser couldn't read the page)
    d = tempfile.mkdtemp(prefix="gw-setup-", dir=tmpdir or "/private/tmp")   # root's, 0700, new: nothing to follow
    page = os.path.join(d, "setup.html")
    fd = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    u = html.escape(url, quote=True)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={u}">'
                f'<title>Gorilla Warden setup</title><p><a href="{u}">Open the Gorilla Warden setup page</a></p>\n')
        os.fchown(f.fileno(), pw.pw_uid, pw.pw_gid)
    dfd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fchown(dfd, pw.pw_uid, pw.pw_gid)
    finally:
        os.close(dfd)
    run = runner or (lambda c: subprocess.run(c, check=True, stdin=subprocess.DEVNULL, timeout=60))
    run(["launchctl", "asuser", str(pw.pw_uid), "sudo", "-u", user, "-H", "open", pathlib.Path(page).as_uri()])
    return page


def system_link_refused(cfg, settings_path: str, runner=None, proc=None, getpw=None) -> str | None:
    """For the system service's settings: why a link must not be printed (its ports held by another account's
    program, which could serve a look-alike page and catch the link from its address), else None."""
    from . import service
    sys_dirs = {service.SYS_DATA: service.SYS_USER, service.MAC_SYS_DATA: service.MAC_SYS_USER}
    account = sys_dirs.get(os.path.dirname(os.path.abspath(settings_path)))
    if not account:
        return None
    import pwd
    try:
        uid = (getpw or pwd.getpwnam)(account).pw_uid
    except KeyError:
        return f"there is no {account} account"
    why = service.ports_are_the_services(cfg, uid, runner, proc)
    return (f"no link was made: {why}. Check that Gorilla Warden's service is running "
            f"(sudo {sudo_command()} service status), then run this again.") if why else None


def main(argv=None) -> int:
    from . import config as config_mod
    ap = argparse.ArgumentParser(prog="gorilla-warden setup-link",
                                 description="Make a one-time link that opens the dashboard's first-run setup")
    ap.add_argument("--data-dir")
    ap.add_argument("--config")
    ap.add_argument("--open", action="store_true", help="open the link in the browser")
    ap.add_argument("--open-for", metavar="USER", help="macOS, as root (the .pkg): open it in USER's browser; the "
                                                       "link is not printed")
    args = ap.parse_args(argv)
    if args.open_for and (os.name == "nt" or sys.platform != "darwin" or os.geteuid() != 0):
        print("error: --open-for is for the macOS installer, run as root", file=sys.stderr)
        return 2
    path = args.config
    if not path and not args.data_dir and os.environ.get("GW_CONTAINER"):     # the image's config (packaging/docker), HOME is /data
        path = "/etc/gorilla-warden/gorilla-warden.toml"
    if not path:
        ddir = args.data_dir
        from . import service
        if not ddir and service.system_data_dir():
            ddir = service.system_data_dir()      # the system service (sudo): docs/system-account-design.md
        if not ddir:
            try:
                ddir = service.installed_data_dir()
            except Exception:
                ddir = None
            if not ddir:
                from .app import data_dir
                ddir = data_dir()
        path = os.path.join(ddir, "gorilla-warden.toml")
    if not os.path.exists(path):
        print(f"error: no Gorilla Warden settings at {path} (use --data-dir or --config for the right install)",
              file=sys.stderr)
        return 2
    try:
        cfg = config_mod.load(path)
        refuse = system_link_refused(cfg, path)
        if refuse:
            print(f"error: {refuse}", file=sys.stderr)
            return 2
        from .admin import as_owner
        with as_owner(os.path.dirname(os.path.abspath(cfg.db))):
            url = mint_link(cfg)
    except config_mod.ConfigError as e:      # its own plain words
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError) as e:
        print("error: Gorilla Warden's settings or database can't be read, so no setup link was made. Start Gorilla "
              f"Warden once, then try again.\nDetails: {e}", file=sys.stderr)
        return 2
    if url is None:
        forgot = ("Open the Start menu and choose Gorilla Warden – Reset password." if os.name == "nt"
                  else f"Run: sudo {sudo_command()} admin reset-password")
        print(f"The dashboard password is already set; sign in with it. Forgotten it? {forgot}", file=sys.stderr)
        return 4 if args.open_for else 1     # --open-for: 1 is any crash; the .pkg opens the plain page only on 4
    if args.open_for:
        try:
            page = open_link_for_user(url, args.open_for)
        except (OSError, KeyError, subprocess.SubprocessError) as e:
            print(f"Couldn't open the setup page for {args.open_for}. To make a link, run: sudo {sudo_command()} "
                  f"setup-link\nDetails: {e}", file=sys.stderr)
            return 3
        print(os.path.dirname(page))     # no token: the .pkg removes the folder a little later
        return 0
    print(url)
    if args.open and os.name != "nt" and os.geteuid() == 0:
        print("Open the link above in your browser (not opened here: it would run as root).", file=sys.stderr)
        return 0
    if args.open:
        try:
            open_link(cfg, url)
        except OSError as e:     # the link is printed above: it can still be pasted into the browser
            print(f"Couldn't open the browser ({e.strerror or type(e).__name__}); paste the link above into it.",
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
