# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Entry point of gorilla-warden-tray.exe (packaging/build_bundle.py, Windows only): the tray icon as a windowed
program, so no console window opens at sign-in. Same as `gorilla-warden tray [data dir]`."""
import sys

from gw.tray import main

if __name__ == "__main__":
    main(sys.argv[1:])
