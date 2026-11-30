# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows: does the INSTALLED tray tell how Claude Code and Codex CLI sign in, from fake sign-in files in the exact
places the programs keep them, and does the dashboard gray Connect the same way (the initech's 0.6.2 install test, note 1)?
Part of harness/installer_smoke.py, which runs on a Windows runner for bundle-win/<name> builds and in the release
run itself (the build without subscriptions).

Where the programs keep a subscription sign-in on Windows (checked Nov 16):
  - Claude Code: %USERPROFILE%\\.claude\\.credentials.json ("claudeAiOauth"), or under CLAUDE_CONFIG_DIR when set
    (code.claude.com/docs/en/authentication: "On Windows, credentials are stored in
    %USERPROFILE%\\.claude\\.credentials.json"); its account record "oauthAccount" in %USERPROFILE%\\.claude.json.
  - Codex CLI: %USERPROFILE%\\.codex\\auth.json (CODEX_HOME), auth_mode "chatgpt" / "tokens". File is the default
    store (openai/codex rust-v0.160.0, codex-rs/config/src/types.rs: AuthCredentialsStoreMode #[default] File);
    with cli_auth_credentials_store = "keyring"/"auto" it may be in Windows Credential Manager instead, which
    Gorilla Warden doesn't read: then it can't tell, and asks with Cancel the default.

Every value written is fake (no token, no key). On a CI runner the real profile is used (the exact places); anywhere
else a scratch profile (USERPROFILE / APPDATA moved for the tray only), so a person's real sign-in files are never
touched, and the dashboard part is skipped there.
"""
import json
import os
import shutil
import subprocess
import tempfile

AWAITING = "Function Awaiting Providers' Approval"
FLAGS_MODULE = b"gw._build_flags"
CLEAR = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY")

CASES = {
    # Claude Code signed in (its credentials file), Codex CLI signed in with ChatGPT
    "plan sign-ins": ({r".claude\.credentials.json": {"claudeAiOauth": {"accessToken": "fake-access",
                                                                         "subscriptionType": "max"}},
                       r".codex\auth.json": {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                                             "tokens": {"id_token": "fake-id", "access_token": "fake-access"}}},
                      {"claude-code": "subscription", "codex": "subscription"}),
    # Claude Code's account record only (no credentials file), Codex CLI with an API key
    "account record + Codex key": ({r".claude\settings.json": {}, r".claude.json": {"oauthAccount": {
                                        "emailAddress": "fake@example.invalid"}},
                                    r".codex\auth.json": {"auth_mode": "apikey", "OPENAI_API_KEY": "fake-key"}},
                                   {"claude-code": "subscription", "codex": "key"}),
}


def _write(home: str, files: dict) -> list[str]:
    made = []
    for rel, obj in files.items():
        p = os.path.join(home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        made.append(p)
    return made


def _report(tray_exe: str, env: dict) -> dict:
    appdata = env.get("APPDATA") or os.path.join(env["USERPROFILE"], "AppData", "Roaming")
    path = os.path.join(appdata, "GorillaWarden", "programs.json")
    if os.path.exists(path):
        os.remove(path)
    r = subprocess.run([tray_exe, "--programs-report"], env=env, timeout=60)
    if r.returncode != 0 or not os.path.exists(path):
        raise RuntimeError(f"no programs.json (exit {r.returncode})")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def run(step, tray_exe: str, main_exe: str, api=None) -> None:
    """step(name, passed, detail) per check; api(method, path) -> (status, body) for the dashboard part (signed in),
    or None to skip it."""
    ci = os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true"
    env = {k: v for k, v in os.environ.items() if k not in CLEAR}
    scratch = None
    if ci:
        home = env["USERPROFILE"]
    else:
        scratch = tempfile.mkdtemp(prefix="gw-signin-")
        home = os.path.join(scratch, "profile")
        env.update(USERPROFILE=home, HOME=home, APPDATA=os.path.join(home, "AppData", "Roaming"))
        api = None
    places = {os.path.join(home, rel) for files, _ in CASES.values() for rel in files}
    present = sorted(p for p in places if os.path.exists(p))
    if present:
        step("sign-in detection on Windows (fake sign-in files)", False,
             f"not run: real files already in place: {present}")
        return
    with open(main_exe, "rb") as f:
        no_subs = FLAGS_MODULE in f.read()
    made = []
    try:
        for name, (files, want) in CASES.items():
            made = _write(home, files)
            try:
                rep = _report(tray_exe, env)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                step(f"tray reports sign-ins: {name}", False, str(e)[:160])
                continue
            got = {k: (rep["programs"].get(k) or {}).get("signin") for k in want}
            step(f"tray tells the sign-in from the files in {home}: {name}", got == want, f"(got {got})")
            step(f"tray built like the service (subscriptions {'left out' if no_subs else 'built in'}): {name}",
                 rep.get("subscriptions_built") is (not no_subs), f"(tray: {rep.get('subscriptions_built')})")
            for kind, label in (("claude-code", "Claude Code"), ("codex", "Codex CLI")):
                gray = want[kind] == "subscription" and no_subs
                row = f"Connect {label}: {AWAITING}" if gray else f"Connect {label}"
                step(f"tray menu: {row!r} ({name})", row in rep.get("menu", []), f"(menu: {rep.get('menu')})")
            if name == "plan sign-ins" and api is not None:
                code, ob = api("GET", "/api/onboard")
                links = {l["kind"]: l.get("signin") for l in (ob or {}).get("links", [])}
                step("dashboard (the service, as SYSTEM) reads the tray's report: both sign in with a subscription",
                     code == 200 and links.get("claude-code") == "subscription" and links.get("codex") == "subscription",
                     f"(HTTP {code}, {links})")
            for p in made:
                os.remove(p)
            made = []
    finally:
        for p in made:
            if os.path.exists(p):
                os.remove(p)
        for d in (r".claude", r".codex"):
            try:
                os.rmdir(os.path.join(home, d))     # only if empty: only what this check made
            except OSError:
                pass
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
