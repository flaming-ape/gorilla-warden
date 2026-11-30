# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Dashboard sign-in for the harness scripts (docs/design-dashboard-signin.md): a setup token from
`gorilla-warden setup-link` (the link's #setup= fragment), and the session token /api/setup or /api/login returns,
sent as `Authorization: Bearer ...` on every later request. There are no cookies."""
import os
import subprocess
import sys
import tempfile
import urllib.parse
os.environ["GW_NO_DESKTOP_ALERTS"] = "1"     # the test Warden it starts never shows a notice on this desktop
os.environ.setdefault("GW_TEST_KEY_DIR", os.path.join(tempfile.gettempdir(), "gw-test-keys"))   # nor keeps a key in ~/.config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def token_from_link(url: str) -> str:
    """The setup token in a setup link's fragment (http://host:port/#setup=TOKEN)."""
    tok = urllib.parse.parse_qs(urllib.parse.urlsplit(url.strip()).fragment).get("setup", [""])[0]
    if not tok:
        raise ValueError(f"no setup token in {url.strip()[:80]!r}")
    return tok


def setup_token(data_dir: str | None = None, config: str | None = None, exe: str | None = None) -> str:
    """Make a fresh setup link for an install and return its token. `exe`: the installed gorilla-warden program;
    default this checkout's `python -m gw.app`. No --data-dir/--config: the installed service's data folder."""
    cmd = [exe] if exe else [sys.executable, "-m", "gw.app"]
    cmd += ["setup-link"] + (["--data-dir", data_dir] if data_dir else []) + (["--config", config] if config else [])
    r = subprocess.run(cmd, cwd=None if exe else ROOT, capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"setup-link exit {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}")
    return token_from_link(r.stdout.strip().splitlines()[-1])
