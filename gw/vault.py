# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Secrets handling.

- Provider API keys are encrypted at rest (Fernet: AES-128-CBC + HMAC) with a
  master key kept in a separate file readable only by the owner, outside the
  data folder (key_dir()), so a copy or backup of the data folder alone reveals
  no key. GW_MASTER_KEY (the key itself) overrides the file, for containers and
  service managers that inject secrets. The database alone does not reveal any key. Keys are never returned to the UI; only the
  last 4 characters are shown.
- Agent tokens ("gw-...") are random, shown once at creation, and stored only
  as a SHA-256 hash.
- The admin password is stored as a PBKDF2-SHA256 hash.
"""
import base64
import contextlib
import hashlib
import hmac
import os
import secrets
import sys
import threading
import time

from cryptography.fernet import Fernet, InvalidToken

TOKEN_PREFIX = "gw-"
PBKDF2_ROUNDS = 600_000   # OWASP 2023 for PBKDF2-SHA256; older hashes are upgraded at sign-in


def key_dir() -> str:
    """Where the master key lives by default: outside the data folder, per user, not synced.
    Linux/macOS: ~/.config/gorilla-warden (or $XDG_CONFIG_HOME); Windows: %LOCALAPPDATA%\\GorillaWarden\\keys
    (the data folder is under roaming AppData, which can sync to other machines; LOCALAPPDATA doesn't).
    With key_store = auto, macOS and Windows keep the key in the OS secure store instead (choose_store);
    this file is the documented fallback and the Linux default.
    GW_TEST_KEY_DIR (test Wardens started by harnesses and builder shifts only): keys of scratch data folders go
    there, never into the person's real key folder."""
    if os.environ.get("GW_TEST_KEY_DIR"):
        return os.environ["GW_TEST_KEY_DIR"]
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        return os.path.join(base, "GorillaWarden", "keys")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "gorilla-warden")


def write_key_file(path: str, key: bytes) -> None:
    """Create the key file readable only by the owner (directory 0700, file 0600 on Linux/macOS; on Windows
    the per-user LOCALAPPDATA folder's permissions apply)."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    if os.name != "nt":
        os.chmod(d, 0o700)
    # Written whole beside it, then put in place in one step: created in place, the file was empty for a moment
    # (another process starting then read an empty key and stopped with "damaged"), and a full disk or a crash
    # before the write left it empty for good, stopping every later start.
    tmp = f"{path}.new-{os.getpid()}"
    if os.path.exists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "nt":
            os.rename(tmp, path)     # fails if it exists, like O_EXCL
        else:
            os.link(tmp, path)       # FileExistsError if it exists, like O_EXCL
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _owner_only(path: str) -> None:
    """An existing key file put back from a backup (cp, an unzip, a restored folder) gets the umask's mode,
    usually readable by every local account, and stayed that way. Tightened to 0600 when it is ours (the folder
    may be one the user shares on purpose: left alone); another owner's file is left alone."""
    if os.name == "nt":
        return
    try:
        st = os.stat(path)
        if st.st_uid == os.getuid() and st.st_mode & 0o077:
            os.chmod(path, 0o600)
    except OSError:
        pass


SERVICE = "Gorilla Warden"


def _os_store():
    """The OS secure store through the `keyring` package (macOS Keychain, Windows Credential Manager, Linux
    Secret Service), or None if it isn't installed or has no usable backend."""
    try:
        import keyring
        from keyring.backends import fail
    except Exception:
        return None
    try:
        b = keyring.get_keyring()
    except Exception:
        return None
    if isinstance(b, fail.Keyring) or getattr(b, "priority", 1) < 1:
        return None
    return keyring


LINUX_STORE_WAIT_S = 10


class StoreUnavailable(RuntimeError):
    """The OS secure store is there but won't give the master key now (locked, refused, not answering). The key
    itself is fine: the advice is to unlock or sign in, never to replace the key or set the database aside."""


def _store_problem(kr) -> str | None:
    """Linux: why the Secret Service keyring can't be used without a prompt, or None. keyring asks the desktop to
    unlock a locked keyring (or to create a missing default one) and waits for the answer with no time limit; a
    service started before anyone signs in, or over SSH, has nobody to answer, so the start hung for good (seen
    with GNOME Keyring in a private D-Bus session, 2026-10-16). Checked first, without prompting, and given at
    most LINUX_STORE_WAIT_S. Other platforms and other backends: None."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        b = kr.get_keyring()
        # keyring chains several usable backends (a plugin, or system packages a venv can see)
        b = next((x for x in getattr(b, "backends", [b]) if type(x).__module__ == "keyring.backends.SecretService"), None)
    except Exception:
        return None
    if b is None:
        return None
    path = getattr(b, "preferred_collection", None)    # the collection keyring will use, if one is set
    found = []

    def probe():
        try:
            import secretstorage
            with contextlib.closing(secretstorage.dbus_init()) as conn:
                c = secretstorage.Collection(conn, path) if path else secretstorage.Collection(conn)
                found.append("locked" if c.is_locked() else None)
        except Exception as e:
            if type(e).__name__ == "ItemNotFoundException":
                found.append("missing")
            else:
                found.append(f"unavailable ({str(e) or type(e).__name__})")

    t = threading.Thread(target=probe, name="gw-secret-service-check", daemon=True)
    t.start()
    t.join(LINUX_STORE_WAIT_S)
    return found[0] if found else f"unavailable (no answer in {LINUX_STORE_WAIT_S} s)"


def choose_store(setting: str = "auto") -> str:
    """'os' or 'file'. auto: the OS secure store on macOS and Windows, where it is always available to the
    service's own account; the protected file on Linux, where Secret Service is usually locked or absent
    for a service that starts at boot before anyone logs in (a key only there would leave stored API keys
    unreadable at boot). key_store = "os" opts Linux in."""
    if setting in ("os", "file"):
        return setting
    if (sys.platform == "darwin" or os.name == "nt") and _os_store() is not None:
        return "os"
    return "file"


def _account(key_path: str) -> str:
    return "master-key:" + hashlib.sha256(os.path.abspath(key_path).encode()).hexdigest()[:16]


def delete_os_key(key_path: str) -> bool:
    """Uninstall --purge: remove this installation's master key from the OS secure store, if it is there."""
    kr = _os_store()
    if kr is None or _store_problem(kr):     # a locked keyring would wait for an unlock nobody gives
        return False
    try:
        if kr.get_password(SERVICE, _account(key_path)) is None:
            return False
        kr.delete_password(SERVICE, _account(key_path))
        return True
    except Exception:
        return False


KEY_READ_WAITS = [0.1] * 20      # about 2 seconds in all (initech, Nov 26)


def _read_key_file(key_path: str) -> bytes:
    """Read the master key file. Windows refused this once right after another process had put a new key in place
    ("Permission denied", Nov 26): a refusal is retried for about 2 seconds before it counts. Whenever it was
    retried, one line is logged (stderr: the service's log) with the number of tries and the time taken, whether the
    read then worked or not, so we can see whether it ever happens in real use."""
    first = None
    for i, wait in enumerate([0.0] + KEY_READ_WAITS):
        if wait:
            time.sleep(wait)
        try:
            with open(key_path, "rb") as f:
                raw = f.read().strip()
        except PermissionError as e:
            if first is None:
                first = time.monotonic()
            if i == len(KEY_READ_WAITS):
                print(f"The master key file {key_path} was still refused after {i + 1} tries "
                      f"({time.monotonic() - first:.1f} s): {e.strerror or e}.", file=sys.stderr, flush=True)
                raise
            continue
        if first is not None:
            print(f"The master key file {key_path} was refused for a moment (Permission denied) and was read on "
                  f"try {i + 1}, after {time.monotonic() - first:.1f} s.", file=sys.stderr, flush=True)
        return raw


@contextlib.contextmanager
def _creation_lock(key_path: str):
    """One process at a time may look for, create or move the master key. Without this, two processes starting
    together (dashboard and proxy on a fresh install) could each create a different key; in the OS store the
    second one overwrites the first, and the process holding the lost key would encrypt API keys nobody can
    read back (seen as a crashed child on macOS CI, 2026-10-07)."""
    d = os.path.dirname(os.path.abspath(key_path))
    os.makedirs(d, exist_ok=True)
    f = open(os.path.abspath(key_path) + ".lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            for _ in range(60):          # LK_LOCK itself retries ~10 s; allow up to ~10 min for a slow first start
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def _fernet(key: bytes, where: str, advice: str = "Put back the master key from your backup; it is what opens "
                                                     "the API keys saved in Gorilla Warden.") -> Fernet:
    """A damaged or empty key (a full disk or a crash while it was written) was a ValueError traceback at every
    start and in the admin tool; callers turn RuntimeError into their plain message."""
    try:
        return Fernet(key)
    except (ValueError, TypeError):
        raise RuntimeError(f"The master key in {where} is damaged (empty or not a valid key). {advice}") from None


class Vault:
    def __init__(self, key_path: str, store: str = "file", create: bool = True):
        """store: 'file' (the protected key file at key_path) or 'os' (the OS secure store; a key file found at
        key_path is moved into it, checked by reading it back, then deleted). GW_MASTER_KEY overrides both.
        create=False: a missing key is an error instead of a new key (tools run next to an existing install)."""
        self.key_path = key_path
        self.create = create
        env = os.environ.get("GW_MASTER_KEY")
        if env:
            self.where, self.store = "GW_MASTER_KEY environment variable", "env"
            self._f = _fernet(env.strip().encode(), self.where)
            return
        self.store = store
        if store == "os":
            key = self._from_os_store(key_path)
            self._f = _fernet(key, f"the {self.where}",
                              f"Delete that entry and put the master key file from your backup at {key_path}: the "
                              "next start moves it into the store. It is what opens the API keys saved in Gorilla "
                              "Warden.")
            return
        if not os.path.exists(key_path):
            if not create:
                raise RuntimeError(self._missing())
        try:
            if not os.path.exists(key_path):
                with _creation_lock(key_path):
                    if not os.path.exists(key_path):     # another process may have created it meanwhile
                        write_key_file(key_path, Fernet.generate_key())
            _owner_only(key_path)
            raw = _read_key_file(key_path)
        except OSError as e:
            # e.g. a key file or folder left by a run with sudo (owned by root): was a traceback at every start
            raise RuntimeError(f"Gorilla Warden can't use the master key file {e.filename or key_path} "
                               f"({e.strerror or e}). It must be readable and writable by the account Gorilla Warden "
                               "runs as (a file made by running it with sudo belongs to root): give it back to "
                               "that account, or free some disk space if the disk is full.") from None
        self._f = _fernet(raw, key_path)
        self.where = key_path

    def _from_os_store(self, key_path: str) -> bytes:
        kr = _os_store()
        if kr is None:
            # on Linux: no Secret Service in this session (no D-Bus, as for a service started without a sign-in)
            raise StoreUnavailable("The OS secure store isn't available here (key_store = \"os\"). Set key_store = "
                                   "\"file\" to keep the master key in a protected file instead.")
        problem = _store_problem(kr)
        if problem == "locked":
            raise StoreUnavailable(
                "The Secret Service keyring is locked (key_store = \"os\"), and Gorilla Warden can't ask you to "
                "unlock it. This happens when it starts before you sign in to the desktop, or from an SSH session. "
                "Sign in to the desktop (the keyring unlocks with your sign-in) and start it again. On a computer "
                "where nobody signs in, a new install should use key_store = \"file\" (a protected file) instead.")
        if problem == "missing":
            raise StoreUnavailable(
                "The Secret Service has no default keyring (key_store = \"os\"). Create one in your desktop's "
                "passwords app (e.g. Passwords and Keys), or set key_store = \"file\" to keep the master key in a "
                "protected file instead.")
        if problem:
            raise StoreUnavailable(
                f"The Secret Service keyring is {problem} (key_store = \"os\"). Set key_store = \"file\" to keep "
                "the master key in a protected file instead.")
        account = _account(key_path)
        self.where = f"OS secure store ({type(kr.get_keyring()).__name__}, {SERVICE} / {account})"
        key = self._ask_store(kr.get_password, account)
        if key:
            return key.encode()
        with _creation_lock(key_path):
            return self._create_in_os_store(kr, account, key_path)

    def _ask_store(self, call, *args):
        """A store that refuses was a raw traceback at every start: Windows Credential Manager has nothing to open
        for a sign-in made without a password (an SSH key login, a task set to run without saving one) and raises
        WinError 1312. Never make a new key instead: one may already be in the store for a normal sign-in."""
        try:
            return call(SERVICE, *args)
        except Exception as e:
            why = getattr(e, "strerror", None) or str(e) or type(e).__name__   # pywin32's error: (1312, 'CredRead', text)
            raise StoreUnavailable(
                f"{self.label()[0].upper()}{self.label()[1:]} refused to give Gorilla Warden its master key ({why}). "
                "This happens when Gorilla Warden is started from a sign-in made without a password, such as an "
                "SSH key login or a scheduled task that doesn't save one. Start it from a normal sign-in or as the "
                "installed service, or set key_store = \"file\" to keep the master key in a protected file instead."
            ) from None

    def _create_in_os_store(self, kr, account: str, key_path: str) -> bytes:
        key = self._ask_store(kr.get_password, account)  # another process may have created it while we waited
        if key:
            return key.encode()
        if os.path.exists(key_path):             # move an existing key file in, never lose it
            with open(key_path, "rb") as f:
                raw = f.read().strip()
            _fernet(raw, key_path)               # a damaged file stays where it is, named in the message
            key = raw.decode()
        elif not self.create:
            raise RuntimeError(self._missing())
        else:
            key = Fernet.generate_key().decode()
        self._ask_store(kr.set_password, account, key)
        if self._ask_store(kr.get_password, account) != key:
            raise RuntimeError("The OS secure store didn't keep the master key; the key file was left in place.")
        if os.path.exists(key_path):
            os.remove(key_path)
        return key.encode()

    def _missing(self) -> str:
        return (f"No master key found ({self.where if self.store == 'os' else self.key_path}). If Gorilla Warden runs "
                "as a service, run this as the service's account (on Windows the key is in LocalSystem's Credential "
                "Manager), or use the dashboard; a new key here couldn't read the keys stored with the service's.")

    def label(self) -> str:
        """Plain English for the dashboard: where the master key is kept."""
        if self.store == "env":
            return "the GW_MASTER_KEY environment variable"
        if self.store == "file":
            return f"a file only this account can read ({self.key_path})"
        # by platform: keyring names both the macOS and the Secret Service backend classes "Keyring"
        return {"win32": "Windows Credential Manager", "darwin": "the macOS Keychain"}.get(
            sys.platform, "the Secret Service keyring")

    def encrypt(self, secret: str) -> bytes:
        return self._f.encrypt(secret.encode())

    def decrypt(self, blob: bytes) -> str:
        try:
            return self._f.decrypt(blob).decode()
        except InvalidToken:
            raise ValueError("stored secret cannot be decrypted with this master key")


def open_vault(cfg, create: bool = True) -> Vault:
    """The vault as configured: key_path (default <db>.key; new installs set it outside the data folder) and
    key_store (auto | os | file)."""
    return Vault(cfg.key_path or cfg.db + ".key", choose_store(getattr(cfg, "key_store", "auto")), create)


def hint(secret: str) -> str:
    return "…" + secret[-4:] if len(secret) >= 8 else "…"


def new_agent_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(24)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def password_outdated(stored: str) -> bool:
    """A stored hash made with fewer rounds than hash_password uses now (re-hashed at the next sign-in)."""
    try:
        return int(stored.split("$")[1]) < PBKDF2_ROUNDS
    except (IndexError, ValueError):
        return False


def check_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False
