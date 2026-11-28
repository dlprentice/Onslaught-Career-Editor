#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic tests for tools/aya_cross_platform_compare.py (zero retail files required)."""

from __future__ import annotations

import contextlib
import io
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

import aya_archive_inventory as aya
import aya_cross_platform_compare as cross
import aya_texture_fidelity_census_tests as fidelity_fixtures
from safe_generated_output import UnsafeGeneratedOutputError


def _chunk(tag: bytes, body: bytes) -> bytes:
    return tag + struct.pack("<I", len(body)) + body


def _pack_pc_aya(raw: bytes) -> bytes:
    compressed = zlib.compress(raw)
    return struct.pack("<I", len(compressed)) + compressed


def _build_fixture_corpus(base: Path) -> tuple[Path, Path]:
    pc_dir = base / "pc"
    pc_dir.mkdir(parents=True)
    pc_raw = _chunk(b"LVLR", struct.pack("<I", 103)) + _chunk(
        b"TEXT",
        fidelity_fixtures.texture_payload(
            platform="PC",
            name="meshtex\\test.tga",
            width=8,
            height=8,
            format_code=1,
            frame_mips=(2,),
        ),
    )
    xbox_raw = _chunk(b"LVLR", struct.pack("<I", 103)) + _chunk(
        b"TEXT",
        fidelity_fixtures.texture_payload(
            platform="XBOX",
            name="meshtex\\test.tga",
            width=8,
            height=8,
            format_code=6,
            frame_mips=(2,),
        ),
    )
    (pc_dir / "100_res_PC.aya").write_bytes(_pack_pc_aya(pc_raw))
    xbox_zip = base / "xbox.zip"
    with zipfile.ZipFile(xbox_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("data/resources/100_res_XBOX.aya", xbox_raw)
    return pc_dir, xbox_zip


class AyaCrossPlatformCompareTests(unittest.TestCase):
    def test_cli_main_builds_and_writes_deterministic_outputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aya-cross-ok-") as tmp:
            root = Path(tmp)
            pc_dir, xbox_zip = _build_fixture_corpus(root / "inputs")
            out_dir = root / "out"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = cross.main(
                    [
                        "--pc-root",
                        str(pc_dir),
                        "--xbox-zip",
                        str(xbox_zip),
                        "--output-root",
                        str(out_dir),
                        "--prefix",
                        "test-cmp",
                        "--expect-paired-count",
                        "1",
                        "--expect-no-pc-only",
                        "--expect-divergent-count",
                        "0",
                    ]
                )
            self.assertEqual(0, rc)
            census_path = out_dir / "test-cmp-census.json"
            geom_path = out_dir / "test-cmp-geometry.tsv"
            div_path = out_dir / "test-cmp-divergences.tsv"
            for path in (census_path, geom_path, div_path):
                self.assertTrue(path.is_file(), path)
            report = json.loads(census_path.read_text(encoding="utf-8"))
            self.assertEqual(cross.SCHEMA, report["schemaVersion"])
            self.assertEqual(1, report["summary"]["pairedCount"])
            self.assertEqual(0, report["summary"]["tagSequenceDivergentCount"])
            self.assertEqual(4, report["summary"]["geometryRowCount"])

    def test_traversal_and_ancestor_symlinks_are_refused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aya-cross-guard-") as tmp:
            root = Path(tmp)
            real_parent = root / "real"
            pc_dir, xbox_zip = _build_fixture_corpus(real_parent)
            sym_parent = root / "sym"
            sym_parent.symlink_to(real_parent, target_is_directory=True)

            bad_pc_roots = (
                sym_parent / "pc",
                sym_parent / ".." / "real" / "pc",
            )
            bad_zips = (
                sym_parent / "xbox.zip",
                sym_parent / ".." / "real" / "xbox.zip",
            )
            bad_outputs = (
                sym_parent / "out-via-sym",
                sym_parent / ".." / "out-via-traversal",
            )

            for bad_pc in bad_pc_roots:
                with self.subTest(pc_root=bad_pc):
                    with self.assertRaises((ValueError, aya.ArchiveObservationError)):
                        cross.build(bad_pc, xbox_zip)
                    out_dir = root / "refused-pc"
                    with self.assertRaises((ValueError, aya.ArchiveObservationError)):
                        cross.main(
                            [
                                "--pc-root",
                                str(bad_pc),
                                "--xbox-zip",
                                str(xbox_zip),
                                "--output-root",
                                str(out_dir),
                                "--prefix",
                                "refused",
                            ]
                        )
                    self.assertFalse(out_dir.exists())

            for bad_zip in bad_zips:
                with self.subTest(xbox_zip=bad_zip):
                    with self.assertRaises((ValueError, aya.ArchiveObservationError)):
                        cross.build(pc_dir, bad_zip)
                    out_dir = root / "refused-zip"
                    with self.assertRaises((ValueError, aya.ArchiveObservationError)):
                        cross.main(
                            [
                                "--pc-root",
                                str(pc_dir),
                                "--xbox-zip",
                                str(bad_zip),
                                "--output-root",
                                str(out_dir),
                                "--prefix",
                                "refused",
                            ]
                        )
                    self.assertFalse(out_dir.exists())

            for bad_out in bad_outputs:
                with self.subTest(output_root=bad_out):
                    with self.assertRaises(UnsafeGeneratedOutputError):
                        cross.main(
                            [
                                "--pc-root",
                                str(pc_dir),
                                "--xbox-zip",
                                str(xbox_zip),
                                "--output-root",
                                str(bad_out),
                                "--prefix",
                                "refused",
                            ]
                        )
            self.assertFalse((real_parent / "out-via-sym").exists())
            self.assertFalse((root / "out-via-traversal").exists())


if __name__ == "__main__":
    unittest.main()
