# SPDX-License-Identifier: GPL-3.0-only
"""Checks the CMSH grammar walker on small synthetic streams (no game bytes)."""
import collections
import os
import struct
import unittest
import zlib
from unittest.mock import patch

import cmsh_grammar_walk as walker


def chunk(tag: str, payload: bytes = b"", size: int | None = None) -> bytes:
    return tag.encode() + struct.pack("<I", len(payload) if size is None else size) + payload


def record(size: int, fields: dict[int, int]) -> bytes:
    data = bytearray(size)
    for offset, value in fields.items():
        struct.pack_into("<i", data, offset, value)
    return bytes(data)


def box() -> bytes:
    inner = chunk("BBOX", bytes(40))
    return chunk("BBOX", inner)


def part(pieces: int = 0, stride: int = 36) -> bytes:
    fields = {0xB8: 2, 0xBC: 1, 0x10C: 1, 0xC8: 1}  # two virtual frames, one frame with orientation and position
    body = chunk("CMSP", record(walker.PART_RECORD, fields))
    body += box()
    body += chunk("VHFM", bytes(2)) + chunk("HORI", bytes(48)) + chunk("HPOS", bytes(16))
    vb = record(walker.VB_RECORD, {0x108: pieces, 0x114: stride})
    inner = chunk("CMVB", vb)
    for piece in range(pieces):
        vcount = 3 if stride >= 0 else 0
        inner += chunk("MMPT", struct.pack("<6i", 108, 8, 4, vcount, 2, 1))
        inner += chunk("IBUF", struct.pack("<4H", 0, 1, 2, 2))
        inner += chunk("VBUF", bytes(max(0, stride) * vcount))
        inner += chunk("TEXR", struct.pack("<6i", 0, -1, -1, -1, -1, -1))
    body += chunk("PMVB", inner)
    return chunk("MESP", body)


def mesh(parts: int = 1, pieces: int = 0, stride: int = 36) -> bytes:
    stream = chunk("CMSH", record(walker.MESH_RECORD, {0x15C: parts})) + chunk("CMST")
    stream += b"".join(part(pieces, stride=stride) for _ in range(parts))
    return stream + box()


def animated_mesh(cached_child_position: tuple[float, float, float]) -> bytes:
    """A root part keyed at (1, 0, 0) and a child turned 90 degrees about Z, keyed at (0, 2, 0) relative to it."""
    rotate = struct.pack("<12f", 0, -1, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0)
    identity = struct.pack("<12f", 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0)

    def keyed(orientation: bytes, position: tuple, parent: int | None, cached: tuple) -> bytes:
        fields = {0xB8: 1, 0xBC: 1, 0x10C: 1, 0xC8: 1, 0x104: 1, 0x118: 1}
        if parent is not None:
            fields[0x98] = 1
        body = chunk("CMSP", record(walker.PART_RECORD, fields))
        if parent is not None:
            body += chunk("PRNT", struct.pack("<i", parent))
        body += box() + chunk("VHFM", bytes(1)) + chunk("HORI", orientation)
        body += chunk("HPOS", struct.pack("<4f", *position, 0)) + chunk("CPOS", struct.pack("<4f", *cached, 0))
        body += chunk("PMVB", chunk("CMVB", record(walker.VB_RECORD, {})))
        return chunk("MESP", body)

    stream = chunk("CMSH", record(walker.MESH_RECORD, {0x15C: 2})) + chunk("CMST")
    stream += keyed(rotate, (1, 0, 0), None, (1, 0, 0))
    stream += keyed(identity, (0, 2, 0), 0, cached_child_position)
    return stream + box()


class WalkTests(unittest.TestCase):
    def walk(self, data: bytes) -> dict:
        slots = collections.defaultdict(collections.Counter)
        walker.walk_stream(data, slots)
        return slots

    def test_minimal_mesh_parses_to_the_end(self):
        slots = self.walk(mesh())
        self.assertEqual(slots["part"]["CMSP"], 1)
        self.assertEqual(slots["frame orientations"]["HORI"], 1)

    def test_pieces_after_the_first_skip_their_vertices(self):
        slots = self.walk(mesh(parts=2, pieces=2))
        self.assertEqual(slots["piece vertices"]["VBUF"], 4)

    def test_a_loose_chain_is_a_direct_pms2_child(self):
        chained = chunk("CMSH", record(walker.MESH_RECORD, {0x08: 1, 0x15C: 1})) + chunk("CMST") + part() + box()
        slots = self.walk(chained + chunk("PMS2", mesh()))
        self.assertEqual(slots["chained mesh"]["PMS2"], 1)

    def test_a_resource_chain_wraps_the_mesh_in_its_reference_record(self):
        first = chunk("CMSH", record(walker.MESH_RECORD, {0x08: 1, 0x15C: 1})) + chunk("CMST") + part() + box()
        slots = self.walk(first + chunk("PMSH", chunk("PMS2", bytes(walker.MESH_REFERENCE) + mesh())))
        self.assertEqual(slots["chained mesh"]["PMSH"], 1)
        self.assertEqual(slots["chained reference"]["PMS2"], 1)

    def test_a_resource_chain_without_its_reference_record_is_refused(self):
        first = chunk("CMSH", record(walker.MESH_RECORD, {0x08: 1, 0x15C: 1})) + chunk("CMST") + part() + box()
        with self.assertRaises(walker.GrammarError):
            self.walk(first + chunk("PMSH", chunk("PMS2", mesh())))

    def test_a_chained_reference_whose_name_has_no_terminator_is_refused(self):
        first = chunk("CMSH", record(walker.MESH_RECORD, {0x08: 1, 0x15C: 1})) + chunk("CMST") + part() + box()
        reference = b"n" * walker.MESH_NAME + bytes(walker.MESH_REFERENCE - walker.MESH_NAME)
        with self.assertRaisesRegex(walker.GrammarError, "terminator"):
            self.walk(first + chunk("PMSH", chunk("PMS2", reference + mesh())))

    def test_trailing_bytes_are_refused(self):
        with self.assertRaises(walker.GrammarError):
            self.walk(mesh() + b"\0" * 8)

    def test_a_truncated_stream_is_refused(self):
        with self.assertRaises(walker.GrammarError):
            self.walk(mesh()[:-10])

    def test_an_unexpected_orientation_tag_is_refused(self):
        with self.assertRaises(walker.GrammarError):
            self.walk(mesh().replace(b"HORI", b"XORI"))

    def test_aya_members_concatenate(self):
        data = mesh()
        members = b"".join(struct.pack("<I", len(z)) + z for z in (zlib.compress(data[:50]), zlib.compress(data[50:])))
        self.assertEqual(walker.inflate_aya(members), data)

    def test_cached_frames_match_the_composed_keys(self):
        totals, worst = collections.Counter(), [0.0, 0.0]
        # The child's model-space position is the root's (1, 0, 0) plus the root's rotation applied to (0, 2, 0).
        walker.check_caches(walker.walk_stream(animated_mesh((-1, 0, 0)), collections.defaultdict(collections.Counter)),
                            totals, worst)
        self.assertEqual(totals["position frames"], 2)
        self.assertEqual(totals["position mismatches"], 0)

    def test_a_cache_that_does_not_compose_is_reported(self):
        totals, worst = collections.Counter(), [0.0, 0.0]
        walker.check_caches(walker.walk_stream(animated_mesh((1, 2, 0)), collections.defaultdict(collections.Counter)),
                            totals, worst)
        self.assertEqual(totals["position mismatches"], 1)

    def test_the_game_folder_must_be_named(self):
        # Other suites legitimately select a reference install via BEA_GAME. This case specifically tests the
        # no-selection path, regardless of the parent process's choice.
        with patch.dict(os.environ):
            os.environ.pop("BEA_GAME", None)
            with self.assertRaises(SystemExit):
                walker.main([])
        with self.assertRaises(SystemExit) as caught:
            walker.main(["--game", ""])
        self.assertEqual(caught.exception.code, 2)

    def test_stream_skip_oob_and_parent_cycle_are_refused(self):
        slots = collections.defaultdict(collections.Counter)
        overlong = walker.Stream(b"TEST" + struct.pack("<I", 99), slots)
        with self.assertRaises(walker.GrammarError):
            overlong.header("test")
        skip_stream = walker.Stream(b"TEST" + struct.pack("<I", 0), slots)
        skip_stream.header("test")
        skip_stream.size = 99
        with self.assertRaises(walker.GrammarError):
            skip_stream.skip()
        with self.assertRaises(walker.GrammarError):
            walker.Stream(b"abc", slots).take(-1)
        cycle_parts = [
            {"parent": 1, "vhfm": b"\x00", "hori": [((1, 0, 0), (0, 1, 0), (0, 0, 1))], "hpos": [(0.0, 0.0, 0.0)]},
            {"parent": 0, "vhfm": b"\x00", "hori": [((1, 0, 0), (0, 1, 0), (0, 0, 1))], "hpos": [(0.0, 0.0, 0.0)]},
        ]
        with self.assertRaisesRegex(walker.GrammarError, "cycle"):
            walker.model_space(cycle_parts, 0, 0)

    def test_negative_mesh_counts_and_short_grid_are_refused(self):
        slots = collections.defaultdict(collections.Counter)
        bad_mesh = bytearray(mesh())
        # Mesh record starts right after CMSH header (8 bytes); offset 0x04 is texture count.
        struct.pack_into("<i", bad_mesh, 8 + 0x04, -1)
        with self.assertRaisesRegex(walker.GrammarError, "negative"):
            walker.walk_stream(bytes(bad_mesh), slots)
        short_grid = b"GRID" + struct.pack("<I", 12) + b"DATA" + struct.pack("<I", 4) + b"\x00" * 4
        with self.assertRaisesRegex(walker.GrammarError, "grid record"):
            walker.walk_grid(walker.Stream(short_grid, slots))

    def test_zero_piece_vertex_buffer_allows_uninitialized_negative_stride(self):
        # Retail PC meshes leave CMVB +0x114 uninitialized (often negative) when pieces == 0.
        for unused_stride in (-1, -145678974):
            with self.subTest(stride=unused_stride):
                slots = self.walk(mesh(parts=1, pieces=0, stride=unused_stride))
                self.assertEqual(slots["vertex buffer"]["CMVB"], 1)
        with self.assertRaisesRegex(walker.GrammarError, "negative vertex buffer"):
            self.walk(mesh(parts=1, pieces=1, stride=-4))
        with self.assertRaisesRegex(walker.GrammarError, "negative vertex buffer"):
            self.walk(mesh(parts=1, pieces=-1, stride=36))

    def test_cli_refuses_symlinks_traversal_and_matches_uppercase_dirs(self):
        import contextlib
        import io
        import tempfile
        from pathlib import Path

        z = zlib.compress(mesh())
        aya = struct.pack("<I", len(z)) + z
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_game = root / "real_game"
            meshes = real_game / "DATA" / "RESOURCES" / "MESHES"
            meshes.mkdir(parents=True)
            (meshes / "M_BOX.AYA").write_bytes(aya)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = walker.main(["--game", str(real_game)])
            self.assertEqual(0, rc)
            self.assertIn("CMSH_WALK: 1 of 1 streams", out.getvalue())

            alias = meshes / "m_box.aya"
            alias.symlink_to(meshes / "M_BOX.AYA")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(2, walker.main(["--game", str(real_game)]))
            self.assertIn("ambiguous case-colliding", err.getvalue())
            alias.unlink()

            sym_game = root / "sym_game"
            sym_game.symlink_to(real_game, target_is_directory=True)
            for bad_game in (sym_game, sym_game / ".." / "real_game"):
                err = io.StringIO()
                with self.subTest(bad_game=bad_game), contextlib.redirect_stderr(err):
                    self.assertEqual(2, walker.main(["--game", str(bad_game)]))

    def test_corrupt_leaf_and_container_chunk_sizes_are_refused(self):
        base = mesh()
        # Overwriting CMSH size to 0xFFFFFFFF must be refused.
        bad_cmsh = bytearray(base)
        struct.pack_into("<I", bad_cmsh, 4, 0xFFFFFFFF)
        with self.assertRaises(walker.GrammarError):
            self.walk(bytes(bad_cmsh))
        # Overwriting CMST size to 0xFFFFFFFF must be refused.
        cmst_off = base.index(b"CMST")
        bad_cmst = bytearray(base)
        struct.pack_into("<I", bad_cmst, cmst_off + 4, 0xFFFFFFFF)
        with self.assertRaises(walker.GrammarError):
            self.walk(bytes(bad_cmst))
        # Overwriting MESP container size to 0 must be refused.
        mesp_off = base.index(b"MESP")
        bad_mesp = bytearray(base)
        struct.pack_into("<I", bad_mesp, mesp_off + 4, 0)
        with self.assertRaises(walker.GrammarError):
            self.walk(bytes(bad_mesp))
        # Unconsumed trailing bytes inside a leaf chunk (e.g. CMST with extra 4 bytes) must be refused.
        extra_cmst = (
            chunk("CMSH", record(walker.MESH_RECORD, {0x15C: 1}))
            + chunk("CMST", b"\x00\x00\x00\x00")
            + part()
            + box()
        )
        with self.assertRaisesRegex(walker.GrammarError, "consumed 0 of 4"):
            self.walk(extra_cmst)


if __name__ == "__main__":
    unittest.main()
