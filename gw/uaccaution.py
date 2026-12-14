"""A one-time caution on the dashboard when Windows gives programs administrator rights without asking (audit 2,
item 10, the initech's 1.1 list, Nov 24).

Gorilla Warden's settings and its service are protected by needing the computer's administrator approval. On
Windows that approval is the User Account Control prompt. If Windows is set to never ask (UAC off, or "elevate
without prompting" for administrators), an agent running on an administrator account could change Gorilla
Warden's settings or stop it without anyone seeing a prompt. README's Known limits says so; this shows it once on
the dashboard of a computer where it applies.

Read only: two values under HKLM, readable by any account (the dashboard may run as the service's account). Never
changes them. Off Windows, or when the values can't be read, nothing is shown.
"""
from __future__ import annotations

import sys
import time

POLICY_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
SEEN_SETTING = "uac_caution_seen"       # the reason the user last said "Got it" to
CACHE_S = 60.0                          # the dashboard asks every few seconds; Windows' setting rarely changes

_cache: tuple[float, str | None] | None = None


def _read_policy() -> dict:
    """EnableLUA and ConsentPromptBehaviorAdmin, as Windows has them (a missing value is left out)."""
    import winreg
    out = {}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, POLICY_KEY) as k:
        for name in ("EnableLUA", "ConsentPromptBehaviorAdmin"):
            try:
                out[name], _ = winreg.QueryValueEx(k, name)
            except OSError:
                pass
    return out


def reason(read=None, platform: str | None = None) -> str | None:
    """"off": User Account Control is off; "no_prompt": administrators are approved without a prompt; None: Windows
    asks (or this isn't Windows, or the setting can't be read: never a caution on a guess)."""
    if (platform or sys.platform) != "win32":
        return None
    try:
        v = (read or _read_policy)()
    except Exception:
        return None
    if v.get("EnableLUA") == 0:
        return "off"
    if v.get("ConsentPromptBehaviorAdmin") == 0:
        return "no_prompt"
    return None


def _cached_reason() -> str | None:
    global _cache
    now = time.monotonic()
    if _cache is None or now - _cache[0] > CACHE_S:
        _cache = (now, reason())
    return _cache[1]


def caution(reg, why: str | None = None) -> dict | None:
    """What the dashboard shows, or None: shown until the user says "Got it" for this reason. If Windows is later
    set to never ask in the other way (off vs. no prompt), it is shown again."""
    why = _cached_reason() if why is None else why
    if not why:
        return None
    try:
        if reg.get_setting(SEEN_SETTING) == why:
            return None
    except Exception:
        return None
    return {"reason": why}


def seen(reg, why: str | None = None) -> None:
    """The user said "Got it": not shown again for this reason."""
    why = _cached_reason() if why is None else why
    if why:
        reg.set_setting(SEEN_SETTING, why)
