#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Checks tools/particle_set_walk.py on authored particle sets (no game bytes): what the walk reads, every reason it
refuses, and its tables against the pinned format contract (tools/format_contracts/particle-set-contract.json)."""
from __future__ import annotations

import json
import random
import unittest
from pathlib import Path

import particle_set_walk as psw

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "tools" / "format_contracts" / "particle-set-contract.json"
SEP = psw.SEPARATOR


def particle_set(*descriptors: tuple[int, str, list[str]], count: int | None = None, head: list[str] | None = None,
                 tail: str = "", newline: str = "\r\n") -> bytes:
    """A particle set file: the signature, version and count, then each descriptor's type, name, lines and separator."""
    lines = head if head is not None else [psw.SIGNATURE, "File_Version 1.000000",
                                           f"Num_Particle_Descriptors {len(descriptors) if count is None else count}"]
    for kind, name, body in descriptors:
        lines += [f"Particle_Descriptor_Type {kind}", f"Particle_Descriptor_Name {name}", *body, SEP]
    return (newline.join(lines) + newline + tail).encode("latin-1")


SPRITE = (1, "Spark", ["Radius 0.5 NONE", "Life 40", "Blend_Mode 1", r"Texture C:\dev\Onslaught2\data\textures\spark.tga",
                       "Colour_Range Fire", "Texture_Size 3"])
COLOURS = (5, "Fire", ["Start_Red 255.0 NONE", "End_Red 10", "Use_End 1", "Transition_Point 0.5"])
EMITTER = (2, "Smoke", ["Emit_Per_Turn 2.5 Wobble", "Particle_Descriptor spark", "Velocity_Randomness 0.1 NONE",
                        "Initial_Velocity_Z -0.25 NONE", "Shape NONE"])
WOBBLE = (10, "Wobble", ["Param_A 1.0 NONE", "Param_Function 2", "Gameturn_Scale 20.0"])


def walk(*descriptors, **options) -> dict:
    return psw.walk(particle_set(*descriptors, **options))


class WalkTests(unittest.TestCase):
    def test_a_set_is_read_value_by_value_to_its_end(self):
        data = particle_set(SPRITE, COLOURS, EMITTER, WOBBLE)
        result = psw.walk(data)
        self.assertEqual(result["end"], len(data))
        self.assertEqual(result["descriptors"], 4)
        self.assertEqual(result["types"], {"ColourRange": 1, "Emitter": 1, "Function": 1, "SimpleSprite": 1})
        # Radius, Colour_Range, Start_Red, End_Red, Emit_Per_Turn, Particle_Descriptor, Initial_Velocity_Z, Shape,
        # Param_A and Gameturn_Scale take one name slot each; a name resolves ignoring case, NONE and none find nothing.
        self.assertEqual(result["nameSlots"], 10)
        self.assertEqual(result["references"], {"NONE": 5, "empty": 2, "resolved": 3})
        self.assertEqual(result["linesAfterTheWalk"], 0)

    def test_the_words_after_a_direct_number_are_skipped_spans(self):
        data = particle_set(EMITTER, WOBBLE)
        result = psw.walk(data)
        start = data.index(b"Velocity_Randomness 0.1") + len(b"Velocity_Randomness 0.1")
        self.assertEqual(result["skipped"], [(start, len(b" NONE"))])

    def test_velocity_randomness_rebinds_the_stale_slot(self):
        # Its float arm leaves the integer output as the Particle_Descriptor line's slot, which the Emitter binds again.
        self.assertEqual(walk(EMITTER, WOBBLE)["slotRebinds"], 1)
        fresh = (2, "Puff", ["Velocity_Randomness 0.1"])
        self.assertEqual(walk(fresh)["slotRebinds"], 0)  # slot 0 does not exist yet; nothing is rebound
        with self.assertRaisesRegex(psw.ParticleSetError, "outside the reader's workspace"):
            walk((2, "Puff", ["Life 20000", "Velocity_Randomness 0.1"]))

    def test_lines_after_the_last_descriptor_are_left_to_the_caller(self):
        data = particle_set(COLOURS, tail="Life 3\r\n")
        result = psw.walk(data)
        self.assertEqual((result["linesAfterTheWalk"], len(data) - result["end"]), (1, len(b"Life 3\r\n")))

    def test_line_feeds_alone_read_the_same(self):
        self.assertEqual(walk(SPRITE, COLOURS, newline="\n")["nameSlots"], 4)

    def test_numbers_follow_the_reader_s_conversions(self):
        self.assertEqual([psw.scan_i(word) for word in ("40", "+5", "-3", "010", "0x1F", "0")], [40, 5, -3, 8, 31, 0])
        for word in ("08", "4x", "0x", "", "-", "2147483648", "1.0"):
            with self.subTest(word=word), self.assertRaises(psw.ParticleSetError):
                psw.scan_i(word)
        self.assertEqual([psw.scan_f(word) for word in ("1.5", ".5", "-2.", "1e3", "7")], [1.5, 0.5, -2.0, 1000.0, 7.0])
        for word in ("1e+", "nan", "inf", "+.", "1e39", "0x10", "1,5"):
            with self.subTest(word=word), self.assertRaises(psw.ParticleSetError):
                psw.scan_f(word)


    def test_walk_descriptors_returns_coordinates_defaults_meshes_and_all_references(self):
        mesh_desc = (11, "Shard", [r"Mesh C:\dev\Onslaught2\data\meshes\shrap.MSH", "Impact_Spawnee Spark"])
        no_bm_sprite = (1, "DefaultBlend", [r"Texture C:\dev\Onslaught2\data\textures\spark.tga", "Colour_Range Fire"])
        data = particle_set(SPRITE, COLOURS, EMITTER, WOBBLE, mesh_desc, no_bm_sprite)
        result = psw.walk_descriptors(data)
        self.assertEqual(result["walk"], psw.walk(data))
        by_name = {d["name"]: d for d in result["descriptors"]}
        for d in result["descriptors"]:
            span = data[d["offset"]:d["offset"] + d["length"]]
            self.assertTrue(span.startswith(f"Particle_Descriptor_Type {d['type']}".encode("latin-1")))
            self.assertTrue(span.rstrip(b"\r\n").endswith(psw.SEPARATOR.encode("latin-1")))
        self.assertEqual(by_name["Shard"]["meshes"], [r"C:\dev\Onslaught2\data\meshes\shrap.MSH"])
        self.assertEqual(by_name["Shard"]["references"], [{"token": "Impact_Spawnee", "target": "Spark"}])
        self.assertEqual(by_name["Smoke"]["references"], [{"token": "Particle_Descriptor", "target": "spark"}])
        self.assertEqual(by_name["Smoke"]["floatReferences"], [{"token": "Emit_Per_Turn", "value": 2.5, "target": "Wobble"}])
        self.assertEqual(by_name["DefaultBlend"]["textures"],
                         [{"path": r"C:\dev\Onslaught2\data\textures\spark.tga", "blendMode": 0, "blendModeExplicit": False}])
        self.assertEqual(by_name["Spark"]["textures"],
                         [{"path": r"C:\dev\Onslaught2\data\textures\spark.tga", "blendMode": 1, "blendModeExplicit": True}])


class RefusalTests(unittest.TestCase):
    def refuses(self, reason: str, data: bytes) -> None:
        with self.assertRaisesRegex(psw.ParticleSetError, reason):
            psw.walk(data)

    def test_garbage_values_are_refused(self):
        self.refuses("not a whole %f number", particle_set((1, "Spark", ["Radius 0.5x NONE"])))
        self.refuses("not a whole %i number", particle_set((1, "Spark", ["Life forty"])))
        self.refuses("a missing value", particle_set((1, "Spark", ["Life"])))
        self.refuses("a missing name", particle_set((1, "Spark", ["Colour_Range "])))
        self.refuses("single spaces", particle_set((1, "Spark", ["Radius  0.5"])))

    def test_shuffled_lines_are_refused(self):
        lines = particle_set(SPRITE, COLOURS, EMITTER, WOBBLE).decode("latin-1").split("\r\n")[1:-1]
        shuffler = random.Random(20261103)
        for _ in range(20):
            shuffler.shuffle(lines)
            with self.assertRaises(psw.ParticleSetError):
                psw.walk("\r\n".join([psw.SIGNATURE] + lines + [""]).encode("latin-1"))

    def test_the_file_s_own_lines_are_where_read_data_reads_them(self):
        self.refuses("not the shipped particle set signature", particle_set(head=["ParticleSystemEd_File_", "x"]))
        self.refuses("not the shipped one", particle_set(head=[psw.SIGNATURE, "File_Version 2.0",
                                                               "Num_Particle_Descriptors 0"]))
        self.refuses("File_Version is not where", particle_set(head=[psw.SIGNATURE, "Num_Particle_Descriptors 0"]))
        self.refuses("words after its value", particle_set(head=[psw.SIGNATURE, "File_Version 1.0",
                                                                 "Num_Particle_Descriptors 0 x"]))
        self.refuses("a negative descriptor count", particle_set(head=[psw.SIGNATURE, "File_Version 1.0",
                                                                       "Num_Particle_Descriptors -1"]))
        self.refuses("Particle_Descriptor_Name is not where",
                     particle_set(head=[psw.SIGNATURE, "File_Version 1.0", "Num_Particle_Descriptors 1",
                                        "Particle_Descriptor_Type 1", "Life 3"]))

    def test_a_count_that_does_not_close_is_refused(self):
        self.refuses("ends before its last descriptor's separator", particle_set(COLOURS, count=2))
        self.refuses("ends before its last descriptor's separator",
                     particle_set(head=[psw.SIGNATURE, "File_Version 1.0", "Num_Particle_Descriptors 1",
                                        "Particle_Descriptor_Type 5", "Particle_Descriptor_Name Fire", "Use_End 1"]))

    def test_tokens_are_the_reader_s_and_the_descriptor_s(self):
        self.refuses("a token the reader does not know", particle_set((1, "Spark", ["Sparkle 1"])))
        self.refuses("a token the reader does not know", particle_set((1, "Spark", [""])))
        self.refuses("Probability_0: a value a SimpleSprite does not read", particle_set((1, "Spark", ["Probability_0 5"])))
        self.refuses("Mesh: a name a SimpleSprite does not read", particle_set((1, "Spark", ["Mesh rock.msh"])))
        # A name a descriptor does not take leaves its slot without a field: the reader would write through nothing.
        self.refuses("a name slot no field takes", particle_set((1, "Spark", ["Emit_Per_Turn 2.0 NONE"])))
        self.refuses("words after a separator", particle_set(head=[psw.SIGNATURE, "File_Version 1.0",
                                                                   "Num_Particle_Descriptors 1",
                                                                   "Particle_Descriptor_Type 3",
                                                                   "Particle_Descriptor_Name M", SEP + " x"]))

    def test_descriptors_the_factory_and_create_refuse(self):
        self.refuses("a descriptor type the factory does not make", particle_set((14, "Odd", [])))
        self.refuses("a descriptor type the factory does not make", particle_set((0, "Odd", [])))
        self.refuses("a descriptor name used twice", particle_set(COLOURS, (3, "FIRE", [])))
        self.refuses("longer than a descriptor keeps", particle_set((3, "n" * (psw.NAME_LIMIT + 1), [])))
        walk((3, "n" * psw.NAME_LIMIT, []))

    def test_loads_that_would_overrun_or_throw_are_refused(self):
        self.refuses("Time: more than a timeline's entries", particle_set((6, "T", ["Time 1"] * 11)))
        self.refuses("Particle_Descriptor: more than a timeline's entries",
                     particle_set((6, "T", ["Particle_Descriptor NONE"] * 11)))
        walk((6, "T", ["Num_Entries 10"] + ["Time 1", "Particle_Descriptor NONE", "Transmit_FoR 0"] * 10))
        self.refuses("a sprite texture size SetUV does not take", particle_set((1, "Spark", ["Texture_Size 5"])))
        self.refuses("a sprite texture size SetUV does not take", particle_set((1, "Spark", ["Texture_Size -1"])))

    def test_lines_the_reader_s_buffer_cannot_hold_are_refused(self):
        self.refuses("longer than the reader's line buffer",
                     particle_set((1, "Spark", ["Texture " + "t" * psw.LINE_BUFFER])))
        self.refuses("a control byte", particle_set((1, "Spark", ["Life\t40"])))
        self.refuses("a control byte", particle_set((1, "Spark", ["Life 40\r"])))

    def test_more_slots_than_the_workspace_are_refused(self):
        self.refuses("more name slots than the reader's workspace",
                     particle_set((1, "Spark", ["Colour_Range NONE"] * (psw.WORKSPACE + 1))))


class TablesTests(unittest.TestCase):
    """The walk's tables match tools/format_contracts/particle-set-contract.json (pinned from
    onslaught-preservation formats/tokenarchive-semantics.md and formats/particle-par.md).
    A missing contract file is a failure, not a skip."""

    @classmethod
    def setUpClass(cls) -> None:
        if not CONTRACT_PATH.is_file():
            raise AssertionError(f"particle set contract table is missing: {CONTRACT_PATH}")
        cls.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    def test_the_tokens_are_the_contract_s(self):
        self.assertEqual(set(self.contract["tokens"]), psw.TOKENS)
        self.assertEqual(self.contract["separator"], psw.SEPARATOR)
        self.assertTrue(psw.SIGNATURE.startswith(self.contract["headerPrefix"]))

    def test_the_value_shapes_match_the_contract(self):
        shapes = self.contract["valueShapes"]
        self.assertEqual(set(shapes["int"]), psw.INT)
        self.assertEqual(set(shapes["float"]), psw.FLOAT)
        self.assertEqual(set(shapes["string"]), psw.STRING)
        self.assertEqual(set(shapes["reference"]), psw.REFERENCE)
        self.assertEqual(set(shapes["marker"]), {"", psw.SEPARATOR})
        self.assertEqual(set(shapes["floatReference"]), psw.FLOAT_REFERENCE)

    def test_each_descriptor_type_matches_the_contract(self):
        contract_types = self.contract["descriptorTypes"]
        self.assertEqual(len(contract_types), len(psw.TYPES))
        for type_id_str, spec in contract_types.items():
            name, takes = psw.TYPES[int(type_id_str)]
            self.assertEqual(name, spec["name"])
            self.assertEqual(set(spec["tokens"]), takes, name)
        self.assertEqual(set(self.contract["staleSlotFloats"]), set(psw.STALE_SLOT_FLOATS))
        self.assertEqual(set(self.contract["timelineCounted"]), set(psw.TIMELINE_COUNTED))
        self.assertEqual(self.contract["spriteTextureSizes"], list(psw.SPRITE_TEXTURE_SIZES))

    def test_the_limits_match_the_contract(self):
        limits = self.contract["limits"]
        self.assertEqual(psw.NAME_LIMIT, limits["nameLimit"])
        self.assertEqual(psw.LINE_BUFFER, limits["lineBuffer"])
        self.assertEqual(psw.WORKSPACE, limits["workspace"])
        self.assertEqual(psw.TIMELINE_ENTRIES, limits["timelineEntries"])

    def test_texture_before_blend_mode_and_disallowed_ref_with_emitter_stale_slot(self):
        # Texture appearing before Blend_Mode must resolve to the descriptor's final Blend_Mode.
        tex_first = (1, "OrderTest", [r"Texture C:\dev\Onslaught2\data\textures\spark.tga", "Blend_Mode 2"])
        res = psw.walk_descriptors(particle_set(tex_first))
        desc = res["descriptors"][0]
        self.assertEqual(desc["blendMode"], 2)
        self.assertEqual(desc["textures"], [{
            "path": r"C:\dev\Onslaught2\data\textures\spark.tga",
            "blendMode": 2,
            "blendModeExplicit": True,
        }])
        # Disallowed FLOAT_REFERENCE/REFERENCE on descriptor 1 must NOT be masked by Emitter.Velocity_Randomness on descriptor 2.
        bad_pair = particle_set(
            (1, "SpriteBad", ["Emit_Per_Turn 2.0 EvilFunc"]),
            (2, "MaskEmitter", ["Velocity_Randomness 0.1"]),
        )
        with self.assertRaisesRegex(psw.ParticleSetError, "a name slot no field takes"):
            psw.walk_descriptors(bad_pair)
        bad_ref_pair = particle_set(
            (1, "SpriteBadRef", ["Impact_Spawnee EvilTarget"]),
            (2, "MaskEmitter", ["Velocity_Randomness 0.1"]),
        )
        with self.assertRaisesRegex(psw.ParticleSetError, "a name slot no field takes"):
            psw.walk_descriptors(bad_ref_pair)


if __name__ == "__main__":
    unittest.main()
