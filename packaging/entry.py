# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Entry point of the standalone app built by PyInstaller (packaging/build_bundle.py): same as python -m gw.app."""
import multiprocessing

from gw.app import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
