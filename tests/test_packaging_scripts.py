# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The macOS .pkg's uninstall.sh, run under sh with its folders moved into a temp dir and stand-ins for id, stat,
launchctl and pkgutil (launchctl records how it was called; it never runs the app or sudo)."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import make_macos_pkg  # noqa: E402


class _MacScript(unittest.TestCase):
    """A .pkg script run under sh with / moved into a temp dir. Stand-ins: the app records its arguments and answers
    with GW_*_RC; launchctl, sudo, pkgutil record or do nothing; stat gives the console user (GW_CONSOLE) and an
    owner (GW_OLD_UID); id says root for itself and 501 for anyone else."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gw-macpkg-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root, self.bin = os.path.join(self.tmp, "root"), os.path.join(self.tmp, "bin")
        self.app = self.root + make_macos_pkg.APP
        self.calls = os.path.join(self.tmp, "calls")
        os.makedirs(os.path.dirname(self.root + make_macos_pkg.BIN))
        self.put_app()
        os.makedirs(self.bin)
        self.stub("id", '[ "$1" = -u ] && [ -z "$2" ] && { echo 0; exit 0; }\n[ "$2" = bob ] && { echo 502; exit 0; }\necho 501\n')
        self.stub("who", 'printf "%b" "${GW_WHO-}"\n')     # signed-in sessions; none unless a test says
        self.stub("stat", '[ "$1" = -f%Su ] && { echo "${GW_CONSOLE-alice}"; exit 0; }\necho "${GW_OLD_UID:-0}"\n')
        # print: the icon's job is loaded when GW_TRAY_LOADED says so, until a bootout (GW_SLOW_GONE: the job is
        # still there for that many more prints after the bootout)
        self.stub("launchctl", f'echo "launchctl $*" >> {self.calls}\n'
                  f'case "$1" in\n'
                  f'  print) [ -n "${{GW_TRAY_LOADED-}}" ] || exit 113\n'
                  f'    [ -e {self.tmp}/out ] || exit 0\n'
                  f'    n=$(cat {self.tmp}/out); [ "$n" -lt "${{GW_SLOW_GONE:-0}}" ] && {{ echo $((n + 1)) > {self.tmp}/out; exit 0; }}\n'
                  f'    exit 113 ;;\n'
                  f'  bootout) echo 0 > {self.tmp}/out ;;\n'
                  f'esac\n'
                  f'exit ${{GW_LAUNCHCTL_RC:-0}}\n')
        self.stub("pkgutil", "exit 0\n")
        self.stub("sudo", f'echo "sudo $*" >> {self.calls}\n')        # never the real one
        self.stub("sleep", f'echo "sleep $*" >> {self.calls}.bg\n')     # the page's removal, in the background

    def put_app(self):
        os.makedirs(self.app, exist_ok=True)
        with open(self.app + "/gorilla-warden", "w") as f:
            f.write(f"""#!/bin/sh
echo "app $*" >> {self.calls}
case "$1 $2" in
  "service install") echo "install says: ${{GW_INSTALL_MSG:-Installed.}}"; exit ${{GW_INSTALL_RC:-0}} ;;
  "service check") echo "check says: not answering"; exit ${{GW_CHECK_RC:-0}} ;;
  "service uninstall") exit ${{GW_FAKE_RC:-0}} ;;
  "admin password-dialog") exit ${{GW_LINK_RC:-0}} ;;
esac
""")
        os.chmod(self.app + "/gorilla-warden", 0o755)
        if not os.path.lexists(self.root + make_macos_pkg.BIN):
            os.symlink(make_macos_pkg.APP + "/gorilla-warden", self.root + make_macos_pkg.BIN)

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)

    def run_script(self, text, args=(), **env):
        # paths into the temp root; readlink's answer is the link's own text, so the uninstall's "ours" check
        # compares against the unmoved APP (the link is made with it)
        text = (text.replace('"/Library/', f'"{self.root}/Library/').replace('"/usr/local/', f'"{self.root}/usr/local/')
                .replace(f'= "{self.root}{make_macos_pkg.APP}/gorilla-warden" ]', f'= "{make_macos_pkg.APP}/gorilla-warden" ]'))
        p = os.path.join(self.tmp, "script.sh")
        with open(p, "w") as f:
            f.write(text)
        e = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"], **{k: str(v) for k, v in env.items()}}
        e.pop("SUDO_USER", None)
        r = subprocess.run(["sh", p, *args], env=e, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        calls = []
        if os.path.exists(self.calls):
            with open(self.calls) as f:
                calls = f.read().splitlines()
            os.remove(self.calls)
        # the password windows' time limit (Nov 19) is checked in its own test; the rest compare the command without it
        self.within = [int(m.group(1)) for c in calls for m in [re.search(r" --within (-?\d+)$", c)] if m]
        calls = [re.sub(r" --within -?\d+$", "", c) for c in calls]
        return r, calls


@unittest.skipUnless(shutil.which("sh") and os.name != "nt", "POSIX shell")
class MacPostinstall(_MacScript):
    def run_post(self, **env):
        return self.run_script(make_macos_pkg.POSTINSTALL, **env)

    def old_app(self):
        old = self.root + make_macos_pkg.OLD_APP
        os.makedirs(old)
        open(old + "/uninstall.sh", "w").close()
        return old

    def leftovers(self, listed=True):
        """_internal as an upgrade over an older version leaves it: the new package's files (one a link to a folder,
        as Python.framework's Versions/Current) plus what only the older version had."""
        i = self.app + "/_internal"
        os.makedirs(i + "/Python.framework/Versions/3.14")
        os.makedirs(i + "/gone/deeper")
        for n in ("keep.so", "Python.framework/Versions/3.14/Python", "libpython3.14.dylib", "gone/deeper/old.pyd"):
            open(f"{i}/{n}", "w").close()
        os.symlink("3.14", i + "/Python.framework/Versions/Current")
        os.symlink("keep.so", i + "/old-link")
        kept = ["_internal", "_internal/keep.so", "_internal/Python.framework", "_internal/Python.framework/Versions",
                "_internal/Python.framework/Versions/3.14", "_internal/Python.framework/Versions/3.14/Python",
                "_internal/Python.framework/Versions/Current"]
        if listed:
            with open(f"{self.app}/{make_macos_pkg.FILES}", "w") as f:
                f.write(make_macos_pkg.payload_list_text(kept))
        return i

    def test_an_upgrade_removes_what_only_the_earlier_version_had(self):
        # Mac mini, Dec 1: 0.6.4's libpython3.14.dylib stayed in _internal after the 0.7.0 package
        i = self.leftovers()
        r, calls = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        for n in ("libpython3.14.dylib", "gone/deeper/old.pyd", "old-link"):
            self.assertFalse(os.path.lexists(f"{i}/{n}"), n)
            self.assertIn(f"removed _internal/{n} (left by an earlier version)", r.stdout)
        self.assertFalse(os.path.exists(i + "/gone"))
        for n in ("keep.so", "Python.framework/Versions/3.14/Python"):
            self.assertTrue(os.path.isfile(f"{i}/{n}"), n)
        self.assertEqual(os.readlink(i + "/Python.framework/Versions/Current"), "3.14")
        self.assertTrue(os.path.isfile(f"{self.app}/{make_macos_pkg.FILES}"))
        # before the service restarts on the new program
        self.assertLess(r.stdout.index("removed _internal/"), r.stdout.index("install says"))

    def test_the_signature_signing_adds_to_a_listed_bundle_is_kept(self):
        # Mac mini, Dec 2: the list comes from the unsigned build; the initech's signing then adds
        # Python.framework/Versions/3.14/_CodeSignature/CodeResources. Removing it breaks the framework's signature.
        i = self.leftovers()
        sig = i + "/Python.framework/Versions/3.14/_CodeSignature"
        os.makedirs(sig)
        open(sig + "/CodeResources", "w").close()
        gone = i + "/gone/_CodeSignature"          # an old bundle's own signature goes with it
        os.makedirs(gone)
        open(gone + "/CodeResources", "w").close()
        r, _ = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(sig + "/CodeResources"))
        self.assertNotIn("_CodeSignature", r.stdout.replace("gone/_CodeSignature", ""))
        self.assertFalse(os.path.exists(i + "/gone"))
        self.assertFalse(os.path.exists(i + "/libpython3.14.dylib"))

    def test_no_list_removes_nothing(self):
        # a package older than this step, or a list removed by hand: nothing in _internal is touched
        i = self.leftovers(listed=False)
        r, _ = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        for n in ("libpython3.14.dylib", "gone/deeper/old.pyd", "old-link", "keep.so"):
            self.assertTrue(os.path.lexists(f"{i}/{n}"), n)
        self.assertNotIn("removed", r.stdout)
        self.assertIn("list of its own files is missing or damaged", r.stdout)

    def test_an_empty_or_damaged_list_removes_nothing(self):
        # The fixer's audit F-003 (Dec 8; the initech: fix in 0.8.0): an empty list removed every file of the new version in
        # _internal. Empty, cut short (with or without its last line), a wrong count, or not a list at all: as no list
        whole = make_macos_pkg.payload_list_text(["_internal", "_internal/keep.so", "_internal/Python.framework"])
        for name, text in [("empty", ""), ("cut short", whole[:len(whole) // 2]),
                           ("cut at a line end", whole.split("#end")[0]),
                           ("cut inside the last line", whole[:-2]),
                           ("count wrong", whole.replace("#end 3", "#end 2")),
                           ("count not a number", whole.replace("#end 3", "#end 3x")),
                           ("count missing", whole.replace("#end 3", "#end ")),
                           ("only the last line", "#end 0\n"), ("garbage", "\x00\xff junk\n")]:
            with self.subTest(name):
                i = self.leftovers(listed=False)
                with open(f"{self.app}/{make_macos_pkg.FILES}", "w", encoding="latin-1") as f:
                    f.write(text)
                r, _ = self.run_post()
                self.assertEqual(r.returncode, 0, r.stderr)
                for n in ("libpython3.14.dylib", "gone/deeper/old.pyd", "old-link", "keep.so",
                          "Python.framework/Versions/3.14/Python"):
                    self.assertTrue(os.path.lexists(f"{i}/{n}"), n)
                self.assertNotIn("removed", r.stdout)
                self.assertIn("list of its own files is missing or damaged", r.stdout)
                shutil.rmtree(i)

    def test_a_linked_internal_folder_is_left_alone(self):
        real = os.path.join(self.tmp, "elsewhere")
        os.makedirs(real)
        open(real + "/someone-elses", "w").close()
        os.symlink(real, self.app + "/_internal")
        with open(f"{self.app}/{make_macos_pkg.FILES}", "w") as f:
            f.write("_internal/keep.so\n")      # the link itself not listed: still left
        r, _ = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(real + "/someone-elses"))
        self.assertTrue(os.path.islink(self.app + "/_internal"))

    def test_system_install_moves_the_signed_in_users_install_then_asks_for_the_password(self):
        r, calls = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        apps = [c for c in calls if c.startswith("app ")]
        self.assertEqual(apps[0], "app service install --system --from-user alice --no-check")
        self.assertTrue(apps[1].startswith("app service check --data-dir "), apps)
        self.assertIn(make_macos_pkg.SYS_DATA, apps[1])
        # Initech, Nov 18 (3a): root's password dialog on alice's screen, no setup link; then the dashboard opens
        self.assertEqual(apps[2], "app admin password-dialog --for alice --only-if-unset --data-dir " + self.root + make_macos_pkg.SYS_DATA)
        self.assertFalse([c for c in calls if "setup-link" in c], calls)
        self.assertIn("sudo -u alice open http://127.0.0.1:8780/", calls[-1])
        self.assertIn("install says", r.stdout)                   # the move/reset message is kept in the log
        # the ape icon is there before anything points to it (the initech's MacBook, Nov 18): started in alice's session
        boot = [i for i, c in enumerate(calls) if c.startswith("launchctl bootstrap gui/501 ")]
        self.assertEqual(len(boot), 1, calls)
        self.assertTrue(calls[boot[0]].endswith(make_macos_pkg.TRAY), calls[boot[0]])
        self.assertLess(boot[0], calls.index(apps[2]))           # before the password window and its messages
        self.assertFalse([c for c in calls if "kickstart" in c])

    def test_an_update_restarts_the_running_ape_icon(self):
        r, calls = self.run_post(GW_LAUNCHCTL_RC=37)         # bootstrap: already loaded
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"launchctl kickstart -k gui/501/{make_macos_pkg.LABEL}.tray", calls)

    def test_an_update_takes_the_loaded_icon_out_and_loads_it_again(self):
        """Mac mini, Nov 27: launchd keeps the program's signature rule from the load; after an install that changed
        the signature (unsigned over signed, signed over unsigned) a launch failed it and the icon stayed stuck
        ("exit 78" every 10 s, for 3 days once) until it was taken out and loaded again; kickstart -k didn't help."""
        r, calls = self.run_post(GW_TRAY_LOADED=1, GW_SLOW_GONE=3)
        self.assertEqual(r.returncode, 0, r.stderr)
        job = f"gui/501/{make_macos_pkg.LABEL}.tray"
        out = calls.index(f"launchctl bootout {job}")
        boot = [i for i, c in enumerate(calls) if c.startswith("launchctl bootstrap gui/501 ")]
        self.assertEqual(len(boot), 1, calls)
        self.assertLess(out, boot[0])
        # loaded again only after the old job is gone: printed until it answers "not loaded"
        self.assertEqual(calls[out + 1:boot[0]], [f"launchctl print {job}"] * 4, calls)
        self.assertFalse([c for c in calls if "kickstart" in c], calls)

    def test_a_fresh_install_doesnt_take_anything_out(self):
        r, calls = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in calls if "bootout" in c], calls)

    def test_a_job_that_never_goes_is_waited_for_at_most_ten_seconds(self):
        r, calls = self.run_post(GW_TRAY_LOADED=1, GW_SLOW_GONE=1000)
        self.assertEqual(r.returncode, 0, r.stderr)
        prints = [c for c in calls if c.startswith("launchctl print ")]
        self.assertEqual(len(prints), 1 + 50, len(prints))      # the first look, then 50 x 0.2 s
        self.assertTrue([c for c in calls if c.startswith("launchctl bootstrap gui/501 ")], calls)

    def test_an_update_with_nobody_at_the_screen_still_restarts_the_signed_in_users_icon(self):
        """Mac mini, Nov 23: Update now approved, then the login window showed (the screen's owner is root), so
        the icon kept running the old program until the next sign-in."""
        r, calls = self.run_post(GW_LAUNCHCTL_RC=37, GW_CONSOLE="root",
                                 GW_WHO="alice    console  Nov 22 16:33\nalice    ttys000  Nov 22 16:40\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"launchctl kickstart -k gui/501/{make_macos_pkg.LABEL}.tray", calls)
        self.assertIn("nobody is signed in", r.stdout)       # still no password window for nobody
        self.assertFalse([c for c in calls if "password-dialog" in c], calls)

    def test_every_signed_in_user_gets_the_icon_once(self):
        r, calls = self.run_post(GW_WHO="alice    console  Nov 22 16:33\nbob      console  Nov 22 17:26\n"
                                         "root     console  Nov 22 09:00\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        boot = sorted(c.split()[2] for c in calls if c.startswith("launchctl bootstrap gui/"))
        self.assertEqual(boot, ["gui/501", "gui/502"])       # alice (also at the screen) once, bob, never root

    def test_the_command_link_only_where_nothing_else_is(self):
        b = self.root + make_macos_pkg.BIN
        new = self.root + make_macos_pkg.APP + "/gorilla-warden"      # the script's paths are moved into root
        for before, expect in ((None, new), (self.root + make_macos_pkg.OLD_APP + "/gorilla-warden", new),
                               ("/opt/homebrew/bin/other", "/opt/homebrew/bin/other")):
            if os.path.lexists(b):
                os.remove(b)
            if before:
                os.symlink(before, b)
            r, _ = self.run_post()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(os.readlink(b), expect, before)
        os.remove(b)
        with open(b, "w") as f:      # a file of the user's: left, and the install goes on
            f.write("mine")
        r, calls = self.run_post()
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.islink(b))
        self.assertIn("app service install --system --from-user alice --no-check", calls)

    def test_upgrade_opens_the_plain_dashboard(self):
        r, calls = self.run_post(GW_LINK_RC=4)        # password already set
        self.assertEqual(r.returncode, 0)
        self.assertIn("sudo -u alice open http://127.0.0.1:8780/", calls[-1])

    def updating_mark(self, age_min=0, uid=0):
        m = self.root + make_macos_pkg.UPDATING
        os.makedirs(os.path.dirname(m), exist_ok=True)
        with open(m, "w") as f:
            f.write("0.7.0\n")
        if age_min:
            import time
            t = time.time() - age_min * 60
            os.utime(m, (t, t))
        return m

    def test_update_now_doesnt_open_the_dashboard_again(self):
        # the user clicked Update now in it: it's open already (review Nov 18)
        self.updating_mark()
        r, calls = self.run_post(GW_LINK_RC=4)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in calls if "8780" in c], calls)
        self.assertIn("app admin password-dialog --for alice --only-if-unset --data-dir " + self.root + make_macos_pkg.SYS_DATA, calls)

    def test_an_old_or_foreign_update_mark_still_opens_the_dashboard(self):
        m = self.updating_mark(age_min=30)      # left by a root step that was killed
        r, calls = self.run_post(GW_LINK_RC=4)
        self.assertIn("sudo -u alice open http://127.0.0.1:8780/", calls[-1])
        os.remove(m)
        self.updating_mark()
        r, calls = self.run_post(GW_LINK_RC=4, GW_OLD_UID=501)      # not root's
        self.assertIn("sudo -u alice open http://127.0.0.1:8780/", calls[-1])

    def test_the_update_mark_never_hides_the_first_run_dashboard(self):
        self.updating_mark()
        r, calls = self.run_post()      # a fresh install: the password was just chosen, so the dashboard opens
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("app admin password-dialog --for alice --only-if-unset --data-dir " + self.root + make_macos_pkg.SYS_DATA, calls)
        self.assertIn("sudo -u alice open http://127.0.0.1:8780/", calls[-1])

    def test_the_update_mark_is_where_the_root_step_writes_it(self):
        from gw import sysupdate
        self.assertEqual(make_macos_pkg.UPDATING, os.path.join(sysupdate.MAC_STATE, sysupdate.MAC_UPDATING))

    def test_no_password_chosen_or_a_failure_tells_the_user_and_opens_nothing(self):
        for rc, says in ((3, "2. Choose Set dashboard password."), (1, "Advanced, in Terminal: sudo "),
                         (2, "Advanced, in Terminal: sudo ")):
            r, calls = self.run_post(GW_LINK_RC=rc)
            self.assertEqual(r.returncode, 0)
            self.assertFalse([c for c in calls if "8780" in c], (rc, calls))
            alert = [c for c in calls if "osascript" in c]
            self.assertEqual(len(alert), 1, rc)
            # the message has line breaks: the stand-in's log holds it over several lines
            alert = ["\n".join(calls[calls.index(alert[0]):])]
            self.assertIn(says, alert[0])
            # plain words first, numbered steps; the command only on the Advanced line (the initech's standing order, Nov 18)
            self.assertIn("1. Click the ape icon in the menu bar.", alert[0])
            self.assertNotIn("sudo", alert[0].split(" end run ", 1)[1].split("Advanced")[0])     # the message only
            if rc != 3:
                self.assertIn(f"sudo {make_macos_pkg.APP}/gorilla-warden admin reset-password", alert[0])

    def test_every_window_is_gone_before_the_installer_stops_the_script(self):
        """Release run 44587830030 (Nov 19): the Installer stopped the script after about 10 minutes, while the
        password window waited for an answer nobody gave: "The install failed". Now the windows get what's left of
        9 minutes, keeping 2 for the alert after them, and that alert stays at most 2 minutes."""
        self.assertEqual((make_macos_pkg.BUDGET, make_macos_pkg.AFTER), (540, 120))
        r, calls = self.run_post(GW_LINK_RC=3)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.within), 1)
        self.assertTrue(415 <= self.within[0] <= 420, self.within)          # 540 - 120, less the seconds used
        alert = [c for c in calls if "osascript" in c][0]
        self.assertIn("giving up after ((item 2 of argv) as integer)", alert)
        msg = "\n".join(calls[calls.index(alert):])
        self.assertRegex(msg, r"\. (1[01]\d|120)$")                     # the alert's own time: at most 120
        # an early failure's alert keeps its 5 minutes (nothing waited before it)
        r, calls = self.run_post(GW_INSTALL_RC=1)
        msg = "\n".join(calls[calls.index([c for c in calls if "osascript" in c][0]):])
        self.assertRegex(msg, r" (29\d|300)$")

    def test_no_time_left_no_window_but_the_log_says_it(self):
        # tell with under 10 s left: only the Installer's log line, no alert
        text = make_macos_pkg.POSTINSTALL.replace("START=$(date +%s)", "START=$(( $(date +%s) - 600 ))")
        r, calls = self.run_script(text, GW_LINK_RC=3)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.within and self.within[0] < 0, self.within)
        self.assertFalse([c for c in calls if "osascript" in c], calls)
        self.assertIn("Gorilla Warden: No dashboard password was chosen yet.", r.stdout)

    def test_no_setup_link_anywhere(self):
        # Initech, Nov 18 (3a): an agent running as the user could read a setup page; none is made
        self.assertNotIn("setup-link", make_macos_pkg.POSTINSTALL)
        self.assertNotIn("/private/tmp/gw-setup", make_macos_pkg.POSTINSTALL)

    def test_sudo_commands_name_the_root_program(self):
        # /usr/local/bin is the user's on a Homebrew Mac: an agent could swap the link and get the admin's sudo
        for text in (make_macos_pkg.POSTINSTALL, make_macos_pkg.UNINSTALL):
            self.assertNotIn("sudo gorilla-warden", text)
        from gw import setup
        self.assertEqual(setup.MAC_PROGRAM, make_macos_pkg.APP + "/gorilla-warden")
        with mock.patch("sys.platform", "darwin"):
            self.assertEqual(setup.sudo_command(), setup.MAC_PROGRAM)

    def test_failed_install_tells_the_user_and_keeps_the_old_app(self):
        old = self.old_app()
        r, calls = self.run_post(GW_INSTALL_RC=1, GW_INSTALL_MSG="There isn't room")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(os.path.isdir(old))       # its per-user service still runs from there
        self.assertEqual([c for c in calls if c.startswith("app ")], ["app service install --system --from-user alice --no-check"])
        alert = [c for c in calls if "osascript" in c]
        self.assertEqual(len(alert), 1)
        alert = "\n".join(calls[calls.index(alert[0]):])        # the message has line breaks
        # plain words and steps first; the program's own words only on the Advanced line (initech, Nov 18)
        message = alert.split(" end run ", 1)[1]
        main, advanced = message.split("Advanced:")
        self.assertIn("couldn't be set up to run in the background", main)
        self.assertIn("1. Open the installer package again and install once more.", main)
        self.assertIn("support@flamingape.ai", main)
        self.assertNotIn("There isn't room", main)
        self.assertIn("There isn't room", advanced)

    def test_the_older_per_user_app_goes_after_a_move(self):
        old = self.old_app()
        r, _ = self.run_post()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(old))

    def test_the_older_app_folder_is_left_if_not_roots_or_a_link(self):
        old = self.old_app()
        self.run_post(GW_OLD_UID=501)
        self.assertTrue(os.path.isdir(old))
        shutil.rmtree(old)
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        open(target + "/uninstall.sh", "w").close()
        os.symlink(target, old)
        self.run_post()
        self.assertTrue(os.path.exists(target + "/uninstall.sh"))

    def test_check_failure_tells_the_user_and_makes_no_link(self):
        r, calls = self.run_post(GW_CHECK_RC=1)
        self.assertEqual(r.returncode, 0)
        self.assertFalse([c for c in calls if "password-dialog" in c], calls)
        self.assertTrue([c for c in calls if "osascript" in c and "not answering" in c], calls)

    def test_nobody_signed_in_installs_without_a_move_or_a_page(self):
        for console in ("", "root", "_mbsetupuser", "loginwindow"):
            r, calls = self.run_post(GW_CONSOLE=console)
            self.assertEqual(r.returncode, 0, console)
            apps = [c for c in calls if c.startswith("app ")]
            self.assertEqual(apps[0], "app service install --system --no-check", console)
            self.assertFalse([c for c in calls if "password-dialog" in c or c.startswith(("sudo", "launchctl"))],
                             calls)
            self.assertIn(f"sudo {make_macos_pkg.APP}/gorilla-warden admin reset-password --type-password", r.stdout)


@unittest.skipUnless(shutil.which("sh") and os.name != "nt", "POSIX shell")
class MacUninstall(_MacScript):
    def run_uninstall(self, *args, rc=0, **env):
        return self.run_script(make_macos_pkg.UNINSTALL, args, GW_FAKE_RC=rc, **env)

    def test_removes_the_system_service_then_the_app(self):
        r, calls = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["app service uninstall --system"])
        self.assertFalse(os.path.exists(self.app))
        self.assertFalse(os.path.exists(os.path.dirname(self.app)))
        self.assertFalse(os.path.lexists(self.root + make_macos_pkg.BIN))
        self.assertIn("is removed", r.stdout)
        self.assertIn("kept in", r.stdout)

    def test_purge_is_passed_on(self):
        r, calls = self.run_uninstall("--purge")
        self.assertEqual(calls, ["app service uninstall --system --purge"])
        self.assertNotIn("kept in", r.stdout)

    def test_failed_service_removal_leaves_the_app(self):
        r, _ = self.run_uninstall(rc=1)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(os.path.isdir(self.app))
        self.assertTrue(os.path.lexists(self.root + make_macos_pkg.BIN))
        self.assertNotIn("is removed", r.stdout)

    def test_declined_purge_keeps_its_message(self):
        r, _ = self.run_uninstall("--purge", rc=2)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Nothing was removed.", r.stdout)
        self.assertTrue(os.path.isdir(self.app))

    def test_a_run_cut_off_after_the_program_went_can_still_finish(self):
        os.remove(self.app + "/gorilla-warden")
        for p in (make_macos_pkg.DAEMON, make_macos_pkg.TRAY):
            os.makedirs(os.path.dirname(self.root + p), exist_ok=True)
            open(self.root + p, "w").close()
        r, calls = self.run_uninstall(rc=127)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["launchctl bootout system/" + make_macos_pkg.LABEL])
        for p in (make_macos_pkg.DAEMON, make_macos_pkg.TRAY):
            self.assertFalse(os.path.exists(self.root + p))
        self.assertFalse(os.path.exists(self.app))

    def test_a_cut_off_run_unloads_the_signed_in_users_menu_bar_item(self):
        """Removing the tray's plist doesn't unload it from the user's session (pre-review of Mac round 2)."""
        os.remove(self.app + "/gorilla-warden")
        r, calls = self.run_uninstall(rc=127, GW_OLD_UID="501")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["launchctl bootout system/" + make_macos_pkg.LABEL,
                                 f"launchctl bootout gui/501/{make_macos_pkg.LABEL}.tray"])

    def test_a_command_that_isnt_ours_is_left(self):
        os.remove(self.root + make_macos_pkg.BIN)
        os.symlink("/opt/homebrew/bin/something-else", self.root + make_macos_pkg.BIN)
        r, _ = self.run_uninstall()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.lexists(self.root + make_macos_pkg.BIN))

    def test_needs_root(self):
        self.stub("id", "echo 501\n")
        r, calls = self.run_uninstall()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls, [])
        self.assertTrue(os.path.isdir(self.app))


class MacPkgPaths(unittest.TestCase):
    def test_the_pkg_agrees_with_the_service(self):
        from gw import service
        self.assertEqual(make_macos_pkg.SYS_DATA, service.MAC_SYS_DATA)
        self.assertEqual(make_macos_pkg.DAEMON, service.MAC_SYS_PLIST)
        self.assertEqual(make_macos_pkg.TRAY, service.MAC_SYS_TRAY)
        self.assertEqual(make_macos_pkg.LABEL, service.MAC_LABEL)

    def test_the_app_is_under_a_folder_only_root_can_change(self):
        # /usr/local/lib is the user's on an Intel Mac with Homebrew: --system would refuse the program there
        self.assertTrue(make_macos_pkg.APP.startswith("/Library/"), make_macos_pkg.APP)
        self.assertNotIn(" ", make_macos_pkg.APP)      # typed in Terminal: sudo <APP>/uninstall.sh


class WindowsUninstallerDeletes(unittest.TestCase):
    """installer.nsi as text: the uninstaller runs as an administrator, and NSIS's RMDir /r follows a directory
    junction (top level and inside) and empties the folder it points to (NSIS 3.10, Windows test PC, Nov 1). Any user
    may make C:\\ProgramData\\GorillaWarden as one while it's missing. cmd's rd /s removes only the junction."""

    def test_no_recursive_rmdir_on_folders_a_user_could_make(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        recursive = [ln.strip() for ln in nsi.splitlines() if ln.strip().upper().startswith("RMDIR /R")]
        self.assertEqual(recursive, ['RMDir /r "$SMPROGRAMS\\${APP}"'])    # all users' Start menu: admins only
        self.assertIn("""nsExec::Exec '"$SYSDIR\\cmd.exe" /d /c rd /s /q "${path}"'""", nsi)
        for folder in ("$APPDATA\\GorillaWarden", "$INSTDIR\\_internal", "$INSTDIR\\versions"):
            self.assertIn(f'!insertmacro RemoveTree "{folder}"', nsi)



class PayloadFilesList(unittest.TestCase):
    def test_lists_every_path_under_internal_and_not_into_linked_folders(self):
        app = tempfile.mkdtemp(prefix="gw-macfiles-")
        self.addCleanup(shutil.rmtree, app, True)
        os.makedirs(app + "/_internal/Python.framework/Versions/3.14/lib")
        open(app + "/_internal/Python.framework/Versions/3.14/lib/x.so", "w").close()
        open(app + "/gorilla-warden", "w").close()
        if os.name != "nt":
            os.symlink("3.14", app + "/_internal/Python.framework/Versions/Current")
        make_macos_pkg.write_payload_files(app)
        with open(os.path.join(app, make_macos_pkg.FILES), encoding="utf-8") as f:
            rows = f.read().splitlines()
        want = ["_internal", "_internal/Python.framework", "_internal/Python.framework/Versions",
                "_internal/Python.framework/Versions/3.14", "_internal/Python.framework/Versions/3.14/lib",
                "_internal/Python.framework/Versions/3.14/lib/x.so"]
        if os.name != "nt":
            want.append("_internal/Python.framework/Versions/Current")
        self.assertEqual(rows, sorted(want) + [f"#end {len(want)}"])


class WindowsUpgradeRemovesOldProgramFiles(unittest.TestCase):
    """Windows test PC, Dec 1: an upgrade copied the new files over the old ones, so 44 files only the older versions
    had stayed, and the upgraded service still loaded one of them (_internal\\ucrtbase.dll)."""

    def test_old_program_folder_goes_after_the_service_stops_and_before_the_copy(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        section = nsi[nsi.index('Section "${APP}"'):]
        section = section[:section.index("SectionEnd")]
        stop = section.index("Call RemoveService")
        clear = section.index('!insertmacro RemoveTree "$INSTDIR\\_internal"')
        copy = section.index("File /r ")
        self.assertLess(stop, clear)
        self.assertLess(clear, copy)


class WindowsStartMenuNames(unittest.TestCase):
    """Initech, Nov 18: the Start menu item "Gorilla Warden setup link" is now "Gorilla Warden – First-time setup", in
    the style of "Gorilla Warden – Reset password". An upgrade from 0.6.4 must not leave the old shortcut behind."""

    def test_first_time_setup_replaces_the_old_name(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        new = '"$SMPROGRAMS\\${APP}\\${APP} – First-time setup.lnk"'
        old = '"$SMPROGRAMS\\${APP}\\${APP} setup link.lnk"'
        self.assertIn(f"CreateShortCut {new}", nsi)
        self.assertIn(f"FileOpen $0 {new} a", nsi)       # its "Run as administrator" flag
        self.assertNotIn(f"CreateShortCut {old}", nsi)
        section = nsi[nsi.index('Section "${APP}"'):]
        section = section[:section.index("SectionEnd")]
        self.assertLess(section.index(f"Delete {old}"), section.index(f"CreateShortCut {new}"))      # the upgrade
        un = nsi[nsi.index('Section "un.${APP}" SecUnApp'):]
        un = un[:un.index("SectionEnd")]
        self.assertIn(f"Delete {new}", un)
        self.assertIn(f"Delete {old}", un)


class WindowsInstallerChecksFoldersFirst(unittest.TestCase):
    """The installer removes the old service before it copies the files and installs the new one: a folder that
    service install refuses (C:\\Tools\\Gorilla Warden, a folder holding other files) left an upgrade with no
    service (Nov 1). It asks service check-folders on the folder page and again before RemoveService (/S)."""

    def test_folder_check_comes_before_the_old_service_is_removed(self):
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        self.assertIn("""service check-folders --program-dir "$INSTDIR" --data-dir-out "$PLUGINSDIR\\gwdatadir.txt"'""",
                      nsi)
        self.assertIn("!define MUI_PAGE_CUSTOMFUNCTION_LEAVE DirectoryLeave\n!insertmacro MUI_PAGE_DIRECTORY", nsi)
        leave = nsi[nsi.index("Function DirectoryLeave"):]
        leave = leave[:leave.index("FunctionEnd")]
        self.assertIn("${If} $0 == 3", leave)
        self.assertIn("Abort", leave)
        section = nsi[nsi.index('Section "${APP}"'):]
        first = section[:section.index("Call RemoveService")]
        self.assertIn("Call CheckFolders", first)
        self.assertIn("${If} $0 == 3", first)
        self.assertIn("Abort", first)

    def test_an_upgrade_installs_the_service_with_the_data_folder_the_old_one_used(self):
        # RemoveService removes the old service, so `service install` can't find its --data-dir any more and took
        # the default folder: no settings after the upgrade, every connected agent failing (Nov 1)
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        check = nsi[nsi.index("Function CheckFolders"):]
        check = check[:check.index("FunctionEnd")]
        self.assertLess(check.index('Delete "$PLUGINSDIR\\gwdatadir.txt"'), check.index("service check-folders"))
        section = nsi[nsi.index('Section "${APP}"'):]
        first = section[:section.index("Call RemoveService")]
        self.assertIn('FileReadUTF16LE $2 $3', first)
        self.assertIn("""StrCpy $DataDirArg ' --data-dir "$3"'""", first)
        self.assertIn('StrCpy $DataDirArg ""', first)
        self.assertIn("""service install --no-check$DataDirArg'""", section)


class WindowsBundleTopLevelNames(unittest.TestCase):
    """build_bundle.py put LICENSE, NOTICE and THIRD-PARTY-LICENSES.txt in the bundle folder (de5cd60, Oct 30), but
    service install's "holds other files" list didn't know them, so every installer built since refused its own
    Program Files folder, and the uninstaller left them (and the folder) behind. Installer smoke, Nov 1."""

    def test_every_file_write_licenses_puts_there_is_allowed_and_uninstalled(self):
        from unittest import mock
        sys.path.insert(0, os.path.join(ROOT, "packaging"))
        import build_bundle
        import third_party_licenses
        from gw import service
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)

        def fake_write(folder):
            with open(os.path.join(folder, third_party_licenses.NAME), "w") as f:
                f.write("x")
        with mock.patch.object(third_party_licenses, "write", fake_write):
            build_bundle.write_licenses(d)
        names = sorted(os.listdir(d))
        self.assertEqual(len(names), 4, names)              # + EULA.txt (audit HAL-012)
        for name in ("gorilla-warden.exe", "gorilla-warden-tray.exe"):
            open(os.path.join(d, name), "w").close()
        os.mkdir(os.path.join(d, "_internal"))
        with mock.patch.object(service, "windows_swappable", lambda p: None):
            service._refuse_program_folder(d)                 # raised "holds other files (LICENSE, NOTICE, ...)"
        with open(os.path.join(ROOT, "packaging", "windows", "installer.nsi"), encoding="utf-8") as f:
            nsi = f.read()
        for name in names:
            self.assertIn(f'Delete "$INSTDIR\\{name}"', nsi)

if __name__ == "__main__":
    unittest.main()
