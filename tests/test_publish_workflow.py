# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""publish.yml after the initech's signing decision (Nov 2, option A; freeze checklist A9, Nov 16): no signing secret on
GitHub; draft writes manifest.payload, the initech signs it by hand, attach checks his signatures as installs do."""
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, ".github", "workflows", "publish.yml")


def run_blocks(text: str) -> dict:
    """{step name: its `run: |` script, dedented}: enough YAML for this file's own shape."""
    out, lines = {}, text.split("\n")
    name = None
    for i, line in enumerate(lines):
        m = re.match(r"\s*- name: (.*)", line)
        if m:
            name = m.group(1)
        if re.match(r"\s+run: \|$", line):
            ind = len(line) - len(line.lstrip()) + 2
            body = []
            for nxt in lines[i + 1:]:
                if nxt.strip() and len(nxt) - len(nxt.lstrip()) < ind:
                    break
                body.append(nxt[ind:])
            out[name] = "\n".join(body)
    return out


class PublishWorkflowTest(unittest.TestCase):
    def setUp(self):
        with open(PATH, encoding="utf-8") as f:
            self.text = f.read()
        self.code = "\n".join(l for l in self.text.split("\n") if not l.lstrip().startswith("#"))
        self.runs = run_blocks(self.text)

    def test_no_signing_secret(self):
        self.assertNotIn("secrets.", self.code)
        self.assertNotIn("GW_RELEASE_KEY", self.code)
        self.assertNotIn("--key-file", self.code)
        self.assertNotIn("make_manifest.py build", self.code)
        self.assertNotIn("make_manifest.py resign", self.code)

    def test_actions(self):
        self.assertIn("options: [draft, mac, attach, resign]", self.text)
        self.assertIn("environment: release", self.text)              # every run still waits for the initech's approval
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotIn("schedule:", self.code)
        draft = self.runs["Draft release (files of the release run + the unsigned manifest.payload)"]
        self.assertIn("make_manifest.py payload --version", draft)
        self.assertIn("--out upload/manifest.payload", draft)
        self.assertIn("--draft", draft)
        self.assertLess(draft.index("SHA256SUMS.new"), draft.index("make_manifest.py payload"))

    # Not on Windows, like this file's other bash tests: the draft step runs on ubuntu-24.04 only, and Windows'
    # `bash` may be another program than the one on PATH (gate 20261207-1955: exit 1, nothing on stderr)
    @unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum") and os.name != "nt",
                         "needs bash and sha256sum (Linux, macOS)")
    def test_draft_sums_cover_every_file(self):
        """Dec 1: the run's SHA256SUMS (the Linux job's install-test layout) listed only the Linux files; the draft
        must list every file it carries, one sha256sum line each, and refuse a list without the Mac installer."""
        import hashlib
        import tempfile
        draft = self.runs["Draft release (files of the release run + the unsigned manifest.payload)"]
        script = draft[draft.index("mkdir upload"):draft.index("python packaging/make_manifest.py payload")]
        files = {"bundle-ubuntu-22.04/release/gorilla-warden-0.7.0-linux-x86_64.tar.gz": b"lin",
                 "bundle-ubuntu-22.04/release/install-linux.sh": b"sh",
                 "bundle-ubuntu-22.04/release/SHA256SUMS": b"stale  gorilla-warden-0.7.0-linux-x86_64.tar.gz\n",
                 "bundle-ubuntu-22.04/release/SHA256SUMS.sig": b"test-1 x",
                 "bundle-ubuntu-22.04/gorilla-warden_0.7.0_amd64.deb": b"deb",
                 "bundle-windows-latest/gorilla-warden-0.7.0-windows-x86_64-installer.exe": b"exe",
                 "bundle-windows-latest/gorilla-warden-0.7.0-windows-x86_64.zip": b"wzip",
                 "bundle-macos/gorilla-warden-0.7.0-macos-arm64.pkg": b"pkg"}
        for drop_mac in (False, True):
            with tempfile.TemporaryDirectory() as d:
                for rel, data in files.items():
                    if drop_mac and rel.endswith(".pkg"):
                        continue
                    os.makedirs(os.path.dirname(os.path.join(d, "art", rel)), exist_ok=True)
                    with open(os.path.join(d, "art", rel), "wb") as f:
                        f.write(data)
                r = subprocess.run(["bash", "-euc", script], cwd=d, capture_output=True, text=True)
                if drop_mac:
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("no line for *-macos-arm64.pkg", r.stdout + r.stderr)
                    continue
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                with open(os.path.join(d, "upload", "SHA256SUMS")) as f:
                    lines = f.read().splitlines()
                want = sorted(f"{hashlib.sha256(data).hexdigest()}  {os.path.basename(rel)}"
                              for rel, data in files.items() if "SHA256SUMS" not in rel)
                self.assertEqual(sorted(lines), want)
                self.assertNotIn("SHA256SUMS.sig", os.listdir(os.path.join(d, "upload")))
        attach = self.runs["Attach the signed manifest.json (signatures checked as installs check them)"]
        self.assertIn("make_manifest.py checksig got/SHA256SUMS got/SHA256SUMS.sig", attach)
        self.assertIn("make_manifest.py attach --payload got/manifest.payload --sig got/manifest.payload.sig", attach)
        self.assertIn('--expect-version "${TAG#v}"', attach)
        self.assertLess(attach.index("checksig"), attach.index("gh release upload"))
        self.assertLess(attach.index("make_manifest.py attach"), attach.index("gh release upload"))
        resign = self.runs["New manifest.payload for the latest release (re-dated; the initech signs it, then attach)"]
        self.assertIn("make_manifest.py payload --from", resign)
        self.assertIn("delete-asset \"$TAG\" manifest.payload.sig", resign)
        self.assertNotIn("manifest.json\" --clobber", resign)          # the live file stays until attach

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_attach_succeeds_on_a_published_release_too(self):
        """Dec 2 halt drill (dev run 46969187083): attach on a published release uploaded manifest.json, then failed
        on its summary's last line (`[ "$DRAFT" = true ] && echo`, exit 1 when false). The step runs here as GitHub
        runs it (bash -e), with stand-ins for gh and python that only record what they were asked."""
        import tempfile
        attach = self.runs["Attach the signed manifest.json (signatures checked as installs check them)"]
        for draft in ("true", "false"):
            with tempfile.TemporaryDirectory() as d:
                bin_ = os.path.join(d, "bin")
                os.mkdir(bin_)
                for tool, body in (("gh", 'echo "gh $*" >> "$LOG"\n'
                                          'if [ "$1 $2" = "release download" ]; then\n'
                                          '  dir=.; prev=""; for a in "$@"; do [ "$prev" = -D ] && dir=$a; prev=$a; done\n'
                                          '  mkdir -p "$dir"; for f in manifest.payload manifest.payload.sig SHA256SUMS'
                                          ' SHA256SUMS.sig; do : > "$dir/$f"; done\nfi\n'
                                          'if [ "$1 $2" = "release view" ]; then echo v0.0.1; fi\n'),
                                   ("python", 'echo "python $*" >> "$LOG"\ncat > /dev/null\necho "checked"\n')):
                    with open(os.path.join(bin_, tool), "w") as f:
                        f.write("#!/bin/sh\n" + body)
                    os.chmod(os.path.join(bin_, tool), 0o755)
                env = {"PATH": bin_ + os.pathsep + os.environ["PATH"], "LOG": os.path.join(d, "log"),
                       "TAG": "v0.0.1", "DRAFT": draft, "GITHUB_STEP_SUMMARY": os.path.join(d, "summary")}
                r = subprocess.run(["bash", "-e", "-c", attach], cwd=d, env=env, capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL)
                self.assertEqual(r.returncode, 0, (draft, r.stdout, r.stderr))
                with open(env["LOG"]) as f:
                    self.assertIn("gh release upload v0.0.1 got/manifest.json --clobber", f.read())
                with open(env["GITHUB_STEP_SUMMARY"]) as f:
                    summary = f.read()
                self.assertIn(f"manifest.json attached to v0.0.1 (draft: {draft})", summary)
                self.assertEqual("press Publish on the draft" in summary, draft == "true")

    def test_mac_takes_kens_signed_installer(self):
        """publish -> mac (the initech's OK, Nov 25; built Nov 29): its own macOS job, same approval, checks before it
        changes anything, and the install smoke is the release run's own."""
        jobs = self.text[self.text.index("\njobs:\n"):]
        mac = jobs[jobs.index("\n  mac:\n"):]
        pub = jobs[:jobs.index("\n  mac:\n")]
        self.assertIn("    if: inputs.action != 'mac'\n", pub)
        self.assertIn("    if: inputs.action == 'mac'\n    runs-on: macos-latest\n", mac)
        self.assertIn("    environment: release\n", mac)                 # waits for the initech like every publish action
        self.assertNotIn("secrets.", mac)
        find = self.runs["Find the draft and the release run it was made from"]
        self.assertIn('[ "$DRAFT" = true ]', find)                  # a draft only, never a published release
        self.assertIn('[ "$WF" = .github/workflows/release.yml ]', find)
        self.assertIn('[ "$CONCL" = success ]', find)
        self.assertIn('[ "$SHA" = "$TARGET" ]', find)               # the run the draft was made from
        check = self.runs["Check the signed installer against the release run's, and remake SHA256SUMS and manifest.payload"]
        self.assertIn('gh run download "$RUN_ID" -n bundle-macos', check)
        self.assertLess(check.index("mac_release_check.sh"), check.index("make_manifest.py mac-swap"))
        # Dec 1: the check comes from the workflow's own commit (a fix to it needs no new release run)
        self.assertIn('bash tip/packaging/mac_release_check.sh "$U" "signed/$P"', check)
        mac_job = self.text[self.text.index("\n  mac:\n"):]
        tip = mac_job[mac_job.index("path: tip") - 200:mac_job.index("path: tip") + 160]
        self.assertIn("ref: ${{ github.sha }}", tip)
        self.assertIn("sparse-checkout: packaging/mac_release_check.sh", tip)
        self.assertIn("persist-credentials: false", tip)
        self.assertNotIn("gh release upload", check)
        up = self.runs["New SHA256SUMS and manifest.payload on the draft (their old .sig files removed)"]
        self.assertLess(up.index("delete-asset"), up.index("gh release upload"))
        for f in ("SHA256SUMS.sig", "manifest.payload.sig", "manifest.json"):
            self.assertIn(f, up.split("\n")[1])
        self.assertLess(self.text.index("- name: Install the signed installer"), self.text.index("- name: New SHA256SUMS"))
        # the install smoke = release.yml's .pkg step, the signed file instead of the freshly built one
        with open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8") as f:
            rel = run_blocks(f.read())[".pkg (build, install the system service, smoke it, uninstall, purge)"]
        rel = "\n".join(l for l in rel.split("\n") if "make_macos_pkg.py" not in l)
        smoke = self.runs["Install the signed installer as the system service, smoke it, uninstall, purge (as the release run does)"]
        self.assertEqual(smoke, rel.replace("dist/gorilla-warden-*-macos-*.pkg", '"signed/$P"'))
        self.assertIn("mac_release_check.sh", os.listdir(os.path.join(ROOT, "packaging")))

    def test_commands_exist(self):
        import contextlib
        import io
        from tests.repo_packaging import load
        mm = load("make_manifest")
        for cmd in set(re.findall(r"make_manifest\.py ([\w-]+)", self.code)):
            with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
                mm.main([cmd, "--help"])
            self.assertEqual(cm.exception.code, 0, cmd)

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "bash -n (Linux, macOS)")
    def test_scripts_parse(self):
        self.assertEqual(len(self.runs), 8)    # inputs check, draft, attach, resign; mac: find, check, install, upload
        for name, body in self.runs.items():
            r = subprocess.run(["bash", "-n"], input=body, text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, f"{name}: {r.stderr}")
            for py in re.findall(r"<<'EOF'(?: > \S+)?\n(.*?)\nEOF", body, re.S):
                compile(py, name, "exec")


class MacReleaseCheckPipeTest(unittest.TestCase):
    """mac_release_check.sh runs under pipefail: a pipe into a reader that stops early (grep -q, head) can kill the
    writer with SIGPIPE (exit 141) and turn a true check false. The initech's MacBook, Dec 1: gw-mac-sign.sh's
    `codesign -dvv | grep -q` failed 100 of 100 on macOS 27. Outputs are read in full from a file instead."""

    def test_no_early_exit_reader_in_a_pipe(self):
        with open(os.path.join(ROOT, "packaging", "mac_release_check.sh"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("set -euo pipefail", text)
        code = [l for l in text.split("\n") if not l.lstrip().startswith("#")]
        bad = [l for l in code if re.search(r"\|\s*(grep\s+-[A-Za-z]*q|head\b)", l)]
        self.assertEqual(bad, [])
        self.assertIn('spctl --status > "$WORK/spctl-status.txt" 2>&1 || true', text)
        self.assertIn('if grep -q "assessments enabled" "$WORK/spctl-status.txt"; then', text)


if __name__ == "__main__":
    unittest.main()
