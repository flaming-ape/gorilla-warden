# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Docker image smoke test (CI, Linux): run the image the way the Dockerfile header says and check it.

    docker build -t gorilla-warden:ci .
    python -m harness.docker_smoke [image]

Checks: proxy and dashboard answer on the published loopback ports; first-run setup is offered; the
master key is in the /keys volume, not /data; it runs as a non-root user; a restart keeps the data;
`docker stop` ends it cleanly (exit 0) well before Docker's 10 s kill.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

NAME = "gw-docker-smoke"


def sh(*args, check=True) -> str:
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip()[:500]}")
    return r.stdout.strip()


SLOW = float(os.environ.get("GW_SMOKE_SLOW", "1"))    # emulated image (arm64 under QEMU): stretch the waits


def up(url: str, seconds: float) -> bool:
    end = time.time() + seconds * SLOW
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def session() -> dict:
    with urllib.request.urlopen("http://127.0.0.1:8780/api/session", timeout=5 * SLOW) as r:
        return json.loads(r.read())


def main() -> int:
    image = sys.argv[1] if len(sys.argv) > 1 else "gorilla-warden:ci"
    ok = True

    def step(name, passed, detail=""):
        nonlocal ok
        ok &= bool(passed)
        print(f"{'PASS' if passed else 'FAIL'}  {name} {detail}", flush=True)

    sh("docker", "rm", "-f", NAME, check=False)
    for v in ("gw-smoke-data", "gw-smoke-keys"):
        sh("docker", "volume", "rm", "-f", v, check=False)
    t0 = time.time()
    sh("docker", "run", "-d", "--name", NAME, "-p", "127.0.0.1:8790:8790", "-p", "127.0.0.1:8780:8780",
       "-v", "gw-smoke-data:/data", "-v", "gw-smoke-keys:/keys", image)
    try:
        step("proxy answers", up("http://127.0.0.1:8790/healthz", 60), f"({time.time() - t0:.1f} s)")
        step("dashboard answers", up("http://127.0.0.1:8780/", 30))
        step("first-run setup offered", session().get("setup_needed") is True)
        step("runs as non-root", sh("docker", "exec", NAME, "id", "-u") not in ("", "0"))
        keys = sh("docker", "exec", NAME, "ls", "/keys", check=False)
        data = sh("docker", "exec", NAME, "ls", "/data", check=False)
        step("master key in /keys, not /data", "master.key" in keys and "master.key" not in data,
             f"(/keys: {keys!r}; /data: {data!r})")
        sh("docker", "restart", NAME)
        step("restart keeps the data", up("http://127.0.0.1:8790/healthz", 60) and
             "gorilla-warden.db" in sh("docker", "exec", NAME, "ls", "/data"))
        t1 = time.time()
        sh("docker", "stop", NAME)
        took = time.time() - t1
        code = sh("docker", "inspect", "-f", "{{.State.ExitCode}}", NAME)
        step("stops cleanly", code == "0" and took < 8 * SLOW, f"(exit {code}, {took:.1f} s)")
    finally:
        if not ok:
            print(sh("docker", "logs", "--tail", "60", NAME, check=False))
        sh("docker", "rm", "-f", NAME, check=False)
    print("docker smoke:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
