# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Service smoke test (Definition of Done 2), for a disposable machine such as a CI runner: installs the REAL
background service, checks the proxy answers, kills the service's process and checks the OS restarts it,
then uninstalls and checks it's gone. Windows (a Windows Service; GitHub's runners have admin rights) and Linux
(a systemd user service; CI turns on linger so the runner user has a service manager).

    python -m harness.service_smoke                  # exit 0 = pass
    python -m harness.service_smoke --restart-only   # an already installed service (e.g. the macOS .pkg's
                                                     # LaunchAgent): kill it, check the OS restarts it
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

from gw import service

PORT = 8790


def up(timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=2) as r:
                if r.status == 200:
                    return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def down(timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=2)
        except OSError:
            return True
        time.sleep(0.5)
    return False


def service_pid() -> int:
    if service.platform() == "macos":
        out = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{service.MAC_LABEL}"],
                             capture_output=True, text=True).stdout
        for line in out.splitlines():
            if line.strip().startswith("pid = "):
                return int(line.split("=")[1])
        return 0
    if service.platform() == "linux":
        out = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", f"{service.NAME}.service"],
                             capture_output=True, text=True).stdout
        return int(out.strip().partition("=")[2] or 0)
    out = subprocess.run(["sc.exe", "queryex", service.WIN_NAME], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.strip().startswith("PID"):
            return int(line.split(":")[1])
    return 0


def kill_and_restart(step) -> None:
    """Kill only the service's own process (as a crash would): its children must not outlive it and keep the
    ports. Then the OS must start it again."""
    pid = service_pid()
    step("service process found", pid > 0, f"(pid {pid})")
    if service.platform() == "windows":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        t1 = time.time()
        step("goes down when killed", down(20))
    else:
        # the OS may restart it faster than a poll sees the port go quiet: check the old children instead
        kids = [int(x) for x in subprocess.run(["pgrep", "-P", str(pid)], capture_output=True,
                                                text=True).stdout.split()]
        if pid > 0:
            os.kill(pid, 9)
        t1 = time.time()

        def alive(p):
            try:
                os.kill(p, 0)
                return True
            except OSError:
                return False
        gone = wait_gone(lambda: not any(alive(k) for k in kids), 20)
        step("its workers and dashboard don't outlive it", kids and gone,
             f"({len(kids)} children; still running: {[k for k in kids if alive(k)]})")
    step("the OS restarts it", up(60) and service_pid() not in (0, pid), f"({time.time() - t1:.1f} s)")


def wait_gone(cond, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return cond()


def main() -> int:
    if "--restart-only" in sys.argv:
        ok = True

        def step(name, passed, detail=""):
            nonlocal ok
            ok &= bool(passed)
            print(f"{'PASS' if passed else 'FAIL'}  {name} {detail}", flush=True)
        step("installed service answers", up(30))
        kill_and_restart(step)
        print("service restart smoke:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    if service.platform() == "macos":
        print("service smoke: skipped on macOS (no GUI session for a LaunchAgent on CI runners; the .pkg job "
              "installs one for the signed-in user and runs --restart-only on it)")
        return 0
    if service.platform() == "windows":
        # not under the user's Temp: install refuses a data folder whose parent another account than SYSTEM or
        # Administrators may change (the user owns their profile), so it goes straight under the system drive, where
        # the guide tells people to put one of their own
        ddir = os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "gw-service-smoke")
    else:
        ddir = os.path.join(tempfile.gettempdir(), "gw-service-smoke")
    results, ok = {}, True

    def step(name, passed, detail=""):
        nonlocal ok
        results[name] = {"pass": bool(passed), "detail": detail}
        ok &= bool(passed)
        print(f"{'PASS' if passed else 'FAIL'}  {name} {detail}", flush=True)

    t0 = time.time()
    print(service.install(ddir))
    step("starts after install", up(90), f"({time.time() - t0:.1f} s)")
    step("status says running", service.status() == "running", service.status())
    kill_and_restart(step)
    print(service.uninstall())
    step("stopped after uninstall", down(30))
    step("status says not installed", service.status() == "not installed", service.status())
    log = os.path.join(ddir, "service-smoke.json")
    with open(log, "w") as f:
        json.dump(results, f, indent=1)
    print("service smoke:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
