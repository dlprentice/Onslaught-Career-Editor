#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Authored unit and CLI tests for tools/language_dat_decode.py (no retail game files required)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import language_dat_decode as decoder


def _make_lang_dat(
    rows: list[tuple[int, str, str | None]],
    *,
    ver: int = 3,
    wide_flag: bool = False,
) -> bytes:
    text_pool = bytearray()
    audio_pool = bytearray()
    entry_blobs: list[bytes] = []
    for text_id, text, audio in rows:
        text_off_words = len(text_pool) // 2
        text_pool.extend((text + "\0").encode("utf-16-le"))
        if audio is None:
            audio_off = 0xFFFFFFFF
        else:
            audio_off = len(audio_pool)
            audio_pool.extend(audio.encode("ascii") + b"\0")
        entry_blobs.append(struct.pack("<III", text_id, text_off_words, audio_off))

    ver_flags = ver | (0x80000000 if wide_flag else 0)
    header = struct.pack("<III", decoder.MAGIC_V3, ver_flags, len(rows))
    return (
        header
        + b"".join(entry_blobs)
        + struct.pack("<I", len(text_pool))
        + bytes(text_pool)
        + struct.pack("<I", len(audio_pool))
        + bytes(audio_pool)
    )


class LanguageDatDecodeTests(unittest.TestCase):
    def test_parses_v2_and_v3_tables_with_utf16_and_audio_pools(self) -> None:
        raw = _make_lang_dat(
            [
                (10, "Hello\tWorld", "voice_hello"),
                (42, "Second\nLine", None),
            ],
            ver=3,
            wide_flag=True,
        )
        parsed = decoder.parse_lang_dat_bytes(raw)
        self.assertEqual(3, parsed.ver)
        self.assertTrue(parsed.wide_flag)
        self.assertEqual(2, parsed.count)
        first = decoder.entry_record(parsed, raw, parsed.entries[0], id_to_name={10: "TEXT_HELLO"})
        second = decoder.entry_record(parsed, raw, parsed.entries[1], id_to_name={10: "TEXT_HELLO"})
        self.assertEqual("TEXT_HELLO", first["name"])
        self.assertEqual("Hello\tWorld", first["text"])
        self.assertEqual("voice_hello", first["audio"])
        self.assertIsNone(second["name"])
        self.assertEqual("Second\nLine", second["text"])
        self.assertIsNone(second["audio"])

        v2_raw = _make_lang_dat([(1, "V2", None)], ver=2)
        v2 = decoder.parse_lang_dat_bytes(v2_raw)
        self.assertEqual(2, v2.ver)
        self.assertFalse(v2.wide_flag)

    def test_rejects_malformed_tables_and_out_of_range_offsets(self) -> None:
        with self.assertRaisesRegex(ValueError, "too small"):
            decoder.parse_lang_dat_bytes(b"\x00" * 8)
        with self.assertRaisesRegex(ValueError, "unsupported magic"):
            decoder.parse_lang_dat_bytes(struct.pack("<III", 0x12345678, 3, 0))
        with self.assertRaisesRegex(ValueError, "unsupported v9"):
            decoder.parse_lang_dat_bytes(struct.pack("<III", decoder.MAGIC_V3, 9, 0))
        with self.assertRaisesRegex(ValueError, "truncated"):
            decoder.parse_lang_dat_bytes(struct.pack("<III", decoder.MAGIC_V3, 3, 5))

        valid = _make_lang_dat([(1, "Hi", "clip")])
        with self.assertRaisesRegex(ValueError, "audio pool exceeds EOF"):
            decoder.parse_lang_dat_bytes(valid[:-1])

        lang = decoder.parse_lang_dat_bytes(valid)
        bad_text = decoder.LangDatEntry(text_id=1, text_off_words=9999, audio_off_bytes=0xFFFFFFFF)
        with self.assertRaisesRegex(ValueError, "outside text pool"):
            decoder.entry_record(lang, valid, bad_text)
        bad_audio = decoder.LangDatEntry(text_id=1, text_off_words=0, audio_off_bytes=9999)
        with self.assertRaisesRegex(ValueError, "outside audio pool"):
            decoder.entry_record(lang, valid, bad_audio)

    def test_parses_text_stf_and_keeps_first_duplicate_name(self) -> None:
        stf = b"// comment\n#define TEXT_FIRST 42\n#define TEXT_DUP 42\n#define TEXT_OTHER 7\n"
        self.assertEqual({42: "TEXT_FIRST", 7: "TEXT_OTHER"}, decoder.parse_text_stf_bytes(stf))

    def test_cli_json_tsv_filters_and_default_vs_explicit_stf(self) -> None:
        raw = _make_lang_dat(
            [
                (10, "Alpha\tOne", "a_clip"),
                (20, "Beta\nTwo", None),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dat_path = root / "english.dat"
            dat_path.write_bytes(raw)
            stf_path = root / "text.stf"
            stf_path.write_text("#define TEXT_ALPHA 10\n#define TEXT_BETA 20\n", encoding="utf-8")

            # Explicit --stf + --dump-json + --name filter.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = decoder.main([str(dat_path), "--stf", str(stf_path), "--name", "TEXT_ALPHA", "--dump-json"])
            self.assertEqual(0, rc)
            payload = json.loads(out.getvalue())
            self.assertEqual(1, len(payload["rows"]))
            self.assertEqual("TEXT_ALPHA", payload["rows"][0]["name"])
            self.assertEqual("a_clip", payload["rows"][0]["audio"])

            # --dump-tsv escapes tabs and newlines.
            tsv_out = io.StringIO()
            with contextlib.redirect_stdout(tsv_out):
                rc = decoder.main([str(dat_path), "--no-stf", "--dump-tsv"])
            self.assertEqual(0, rc)
            lines = tsv_out.getvalue().splitlines()
            self.assertEqual(3, len(lines))
            self.assertIn("Alpha\\tOne", lines[1])
            self.assertIn("Beta\\nTwo", lines[2])

            # Omitted --stf skips cleanly when default path does not exist in CWD.
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                no_default_out = io.StringIO()
                with contextlib.redirect_stdout(no_default_out):
                    rc = decoder.main([str(dat_path), "--dump-json"])
                self.assertEqual(0, rc)
                self.assertIsNone(json.loads(no_default_out.getvalue())["rows"][0]["name"])

                # When default data/MissionScripts/text/text.stf exists as a regular file, it loads and prints its path.
                default_stf = root / "data" / "MissionScripts" / "text" / "text.stf"
                default_stf.parent.mkdir(parents=True)
                default_stf.write_text("#define TEXT_ALPHA 10\n", encoding="utf-8")
                human_out = io.StringIO()
                with contextlib.redirect_stdout(human_out):
                    rc = decoder.main([str(dat_path)])
                self.assertEqual(0, rc)
                self.assertIn("text.stf: data/MissionScripts/text/text.stf (names=1)", human_out.getvalue())
                self.assertIn("TEXT_ALPHA", human_out.getvalue())
            finally:
                os.chdir(old_cwd)

    def test_refuses_leaf_symlink_ancestor_symlink_traversal_fifo_and_size_limit(self) -> None:
        raw = _make_lang_dat([(1, "Secret", None)])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real"
            real_dir.mkdir()
            dat_file = real_dir / "english.dat"
            dat_file.write_bytes(raw)
            stf_file = real_dir / "text.stf"
            stf_file.write_text("#define TEXT_ONE 1\n", encoding="utf-8")

            sym_dir = root / "sym_dir"
            sym_dir.symlink_to(real_dir, target_is_directory=True)
            leaf_dat_link = root / "leaf.dat"
            leaf_dat_link.symlink_to(dat_file)
            leaf_stf_link = root / "link.stf"
            leaf_stf_link.symlink_to(stf_file)

            # Leaf symlink, ancestor symlink, and '..' traversal on the .dat input must all fail closed
            # for both CLI main() and direct library callers parse_lang_dat() / parse_text_stf().
            for bad_dat in (
                leaf_dat_link,
                sym_dir / "english.dat",
                sym_dir / ".." / "real" / "english.dat",
            ):
                with self.subTest(bad_dat=bad_dat):
                    with self.assertRaises(SystemExit):
                        decoder.main([str(bad_dat), "--no-stf"])
                    with self.assertRaises(ValueError):
                        decoder.parse_lang_dat(bad_dat)

            # Explicit --stf must fail closed on leaf symlink, ancestor symlink, traversal, or missing file
            # instead of silently dropping token names; parse_text_stf() must also refuse symlinks/traversal.
            for bad_stf in (
                leaf_stf_link,
                sym_dir / "text.stf",
                sym_dir / ".." / "real" / "text.stf",
                root / "missing.stf",
            ):
                with self.subTest(bad_stf=bad_stf):
                    with self.assertRaises(SystemExit):
                        decoder.main([str(dat_file), "--stf", str(bad_stf), "--dump-json"])
                    with self.assertRaises(ValueError):
                        decoder.parse_text_stf(bad_stf)

            # Bounded read refuses files over MAX_INPUT_BYTES.
            with mock.patch.object(decoder, "MAX_INPUT_BYTES", len(raw) - 1):
                with self.assertRaises(SystemExit):
                    decoder.main([str(dat_file), "--no-stf"])
                with self.assertRaises(ValueError):
                    decoder.parse_lang_dat(dat_file)

            # FIFO fails without blocking.
            if hasattr(os, "mkfifo"):
                fifo = root / "pipe.dat"
                os.mkfifo(fifo)
                with self.assertRaises(SystemExit):
                    decoder.main([str(fifo), "--no-stf"])
                with self.assertRaises(ValueError):
                    decoder.parse_lang_dat(fifo)
                with self.assertRaises(ValueError):
                    decoder.parse_text_stf(fifo)


if __name__ == "__main__":
    unittest.main()
