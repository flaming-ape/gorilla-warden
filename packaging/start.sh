#!/bin/sh
# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
# Start Gorilla Warden (proxy + dashboard). Extra options are passed on, e.g. ./start.sh --no-browser
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then echo "Run ./install.sh first."; exit 1; fi
exec .venv/bin/python -m gw.app "$@"
