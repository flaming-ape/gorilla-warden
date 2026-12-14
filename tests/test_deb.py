# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The .deb's package scripts touch only the user services that run the packaged app (/opt/gorilla-warden),
never a zip install's, and never fail the apt run. Real getent/systemctl are replaced by stubs."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import make_deb  # noqa: E402
from gw import service  # noqa: E402


class DebBase(unittest.TestCase):
    """Stubs for getent, systemctl and runuser; users whose per-user unit runs the packaged app or a zip."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gw-deb-")
        self.bin, self.calls = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "calls")
        os.makedirs(self.bin)
        users = {"deb": [make_deb.APP + "/gorilla-warden"],
                 "zip": ["/home/zip/gw/.venv/bin/python", "-m", "gw.app"],
                 "spaced": [make_deb.APP + "/gorilla-warden"],
                 "none": None}
        lines = []
        for u, cmd in users.items():
            home = os.path.join(self.tmp, "home", u)
            os.makedirs(home)
            if cmd:
                unit = service.paths("linux", home)["unit"]
                os.makedirs(os.path.dirname(unit))
                ddir = "/home/x/my data" if u == "spaced" else "/home/x/data"
                with open(unit, "w") as f:
                    f.write(service.systemd_unit(cmd, ddir))
            lines.append(f"{u}:x:1000:1000::{home}:/bin/sh")
        self.stub("getent", "cat <<'EOF'\n" + "\n".join(lines) + "\nEOF\n")
        self.stub("systemctl", f'echo "$*" >> {self.calls}\n[ "$3" = "deb@" ] || exit 1\n')   # others: no manager
        self.stub("runuser", f'echo "runuser $*" >> {self.calls}.runuser\nexit 3\n')     # a failure mustn't fail apt

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)

    def run_script(self, text, *args):
        p = os.path.join(self.tmp, "script")
        with open(p, "w") as f:
            f.write(text)
        env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"]}
        r = subprocess.run(["sh", p, *args], env=env, capture_output=True, text=True)
        calls = []
        if os.path.exists(self.calls):
            with open(self.calls) as f:
                calls = f.read().splitlines()
        return r, calls



@unittest.skipUnless(shutil.which("sh") and os.name != "nt", "POSIX shell")
class DebScripts(DebBase):
    def test_upgrade_restarts_only_packaged_services(self):
        r, calls = self.run_script(make_deb.POSTINST, "configure", "0.4.0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(calls), ["--user -M deb@ try-restart gorilla-warden.service",
                                         "--user -M spaced@ try-restart gorilla-warden.service"])

    def test_fresh_install_explains_next_step_and_touches_nothing(self):
        r, calls = self.run_script(make_deb.POSTINST, "configure", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gorilla-warden service install", r.stdout)
        self.assertEqual(calls, [])

    def test_remove_stops_packaged_services_even_if_a_manager_is_down(self):
        r, calls = self.run_script(make_deb.PRERM, "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(calls), ["--user -M deb@ disable --now gorilla-warden.service",
                                         "--user -M spaced@ disable --now gorilla-warden.service"])

    def test_remove_clears_packaged_units_of_users_whose_manager_is_down(self):
        # with the unit left, the user's systemd restarts the deleted /opt app every 3 s from the next login
        units = {}
        for u in ("deb", "zip", "spaced"):
            unit = service.paths("linux", os.path.join(self.tmp, "home", u))["unit"]
            wants = os.path.join(os.path.dirname(unit), "default.target.wants")
            os.makedirs(wants)
            os.symlink("../gorilla-warden.service", os.path.join(wants, "gorilla-warden.service"))
            units[u] = unit
        r, _ = self.run_script(make_deb.PRERM, "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        gone = {u: not os.path.lexists(p) for u, p in units.items()}
        links = {u: not os.path.lexists(os.path.join(os.path.dirname(p), "default.target.wants",
                                                     "gorilla-warden.service")) for u, p in units.items()}
        self.assertEqual(gone, {"deb": False, "zip": False, "spaced": True})    # deb: systemctl did it
        self.assertEqual(links, {"deb": False, "zip": False, "spaced": True})   # zip: not this package's

    def test_remove_clears_the_packaged_tray_entries_only(self):
        # left behind, the next login would start a tray from the removed /opt app (a start error each login)
        entries = {}
        for u, cmd in (("deb", [make_deb.APP + "/gorilla-warden"]), ("spaced", [make_deb.APP + "/gorilla-warden"]),
                       ("zip", ["/home/zip/gw/.venv/bin/python", "-m", "gw.app"])):
            entry = service.paths("linux", os.path.join(self.tmp, "home", u))["autostart"]
            os.makedirs(os.path.dirname(entry))
            with open(entry, "w") as f:
                f.write(service.tray_autostart(cmd, "/home/x/my data" if u == "spaced" else "/home/x/data"))
            entries[u] = entry
        # a user's autostart folder that's a link: root never follows it
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        linked = service.paths("linux", os.path.join(self.tmp, "home", "none"))["autostart"]
        os.makedirs(os.path.dirname(os.path.dirname(linked)))
        os.symlink(elsewhere, os.path.dirname(linked))
        with open(os.path.join(elsewhere, "gorilla-warden-tray.desktop"), "w") as f:
            f.write(service.tray_autostart([make_deb.APP + "/gorilla-warden"], "/d"))
        entries["none"] = os.path.join(elsewhere, "gorilla-warden-tray.desktop")
        r, _ = self.run_script(make_deb.PRERM, "upgrade", "0.4.2")
        self.assertEqual({u: os.path.exists(p) for u, p in entries.items()},
                         {"deb": True, "spaced": True, "zip": True, "none": True})
        r, _ = self.run_script(make_deb.PRERM, "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({u: os.path.exists(p) for u, p in entries.items()},
                         {"deb": False, "spaced": False, "zip": True, "none": True})

    def test_remove_disconnects_the_agents_of_each_packaged_user(self):
        # Claude Code, Codex... were left pointed at the removed app's port, so they stopped working
        r, calls = self.run_script(make_deb.PRERM, "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.calls + ".runuser") as f:
            ran = sorted(f.read().splitlines())
        home = lambda u: os.path.join(self.tmp, "home", u)     # noqa: E731
        self.assertEqual(ran, [f"runuser -u {u} -- env -i HOME={home(u)} USER={u} LOGNAME={u} PATH=/usr/bin:/bin "
                               f"{make_deb.APP}/gorilla-warden connect disconnect --all" for u in ("deb", "spaced")])
        r, _ = self.run_script(make_deb.PRERM, "upgrade", "0.4.2")
        with open(self.calls + ".runuser") as f:
            self.assertEqual(len(f.read().splitlines()), 2)     # an upgrade disconnects nothing

    def test_upgrade_does_not_stop_anything(self):
        r, calls = self.run_script(make_deb.PRERM, "upgrade", "0.4.2")
        self.assertEqual((r.returncode, calls), (0, []))



@unittest.skipUnless(shutil.which("sh") and os.name != "nt", "POSIX shell")
class DebSystemService(DebBase):
    """The system service (its own account) running this package's app: an upgrade restarts it; a removal
    disconnects every user's tray-connected programs and removes its unit, tray entry and command (data kept),
    or it would restart the deleted app every 3 s."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        # "sys": no per-user unit, but its tray connected programs (its list in its own folder)
        self.sys_home = os.path.join(self.tmp, "home", "sys")
        os.makedirs(os.path.join(self.sys_home, ".local", "share", "gorilla-warden"))
        with open(os.path.join(self.sys_home, ".local", "share", "gorilla-warden", "connected.json"), "w") as f:
            f.write('{"agents": {}}')
        with open(os.path.join(self.bin, "getent")) as f:
            body = f.read()
        self.stub("getent", body.replace("\nEOF", f"\nsys:x:1001:1001::{self.sys_home}:/bin/sh\nEOF")
                  .replace("#!/bin/sh\n", "", 1))
        self.data = self.root + service.SYS_DATA + "/gorilla-warden.db"
        os.makedirs(os.path.dirname(self.data))
        with open(self.data, "w") as f:
            f.write("keep")

    def install(self, prog):
        for path, text in ((service.SYS_UNIT, service.systemd_system_unit([prog])),
                           (service.SYS_TRAY, service.tray_autostart([prog], None))):
            os.makedirs(os.path.dirname(self.root + path), exist_ok=True)
            with open(self.root + path, "w") as f:
                f.write(text)
        os.makedirs(os.path.dirname(self.root + service.SYS_COMMAND), exist_ok=True)
        os.symlink(prog, self.root + service.SYS_COMMAND)

    def script(self, text):
        for p in (service.SYS_UNIT, service.SYS_TRAY, service.SYS_COMMAND):
            text = text.replace(f"={p}\n", f"={self.root}{p}\n")
        return text

    def gone(self):
        return {p: not os.path.lexists(self.root + p)
                for p in (service.SYS_UNIT, service.SYS_TRAY, service.SYS_COMMAND)}

    def ran(self):
        if not os.path.exists(self.calls + ".runuser"):
            return []
        with open(self.calls + ".runuser") as f:
            return sorted(line.split()[2] for line in f.read().splitlines())

    def test_upgrade_restarts_the_system_service(self):
        self.install(make_deb.APP + "/gorilla-warden")
        r, calls = self.run_script(self.script(make_deb.POSTINST), "configure", "0.6.0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("try-restart gorilla-warden.service", calls)          # the system manager, no --user

    def test_fresh_install_mentions_the_system_service(self):
        r, calls = self.run_script(self.script(make_deb.POSTINST), "configure", "")
        self.assertIn("sudo gorilla-warden service install --system", r.stdout)
        self.assertEqual(calls, [])

    def remove(self, prog):
        self.install(prog)
        r, calls = self.run_script(self.script(make_deb.PRERM), "upgrade", "0.6.0")
        self.assertFalse(any(self.gone().values()))                  # an upgrade removes nothing
        r, calls = self.run_script(self.script(make_deb.PRERM), "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("disable --now gorilla-warden.service", calls)
        self.assertEqual(set(self.gone().values()), {True})
        self.assertTrue(os.path.exists(self.data))                   # data stays
        self.assertEqual(self.ran(), ["deb", "spaced", "sys"])       # sys: its tray's list

    def test_remove_takes_the_system_service_away_keeping_its_data(self):
        self.remove(make_deb.APP + "/gorilla-warden")

    def test_remove_also_when_installed_through_the_usr_bin_link(self):
        self.remove("/usr/bin/gorilla-warden")

    def test_a_system_service_from_elsewhere_is_left_alone(self):
        self.install("/srv/gw/gorilla-warden")
        r, calls = self.run_script(self.script(make_deb.PRERM), "remove")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.gone().values()), {False})
        self.assertNotIn("disable --now gorilla-warden.service", calls)
        self.assertEqual(self.ran(), ["deb", "spaced"])                      # no system service of ours: not sys


class DebGlibcFloor(unittest.TestCase):
    """libc6 (>= x.y) comes from what the bundle's files need (glibc_floor), not from the build machine's glibc,
    which made a .deb built on a newer system refuse to install on older ones. Floor and confstr are mocked
    (no objdump or glibc on Windows/macOS)."""
    def deps(self, floor=None, build="2.43"):
        from unittest import mock
        import glibc_floor
        with mock.patch.object(glibc_floor, "floor", side_effect=floor) as f, \
                mock.patch.object(make_deb.os, "confstr", return_value=f"glibc {build}", create=True), \
                mock.patch("builtins.print"):
            text = make_deb.control("amd64", 1, "1.0", make_deb.needed_glibc("/b"))
        f.assert_called_once_with("/b")
        return [ln for ln in text.splitlines() if ln.startswith("Depends:")]

    def test_the_bundles_floor_not_the_build_machines(self):
        self.assertEqual(self.deps(lambda b: ((2, 35, 0), {"gorilla-warden": (2, 35, 0)})),
                         ["Depends: libc6 (>= 2.35)"])

    def test_three_part_versions_kept(self):
        self.assertEqual(self.deps(lambda b: ((2, 3, 4), {"x": (2, 3, 4)})), ["Depends: libc6 (>= 2.3.4)"])

    def test_no_objdump_falls_back_to_the_build_glibc(self):
        def missing(b):
            raise FileNotFoundError("objdump")
        self.assertEqual(self.deps(missing), ["Depends: libc6 (>= 2.43)"])

    def test_unreadable_file_falls_back(self):
        def bad(b):
            raise SystemExit("objdump couldn't read x")
        self.assertEqual(self.deps(bad), ["Depends: libc6 (>= 2.43)"])

    def test_no_elf_files_falls_back(self):
        self.assertEqual(self.deps(lambda b: ((0, 0, 0), {})), ["Depends: libc6 (>= 2.43)"])


if __name__ == "__main__":
    unittest.main()
