#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Shared authored-byte fixture builders for content catalogue, inventory, world, and MSL tests.

Extracted from tools/content_catalog_tests.py so test suites share deterministic synthetic
fixtures without importing another test module. Contains zero retail game bytes.
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

import cmsh_animation_usage_census_tests as mesh_fixtures
import media_readers_tests as media_fixtures
import xap_bank_walk_tests as xap_fixtures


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




def dmkr_payload(levels: int, size: int | None = None) -> bytes:
    size = (0, 1, 5, 21, 85, 341, 1365, 5461)[levels + 1] if size is None else size
    return struct.pack("<i", levels) + bytes((20 + n % 13) for n in range(size))


