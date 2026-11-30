# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
# Every temporary file and folder of a test run goes in one folder, removed when the run ends. Tests call
# tempfile.mkdtemp() freely; left in /tmp, a few hundred a run filled the build machine's /tmp quota (2026-10-06).
import atexit
import os
import shutil
import sys
import tempfile

_RUN = tempfile.mkdtemp(prefix="gw-tests-")
atexit.register(shutil.rmtree, _RUN, ignore_errors=True)
_TMP = _RUN
if os.name == "posix":
    # macOS's temp folder /var/folders/... is a link to /private/var/folders/..., so a path the code made real
    # (realpath, a child's getcwd) differs from the one the test built. Linux and macOS alike reach the test
    # folders through a link, so a test that compares the two fails here too, not first on the macOS runner.
    os.mkdir(os.path.join(_RUN, "private"))
    _TMP = os.path.join(_RUN, "via-link")
    os.symlink("private", _TMP)
tempfile.tempdir = _TMP
os.environ["TMPDIR"] = _TMP   # processes the tests start use it too
# a harness module a test imports sets GW_TEST_KEY_DIR if unset (builder shifts set it too): the tests check where
# a real install keeps its key, so it stays empty here, which gw/vault.py's key_dir() reads as not set
os.environ["GW_TEST_KEY_DIR"] = ""
# Linux: never the session's real Secret Service (a desktop's keyring; machine-wide state). keyring is installed on
# Linux too since key_store = "os" works there; tests of the store use a stand-in module (test_vault_location)
if sys.platform.startswith("linux"):
    os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
# the daily check is built in (gw/updatecheck.py RELEASE_KEYS, Nov 16): no test Warden downloads it from GitHub
os.environ["GW_NO_UPDATE_CHECK"] = "1"
