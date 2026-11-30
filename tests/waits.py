# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Waiting for a condition instead of sleeping a fixed time (Windows test sweep, Oct 14).

A fixed sleep before an assertion is a guess at how fast the machine is: a loaded Windows runner blocks the event
loop for 0.2-0.6 s at times (asyncio debug-mode warnings in the gate logs), and the guess is then wrong. These
wait for the thing the test needs to have happened, up to a generous deadline, and return as soon as it has, so
a fast machine isn't slowed down. They never change what a test checks: the assertion after them stays as it was.
"""
import asyncio
import time

DEADLINE_S = 10.0     # long enough for any runner; a test that reaches it fails on its own assertion after


def until(cond, timeout: float = DEADLINE_S, step: float = 0.01) -> bool:
    """Polls cond() until it is true or `timeout` passes. Whether it became true; the caller asserts."""
    end = time.monotonic() + timeout
    while True:
        if cond():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


async def async_until(cond, timeout: float = DEADLINE_S, step: float = 0.01) -> bool:
    """until() for a test on an event loop: yields to the loop between checks."""
    end = time.monotonic() + timeout
    while True:
        if cond():
            return True
        if time.monotonic() >= end:
            return False
        await asyncio.sleep(step)
