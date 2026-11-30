# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""SSE framing the spec allows, from the framing fuzz (Oct 16): a byte order mark in front of the stream, and a
mislabelled stream opening with `id:`/`retry:`. Line endings (CRLF, CR, split between chunks) are covered in
test_gaps_proxy and test_stream_usage."""
import json
import unittest

from gw.formats import SSEParser, looks_like_sse

START = {"type": "message_start", "message": {"usage": {"input_tokens": 30}}}
RAW = b"\xef\xbb\xbfdata: " + json.dumps(START).encode() + b"\n\ndata: {\"type\": \"message_stop\"}\n\n"


class BomTest(unittest.TestCase):
    def test_bom_before_first_data_line(self):
        """The spec drops one leading BOM. Before, "\\ufeffdata: {...}" wasn't a data line, so a stream without
        `event:` lines lost its first event (an Anthropic stream's input tokens)."""
        for size in (len(RAW), 1, 2, 5):   # whole, and the BOM split across reads
            p, events = SSEParser(), []
            for i in range(0, len(RAW), size):
                events += p.feed(RAW[i:i + size])
            self.assertEqual([json.loads(d)["type"] for _, d in events], ["message_start", "message_stop"], size)
            self.assertEqual(b"".join(raw for raw, _ in events), RAW)   # the bytes pass on as they came

    def test_only_the_first_bom(self):
        p = SSEParser()
        (_, first), (_, second) = p.feed(b"\xef\xbb\xbfdata: 1\n\n\xef\xbb\xbfdata: 2\n\n")
        self.assertEqual((first, second), ("1", ""))


class LooksLikeSseTest(unittest.TestCase):
    def test_field_lines(self):
        for head in (b"event: x\n", b"data: {}\n", b": ping\n", b"id: 1\n", b"retry: 3000\r\n", b"\n\ndata:",
                     b"\xef\xbb\xbfdata: {}", b"\xef\xbb\xbfid: 7\n"):
            self.assertTrue(looks_like_sse(head), head)

    def test_other_answers(self):
        for head in (b'{"model": "x"}\n', b"[1]", b"", b"identity", b"hello", b"\xef\xbb\xbf{}"):
            self.assertFalse(looks_like_sse(head), head)


if __name__ == "__main__":
    unittest.main()
