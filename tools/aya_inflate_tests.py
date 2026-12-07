#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for tools/aya_inflate.py."""
from __future__ import annotations

import struct
import unittest
import zlib

import aya_inflate


def pack_aya(*payloads: bytes) -> bytes:
    parts = []
    for payload in payloads:
        comp = zlib.compress(payload)
        parts.append(struct.pack("<I", len(comp)) + comp)
    return b"".join(parts)


class AyaInflateTests(unittest.TestCase):
    def test_multi_member_round_trip(self) -> None:
        raw = pack_aya(b"hello ", b"aquila")
        out, count = aya_inflate.inflate_aya_with_count(raw)
        self.assertEqual((b"hello aquila", 2), (out, count))
        self.assertEqual(b"hello aquila", aya_inflate.inflate_aya_bytes(raw))

    def test_empty_archive_rejected_unless_allowed(self) -> None:
        with self.assertRaises(aya_inflate.AyaInflateError) as caught:
            aya_inflate.inflate_aya_bytes(b"")
        self.assertEqual("empty_archive", caught.exception.code)
        self.assertEqual(b"", aya_inflate.inflate_aya_bytes(b"", allow_empty=True))

    def test_framing_and_limit_errors_fail_closed(self) -> None:
        for label, payload, code in (
            ("short header", b"\x01\x02", "truncated_member_header"),
            ("zero length", struct.pack("<I", 0), "invalid_member_length"),
            ("overrun", struct.pack("<I", 100) + b"\x78\x9c", "member_overrun"),
            ("bad zlib", struct.pack("<I", 4) + b"\xff\xff\xff\xff", "zlib_member"),
            ("trailing zlib", struct.pack("<I", len(zlib.compress(b"x")) + 1) + zlib.compress(b"x") + b"\x00", "trailing_zlib_data"),
        ):
            with self.subTest(label), self.assertRaises(aya_inflate.AyaInflateError) as caught:
                aya_inflate.inflate_aya_bytes(payload)
            self.assertEqual(code, caught.exception.code)

        bombed = pack_aya(b"A" * 1024)
        with self.assertRaises(aya_inflate.AyaInflateError) as caught:
            aya_inflate.inflate_aya_bytes(bombed, max_inflated_bytes=128)
        self.assertEqual("inflate_limit", caught.exception.code)

        with self.assertRaises(aya_inflate.AyaInflateError) as caught:
            aya_inflate.inflate_aya_bytes(pack_aya(b"a", b"b"), max_members=1)
        self.assertEqual("member_count_limit", caught.exception.code)

    def test_inflate_member_list_enforces_per_member_and_total_caps(self) -> None:
        members = [zlib.compress(b"aaaa"), zlib.compress(b"bbbb")]
        self.assertEqual([b"aaaa", b"bbbb"], aya_inflate.inflate_member_list(members, max_inflated_bytes=8, max_member_inflated_bytes=4))
        with self.assertRaises(aya_inflate.AyaInflateError) as caught:
            aya_inflate.inflate_member_list(members, max_inflated_bytes=7)
        self.assertEqual("inflate_limit", caught.exception.code)


if __name__ == "__main__":
    unittest.main()
