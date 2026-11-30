# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Windows installer smoke test (Definition of Done 2/3), for a disposable machine such as a CI runner: runs the
REAL installer silently, checks the service answers and everything is registered, runs the setup guide's steps
to a first tracked agent (harness/first_agent.py), then runs the uninstaller and
checks that it's all gone except the user's settings; then once more with the optional data deletion (/PURGE).
Run as administrator.

    python -m harness.installer_smoke [dist\\gorilla-warden-<ver>-windows-x86_64-installer.exe]   # exit 0 = pass
"""
import glob
import json
import os
import subprocess
import sys
import time

from gw import service
from harness.service_smoke import down, up

APP_DIR = os.path.join(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", r"C:\Program Files"),
                       "Gorilla Warden")
UNINST_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\GorillaWarden"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
LINK_KEY = r"Software\Classes\gorilla-warden"      # the dashboard's Connect links (gorilla-warden://...)
START_MENU = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs\Gorilla Warden")


def reg_value(hive, key: str, name: str):
    import winreg
    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def reg_key_exists(hive, key: str) -> bool:
    import winreg
    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
            return True
    except OSError:
        return False


def wait_until(cond, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.5)
    return cond()


def main() -> int:
    if service.platform() != "windows":
        print("installer smoke: skipped (Windows only)")
        return 0
    import winreg
    exe = sys.argv[1] if len(sys.argv) > 1 else (glob.glob(os.path.join("dist", "*-windows-*-installer.exe")) or [""])[0]
    if not os.path.exists(exe):
        print("installer smoke: no installer found (python packaging/make_windows_installer.py)")
        return 1
    ddir = service.default_data_dir()      # the service's data folder (C:\ProgramData\GorillaWarden)
    results, ok = {}, True

    def step(name, passed, detail=""):
        nonlocal ok
        results[name] = {"pass": bool(passed), "detail": detail}
        ok &= bool(passed)
        print(f"{'PASS' if passed else 'FAIL'}  {name} {detail}", flush=True)

    t0 = time.time()
    r = subprocess.run([exe, "/S"])
    step("installer exits 0", r.returncode == 0, f"(exit {r.returncode}, {time.time() - t0:.1f} s)")
    if r.returncode != 0 and os.path.exists(os.path.join(APP_DIR, "gorilla-warden.exe")):
        # a silent install's message goes nowhere: ask the copied program what service install would refuse
        why = subprocess.run([os.path.join(APP_DIR, "gorilla-warden.exe"), "service", "check-folders", "--program-dir",
                              APP_DIR], capture_output=True, text=True, errors="replace")
        print(f"      service check-folders: exit {why.returncode}: {(why.stdout + why.stderr).strip()[:600]}", flush=True)
    step("app in Program Files", os.path.exists(os.path.join(APP_DIR, "gorilla-warden.exe")), APP_DIR)
    step("service answers", up(90), f"({time.time() - t0:.1f} s after starting the installer)")
    step("status says running", service.status() == "running", service.status())
    # start at boot can't be tried on a runner (no reboot); check the service is set up for it, and for restarts
    qc = " ".join(subprocess.run(["sc.exe", "qc", service.WIN_NAME], capture_output=True, text=True).stdout.split())
    step("service starts at boot (automatic), as LocalSystem", "AUTO_START" in qc and "LocalSystem" in qc, qc[:160])
    qf = " ".join(subprocess.run(["sc.exe", "qfailure", service.WIN_NAME], capture_output=True, text=True).stdout.split())
    ff = " ".join(subprocess.run(["sc.exe", "qfailureflag", service.WIN_NAME], capture_output=True, text=True).stdout.split())
    step("service restarts on failure (3 restart actions, also on error exits)",
         qf.count("RESTART") >= 3 and "TRUE" in ff, (qf + " | " + ff)[-200:])
    step("listed in Settings > Apps", reg_value(winreg.HKEY_LOCAL_MACHINE, UNINST_KEY, "DisplayName") == "Gorilla Warden",
         str(reg_value(winreg.HKEY_LOCAL_MACHINE, UNINST_KEY, "DisplayVersion")))
    step("tray starts at sign-in (all users), windowed: no console window",
         "gorilla-warden-tray.exe" in str(reg_value(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, "GorillaWardenTray")))
    tray_exe = os.path.join(APP_DIR, "gorilla-warden-tray.exe")
    tray = subprocess.Popen([tray_exe]) if os.path.exists(tray_exe) else None
    time.sleep(4)       # it would have exited by now if it couldn't load (missing support file)
    step("tray program starts and keeps running", tray is not None and tray.poll() is None,
         "(not found)" if tray is None else f"(exit {tray.poll()})")
    if tray is not None and tray.poll() is None:
        tray.kill()
    step("Start menu entries (all users)", os.path.exists(os.path.join(START_MENU, "Gorilla Warden.lnk")), START_MENU)
    step("service addresses published for the trays",
         str(reg_value(winreg.HKEY_LOCAL_MACHINE, service.ADDR_KEY, "ProxyURL")).startswith("http://127.0.0.1:"),
         str(reg_value(winreg.HKEY_LOCAL_MACHINE, service.ADDR_KEY, "ProxyURL")))
    step("Connect link handler registered", "gorilla-warden-tray.exe" in str(
        reg_value(winreg.HKEY_LOCAL_MACHINE, LINK_KEY + r"\shell\open\command", "")))
    acl = subprocess.run(["icacls", ddir], capture_output=True, text=True).stdout
    step("data folder closed to other users", "Users" not in acl and "SYSTEM" in acl and "Administrators" in acl,
         " ".join(acl.split())[:160])
    step("settings created", os.path.exists(os.path.join(ddir, "gorilla-warden.toml")), ddir)

    def cert_line():
        try:
            with open(os.path.join(ddir, "gorilla-warden.log"), encoding="utf-8", errors="replace") as f:
                return next((ln.strip() for ln in f if ln.strip().startswith("Certificates:")), "")
        except OSError:
            return ""
    # the service's start-up line (gw/tls.py): Windows' own verifier fetches a missing root, Python's list doesn't
    wait_until(lambda: cert_line() != "", 30)
    step("certificates checked by the OS", cert_line() == "Certificates: checked by the operating system",
         repr(cert_line()))

    # the setup guide's steps, scripted, on the installed app: the machine's part of "download to first tracked agent"
    from harness import first_agent
    session = {}
    connected = first_agent.run(step=step, session_out=session)
    step("installer start to first tracked agent", connected, f"({time.time() - t0:.1f} s, scripted; a person adds reading and typing)")

    # how Claude Code and Codex CLI sign in, from fake files where they keep them on Windows: the installed tray
    # tells, grays Connect in a build without subscriptions, and the dashboard reads it (the initech's 0.6.2 test, note 1)
    from harness import signin_windows

    def ui_api(method, path):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:8780{path}", method=method,
                                     headers={"X-GW-UI": "1", "Authorization": f"Bearer {session.get('token')}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
    signin_windows.run(step, tray_exe, os.path.join(APP_DIR, "gorilla-warden.exe"), api=ui_api if session else None)

    # the notification ID the installed tray registers (the initech's 0.6.3 install check, note b: the toast header's icon):
    # the new ID with the ape PNG from the install folder, and 0.6.3's ID (planted here, as an upgrade has it) gone
    import winreg
    from gw.tray import APP_ID, OLD_APP_IDS
    ids = r"Software\Classes\AppUserModelId"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{ids}\{OLD_APP_IDS[0]}") as k:
        winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "Gorilla Warden")
    r = subprocess.run([tray_exe, "--register-notices"], timeout=60)
    icon = str(reg_value(winreg.HKEY_CURRENT_USER, rf"{ids}\{APP_ID}", "IconUri"))
    step(f"notifications registered as {APP_ID} with the ape PNG from the install folder",
         r.returncode == 0 and reg_value(winreg.HKEY_CURRENT_USER, rf"{ids}\{APP_ID}", "DisplayName") == "Gorilla Warden"
         and icon.lower().startswith(APP_DIR.lower()) and icon.endswith("toast-icon.png") and os.path.isfile(icon),
         f"(exit {r.returncode}, IconUri {icon})")
    step(f"0.6.3's notification ID removed ({OLD_APP_IDS[0]})",
         reg_value(winreg.HKEY_CURRENT_USER, rf"{ids}\{OLD_APP_IDS[0]}", "DisplayName") is None)

    # a folder that service install refuses must be refused before the running install is touched: the installer
    # stopped and removed the old service first, so a refusal only at the end left no service at all (Nov 1).
    # A folder an administrator makes straight under C:\ lets every user rename what's in it (Windows test PC).
    # No spaces: NSIS takes /D= unquoted, and list2cmdline would quote it
    parent = os.path.join(os.environ.get("SystemDrive", "C:") + "\\", "gw-smoke-tools")
    os.makedirs(parent, exist_ok=True)
    bad = os.path.join(parent, "GorillaWarden")
    r = subprocess.run([exe, "/S", "/D=" + bad])
    step("install into a folder others could swap: refused before anything changes, old service kept",
         r.returncode == 2 and not os.path.exists(bad) and service.status() == "running" and up(30),
         f"(exit {r.returncode}, {bad} {'made' if os.path.exists(bad) else 'not made'}, service {service.status()})")
    if not os.listdir(parent):
        os.rmdir(parent)

    # upgrade in place: the same installer again over the running install
    r = subprocess.run([exe, "/S"])
    step("reinstall over a running install", r.returncode == 0 and up(90), f"(exit {r.returncode})")
    # the reinstall stopped the service: its processes must have shut down cleanly (in-flight requests finished,
    # usage rows written), not been killed. The service's log says how each one exited.
    try:
        with open(os.path.join(ddir, "gorilla-warden.log"), encoding="utf-8", errors="replace") as f:
            stops = [line.strip() for line in f if line.startswith("Stopped. (exit codes:")]
    except OSError as e:
        stops = [f"no service log: {e}"]
    clean = bool(stops) and all(c.strip().endswith(" 0") for c in stops[-1].split(":", 1)[1].rstrip(")").split(","))
    step("service stop lets its processes finish (clean exits, in the service log)", clean,
         stops[-1] if stops else "(no stop recorded)")

    # an upgrade keeps the data folder of a service installed with --data-dir: the installer removes the old
    # service before `service install` runs, which then took the default folder (no settings, every connected
    # agent failing; Nov 1). Then back to the default folder for the steps below.
    app = os.path.join(APP_DIR, "gorilla-warden.exe")
    custom = os.path.join(os.environ.get("SystemDrive", "C:") + "\\", "gw-smoke-data")
    subprocess.run([app, "service", "uninstall"], capture_output=True)
    r1 = subprocess.run([app, "service", "install", "--data-dir", custom, "--no-check"], capture_output=True,
                        text=True)
    before = service.installed_data_dir()
    r = subprocess.run([exe, "/S"])
    after = service.installed_data_dir()
    step("upgrade keeps a custom data folder (service installed with --data-dir)",
         r1.returncode == 0 and r.returncode == 0 and up(90) and after is not None
         and os.path.normcase(after) == os.path.normcase(custom)
         and os.path.exists(os.path.join(custom, "gorilla-warden.toml")),
         f"(by hand: exit {r1.returncode} {(r1.stdout + r1.stderr).strip()[:200]!r}; data folder before {before}, "
         f"after the installer (exit {r.returncode}) {after})")
    subprocess.run([app, "service", "uninstall"], capture_output=True)
    subprocess.run([app, "service", "install", "--no-check"], capture_output=True)
    step("back on the default data folder", up(90) and service.installed_data_dir() in (None, ddir),
         str(service.installed_data_dir()))
    subprocess.run(["cmd.exe", "/d", "/c", "rd", "/s", "/q", custom], capture_output=True)

    uninst = os.path.join(APP_DIR, "uninstall.exe")
    t1 = time.time()
    subprocess.run([uninst, "/S"])      # NSIS copies itself to %TEMP% and returns at once: wait for the effects
    step("stopped after uninstall", down(60), f"({time.time() - t1:.1f} s)")
    step("app folder removed", wait_until(lambda: not os.path.exists(APP_DIR), 60))
    step("service removed", wait_until(lambda: service.status() == "not installed", 30), service.status())
    step("removed from Settings > Apps", reg_value(winreg.HKEY_LOCAL_MACHINE, UNINST_KEY, "DisplayName") is None)
    step("tray entry removed", reg_value(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, "GorillaWardenTray") is None)
    step("Start menu entries removed", not os.path.exists(START_MENU))
    step("Connect link handler removed", reg_value(winreg.HKEY_LOCAL_MACHINE, LINK_KEY, "URL Protocol") is None)
    step("service address key removed", not reg_key_exists(winreg.HKEY_LOCAL_MACHINE, service.ADDR_KEY))
    step("settings kept", os.path.exists(os.path.join(ddir, "gorilla-warden.toml")))

    # the optional "also delete settings and usage history" (ticked in the uninstaller, or /PURGE)
    r = subprocess.run([exe, "/S"])
    step("install again (keeps the old settings)", r.returncode == 0 and up(90))
    subprocess.run([uninst, "/S", "/PURGE"])
    step("uninstall with /PURGE: stopped", down(60))
    step("uninstall with /PURGE: data folder deleted", wait_until(lambda: not os.path.exists(ddir), 60), ddir)
    step("uninstall with /PURGE: app folder removed", wait_until(lambda: not os.path.exists(APP_DIR), 60))
    # the service (LocalSystem) deleted its own master key from its Credential Manager as it stopped
    ev = subprocess.run(["wevtutil", "qe", "Application", "/q:*[System[Provider[@Name='GorillaWarden']]]",
                         "/c:20", "/rd:true", "/f:xml"], capture_output=True, text=True).stdout
    step("uninstall with /PURGE: the service deleted its master key", "deleted its master key" in ev,
         (ev[ev.find("Gorilla Warden deleted"):][:160] if "Gorilla Warden deleted" in ev else
          ev[-300:] or "no GorillaWarden events"))
    with open("installer-smoke.json", "w") as f:
        json.dump(results, f, indent=1)
    print("installer smoke:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
