#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Checks the content catalogue on a small authored install (no game bytes): the survey, the loader-rule joins
(TEXT record -> loose DDS, MESH record -> loose mesh, mesh texture slot -> TEXT record), animations, audio and video
headers, the schema, and the generated-output boundary."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import io
import json
import os
import struct
import subprocess
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import cmsh_animation_usage_census_tests as mesh_fixtures
import content_catalog as catalog
import content_catalog_gate as gate
from dds_census_tests import dds as authored_dds
from dds_metadata_tests import rgb_dds as authored_rgb_dds
import game_tables_decode_tests as tables
import media_readers_tests as media_fixtures
import mission_script_inspect as inspector
import named_things_tests as named
import world_resources_encode as worldenc
import worldheaders_decode_tests as worldheader_fixtures
import xap_bank_walk_tests as xap_fixtures
import public_allowlist_safety_check as safety
import world_resources_decode as worlddec


def aya(data: bytes) -> bytes:
    member = zlib.compress(data)
    return struct.pack("<I", len(member)) + member


def authored_language() -> bytes:
    text = "Hello\0".encode("utf-16le")
    return (struct.pack("<III", 0xFFFFFFBB, 3, 1) + struct.pack("<III", 123, 0, 0xFFFFFFFF)
            + struct.pack("<I", len(text)) + text + struct.pack("<I", 0))


def chunk(tag: bytes, payload: bytes) -> bytes:
    return tag + struct.pack("<I", len(payload)) + payload


def dds_dxt1_4x4() -> bytes:
    header = bytearray(128)
    header[:4] = b"DDS "
    struct.pack_into("<7I", header, 4, 124, 0x81007, 4, 4, 8, 0, 0)
    struct.pack_into("<2I", header, 76, 32, 0x4)
    header[84:88] = b"DXT1"
    struct.pack_into("<I", header, 108, 0x1000)
    return bytes(header) + struct.pack("<HHI", 0xFFFF, 0x0000, 0)


def text_record(name: str, *, tex_format: int = 1, requested: int = 1, compressible: int = 1, levels: int = -1,
                tag: bytes = b"TEXT") -> bytes:
    obj = bytearray(0x158)
    obj[0x08:0x08 + len(name)] = name.encode("ascii")
    struct.pack_into("<i", obj, 0x08 + 0xA0, requested)
    struct.pack_into("<i", obj, 0x08 + 0xA4, 4)
    struct.pack_into("<h", obj, 0x08 + 0xA8, 4)
    struct.pack_into("<i", obj, 0x138, 1)
    struct.pack_into("<i", obj, 0x144, tex_format)
    struct.pack_into("<i", obj, 0x148, levels)
    obj[0x154] = compressible
    body = chunk(b"CTEX", bytes(obj)) + chunk(b"TFRM", struct.pack("<I", 1))
    return chunk(tag, chunk(b"DXTX", body))


def imposter_chunk() -> bytes:
    texture = text_record("Imposters_100", tag=b"BTXT")
    label = bytearray(76)
    label[4:4 + 12] = b"authored.msh"
    struct.pack_into("<3i", label, 0x30, 1, 0, 1)
    struct.pack_into("<3i", label, 0x40, 6, 1, 0)
    rectangles = struct.pack("<6f", 0, .5, 0, 1, 2, 4) * 6
    impt = chunk(b"CIMP", bytes(label)) + chunk(b"IMSH", struct.pack("<i", 7)) + chunk(b"VIEW", rectangles)
    impo = struct.pack("<I", 1) + chunk(b"IMPT", impt)
    return chunk(b"IMPS", chunk(b"IMPS", chunk(b"DATA", struct.pack("<2i", 4, 4)) + texture + chunk(b"IMPO", impo)))


def goodie_archive() -> bytes:
    gdat = struct.pack("<ii", 3, 0) + text_record("goodies\\art.tga")[8:]
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + chunk(b"GDIE", chunk(b"GDAT", gdat)))


PARTICLES = (
    "ParticleSystemEd_File_(C)2000_Lost_Toys_Ltd\n"
    "Particle_Descriptor_Type 1\nParticle_Descriptor_Name Spark\nBlend_Mode 1\n"
    "Texture C:\\dev\\Onslaught2\\data\\textures\\Particle\\spark.tga\n"
)


def named_mesh_record(name: str) -> bytes:
    header = name.encode("ascii").ljust(300, b"\0") + struct.pack("<ii", 7, 0) + b"\0"
    return chunk(b"MESH", chunk(b"PMSH", chunk(b"PMS2", header)))


def mesh_stream() -> bytes:
    stream = mesh_fixtures._catalog_stream(
        name="authored.msh", animations=mesh_fixtures._catalog_animation("walk"), animation_count=1)
    old = b"Skin.dds".ljust(128, b"\0")
    assert stream.count(old) == 1
    return stream.replace(old, b"meshtex\\Skin.tga".ljust(128, b"\0"))


def part_with_box(part: bytes, center: tuple[float, ...], axes: tuple[float, ...], flag: int, radius: float) -> bytes:
    # Non-coordinate vector words deliberately differ, so confusing padding
    # with the second vector or flag is caught by the assertions.
    box = chunk(b"BBOX", chunk(b"BBOX", struct.pack(
        "<3fI3fIif", *center, 0x11223344, *axes, 0x55667788, flag, radius)))
    original = mesh_fixtures.mesh_fixtures._bbox()
    assert part.count(original) == 1
    return part.replace(original, box, 1)


def catalog_authored_mesh(stream: bytes) -> dict:
    record, _, _ = catalog.catalog_mesh(
        stream, asset_id="mesh:authored", name="authored", container="resources/authored.aya",
        container_sha="a" * 64, envelope="authored", offset=0, chunk_path=[])
    return record


class StoredPartBoundsTests(unittest.TestCase):
    def test_mesh_internal_name_unknown_preserves_asset_schema(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        original = mesh_fixtures._catalog_stream()
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                stream = bytearray(original)
                if malformed:
                    start = 8 + 0x24
                    stream[start:start + 300] = b"A" * 300
                    stream[start + 300:start + 304] = b"\0PTR"
                record = catalog_authored_mesh(bytes(stream))
                self.assertEqual(record["mesh"]["internalName"], None if malformed else "AuthoredMesh")
                self.assertEqual(record["mesh"]["status"], "parsed")
                jsonschema.Draft202012Validator(schema).validate({**record, catalog.GENERATED_MARKER: True})

    def test_catalog_keeps_each_part_box_and_hashes_without_exporting_payload(self) -> None:
        own = part_with_box(mesh_fixtures._catalog_part(0, name="Root", children=(1,), geometry=True),
                            (1.25, -2.5, 3.75), (0.5, 4.0, 8.0), -1, 9.0)
        # A referenced part still has its own stored box: do not use the box
        # of its resolved geometry owner or apply a hierarchy transform.
        ref = part_with_box(mesh_fixtures._catalog_part(1, name="Ref", parent=0, reference=0),
                            (-3.0, 4.5, 6.0), (2.0, 3.0, 4.0), 0, 5.0)
        stream = mesh_fixtures._catalog_stream(parts=[own, ref])
        before = hashlib.sha256(stream).hexdigest()
        record = catalog_authored_mesh(stream)
        self.assertEqual(record["mesh"]["status"], "parsed")
        first, second = record["mesh"]["hierarchy"]
        self.assertEqual(first["storedBounds"], {"center": [1.25, -2.5, 3.75],
                         "halfExtents": [0.5, 4.0, 8.0], "validFlag": -1, "radius": 9.0})
        self.assertEqual(second["storedBounds"], {"center": [-3.0, 4.5, 6.0],
                         "halfExtents": [2.0, 3.0, 4.0], "validFlag": 0, "radius": 5.0})
        for row, part in ((first, own), (second, ref)):
            self.assertEqual(row["partRecordSha256"], hashlib.sha256(part[16:332]).hexdigest())
            self.assertEqual(row["partPayloadSha256"], hashlib.sha256(part[8:]).hexdigest())
        self.assertEqual(record["sha256"], before)
        encoded = json.dumps(record, allow_nan=False)
        self.assertNotIn("authored opaque bytes", encoded)
        self.assertNotIn(str(0x11223344), encoded)
        self.assertNotIn(str(0x55667788), encoded)

    def test_nonfinite_bounds_are_null_and_do_not_break_strict_json(self) -> None:
        part = part_with_box(mesh_fixtures._catalog_part(0, geometry=True),
                             (float("nan"), float("inf"), -float("inf")),
                             (-1.25, 0.0, 2.0), 1, float("nan"))
        record = catalog_authored_mesh(mesh_fixtures._catalog_stream(parts=[part]))
        [row] = record["mesh"]["hierarchy"]
        self.assertEqual(row["storedBounds"], {"center": [None, None, None],
                         "halfExtents": [-1.25, 0.0, 2.0], "validFlag": 1, "radius": None})
        json.dumps(record, allow_nan=False)

    def test_malformed_part_box_is_not_reported_as_valid_bounds(self) -> None:
        part = mesh_fixtures._catalog_part(0, geometry=True)
        original = mesh_fixtures.mesh_fixtures._bbox()
        malformed = bytearray(original)
        struct.pack_into("<I", malformed, 12, 39)  # inner BBOX size must be 40
        self.assertEqual(part.count(original), 1)
        part = part.replace(original, bytes(malformed), 1)
        record = catalog_authored_mesh(mesh_fixtures._catalog_stream(parts=[part]))
        self.assertEqual(record["mesh"]["status"], "unparsed")
        self.assertEqual(record["mesh"]["hierarchy"], [])

    def test_schema_checks_bounds_and_hashes_without_invalidating_older_rows(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        item_schema = {"$defs": schema["$defs"], **schema["properties"]["mesh"]["properties"]["hierarchy"]["items"]}
        validator = jsonschema.Draft202012Validator(item_schema)
        self.assertTrue(validator.is_valid({"ordinal": 0}))  # earlier v1 catalog
        good = {"partRecordSha256": "a" * 64, "partPayloadSha256": "b" * 64,
                "storedBounds": {"center": [0, None, 1], "halfExtents": [2, 3, 4],
                                 "validFlag": 1, "radius": 2}}
        self.assertTrue(validator.is_valid(good))
        self.assertFalse(validator.is_valid({**good, "partRecordSha256": "bad"}))
        self.assertFalse(validator.is_valid({**good, "storedBounds": {**good["storedBounds"], "center": [0, 1]}}))
        self.assertFalse(validator.is_valid({**good, "storedBounds": {**good["storedBounds"], "validFlag": 2**31}}))


class MeshChainCatalogTests(unittest.TestCase):
    def test_animation_offsets_point_to_each_camd_record_even_if_contents_repeat(self) -> None:
        clip = mesh_fixtures._catalog_animation("Walk")
        stream = mesh_fixtures._catalog_stream(animations=clip + clip, animation_count=2)
        [camd] = [c for c in catalog.aai.parse_top_level_chunks_bounded(stream) if c.tag == "CAMD"]
        _, animations, _ = catalog.catalog_mesh(stream, asset_id="mesh:authored", name="authored",
                                                container="authored.aya", container_sha="a" * 64,
                                                envelope="aya-zlib-members(cmsh)", offset=512, chunk_path=[])
        self.assertEqual([512 + camd.offset + 8, 512 + camd.offset + 8 + 36],
                         [a["source"]["offset"] for a in animations])
        self.assertEqual([36, 36], [a["source"]["length"] for a in animations])
        self.assertEqual([hashlib.sha256(clip).hexdigest()] * 2, [a["sha256"] for a in animations])

    def test_unparsed_root_counts_are_unknown_not_zero(self) -> None:
        record, _, _ = catalog.catalog_mesh(b"not a mesh", asset_id="mesh:authored", name="authored",
                                             container="authored.aya", container_sha="a" * 64,
                                             envelope="aya-zlib-members(cmsh)", offset=0, chunk_path=[])
        mesh = record["mesh"]
        self.assertEqual("unparsed", mesh["status"])
        self.assertIsNone(record["upscale"])
        for key in ("parts", "vertices", "stripPrimitives", "triangles", "skinnedParts", "boneParts",
                    "referenceParts", "partTypes", "lodChildren", "emitters"):
            with self.subTest(key=key):
                self.assertIsNone(mesh[key])
        self.assertTrue(mesh["reason"]["falsifier"])
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        self.assertTrue(jsonschema.Draft202012Validator(schema).is_valid({**record, catalog.GENERATED_MARKER: True}))

    def test_partial_mesh_keeps_unread_emitter_and_missing_chain_counts_unknown(self) -> None:
        broken_emitter = mesh_fixtures._catalog_stream(emitters=struct.pack("<I", 335), emitter_count=1)
        missing_child = mesh_fixtures._catalog_stream(next_marker=True)
        for stream, unknown_key in ((broken_emitter, "emitters"), (missing_child, "lodChildren")):
            with self.subTest(unknown_key=unknown_key):
                record, _, _ = catalog.catalog_mesh(stream, asset_id="mesh:authored", name="authored",
                                                     container="authored.aya", container_sha="a" * 64,
                                                     envelope="aya-zlib-members(cmsh)", offset=0, chunk_path=[])
                self.assertEqual("partial", record["mesh"]["status"])
                self.assertIsNone(record["mesh"][unknown_key])
                self.assertEqual(1, record["mesh"]["parts"])

    def test_loose_and_embedded_envelopes_select_their_own_chain_shape(self) -> None:
        child = mesh_fixtures._catalog_stream(name="Child")
        loose = mesh_fixtures._catalog_stream(lod=child, next_marker=True)
        embedded = mesh_fixtures._catalog_stream(
            lod=chunk(b"PMS2", bytes(309) + child), lod_tag=b"PMSH", next_marker=True)
        for stream, envelope, expected in ((loose, "aya-zlib-members(cmsh)", "parsed"),
                                            (embedded, "lvlr-chunk(MESH/PMSH/PMS2)", "parsed"),
                                            (loose, "lvlr-chunk(MESH/PMSH/PMS2)", "partial"),
                                            (embedded, "aya-zlib-members(cmsh)", "partial"),
                                            (loose, "unspecified", "partial")):
            with self.subTest(envelope=envelope, expected=expected):
                record, _, _ = catalog.catalog_mesh(stream, asset_id="mesh:authored", name="authored",
                                                     container="authored.aya", container_sha="a" * 64,
                                                     envelope=envelope, offset=0, chunk_path=[])
                self.assertEqual(expected, record["mesh"]["status"])
                self.assertEqual(1, record["mesh"]["lodChildren"])
                self.assertEqual([1], record["mesh"]["lodChildParts"])
                [detail] = record["mesh"]["nestedMeshDetails"]
                self.assertEqual("mesh-lod" if expected == "parsed" else "unresolved-nested-mesh",
                                 detail["relationship"])
                self.assertEqual(("parsed", 1, hashlib.sha256(child).hexdigest()),
                                 (detail["status"], detail["partCount"], detail["payloadSha256"]))
                self.assertIn("runtime loading not established", detail["scope"])
                self.assertEqual(expected != "parsed", detail["reason"] is not None)

    def test_catalog_retains_an_unparsed_nested_mesh_as_unknown(self) -> None:
        child = mesh_fixtures._catalog_stream(name="Child")[:-1]
        stream = mesh_fixtures._catalog_stream(lod=child, next_marker=True)
        record, _, _ = catalog.catalog_mesh(stream, asset_id="mesh:authored", name="authored",
                                             container="authored.aya", container_sha="a" * 64,
                                             envelope="aya-zlib-members(cmsh)", offset=0, chunk_path=[])
        [detail] = record["mesh"]["nestedMeshDetails"]
        self.assertEqual([None], record["mesh"]["lodChildParts"])
        self.assertEqual(("partial", "unresolved-nested-mesh", "unparsed", None),
                         (record["mesh"]["status"], detail["relationship"], detail["status"], detail["partCount"]))
        self.assertEqual(hashlib.sha256(child).hexdigest(), detail["payloadSha256"])
        self.assertEqual("nested CMSH did not parse", detail["reason"])


def ogg_file() -> bytes:
    ident = media_fixtures.identification(channels=1, rate=44100)
    return (
        media_fixtures.page(2, 0, 0, [ident], serial=9)
        + media_fixtures.page(0, 0, 1, [media_fixtures.comment(), media_fixtures.setup_header(channels=1)], serial=9)
        + media_fixtures.page(4, 44100, 2, [b"\x01" * 16], serial=9)
    )


def bink_file() -> bytes:
    frame_body = b"\x20" * 4
    frames = 75
    table_end = 44 + 4 * (frames + 1)
    offsets = [table_end + k * len(frame_body) for k in range(frames + 1)]
    offsets[0] |= 1
    total_size = table_end + frames * len(frame_body)
    return (
        b"BIKi"
        + struct.pack("<10I", total_size - 8, frames, len(frame_body), frames, 201, 149, 25, 1, 0, 0)
        + struct.pack(f"<{len(offsets)}I", *offsets)
        + frame_body * frames
    )


# ------------------------------------------------------------------ phase 3: authored world body, ERES, SURF, SSHD
def lstr(text: str, fmt: str = "<b") -> bytes:
    return struct.pack(fmt, len(text)) + text.encode("ascii")


def script_symbol(name: str, dtype: int, value) -> bytes:
    out = lstr(name, "<i") + struct.pack("<i", dtype)
    if dtype == 3:
        out += lstr(value, "<i")
    elif dtype == 2:
        out += struct.pack("<f", value)
    elif dtype:
        out += struct.pack("<i", value)
    return out + struct.pack("<iii", 0, 0, 0)


def compiled_script(name: str) -> bytes:
    """SpawnThing("Tank", "Spawner", 1, "main"); PlayCharMessage(5, -6, 3.0) (a DWORD id stored as a signed int);
    FollowWaypoint("path a", 0);
    SetObjective(); GetThingRef("Tank 1"); one event function for "Go"."""
    symbols = [("s0", 3, "Tank"), ("s1", 3, "Spawner"), ("s2", 1, 1), ("s3", 3, "main"), ("s4", 1, 5), ("s5", 1, -6),
               ("s6", 2, 3.0), ("s7", 3, "path a"), ("s8", 1, 0), ("s9", 3, "Tank 1"), ("s10", 3, "Go")]
    push = lambda n: struct.pack("<ii", 5, n)
    call = lambda index, nargs: struct.pack("<ii", 24, index | nargs << 8)
    code = [push(0), push(1), push(2), push(3), call(3, 4), push(4), push(5), push(6), call(28, 3), push(7),
            push(8), call(0, 2), call(23, 0), push(9), call(14, 1)]
    body = struct.pack("<i", len(code)) + b"".join(code) + struct.pack("<13i", *([-1] * 13))
    body += struct.pack("<i", len(symbols)) + b"".join(script_symbol(*s) for s in symbols) + struct.pack("<i", 11)
    body += struct.pack("<iiii", 1, 0, 1, 10) + struct.pack("<ii", 0, 0)
    return lstr(name, "<i") + body + bytes(10)


def thing(oid: int, *, name: str = "", script: str = "", definition: str | None = None, extra: bytes = b"") -> bytes:
    init = struct.pack("<6f3i", 10.0, 20.0, 0.0, 0.0, 0.0, 0.0, 0, 1, -1)
    init += script.encode() + b"\0" + name.encode() + b"\0" + b"\0" + struct.pack("<ii", 1, 0)
    tail = (lstr(definition) + struct.pack("<i", -1)) if definition is not None else b""
    return struct.pack("<i", oid) + init + extra + tail


def world_body() -> bytes:
    things = [thing(8, name="Tank 1", script="main", definition="Tank"), thing(8, definition="Ghost"), thing(18),
              thing(18), thing(35, definition="Rock")]
    out = struct.pack("<H", 50) + struct.pack("<iii", 3, 0, 0) + struct.pack("<i", 1) + lstr("Paladin")
    out += struct.pack("<iii", 0, 0, 0) + struct.pack("<i", 0) + struct.pack("<i", -1)
    out += struct.pack("<i", 1) + compiled_script("main") + struct.pack("<i", -1) + struct.pack("<i", 0)
    out += struct.pack("<H", len(things)) + b"".join(things)
    out += struct.pack("<h", 0) + struct.pack("<i", 0) + struct.pack("<Hii", 0, 0, 0)
    out += struct.pack("<h", 1) + lstr("Path A") + struct.pack("<i", 3) + struct.pack("<3h", 1, 2, 0)
    out += struct.pack("<fffffiiffff", *([0.0] * 5), 1, 2, *([0.0] * 4))
    out += struct.pack("<3i", 0, 0, 0) + struct.pack("<f", 0.0)
    return out


def eres_payload() -> bytes:
    hdr = lambda tag, size=0: tag + struct.pack("<I", size)
    out = hdr(b"ENGN") + struct.pack("<i", 7)
    for _ in range(7):
        out += hdr(b"MTEX") + hdr(b"DATA") + struct.pack("<IiIhxxiii6i6i", 0, 0, 0, 3, 0, 0, 0, *([0] * 12))
    out += hdr(b"MAP ") + struct.pack("<i", 7) + hdr(b"HFLD") + hdr(b"DATA")
    hf = bytearray(0x13DC)
    struct.pack_into("<f", hf, 0x102C, 0.25)
    hf[0x1030] = 3
    hf[0x1078 + 0x18], hf[0x1078 + 0x1C], hf[0x1078 + 0x1D] = 2, 1, 4
    out += bytes(hf) + hdr(b"HGTS") + struct.pack("<h", 9) + bytes(64 * 64 * 81 * 2 - 2)
    out += hdr(b"MIXR") + (hdr(b"SLOT") + hdr(b"DATA") + bytes(0x14)) * 0x1000 + hdr(b"MMAP") + bytes(0x40000)
    return out


def surf_payload() -> bytes:
    return b"SURF" + struct.pack("<Ii", 0, 1) + b"STRP" + struct.pack("<Ii", 0, 1) + bytes(2 * 3 * 12)


def sshd_payload() -> bytes:
    hdr = lambda tag: tag + struct.pack("<I", 0)
    return (hdr(b"SHDS") + hdr(b"DATA") + struct.pack("<i", 1) + hdr(b"LIST") + hdr(b"SHAD")
            + struct.pack("<6i", 0, 0, 1, 1, 1, 9) + hdr(b"SMAP") + struct.pack("<5i", 0, 0, 1, 1, 1) + hdr(b"CELL")
            + struct.pack("<i", 1) + bytes(0x200))


def world_archive() -> bytes:
    wrld = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", world_body())
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + named_mesh_record("authored.msh")
               + text_record("cubes\\cube02_cent.tga", requested=0, levels=1)
               + text_record("mixers\\detail01.tga", requested=0, levels=-1)
               + text_record("hud\\speaker0.tga", requested=0, levels=1)
               + chunk(b"ERES", eres_payload()) + chunk(b"SURF", surf_payload()) + chunk(b"SSHD", sshd_payload())
               + chunk(b"LNDS", b"") + chunk(b"WRES", chunk(b"WRLD", wrld)))


def authored_install(root: Path) -> None:
    files = {
        "data/resources/dxtntextures/meshtex%skin.tga(0)A1R5G5B5.aya": aya(dds_dxt1_4x4()),
        "data/resources/dxtntextures/unused.tga(0)A1R5G5B5.aya": aya(dds_dxt1_4x4()),
        "data/resources/meshes/m_authored.msh.aya": aya(mesh_stream()),
        "data/resources/100_res_PC.aya": aya(
            chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
            + chunk(b"AYAD", bytes(24)) + text_record("meshtex\\skin.tga") + named_mesh_record("authored.msh")
            + text_record("Particle\\spark.tga", requested=2, levels=1) + imposter_chunk()),
        "data/resources/goodie_03_res_PC.aya": goodie_archive(),
        "data/resources/dxtntextures/goodies%art.tga(0)A1R5G5B5.aya": aya(dds_dxt1_4x4()),
        "data/resources/dxtntextures/Particle%spark.tga(0)A1R5G5B5.aya": aya(dds_dxt1_4x4()),
        "data/resources/dxtntextures/Imposters_100(0)A1R5G5B5.aya": aya(dds_dxt1_4x4()),
        "data/ParticleSets/MainSet.par": PARTICLES.encode("latin-1"),
        "data/sounds/english/MessageBox/hello.ogg": ogg_file(),
        "data/video/briefings/PC_100_exact.vid": bink_file(),
        "data/MissionScripts/level100/main.msl": b"// authored\n",
        "data/MissionScripts/level200/main.msl": b"// authored\n",
        "data/resources/200_res_PC.aya": world_archive(),
        "data/default physics.dat": mesh_fixtures._physics_fixture(
            (1, "Tank", {8: struct.pack("<I", 3), 9: b"authored.msh\0"}), (8, "Rock", {2: b"authored.msh\0"})),
        "BEA.exe": b"authored stand-in, never executed\n",
    }
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def catalogue_with_imposter(replacement: bytes) -> dict:
    """Replace only the authored install's imposter set, preserving other lookup evidence."""
    with tempfile.TemporaryDirectory() as temp:
        game = Path(temp)
        authored_install(game)
        archive = game / "data/resources/100_res_PC.aya"
        raw = catalog.aai.inflate_aya_bytes(archive.read_bytes())
        original = imposter_chunk()
        assert raw.count(original) == 1
        archive.write_bytes(aya(raw.replace(original, replacement, 1)))
        return catalog.build_catalog(game)


class AuthoredInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as decomp_temp:
            game = Path(temp)
            authored_install(game)
            decomp = Path(decomp_temp)
            (decomp / "src").mkdir(parents=True)
            (decomp / "src" / "Hud.cpp").write_text(
                'void CHud::Init()\t// FUNCTION: 0x00401000\n{\n'
                '\tmTex = CDXTexture::FindTexture("Particle\\\\spark.tga", 2, 0, 1, 1, 1);\n'
                '\tmMesh = CMesh::GetMesh("authored.msh");\n}\n', encoding="latin-1")
            cls.catalog = catalog.build_catalog(game, decomp)
        cls.coverage = catalog.build_coverage(cls.catalog)
        cls.assets = {asset["id"]: asset for asset in cls.catalog["assets"]}

    def relation(self, asset_id: str, rtype: str) -> list[dict]:
        return [r for r in self.assets[asset_id]["relationships"] if r["type"] == rtype]

    def test_survey_classifies_every_file(self) -> None:
        survey = self.catalog["survey"]
        self.assertEqual(survey["unclassified"], [])
        counts = {f["family"]: f["files"] for f in survey["families"]}
        self.assertEqual(counts["dds-texture-dxtn"], 5)
        self.assertEqual(counts["mission-script-msl"], 2)
        self.assertEqual(counts["executable-code"], 1)

    def test_embedded_mesh_offset_comes_from_wrappers_not_a_duplicate_header(self) -> None:
        # The first 380 bytes also occur across the 309-byte resource header
        # and real CMSH. A byte search returns the decoy, not the framed body.
        leaf = mesh_fixtures._catalog_stream(name="Child")
        root = bytearray(mesh_fixtures._catalog_stream(
            name="", lod=chunk(b"PMS2", bytes(309) + leaf), lod_tag=b"PMSH", next_marker=True))
        root[48] = 1
        root[308:380] = root[:72]
        stream = bytes(root)
        prefix = b"\0" + stream[:308]
        payload = chunk(b"PMSH", chunk(b"PMS2", prefix + stream))
        self.assertEqual(17, payload.find(stream[:380]))
        self.assertEqual((stream, 325), catalog.meshcensus._direct_embedded_cmsh_with_offset(payload))
        intro = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                 + chunk(b"AYAD", bytes(24)))
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            archive = game / "data/resources/100_res_PC.aya"
            source = aya(intro + chunk(b"MESH", payload))
            archive.write_bytes(source)
            data = catalog.build_catalog(game)
            self.assertEqual(source, archive.read_bytes())
        [record] = [a for a in data["assets"] if a["id"] == "mesh:embedded:data/resources/100_res_pc.aya#3"]
        expected_offset = len(intro) + 8 + 325
        self.assertEqual(expected_offset, record["source"]["offset"])
        self.assertEqual(hashlib.sha256(stream).hexdigest(), record["sha256"])
        row, _ = catalog.meshcensus.mesh_record_from_stream(
            stream, source_path="data/resources/100_res_pc.aya", archive_sha256=hashlib.sha256(source).hexdigest(),
            payload_offset=expected_offset, chunk_path=(3,), source_context="embedded-mesh")
        edge = row["modelMetadata"]["lodChildren"][0]
        self.assertEqual(expected_offset + len(stream) - len(leaf), edge["model"]["identity"]["payloadOffset"])

    def test_text_record_resolves_to_its_loose_dds_by_the_loader_path_rule(self) -> None:
        [desc] = [a for a in self.catalog["assets"] if a["type"] == "texture-descriptor"
                  and a["name"] == "meshtex\\skin.tga"]
        [pixels] = [r for r in desc["relationships"] if r["type"] == "pixels-from"]
        self.assertEqual(pixels["status"], "resolved")
        self.assertEqual(pixels["target"], "texture:data/resources/dxtntextures/meshtex%skin.tga(0)a1r5g5b5.aya")
        self.assertIn("LoadFrame", pixels["evidence"][0]["source"])

    def test_named_mesh_record_resolves_to_the_loose_mesh(self) -> None:
        [loads] = self.relation("archive:data/resources/100_res_pc.aya", "loads-mesh")
        self.assertEqual((loads["status"], loads["target"]),
                         ("resolved", "mesh:data/resources/meshes/m_authored.msh.aya"))

    def test_mesh_slot_resolves_case_insensitively_to_the_archive_texture(self) -> None:
        [uses] = self.relation("mesh:data/resources/meshes/m_authored.msh.aya", "uses-texture")
        self.assertEqual(uses["status"], "resolved")
        self.assertTrue(uses["target"].startswith("texture-descriptor:meshtex\\skin.tga:"))
        texture = self.assets["texture:data/resources/dxtntextures/meshtex%skin.tga(0)a1r5g5b5.aya"]
        self.assertEqual(texture["referencedBy"], ["mesh:data/resources/meshes/m_authored.msh.aya"])
        unused = self.assets["texture:data/resources/dxtntextures/unused.tga(0)a1r5g5b5.aya"]
        self.assertNotIn("referencedBy", unused)
        self.assertEqual(unused["upscale"]["tiling"]["status"], "no-mesh-evidence")

    def test_animation_belongs_to_its_mesh(self) -> None:
        [anim] = [a for a in self.catalog["assets"] if a["type"] == "animation"]
        self.assertEqual(anim["name"], "walk")
        self.assertEqual((anim["animation"]["startFrame"], anim["animation"]["lastFrame"]), (10, 20))
        self.assertEqual(anim["relationships"][0]["target"], "mesh:data/resources/meshes/m_authored.msh.aya")

    def test_audio_and_video_headers(self) -> None:
        audio = self.assets["audio:data/sounds/english/messagebox/hello.ogg"]["audio"]
        self.assertEqual((audio["channels"], audio["sampleRate"], audio["seconds"], audio["languageLane"]),
                         (1, 44100, 1.0, "english"))
        video = self.assets["video:data/video/briefings/pc_100_exact.vid"]
        self.assertEqual(video["video"]["seconds"], 3.0)
        self.assertEqual(video["relationships"][0]["target"], "level:100")

    def test_no_relationship_targets_an_absent_id(self) -> None:
        self.assertEqual(catalog.dangling_targets(self.catalog["assets"]), [])
        broken = [{"id": "a", "relationships": [{"target": "mesh:missing"}, {"target": None, "targets": ["a"]}]}]
        self.assertEqual(catalog.dangling_targets(broken), ["mesh:missing"])

    def test_every_relationship_carries_evidence(self) -> None:
        for asset in self.catalog["assets"]:
            for rel in asset["relationships"]:
                self.assertTrue(rel["evidence"], f"{asset['id']} {rel['type']}")
                for ev in rel["evidence"]:
                    self.assertIn(ev["kind"], ("loader-code", "data"))

    def test_records_match_the_published_schema(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for asset in self.catalog["assets"]:
            errors = sorted(validator.iter_errors({**asset, catalog.GENERATED_MARKER: True}), key=str)
            self.assertEqual(errors, [], asset["id"])

    def test_coverage_counts(self) -> None:
        self.assertEqual(self.coverage["sourceFileCoverage"]["status"], "counted")
        self.assertEqual(self.coverage["assetsByType"]["texture"], 5)
        self.assertEqual(self.coverage["textureFilesReferencedByADescriptor"], 4)
        self.assertEqual(self.coverage["textureFilesNotLoaded"],
                         ["data/resources/dxtntextures/unused.tga(0)A1R5G5B5.aya"])

    def test_imposter_texture_links_its_mesh_by_resource_id(self) -> None:
        [desc] = [a for a in self.catalog["assets"] if a["type"] == "texture-descriptor" and a["name"] == "Imposters_100"]
        [imp] = [r for r in desc["relationships"] if r["type"] == "imposter-of-mesh"]
        self.assertEqual((imp["status"], imp["target"]), ("resolved", "mesh:data/resources/meshes/m_authored.msh.aya"))
        self.assertEqual(desc["textureDescriptor"]["occurrences"][0]["via"], "IMPS")

    def test_imposter_has_its_own_identity_and_resolved_mesh_atlas_links(self) -> None:
        [imposter] = [a for a in self.catalog["assets"] if a["type"] == "imposter"]
        self.assertTrue(imposter["id"].startswith("imposter:data/resources/100_res_pc.aya#"))
        self.assertEqual(imposter["name"], "authored.msh")
        self.assertEqual(imposter["imposter"]["status"], "partial")
        views = imposter["imposter"]["viewMetadata"]
        self.assertEqual((views["status"], views["countByLength"], len(views["views"])), ("parsed", 6, 6))
        self.assertEqual((views["views"][0]["right"], views["views"][0]["height"]), (.5, 4))
        mesh, = self.relation(imposter["id"], "imposter-of-mesh")
        atlas, = self.relation(imposter["id"], "uses-texture")
        owner, = self.relation(imposter["id"], "loaded-by-archive")
        self.assertEqual(mesh["target"], "mesh:data/resources/meshes/m_authored.msh.aya")
        self.assertEqual(self.assets[atlas["target"]]["name"], "Imposters_100")
        self.assertEqual(atlas["role"], "imposter-atlas")
        [forward] = self.relation(owner["target"], "has-imposter")
        self.assertEqual(forward["target"], imposter["id"])
        self.assertTrue(all(r["status"] == "resolved" for r in (mesh, atlas, owner, forward)))

    def test_imposter_coordinates_and_hash_bind_the_owning_record(self) -> None:
        [imposter] = [a for a in self.catalog["assets"] if a["type"] == "imposter"]
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            packed = (game / imposter["source"]["container"]).read_bytes()
        raw = catalog.aai.inflate_aya_bytes(packed)
        source = imposter["source"]
        self.assertEqual(hashlib.sha256(packed).hexdigest(), source["containerSha256"])
        framed = raw[source["offset"]:source["offset"] + source["length"]]
        self.assertEqual(framed[:4], b"IMPT")
        self.assertEqual(hashlib.sha256(framed).hexdigest(), imposter["sha256"])
        self.assertEqual(len(framed), struct.unpack_from("<I", framed, 4)[0] + 8)
        for field in imposter["imposter"]["uninterpreted"]:
            self.assertGreaterEqual(field["offset"], source["offset"])
            self.assertLessEqual(field["offset"] + field["length"], source["offset"] + source["length"])

    def test_imposter_schema_refuses_invalid_view_fields_and_missing_identity(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text())
        validator = jsonschema.Draft202012Validator(schema)
        [imposter] = [a for a in self.catalog["assets"] if a["type"] == "imposter"]
        good = {**imposter, catalog.GENERATED_MARKER: True}
        self.assertTrue(validator.is_valid(good))
        for name, value in [("width", 0), ("height", -1), ("right", 2), ("left", -.5)]:
            bad = json.loads(json.dumps(good))
            bad["imposter"]["viewMetadata"]["views"][0][name] = value
            self.assertFalse(validator.is_valid(bad))
        bad = json.loads(json.dumps(good))
        del bad["imposter"]["labelStatus"]
        self.assertFalse(validator.is_valid(bad))
        bad = json.loads(json.dumps(good))
        del bad["imposter"]
        self.assertFalse(validator.is_valid(bad))

    def test_imposter_atlas_link_ignores_parseable_texture_inside_opaque_data(self) -> None:
        original = imposter_chunk()
        # Replace the first DATA chunk, retaining the real framed BTXT sibling.
        body = chunk(b"DATA", text_record("decoy.tga")) + original[32:]
        data = catalogue_with_imposter(chunk(b"IMPS", chunk(b"IMPS", body)))
        by_id = {a["id"]: a for a in data["assets"]}
        [item] = [a for a in data["assets"] if a["type"] == "imposter"]
        [atlas] = [r for r in item["relationships"] if r["type"] == "uses-texture"]
        self.assertEqual(by_id[atlas["target"]]["name"], "Imposters_100")
        [decoy] = [a for a in data["assets"] if a["type"] == "texture-descriptor" and a["name"] == "decoy.tga"]
        self.assertFalse([r for r in decoy["relationships"] if r["type"] == "imposter-of-mesh"])

    def test_imposter_mesh_link_never_guesses_from_the_display_label(self) -> None:
        replacement = bytearray(imposter_chunk())
        struct.pack_into("<i", replacement, replacement.index(b"IMSH") + 8, 999)
        data = catalogue_with_imposter(bytes(replacement))
        [item] = [a for a in data["assets"] if a["type"] == "imposter"]
        [mesh] = [r for r in item["relationships"] if r["type"] == "imposter-of-mesh"]
        self.assertEqual(item["name"], "authored.msh")
        self.assertEqual((mesh["status"], mesh["target"]), ("unresolved", None))
        self.assertEqual(catalog.dangling_targets(data["assets"]), [])

    def test_imposter_duplicate_mesh_id_is_unresolved_even_if_only_one_file_exists(self) -> None:
        for second_file_exists in (False, True):
            with self.subTest(second_file_exists=second_file_exists), tempfile.TemporaryDirectory() as temp:
                game = Path(temp)
                authored_install(game)
                if second_file_exists:
                    (game / "data/resources/meshes/m_other.msh.aya").write_bytes(aya(mesh_stream()))
                path = game / "data/resources/100_res_PC.aya"
                raw = catalog.aai.inflate_aya_bytes(path.read_bytes())
                path.write_bytes(aya(raw + named_mesh_record("other.msh")))
                data = catalog.build_catalog(game)
            links = [r for a in data["assets"] for r in a["relationships"] if r["type"] == "imposter-of-mesh"]
            self.assertEqual(len(links), 2)  # individual imposter and the existing atlas edge
            self.assertTrue(all((r["status"], r["target"]) == ("unresolved", None) for r in links))
            self.assertTrue(all("duplicated" in r["evidence"][0]["rule"] for r in links))

    def test_imposter_same_mesh_id_in_different_archives_resolves_locally(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/resources/meshes/m_other.msh.aya").write_bytes(aya(mesh_stream()))
            (game / "data/resources/101_res_PC.aya").write_bytes(resource_archive(
                named_mesh_record("other.msh"), imposter_chunk()))
            data = catalog.build_catalog(game)
        imposters = [a for a in data["assets"] if a["type"] == "imposter"]
        self.assertEqual(len(imposters), 2)
        targets = {}
        for item in imposters:
            [link] = [r for r in item["relationships"] if r["type"] == "imposter-of-mesh"]
            self.assertEqual(link["status"], "resolved")
            targets[item["source"]["container"]] = link["target"]
        self.assertEqual(targets, {
            "data/resources/100_res_PC.aya": "mesh:data/resources/meshes/m_authored.msh.aya",
            "data/resources/101_res_PC.aya": "mesh:data/resources/meshes/m_other.msh.aya"})

    def test_imposter_bad_views_keep_identity_without_claiming_usable_rectangles(self) -> None:
        replacement = bytearray(imposter_chunk())
        struct.pack_into("<f", replacement, replacement.index(b"VIEW") + 8, float("nan"))
        data = catalogue_with_imposter(bytes(replacement))
        [item] = [a for a in data["assets"] if a["type"] == "imposter"]
        self.assertEqual(item["imposter"]["viewMetadata"]["status"], "unparsed")
        self.assertEqual(item["imposter"]["viewMetadata"]["views"], [])
        self.assertEqual(item["imposter"]["meshResourceId"], 7)
        self.assertIn("VIEW", [s["field"] for s in item["imposter"]["uninterpreted"]])
        json.dumps(data, allow_nan=False)

    def test_imposter_unknown_label_is_not_an_empty_known_name(self) -> None:
        replacement = bytearray(imposter_chunk())
        start = replacement.index(b"CIMP") + 12
        replacement[start:start + 64] = b"X" * 64
        data = catalogue_with_imposter(bytes(replacement))
        [item] = [a for a in data["assets"] if a["type"] == "imposter"]
        self.assertEqual(item["name"], "")
        self.assertIsNone(item["imposter"]["storedLabel"])
        self.assertEqual(item["imposter"]["labelStatus"], "unterminated")

    def test_goodie_image_shows_its_texture(self) -> None:
        goodie = self.assets["goodie:003"]
        self.assertEqual(goodie["goodie"]["goodieType"], "image")
        [shows] = self.relation("goodie:003", "shows-texture")
        desc = self.assets[shows["target"]]
        self.assertEqual(desc["name"], "goodies\\art.tga")
        self.assertIn(3, desc["usage"]["goodies"])

    def test_particle_texture_uses_blend_mode_plus_one_format(self) -> None:
        [effect] = [a for a in self.catalog["assets"] if a["type"] == "effect"]
        [uses] = effect["relationships"]
        self.assertEqual((uses["status"], uses["requestedFormat"], uses["targetName"]),
                         ("resolved", 2, "Particle\\spark.tga"))

    def test_code_literals_name_textures_and_meshes(self) -> None:
        refs = self.catalog["codeReferences"]
        self.assertEqual((refs["textureSites"], refs["meshSites"], refs["unresolvedTextureNames"]), (1, 1, []))
        mesh = self.assets["mesh:data/resources/meshes/m_authored.msh.aya"]
        self.assertEqual(mesh["usage"]["codeSites"], 1)
        [code] = [r for r in mesh["relationships"] if r["type"] == "named-by-code"]
        self.assertTrue(code["evidence"][0]["source"].endswith("src/Hud.cpp:4 CHud::Init @0x00401000"))

    # ---------------------------------------------------------------------------------------------- phase 3
    def test_world_things_take_loadworld_slots_and_split_into_placements_and_markers(self) -> None:
        placements = {a["name"]: a for a in self.catalog["assets"] if a["type"] == "placement"
                      and a["placement"]["level"] == 200}
        self.assertEqual(set(placements), {"Tank 1", "Ghost", "Rock"})
        self.assertEqual(placements["Tank 1"]["placement"]["slot"], 0)
        self.assertIsNone(placements["Ghost"]["placement"]["slot"])  # GetUnitData fails: no things[] slot
        self.assertEqual(placements["Rock"]["placement"]["slot"], 3)
        [inst] = [r for r in placements["Tank 1"]["relationships"] if r["type"] == "instance-of"]
        self.assertEqual((inst["status"], inst["target"]), ("resolved", "definition:unit:tank"))
        [ghost] = [r for r in placements["Ghost"]["relationships"] if r["type"] == "instance-of"]
        self.assertEqual((ghost["status"], ghost["target"], ghost["targetName"]), ("unresolved", None, "Ghost"))
        markers = [a for a in self.catalog["assets"] if a["type"] == "marker"]
        self.assertEqual([m["marker"]["kind"] for m in markers], ["waypoint", "waypoint"])
        self.assertEqual([m["marker"]["slot"] for m in markers], [1, 2])

    def test_waypoint_path_keeps_only_waypoint_members_in_order(self) -> None:
        [path] = [a for a in self.catalog["assets"] if a["type"] == "waypoint-path"]
        self.assertEqual(path["name"], "Path A")
        self.assertEqual((path["waypointPath"]["members"], path["waypointPath"]["ignoredByLoader"]), (3, 1))
        members = [r for r in path["relationships"] if r["type"] == "path-member"]
        offsets = [self.assets[r["target"]]["source"]["offset"] for r in members]
        self.assertEqual([r["order"] for r in members], [0, 1])
        self.assertEqual(offsets, sorted(offsets))

    def test_compiled_script_literal_arguments_link_units_paths_scripts_and_things(self) -> None:
        sc = self.assets["script-code:200:rlwd#0"]
        code = sc["scriptCode"]
        self.assertEqual(code["units"], ["Tank"])
        self.assertEqual(code["textIds"], [5, 2**32 - 6])
        self.assertEqual(code["waypointPaths"], ["path a"])
        self.assertEqual([o["native"] for o in code["objectives"]], ["SetObjective"])
        self.assertEqual(code["handledEvents"], ["Go"])
        rel = {r["type"]: r for r in sc["relationships"]}
        self.assertEqual((rel["spawns-unit"]["status"], rel["spawns-unit"]["target"]), ("resolved", "definition:unit:tank"))
        self.assertEqual((rel["sets-script"]["status"], rel["sets-script"]["target"]),
                         ("resolved", "script-code:200:rlwd#0"))
        self.assertEqual((rel["follows-path"]["status"], rel["follows-path"]["target"]),
                         ("resolved", "waypoint-path:200:rlwd#0"))  # _stricmp: "path a" finds "Path A"
        self.assertEqual(rel["names-thing"]["status"], "resolved")  # on WORLD.mNamedThings: tools/named_things.py
        self.assertEqual(self.assets[rel["names-thing"]["target"]]["name"], "Tank 1")
        self.assertEqual(rel["names-thing"]["natives"], ["GetThingRef"])
        tank = self.assets[rel["names-thing"]["target"]]["placement"]["namedThing"]
        # Tank's behaviour (UB_GROUND_UNIT) has a squad: LoadWorld makes a squad of one and the member takes the name
        self.assertEqual((tank["object"], tank["joins"], tank["foundByName"]), ("squad-member", 1, "found"))
        self.assertEqual((rel["compiled-from"]["status"], rel["compiled-from"]["target"]),
                         ("name-match", "script:data/missionscripts/level200/main.msl"))
        texts = [r for r in sc["relationships"] if r["type"] == "uses-text"]
        self.assertEqual(sorted((r["textId"], r["role"], r["status"]) for r in texts),
                         [(5, "text-speaker", "unresolved"), (2**32 - 6, "text", "unresolved")])  # no english.dat here

    def test_placement_runs_its_compiled_script_and_the_msl_lists_its_contents(self) -> None:
        [tank] = [a for a in self.catalog["assets"] if a["type"] == "placement" and a["name"] == "Tank 1"]
        [runs] = [r for r in tank["relationships"] if r["type"] == "runs-script"]
        self.assertEqual((runs["status"], runs["target"]), ("resolved", "script-code:200:rlwd#0"))
        msl = self.assets["script:data/missionscripts/level200/main.msl"]
        self.assertEqual([r["target"] for r in msl["relationships"] if r["type"] == "compiled-as"],
                         ["script-code:200:rlwd#0"])
        self.assertEqual(msl["file"]["compiled"]["units"], ["Tank"])
        self.assertEqual(msl["file"]["compiled"]["objectiveNatives"], ["SetObjective"])

    def test_level_payloads_decode_in_loader_order(self) -> None:
        decoded = {a["payload"]["tag"]: a["payload"] for a in self.catalog["assets"] if a["type"] == "level-payload"
                   and a["source"]["container"] == "data/resources/200_res_PC.aya"}
        self.assertEqual(decoded["ERES"]["decoded"]["status"], "decoded")
        self.assertEqual(decoded["SURF"]["decoded"]["strips"], 1)
        self.assertEqual(decoded["SURF"]["decoded"]["vertices"], 6)
        self.assertEqual((decoded["SSHD"]["decoded"]["shadows"], decoded["SSHD"]["decoded"]["cells"]), (1, 1))
        self.assertEqual(decoded["LNDS"]["decoded"]["status"], "skipped-by-pc-loader")
        terrain = self.assets["level:200"]["level"]["terrain"]
        hf = terrain["heightField"]
        self.assertEqual((hf["skyCube"], hf["mixerSet"], hf["detailMixer"], hf["water"]), (2, 3, 1, 4))
        self.assertEqual((hf["sampleCount"], hf["sampleMax"], hf["heightScale"]), (64 * 64 * 81, 9, 0.25))
        self.assertEqual(terrain["mapNumber"], 7)
        self.assertFalse(terrain["mixerTextureFiles"]["readFromDisk"])  # ERES already holds mixer set 3
        self.assertEqual(terrain["mixerTextureFiles"]["names"][0], "data\\textures\\mixers\\grass03.tga")
        self.assertEqual(self.assets["level:200"]["level"]["worlds"]["RLWD"]["thingsByKind"],
                         {"feature": 1, "unit": 2, "waypoint": 2})

    def test_sprintf_built_texture_names_resolve_by_the_format_rule(self) -> None:
        rules = {(r["role"], r["targetName"]): r for r in self.assets["level:200"]["relationships"]
                 if r["type"] == "texture-by-rule"}
        self.assertEqual(len(rules), 8)  # five sky-cube faces, reflection, caustic, detail
        self.assertEqual(rules[("sky-cube", "cubes\\cube02_cent.tga")]["status"], "resolved")
        self.assertEqual(rules[("sky-cube", "cubes\\cube02_up.tga")]["status"], "unresolved")
        self.assertEqual(rules[("terrain-detail", "mixers\\detail01.tga")]["status"], "resolved")
        self.assertEqual(rules[("water", "mixers\\reflection04.tga")]["status"], "unresolved")
        [speaker] = [a for a in self.catalog["assets"] if a["type"] == "texture-descriptor"
                     and a["name"] == "hud\\speaker0.tga"]
        [named] = [r for r in speaker["relationships"] if r["type"] == "named-by-code"]
        self.assertEqual((named["status"], named["role"]), ("code-rule", "hud-speaker"))
        self.assertIn("Hud.cpp", named["evidence"][0]["source"])

    def test_world_body_decoder_refuses_unread_bytes_and_unknown_things(self) -> None:
        physics = {"units": {"Tank"}, "features": {"Rock"}, "hazards": set(), "squadless": set()}
        self.assertEqual(len(worlddec.parse_world_body(world_body(), physics, base=False)["things"]), 5)
        with self.assertRaises(worlddec.DecodeError):
            worlddec.parse_world_body(world_body() + b"\0", physics, base=False)
        broken = world_body().replace(struct.pack("<i", 18), struct.pack("<i", 33), 1)  # a wall: SpawnThing NULL
        with self.assertRaises(worlddec.DecodeError):
            worlddec.parse_world_body(broken, physics, base=False)

    def test_object_code_reader_agrees_with_the_independent_record_inspector(self) -> None:
        record = compiled_script("main")
        code_bytes = record[8:-10]  # past the counted name, before LoadScripts' 10-byte pad
        reader = worlddec.Reader(code_bytes)
        code = worlddec.read_object_code(reader)
        self.assertEqual(reader.pos, len(code_bytes))
        sha = hashlib.sha256(code_bytes).hexdigest()
        report = inspector.inspect_script(code_bytes, source_sha256=sha, record_sha256=sha)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["declaredInstructionCount"], len(code["instructions"]))
        self.assertEqual(len(report["symbols"]), len(code["symbols"]))
        self.assertEqual(len(report["eventFunctions"]), len(code["eventFunctions"]))


# ------------------------------------------------------------------------------------- the named-things registry
def registry_archive() -> bytes:
    """Level 201 on base world 10. The base world names a depot twice (the second dies on world 400) and a gun; the
    real world a gun, a film, a waypoint and a cutscene that follows the gun. Finder looks each up by name; Namer
    names its own thing at run time."""
    base = named.body([named.unit("Gun Turret", "Depot"), named.unit("Gun Turret", "Gun"),
                       named.unit("Gun Turret", "Depot", dies_on=400)])
    finder = named.script("Finder", [("GetThingRef", ["Depot"]), ("GetThingRef", ["Gun"]), ("PlayCutscene", ["Film"]),
                                     ("PlayCutscene", ["Gun"]), ("GetThingRef", ["Way"]), ("GetThingRef", ["Later"]),
                                     ("Teleport", ["Nobody"]), ("GetThingRef", [None]), ("Teleport", [[1.0, 2.0, 3.0]])])
    namer = named.script("Namer", [("SetName", ["Later"])])
    chase = {"oid": 26, "init": named.init("Chase", cutscene={"file": "chase", "linkTo": "Gun"})}
    real = named.body([named.unit("Gun Turret", "Gun"), named.marker(26, "Film"), named.marker(18, "Way"),
                       named.marker(27, script="Finder"), named.marker(27, script="Namer"), chase],
                      scripts=(finder, namer), base_level=10)
    wrld = chunk(b"WDAT", struct.pack("<ii", 10, 201)) + chunk(b"BSWD", base) + chunk(b"RLWD", real)
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + chunk(b"WRES", chunk(b"WRLD", wrld)))


def broken_base_archive() -> bytes:
    """Level 202 on base world 10 whose base world has a byte too many: the real world's lookup is marked incomplete."""
    base = named.body([named.unit("Gun Turret", "Depot")]) + b"\0"
    real = named.body([named.marker(27, script="Finder")],
                      scripts=(named.script("Finder", [("GetThingRef", ["Depot"])]),), base_level=10)
    wrld = chunk(b"WDAT", struct.pack("<ii", 10, 202)) + chunk(b"BSWD", base) + chunk(b"RLWD", real)
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + chunk(b"WRES", chunk(b"WRLD", wrld)))


def missing_base_archive() -> bytes:
    """WDAT requires a base body which is absent; the partial lookup must not assert an answer."""
    real = named.body([named.unit("Gun Turret", "Gun"), named.marker(27, script="Finder")],
                      scripts=(named.script("Finder", [("GetThingRef", ["Gun"]), ("GetThingRef", ["Depot"])]),),
                      base_level=10)
    wrld = chunk(b"WDAT", struct.pack("<ii", 10, 203)) + chunk(b"RLWD", real)
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + chunk(b"WRES", chunk(b"WRLD", wrld)))


def misordered_worlds_archive() -> bytes:
    real = named.body([named.unit("Gun Turret", "Gun"), named.marker(27, script="Finder")],
                      scripts=(named.script("Finder", [("GetThingRef", ["Gun"])]),), base_level=10)
    base = named.body([named.unit("Gun Turret", "Gun")])
    wrld = chunk(b"WDAT", struct.pack("<ii", 10, 204)) + chunk(b"RLWD", real) + chunk(b"BSWD", base)
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
               + chunk(b"AYAD", bytes(24)) + chunk(b"WRES", chunk(b"WRLD", wrld)))


class NamedThingsCatalogueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/resources/201_res_PC.aya").write_bytes(registry_archive())
            (game / "data/resources/202_res_PC.aya").write_bytes(broken_base_archive())
            (game / "data/resources/203_res_PC.aya").write_bytes(missing_base_archive())
            (game / "data/resources/204_res_PC.aya").write_bytes(misordered_worlds_archive())
            (game / "data/default physics.dat").write_bytes(mesh_fixtures._physics_fixture(
                (1, "Tank", {8: struct.pack("<I", 3), 9: b"authored.msh\0"}),
                (1, "Gun Turret", {8: struct.pack("<I", 5), 9: b"authored.msh\0"}),  # UB_TURRET: no squad
                (8, "Rock", {2: b"authored.msh\0"})))
            cls.catalog = catalog.build_catalog(game)
        cls.assets = {asset["id"]: asset for asset in cls.catalog["assets"]}
        cls.things = {(a[a["type"]]["world"], a[a["type"]]["ordinal"]): a for a in cls.catalog["assets"]
                      if a["type"] in ("placement", "marker") and a[a["type"]]["level"] == 201}

    def lookups(self) -> dict:
        return {r["targetName"]: r for r in self.assets["script-code:201:rlwd#0"]["relationships"]
                if r["type"] == "names-thing"}

    def test_a_name_finds_the_most_recent_real_world_thing_and_shadows_the_base_ones(self) -> None:
        gun = self.lookups()["Gun"]
        self.assertEqual((gun["status"], gun["target"]), ("resolved", self.things[("RLWD", 0)]["id"]))
        self.assertEqual(gun["shadowed"], [self.things[("BSWD", 1)]["id"]])
        self.assertEqual((gun["natives"], gun["isCutscene"]), (["GetThingRef", "PlayCutscene"], False))
        self.assertIn("FindThingByName", gun["evidence"][0]["source"])

    def test_a_name_only_the_base_world_has_depends_on_the_career(self) -> None:
        depot = self.lookups()["Depot"]
        latest, earlier = self.things[("BSWD", 2)]["id"], self.things[("BSWD", 0)]["id"]
        self.assertEqual((depot["status"], depot["target"], depot["candidates"]),
                         ("career-dependent", latest, [latest, earlier]))
        self.assertIn("DoesBaseThingExist", depot["evidence"][-1]["source"])

    def test_a_waypoint_name_finds_nothing_and_a_set_name_is_a_runtime_name(self) -> None:
        rows = self.lookups()
        self.assertEqual((rows["Way"]["status"], rows["Way"]["target"]), ("unresolved", None))
        self.assertEqual((rows["Nobody"]["status"], rows["Nobody"]["natives"]), ("unresolved", ["Teleport"]))
        later = rows["Later"]
        self.assertEqual((later["status"], later["target"]), ("runtime-name", None))
        self.assertEqual(later["setBy"], [{"script": "script-code:201:rlwd#1", "pc": 1}])
        self.assertEqual((rows["Film"]["status"], rows["Film"]["isCutscene"]), ("resolved", True))
        # neither the variable nor the position Teleport also takes is a name
        self.assertEqual(sorted(rows), ["Depot", "Film", "Gun", "Later", "Nobody", "Way"])

    def test_each_named_record_says_whether_its_name_finds_it(self) -> None:
        found = {key: (a.get("placement") or a.get("marker"))["namedThing"] for key, a in self.things.items()
                 if "namedThing" in (a.get("placement") or a.get("marker"))}
        self.assertEqual({key: row["foundByName"] for key, row in found.items()},
                         {("BSWD", 0): "found-if-later-not-kept", ("BSWD", 1): "shadowed", ("BSWD", 2): "found-if-kept",
                          ("RLWD", 0): "found", ("RLWD", 1): "found", ("RLWD", 2): "not-joined", ("RLWD", 5): "found"})
        self.assertEqual(found[("BSWD", 2)]["keep"], {"careerBit": 2, "careerBitInRange": True, "diesOn": 400})
        self.assertEqual(found[("RLWD", 2)]["reason"], "not-a-complex-thing")
        self.assertNotIn("keep", found[("RLWD", 0)])

    def test_the_level_lists_the_registry_in_joining_order(self) -> None:
        reg = self.assets["level:201"]["level"]["namedThings"]
        self.assertEqual([(e["name"], e["thing"]) for e in reg["entries"]],
                         [("Depot", self.things[("BSWD", 0)]["id"]), ("Gun", self.things[("BSWD", 1)]["id"]),
                          ("Depot", self.things[("BSWD", 2)]["id"]), ("Gun", self.things[("RLWD", 0)]["id"]),
                          ("Film", self.things[("RLWD", 1)]["id"]), ("Chase", self.things[("RLWD", 5)]["id"])])
        self.assertEqual((reg["baseEntries"], reg["realEntries"], reg["names"], reg["namesOnSeveralEntries"]),
                         (3, 3, 4, ["Depot", "Gun"]))
        self.assertEqual(reg["runtimeNames"], [{"name": "Later", "script": "script-code:201:rlwd#1", "pc": 1}])
        self.assertEqual(reg["namedRecordsNotJoined"], {"not-a-complex-thing": 1})

    def test_a_cutscene_follows_the_thing_its_link_to_name_finds(self) -> None:
        [link] = [r for r in self.things[("RLWD", 5)]["relationships"] if r["type"] == "names-thing"]
        self.assertEqual((link["status"], link["target"], link["via"], link["shadowed"]),
                         ("resolved", self.things[("RLWD", 0)]["id"], "cutscene-link", [self.things[("BSWD", 1)]["id"]]))
        self.assertNotIn("natives", link)
        self.assertIn("CCutscene::Start", link["evidence"][0]["source"])
        self.assertFalse([r for r in self.things[("RLWD", 1)]["relationships"] if r["type"] == "names-thing"])

    def test_a_world_body_that_does_not_decode_leaves_the_lookup_incomplete(self) -> None:
        reg = self.assets["level:202"]["level"]["namedThings"]
        self.assertEqual((reg["complete"], reg["undecodedWorlds"], reg["entries"]), (False, ["BSWD"], []))
        [depot] = [r for r in self.assets["script-code:202:rlwd#0"]["relationships"] if r["type"] == "names-thing"]
        self.assertEqual((depot["status"], depot["target"], depot["registryIncomplete"]),
                         ("incomplete", None, ["BSWD"]))
        self.assertTrue(self.assets["level:201"]["level"]["namedThings"]["complete"])
        self.assertNotIn("registryIncomplete", self.lookups()["Depot"])

    def test_a_partial_registry_keeps_its_candidates_most_recent_first(self) -> None:
        """An incomplete answer asserts no target, but the candidates it lists stay in the order FindThingByName meets
        them (every fixture above has a single candidate, so only two entries of one name show the order)."""
        entries = [{"name": "Gun", "world": "RLWD", "ordinal": 0, "order": 0, "conditional": False},
                   {"name": "Gun", "world": "RLWD", "ordinal": 1, "order": 1, "conditional": False}]
        rid = {("RLWD", 0): "placement:first", ("RLWD", 1): "placement:second"}
        relation = catalog.names_thing_relation("Gun", ["GetThingRef"], entries, rid, [], ["BSWD"])
        self.assertEqual((relation["status"], relation["target"], relation["registryIncomplete"]),
                         ("incomplete", None, ["BSWD"]))
        self.assertEqual(relation["candidates"], ["placement:second", "placement:first"])
        nothing = catalog.names_thing_relation("Other", ["GetThingRef"], entries, rid, [], ["BSWD"])
        self.assertNotIn("candidates", nothing)

    def test_a_missing_required_world_does_not_claim_a_complete_or_resolved_registry(self) -> None:
        reg = self.assets["level:203"]["level"]["namedThings"]
        self.assertEqual((reg["complete"], reg["undecodedWorlds"]), (False, ["BSWD"]))
        relations = [r for r in self.assets["script-code:203:rlwd#0"]["relationships"]
                     if r["type"] == "names-thing"]
        self.assertEqual({r["targetName"]: (r["status"], r["target"], r["registryIncomplete"]) for r in relations},
                         {"Gun": ("incomplete", None, ["BSWD"]), "Depot": ("incomplete", None, ["BSWD"])})
        [gun] = [a["placement"]["namedThing"] for a in self.catalog["assets"]
                 if a["type"] == "placement" and a["placement"]["level"] == 203]
        self.assertEqual((gun["foundByName"], gun["registryIncomplete"]), ("unknown", ["BSWD"]))

    def test_reordered_world_bodies_do_not_claim_a_complete_or_resolved_registry(self) -> None:
        reg = self.assets["level:204"]["level"]["namedThings"]
        self.assertEqual((reg["complete"], reg["undecodedWorlds"]), (False, ["WRLD"]))
        [gun] = [r for r in self.assets["script-code:204:rlwd#0"]["relationships"] if r["type"] == "names-thing"]
        self.assertEqual((gun["status"], gun["target"], gun["registryIncomplete"]), ("incomplete", None, ["WRLD"]))

    def test_world_payload_coverage_reports_incomplete_bodies(self) -> None:
        payloads = {a["source"]["container"]: a["payload"] for a in self.catalog["assets"]
                    if a["type"] == "level-payload" and a["payload"]["tag"] == "WRES"}
        self.assertEqual(payloads["data/resources/201_res_PC.aya"]["structure"], "decoded")
        for level in (202, 203, 204):
            with self.subTest(level=level):
                self.assertEqual(payloads[f"data/resources/{level}_res_PC.aya"]["structure"], "incomplete")
        coverage = catalog.build_coverage(self.catalog)["levelPayloadDecode"]
        self.assertEqual((coverage["WRES:decoded"], coverage["WRES:incomplete"]), (2, 3))

    def test_world_payload_without_the_physics_input_is_not_counted_as_decoded(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/default physics.dat").unlink()
            data = catalog.build_catalog(game)
        [payload] = [a["payload"] for a in data["assets"]
                     if a["type"] == "level-payload" and a["payload"]["tag"] == "WRES"]
        self.assertEqual(payload["structure"], "undecoded")
        self.assertEqual(catalog.build_coverage(data)["levelPayloadDecode"]["WRES:undecoded"], 1)

    def test_duplicate_unit_metadata_uses_the_same_first_definition_as_the_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/default physics.dat").write_bytes(mesh_fixtures._physics_fixture(
                (1, "Tank", {8: struct.pack("<I", 1), 9: b"authored.msh\0"}),
                (1, "Tank", {8: struct.pack("<I", 4), 9: b"second.msh\0"})))
            assets = catalog.build_catalog(game)["assets"]
        tanks = [a for a in assets if a["type"] == "definition" and a["name"] == "Tank"]
        self.assertEqual(len(tanks), 2)
        [primary] = [a for a in tanks if a["definition"]["foundByName"]]
        [shadowed] = [a for a in tanks if not a["definition"]["foundByName"]]
        self.assertEqual((primary["definition"]["behaviour"], primary["definition"]["memberShell"]), (0, "CMech"))
        self.assertEqual(shadowed["id"], "definition:unit:tank#1")

    def test_over_limit_cli_reports_the_level_and_writes_no_partial_catalogue(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            game.mkdir()
            authored_install(game)
            (game / "data/resources/201_res_PC.aya").write_bytes(named.level_archive(
                None, named.body([named.squad("Tank", "Column", amount=3, attach=1)])))
            out = Path(temp) / "out"
            with patch.object(named.nt, "MAX_NAMED_REGISTRY_ENTRIES", 2), \
                    patch.object(catalog, "output_is_ignored_local_data", return_value=True), \
                    patch.object(catalog, "write_outputs") as write, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    catalog.main(["--game", str(game), "--out", str(out)])
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("level 201", err.getvalue())
            self.assertIn("limit of 2 entries", err.getvalue())
            write.assert_not_called()
            self.assertFalse(out.exists())

    def test_the_new_fields_match_the_schema_and_name_no_absent_id(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        self.assertEqual(catalog.dangling_targets(self.catalog["assets"]), [])
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for asset in self.catalog["assets"]:
            errors = sorted(validator.iter_errors({**asset, catalog.GENERATED_MARKER: True}), key=str)
            self.assertEqual(errors, [], asset["id"])
        broken = [{"id": "s", "relationships": [{"target": None, "shadowed": ["x"], "candidates": ["y"],
                                                  "setBy": [{"script": "z", "pc": 0}]}]}]
        self.assertEqual(catalog.dangling_targets(broken), ["x", "y", "z"])
        level = [{"id": "level:1", "type": "level", "relationships": [],
                  "level": {"namedThings": {"entries": [{"thing": "marker:gone"}],
                                            "runtimeNames": [{"name": "n", "script": "script-code:gone", "pc": 0}]}}}]
        self.assertEqual(catalog.dangling_targets(level), ["marker:gone", "script-code:gone"])


# ------------------------------------------------------------------------------------------- VSDS, PMIB and DMKR
def vs_shader(*, name: bytes = b"RenderInfo shader", vtype: int = 0, fromdecl: bool = True, decl: bytes | None = None,
              counts: list[int] | None = None, constants: bytes | None = None, function: bytes | None = None,
              source: bytes | None = None) -> bytes:
    """One shader as CVertexShader::Load reads it: two chunk headers, the 0x5c-byte object, then each part whose stored
    pointer is set, each behind its own chunk header. The pointer values are any nonzero word."""
    hdr = lambda tag: tag + struct.pack("<I", 0)
    obj = bytearray(0x5C)
    obj[0x08:0x08 + len(name)] = name
    struct.pack_into("<i", obj, 0x2C, vtype)
    obj[0x34] = int(fromdecl)
    struct.pack_into("<IIIIIiIi", obj, 0x38, 0x100 if decl is not None else 0, len(decl or b""),
                     0x200 if constants is not None else 0, 0x300 if counts is not None else 0,
                     0x400 if source is not None else 0, len(source or b""),
                     0x500 if function is not None else 0, len(function or b""))
    out = hdr(b"VSDR") + hdr(b"CVSD") + bytes(obj)
    if decl is not None:
        out += hdr(b"DECL") + decl
    if counts is not None:
        out += hdr(b"CNTS") + struct.pack(f"<{len(counts)}i", *counts)
    if constants is not None:
        out += hdr(b"CNST") + constants
    if function is not None:
        out += hdr(b"FUNC") + function
    if source is not None:
        out += hdr(b"SRC ") + source
    return out


def vsds_payload(*shaders: bytes, numdecls: int = 2) -> bytes:
    rows = b"".join(struct.pack("<iIi", int(i % 3 == 0), 0xABC0 + i, i) for i in range(104))
    return struct.pack("<ii", numdecls, len(shaders)) + rows + b"".join(shaders)


def pmib_payload(strips: list[list[int]], offsets: list[int] | None = None) -> bytes:
    """48 strips in [level * 16 + edges] order; offsets default to where each strip starts."""
    if offsets is None:
        offsets, at = [], 0
        for strip in strips:
            offsets.append(at)
            at += len(strip)
    words = [w for strip in strips for w in strip]
    return struct.pack("<48i", *offsets) + struct.pack("<i", len(words)) + struct.pack(f"<{len(words)}H", *words)


def valid_strips() -> list[list[int]]:
    """A strip per set whose largest index is its patch's last vertex: (2 << level) + 1 squared, minus one."""
    return [[0, 1, 2, ((2 << level) + 1) ** 2 - 1] for level in range(3) for _edges in range(16)]


def dmkr_payload(levels: int, size: int | None = None) -> bytes:
    size = (0, 1, 5, 21, 85, 341, 1365, 5461)[levels + 1] if size is None else size
    return struct.pack("<i", levels) + bytes((20 + n % 13) for n in range(size))


class PayloadDecoderTests(unittest.TestCase):
    def test_vsds_reads_each_part_only_when_its_pointer_is_set(self) -> None:
        a = vs_shader(decl=bytes(8), counts=[1, 2], constants=bytes(12), source=b"vs.1.1")
        b = vs_shader(name=b"RenderInfo shader (custom declar", vtype=1, fromdecl=False, function=bytes(6))
        d = worlddec.parse_vsds(vsds_payload(a, b))
        self.assertEqual((d["declNames"], d["shaders"], d["fromDeclaration"], d["declNameTable"]["shownRows"]),
                         (2, 2, 1, 69))  # the rows whose flag is 0 (every third row has flag 1)
        first, second = d["shaderList"]
        self.assertEqual((first["name"], first["type"], first["declaration"]["bytes"], first["source"]["bytes"]),
                         ("RenderInfo shader", 0, 8, 6))
        self.assertEqual((first["constants"]["words"], first["constants"]["declNamesWithConstants"]), (3, 2))
        self.assertNotIn("function", first)
        self.assertEqual(first["declaration"]["sha256"], hashlib.sha256(bytes(8)).hexdigest())
        # a 32-byte name field with no terminator is no name (strcpy of a longer name fills the field)
        self.assertEqual((second["name"], second["nameTerminated"], second["function"]["bytes"]), (None, False, 6))
        self.assertEqual([k for k in ("declaration", "constants", "source") if k in second], [])
        self.assertEqual((first["length"], second["offset"]), (len(a), 8 + 104 * 12 + len(a)))
        self.assertEqual(first["chunkTags"], ["VSDR", "CVSD"])

    def test_vsds_counts_declaration_shaders_create_cannot_tell_apart(self) -> None:
        same = vs_shader(decl=b"abcd")
        other = vs_shader(decl=b"abcd", vtype=1)
        self.assertEqual(worlddec.parse_vsds(vsds_payload(same, same, other))["declarationKeysShared"], 1)
        # Create matches a declaration only among declaration shaders: a function shader's stored declaration is no key
        plain = vs_shader(decl=b"abcd", fromdecl=False)
        self.assertEqual(worlddec.parse_vsds(vsds_payload(plain, plain, same))["declarationKeysShared"], 0)

    def test_vsds_refuses_what_load_would_misread(self) -> None:
        good = vsds_payload(vs_shader(decl=bytes(4)))
        for broken, why in ((good + b"\0", "a byte left over"), (good[:-1], "truncated"),
                            (vsds_payload(vs_shader(constants=bytes(4))), "constants without counts"),
                            (vsds_payload(vs_shader(counts=[], constants=b""), numdecls=0),
                             "constants with no declaration-name slots"),
                            (vsds_payload(vs_shader(counts=[-1, 1], constants=b"")), "a negative count"),
                            (vsds_payload(numdecls=-1), "a negative declaration-name count")):
            with self.assertRaises(worlddec.DecodeError, msg=why):
                worlddec.parse_vsds(broken)
        negative = bytearray(vsds_payload(vs_shader(function=bytes(4))))
        struct.pack_into("<i", negative, 8 + 104 * 12 + 16 + 0x54, -4)
        with self.assertRaises(worlddec.DecodeError):
            worlddec.parse_vsds(bytes(negative))

    def test_pmib_sets_are_the_ranges_between_offsets(self) -> None:
        d = worlddec.parse_pmib(pmib_payload(valid_strips()))
        self.assertEqual((d["sets"], d["words"], d["problems"]), (48, 192, []))
        rows = {(r["level"], r["edges"]): r for r in d["setList"]}
        self.assertEqual((rows[(0, 0)]["first"], rows[(0, 0)]["words"], rows[(0, 0)]["triangles"]), (0, 4, 2))
        self.assertEqual((rows[(2, 15)]["first"], rows[(2, 15)]["maxIndex"], rows[(2, 15)]["patchVertices"]),
                         (188, 80, 81))
        self.assertEqual(rows[(1, 3)]["patchVertices"], 25)

    def test_pmib_reports_ranges_and_indices_the_index_buffers_would_misread(self) -> None:
        strips = valid_strips()
        strips[5] = [0, 1, 9]  # a level-0 patch has 9 vertices: index 9 is past it
        strips[20] = [0, 1]    # fewer than one triangle
        problems = worlddec.parse_pmib(pmib_payload(strips))["problems"]
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("indexes vertex 9 of a 9-vertex patch" in p for p in problems))
        offsets = [4 * i for i in range(48)]
        offsets[10], offsets[11] = offsets[11], offsets[10]
        problems = worlddec.parse_pmib(pmib_payload(valid_strips(), offsets))["problems"]
        self.assertIn("set 10 spans 44..40 of 192 words", problems)

    def test_pmib_refuses_unread_bytes_and_a_negative_count(self) -> None:
        good = pmib_payload(valid_strips())
        with self.assertRaises(worlddec.DecodeError):
            worlddec.parse_pmib(good + b"\0\0")
        with self.assertRaises(worlddec.DecodeError):
            worlddec.parse_pmib(good[:48 * 4] + struct.pack("<i", -1))

    def test_dmkr_holds_its_mips_smallest_first(self) -> None:
        d = worlddec.parse_dmkr(dmkr_payload(2))
        self.assertEqual((d["levels"], d["bytes"]), (2, 21))
        self.assertEqual([(m["side"], m["offset"], m["bytes"]) for m in d["mips"]], [(1, 0, 1), (2, 1, 4), (4, 5, 16)])
        self.assertEqual(worlddec.parse_dmkr(dmkr_payload(6))["bytes"], 5461)
        self.assertEqual((worlddec.parse_dmkr(dmkr_payload(-1))["mips"]), [])

    def test_dmkr_refuses_a_level_count_outside_the_table_and_unread_bytes(self) -> None:
        for broken in (dmkr_payload(7, size=0), dmkr_payload(-2, size=0), dmkr_payload(2) + b"\0", dmkr_payload(2)[:-1]):
            with self.assertRaises(worlddec.DecodeError):
                worlddec.parse_dmkr(broken)


def resource_archive(*chunks_: bytes) -> bytes:
    return aya(chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1)) + chunk(b"AYAD", bytes(24))
               + b"".join(chunks_))


class PayloadCatalogueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/resources/base_res_PC.aya").write_bytes(resource_archive(
                chunk(b"VSDS", vsds_payload(vs_shader(decl=bytes(8), counts=[1, 0], constants=bytes(4), source=b"x"))),
                chunk(b"PMIB", pmib_payload(valid_strips())), chunk(b"DMKR", dmkr_payload(6))))
            (game / "data/resources/300_res_PC.aya").write_bytes(resource_archive(
                chunk(b"DMKR", dmkr_payload(1)), chunk(b"PMIB", pmib_payload([[0, 1]] * 48))))
            cls.catalog = catalog.build_catalog(game)
        cls.payloads = {(Path(a["source"]["container"]).name, a["payload"]["tag"]): a for a in cls.catalog["assets"]
                        if a["type"] == "level-payload"}
        cls.assets = {a["id"]: a for a in cls.catalog["assets"]}

    def test_base_payloads_decode_in_their_loaders_order(self) -> None:
        vsds = self.payloads[("base_res_PC.aya", "VSDS")]["payload"]
        self.assertEqual((vsds["structure"], vsds["decoded"]["shaders"]), ("decoded", 1))
        self.assertIn("CVertexShader::Create", vsds["use"]["loader"])
        pmib = self.payloads[("base_res_PC.aya", "PMIB")]["payload"]
        self.assertEqual((pmib["decoded"]["words"], pmib["decoded"]["problems"]), (192, []))
        self.assertIn("CLandscapeIB::CreateIndexBuffer", pmib["use"]["loader"])
        self.assertIn("CDXPatchManager::DeserializeAll", self.payloads[("base_res_PC.aya", "PMIB")]["provenance"]["loader"])

    def test_the_base_damage_texture_means_damage0_is_never_read(self) -> None:
        base = self.payloads[("base_res_PC.aya", "DMKR")]["payload"]
        self.assertEqual((base["decoded"]["levels"], base["use"]["replacesFile"], base["use"]["fileReadFromDisk"]),
                         (6, "data\\textures\\mixers\\damage0.tga", False))
        self.assertIn("CSystem::Init", base["use"]["rule"])
        level = self.payloads[("300_res_PC.aya", "DMKR")]["payload"]
        self.assertIsNone(level["use"]["fileReadFromDisk"])  # read with a level, after start-up

    def test_a_level_archive_lists_its_payloads_and_their_problems(self) -> None:
        terrain = self.assets["level:300"]["level"]["terrain"]
        self.assertEqual(sorted(terrain["payloads"]), ["damageTexture", "patchStrips"])
        self.assertEqual(len(self.payloads[("300_res_PC.aya", "PMIB")]["payload"]["decoded"]["problems"]), 48)

    def test_an_undecodable_payload_says_why(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/resources/base_res_PC.aya").write_bytes(resource_archive(chunk(b"DMKR", dmkr_payload(9, 0))))
            data = catalog.build_catalog(game)
        [dmkr] = [a for a in data["assets"] if a["type"] == "level-payload" and a["payload"]["tag"] == "DMKR"]
        self.assertEqual(dmkr["payload"]["decoded"]["status"], "undecoded")
        self.assertIn("MIP_OFFSETS", dmkr["payload"]["decoded"]["reason"])
        self.assertNotIn("use", dmkr["payload"])

    def test_the_payload_records_match_the_schema(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for asset in self.catalog["assets"]:
            self.assertEqual(sorted(validator.iter_errors({**asset, catalog.GENERATED_MARKER: True}), key=str), [],
                             asset["id"])


class PayloadGateTests(unittest.TestCase):
    def run_gate(self, base: bytes, *, sfx_data: bytes | None = None, headers: bytes | None = None,
                 config_data: bytes | None = None) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            (game / "data" / "resources").mkdir(parents=True)
            (game / "data" / "default physics.dat").write_bytes(named.GATE_PHYSICS)
            tables.write_tables(game, sfx_data=sfx_data, config_data=config_data)
            if headers is not None:
                (game / "data" / "worldheaders.dat").write_bytes(headers)
            (game / "data" / "resources" / "201_res_PC.aya").write_bytes(
                named.level_archive(None, named.body([named.unit("Turret", "Gun")])))
            (game / "data" / "resources" / "base_res_PC.aya").write_bytes(base)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = gate.main(["--game", str(game)])
        return code, out.getvalue()

    def test_every_payload_a_loader_reads_is_decoded(self) -> None:
        code, out = self.run_gate(resource_archive(
            chunk(b"VSDS", vsds_payload(vs_shader(decl=bytes(8)), vs_shader(name=b"x" * 32, decl=bytes(8)),
                                        vs_shader(decl=bytes(8), vtype=1))),
            chunk(b"PMIB", pmib_payload(valid_strips())), chunk(b"DMKR", dmkr_payload(6))))
        self.assertEqual(code, 0, out)
        for line in ("archives read: 2", "payload VSDS decoded: 1", "VSDS shaders: 3", "PMIB sets: 48",
                     "VSDS shaders whose name field has no terminator: 1", "DMKR with 7 mip levels: 1",
                     "VSDS declaration keys held by more than one shader: 1"):
            self.assertIn(line, out)

    def test_a_payload_that_does_not_decode_fails(self) -> None:
        code, out = self.run_gate(resource_archive(chunk(b"DMKR", dmkr_payload(2) + b"\0")))
        self.assertEqual(code, 1)
        self.assertIn("base_res_PC.aya DMKR at", out)

    def test_imps_requires_a_decodable_btxt_matching_data_dimensions(self) -> None:
        atlas = text_record("AuthoredAtlas", tag=b"BTXT")
        for btxt, dimensions, failure in (
            (b"", (64, 64), "missing BTXT"),
            (chunk(b"BTXT", b"NOT_A_DXTX"), (64, 64), "BTXT does not decode"),
            (atlas, (0, 0), "DATA does not carry positive dimensions"),
            (atlas, (64, 64), "DATA words disagree with enclosing BTXT dimensions"),
            (atlas, (4, 4), None),
        ):
            with self.subTest(dimensions=dimensions, failure=failure):
                imps = chunk(b"DATA", struct.pack("<2i", *dimensions)) + btxt + chunk(b"IMPO", bytes(4))
                code, out = self.run_gate(resource_archive(chunk(b"IMPS", chunk(b"IMPS", imps))))
                if failure is None:
                    self.assertEqual(code, 0, out)
                else:
                    self.assertEqual(code, 1, out)
                    self.assertIn(failure, out)

    def test_the_tables_are_decoded_and_what_they_name_is_counted(self) -> None:
        code, out = self.run_gate(resource_archive(), headers=worldheader_fixtures.fixture(
            (201, ["Racer"], (0, 0, 0, 0))))
        self.assertEqual(code, 0, out)
        for line in ("configurations: 1", "configuration weapon names with no weapon: 4", "sound effects: 1",
                     "sound effects whose sample sounds_english_pc.xap lacks: 0", "sample banks: 1",
                     "configuration explosions with no explosion: 1",
                     "configuration cockpits with no loose mesh: 1", "levels whose two configuration lists differ: 1"):
            self.assertIn(line, out)

    def test_an_effect_table_the_loader_would_misread_fails(self) -> None:
        code, out = self.run_gate(resource_archive(), sfx_data=b"104\n0\n")
        self.assertEqual(code, 1)
        self.assertIn("sounds.sfx does not decode", out)
        code, out = self.run_gate(resource_archive(), config_data=tables.configs(tables.config()) + b"\0")
        self.assertEqual(code, 1)
        self.assertIn("the battle engine configurations do not decode", out)

    def test_an_effect_whose_sample_a_bank_lacks_is_counted(self) -> None:
        code, out = self.run_gate(resource_archive(), sfx_data=tables.sfx([("Engine", "Units\\engine", 30, 1, 0),
                                                                             ("Gone", "Units\\gone", 30, 0, 0)]))
        self.assertEqual(code, 0, out)
        self.assertIn("sound effects whose sample sounds_english_pc.xap lacks: 1", out)

    def test_a_patch_strip_outside_its_patch_fails(self) -> None:
        strips = valid_strips()
        strips[47] = [0, 1, 81]
        code, out = self.run_gate(resource_archive(chunk(b"PMIB", pmib_payload(strips))))
        self.assertEqual(code, 1)
        self.assertIn("indexes vertex 81 of a 81-vertex patch", out)


# ------------------------------------------------------------------- battle engine configurations and sound effects
def tables_level_archive() -> bytes:
    """Level 300: its world header offers Standard and a name no record has; Sounds plays two samples by name."""
    model = named.world_model([named.marker(27, script="Sounds")], scripts=(named.script(
        "Sounds", [("PlaySample", ["hud\\BEEP"]), ("PlaySample", ["Nope"])]),))
    model["header"]["battleEngineConfigurations"] = ["Standard", "Paladin"]
    wrld = chunk(b"WDAT", struct.pack("<ii", -1, 300)) + chunk(b"RLWD", worldenc.write_world_body(model))
    return resource_archive(chunk(b"WRES", chunk(b"WRLD", wrld)))


TABLES_PHYSICS = mesh_fixtures._physics_fixture(
    (1, "Tank", {8: struct.pack("<I", 3), 9: b"authored.msh\0"}), (8, "Rock", {2: b"authored.msh\0"}),
    (2, "Gun A", {1: b"\0"}), (2, "Gun B", {1: b"\0"}), (6, "Boom", {1: b"\0"}))


class TablesCatalogueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as decomp_temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/default physics.dat").write_bytes(TABLES_PHYSICS)
            (game / "data/battle engine configurations.dat").write_bytes(tables.configs(
                tables.config(name="Racer", walker=("Gun A",), jet=(), primary="Gun A", aug="", explosion="Boom",
                              cockpit="authored.msh", language=10),
                tables.config(name="Standard", walker=("Gun A", "Missing Gun", "Tank"), jet=("Gun B",), primary="Gun A",
                              aug="Gun B", explosion="Boom", cockpit="nothing.msh", language=2)))
            (game / "data/sounds/sounds.sfx").write_bytes(tables.sfx([
                ("Engine", "Units\\engine", 30, True, False), ("Shot", "Units\\shot", 50, False, False),
                ("shot", "Units\\shot", 60, False, False), ("Hello", "Speech\\hello", 80, False, True),
                ("Lost", "Units\\missing", 10, False, False)]))
            for lang, extra in (("english", [("Speech\\hello", 4, bytes(1))]), ("french", [])):
                (game / f"data/sounds/sounds_{lang}_pc.xap").write_bytes(xap_fixtures.bank(
                    [("Units\\engine", 4, bytes(1)), ("units\\SHOT", 4, bytes(1)), ("Hud\\beep", 4, bytes(1))] + extra))
            (game / "data/resources/300_res_PC.aya").write_bytes(tables_level_archive())
            (game / "data/worldheaders.dat").write_bytes(worldheader_fixtures.fixture(
                (300, ["Standard", "Racer", "Ghost"], (0, 0, 0, 0))))
            decomp = Path(decomp_temp)
            (decomp / "src").mkdir()
            (decomp / "src" / "Engine.cpp").write_text(
                'void CEngine::Sound()\t// FUNCTION: 0x00401000\n{\n\tSOUND.GetEffectByName("Engine");\n'
                '\tSOUND.PlayNamedEffect("Gone");\n\tSOUND.GetEffectByName("SHOT");\n}\n', encoding="latin-1")
            cls.catalog = catalog.build_catalog(game, decomp)
        cls.assets = {a["id"]: a for a in cls.catalog["assets"]}
        cls.configs = {a["name"]: a for a in cls.catalog["assets"] if a["type"] == "configuration"}
        cls.effects = [a for a in cls.catalog["assets"] if a["type"] == "sound-effect"]

    def rel(self, asset: dict, rtype: str) -> list[dict]:
        return [r for r in asset["relationships"] if r["type"] == rtype]

    def test_old_configuration_catalogue_reports_effective_and_stored_values_separately(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            record = bytearray(tables.config(7, name="Older"))
            struct.pack_into("<f", record, 16, 0.4)
            struct.pack_into("<f", record, 24, 0.8)
            (game / "data/battle engine configurations.dat").write_bytes(tables.configs(
                tables.config(1, name="Oldest"), bytes(record), tables.config(12, name="Modern")))
            configs = {a["name"]: a["configuration"] for a in catalog.build_catalog(game)["assets"]
                       if a["type"] == "configuration"}
        f = lambda x: struct.unpack("<f", struct.pack("<f", x))[0]
        old, first, modern = configs["Older"], configs["Oldest"], configs["Modern"]
        self.assertEqual(old["values"]["maxAirVelocity"], f(0.9))
        self.assertEqual(old["storedValues"]["maxAirVelocity"], f(0.8))
        self.assertEqual(old["values"]["maxAirEnergyCost"], f(0.015))
        self.assertEqual(old["storedValues"]["maxAirEnergyCost"], f(0.4))
        self.assertIsNone(old["storedValues"]["minAirEnergyCost"])
        self.assertEqual(old["values"]["minAirEnergyCost"], f(0.005))
        self.assertEqual(first["values"]["shieldEfficiency"], 90.0)
        self.assertEqual(first["values"]["stealth"], 0.0)
        self.assertIsNone(first["storedValues"]["shieldEfficiency"])
        self.assertIsNone(first["storedStores"])
        self.assertEqual(first["stores"], [{"heat": False, "value": 1000.0}] * 6)
        self.assertNotIn("storedValues", modern)  # no defaulted values: stored and effective match
        self.assertNotIn("storedStores", modern)

    def test_each_configuration_names_its_weapons_explosion_cockpit_and_description(self) -> None:
        standard = self.configs["Standard"]
        self.assertEqual((standard["configuration"]["listPosition"], standard["configuration"]["fallback"]), (0, True))
        weapons = {(r["role"], r["targetName"]): (r["status"], r["target"]) for r in self.rel(standard, "uses-weapon")}
        self.assertEqual(weapons, {("walker", "Gun A"): ("resolved", "definition:weapon:gun a"),
                                   ("walker", "Missing Gun"): ("unresolved", None),
                                   ("walker", "Tank"): ("unresolved", None),  # a unit, not a weapon
                                   ("jet", "Gun B"): ("resolved", "definition:weapon:gun b"),
                                   ("primary", "Gun A"): ("resolved", "definition:weapon:gun a"),
                                   ("aug", "Gun B"): ("resolved", "definition:weapon:gun b")})
        [boom] = self.rel(standard, "uses-explosion")
        self.assertEqual((boom["status"], boom["target"]), ("resolved", "definition:explosion:boom"))
        self.assertEqual(self.assets["definition:explosion:boom"]["definition"]["kinds"], ["explosion"])
        [cockpit] = self.rel(standard, "uses-mesh")
        self.assertEqual((cockpit["status"], cockpit["targetName"]), ("unresolved", "nothing.msh"))
        [racer_cockpit] = self.rel(self.configs["Racer"], "uses-mesh")
        self.assertEqual(racer_cockpit["target"], "mesh:data/resources/meshes/m_authored.msh.aya")
        [description] = self.rel(standard, "uses-text")
        self.assertEqual((description["textId"], description["status"]), (0xE3FCBF7C, "unresolved"))  # no english.dat
        [racer_text] = self.rel(self.configs["Racer"], "uses-text")
        self.assertIn("no case 10", racer_text["evidence"][0]["rule"])
        self.assertEqual([r["role"] for r in self.rel(self.configs["Racer"], "uses-weapon")], ["walker", "primary"])

    def test_a_level_offers_configurations_by_page_and_by_world_header(self) -> None:
        offers = {(r["role"], r["slot"]): r for r in self.rel(self.assets["level:300"], "offers-configuration")}
        self.assertEqual({k: (r["targetName"], r["status"], r["target"]) for k, r in offers.items()}, {
            ("page", 0): ("Standard", "resolved", self.configs["Standard"]["id"]),
            ("page", 1): ("Racer", "resolved", self.configs["Racer"]["id"]),
            ("page", 2): ("Ghost", "unresolved", None),  # the page asks by name: no fallback
            ("world-header", 0): ("Standard", "resolved", self.configs["Standard"]["id"]),
            ("world-header", 1): ("Paladin", "unresolved", None)})
        self.assertEqual(offers[("world-header", 1)]["fallback"], self.configs["Standard"]["id"])  # the last record
        self.assertFalse(self.assets["level:300"]["level"]["configurationListsAgree"])
        self.assertNotIn("configurationListsAgree", self.assets["level:200"]["level"])  # no worldheaders.dat record

    def test_effects_play_their_bank_samples_and_chain_by_name(self) -> None:
        by_index = {e["soundEffect"]["index"]: e for e in self.effects}
        [engine] = self.rel(by_index[0], "plays-sample")
        self.assertEqual((engine["status"], len(engine["targets"])), ("resolved-per-archive", 2))  # one per bank
        [hello] = self.rel(by_index[3], "plays-sample")
        self.assertEqual((hello["status"], hello["target"]), ("resolved", "audio:data/sounds/sounds_english_pc.xap#3"))
        [lost] = self.rel(by_index[4], "plays-sample")
        self.assertEqual(lost["status"], "unresolved")
        [shot] = self.rel(by_index[1], "plays-sample")
        self.assertEqual(shot["status"], "resolved-per-archive")  # stricmp: Units\\shot finds units\\SHOT
        [variant] = self.rel(by_index[2], "variant-of")
        self.assertEqual((variant["target"], by_index[2]["soundEffect"]["variants"]), (by_index[1]["id"], 2))
        self.assertEqual(by_index[3]["soundEffect"]["languageDependent"], True)

    def test_scripts_play_bank_samples_not_effects(self) -> None:
        [script] = [a for a in self.catalog["assets"] if a["type"] == "script-code" and a["scriptCode"]["level"] == 300]
        plays = {r["targetName"]: r for r in self.rel(script, "plays-sample")}
        self.assertEqual((plays["hud\\BEEP"]["status"], len(plays["hud\\BEEP"]["targets"])), ("resolved-per-archive", 2))
        self.assertEqual(plays["Nope"]["status"], "unresolved")

    def test_code_looks_effects_up_by_name(self) -> None:
        engine = next(e for e in self.effects if e["name"] == "Engine")
        [site] = self.rel(engine, "named-by-code")
        self.assertIn("src/Engine.cpp:3", site["evidence"][0]["source"])
        refs = self.catalog["codeReferences"]
        self.assertEqual((refs["effectSites"], refs["unresolvedEffectNames"]), (3, ["Gone"]))
        heads = {e["soundEffect"]["index"]: len(self.rel(e, "named-by-code")) for e in self.effects}
        self.assertEqual((heads[1], heads[2]), (1, 0))  # the chain's head is on the list, its variant is not

    def test_the_new_records_match_the_schema_and_name_no_absent_id(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        self.assertEqual(catalog.dangling_targets(self.catalog["assets"]), [])
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for asset in self.catalog["assets"]:
            self.assertEqual(sorted(validator.iter_errors({**asset, catalog.GENERATED_MARKER: True}), key=str), [],
                             asset["id"])
        coverage = catalog.build_coverage(self.catalog)
        self.assertEqual(coverage["tables"]["soundEffects"]["chained"], 1)
        survey = {f["family"]: f for f in self.catalog["survey"]["families"]}
        self.assertEqual((survey["battle-engine-config-dat"]["status"], survey["sfx-catalog"]["status"]),
                         ("catalogued", "catalogued"))
        self.assertIn("CBattleEngineData::Load", survey["battle-engine-config-dat"]["loader"])


def _wait_for_ctime_tick(anchor_dir: Path, before_ctime_ns: int) -> None:
    """Wait until the filesystem coarse clock advances past before_ctime_ns (e.g. Linux 6.12 tmpfs)."""
    probe = anchor_dir / f".ctime-tick-probe-{os.getpid()}"
    deadline = time.monotonic() + 2.0
    try:
        while time.monotonic() < deadline:
            probe.write_bytes(b"1")
            if probe.stat().st_ctime_ns != before_ctime_ns:
                break
            time.sleep(0.005)
    finally:
        probe.unlink(missing_ok=True)


class BoundaryTests(unittest.TestCase):
    def test_self_test_passes(self) -> None:
        self.assertEqual(catalog.run_self_test(), 0)

    def test_nonstandard_sample_banks_are_catalogued_without_claiming_a_language_or_runtime_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            sounds = game / "data/sounds"
            (sounds / "nested").mkdir(parents=True)
            bank = xap_fixtures.bank([("AuthoredSample", 4, bytes(1))])
            (sounds / "authored.xap").write_bytes(bank)
            (sounds / "sounds_english_pc.xap").write_bytes(bank)
            (sounds / "sounds_authored_pc.xap").write_bytes(bank)
            (sounds / "nested/sounds_french_pc.xap").write_bytes(bank)
            records = catalog.catalog_audio(game, catalog.walk_install(game))
        by_path = {r["source"]["container"]: r for r in records}
        self.assertEqual(by_path["data/sounds/sounds_english_pc.xap"]["audio"]["languageLane"], "english")
        for path in ("data/sounds/authored.xap", "data/sounds/sounds_authored_pc.xap",
                     "data/sounds/nested/sounds_french_pc.xap"):
            self.assertIsNone(by_path[path]["audio"]["languageLane"])
            self.assertIn("not established", by_path[path]["provenance"]["loader"])
        indexed = catalog.sample_index(records)[catalog.gtd.stricmp_key("AuthoredSample")]
        self.assertEqual([a["source"]["container"] for a in indexed], ["data/sounds/sounds_english_pc.xap"])

    def test_duplicate_samples_in_one_bank_are_candidates_not_resolved_per_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/sounds/sounds_english_pc.xap").write_bytes(xap_fixtures.bank(
                [("Duplicate", 4, bytes(1)), ("DUPLICATE", 4, bytes(1))]))
            (game / "data/sounds/sounds_french_pc.xap").write_bytes(xap_fixtures.bank(
                [("Duplicate", 4, bytes(1))]))
            (game / "data/sounds/sounds.sfx").write_bytes(tables.sfx([
                ("Sound", "Duplicate", 30, True, False)]))
            files = catalog.walk_install(game)
            samples = catalog.sample_index(catalog.catalog_audio(game, files))
            stats = collections.Counter()
            effects, _ = catalog.catalog_sound_effects(game, files, samples, stats)
            script = {"scriptCode": {"samples": ["duplicate"]}, "relationships": []}
            catalog.link_script_samples([script], samples, stats)
        [effect_relation] = [r for r in effects[0]["relationships"] if r["type"] == "plays-sample"]
        [script_relation] = script["relationships"]
        for row in (effect_relation, script_relation):
            self.assertEqual((row["status"], row["target"]), ("incomplete", None))
            self.assertEqual(len(row["candidates"]), 3)
            self.assertTrue(any("last successful" in e["rule"] for e in row["evidence"]))
        self.assertEqual(stats["soundEffectSamplesIncomplete"], 1)
        self.assertEqual(stats["scriptSamplesIncomplete"], 1)
        self.assertEqual(stats["soundEffectSamplesResolved"], 0)
        self.assertEqual(stats["scriptSamplesResolved"], 0)

    def test_loose_mesh_respects_the_archive_expansion_limit_before_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            # Lower the bound around a normal authored mesh so this verifies the caller without a large fixture.
            with patch.object(catalog.aai, "MAX_INFLATED_BYTES", len(mesh_stream()) - 1), \
                    patch.object(catalog, "catalog_mesh", side_effect=RuntimeError("mesh parser reached")):
                with self.assertRaisesRegex(ValueError, "inflate_limit"):
                    catalog.build_catalog(game)

    def test_loose_mesh_respects_source_and_member_limits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            mesh_path = game / "data/resources/meshes/m_authored.msh.aya"
            with patch.object(catalog.aai, "MAX_COMPRESSED_BYTES", len(mesh_path.read_bytes()) - 1), \
                    patch.object(catalog, "catalog_mesh", side_effect=RuntimeError("mesh parser reached")):
                with self.assertRaisesRegex(ValueError, "compressed_limit"):
                    catalog.build_catalog(game)
            stream = mesh_stream()
            middle = len(stream) // 2
            mesh_path.write_bytes(aya(stream[:middle]) + aya(stream[middle:]))
            with patch.object(catalog.aai, "MAX_MEMBERS", 1), \
                    patch.object(catalog, "catalog_mesh", side_effect=RuntimeError("mesh parser reached")):
                with self.assertRaisesRegex(ValueError, "member_count_limit"):
                    catalog.build_catalog(game)

    def test_incomplete_loose_mesh_member_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            mesh_path = game / "data/resources/meshes/m_authored.msh.aya"
            mesh_path.write_bytes(mesh_path.read_bytes()[:-1])
            with self.assertRaisesRegex(ValueError, "member_overrun"):
                catalog.build_catalog(game)

    def test_duplicate_world_containers_are_refused_before_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            game.mkdir()
            authored_install(game)
            archive = game / "data/resources/200_res_PC.aya"
            original = zlib.decompress(world_archive()[4:])
            real = named.body([named.unit("Turret", "Gun")])
            world = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", real)
            prefix = chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1)) \
                     + chunk(b"AYAD", bytes(24))
            cases = {
                "duplicate WRES": original + chunk(b"WRES", chunk(b"WRLD", b"")),
                "duplicate WRLD": prefix + chunk(b"WRES", chunk(b"WRLD", world) + chunk(b"WRLD", b"")),
            }
            out = Path(temp) / "out"
            for label, raw in cases.items():
                with self.subTest(label=label):
                    archive.write_bytes(aya(raw))
                    with patch.object(catalog, "output_is_ignored_local_data", return_value=True), \
                            patch.object(catalog, "write_outputs") as write, contextlib.redirect_stderr(io.StringIO()) as err:
                        with self.assertRaises(SystemExit) as raised:
                            catalog.main(["--game", str(game), "--out", str(out)])
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn("world layout", err.getvalue())
                    write.assert_not_called()
                    self.assertFalse(out.exists())

    def test_rejected_loose_mesh_reports_the_reason_and_publishes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            game.mkdir()
            authored_install(game)
            out = Path(temp) / "out"
            with patch.object(catalog.aai, "MAX_INFLATED_BYTES", len(mesh_stream()) - 1), \
                    patch.object(catalog, "output_is_ignored_local_data", return_value=True), \
                    patch.object(catalog, "write_outputs") as write, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    catalog.main(["--game", str(game), "--out", str(out)])
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("inflate_limit", err.getvalue())
            self.assertIn("m_authored.msh.aya", err.getvalue())
            write.assert_not_called()
            self.assertFalse(out.exists())

    def test_loose_mesh_multiple_valid_members_keep_the_same_decoded_model(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            mesh_path = game / "data/resources/meshes/m_authored.msh.aya"
            before = catalog.build_catalog(game)
            stream = mesh_stream()
            middle = len(stream) // 2
            mesh_path.write_bytes(aya(stream[:middle]) + aya(stream[middle:]))
            after = catalog.build_catalog(game)
        pick = lambda data: next(row for row in data["assets"]
                                 if row["id"] == "mesh:data/resources/meshes/m_authored.msh.aya")
        self.assertEqual(pick(before)["mesh"], pick(after)["mesh"])

    def test_redirected_output_never_creates_a_directory_in_the_selected_game(self) -> None:
        from safe_generated_output import UnsafeGeneratedOutputError
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "authored-game"
            game.mkdir()
            redirect = root / "redirect"
            try:
                redirect.symlink_to(game, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"creating a directory symlink is unavailable: {error}")
            out = redirect / "unwanted"
            with self.assertRaises(UnsafeGeneratedOutputError):
                catalog.write_outputs(out, game, {"files": [], "assets": [], "survey": {}}, {})
            self.assertFalse((game / "unwanted").exists())

    def test_new_disjoint_output_root_is_created_by_the_secured_writer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "authored-game"
            game.mkdir()
            out = root / "generated" / "catalogue"
            files = catalog.write_outputs(out, game, {"files": [], "assets": [], "survey": {}}, {})
            self.assertEqual({p.name for p in files}, {"manifest.json", "survey.json", "coverage.json", "assets.jsonl"})
            self.assertTrue(all(p.is_file() for p in files))

    def test_decomp_input_and_output_are_disjoint_even_through_an_alias(self) -> None:
        from safe_generated_output import UnsafeGeneratedOutputError
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "authored-game"
            game.mkdir()
            authored_install(game)
            source_parent = root / "selected"
            source = source_parent / "source"
            (source / "src").mkdir(parents=True)
            marker = source / "manifest.json"
            marker.write_text("keep the selected source\n")
            alias = root / "alias"
            try:
                alias.symlink_to(source, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"creating a directory symlink is unavailable: {error}")
            for out in (source, source / "nested", source_parent, alias):
                with self.subTest(out=out):
                    with patch.object(catalog, "output_is_ignored_local_data", return_value=True), \
                            contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as raised:
                            catalog.main(["--game", str(game), "--decomp", str(source), "--out", str(out)])
                    self.assertEqual(raised.exception.code, 2)
                    self.assertEqual(marker.read_text(), "keep the selected source\n")
                    self.assertFalse((source / "nested").exists())
                    self.assertFalse((source_parent / "manifest.json").exists())
            with self.assertRaises(UnsafeGeneratedOutputError):
                catalog.write_outputs(source / "nested", game, {"files": [], "assets": [], "survey": {}}, {},
                                      decomp=source)
            self.assertFalse((source / "nested").exists())

    def test_optional_source_identity_never_uses_a_parent_repositories_head(self) -> None:
        self.assertIsNone(catalog.git_head_of(catalog.ROOT / "tools"))
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            (source / "src").mkdir()
            (source / "src" / "example.cpp").write_text('void f() {}\n')
            subprocess.run(["git", "init", "-q", str(source)], check=True, stdout=subprocess.PIPE)
            subprocess.run(["git", "-C", str(source), "add", "--", "src/example.cpp"], check=True)
            subprocess.run(["git", "-C", str(source), "-c", "user.name=fixture", "-c",
                            "user.email=fixture@example.invalid", "commit", "-qm", "authored fixture"], check=True)
            head = catalog.git_head_of(source)
            self.assertIsNotNone(head)
            self.assertIsNone(catalog.git_head_of(source / "src"))
            (source / "src" / "example.cpp").write_text('void changed() {}\n')
            label = catalog.code_references(source)["source"]
            self.assertIn(head, label)
            self.assertIn("working tree not verified", label)

    def test_optional_source_without_src_directory_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "src directory"):
                catalog.code_references(Path(temp))

    def test_optional_source_files_are_bounded_and_do_not_follow_final_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "selected-source"
            (source / "src").mkdir(parents=True)
            cpp = source / "src" / "example.cpp"
            cpp.write_bytes(b" " * 65)
            with patch.object(catalog, "MAX_FILE_BYTES", 64):
                with self.assertRaisesRegex(ValueError, "admission limit"):
                    catalog.code_references(source)
            cpp.unlink()
            external = root / "external.cpp"
            external.write_text('void external() {}\n')
            try:
                cpp.symlink_to(external)
            except OSError as error:
                self.skipTest(f"creating a symlink is unavailable: {error}")
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                catalog.code_references(source)

    def test_code_references_matches_cpp_files_case_insensitively(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "selected-source"
            (source / "src").mkdir(parents=True)
            (source / "src" / "Test.CPP").write_text(
                'void f() { GetTextureByName("hud\\\\aim.tga", 0, 1, -1); CMesh::GetMesh("tank.msh"); }\n',
                encoding="utf-8",
            )
            refs = catalog.code_references(source)
            self.assertEqual([r["name"] for r in refs["textures"]], ["hud\\aim.tga"])
            self.assertEqual([r["name"] for r in refs["meshes"]], ["tank.msh"])

            upper_source = Path(temp) / "upper-source"
            (upper_source / "SRC").mkdir(parents=True)
            (upper_source / "SRC" / "Upper.Cpp").write_text(
                'void g() { PlayFullscreen("intro.vid"); }\n',
                encoding="utf-8",
            )
            upper_refs = catalog.code_references(upper_source)
            self.assertEqual([r["name"] for r in upper_refs["videos"]], ["intro.vid"])

            # Case-colliding .cpp files (regular+regular or regular+symlink) must fail closed.
            (source / "src" / "test.cpp").write_text("void dup() {}\n", encoding="utf-8")
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous case-colliding"):
                catalog.code_references(source)
            (source / "src" / "test.cpp").unlink()
            (source / "src" / "test.cpp").symlink_to(source / "src" / "Test.CPP")
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous case-colliding"):
                catalog.code_references(source)
            (source / "src" / "test.cpp").unlink()

    def test_walk_install_classifies_windows_reparse_junction_as_non_regular(self) -> None:
        from types import SimpleNamespace
        import stat as stat_mod

        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            junc = game / "data" / "junc"
            junc.mkdir(parents=True)
            (junc / "secret.dat").write_bytes(b"hidden")
            real_lstat = Path.lstat

            def fake_lstat(path: Path):
                info = real_lstat(path)
                if path == junc:
                    return SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o755, st_size=0, st_file_attributes=0x400)
                return info

            with patch.object(Path, "lstat", fake_lstat):
                rows = catalog.walk_install(game)
            self.assertEqual(rows, [{"path": "data/junc", "size": None, "family": "non-regular", "sha256": None}])

    def test_language_and_symbols_are_parsed_and_inventoried_from_one_admitted_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            language = game / "data/language/english.dat"
            symbol = game / "data/MissionScripts/text/text.stf"
            language.parent.mkdir(parents=True)
            symbol.parent.mkdir(parents=True)
            language.write_bytes(authored_language())
            symbol.write_bytes(b"#define HELLO 123\r\n")
            files = catalog.walk_install(game)
            with patch.object(catalog, "read_install_file", wraps=catalog.read_install_file) as read, \
                    patch.object(catalog.language_dat_decode, "parse_lang_dat", side_effect=RuntimeError("reopened")), \
                    patch.object(catalog.language_dat_decode, "parse_text_stf", side_effect=RuntimeError("reopened")):
                text = catalog.read_text_tables(game, files)
                records = catalog.catalog_text_inventory(game, files, text)
            self.assertEqual(text["symbols"], {"HELLO": 123})
            self.assertEqual(text["tables"]["english"]["entries"][0]["text"], "Hello")
            self.assertEqual(sum(call.args[0] == language for call in read.call_args_list), 1)
            self.assertEqual(sum(call.args[0] == symbol for call in read.call_args_list), 1)
            self.assertEqual({r["type"] for r in records}, {"text-table", "text-symbols"})

    def test_text_snapshot_parsers_match_their_path_wrappers(self) -> None:
        decoder = catalog.language_dat_decode
        with tempfile.TemporaryDirectory() as temp:
            language = Path(temp) / "authored.dat"
            language.write_bytes(authored_language())
            self.assertEqual(decoder.parse_lang_dat(language),
                             decoder.parse_lang_dat_bytes(language.read_bytes(), path=language))
            symbol = Path(temp) / "authored.stf"
            symbol.write_bytes(b"#define FIRST 123\r\n#define SECOND 123\n#define OTHER 99\r")
            self.assertEqual(decoder.parse_text_stf(symbol), decoder.parse_text_stf_bytes(symbol.read_bytes()))
            self.assertEqual(decoder.parse_text_stf_bytes(symbol.read_bytes()), {123: "FIRST", 99: "OTHER"})

    def test_symbol_input_over_the_limit_is_refused_before_parse(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            symbol = game / "data/MissionScripts/text/text.stf"
            symbol.parent.mkdir(parents=True)
            symbol.write_bytes(b"#" * 65)
            files = catalog.walk_install(game)
            with patch.object(catalog, "MAX_FILE_BYTES", 64):
                with self.assertRaisesRegex(ValueError, "admission limit"):
                    catalog.read_text_tables(game, files)

    def test_symbol_symlink_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            symbol = game / "data/MissionScripts/text/text.stf"
            symbol.parent.mkdir(parents=True)
            external = root / "authored-external"
            external.write_bytes(b"#define OUTSIDE 42\n")
            try:
                symbol.symlink_to(external)
            except OSError as error:
                self.skipTest(f"creating a symlink is unavailable: {error}")
            files = catalog.walk_install(game)
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                catalog.read_text_tables(game, files)

    def test_a_linked_directory_is_listed_as_non_regular_and_not_entered(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            (game / "data").mkdir(parents=True)
            (game / "data/kept.txt").write_bytes(b"kept\n")
            outside = root / "authored-outside"
            outside.mkdir()
            (outside / "inside.txt").write_bytes(b"inside\n")
            try:
                (game / "data/linked").symlink_to(outside, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"creating a directory symlink is unavailable: {error}")
            rows = {row["path"]: row for row in catalog.walk_install(game)}
            self.assertEqual(set(rows), {"data/kept.txt", "data/linked"})
            self.assertEqual((rows["data/linked"]["family"], rows["data/linked"]["size"]), ("non-regular", None))

    def test_a_folder_the_walk_cannot_list_is_refused_not_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            hidden = game / "data/hidden"
            hidden.mkdir(parents=True)
            (hidden / "inside.txt").write_bytes(b"inside\n")
            hidden.chmod(0)
            try:
                try:
                    os.listdir(hidden)
                except PermissionError:
                    pass
                else:
                    self.skipTest("this account can list a folder without permissions (root)")
                with self.assertRaisesRegex(catalog.CatalogInputError, "data/hidden: a folder the walk cannot list"):
                    catalog.walk_install(game)
            finally:
                hidden.chmod(0o755)

    def test_a_folder_that_lists_its_names_but_cannot_be_searched_is_refused_not_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "game"
            closed = game / "data/closed"
            closed.mkdir(parents=True)
            (closed / "inside.txt").write_bytes(b"inside\n")
            closed.chmod(0o444)  # its names list; its entries cannot be examined
            try:
                try:
                    (closed / "inside.txt").lstat()
                except PermissionError:
                    pass
                else:
                    self.skipTest("this account can search a folder without permissions (root)")
                with self.assertRaisesRegex(catalog.CatalogInputError, "data/closed: a folder the walk cannot search"):
                    catalog.walk_install(game)
            finally:
                closed.chmod(0o755)

    def test_case_colliding_text_inputs_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            folder = game / "data/MissionScripts/text"
            folder.mkdir(parents=True)
            (folder / "text.stf").write_bytes(b"#define FIRST 1\n")
            if (folder / "TEXT.STF").exists():
                self.skipTest("filesystem does not allow case-colliding filenames")
            (folder / "TEXT.STF").write_bytes(b"#define SECOND 2\n")
            with self.assertRaisesRegex(ValueError, "ambiguous text symbol table"):
                catalog.read_text_tables(game, catalog.walk_install(game))
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            folder = game / "data/language"
            folder.mkdir(parents=True)
            (folder / "english.dat").write_bytes(authored_language())
            if (folder / "ENGLISH.DAT").exists():
                self.skipTest("filesystem does not allow case-colliding filenames")
            (folder / "ENGLISH.DAT").write_bytes(authored_language())
            with self.assertRaisesRegex(ValueError, "ambiguous language table"):
                catalog.read_text_tables(game, catalog.walk_install(game))

    def test_admitted_read_refuses_a_path_replaced_during_the_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "selected"
            path.write_bytes(b"before")
            replacement = Path(temp) / "replacement"
            replacement.write_bytes(b"after!")
            actual_read = os.read
            def swap(fd: int, n: int) -> bytes:
                data = actual_read(fd, n)
                os.replace(replacement, path)
                return data
            with patch.object(catalog.os, "read", side_effect=swap):
                with self.assertRaisesRegex(ValueError, "changed while it was read"):
                    catalog.read_install_file(path)

    def test_admitted_read_refuses_same_size_edits_with_restored_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "selected"
            path.write_bytes(b"before")
            original = path.stat()
            actual_read = os.read
            def change(fd: int, n: int) -> bytes:
                data = actual_read(fd, n)
                _wait_for_ctime_tick(path.parent, original.st_ctime_ns)
                path.write_bytes(b"after!")
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                return data
            with patch.object(catalog.os, "read", side_effect=change):
                with self.assertRaisesRegex(ValueError, "changed while it was read"):
                    catalog.read_install_file(path)

    def test_generated_output_is_refused_by_the_public_safety_check(self) -> None:
        line = json.dumps({"id": "texture:x", catalog.GENERATED_MARKER: True})
        labels = {f.label for f in safety.content_signature_findings("notes/catalogue.jsonl", line)}
        self.assertIn("deny-generated-retail-catalogue", labels)
        labels = {f.label for f in safety.path_findings("local-data/content-catalog/assets.jsonl")}
        self.assertIn("deny-root", labels)


class TextureMipIdentityTests(unittest.TestCase):
    @staticmethod
    def dds(lower: bytes) -> bytes:
        # An authored two-level DXT1 texture: the top level has four blocks;
        # the 4x4 lower level has one. This fixture carries no game data.
        header = bytearray(dds_dxt1_4x4()[:128])
        struct.pack_into("<7I", header, 4, 124, 0xA1007, 8, 8, 32, 0, 2)
        struct.pack_into("<I", header, 108, 0x401008)
        return bytes(header) + b"TOP-MIP!" * 4 + lower

    def test_catalog_preserves_each_encoded_mip_identity_and_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            shelf = game / "data/resources/dxtntextures"
            shelf.mkdir(parents=True)
            first = self.dds(b"LOWER-1!")
            second = self.dds(b"LOWER-2!")
            paths = [shelf / "a.tga(0)A1R5G5B5.aya", shelf / "b.tga(0)A1R5G5B5.aya"]
            for path, data in zip(paths, (first, second)):
                path.write_bytes(aya(data))
            original = [path.read_bytes() for path in paths]
            files = [{"path": path.relative_to(game).as_posix(), "family": "dds-texture-dxtn"} for path in paths]
            records, _ = catalog.catalog_textures(game, files)
            repeated, _ = catalog.catalog_textures(game, files)
            self.assertEqual(records, repeated)
            mip0, mip1 = records[0]["texture"]["mips"]
            self.assertEqual(mip0, {"index": 0, "width": 8, "height": 8, "ddsOffset": 128, "length": 32,
                                    "sha256": hashlib.sha256(first[128:160]).hexdigest()})
            self.assertEqual(mip1, {"index": 1, "width": 4, "height": 4, "ddsOffset": 160, "length": 8,
                                    "sha256": hashlib.sha256(first[160:168]).hexdigest()})
            self.assertEqual(mip0["sha256"], records[1]["texture"]["mips"][0]["sha256"])
            self.assertNotEqual(mip1["sha256"], records[1]["texture"]["mips"][1]["sha256"])
            self.assertNotEqual(records[0]["sha256"], records[1]["sha256"])
            self.assertEqual([path.read_bytes() for path in paths], original)

    def test_malformed_dds_does_not_publish_partial_mip_identities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            path = game / "data/resources/dxtntextures/short.aya"
            path.parent.mkdir(parents=True)
            path.write_bytes(aya(self.dds(b"LOWER-1!")[:-1]))
            files = [{"path": path.relative_to(game).as_posix(), "family": "dds-texture-dxtn"}]
            [record], _ = catalog.catalog_textures(game, files)
            self.assertEqual(record["texture"]["status"], "malformed")
            self.assertEqual(record["texture"]["mips"], [])

    def test_raw_dds_header_fields_are_retained_without_guessing_original_art(self) -> None:
        rgba = bytearray(dds_dxt1_4x4()[:128])
        struct.pack_into("<7I", rgba, 4, 124, 0x100F, 1, 1, 4, 0, 0)
        struct.pack_into("<2I", rgba, 76, 32, 0x41)
        rgba[84:88] = b"\x13\x37\x00\xfe"  # raw bytes, unused when the fourCC flag is absent
        struct.pack_into("<5I", rgba, 88, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
        struct.pack_into("<2I", rgba, 108, 0x1000, 0)
        rgba = bytes(rgba) + b"\x01\x02\x03\xff"
        dxt = self.dds(b"LOWER-1!")
        unsupported = dxt[:84] + b"DX10" + dxt[88:]
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            shelf = game / "data/resources/dxtntextures"
            shelf.mkdir(parents=True)
            inputs = [("a.tga(0)A1R5G5B5.aya", dxt), ("b.tga(0)A8R8G8B8.aya", rgba),
                      ("short.aya", dxt[:-1]), ("unsupported.aya", unsupported), ("bad.aya", b"not a DDS")]
            for name, data in inputs:
                (shelf / name).write_bytes(aya(data))
            files = [{"path": (shelf / name).relative_to(game).as_posix(), "family": "dds-texture-dxtn"}
                     for name, _ in inputs]
            records, _ = catalog.catalog_textures(game, files)
            repeated, _ = catalog.catalog_textures(game, files)
        self.assertEqual(records, repeated)
        dxt_record, rgba_record, short, unsupported_record, bad = [r["texture"] for r in records]
        self.assertEqual(dxt_record["sourceFormatFromName"], "A1R5G5B5")
        self.assertEqual(dxt_record["storedFormat"], "DXT1")
        self.assertEqual(dxt_record["ddsHeader"], {
            "flags": 0xA1007, "pitchOrLinearSize": 32, "depth": 0, "declaredMipCount": 2,
            "caps1": 0x401008, "caps2": 0,
            "pixelFormat": {"flags": 4, "fourCCBytesHex": "44585431", "rgbBitCount": 0,
                            "rgbaMasks": [0, 0, 0, 0]},
        })
        self.assertEqual(rgba_record["status"], "valid")
        self.assertEqual(rgba_record["ddsHeader"]["pixelFormat"], {
            "flags": 0x41, "fourCCBytesHex": "133700fe", "rgbBitCount": 32,
            "rgbaMasks": [0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000],
        })
        self.assertEqual(short["status"], "malformed")
        self.assertEqual(short["ddsHeader"], dxt_record["ddsHeader"])
        self.assertEqual(short["mips"], [])
        self.assertEqual(unsupported_record["status"], "unsupported")
        self.assertEqual(unsupported_record["ddsHeader"]["pixelFormat"]["fourCCBytesHex"], "44583130")
        self.assertEqual(unsupported_record["mips"], [])
        self.assertIsNone(bad["ddsHeader"])
        self.assertFalse(any("authored for" in item for item in records[0]["upscale"]["suggestedTreatment"]))

    def test_header_schema_rejects_invalid_raw_fourcc_or_masks(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        header = schema["properties"]["texture"]["properties"]["ddsHeader"]
        valid = {"flags": 1, "pitchOrLinearSize": 0, "depth": 0, "declaredMipCount": 0, "caps1": 0, "caps2": 0,
                 "pixelFormat": {"flags": 0, "fourCCBytesHex": "00000000", "rgbBitCount": 0,
                                 "rgbaMasks": [0, 0, 0, 0]}}
        validator = jsonschema.Draft202012Validator({"$defs": schema["$defs"], **header})
        self.assertTrue(validator.is_valid(valid))
        self.assertTrue(validator.is_valid(None))
        self.assertFalse(validator.is_valid({**valid, "pixelFormat": {**valid["pixelFormat"], "fourCCBytesHex": "bad"}}))
        self.assertFalse(validator.is_valid({**valid, "pixelFormat": {**valid["pixelFormat"], "fourCCBytesHex": "00000000\n"}}))
        self.assertFalse(validator.is_valid({**valid, "pixelFormat": {**valid["pixelFormat"], "rgbaMasks": [0, 0, -1, 0]}}))

    def test_schema_rejects_an_invalid_mip_hash(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        mip_schema = schema["properties"]["texture"]["properties"]["mips"]["items"]
        # Resolve the same $defs used by the full asset schema.
        test_schema = {"$defs": schema["$defs"], **mip_schema}
        mip = {"index": 0, "width": 4, "height": 4, "ddsOffset": 128, "length": 8, "sha256": "bad"}
        self.assertFalse(jsonschema.Draft202012Validator(test_schema).is_valid(mip))


class TextureTreatmentSemanticsTests(unittest.TestCase):
    def test_alpha_association_is_the_admitted_format_convention_not_a_pixel_claim(self) -> None:
        for layout, expected in (("DXT1", None), ("DXT2", True), ("DXT3", False), ("DXT4", True), ("DXT5", False)):
            with self.subTest(layout=layout):
                meta = catalog.dds_census.texture_metadata(authored_dds(4, 4, fourcc=layout))
                self.assertEqual(meta["status"], "valid")
                upscale = catalog.texture_upscale(meta, None)
                self.assertIs(upscale["premultipliedAlpha"], expected)
                self.assertIs(upscale["compressed"], True)
                self.assertFalse(any("un-premultiply" in item for item in upscale["suggestedTreatment"]))
                if expected is True:
                    self.assertTrue(any("declares premultiplied alpha" in item for item in upscale["suggestedTreatment"]))
        for layout, payload in (("A1R5G5B5", bytes(2)), ("A8R8G8B8", bytes(4))):
            with self.subTest(layout=layout):
                meta = catalog.dds_census.texture_metadata(authored_rgb_dds(layout, 1, 1, payload))
                self.assertEqual(meta["status"], "valid")
                upscale = catalog.texture_upscale(meta, None)
                self.assertIsNone(upscale["premultipliedAlpha"])
                self.assertIs(upscale["compressed"], False)

    def test_rejected_formats_and_truncated_payloads_have_no_processing_recommendations(self) -> None:
        dxt1 = authored_dds(4, 4)
        cases = (("truncated DXT1", dxt1[:-1], "malformed"),
                 ("truncated DXT2", authored_dds(4, 4, fourcc="DXT2")[:-1], "malformed"),
                 ("DX10", dxt1[:84] + b"DX10" + dxt1[88:], "unsupported"),
                 ("unknown FourCC", dxt1[:84] + b"ZZZZ" + dxt1[88:], "unsupported"),
                 ("unsupported cube DXT4", authored_dds(4, 4, fourcc="DXT4")[:112]
                  + struct.pack("<I", 0x200) + authored_dds(4, 4, fourcc="DXT4")[116:], "unsupported"))
        for name, raw, status in cases:
            with self.subTest(case=name):
                meta = catalog.dds_census.texture_metadata(raw)
                self.assertEqual(meta["status"], status)
                upscale = catalog.texture_upscale(meta, "A1R5G5B5")
                self.assertIsNone(upscale["compressed"])
                self.assertIsNone(upscale["premultipliedAlpha"])
                self.assertEqual(upscale["alpha"], "unknown")
                self.assertEqual(upscale["mipLevels"], 0)
                self.assertEqual(upscale["suggestedTreatment"], [])

    def test_out_of_range_uv_does_not_recommend_processing_rejected_texture(self) -> None:
        meta = catalog.dds_census.texture_metadata(authored_dds(4, 4)[:-1])
        texture = {"id": "texture:test", "texture": {"status": meta["status"]},
                   "upscale": catalog.texture_upscale(meta, None)}
        desc = {"id": "desc:test", "relationships": [{"type": "pixels-from", "target": "texture:test"}]}
        mesh = {"id": "mesh:test", "relationships": [{"type": "uses-texture", "target": "desc:test", "slot": 0}],
                "mesh": {"textures": [{"slot": 0, "uvRange": [0., 0., 2., 2.]}]}}
        catalog.apply_tiling([mesh], [desc], [texture])
        self.assertEqual(texture["upscale"]["suggestedTreatment"], [])
        self.assertEqual(texture["upscale"]["tiling"]["uvRange"], [0., 0., 2., 2.])
        valid = catalog.dds_census.texture_metadata(authored_dds(4, 4))
        texture["texture"]["status"] = valid["status"]
        texture["upscale"] = catalog.texture_upscale(valid, None)
        catalog.apply_tiling([mesh], [desc], [texture])
        self.assertTrue(any("sampler address modes" in item for item in texture["upscale"]["suggestedTreatment"]))
        self.assertFalse(any("(wrap)" in item for item in texture["upscale"]["suggestedTreatment"]))

    def test_upscale_schema_admits_explicit_unknowns(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator({"$defs": schema["$defs"], **schema["properties"]["upscale"]})
        for raw in (authored_dds(4, 4)[:-1], authored_dds(4, 4, fourcc="DXT4"),
                    authored_rgb_dds("A8R8G8B8", 1, 1, bytes(4))):
            upscale = catalog.texture_upscale(catalog.dds_census.texture_metadata(raw), None)
            self.assertTrue(validator.is_valid(upscale), list(validator.iter_errors(upscale)))


def texb_field(raw: bytes) -> bytes:
    """A 128-byte TEXB name field holding exactly ``raw`` then NULs (``raw`` itself may fill all 128 bytes)."""
    assert len(raw) <= 128
    return raw.ljust(128, b"\0")


def multi_texture_mesh(name: str, fields: list[bytes]) -> bytes:
    """An authored CMSH whose texture table holds one TEXB per entry of ``fields`` (each exactly 128 bytes)."""
    stream = bytearray(mesh_fixtures._catalog_stream(name=name))
    assert stream[380:384] == b"CMST" and stream[588:592] == b"MESP"      # the layout this surgery relies on
    stream[12:16] = struct.pack("<I", len(fields))
    entry = bytearray(36)
    struct.pack_into("<I", entry, 8, 1)                                   # one frame per slot
    lanes = struct.pack("<5f", 1.0, 0.0, 0.25, 1.0, 1.0)
    assert all(len(f) == 128 for f in fields)
    return (bytes(stream[:380]) + chunk(b"CMST", bytes(entry) * len(fields))
            + b"".join(chunk(b"MSHT", chunk(b"TEXB", lanes + f)) for f in fields) + bytes(stream[588:]))


class TexbNameIdentityTests(unittest.TestCase):
    """The 128-byte TEXB name: an unreadable field is unknown, a stored empty name is known to be empty, and neither is
    given a format or joined to a descriptor. The distinction survives the slot record, the uses-texture relationship, the
    unloaded-name link, the tiling roll-up, the coverage counts and the schema."""

    GOOD = b"meshtex\\skin.tga"
    BOUNDARY = ("meshtex\\" + "y" * 119).encode()          # 127 characters, then the NUL: still readable
    UNTERMINATED = ("meshtex\\" + "x" * 120).encode()       # 128 bytes, no NUL: the field is not a name
    INVALID = b"meshtex\\sk\xffn.tga"
    SKIN = "texture:data/resources/dxtntextures/meshtex%skin.tga(0)a1r5g5b5.aya"
    LOADED = {          # stem -> TEXB name fields; every one of these meshes is loaded by archive 104
        "texb_good": [GOOD],
        "texb_after_nul": [GOOD + b"\0" + b"junk after the terminator"],
        "texb_boundary": [BOUNDARY],
        "texb_unterminated": [UNTERMINATED],
        "texb_invalid": [INVALID],
        "texb_empty": [b""],
        "texb_empty_junk": [b"\0leftover bytes"],
        "texb_short": [b"tex"],
        "texb_mixed": [GOOD, UNTERMINATED, b"", INVALID],
    }
    UNLOADED = {        # loaded by no archive: only the unloaded-name link looks at these
        "texb_unloaded": [b"unused.tga", UNTERMINATED, b"", INVALID, b"tex"],
    }

    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            authored_install(game)
            resources = game / "data/resources"
            for stem, fields in {**cls.LOADED, **cls.UNLOADED}.items():
                stream = multi_texture_mesh(stem, [texb_field(f) for f in fields])
                (resources / "meshes" / f"m_{stem}.msh.aya").write_bytes(aya(stream))
            (resources / "104_res_PC.aya").write_bytes(aya(
                chunk(b"LVLR", struct.pack("<I", 104)) + chunk(b"TARG", struct.pack("<I", 1)) + chunk(b"AYAD", bytes(24))
                + text_record("meshtex\\skin.tga", requested=1, levels=-1)
                + text_record(cls.BOUNDARY.decode(), requested=1, levels=-1)
                + text_record("tex", requested=1, levels=-1)              # bait for a name too short to have a suffix
                + b"".join(named_mesh_record(stem + ".msh") for stem in cls.LOADED)))
            cls.catalog = catalog.build_catalog(game, None)
        cls.coverage = catalog.build_coverage(cls.catalog)
        cls.assets = {a["id"]: a for a in cls.catalog["assets"]}

    def mesh(self, stem: str) -> dict:
        return self.assets[f"mesh:data/resources/meshes/m_{stem}.msh.aya"]

    def uses(self, stem: str) -> list[dict]:
        return [r for r in self.mesh(stem)["relationships"] if r["type"] == "uses-texture"]

    def test_slot_records_keep_unknown_and_empty_apart(self) -> None:
        sha = lambda raw: hashlib.sha256(raw).hexdigest()
        expected = {                       # stem -> [(name, status, hash, requestedFormat)]
            "texb_good": [("meshtex\\skin.tga", "utf8-decoded", sha(self.GOOD), 1)],
            "texb_after_nul": [("meshtex\\skin.tga", "utf8-decoded", sha(self.GOOD), 1)],
            "texb_boundary": [(self.BOUNDARY.decode(), "utf8-decoded", sha(self.BOUNDARY), 1)],
            "texb_unterminated": [(None, "unterminated", None, None)],
            "texb_invalid": [(None, "invalid-utf8", sha(self.INVALID), None)],
            "texb_empty": [("", "empty", sha(b""), None)],
            "texb_empty_junk": [("", "empty", sha(b""), None)],
            "texb_short": [("tex", "utf8-decoded", sha(b"tex"), None)],
            "texb_mixed": [("meshtex\\skin.tga", "utf8-decoded", sha(self.GOOD), 1), (None, "unterminated", None, None),
                           ("", "empty", sha(b""), None), (None, "invalid-utf8", sha(self.INVALID), None)],
        }
        for stem, slots in expected.items():
            with self.subTest(stem):
                got = [(s["name"], s["nameStatus"], s["nameBytesSha256"], s["requestedFormat"])
                       for s in self.mesh(stem)["mesh"]["textures"]]
                self.assertEqual(slots, got)
                self.assertEqual(list(range(len(slots))), [s["slot"] for s in self.mesh(stem)["mesh"]["textures"]])

    def test_only_a_readable_classifiable_name_is_joined(self) -> None:
        expected = {                        # stem -> [(relationship status, has a target, targetName, targetNameStatus, requestedFormat)]
            "texb_good": [("resolved", True, "meshtex\\skin.tga", "utf8-decoded", 1)],
            "texb_after_nul": [("resolved", True, "meshtex\\skin.tga", "utf8-decoded", 1)],
            "texb_boundary": [("resolved", True, self.BOUNDARY.decode(), "utf8-decoded", 1)],
            "texb_unterminated": [("unknown-name", False, None, "unterminated", None)],
            "texb_invalid": [("unknown-name", False, None, "invalid-utf8", None)],
            "texb_empty": [("empty-name", False, "", "empty", None)],
            "texb_empty_junk": [("empty-name", False, "", "empty", None)],
            "texb_short": [("unresolved", False, "tex", "utf8-decoded", None)],
            "texb_mixed": [("resolved", True, "meshtex\\skin.tga", "utf8-decoded", 1),
                           ("unknown-name", False, None, "unterminated", None),
                           ("empty-name", False, "", "empty", None),
                           ("unknown-name", False, None, "invalid-utf8", None)],
        }
        for stem, rels in expected.items():
            with self.subTest(stem):
                got = [(r["status"], bool(r["target"] or r.get("targets")), r["targetName"], r["targetNameStatus"],
                        r["requestedFormat"]) for r in self.uses(stem)]
                self.assertEqual(rels, got)
                self.assertEqual(list(range(len(rels))), [r["slot"] for r in self.uses(stem)])

    def test_a_name_too_short_for_a_suffix_does_not_join_the_descriptor_of_the_same_name(self) -> None:
        # The loader reads the suffix from byte 8; "tex" has none, so a descriptor literally named "tex" is not its target.
        desc = [a for a in self.catalog["assets"] if a["type"] == "texture-descriptor"
                and a["textureDescriptor"]["name"] == "tex"]
        self.assertEqual(1, len(desc))
        self.assertFalse(any(r["target"] == desc[0]["id"] or desc[0]["id"] in (r.get("targets") or [])
                             for a in self.catalog["assets"] for r in a["relationships"] if r["type"] == "uses-texture"))
        self.assertNotIn(self.mesh("texb_short")["id"], desc[0].get("referencedBy", []))

    def test_bytes_after_the_terminator_are_not_part_of_the_identity(self) -> None:
        good, after = self.mesh("texb_good")["mesh"]["textures"][0], self.mesh("texb_after_nul")["mesh"]["textures"][0]
        self.assertEqual((good["name"], good["nameBytesSha256"]), (after["name"], after["nameBytesSha256"]))
        self.assertEqual(self.uses("texb_good")[0]["target"], self.uses("texb_after_nul")[0]["target"])
        empty, junk = self.mesh("texb_empty")["mesh"]["textures"][0], self.mesh("texb_empty_junk")["mesh"]["textures"][0]
        self.assertEqual((empty["name"], empty["nameStatus"], empty["nameBytesSha256"]),
                         (junk["name"], junk["nameStatus"], junk["nameBytesSha256"]))

    def test_unreadable_and_empty_slots_never_reach_a_texture(self) -> None:
        skin = self.assets[self.SKIN]
        not_texture_users = [self.mesh(s)["id"] for s in ("texb_unterminated", "texb_invalid", "texb_empty", "texb_empty_junk",
                                                          "texb_short", "texb_unloaded")]
        self.assertTrue(set(not_texture_users).isdisjoint(skin.get("referencedBy", [])))
        every = [a for a in self.catalog["assets"] if a["type"] == "texture"]
        for texture in every:
            self.assertTrue(set(not_texture_users).isdisjoint(texture.get("referencedBy", [])), texture["id"])
        # the roll-up counts exactly the relationships that name a descriptor, and the mixed mesh adds one binding, not four
        bound = sum(1 for a in self.catalog["assets"] if a["type"] == "mesh" for r in a["relationships"]
                    if r["type"] == "uses-texture" and (r["target"] or r.get("targets")))
        self.assertEqual(bound, sum(1 for a in self.catalog["assets"] if a["type"] == "mesh" for r in a["relationships"]
                                    if r["type"] == "uses-texture" and r["status"] in ("resolved", "resolved-per-archive")))
        self.assertEqual(1, sum(1 for r in self.uses("texb_mixed") if r["target"] or r.get("targets")))

    def test_tiling_takes_no_uv_range_from_a_slot_without_a_readable_name(self) -> None:
        meta = catalog.dds_census.texture_metadata(authored_dds(4, 4))
        texture = {"id": "texture:test", "texture": {"status": meta["status"]}, "upscale": catalog.texture_upscale(meta, None)}
        desc = {"id": "desc:test", "relationships": [{"type": "pixels-from", "target": "texture:test"}]}
        known = {"id": "mesh:known", "relationships": [{"type": "uses-texture", "target": "desc:test", "slot": 0}],
                 "mesh": {"textures": [{"slot": 0, "uvRange": [0., 0., 1., 1.]}]}}
        # Slots bound with a wide UV range but with no readable name: they carry no target, so they cannot widen the texture's range.
        unknown = {"id": "mesh:unknown", "mesh": {"textures": [{"slot": 0, "uvRange": [0., 0., 9., 9.]},
                                                                {"slot": 1, "uvRange": [-9., -9., 1., 1.]},
                                                                {"slot": 2, "uvRange": [0., 0., 7., 7.]}]},
                   "relationships": [{"type": "uses-texture", "target": None, "status": "unknown-name", "slot": 0},
                                     {"type": "uses-texture", "target": None, "status": "empty-name", "slot": 1},
                                     {"type": "uses-texture", "target": None, "status": "unresolved", "slot": 2}]}
        catalog.apply_tiling([known, unknown], [desc], [texture])
        self.assertEqual([0., 0., 1., 1.], texture["upscale"]["tiling"]["uvRange"])
        self.assertEqual(1, texture["upscale"]["tiling"]["meshes"])
        self.assertEqual("within-0-1", texture["upscale"]["tiling"]["status"])

    def test_an_unloaded_mesh_with_unreadable_names_neither_breaks_nor_matches_a_file(self) -> None:
        # link_unloaded_mesh_names keys slots by folded name: an unknown (None) name must be skipped, and empty and short
        # names must not become keys that a file could match.
        unused = self.assets["texture:data/resources/dxtntextures/unused.tga(0)a1r5g5b5.aya"]
        owners = [r for r in unused["relationships"] if r["type"] == "same-name-as-mesh-slot"]
        self.assertEqual(1, len(owners))
        self.assertEqual([self.mesh("texb_unloaded")["id"]], owners[0]["targets"])
        statuses = [s["nameStatus"] for s in self.mesh("texb_unloaded")["mesh"]["textures"]]
        self.assertEqual(["utf8-decoded", "unterminated", "empty", "invalid-utf8", "utf8-decoded"], statuses)
        self.assertEqual(["unresolved", "unknown-name", "empty-name", "unknown-name", "unresolved"],
                         [r["status"] for r in self.uses("texb_unloaded")])
        self.assertFalse(any(r["target"] or r.get("targets") for r in self.uses("texb_unloaded")))

    def test_coverage_counts_every_slot_name_status(self) -> None:
        counts = self.coverage["meshTextureNameStatus"]
        recount = collections.Counter(s["nameStatus"] for a in self.catalog["assets"] if a["type"] == "mesh"
                                      for s in a["mesh"]["textures"])
        self.assertEqual(dict(recount), counts)
        # unterminated: unterminated, mixed, unloaded; invalid: invalid, mixed, unloaded; empty: empty, empty_junk, mixed, unloaded
        self.assertEqual((3, 3, 4), (counts["unterminated"], counts["invalid-utf8"], counts["empty"]))
        relationship_status = self.coverage["relationshipStatus"]["uses-texture"]
        self.assertEqual(6, relationship_status["unknown-name"])           # one relationship per unterminated or invalid slot
        self.assertEqual(4, relationship_status["empty-name"])             # one per empty slot

    def test_the_adversarial_records_validate_against_the_schema(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for stem in (*self.LOADED, *self.UNLOADED):
            with self.subTest(stem):
                validator.validate({**self.mesh(stem), catalog.GENERATED_MARKER: True})
        # the schema itself rejects an unknown status and a name that is neither text nor null
        bad = json.loads(json.dumps(self.mesh("texb_mixed")))
        bad["mesh"]["textures"][1]["nameStatus"] = "mostly-empty"
        self.assertFalse(validator.is_valid({**bad, catalog.GENERATED_MARKER: True}))
        bad = json.loads(json.dumps(self.mesh("texb_mixed")))
        bad["mesh"]["textures"][1]["name"] = 7
        self.assertFalse(validator.is_valid({**bad, catalog.GENERATED_MARKER: True}))
        bad = json.loads(json.dumps(self.mesh("texb_mixed")))
        del bad["mesh"]["textures"][2]["nameStatus"]
        self.assertFalse(validator.is_valid({**bad, catalog.GENERATED_MARKER: True}))


class SourceFileCoverageTests(unittest.TestCase):
    def test_absent_status_is_not_reported_as_parsed(self):
        self.assertEqual(catalog.asset_report_status({"file": {"lines": 2}}), "not-recorded")
        self.assertEqual(catalog.asset_report_status({"mesh": {"status": None}}), "not-recorded")
        self.assertEqual(catalog.asset_report_status({"texture": {"status": "valid"}}), "valid")

    def test_counts_unique_files_and_only_explicit_resolved_targets(self):
        files = [
            {"path": "data/a", "size": 100, "family": "ogg-music"},
            {"path": "data/b", "size": 50, "family": "ogg-music"},
            {"path": "data/c", "size": 11, "family": "unclassified"},
        ]
        assets = [
            {"id": "a", "source": {"container": "data/a"}, "relationships": [
                {"status": "resolved", "target": "b"},
                {"status": "unresolved", "target": "a"},
                {"status": "resolved", "target": None},
            ]},
            {"id": "a-child", "source": {"container": "data/a"}, "relationships": []},
            {"id": "b", "source": {"container": "DATA/B"}, "relationships": []},
            {"id": "elsewhere", "source": {"container": "elsewhere"}, "relationships": []},
        ]
        report = catalog.build_source_file_coverage(files, assets)
        self.assertEqual(report["eligibleFiles"], 3)
        self.assertEqual(report["unmatchedRecordSources"], 1)
        by_family = {entry["family"]: entry for entry in report["families"]}
        self.assertEqual(by_family["ogg-music"]["files"], 2)
        self.assertEqual(by_family["ogg-music"]["bytes"], 150)
        self.assertEqual(by_family["ogg-music"]["filesWithRecords"], 2)
        self.assertEqual(by_family["ogg-music"]["bytesInFilesWithRecords"], 150)
        self.assertEqual(by_family["ogg-music"]["filesWithResolvedIncomingRelationship"], 1)
        self.assertEqual(by_family["ogg-music"]["bytesInFilesWithResolvedIncomingRelationship"], 50)
        self.assertEqual(by_family["unclassified"]["filesWithRecords"], 0)
        self.assertIn("does not prove a full decode or runtime use", report["limits"])

    def test_partial_inputs_duplicate_ids_and_ambiguous_paths_are_conservative(self):
        self.assertEqual(catalog.build_source_file_coverage(None, []), {"status": "not-recorded"})
        self.assertEqual(catalog.build_source_file_coverage([], [])["eligibleFiles"], 0)
        files = [
            {"path": "a", "size": 5, "family": "ogg-music"},
            {"path": "A", "size": 7, "family": "ogg-music"},
            {"path": "dup", "size": 3, "family": "ogg-music"},
            {"path": "dup", "size": 4, "family": "ogg-music"},
            {"path": "link", "size": None, "family": "non-regular"},
            {"path": "bad", "size": -1, "family": "ogg-music"},
            None,
        ]
        assets = [
            {"id": "same", "source": {"container": "a"}, "relationships": [
                {"status": "resolved", "target": "same"}]},
            {"id": "same", "source": {"container": "A"}, "relationships": []},
            {"id": "dup", "source": {"container": "dup"}},
            {"id": "unknown"},
        ]
        report = catalog.build_source_file_coverage(files, assets)
        self.assertEqual(report["eligibleFiles"], 2)
        self.assertEqual(report["excludedDuplicatePathEntries"], 2)
        self.assertEqual(report["excludedNonRegularEntries"], 1)
        self.assertEqual(report["excludedInvalidEntries"], 2)
        self.assertEqual(report["ambiguousRecordSources"], 1)
        self.assertEqual(report["unmatchedRecordSources"], 1)
        self.assertEqual(report["families"][0]["filesWithRecords"], 2)
        self.assertEqual(report["families"][0]["filesWithResolvedIncomingRelationship"], 0)

    def test_case_ambiguous_source_is_not_attributed(self):
        files = [
            {"path": "Case/a", "size": 5, "family": "ogg-music"},
            {"path": "case/a", "size": 7, "family": "ogg-music"},
        ]
        assets = [{"id": "a", "source": {"container": "CASE/A"}, "relationships": []}]
        report = catalog.build_source_file_coverage(files, assets)
        self.assertEqual(report["ambiguousRecordSources"], 1)
        self.assertEqual(report["families"][0]["filesWithRecords"], 0)

    def test_output_stays_aggregated_and_does_not_contain_source_paths(self):
        files = [{"path": f"private-example-{n}", "size": 1, "family": f"unknown-{n}"}
                 for n in range(200)]
        report = catalog.build_source_file_coverage(files, [])
        self.assertEqual(len(report["families"]), 1)
        self.assertEqual(report["families"][0]["family"], "unclassified")
        self.assertEqual(report["families"][0]["files"], 200)
        self.assertNotIn("private-example", json.dumps(report))
        self.assertLess(len(json.dumps(report)), 1500)


class FullAuditRegressionTests(unittest.TestCase):
    """Targeted regression tests for every physics, particle, emitter, script, imposter, image and code-ref fix."""

    def test_all_nine_physics_kinds_building_rubble_weapon_icon_and_text_links(self) -> None:
        import media_readers_tests as media_fixtures
        import particle_set_walk_tests as psw_fixtures
        import physics_values_decode_tests as pvd_fixtures
        t = pvd_fixtures.text
        phys = pvd_fixtures.script(
            # 1: unit (UB_BUILDING=8, omits ".msh", plus child unit inheriting UB_BUILDING via basedOn)
            (1, "Base Unit", [(8, struct.pack("<i", 3)), (9, t("authored.msh")), (10, t("Boom"))]),
            (1, "Bunker", [(39, t("Base Unit")), (8, struct.pack("<i", 8)), (9, t("bunker")),
                           (7, t("Shared") + t("GunA") + struct.pack("<i", 0)),
                           (18, t("Squad Spawner") + t("SpawnerA") + struct.pack("<i", 0)),
                           (27, t("Turret") + struct.pack("<i", 0)), (10, t("Boom")),
                           (12, t("spark")), (54, t("engine"))]),
            (1, "Bunker Child", [(39, t("Bunker")), (9, t("bunker"))]),
            # 2: weapon (same name "Shared" as weapon-mode and round; icon + languageName=1 -> 0xfe0572)
            (2, "Shared", [(1, struct.pack("<i", 0) + t("Shared")), (5, t("Weapon Gun")), (11, struct.pack("<i", 1))]),
            # 3: weapon-mode ("Shared", links round "Shared", clip shell-casing mesh + muzzleEffect + launchSound)
            (3, "Shared", [(2, t("Shared")), (6, t("Spark")), (15, t("authored.msh")), (24, t("Engine"))]),
            # 4: round ("Shared", links mesh + effect + explosion)
            (4, "Shared", [(8, t("Spark")), (9, t("Boom")), (36, t("authored.msh"))]),
            # 5: spawner (links unit)
            (5, "Squad Spawner", [(1, t("Base Unit"))]),
            # 6: explosion (duplicated name: second must be shadowed with foundByName=False)
            (6, "Boom", [(2, t("Spark")), (10, t("Engine"))]),
            (6, "Boom", [(2, t("Spark"))]),
            # 7: component (links mesh + weapon + explosion)
            (7, "Turret", [(3, t("authored.msh")), (2, t("Shared") + t("GunA") + struct.pack("<i", 0)), (4, t("Boom"))]),
            # 8: feature
            (8, "Rock", [(2, t("authored.msh")), (3, t("Boom"))]),
            # 9: hazard
            (9, "Lava", [(2, t("Spark"))]),
        )
        # Valid strict particle set with PD_MESH, default Blend_Mode=0 texture, REFERENCE, FLOAT_REFERENCE
        main_par = psw_fixtures.particle_set(
            (1, "Spark", [r"Texture C:\dev\Onslaught2\data\textures\Particle\spark.tga", "Colour_Range Fire"]),
            (5, "Fire", ["Start_Red 255.0 Wobble", "Use_End 1"]),
            (10, "Wobble", ["Param_A 1.0 NONE", "Param_Function 2"]),
            (11, "Shard", [r"Mesh C:\dev\Onslaught2\data\meshes\authored.msh", "Impact_Spawnee spark"]),
        )
        fe_par = psw_fixtures.particle_set((1, "FE Spark", ["Blend_Mode 1"]))
        # English language table containing weapon languageName case 1 (0x00FE0572) and AddHelpMessage id 2302408
        wtext = "Vulcan\0".encode("utf-16le")
        htext = "Help\0".encode("utf-16le")
        lang = (struct.pack("<III", 0xFFFFFFBB, 3, 2)
                + struct.pack("<III", 0x00FE0572, 0, 0xFFFFFFFF)
                + struct.pack("<III", 2302408, len(wtext) // 2, 0xFFFFFFFF)
                + struct.pack("<I", len(wtext) + len(htext)) + wtext + htext + struct.pack("<I", 0))
        # Mesh with a '_Spark' effect emitter (CRTMesh::Init)
        em_payload = mesh_fixtures.mesh_fixtures.MeshEmitterBindingTests._payload(("_Spark", 1, 0))
        em_mesh = mesh_fixtures._catalog_stream(name="emitted.msh", emitters=em_payload, emitter_count=1)
        # Script exercising SpawnThing(..., ""), SpawnParticle, EnableWeapon, EnableSpawner, NumContained, SetGoodieState, AddHelpMessage
        def typed_script(name: str, calls: list[tuple[str, list]]) -> dict:
            symbols, code = [], []
            for native, args in calls:
                for value in args:
                    if isinstance(value, list):
                        dtype = 6
                    elif isinstance(value, int):
                        dtype = 1
                    else:
                        dtype = 3
                    symbols.append({"name": f"v{len(symbols)}", "dataType": dtype, "value": value,
                                    "symbolType": 0, "index": 0, "flag": 0})
                    code.append([worlddec.OP_PUSH, len(symbols) - 1])
                code.append([worlddec.OP_CALL, named.NATIVE_INDEX[native] | len(args) << 8])
            return {"name": name, "trailer": "00" * 10,
                    "code": {"instructions": code, "eventPCs": [-1] * worlddec.NUM_SCRIPT_EVENTS, "symbols": symbols,
                             "nextSymbolIndex": len(symbols), "eventFunctions": [], "tail": [0, 0]}}

        script_body = typed_script("AuditScript", [
            ("SpawnThing", ["Base Unit", "Spawner", 1, ""]),
            ("SpawnParticle", ["spark", [0.0, 0.0, 0.0]]),
            ("EnableWeapon", ["shared"]),
            ("EnableSpawner", ["squad spawner"]),
            ("NumContained", ["Base Unit"]),
            ("SetGoodieState", [4, 2]),
            ("AddHelpMessage", [2302408]),
            ("AddHelpMessage", [999999]),
        ])
        level_wrld = (chunk(b"WDAT", struct.pack("<ii", -1, 205))
                      + chunk(b"RLWD", named.body([named.marker(27, script="AuditScript")], scripts=(script_body,))))
        level_arc = resource_archive(chunk(b"WRES", chunk(b"WRLD", level_wrld)))
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as decomp_temp:
            game = Path(temp)
            authored_install(game)
            (game / "data/default physics.dat").write_bytes(phys)
            (game / "data/ParticleSets/MainSet.par").write_bytes(main_par)
            (game / "data/ParticleSets/Frontend.par").write_bytes(fe_par)
            (game / "data/language").mkdir(parents=True, exist_ok=True)
            (game / "data/language/english.dat").write_bytes(lang)
            (game / "data/sounds/sounds.sfx").write_bytes(tables.sfx([("Engine", "Units\\engine", 30, True, False)]))
            (game / "data/sounds/sounds_english_pc.xap").write_bytes(xap_fixtures.bank([("Units\\engine", 4, bytes(1))]))
            (game / "data/resources/meshes/m_bunker.msh.aya").write_bytes(aya(mesh_stream()))
            (game / "data/resources/meshes/m_m-b-rubble.msh.aya").write_bytes(aya(mesh_stream()))
            (game / "data/resources/meshes/m_emitted.msh.aya").write_bytes(aya(em_mesh))
            (game / "data/resources/100_res_PC.aya").write_bytes(resource_archive(
                text_record("meshtex\\skin.tga"), named_mesh_record("authored.msh"),
                text_record("Particle\\spark.tga", requested=5, levels=1),
                text_record("hud\\Weapon Gun.tga", requested=4, levels=-1),
                imposter_chunk()))
            (game / "data/resources/205_res_PC.aya").write_bytes(level_arc)
            (game / "data/MissionScripts/level205").mkdir(parents=True, exist_ok=True)
            (game / "data/MissionScripts/level205/AuditScript.msl").write_bytes(b"// audit\n")
            (game / "data/textures").mkdir(parents=True, exist_ok=True)
            (game / "data/textures/splash.tga").write_bytes(media_fixtures.tga_file(16, 12))
            # Dial.raw: 2 non-empty frames (<4), frame 2 empty sentinel (>=4), frame 3 trailing
            (game / "data/Dial.raw").write_bytes(
                bytes([0] * 10 + [4] * 246) + bytes([2] * 5 + [5] * 251) + bytes([4] * 256) + bytes([6] * 256))
            (game / "data/video/ltlogo.vid").write_bytes(bink_file())
            decomp = Path(decomp_temp)
            (decomp / "src").mkdir(parents=True)
            (decomp / "src/System.cpp").write_text(
                'void CSystem::Init()\t// FUNCTION: 0x004efb10\n{\n'
                '\tCDXTexture::FindTexture("splash.tga", 0, 0, 1, 1, 1);\n'
                '\tCDXTexture::FindTexture("Dial.raw", 0, 0, 1, 1, 1);\n'
                '\tFMV.PlayFullscreen("ltlogo");\n'
                '\t// FMV.PlayFullscreen("test");\n'
                '\tPARTICLE_SET.GetPD("spark");\n}\n', encoding="latin-1")
            (decomp / "src/FEPMain.cpp").write_text(
                'void CFEPMain::Init()\t// FUNCTION: 0x00450000\n{\n'
                '\tPARTICLE_SET.FindByName("fe spark");\n}\n', encoding="latin-1")
            cat = catalog.build_catalog(game, decomp)
            cov = catalog.build_coverage(cat)
        by_id = {a["id"]: a for a in cat["assets"]}
        # 1. All 9 physics statement kinds are catalogued distinctly with exact byte offsets & relationships.
        defs = [a for a in cat["assets"] if a["type"] == "definition"]
        self.assertEqual(len(defs), 12)
        self.assertEqual({d["definition"]["kind"] for d in defs}, set(catalog.pvd.STATEMENT_KINDS.values()))
        self.assertTrue(by_id["definition:explosion:boom"]["definition"]["foundByName"])
        self.assertFalse(by_id["definition:explosion:boom#1"]["definition"]["foundByName"])
        bunker = by_id["definition:unit:bunker"]
        bunker_rels = {(r["type"], r.get("role"), r["target"]) for r in bunker["relationships"]}
        self.assertIn(("uses-mesh", "mesh", "mesh:data/resources/meshes/m_bunker.msh.aya"), bunker_rels)
        self.assertIn(("uses-mesh", "rubble", "mesh:data/resources/meshes/m_m-b-rubble.msh.aya"), bunker_rels)
        # Child unit inheriting UB_BUILDING via basedOn also appends .msh and links rubble.
        child_rels = {(r["type"], r.get("role"), r["target"]) for r in by_id["definition:unit:bunker child"]["relationships"]}
        self.assertIn(("uses-mesh", "mesh", "mesh:data/resources/meshes/m_bunker.msh.aya"), child_rels)
        self.assertIn(("uses-mesh", "rubble", "mesh:data/resources/meshes/m_m-b-rubble.msh.aya"), child_rels)
        # weapon-mode.clip links a shell-casing mesh (not a weapon-mode).
        wm_rels = {(r["type"], r.get("role"), r["target"]) for r in by_id["definition:weapon-mode:shared"]["relationships"]}
        self.assertIn(("uses-mesh", "clip", "mesh:data/resources/meshes/m_authored.msh.aya"), wm_rels)
        self.assertIn(("based-on", "basedOn", "definition:unit:base unit"), bunker_rels)
        self.assertIn(("uses-weapon", "weapon", "definition:weapon:shared"), bunker_rels)
        self.assertIn(("uses-spawner", "spawner", "definition:spawner:squad spawner"), bunker_rels)
        self.assertIn(("uses-component", "component", "definition:component:turret"), bunker_rels)
        self.assertIn(("uses-effect", "trails", "effect:data/particlesets/mainset.par#0"), bunker_rels)
        self.assertIn(("uses-sound-effect", "noise", "sound-effect:data/sounds/sounds.sfx#0"), bunker_rels)
        wep = by_id["definition:weapon:shared"]
        wep_rels = {(r["type"], r.get("role"), r["status"], r["target"]) for r in wep["relationships"]}
        self.assertIn(("uses-weapon-mode", "chargeMode", "resolved", "definition:weapon-mode:shared"), wep_rels)
        self.assertIn(("uses-text", "weapon-name", "resolved", catalog.TEXT_TABLE_ID), wep_rels)
        self.assertTrue(any(r["type"] == "uses-texture" and r["status"] == "resolved"
                            and r.get("role") == "weapon-icon" for r in wep["relationships"]))
        # 2. Strict particle walk: exact byte offsets, default Blend_Mode=0 -> fmt 5, PD_MESH, internal refs & float refs.
        spark = by_id["effect:data/particlesets/mainset.par#0"]
        self.assertEqual((spark["effect"]["status"], spark["effect"]["descriptorTypeName"]), ("parsed", "SimpleSprite"))
        self.assertGreater(spark["source"]["length"], 0)
        spark_tex = [r for r in spark["relationships"] if r["type"] == "uses-texture"][0]
        self.assertEqual((spark_tex["status"], spark_tex["requestedFormat"]), ("resolved", 5))
        fire = by_id["effect:data/particlesets/mainset.par#1"]
        self.assertIn(("uses-effect", "Start_Red", "effect:data/particlesets/mainset.par#2"),
                      {(r["type"], r.get("role"), r["target"]) for r in fire["relationships"]})
        shard = by_id["effect:data/particlesets/mainset.par#3"]
        shard_rels = {(r["type"], r["target"]) for r in shard["relationships"]}
        self.assertIn(("uses-mesh", "mesh:data/resources/meshes/m_authored.msh.aya"), shard_rels)
        self.assertIn(("uses-effect", "effect:data/particlesets/mainset.par#0"), shard_rels)
        # 3. Mesh '_' emitter links to MainSet.par.
        em_rec = by_id["mesh:data/resources/meshes/m_emitted.msh.aya"]
        self.assertEqual(em_rec["mesh"]["effectEmitters"], ["_Spark"])
        [em_rel] = [r for r in em_rec["relationships"] if r["type"] == "uses-effect"]
        self.assertEqual((em_rel["status"], em_rel["target"]), ("resolved", "effect:data/particlesets/mainset.par#0"))
        # 4. Script empty-string sets-script dropped; SpawnParticle, EnableWeapon, EnableSpawner, NumContained, Goodie, Help wired.
        sc = by_id["script-code:205:rlwd#0"]
        self.assertFalse([r for r in sc["relationships"] if r["type"] == "sets-script"])
        sc_rels = {(r["type"], r["status"], r["target"]) for r in sc["relationships"]}
        self.assertIn(("uses-effect", "resolved", "effect:data/particlesets/mainset.par#0"), sc_rels)
        self.assertIn(("uses-weapon", "resolved", "definition:weapon:shared"), sc_rels)
        self.assertIn(("uses-spawner", "resolved", "definition:spawner:squad spawner"), sc_rels)
        self.assertIn(("references-unit", "resolved", "definition:unit:base unit"), sc_rels)
        self.assertIn(("references-goodie", "resolved", "goodie:003"), sc_rels)
        help_rels = {r["textId"]: r for r in sc["relationships"] if r["type"] == "uses-text" and r.get("role") == "help"}
        self.assertEqual((help_rels[2302408]["status"], help_rels[2302408]["target"]),
                         ("name-match", catalog.TEXT_TABLE_ID))
        self.assertEqual([e["kind"] for e in help_rels[2302408]["evidence"]], ["data", "loader-code"])
        self.assertEqual((help_rels[999999]["status"], help_rels[999999]["target"]), ("unresolved", None))
        self.assertIn("has no entry", help_rels[999999]["evidence"][0]["rule"])
        msl_compiled = by_id["script:data/missionscripts/level205/auditscript.msl"]["file"]["compiled"]
        self.assertEqual(msl_compiled["containedUnits"], ["Base Unit"])
        self.assertEqual(msl_compiled["helpTextIds"], [2302408, 999999])
        # 5. Dial.raw & splash.tga catalogued (0 unparsed families), dynamic Dial.raw treatment, commented PlayFullscreen skipped.
        self.assertEqual(cov["filesInUnparsedFamilies"], 0)
        dial_rec = by_id["image:data/dial.raw"]
        dial = dial_rec["image"]
        self.assertEqual((dial["status"], dial["framesLoaded"], dial["stoppingFrame"], dial["bytesRead"], dial["trailingBytes"]),
                         ("parsed", 2, 2, 768, 256))
        self.assertIn("2 loaded frame(s)", dial_rec["upscale"]["suggestedTreatment"][0])
        self.assertFalse(any(r["type"] == "named-by-code" for r in dial_rec["relationships"]))
        splash = by_id["image:data/textures/splash.tga"]
        self.assertEqual((splash["image"]["status"], splash["image"]["width"], splash["image"]["height"]), ("parsed", 16, 12))
        self.assertTrue(any(r["type"] == "named-by-code" for r in splash["relationships"]))
        self.assertEqual(cat["codeReferences"]["unresolvedTextureNames"], ["Dial.raw"])
        self.assertEqual((cat["codeReferences"]["videoSites"], cat["codeReferences"]["unresolvedVideoNames"]), (1, []))
        self.assertEqual((cat["codeReferences"]["particleSites"], cat["codeReferences"]["unresolvedParticleNames"]), (2, []))
        self.assertTrue(any(r["type"] == "named-by-code" for r in by_id["effect:data/particlesets/frontend.par#0"]["relationships"]))
        self.assertTrue(any(r["type"] == "named-by-code" for r in by_id["video:data/video/ltlogo.vid"]["relationships"]))
        # 6. Imposter CIMP fields and DATA atlasSize cross-checked against BTXT (4x4).
        [imp] = [a for a in cat["assets"] if a["type"] == "imposter"]
        self.assertEqual(imp["imposter"]["atlasSize"], {"width": 4, "height": 4, "matchesBtxt": True})
        self.assertIs(imp["imposter"]["viewCountMatchesCimp"], True)
        self.assertEqual(imp["imposter"]["cimpFields"]["views"], 6)
        # 7. Truncated Dial.raw (<256 bytes) stays unparsed with upscale=None.
        with tempfile.TemporaryDirectory() as small_tmp:
            small_game = Path(small_tmp)
            (small_game / "data").mkdir(parents=True)
            (small_game / "data/Dial.raw").write_bytes(b"\0" * 10)
            [small_dial] = catalog.catalog_images(small_game, [{"path": "data/Dial.raw", "family": "dial-raw"}])
            self.assertEqual(small_dial["image"]["status"], "unparsed")
            self.assertIsNone(small_dial["upscale"])
        # 7. Every single generated record passes the strict Draft 2020-12 schema!
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for asset in cat["assets"]:
            self.assertEqual(sorted(validator.iter_errors({**asset, catalog.GENERATED_MARKER: True}), key=str), [],
                             asset["id"])

    def test_symlink_game_root_ogg_validation_and_nan_sanitization(self) -> None:
        import media_readers_tests as media_fixtures
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_game = root / "real"
            real_game.mkdir()
            link_game = root / "link"
            link_game.symlink_to(real_game, target_is_directory=True)
            with self.assertRaises(catalog.CatalogInputError):
                catalog.walk_install(link_game)
        with self.assertRaises(ValueError):
            catalog.ogg_metadata(media_fixtures.page(6, 0, 0, [media_fixtures.identification(channels=0)]))
        with self.assertRaises(ValueError):
            catalog.ogg_metadata(media_fixtures.page(6, -2, 0, [media_fixtures.identification()]))
        # Forward Ogg page walking handles a trailing EOS page with granule=-1 and ignores embedded b"OggS" in packets.
        ident = media_fixtures.identification(1, 22050)
        eos_neg_one = (
            media_fixtures.page(2, 0, 0, [ident])
            + media_fixtures.page(0, 0, 1, [media_fixtures.comment(), media_fixtures.setup_header()])
            + media_fixtures.page(0, 2205, 2, [b"\x01" * 16])
            + media_fixtures.page(4, -1, 3, [])
        )
        self.assertEqual(catalog.ogg_metadata(eos_neg_one)["samples"], 2205)
        self.assertEqual(catalog.ogg_metadata(eos_neg_one)["seconds"], 0.1)
        forged_tail = b"OggS\x00\x04" + struct.pack("<qIII", 999999, 1, 2, 0) + bytes([1, 3]) + b"abc"
        embedded_oggs = (
            media_fixtures.page(2, 0, 0, [ident])
            + media_fixtures.page(0, 0, 1, [media_fixtures.comment(), media_fixtures.setup_header()])
            + media_fixtures.page(4, 2205, 2, [b"\x01" * 8 + forged_tail])
        )
        self.assertEqual(catalog.ogg_metadata(embedded_oggs)["samples"], 2205)
        self.assertEqual(catalog.ogg_metadata(embedded_oggs)["seconds"], 0.1)
        # Non-final EOS flag and all-(-1) granule streams must be refused.
        non_final_eos = (
            media_fixtures.page(2 | 4, 0, 0, [ident])
            + media_fixtures.page(4, 2205, 1, [media_fixtures.comment(), media_fixtures.setup_header()])
        )
        with self.assertRaises(ValueError):
            catalog.ogg_metadata(non_final_eos)
        all_neg_one = (
            media_fixtures.page(2, -1, 0, [ident])
            + media_fixtures.page(0, -1, 1, [media_fixtures.comment(), media_fixtures.setup_header()])
            + media_fixtures.page(4, -1, 2, [b"\x01" * 8])
        )
        with self.assertRaises(ValueError):
            catalog.ogg_metadata(all_neg_one)
        # Unparsed audio and video files (including structurally invalid Ogg/Bink with valid headers) must stay unparsed
        # with rec['upscale'] == None, matching media_readers.walk_ogg()/walk_bink() and content_inventory_gate.
        good_bink = media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16), ([b"\x11" * 4], b"\x21" * 20)], tracks=1)
        bad_ogg_zero_crc_one_pkt = (
            b"OggS\x00\x06" + struct.pack("<qIII", 1000, 1, 0, 0) + bytes([1, len(ident)]) + ident
        )
        bad_oggs = [
            ("zero CRC missing comment/setup", bad_ogg_zero_crc_one_pkt),
            ("CRC bit flip", eos_neg_one[:30] + bytes([eos_neg_one[30] ^ 1]) + eos_neg_one[31:]),
            ("missing setup header", media_fixtures.page(6, 100, 0, [ident, media_fixtures.comment()])),
            ("bad comment framing bit", media_fixtures.page(6, 100, 0, [ident, media_fixtures.comment()[:-1] + b"\x00", media_fixtures.setup_header()])),
            ("corrupt setup header", media_fixtures.page(6, 100, 0, [ident, media_fixtures.comment(), b"\x05vorbis\x00\x00\x00"])),
            ("trailing byte after setup framing bit", media_fixtures.page(6, 100, 0, [ident, media_fixtures.comment(), media_fixtures.setup_header() + b"\x00"])),
        ]
        for label, bad_ogg in bad_oggs:
            with self.subTest(ogg=label):
                with self.assertRaises(ValueError):
                    catalog.ogg_metadata(bad_ogg)
        bad_binks = [
            ("truncated 44-byte header only", b"BIKi" + struct.pack("<10I", 44, 25, 4, 0, 320, 240, 25, 1, 0, 0)),
            ("inconsistent size_field and tracks", b"BIKi" + struct.pack("<10I", 999999, 10, 999, 0, 64, 64, 30, 1, 0, 5)),
            ("size_field mismatch", media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16)], size_delta=1)),
            ("tracks over MAX_BINK_TRACKS", media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16)], tracks=300)),
            ("first frame offset wrong", media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16)], first=100)),
            ("last frame offset wrong", media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16)], last=10)),
            ("backwards frame index", media_fixtures.bink_index_backwards()),
            ("audio packet size past frame", media_fixtures.bink_file([([b"\x10\x10"], b"")], tracks=2)),
            ("audio packet past frame", media_fixtures.bink_overlong_audio()),
            ("largest frame disagrees", media_fixtures.bink_file([([b"\x10" * 4], b"\x20" * 16)], largest=1)),
        ]
        for label, bad_bink in bad_binks:
            with self.subTest(bink=label):
                with self.assertRaises(ValueError):
                    catalog.bink_metadata(bad_bink)
        with tempfile.TemporaryDirectory() as media_tmp:
            mgame = Path(media_tmp)
            (mgame / "data/sounds/english").mkdir(parents=True)
            (mgame / "data/video").mkdir(parents=True)
            (mgame / "data/sounds/english/bad.ogg").write_bytes(b"not ogg")
            (mgame / "data/sounds/english/bad_crc.ogg").write_bytes(bad_ogg_zero_crc_one_pkt)
            (mgame / "data/sounds/english/good.ogg").write_bytes(eos_neg_one)
            (mgame / "data/video/bad.vid").write_bytes(b"not bink")
            (mgame / "data/video/trunc.vid").write_bytes(
                b"BIKi" + struct.pack("<10I", 44, 25, 4, 0, 320, 240, 25, 1, 0, 0)
            )
            (mgame / "data/video/good.vid").write_bytes(good_bink)
            audio_recs = {
                r["id"]: r
                for r in catalog.catalog_audio(
                    mgame,
                    [
                        {"path": "data/sounds/english/bad.ogg", "family": "ogg-voice"},
                        {"path": "data/sounds/english/bad_crc.ogg", "family": "ogg-voice"},
                        {"path": "data/sounds/english/good.ogg", "family": "ogg-voice"},
                    ],
                )
            }
            self.assertEqual(audio_recs["audio:data/sounds/english/bad.ogg"]["audio"]["status"], "unparsed")
            self.assertIsNone(audio_recs["audio:data/sounds/english/bad.ogg"]["upscale"])
            self.assertEqual(audio_recs["audio:data/sounds/english/bad_crc.ogg"]["audio"]["status"], "unparsed")
            self.assertIsNone(audio_recs["audio:data/sounds/english/bad_crc.ogg"]["upscale"])
            self.assertEqual(audio_recs["audio:data/sounds/english/good.ogg"]["audio"]["status"], "parsed")
            self.assertIsNotNone(audio_recs["audio:data/sounds/english/good.ogg"]["upscale"])
            video_recs = {
                r["id"]: r
                for r in catalog.catalog_video(
                    mgame,
                    [
                        {"path": "data/video/bad.vid", "family": "bink-video"},
                        {"path": "data/video/trunc.vid", "family": "bink-video"},
                        {"path": "data/video/good.vid", "family": "bink-video"},
                    ],
                )
            }
            self.assertEqual(video_recs["video:data/video/bad.vid"]["video"]["status"], "unparsed")
            self.assertIsNone(video_recs["video:data/video/bad.vid"]["upscale"])
            self.assertEqual(video_recs["video:data/video/trunc.vid"]["video"]["status"], "unparsed")
            self.assertIsNone(video_recs["video:data/video/trunc.vid"]["upscale"])
            self.assertEqual(video_recs["video:data/video/good.vid"]["video"]["status"], "parsed")
            self.assertIsNotNone(video_recs["video:data/video/good.vid"]["upscale"])
        nan_tex = bytearray(text_record("meshtex\\nan.tga")[8:])
        struct.pack_into("<f", nan_tex, catalog.TEXT_CORE + 0x84, float("nan"))
        parsed = catalog.parse_text_record(bytes(nan_tex))
        self.assertIn(None, parsed["uvTransform"])

    def test_empty_game_arg_and_resolver_symlink_and_case_collision_guards(self) -> None:
        import content_catalog_gate as gate
        for fn in (catalog.main, gate.main):
            with self.assertRaises(SystemExit) as caught:
                fn(["--game", ""])
            self.assertEqual(caught.exception.code, 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "data").mkdir(parents=True)
            real = game / "data" / "worldheaders.dat"
            real.write_bytes(b"real")
            outside = root / "outside.dat"
            outside.write_bytes(b"outside")
            self.assertEqual(gate.find_file(game, "data/worldheaders.dat"), real)
            (game / "data" / "WORLDHEADERS.DAT").symlink_to(outside)
            self.assertIsNone(gate.find_file(game, "data/worldheaders.dat"))
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous"):
                catalog.catalog_levels([], [], [], game, catalog.walk_install(game))
            (game / "data" / "sounds.sfx").write_bytes(b"one")
            (game / "data" / "SOUNDS.SFX").write_bytes(b"two")
            self.assertIsNone(gate.find_file(game, "data/sounds.sfx"))
            self.assertEqual(gate.find_dir(game, "data"), game / "data")
            (game / "DATA").symlink_to(game / "data", target_is_directory=True)
            self.assertIsNone(gate.find_dir(game, "data"))
            (game / "DATA").unlink()
            # Symlinked data/resources must be refused by level_archives_checked.
            ext_res = root / "ext_res"
            ext_res.mkdir()
            (ext_res / "100_res_PC.aya").write_bytes(b"fake")
            (game / "data" / "resources").symlink_to(ext_res, target_is_directory=True)
            with self.assertRaises(gate.wre.EncodeError):
                gate.level_archives_checked(game)

    def test_ancestor_symlink_and_parent_traversal_are_refused(self) -> None:
        import content_catalog_gate as gate
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_parent = root / "real"
            game = real_parent / "game"
            (game / "data").mkdir(parents=True)
            (game / "data" / "worldheaders.dat").write_bytes(b"real")
            decomp = real_parent / "decomp"
            (decomp / "src").mkdir(parents=True)
            (decomp / "src" / "unit.cpp").write_text('Load("x");\n', encoding="utf-8")
            sym_parent = root / "sym"
            sym_parent.symlink_to(real_parent, target_is_directory=True)
            for bad_game in (sym_parent / "game", sym_parent / ".." / "real" / "game"):
                with self.subTest(game=bad_game):
                    with self.assertRaises(catalog.CatalogInputError):
                        catalog.walk_install(bad_game)
                    with self.assertRaises(ValueError):
                        catalog.read_install_file(bad_game / "data" / "worldheaders.dat")
                    with self.assertRaises(catalog.CatalogInputError):
                        catalog.catalog_levels([], [], [], bad_game, [])
                    self.assertIsNone(gate.find_dir(bad_game, "data"))
                    self.assertIsNone(gate.find_file(bad_game, "data/worldheaders.dat"))
            for bad_decomp in (sym_parent / "decomp", sym_parent / ".." / "real" / "decomp"):
                with self.subTest(decomp=bad_decomp), self.assertRaises(ValueError):
                    catalog.code_references(bad_decomp)
            linked_decomp = real_parent / "linked-decomp"
            linked_decomp.mkdir()
            (linked_decomp / "src").symlink_to(decomp / "src", target_is_directory=True)
            with self.assertRaises(ValueError):
                catalog.code_references(linked_decomp)
            with patch.object(catalog.os, "scandir", side_effect=OSError("unreadable decomp")):
                with self.assertRaises(catalog.CatalogInputError):
                    catalog.code_references(decomp)
        self.assertFalse(catalog.output_is_ignored_local_data(catalog.ROOT / "local-data" / ".." / "tools" / "out"))
        self.assertFalse(catalog.output_is_ignored_local_data(catalog.ROOT / "tools" / ".." / "local-data" / "out"))

    def test_wdat_size_parity_and_malformed_family_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            authored_install(game)
            # WDAT with size 12 (> 8) must be treated as incomplete, matching content_inventory.read_world_chunk.
            real_body = named.body([named.unit("Turret", "Gun")])
            oversized_wdat = chunk(b"WDAT", struct.pack("<iii", -1, 200, 0)) + chunk(b"RLWD", real_body)
            prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                      + chunk(b"AYAD", bytes(24)))
            (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", oversized_wdat))))
            (game / "data/resources/109_res_PC.aya").write_bytes(b"corrupt-aya")
            (game / "data/sounds").mkdir(parents=True, exist_ok=True)
            (game / "data/sounds/sounds_german_pc.xap").write_bytes(b"BAD")
            (game / "data/language").mkdir(parents=True, exist_ok=True)
            (game / "data/language/german.dat").write_bytes(b"BADLANG")
            (game / "data/worldheaders.dat").write_bytes(b"BADWH")
            result = catalog.build_catalog(game)
            by_id = {asset["id"]: asset for asset in result["assets"]}
            lvl200 = by_id["level:200"]["level"]
            self.assertFalse(lvl200["namedThings"]["complete"])
            self.assertIn("WDAT", lvl200["namedThings"]["undecodedWorlds"])
            bad_arc = by_id["archive:data/resources/109_res_pc.aya"]
            self.assertEqual(bad_arc["archive"]["status"], "unparsed")
            try:
                import jsonschema
            except ImportError:
                pass
            else:
                schema = json.loads((catalog.TOOLS / "content_catalog.schema.json").read_text(encoding="utf-8"))
                validator = jsonschema.Draft202012Validator(schema)
                validator.validate({**bad_arc, catalog.GENERATED_MARKER: True})

            # Duplicate asset IDs from case-colliding catalogued files raise CatalogInputError cleanly in CLI.
            (game / "data/music").mkdir(parents=True, exist_ok=True)
            (game / "data/music/Track.ogg").write_bytes(ogg_file())
            (game / "data/music/track.ogg").write_bytes(ogg_file())
            with self.assertRaisesRegex(catalog.CatalogInputError, "duplicate asset ids"):
                catalog.build_catalog(game)

    def test_mixed_valid_and_malformed_wdat_chunks_are_ambiguous(self) -> None:
        prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                  + chunk(b"AYAD", bytes(24)))
        real_body = named.body([
            {"oid": 8, "init": named.init("Gun", script="Intro"), "definition": "Turret", "diesOn": -1},
        ])
        cases = [
            ("8B(-1,999)+12B",
             chunk(b"WDAT", struct.pack("<ii", -1, 999)) + chunk(b"WDAT", struct.pack("<iii", -1, 999, 0))
             + chunk(b"RLWD", real_body)),
            ("8B(-1,999)+8B(-1,999)",
             chunk(b"WDAT", struct.pack("<ii", -1, 999)) + chunk(b"WDAT", struct.pack("<ii", -1, 999))
             + chunk(b"RLWD", real_body)),
            ("8B(-1,200)+12B",
             chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"WDAT", struct.pack("<iii", -1, 200, 0))
             + chunk(b"RLWD", real_body)),
            ("8B(99,200)+12B",
             chunk(b"WDAT", struct.pack("<ii", 99, 200)) + chunk(b"WDAT", struct.pack("<iii", 99, 200, 0))
             + chunk(b"RLWD", real_body)),
        ]
        for label, wrld in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                game = Path(tmp) / "game"
                authored_install(game)
                (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", wrld))))
                result = catalog.build_catalog(game)
                by_id = {asset["id"]: asset for asset in result["assets"]}
                lvl200 = by_id["level:200"]["level"]
                self.assertFalse(lvl200["namedThings"]["complete"])
                self.assertEqual(lvl200["namedThings"]["undecodedWorlds"], ["WDAT"])
                placements = [a for a in result["assets"]
                              if a["type"] == "placement" and a["placement"]["level"] == 200]
                self.assertEqual(len(placements), 1)
                self.assertEqual(placements[0]["placement"]["worldLevel"], 200)
                script_sources = [r for r in placements[0]["relationships"] if r["type"] == "script-source"]
                self.assertEqual(len(script_sources), 1)
                self.assertEqual(script_sources[0]["targetName"], "data/MissionScripts/level200/Intro.msl")

    def test_out_of_range_script_call_native_is_undecoded_without_crashing(self) -> None:
        prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                  + chunk(b"AYAD", bytes(24)))
        model = worldenc.read_world_model(world_body())
        model["scripts"] = [{
            "name": "BadNative",
            "code": {
                "instructions": [[worlddec.OP_CALL, 255]],
                "eventPCs": [-1] * worlddec.NUM_SCRIPT_EVENTS,
                "symbols": [],
                "nextSymbolIndex": 0,
                "eventFunctions": [],
                "tail": [0, 0],
            },
            "trailer": "00" * 10,
        }]
        bad_body = worldenc.write_world_body(model)
        wrld = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", bad_body)
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            authored_install(game)
            (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", wrld))))
            result = catalog.build_catalog(game)
            by_id = {asset["id"]: asset for asset in result["assets"]}
            lvl200 = by_id["level:200"]["level"]
            self.assertFalse(lvl200["namedThings"]["complete"])
            self.assertIn("RLWD", lvl200["namedThings"]["undecodedWorlds"])
            self.assertGreaterEqual(result["archiveStats"]["worldBodiesUndecoded"], 1)
            gate_out = io.StringIO()
            with contextlib.redirect_stdout(gate_out):
                rc = gate.main(["--game", str(game), "--level", "200"])
            self.assertEqual(rc, 1, gate_out.getvalue())
            self.assertIn("CALL names native 255", gate_out.getvalue())

    def test_unreadable_decomp_src_raises_catalog_input_error(self) -> None:
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("POSIX non-root chmod test")
        with tempfile.TemporaryDirectory() as tmp:
            decomp = Path(tmp) / "decomp"
            src = decomp / "src"
            src.mkdir(parents=True)
            (src / "Hud.cpp").write_text('mTex = CDXTexture::FindTexture("Particle\\\\spark.tga", 2, 0, 1, 1, 1);\n',
                                         encoding="latin-1")
            for target, mode in ((src, 0), (src, 0o400), (decomp, 0o400)):
                with self.subTest(target=target.name, mode=oct(mode)):
                    os.chmod(target, mode)
                    try:
                        with self.assertRaises(catalog.CatalogInputError):
                            catalog.code_references(decomp)
                    finally:
                        os.chmod(target, 0o700)

    def test_empty_unsearchable_directory_fails_walk_install(self) -> None:
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("POSIX non-root chmod test")
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            empty_dir = game / "data" / "ParticleSets"
            empty_dir.mkdir(parents=True)
            os.chmod(empty_dir, 0o400)
            try:
                with self.assertRaises(catalog.CatalogInputError):
                    catalog.walk_install(game)
            finally:
                os.chmod(empty_dir, 0o700)

    def test_catalog_world_refuses_ambiguous_physics_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            data = game / "data"
            data.mkdir()
            physics = data / "default physics.dat"
            physics.write_bytes(named.GATE_PHYSICS)
            for collision in (data / "DEFAULT PHYSICS.DAT", game / "DATA"):
                with self.subTest(collision=collision.name):
                    if collision.parent == data:
                        collision.write_bytes(named.GATE_PHYSICS)
                    else:
                        collision.mkdir()
                    try:
                        with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous"):
                            catalog.build_catalog(game)
                    finally:
                        if collision.is_dir():
                            collision.rmdir()
                        else:
                            collision.unlink()

    def test_catalog_refuses_colliding_regular_and_non_regular_level_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            resources = game / "data" / "resources"
            resources.mkdir(parents=True)
            archive = resources / "200_res_PC.aya"
            archive.write_bytes(resource_archive())
            self.assertEqual(len(catalog.build_catalog(game)["assets"]), 2)
            (resources / "200_RES_PC.AYA").symlink_to(archive)
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous case-colliding"):
                catalog.build_catalog(game)

    def test_catalog_table_lookups_refuse_symlinks_and_case_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "data" / "sounds").mkdir(parents=True)
            cfg = game / "data" / "battle engine configurations.dat"
            sfx = game / "data" / "sounds" / "sounds.sfx"
            outside = root / "outside.dat"
            outside.write_bytes(b"outside")
            cfg.write_bytes(b"cfg")
            sfx.write_bytes(b"sfx")

            (game / "data" / "BATTLE ENGINE CONFIGURATIONS.DAT").symlink_to(outside)
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous case-colliding"):
                catalog.catalog_configurations(game, [], {}, {}, {}, collections.Counter())
            (game / "data" / "BATTLE ENGINE CONFIGURATIONS.DAT").unlink()

            (game / "data" / "sounds" / "SOUNDS.SFX").symlink_to(outside)
            with self.assertRaisesRegex(catalog.CatalogInputError, "ambiguous case-colliding"):
                catalog.catalog_sound_effects(game, [], {}, collections.Counter())
            (game / "data" / "sounds" / "SOUNDS.SFX").unlink()

            sfx.unlink()
            sfx.symlink_to(outside)
            with self.assertRaisesRegex(catalog.CatalogInputError, "symlink"):
                catalog.catalog_sound_effects(game, [], {}, collections.Counter())

    def test_script_non_string_and_bool_literal_arguments_do_not_crash_or_leak(self) -> None:
        import content_inventory as inv
        native_idx = {name: i for i, (name, _types) in enumerate(worlddec.SCRIPT_NATIVES)}
        prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                  + chunk(b"AYAD", bytes(24)))
        symbols = [
            {"name": "i42", "dataType": 1, "value": 42, "symbolType": 0, "index": 0, "flag": 0},
            {"name": "btrue", "dataType": 4, "value": 1, "symbolType": 0, "index": 0, "flag": 0},
            {"name": "f35", "dataType": 2, "value": 3.5, "symbolType": 0, "index": 0, "flag": 0},
            {"name": "pos", "dataType": 6, "value": [1.0, 2.0, 3.0], "symbolType": 0, "index": 0, "flag": 0},
            {"name": "path", "dataType": 3, "value": "Path A", "symbolType": 0, "index": 0, "flag": 0},
            {"name": "fx", "dataType": 3, "value": "Spark", "symbolType": 0, "index": 0, "flag": 0},
            {"name": "spw", "dataType": 3, "value": "SpawnerA", "symbolType": 0, "index": 0, "flag": 0},
            {"name": "wpn", "dataType": 3, "value": "Laser", "symbolType": 0, "index": 0, "flag": 0},
            {"name": "good", "dataType": 1, "value": 2, "symbolType": 0, "index": 0, "flag": 0},
            {"name": "txt", "dataType": 1, "value": 5, "symbolType": 0, "index": 0, "flag": 0},
            {"name": "hlp", "dataType": 1, "value": 7, "symbolType": 0, "index": 0, "flag": 0},
        ]
        instrs: list[list[int]] = []

        def emit_call(native: str, sym_indices: list[int]) -> None:
            for si in sym_indices:
                instrs.append([worlddec.OP_PUSH, si])
            instrs.append([worlddec.OP_CALL, native_idx[native] | (len(sym_indices) << 8)])

        # Non-string literals (int=42, bool=True, float=3.5) to string-typed natives must not crash or leak.
        for bad_sym in (0, 1, 2):
            emit_call("FollowWaypoint", [bad_sym, 0])
            emit_call("FollowWaypointWait", [bad_sym])
            emit_call("SpawnParticle", [bad_sym, 3])
            emit_call("EnableSpawner", [bad_sym])
            emit_call("DisableSpawner", [bad_sym])
            emit_call("EnableWeapon", [bad_sym])
            emit_call("DisableWeapon", [bad_sym])
            emit_call("SpawnThing", [bad_sym, bad_sym, 0, bad_sym])
            emit_call("NumContained", [bad_sym])
            emit_call("PostEvent", [bad_sym])
            emit_call("PlaySample", [bad_sym])
            emit_call("GetThingRef", [bad_sym])
        # Bool literal (True) to int-typed natives must not coerce to 1 or emit JSON bool.
        emit_call("PrintText", [1])
        emit_call("AddHelpMessage", [1])
        emit_call("PlayCharMessage", [1, 1, 2])
        emit_call("SetGoodieState", [1, 0])
        emit_call("GetGoodieState", [1])
        # Valid typed calls alongside the malformed ones must still link normally.
        emit_call("FollowWaypoint", [4, 0])
        emit_call("SpawnParticle", [5, 3])
        emit_call("EnableSpawner", [6])
        emit_call("EnableWeapon", [7])
        emit_call("SetGoodieState", [8, 0])
        emit_call("PrintText", [9])
        emit_call("AddHelpMessage", [10])

        model = worldenc.read_world_model(world_body())
        model["scripts"] = [{
            "name": "MixedTypes",
            "code": {
                "instructions": instrs,
                "eventPCs": [-1] * worlddec.NUM_SCRIPT_EVENTS,
                "symbols": symbols,
                "nextSymbolIndex": len(symbols),
                "eventFunctions": [],
                "tail": [0, 0],
            },
            "trailer": "00" * 10,
        }]
        wrld = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", worldenc.write_world_body(model))
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            authored_install(game)
            (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", wrld))))
            result = catalog.build_catalog(game)
            sc = next(a for a in result["assets"] if a["type"] == "script-code" and a["name"] == "MixedTypes")
            code = sc["scriptCode"]
            for key in ("units", "containedUnits", "waypointPaths", "thingNames", "scripts", "postedEvents",
                        "samples", "effects", "spawners", "weapons", "animations", "segments", "emitters"):
                self.assertTrue(all(isinstance(v, str) for v in code[key]), (key, code[key]))
            self.assertEqual(code["waypointPaths"], ["Path A"])
            self.assertEqual(code["effects"], ["Spark"])
            self.assertEqual(code["spawners"], ["SpawnerA"])
            self.assertEqual(code["weapons"], ["Laser"])
            self.assertEqual(code["goodies"], [2])
            self.assertTrue(all(type(v) is int for v in code["goodies"]), code["goodies"])
            self.assertEqual(code["textIds"], [5])
            self.assertTrue(all(type(v) is int for v in code["textIds"]), code["textIds"])
            self.assertEqual(code["helpTextIds"], [7])
            self.assertTrue(all(type(v) is int for v in code["helpTextIds"]), code["helpTextIds"])
            goodie_rels = [r for r in sc["relationships"] if r["type"] == "references-goodie"]
            self.assertEqual(len(goodie_rels), 1)
            self.assertIs(type(goodie_rels[0]["scriptGoodieNumber"]), int)
            self.assertEqual(goodie_rels[0]["scriptGoodieNumber"], 2)
            text_rels = [r for r in sc["relationships"] if r["type"] == "uses-text"]
            self.assertEqual({(r["role"], r["textId"]) for r in text_rels}, {("text", 5), ("help", 7)})
            # content_inventory.build_inventory must also succeed cleanly.
            inventory = inv.build_inventory(game, decoder=None)
            self.assertTrue(inventory["files"])

        # Direct defensive check on link_script_references with non-string / bool entries.
        synthetic = {"scriptCode": {"effects": [42, True], "spawners": [42], "weapons": [3.5], "goodies": [True, False]},
                     "relationships": []}
        stats = collections.Counter()
        catalog.link_script_references([synthetic], {}, {}, [], stats)
        self.assertEqual(synthetic["relationships"], [])

    def test_duplicate_world_bodies_inside_wrld_are_undecoded_not_overwritten(self) -> None:
        prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                  + chunk(b"AYAD", bytes(24)))
        valid_real = world_body()
        valid_base = named.body([named.unit("Tank", "BaseGun")])
        cases = [
            ("corrupt_then_valid_rlwd",
             chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", b"BAD!") + chunk(b"RLWD", valid_real),
             "RLWD", 0, 2),
            ("two_valid_rlwd",
             chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", valid_real) + chunk(b"RLWD", valid_real),
             "RLWD", 0, 2),
            ("two_valid_bswd_plus_rlwd",
             chunk(b"WDAT", struct.pack("<ii", 100, 200)) + chunk(b"BSWD", valid_base)
             + chunk(b"BSWD", valid_base) + chunk(b"RLWD", valid_real),
             "BSWD", 1, 2),
        ]
        for label, wrld, dup_tag, expected_decoded, min_undecoded in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                game = Path(tmp) / "game"
                authored_install(game)
                (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", wrld))))
                result = catalog.build_catalog(game)
                by_id = {a["id"]: a for a in result["assets"]}
                lvl200 = by_id["level:200"]["level"]
                self.assertEqual(lvl200["worlds"][dup_tag]["status"], "undecoded")
                self.assertIn("duplicate", lvl200["worlds"][dup_tag]["reason"])
                self.assertFalse(lvl200["namedThings"]["complete"])
                self.assertIn(dup_tag, lvl200["namedThings"]["undecodedWorlds"])
                self.assertIn("WRLD", lvl200["namedThings"]["undecodedWorlds"])
                self.assertEqual(result["archiveStats"].get("worldBodiesDecoded", 0), expected_decoded)
                self.assertGreaterEqual(result["archiveStats"].get("worldBodiesUndecoded", 0), min_undecoded)
                if dup_tag == "RLWD":
                    self.assertEqual([a for a in result["assets"]
                                      if a["type"] in ("placement", "marker", "waypoint-path", "script-code")
                                      and (a.get("placement") or a.get("marker") or a.get("waypointPath")
                                           or a.get("scriptCode"))["level"] == 200], [])
                    self.assertNotIn("configurationListsAgree", lvl200)
                else:
                    self.assertEqual([a for a in result["assets"]
                                      if a["type"] in ("placement", "marker")
                                      and (a.get("placement") or a.get("marker"))["world"] == "BSWD"], [])
                    rl_named = [a["placement"]["namedThing"] for a in result["assets"]
                                if a["type"] == "placement" and a["placement"]["world"] == "RLWD"
                                and "namedThing" in a["placement"]]
                    self.assertTrue(rl_named)
                    self.assertTrue(all(n["foundByName"] == "unknown" and "BSWD" in n["registryIncomplete"]
                                        for n in rl_named))

    def test_non_finite_world_and_eres_floats_do_not_crash_write_outputs(self) -> None:
        import content_inventory as inv
        native_idx = {name: i for i, (name, _types) in enumerate(worlddec.SCRIPT_NATIVES)}
        prefix = (chunk(b"LVLR", struct.pack("<I", 103)) + chunk(b"TARG", struct.pack("<I", 1))
                  + chunk(b"AYAD", bytes(24)))
        nan_bits = {"f32bits": "0000c07f"}  # quiet NaN
        inf_bits = {"f32bits": "0000807f"}  # +Inf
        ninf_bits = {"f32bits": "000080ff"}  # -Inf

        def make_script_nan() -> bytes:
            m = worldenc.read_world_model(world_body())
            m["scripts"] = [{
                "name": "NanObj",
                "code": {
                    "instructions": [
                        [worlddec.OP_PUSH, 0],
                        [worlddec.OP_PUSH, 1],
                        [worlddec.OP_CALL, native_idx["PrimaryObjectiveComplete"] | (2 << 8)],
                    ],
                    "eventPCs": [-1] * worlddec.NUM_SCRIPT_EVENTS,
                    "symbols": [
                        {"name": "a", "dataType": 2, "value": nan_bits, "symbolType": 0, "index": 0, "flag": 0},
                        {"name": "b", "dataType": 1, "value": 1, "symbolType": 0, "index": 0, "flag": 0},
                    ],
                    "nextSymbolIndex": 2,
                    "eventFunctions": [],
                    "tail": [0, 0],
                },
                "trailer": "00" * 10,
            }]
            return worldenc.write_world_body(m)

        def make_timings_nan() -> bytes:
            m = worldenc.read_world_model(world_body())
            m["timings"]["preRun"] = nan_bits
            return worldenc.write_world_body(m)

        def make_start_time_inf() -> bytes:
            m = worldenc.read_world_model(world_body())
            m["levelStartTime"] = inf_bits
            return worldenc.write_world_body(m)

        def make_sphere_nan() -> bytes:
            m = named.world_model([named.marker(36, "Trig")])
            m["things"][0]["init"]["sphereTrigger"]["radius"] = nan_bits
            return worldenc.write_world_body(m)

        def make_spawner_inf() -> bytes:
            m = named.world_model([named.marker(19, "Sp")])
            m["things"][0]["init"]["spawner"]["delay"] = inf_bits
            return worldenc.write_world_body(m)

        def make_script_vec_ninf() -> bytes:
            m = worldenc.read_world_model(world_body())
            m["scripts"] = [{
                "name": "VecInf",
                "code": {
                    "instructions": [
                        [worlddec.OP_PUSH, 0],
                        [worlddec.OP_CALL, native_idx["Teleport"] | (1 << 8)],
                    ],
                    "eventPCs": [-1] * worlddec.NUM_SCRIPT_EVENTS,
                    "symbols": [
                        {"name": "p", "dataType": 6, "value": [1.0, ninf_bits, 2.0],
                         "symbolType": 0, "index": 0, "flag": 0},
                    ],
                    "nextSymbolIndex": 1,
                    "eventFunctions": [],
                    "tail": [0, 0],
                },
                "trailer": "00" * 10,
            }]
            return worldenc.write_world_body(m)

        def make_eres_nan(offset_in_hf: int) -> bytes:
            raw = bytearray(eres_payload())
            hf_pos = raw.index(b"HFLD") + 16
            struct.pack_into("<f", raw, hf_pos + offset_in_hf, float("nan"))
            return bytes(raw)

        world_cases = (
            ("script_nan", make_script_nan()),
            ("script_vec_ninf", make_script_vec_ninf()),
            ("timings_nan", make_timings_nan()),
            ("start_time_inf", make_start_time_inf()),
            ("sphere_nan", make_sphere_nan()),
            ("spawner_inf", make_spawner_inf()),
        )
        for label, bad_body in world_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                game = Path(tmp) / "game"
                out_cat = Path(tmp) / "out-cat"
                out_inv = Path(tmp) / "out-inv"
                authored_install(game)
                wrld = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", bad_body)
                (game / "data/resources/200_res_PC.aya").write_bytes(aya(prefix + chunk(b"WRES", chunk(b"WRLD", wrld))))
                cat = catalog.build_catalog(game)
                cov = catalog.build_coverage(cat)
                written = catalog.write_outputs(out_cat, game, cat, cov)
                self.assertEqual(len(written), 4)
                lvl200 = next(a["level"] for a in cat["assets"] if a["id"] == "level:200")
                self.assertEqual(lvl200["worlds"]["RLWD"]["status"], "undecoded")
                inventory = inv.build_inventory(game, decoder=None)
                inv_written = inv.write_outputs(out_inv, game, inventory)
                self.assertEqual(len(inv_written), 6)
                gate_out = io.StringIO()
                with contextlib.redirect_stdout(gate_out):
                    rc = gate.main(["--game", str(game), "--level", "200"])
                self.assertEqual(rc, 1, gate_out.getvalue())

        for label, hf_off in (("eres_heightScale_nan", 0x102C), ("eres_sunPosition_nan", 0x1078 + 0x2C)):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                game = Path(tmp) / "game"
                out_cat = Path(tmp) / "out-cat"
                out_inv = Path(tmp) / "out-inv"
                authored_install(game)
                wrld = chunk(b"WDAT", struct.pack("<ii", -1, 200)) + chunk(b"RLWD", world_body())
                (game / "data/resources/200_res_PC.aya").write_bytes(
                    aya(prefix + chunk(b"ERES", make_eres_nan(hf_off)) + chunk(b"WRES", chunk(b"WRLD", wrld)))
                )
                cat = catalog.build_catalog(game)
                cov = catalog.build_coverage(cat)
                written = catalog.write_outputs(out_cat, game, cat, cov)
                self.assertEqual(len(written), 4)
                eres_rec = next(a for a in cat["assets"]
                                if a["type"] == "level-payload" and a["payload"]["tag"] == "ERES")
                self.assertEqual(eres_rec["payload"]["decoded"]["status"], "undecoded")
                inventory = inv.build_inventory(game, decoder=None)
                inv_written = inv.write_outputs(out_inv, game, inventory)
                self.assertEqual(len(inv_written), 6)
                gate_out = io.StringIO()
                with contextlib.redirect_stdout(gate_out):
                    rc = gate.main(["--game", str(game), "--level", "200"])
                self.assertEqual(rc, 1, gate_out.getvalue())



class CatalogTargetDiscoveryTests(unittest.TestCase):
    def test_discover_catalog_targets_jsonl_json_filtering_and_cli(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_dir = root / "cat"
            cat_dir.mkdir()
            rows = [
                {"type": "texture", "source": {"container": "data/resources/dxtntextures/a.aya"}},
                {"type": "mesh", "source": {"container": "DATA\\resources\\meshes\\m.aya"}},
                {"type": "level", "source": {"container": "data/resources/100_res_pc.aya"}, "level": {"number": 100}},
                {"type": "level", "level": {"number": True}},  # bool must not be treated as int level 1
                {"type": "file", "path": "data/language/english.dat"},
                {"type": "file", "path": "../escape.dat"},
            ]
            (cat_dir / "assets.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            report = catalog.discover_catalog_targets(cat_dir)
            self.assertEqual([100], report["levels"])
            paths = [row["path"] for row in report["targets"]]
            self.assertIn("data/resources/dxtntextures/a.aya", paths)
            self.assertIn("data/resources/meshes/m.aya", paths)
            self.assertIn("data/worlds/world100.wrd", paths)
            self.assertIn("data/language/english.dat", paths)
            self.assertNotIn("../escape.dat", paths)

            filtered = catalog.discover_catalog_targets(cat_dir, target_type="world", query="100", limit=1)
            self.assertEqual(1, len(filtered["targets"]))
            self.assertEqual("data/worlds/world100.wrd", filtered["targets"][0]["path"])

            json_file = root / "catalog.json"
            json_file.write_text(json.dumps({"assets": rows}), encoding="utf-8")
            self.assertEqual(report["levels"], catalog.discover_catalog_targets(json_file)["levels"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = catalog.main(["--catalog", str(cat_dir), "--list-targets", "--json"])
            self.assertEqual(0, rc)
            cli_report = json.loads(buf.getvalue())
            self.assertEqual(report["totalTargets"], cli_report["totalTargets"])

            sym = root / "link.json"
            sym.symlink_to(json_file)
            with self.assertRaises(catalog.CatalogInputError):
                catalog.discover_catalog_targets(sym)
            with self.assertRaises(SystemExit) as caught:
                catalog.main(["--list-targets"])
            self.assertEqual(2, caught.exception.code)

if __name__ == "__main__":
    unittest.main()
