# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Tests whose rows must all fall on today's date (Nov 6).

The dashboard counts "today" from local midnight (tiles, agents monitored, field resets). A test that logs rows a
few minutes in the past and then reads those figures fails when it runs just after midnight: the older rows are
yesterday's. CI runners keep UTC, and the 18:00 CT gate window is 00:00 UTC, so this is a real gate risk. Found by
running the full unit suite with the local clock set to 00:01 (TZ offset); every other "today" test already
computes midnight itself.
"""
import time

RUN_MARGIN_S = 60        # the test's own run time, either side of midnight


def since_midnight(now: float | None = None) -> float:
    now = time.time() if now is None else now
    lt = time.localtime(now)
    return now - time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def skip_near_midnight(test, back_s: float, ahead_s: float = 0.0):
    """Skip `test` when its rows (from back_s seconds ago to ahead_s from now) or its run could cross local midnight.
    It only skips in those few minutes a day; every other run checks exactly what it did before."""
    s = since_midnight()
    if s < back_s + RUN_MARGIN_S or s > 86400 - ahead_s - RUN_MARGIN_S:
        test.skipTest(f"local midnight within the test's rows or run ({s:.0f} s past midnight): today's figures "
                      "count from midnight by design")
