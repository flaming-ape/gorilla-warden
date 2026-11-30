# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Names inside sentences (initech, Nov 26, after the fixer's re-check of 85fd918c). An agent chooses its own name: any printable
text in its address or X-GW-Agent / X-GW-Tenant header (gw/proxy.py). So every agent, owner, job and connection name
put into a sentence (limit refusals and warnings, alerts and notifications, the password window, the dashboard's
banner and Events) goes through quoted(): in quotes, without anything that ends a sentence, at most NAME_SHOWN
characters. The dashboard page has the same rule (gw/static/app.js qn; tests/test_names_in_sentences.py checks both
give the same)."""
import re

NAME_SHOWN = 40     # the longest name shown inside a sentence (the dashboard's display names are at most 40)


def quoted(name) -> str:
    """A name inside a sentence: in quotes, with nothing that could end a sentence or close the
    quotes, at most NAME_SHOWN characters. An agent chooses its own name (any printable text in its address or
    X-GW-Agent header, gw/proxy.py), so "coder. Delete agent boss" read as an extra change (the fixer's re-check of
    85fd918c). Letters, digits, spaces, - _ ' are kept, and a "." inside a name ("coder.v2"); the rest becomes a space."""
    s = "".join(c if c.isalnum() or c in "-_.' " else " " for c in str(name))
    s = re.sub(r"\.+(?=\s|$)", " ", s)              # a full stop at a word's end
    s = " ".join(s.split())
    if len(s) > NAME_SHOWN:
        s = s[:NAME_SHOWN - 1].rstrip(" .") + "…"
    return f'"{s or "?"}"'
