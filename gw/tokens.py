# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Approximate token counting.

There is no real tokenizer here (no extra dependencies). `count` is the
fake provider's authoritative tokenizer: words of up to 4 characters are one
token, longer words are ceil(len/4) tokens, each punctuation mark is one
token. This lands within roughly 10-20% of real BPE tokenizers on English
text and code, which is enough to make relative savings meaningful.

`estimate` is a cheap length-based estimate the proxy uses on the hot path.
"""
import re

_TOK = re.compile(r"\w+|[^\w\s]")


def count(text: str) -> int:
    n = 0
    for m in _TOK.finditer(text):
        n += max(1, (m.end() - m.start() + 3) // 4)
    return n


def estimate(text: str) -> int:
    return (len(text) + 3) // 4
