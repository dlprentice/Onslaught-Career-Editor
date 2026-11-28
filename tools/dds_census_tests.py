# SPDX-License-Identifier: GPL-3.0-only
"""Checks the texture census on synthetic DDS files in an AYA envelope (no game bytes)."""
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

import dds_census as census


def dds(width, height, fourcc="DXT1", mips=1, payload=None, pitch=None, caps1=None):
    flags = 0x1007 | 0x80000 | (0x20000 if mips > 1 else 0)
    chain = census.chain({"flags": flags, "mips": mips, "width": width, "height": height, "layout": fourcc})
    top = chain[0][2]
    head = b"DDS " + struct.pack("<7I", 124, flags, height, width, top if pitch is None else pitch, 0, mips)
    head += bytes(44) + struct.pack("<2I", 32, 4) + fourcc.encode() + bytes(20)
    head += struct.pack("<2I", (0x1000 | (0x400008 if mips > 1 else 0)) if caps1 is None else caps1, 0) + bytes(12)
    assert len(head) == 128
    body = bytes(sum(size for _, _, size in chain)) if payload is None else payload
    return head + body


def aya(data):
    member = zlib.compress(data)
    return struct.pack("<I", len(member)) + member


class CensusTests(unittest.TestCase):
    def run_census(self, data):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "t.aya"
            path.write_bytes(aya(data))
            return census.census(path)

    def test_a_full_chain_matches_its_payload(self):
        row = self.run_census(dds(8, 4, mips=4))
        self.assertEqual((row["layout"], row["levels"], row["problems"]), ("DXT1", 4, []))
        self.assertTrue(row["full_chain"])

    def test_a_short_payload_is_reported(self):
        row = self.run_census(dds(8, 8, mips=1, payload=bytes(10)))
        self.assertTrue(any("payload" in p for p in row["problems"]))

    def test_a_wrong_linear_size_is_reported(self):
        row = self.run_census(dds(8, 8, pitch=7))
        self.assertTrue(any("linear size" in p for p in row["problems"]))

    def test_a_mipmap_cap_without_mips_is_reported(self):
        row = self.run_census(dds(8, 8, caps1=0x401008))
        self.assertTrue(any("mipmap cap" in p for p in row["problems"]))

    def test_dxt1_transparent_blocks_count_as_binary_alpha(self):
        # c0 <= c1 with a selector of 3 is DXT1's transparent texel.
        block = struct.pack("<HHI", 0, 1, 0xFFFFFFFF)
        self.assertEqual(census.alpha_use("DXT1", block, 4, 4), "binary")
        self.assertEqual(census.alpha_use("DXT1", struct.pack("<HHI", 1, 0, 0xFFFFFFFF), 4, 4), "none")

    def test_dxt2_alpha_is_classified(self):
        opaque = b"\xff" * 8 + bytes(8)
        graded = bytes([0x7F] * 8) + bytes(8)
        self.assertEqual(census.alpha_use("DXT2", opaque, 4, 4), "none")
        self.assertEqual(census.alpha_use("DXT2", graded, 4, 4), "graded")

    def test_levels_decode_as_rgba(self):
        # A DXT1 block of red (c0) and blue (c1): selectors 0 and 1 alternate along each row.
        block = struct.pack("<HHI", 0xF800, 0x001F, 0x44444444)
        image = census.decode_level("DXT1", block, 4, 4)
        self.assertEqual(image[0, 0].tolist(), [255, 0, 0, 255])
        self.assertEqual(image[0, 1].tolist(), [0, 0, 255, 255])
        bgra = bytes([10, 20, 30, 40])
        self.assertEqual(census.decode_level("A8R8G8B8", bgra, 1, 1)[0, 0].tolist(), [30, 20, 10, 40])
        self.assertEqual(census.decode_level("A1R5G5B5", struct.pack("<H", 0xFC00), 1, 1)[0, 0].tolist(), [255, 0, 0, 255])

    def test_an_exact_box_chain_has_no_difference(self):
        import numpy as np
        top = np.zeros((2, 4, 4), np.uint8)
        top[:, :2] = 200
        top[..., 3] = 255
        middle = census.reduce_2x2(top).astype(np.uint8)
        bottom = census.reduce_2x2(middle).astype(np.uint8)
        self.assertEqual(middle.shape, (1, 2, 4))
        self.assertEqual(census.mip_errors([top, middle, bottom]), [(0.0, 0.0), (0.0, 0.0)])

    def test_the_alpha_rule_counts_opaque_parents(self):
        import numpy as np
        top = np.full((2, 4, 4), 255, np.uint8)
        top[:, :2, 3] = [[255, 0], [0, 0]]       # one opaque parent of four
        top[:, 2:, 3] = [[255, 255], [0, 0]]     # two of four
        level = np.full((1, 2, 4), 255, np.uint8)
        level[0, 0, 3] = 0
        counts = [[0, 0] for _ in range(5)]
        self.assertTrue(census.alpha_rule([top, level], counts))
        self.assertEqual(counts[1], [0, 1])
        self.assertEqual(counts[2], [1, 1])
        graded = top.copy()
        graded[0, 0, 3] = 128
        self.assertFalse(census.alpha_rule([graded, level], [[0, 0] for _ in range(5)]))

    def test_dxt5_interpolated_alpha_odd_reduce_and_zero_dim_guards(self):
        import numpy as np
        # DXT5 block: a0=210, a1=0 (a0 > a1 => 6 interpolated levels); selector 0->210, 1->0, 2->(6*210+0)//7=180, 3->150
        bits = 0 | (1 << 3) | (2 << 6) | (3 << 9)
        block_gt = bytes([210, 0]) + bits.to_bytes(6, "little") + bytes(8)
        img_gt = census.decode_level("DXT5", block_gt, 4, 4)
        self.assertEqual([int(img_gt[0, i, 3]) for i in range(4)], [210, 0, 180, 150])
        # DXT5 block: a0=100, a1=200 (a0 <= a1 => selector 6->0, 7->255, 2->(4*100+200)//5=120)
        bits2 = 6 | (7 << 3) | (2 << 6)
        block_le = bytes([100, 200]) + bits2.to_bytes(6, "little") + bytes(8)
        img_le = census.decode_level("DXT5", block_le, 4, 4)
        self.assertEqual([int(img_le[0, i, 3]) for i in range(3)], [0, 255, 120])
        # Odd dimensions > 1 reduce cleanly without raising ValueError on reshape.
        odd = np.full((3, 3, 4), 255, np.uint8)
        reduced = census.reduce_2x2(odd)
        self.assertEqual(reduced.shape, (1, 1, 4))
        # Zero-dimension DDS is refused as TextureError instead of crashing in mip sizing.
        zero_dds = dds(4, 4)
        zero_dds = zero_dds[:12] + struct.pack("<II", 0, 4) + zero_dds[20:]
        with self.assertRaisesRegex(census.TextureError, "zero DDS dimension"):
            self.run_census(zero_dds)
        self.assertEqual(census.alpha_use("A1R5G5B5", b"\x00", 2, 2), "unknown")

    def test_empty_game_cli_argument_is_refused(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            census.main(["--game", ""])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("non-empty path", err.getvalue())

    def test_unbounded_mips_and_trailing_or_truncated_aya_zlib_are_refused(self):
        with self.assertRaisesRegex(census.TextureError, "implausible mip count"):
            census.chain({"flags": census.DDSD_MIPMAPCOUNT, "mips": 0xFFFFFFFF, "width": 4, "height": 4, "layout": "DXT1"})
        with self.assertRaisesRegex(census.TextureError, "truncated"):
            census.inflate_aya(b"\x01\x00")
        member = zlib.compress(b"hello") + b"junk"
        with self.assertRaisesRegex(census.TextureError, "trailing"):
            census.inflate_aya(struct.pack("<I", len(member)) + member)

    def test_census_and_cli_refuse_symlinks_traversal_and_match_uppercase_dirs(self):
        import contextlib
        import io
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_game = root / "real_game"
            tex_dir = real_game / "DATA" / "RESOURCES" / "DXTNTEXTURES"
            tex_dir.mkdir(parents=True)
            tex_file = tex_dir / "T.AYA"
            tex_file.write_bytes(aya(dds(4, 4)))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = census.main(["--game", str(real_game)])
            self.assertEqual(0, rc)
            self.assertIn("DDS_CENSUS: 1 textures; 0 problems", out.getvalue())

            alias = tex_dir / "t.aya"
            alias.symlink_to(tex_file)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(2, census.main(["--game", str(real_game)]))
            self.assertIn("ambiguous case-colliding", err.getvalue())
            alias.unlink()

            sym_game = root / "sym_game"
            sym_game.symlink_to(real_game, target_is_directory=True)
            leaf_link = root / "leaf.aya"
            leaf_link.symlink_to(tex_file)
            for bad_file in (
                leaf_link,
                sym_game / "DATA" / "RESOURCES" / "DXTNTEXTURES" / "T.AYA",
                sym_game / ".." / "real_game" / "DATA" / "RESOURCES" / "DXTNTEXTURES" / "T.AYA",
            ):
                with self.subTest(bad_file=bad_file), self.assertRaises(census.TextureError):
                    census.census(bad_file)
            for bad_game in (sym_game, sym_game / ".." / "real_game"):
                err = io.StringIO()
                with self.subTest(bad_game=bad_game), contextlib.redirect_stderr(err):
                    self.assertEqual(2, census.main(["--game", str(bad_game)]))
            if hasattr(os, "mkfifo"):
                fifo = root / "pipe.aya"
                os.mkfifo(fifo)
                with self.assertRaises(census.TextureError):
                    census.census(fifo)


if __name__ == "__main__":
    unittest.main()
