#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Authored unit and CLI tests for tools/options_entries_decode.py (no retail game files required)."""

from __future__ import annotations

import contextlib
import io
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import options_entries_decode as decoder


def _make_options_blob(
    entries: list[tuple[int, int, tuple[int, int, int], tuple[int, int, int]]],
    *,
    scheme_index: int = 0,
    language_index: int = 1,
) -> bytes:
    prefix = bytearray(decoder.OPTIONS_START)
    body = bytearray()
    for active, entry_id, slot0, slot1 in entries:
        body.extend(
            struct.pack(
                "<IiIIIIII",
                active,
                entry_id,
                slot0[0],
                slot0[1],
                slot0[2],
                slot1[0],
                slot1[1],
                slot1[2],
            )
        )
    tail = bytearray(decoder.TAIL_SIZE)
    struct.pack_into("<ffHH", tail, 0x00, 1.0, 2.5, scheme_index, language_index)
    tail[0x54] = 0
    tail[0x55] = 1
    return bytes(prefix + body + tail)


class OptionsEntriesDecodeTests(unittest.TestCase):
    def test_parses_entries_bindings_and_tail_snapshot(self) -> None:
        blob = _make_options_blob(
            [
                (1, 0x1F, (0, 0, (ord("W") << 16) | 0x11), (0, 0, 0x00C8)),
                (1, 0x1A, (0, 11, 1), (0, 16, 3)),
                (1, 0x12, (0, 15, 0), (0, 0, 0x0047)),
                (0, 0x20, (0, 0, 0), (0, 0, 0)),
            ],
            scheme_index=1,
            language_index=2,
        )
        entries, count, scheme, lang = decoder.parse_options_entries(blob)
        self.assertEqual(4, count)
        self.assertEqual(1, scheme)
        self.assertEqual(2, lang)
        self.assertEqual(0x1F, entries[0].entry_id)
        self.assertEqual(ord("W"), entries[0].slot0.vk)
        self.assertEqual(0x11, entries[0].slot0.scan)
        self.assertEqual("W", decoder._fmt_binding(entries[0].slot0.device_code, entries[0].slot0.packed_key))
        self.assertEqual("Up", decoder._fmt_binding(entries[0].slot1.device_code, entries[0].slot1.packed_key))
        self.assertEqual("MouseY+", decoder._fmt_binding(entries[1].slot0.device_code, entries[1].slot0.packed_key))
        self.assertEqual("MouseWheelUp", decoder._fmt_binding(entries[1].slot1.device_code, entries[1].slot1.packed_key))
        self.assertEqual("MouseLeft", decoder._fmt_binding(entries[2].slot0.device_code, entries[2].slot0.packed_key))
        self.assertEqual("Num 7", decoder._fmt_binding(entries[2].slot1.device_code, entries[2].slot1.packed_key))
        self.assertEqual("-", decoder._fmt_binding(entries[3].slot0.device_code, entries[3].slot0.packed_key))

        tail = decoder.parse_options_tail(blob, decoder.OPTIONS_START + decoder.ENTRY_SIZE * count)
        self.assertAlmostEqual(2.5, tail["g_MouseSensitivity"][0])
        self.assertEqual(1, tail["g_ControlSchemeIndex"])
        self.assertEqual(2, tail["g_LanguageIndex"])
        self.assertEqual(1, tail["g_LandscapeDetailLevel1"])

    def test_rejects_short_or_misaligned_files(self) -> None:
        with self.assertRaisesRegex(ValueError, "too small"):
            decoder.parse_options_entries(bytes(decoder.BASE_SIZE - 1))
        with self.assertRaisesRegex(ValueError, "Size mismatch"):
            decoder.parse_options_entries(bytes(decoder.BASE_SIZE + 7))
        with self.assertRaisesRegex(ValueError, "Tail out of range"):
            decoder.parse_options_tail(bytes(decoder.BASE_SIZE), decoder.BASE_SIZE)

    def test_cli_flags_and_summary_output(self) -> None:
        blob = _make_options_blob(
            [
                (1, 0x1F, (0, 0, (ord("W") << 16) | 0x11), (0, 0, 0)),
                (0, 0x20, (0, 0, (ord("S") << 16) | 0x1F), (0, 0, 0)),
            ],
            scheme_index=0,
            language_index=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "defaultoptions.bea"
            path.write_bytes(blob)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = decoder.main([str(path), "--only-active"])
            self.assertEqual(0, rc)
            text = out.getvalue()
            self.assertIn("tail_snapshot:", text)
            self.assertIn("entry_id=0x1F active=1", text)
            self.assertNotIn("entry_id=0x20 active=0", text)
            self.assertIn("bindings_summary:", text)

            tail_only = io.StringIO()
            with contextlib.redirect_stdout(tail_only):
                rc = decoder.main([str(path), "--tail-only"])
            self.assertEqual(0, rc)
            self.assertIn("tail_snapshot:", tail_only.getvalue())
            self.assertNotIn("entry_id=", tail_only.getvalue())

            no_tail = io.StringIO()
            with contextlib.redirect_stdout(no_tail):
                rc = decoder.main([str(path), "--no-tail", "--no-summary"])
            self.assertEqual(0, rc)
            self.assertNotIn("tail_snapshot:", no_tail.getvalue())
            self.assertNotIn("bindings_summary:", no_tail.getvalue())

    def test_refuses_leaf_symlink_ancestor_symlink_traversal_fifo_and_size_limit(self) -> None:
        blob = _make_options_blob([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real"
            real_dir.mkdir()
            opt_file = real_dir / "defaultoptions.bea"
            opt_file.write_bytes(blob)

            sym_dir = root / "sym_dir"
            sym_dir.symlink_to(real_dir, target_is_directory=True)
            leaf_link = root / "link.bea"
            leaf_link.symlink_to(opt_file)

            for bad_path in (
                leaf_link,
                sym_dir / "defaultoptions.bea",
                sym_dir / ".." / "real" / "defaultoptions.bea",
            ):
                with self.subTest(bad_path=bad_path), self.assertRaises(SystemExit):
                    decoder.main([str(bad_path)])

            with mock.patch.object(decoder, "MAX_INPUT_BYTES", len(blob) - 1):
                with self.assertRaises(SystemExit):
                    decoder.main([str(opt_file)])

            if hasattr(os, "mkfifo"):
                fifo = root / "pipe.bea"
                os.mkfifo(fifo)
                with self.assertRaises(SystemExit):
                    decoder.main([str(fifo)])


if __name__ == "__main__":
    unittest.main()
