#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Census of the installed textures (data/resources/dxtntextures and data/resources/textures): every DDS header, mip
chain and pixel format, checked against the stored bytes.

For each .aya texture the envelope is inflated (onslaught-preservation/formats/aya-container.md) and the legacy DDS
header read. The tool checks that the payload is exactly the sum of the declared mip levels for the declared format,
and that the header's own size, pitch, mip-count and caps fields agree with that chain. It then classifies how alpha is
used at the top level: DXT1 blocks that use the transparent colour, DXT2 explicit alpha, the one-bit alpha of
A1R5G5B5, and 8-bit alpha. With --mips it also decodes every stored mip level and compares each with a 2x2 box
reduction of the level above it: it reports the worst mean RGB difference (0-255) by level size, and, for textures
whose alpha is only on or off, how a lower level's alpha follows the number of opaque parent pixels. The install is
only read.

Run:  python ./tools/dds_census.py --game GAME_FOLDER [--mips]    (or set BEA_GAME to the game folder)
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import os
import stat
import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path

DDSD_PITCH, DDSD_MIPMAPCOUNT, DDSD_LINEARSIZE = 0x8, 0x20000, 0x80000
DDSCAPS_COMPLEX, DDSCAPS_TEXTURE, DDSCAPS_MIPMAP = 0x8, 0x1000, 0x400000
SHELVES = ("dxtntextures", "textures")
SIZE_BANDS = ((64, ">=64"), (16, "16-32"), (4, "4-8"), (1, "1-2"))


class TextureError(ValueError):
    pass


@dataclass(frozen=True)
class TextureMetadataLimits:
    """Admission limits for metadata only; callers may lower, never raise, them.

    No decoded image is allocated. Alpha inspection has its own pixel budget;
    exceeding it leaves alpha unknown without losing the stored-byte metadata.
    These limits do not change the older census/preview API below.
    """

    source_bytes: int = 64 * 1024 * 1024
    dds_bytes: int = 128 * 1024 * 1024
    members: int = 4096
    dimension: int = 16384
    mip_levels: int = 15
    alpha_pixels: int = 4 * 1024 * 1024

    def __post_init__(self):
        ceilings = (64 * 1024 * 1024, 128 * 1024 * 1024, 4096, 16384, 15, 4 * 1024 * 1024)
        for name, ceiling in zip(self.__dataclass_fields__, ceilings):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError(f"{name} must be an integer in 1..{ceiling}")


class _MetadataUnsupported(TextureError):
    pass


def _metadata_dds(source: bytes, envelope: str, limits: TextureMetadataLimits) -> bytes:
    """Decode only an explicitly selected, bounded envelope, accounting for all bytes."""
    if envelope == "dds":
        if len(source) > limits.dds_bytes:
            raise _MetadataUnsupported("DDS exceeds the admitted expanded-byte limit")
        return source
    out, position, members = bytearray(), 0, 0
    source_view = memoryview(source)
    while position < len(source):
        if len(source) - position < 4:
            raise TextureError("truncated AYA member length")
        length, = struct.unpack_from("<I", source, position)
        position += 4
        if not length or length > len(source) - position:
            raise TextureError("bad AYA member length")
        members += 1
        if members > limits.members:
            raise _MetadataUnsupported("AYA exceeds the admitted member-count limit")
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(source_view[position:position + length], limits.dds_bytes - len(out) + 1)
        except zlib.error as error:
            raise TextureError("invalid AYA zlib member") from error
        if len(decoded) > limits.dds_bytes - len(out):
            raise _MetadataUnsupported("AYA exceeds the admitted expanded-byte limit")
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise TextureError("AYA member is truncated or contains trailing compressed bytes")
        out.extend(decoded)
        position += length
    if not members:
        raise TextureError("empty AYA envelope")
    return bytes(out)


def _metadata_alpha(layout: str, top: memoryview, width: int, height: int, budget: int) -> dict:
    """Classify only actual top-mip texels, excluding edge-block padding."""
    result = {"classification": "unknown", "scope": "top-mip-valid-texels", "reason": None}
    if width * height > budget:
        result["reason"] = "alpha pixel budget exceeded"
        return result
    if layout in ("DXT4", "DXT5"):
        result["reason"] = "alpha decoding is not admitted for this stored format"
        return result
    saw_transparent = False
    if layout in ("A1R5G5B5", "A8R8G8B8"):
        alpha = (value >> 7 for value in top[1::2]) if layout == "A1R5G5B5" else iter(top[3::4])
        full = 1 if layout == "A1R5G5B5" else 255
        for value in alpha:
            if value not in (0, full):
                result["classification"] = "graded"
                return result
            saw_transparent |= value == 0
    else:
        block_bytes = 8 if layout == "DXT1" else 16
        blocks_wide = (width + 3) // 4
        for block_y in range((height + 3) // 4):
            for block_x in range(blocks_wide):
                offset = (block_y * blocks_wide + block_x) * block_bytes
                if layout == "DXT1":
                    c0, c1, selectors = struct.unpack_from("<HHI", top, offset)
                    if c0 > c1:
                        continue
                else:
                    alpha_bits, = struct.unpack_from("<Q", top, offset)
                for y in range(min(4, height - block_y * 4)):
                    for x in range(min(4, width - block_x * 4)):
                        pixel = y * 4 + x
                        if layout == "DXT1":
                            if (selectors >> (2 * pixel)) & 3 == 3:
                                result["classification"] = "binary"
                                return result
                        else:
                            value = (alpha_bits >> (4 * pixel)) & 15
                            if value not in (0, 15):
                                result["classification"] = "graded"
                                return result
                            saw_transparent |= value == 0
    result["classification"] = "binary" if saw_transparent else "none"
    return result


def texture_metadata(source: bytes, *, envelope: str = "dds", limits: TextureMetadataLimits | None = None) -> dict:
    """Inspect immutable DDS bytes or length-framed zlib AYA members, without image conversion.

    Returns ``status`` valid, unsupported, or malformed. Unknown alpha is separate
    from parsing status. Source and inflated DDS SHA-256 identities are retained;
    equal names must never collapse unequal identities. Every accepted mip offset
    is relative to the complete inflated DDS, including its 128-byte header.
    Unsupported or malformed records contain no accepted mip ranges. A malformed
    record's source/DDS hashes identify the rejected bytes, not a valid texture.

    ``source`` must be bytes, not a caller-mutable buffer. Invalid invocation and
    an input larger than the admitted source bound raise TextureError/ValueError;
    envelope/format defects and expanded-size limits become explicit dispositions.
    Filesystem errors are handled separately by read_texture_metadata(). This is
    a metadata API, not a replacement for the legacy census or image decoder.
    """
    limits = TextureMetadataLimits() if limits is None else limits
    if not isinstance(limits, TextureMetadataLimits):
        raise TypeError("limits must be TextureMetadataLimits")
    if type(source) is not bytes:
        raise TypeError("metadata input must be immutable bytes")
    if envelope not in ("dds", "aya"):
        raise ValueError("envelope must be explicitly dds or aya")
    if len(source) > limits.source_bytes:
        raise TextureError("source exceeds the admitted source-byte limit")
    result = {
        "status": "malformed", "source": {"envelope": envelope, "size": len(source), "sha256": hashlib.sha256(source).hexdigest()},
        "dds": None, "header": None, "stored_format": None, "mips": [],
        "alpha": {"classification": "unknown", "scope": "top-mip-valid-texels", "reason": "texture not admitted"},
        "problems": [],
    }
    try:
        dds = _metadata_dds(source, envelope, limits)
        result["dds"] = {"size": len(dds), "sha256": hashlib.sha256(dds).hexdigest()}
        h = header(dds)
        result["header"] = dict(h)
        pf_flags, = struct.unpack_from("<I", dds, 80)
        bits, rmask, gmask, bmask, amask = struct.unpack_from("<5I", dds, 88)
        result["header"]["pixel_format"] = {"flags": pf_flags, "fourcc_hex": dds[84:88].hex(), "bits": bits,
                                             "masks": [rmask, gmask, bmask, amask]}
        result["stored_format"] = h["layout"]
        if not h["width"] or not h["height"]:
            raise TextureError("zero DDS dimension")
        if h["flags"] & 0x1007 != 0x1007 or not h["caps1"] & DDSCAPS_TEXTURE:
            raise TextureError("DDS omits required surface flags or texture capability")
        if h["flags"] & DDSD_MIPMAPCOUNT:
            if not h["mips"]:
                raise TextureError("DDS declares a mip count of zero")
        elif h["mips"] > 1:
            raise TextureError("DDS mip count lacks its header flag")
        count = max(1, h["mips"])
        if count > max(h["width"], h["height"]).bit_length():
            raise TextureError("DDS mip count repeats levels below 1x1")
        if h["width"] > limits.dimension or h["height"] > limits.dimension or count > limits.mip_levels:
            raise _MetadataUnsupported("DDS dimensions or mip count exceed the admitted profile")
        if h["caps2"] or h["depth"] > 1 or h["flags"] & 0x800000:
            raise _MetadataUnsupported("cube/volume/extended surface metadata is not admitted")
        if h["layout"] not in ("DXT1", "DXT2", "DXT3", "DXT4", "DXT5", "A1R5G5B5", "A8R8G8B8"):
            raise _MetadataUnsupported("stored pixel format is not admitted")
        levels = chain(h)
        top_bytes = levels[0][2]
        problems = []
        if len(dds) != 128 + sum(size for _, _, size in levels):
            problems.append("DDS payload does not equal the declared mip chain")
        if h["flags"] & DDSD_LINEARSIZE and h["pitch"] != top_bytes:
            problems.append("DDS linear size differs from the top mip length")
        row_bytes = h["width"] * (2 if h["layout"] == "A1R5G5B5" else 4)
        if h["flags"] & DDSD_PITCH and (h["layout"].startswith("DXT") or h["pitch"] != row_bytes):
            problems.append("DDS row pitch is inconsistent with the admitted tight layout")
        if (count > 1) != bool(h["caps1"] & DDSCAPS_MIPMAP) or (count > 1 and not h["caps1"] & DDSCAPS_COMPLEX):
            problems.append("DDS mip capability flags disagree with its levels")
        if problems:
            result["problems"] = problems
            return result
        view, offset = memoryview(dds), 128
        for index, (width, height, length) in enumerate(levels):
            result["mips"].append({"index": index, "width": width, "height": height, "offset": offset,
                                   "length": length, "sha256": hashlib.sha256(view[offset:offset + length]).hexdigest()})
            offset += length
        result["alpha"] = _metadata_alpha(h["layout"], view[128:128 + top_bytes], h["width"], h["height"], limits.alpha_pixels)
        result["status"] = "valid"
    except _MetadataUnsupported as error:
        result["status"] = "unsupported"
        result["problems"] = [str(error)]
    except (TextureError, struct.error) as error:
        result["problems"] = [str(error)]
    return result


def _open_nofollow_regular(path: Path) -> int:
    """Walk every path component from anchor with O_NOFOLLOW; return an open FD to the final component."""
    import errno as _errno

    parts = path.parts
    if len(parts) < 2:
        raise TextureError("metadata source is not a regular file")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    current = os.open(parts[0], dir_flags)
    try:
        for index, name in enumerate(parts[1:]):
            is_last = index == len(parts) - 2
            try:
                child = os.open(name, file_flags if is_last else dir_flags, dir_fd=current)
            except OSError as error:
                if error.errno in (_errno.ELOOP, _errno.ENOTDIR):
                    raise TextureError("metadata source or parent is a symlink or not a directory") from None
                raise
            os.close(current)
            current = child
        return current
    except BaseException:
        os.close(current)
        raise


def read_texture_metadata(path: Path, *, envelope: str = "aya", limits: TextureMetadataLimits | None = None) -> dict:
    """Read one regular file through a retained FD; refuse a symlink, size excess or source change.

    No paths are discovered and no filesystem path enters the returned metadata.
    The caller owns the path/container/name join and must retain all source variants.
    I/O failures and unstable sources raise, rather than masquerading as bad DDS data.
    This file API requires O_NOFOLLOW; the immutable-bytes API has no OS dependency.
    """
    limits = TextureMetadataLimits() if limits is None else limits
    if not isinstance(limits, TextureMetadataLimits):
        raise TypeError("limits must be TextureMetadataLimits")
    if envelope not in ("dds", "aya"):
        raise ValueError("envelope must be explicitly dds or aya")
    if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")):
        raise TextureError("descriptor-safe metadata reads require O_NOFOLLOW")
    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise TextureError("parent traversal is not allowed in metadata source path")
    path = Path(os.path.abspath(raw_path))
    fingerprint = lambda item: (item.st_dev, item.st_ino, item.st_mode, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
    fd = _open_nofollow_regular(path)
    try:
        initial = os.fstat(fd)
        if not stat.S_ISREG(initial.st_mode):
            raise TextureError("metadata source is not a regular file")
        if initial.st_size > limits.source_bytes:
            raise TextureError("source exceeds the admitted source-byte limit")
        chunks, length = [], 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, limits.source_bytes - length + 1))
            if not chunk:
                break
            chunks.append(chunk)
            length += len(chunk)
            if length > limits.source_bytes:
                raise TextureError("source exceeds the admitted source-byte limit")
        result = texture_metadata(b"".join(chunks), envelope=envelope, limits=limits)
        if length != initial.st_size or fingerprint(os.fstat(fd)) != fingerprint(initial):
            raise TextureError("metadata source changed while reading")
        verify_fd = _open_nofollow_regular(path)
        try:
            if fingerprint(os.fstat(verify_fd)) != fingerprint(initial):
                raise TextureError("metadata source path changed while reading")
        finally:
            os.close(verify_fd)
        return result
    finally:
        os.close(fd)


MAX_CENSUS_INFLATED_BYTES = 128 * 1024 * 1024
MAX_CENSUS_MIPS = 32


def inflate_aya(data: bytes) -> bytes:
    out, position = bytearray(), 0
    while position < len(data):
        if position + 4 > len(data):
            raise TextureError("truncated AYA member length")
        (length,) = struct.unpack_from("<I", data, position)
        member = data[position + 4:position + 4 + length]
        if length == 0 or len(member) != length:
            raise TextureError("bad AYA member length")
        remaining = MAX_CENSUS_INFLATED_BYTES - len(out)
        dec = zlib.decompressobj()
        block = dec.decompress(member, remaining + 1)
        if len(block) > remaining or dec.unconsumed_tail:
            raise TextureError("AYA inflated byte limit exceeded")
        if not dec.eof or dec.unused_data:
            raise TextureError("incomplete or trailing zlib data in AYA member")
        out += block + dec.flush()
        position += 4 + length
    return bytes(out)


def header(dds: bytes) -> dict:
    if len(dds) < 128 or dds[:4] != b"DDS ":
        raise TextureError("not a DDS file")
    size, flags, height, width, pitch, depth, mips = struct.unpack_from("<7I", dds, 4)
    pf_size, pf_flags = struct.unpack_from("<2I", dds, 76)
    fourcc = dds[84:88].decode("latin-1")
    bits, rmask, gmask, bmask, amask = struct.unpack_from("<5I", dds, 88)
    caps1, caps2 = struct.unpack_from("<2I", dds, 108)
    if size != 124 or pf_size != 32:
        raise TextureError("unexpected header or pixel-format size")
    if pf_flags & 0x4:
        layout = fourcc
    elif pf_flags & 0x41 == 0x41 and (bits, rmask, gmask, bmask, amask) == (16, 0x7C00, 0x3E0, 0x1F, 0x8000):
        layout = "A1R5G5B5"
    elif pf_flags & 0x41 == 0x41 and (bits, rmask, gmask, bmask, amask) == (32, 0xFF0000, 0xFF00, 0xFF, 0xFF000000):
        layout = "A8R8G8B8"
    else:
        layout = f"RGB{bits}:{rmask:x}/{gmask:x}/{bmask:x}/{amask:x}"
    return {"flags": flags, "width": width, "height": height, "pitch": pitch, "depth": depth, "mips": mips,
            "layout": layout, "caps1": caps1, "caps2": caps2}


def level_bytes(layout: str, width: int, height: int) -> int:
    if layout == "DXT1":
        return max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * 8
    if layout in ("DXT2", "DXT3", "DXT4", "DXT5"):
        return max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * 16
    if layout == "A1R5G5B5":
        return width * height * 2
    if layout == "A8R8G8B8":
        return width * height * 4
    raise TextureError(f"unsupported pixel format {layout}")


def chain(h: dict) -> list[tuple[int, int, int]]:
    """The mip levels the header declares: (width, height, bytes), largest first."""
    levels = max(1, h["mips"]) if h["flags"] & DDSD_MIPMAPCOUNT else 1
    if levels > MAX_CENSUS_MIPS:
        raise TextureError(f"implausible mip count {levels}")
    out, w, hh = [], h["width"], h["height"]
    for _ in range(levels):
        out.append((w, hh, level_bytes(h["layout"], w, hh)))
        w, hh = max(1, w // 2), max(1, hh // 2)
    return out


def decode_level(layout: str, data: bytes, width: int, height: int):
    """One stored level as an RGBA uint8 array of shape (height, width, 4), values as stored (DXT2 stays premultiplied)."""
    import numpy as np

    if layout == "A8R8G8B8":
        bgra = np.frombuffer(data, np.uint8).reshape(height, width, 4)
        return bgra[..., [2, 1, 0, 3]].copy()
    if layout == "A1R5G5B5":
        v = np.frombuffer(data, "<u2").reshape(height, width).astype(np.uint16)
        r, g, b = (v >> 10) & 31, (v >> 5) & 31, v & 31
        five = lambda c: ((c << 3) | (c >> 2)).astype(np.uint8)
        return np.stack([five(r), five(g), five(b), np.where(v >> 15, 255, 0).astype(np.uint8)], -1)
    block_bytes = 8 if layout == "DXT1" else 16
    bw, bh = max(1, (width + 3) // 4), max(1, (height + 3) // 4)
    blocks = np.frombuffer(data, np.uint8).reshape(bh, bw, block_bytes)
    colour = blocks[..., block_bytes - 8:]
    c0 = colour[..., 0].astype(np.uint16) | (colour[..., 1].astype(np.uint16) << 8)
    c1 = colour[..., 2].astype(np.uint16) | (colour[..., 3].astype(np.uint16) << 8)
    selectors = (colour[..., 4].astype(np.uint32) | (colour[..., 5].astype(np.uint32) << 8) |
                 (colour[..., 6].astype(np.uint32) << 16) | (colour[..., 7].astype(np.uint32) << 24))

    def rgb(c):
        r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
        return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], -1).astype(np.int32)

    p0, p1 = rgb(c0), rgb(c1)
    four = (c0 > c1)[..., None] if layout == "DXT1" else np.ones(c0.shape + (1,), bool)
    p2 = np.where(four, (2 * p0 + p1) // 3, (p0 + p1) // 2)
    p3 = np.where(four, (p0 + 2 * p1) // 3, 0)
    palette = np.stack([p0, p1, p2, p3], 2)                                   # (bh, bw, 4, 3)
    alpha_palette = np.full(c0.shape + (4,), 255, np.int32)
    if layout == "DXT1":
        alpha_palette[..., 3] = np.where(c0 > c1, 255, 0)
    index = np.stack([(selectors >> (2 * p)) & 3 for p in range(16)], -1).astype(np.int64)   # (bh, bw, 16)
    rgb_out = np.take_along_axis(palette, index[..., None].repeat(3, -1), 2)  # (bh, bw, 16, 3)
    alpha = np.take_along_axis(alpha_palette, index, 2)
    if layout in ("DXT2", "DXT3"):
        bits = np.zeros(c0.shape, np.uint64)
        for i in range(8):
            bits |= blocks[..., i].astype(np.uint64) << np.uint64(8 * i)
        alpha = np.stack([((bits >> np.uint64(4 * p)) & np.uint64(15)).astype(np.int32) * 17 for p in range(16)], -1)
    elif layout in ("DXT4", "DXT5"):
        a0 = blocks[..., 0].astype(np.int32)
        a1 = blocks[..., 1].astype(np.int32)
        gt = a0 > a1
        ap = np.stack([
            a0,
            a1,
            np.where(gt, (6 * a0 + 1 * a1) // 7, (4 * a0 + 1 * a1) // 5),
            np.where(gt, (5 * a0 + 2 * a1) // 7, (3 * a0 + 2 * a1) // 5),
            np.where(gt, (4 * a0 + 3 * a1) // 7, (2 * a0 + 3 * a1) // 5),
            np.where(gt, (3 * a0 + 4 * a1) // 7, (1 * a0 + 4 * a1) // 5),
            np.where(gt, (2 * a0 + 5 * a1) // 7, 0),
            np.where(gt, (1 * a0 + 6 * a1) // 7, 255),
        ], 2)
        abits = np.zeros(c0.shape, np.uint64)
        for i in range(6):
            abits |= blocks[..., 2 + i].astype(np.uint64) << np.uint64(8 * i)
        aidx = np.stack([((abits >> np.uint64(3 * p)) & np.uint64(7)) for p in range(16)], -1).astype(np.int64)
        alpha = np.take_along_axis(ap, aidx, 2)
    pixels = np.concatenate([rgb_out, alpha[..., None]], -1).reshape(bh, bw, 4, 4, 4)
    image = pixels.transpose(0, 2, 1, 3, 4).reshape(bh * 4, bw * 4, 4)
    return image[:height, :width].astype(np.uint8)


def reduce_2x2(image):
    """A 2x2 box reduction (a 1-pixel axis is averaged along the other axis only; odd sides > 1 floor-crop)."""
    import numpy as np

    h, w = image.shape[:2]
    fy, fx = (2 if h > 1 else 1), (2 if w > 1 else 1)
    cropped = image[:(h // fy) * fy, :(w // fx) * fx]
    return cropped.astype(np.float64).reshape(h // fy, fy, w // fx, fx, 4).mean((1, 3))


def decode_chain(dds: bytes, h: dict) -> list:
    """Every stored level, largest first, decoded to RGBA."""
    levels, offset = [], 128
    for width, height, size in chain(h):
        levels.append(decode_level(h["layout"], dds[offset:offset + size], width, height))
        offset += size
    return levels


def mip_errors(levels: list) -> list[tuple[float, float]]:
    """For each level below the top: (mean absolute RGB difference, mean absolute alpha difference) from the reduced level above."""
    import numpy as np

    errors = []
    for above, level in zip(levels, levels[1:]):
        diff = np.abs(reduce_2x2(above) - level.astype(np.float64))
        errors.append((float(diff[..., :3].mean()), float(diff[..., 3].mean())))
    return errors


def alpha_rule(levels: list, counts: list[list[int]]) -> bool:
    """For a chain whose top alpha is only 0 or 255: adds, per number of opaque parents (0-4) in the level above, how many
    stored pixels are opaque and how many there are. Returns False (adding nothing) for any other alpha."""
    import numpy as np

    if not set(np.unique(levels[0][..., 3]).tolist()) <= {0, 255}:
        return False
    for above, level in zip(levels, levels[1:]):
        h, w = above.shape[:2]
        if h < 2 or w < 2:
            continue
        opaque_parents = (above[:(h // 2) * 2, :(w // 2) * 2, 3].reshape(h // 2, 2, w // 2, 2) == 255).sum((1, 3))
        for n in range(5):
            chosen = opaque_parents == n
            counts[n][0] += int((level[..., 3][chosen] == 255).sum())
            counts[n][1] += int(chosen.sum())
    return True


def alpha_use(layout: str, top: bytes, width: int, height: int) -> str:
    """How the top level uses alpha: none (all opaque), binary (0 or full only) or graded."""
    if layout == "DXT1":
        for block in range(len(top) // 8):
            c0, c1, selectors = struct.unpack_from("<HHI", top, block * 8)
            if c0 <= c1 and any(((selectors >> (2 * p)) & 3) == 3 for p in range(16)):
                return "binary"
        return "none"
    if layout in ("DXT2", "DXT3"):
        values = set()
        for block in range(len(top) // 16):
            bits = int.from_bytes(top[block * 16:block * 16 + 8], "little")
            values.update((bits >> (4 * p)) & 0xF for p in range(16))
        return "none" if values == {15} else "binary" if values <= {0, 15} else "graded"
    if layout == "A1R5G5B5":
        if len(top) < width * height * 2:
            return "unknown"
        tops = {top[2 * i + 1] >> 7 for i in range(width * height)}
        return "none" if tops == {1} else "binary"
    if layout == "A8R8G8B8":
        if len(top) < width * height * 4:
            return "unknown"
        values = set(top[3::4])
        return "none" if values == {255} else "binary" if values <= {0, 255} else "graded"
    return "unknown"


def census_bytes(raw: bytes, mips: bool = False) -> dict:
    dds = inflate_aya(raw)
    h = header(dds)
    if not h["width"] or not h["height"]:
        raise TextureError("zero DDS dimension")
    levels = chain(h)
    expected = sum(size for _, _, size in levels)
    payload = len(dds) - 128
    problems = []
    if payload != expected:
        problems.append(f"payload {payload} bytes, mip chain {expected}")
    top = levels[0][2]
    if h["flags"] & DDSD_LINEARSIZE and h["pitch"] != top:
        problems.append(f"linear size {h['pitch']} differs from the top level's {top}")
    if h["flags"] & DDSD_PITCH and h["pitch"] != top // max(1, h["height"]):
        problems.append(f"pitch {h['pitch']} differs from the row size {top // max(1, h['height'])}")
    mipmapped = len(levels) > 1
    if mipmapped != bool(h["caps1"] & DDSCAPS_MIPMAP):
        problems.append("the mipmap cap disagrees with the mip count")
    if h["caps2"]:
        problems.append(f"caps2 {h['caps2']:#x} (cube map or volume)")
    full_chain = (max(h["width"], h["height"]).bit_length())
    top_slice = dds[128:128 + top]
    alpha = alpha_use(h["layout"], top_slice, h["width"], h["height"]) if len(top_slice) == top else "unknown"
    return {"layout": h["layout"], "size": (h["width"], h["height"]), "levels": len(levels),
            "full_chain": len(levels) == full_chain, "power_of_two": all(v & (v - 1) == 0 for v in (h["width"], h["height"])),
            "alpha": alpha, "problems": problems,
            "levels_rgba": decode_chain(dds, h) if mips and not problems and len(levels) > 1 else []}


MAX_CENSUS_SOURCE_BYTES = 64 * 1024 * 1024


def _has_traversal_or_reparse(path: Path) -> bool:
    raw = Path(path)
    if ".." in raw.parts:
        return True
    abs_path = Path(os.path.abspath(raw))
    current = Path(abs_path.anchor)
    for component in abs_path.parts[1:]:
        current /= component
        try:
            info = os.lstat(current)
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            return True
    return False


def _read_regular_bounded(path: Path, max_bytes: int = MAX_CENSUS_SOURCE_BYTES) -> bytes:
    raw = Path(path)
    if ".." in raw.parts:
        raise TextureError(f"{path}: parent directory traversal is not allowed")
    abs_path = Path(os.path.abspath(raw))
    if all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")):
        try:
            fd = _open_nofollow_regular(abs_path)
        except OSError as error:
            raise TextureError(f"{path}: cannot open ({error.strerror or error})") from None
    else:
        if _has_traversal_or_reparse(abs_path):
            raise TextureError(f"{path}: symlink or reparse component is not allowed")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(abs_path, flags)
        except OSError as error:
            raise TextureError(f"{path}: cannot open ({error.strerror or error})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise TextureError(f"{path}: not a regular file")
        if info.st_size > max_bytes:
            raise TextureError(f"{path}: exceeds {max_bytes}-byte limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    except OSError as error:
        raise TextureError(f"{path}: cannot read ({error.strerror or error})") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise TextureError(f"{path}: exceeds {max_bytes}-byte limit")
    return data


def _resolve_subdir_ci(root: Path, *components: str) -> Path | None:
    current = root
    for part in components:
        wanted = part.lower()
        try:
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.lower() == wanted]
        except OSError as error:
            raise TextureError(f"{current}: cannot list directory ({error.strerror or error})") from None
        if len(matches) > 1:
            names = ", ".join(sorted(entry.name for entry in matches))
            raise TextureError(f"ambiguous case-colliding directory under {current}: {names}")
        if not matches:
            return None
        entry = matches[0]
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            raise TextureError(f"{entry.path}: expected a regular directory")
        current = Path(entry.path)
    return current


def census(path: Path, mips: bool = False) -> dict:
    return census_bytes(_read_regular_bounded(path), mips)


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", type=_nonempty_path, default=os.environ.get("BEA_GAME") or None, help="the game folder, only read (default $BEA_GAME)")
    parser.add_argument("--mips", action="store_true", help="decode every mip level and compare it with the level above")
    args = parser.parse_args(argv)
    if args.game is None:
        parser.error("name the game folder with --game or BEA_GAME")
    raw_game = Path(args.game)
    if _has_traversal_or_reparse(raw_game):
        print(f"game folder must not contain symlinks or '..' traversal: {args.game}", file=sys.stderr)
        return 2
    game_dir = Path(os.path.abspath(raw_game))
    try:
        game_info = os.lstat(game_dir)
    except OSError as error:
        print(f"cannot inspect game folder {args.game}: {error.strerror or error}", file=sys.stderr)
        return 2
    if stat.S_ISLNK(game_info.st_mode) or not stat.S_ISDIR(game_info.st_mode):
        print(f"game folder is not a regular directory: {args.game}", file=sys.stderr)
        return 2
    files: list[tuple[str, Path]] = []
    try:
        resources = _resolve_subdir_ci(game_dir, "data", "resources")
        if resources is not None:
            for shelf in SHELVES:
                shelf_dir = _resolve_subdir_ci(resources, shelf)
                if shelf_dir is None:
                    continue
                with os.scandir(shelf_dir) as entries:
                    found = sorted(
                        (
                            Path(entry.path)
                            for entry in entries
                            if entry.name.lower().endswith(".aya")
                            and not entry.is_symlink()
                            and entry.is_file(follow_symlinks=False)
                        ),
                        key=lambda p: p.name.casefold(),
                    )
                files.extend((shelf, p) for p in found)
    except TextureError as error:
        print(str(error), file=sys.stderr)
        return 2
    if not files:
        print(f"no textures under {args.game}", file=sys.stderr)
        return 2
    digest = hashlib.sha256()
    tally: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    failures, mip_rows, binary_alpha = [], [], 0
    worst_rgb = {label: 0.0 for _, label in SIZE_BANDS}
    rule = [[0, 0] for _ in range(5)]
    for shelf, path in files:
        try:
            raw = _read_regular_bounded(path)
        except TextureError as error:
            failures.append(f"{path.name}: {error}")
            continue
        digest.update(f"{shelf}/{path.name} {hashlib.sha256(raw).hexdigest()}\n".encode())
        try:
            row = census_bytes(raw, args.mips)
        except (TextureError, zlib.error, struct.error) as error:
            failures.append(f"{path.name}: {error}")
            continue
        tally["format"][f"{shelf} {row['layout']}"] += 1
        tally["alpha"][f"{row['layout']} {row['alpha']}"] += 1
        tally["mips"][f"{row['levels']} level{'s' if row['levels'] != 1 else ''}" + (" (full chain)" if row["full_chain"] and row["levels"] > 1 else "")] += 1
        tally["shape"]["power-of-two" if row["power_of_two"] else "not power-of-two"] += 1
        tally["shape"]["square" if row["size"][0] == row["size"][1] else "not square"] += 1
        tally["size"][f"{row['size'][0]}x{row['size'][1]}"] += 1
        for problem in row["problems"]:
            failures.append(f"{path.name}: {problem}")
        if row["levels_rgba"]:
            errors = mip_errors(row["levels_rgba"])
            for (width, height), (rgb, alpha) in zip(((l.shape[1], l.shape[0]) for l in row["levels_rgba"][1:]), errors):
                band = next(label for limit, label in SIZE_BANDS if min(width, height) >= limit)
                worst_rgb[band] = max(worst_rgb[band], rgb)
            worst = max(errors, key=lambda e: e[0])
            mip_rows.append((worst[0], errors.index(worst) + 1, row["layout"], f"{shelf}/{path.name}"))
            binary_alpha += alpha_rule(row["levels_rgba"], rule)
    print(f"DDS_CENSUS: {len(files)} textures; {len(failures)} problems; manifest {digest.hexdigest()}")
    for key in ("format", "alpha", "mips", "shape"):
        print(f"  {key}: " + ", ".join(f"{name} {count}" for name, count in sorted(tally[key].items())))
    print("  common sizes: " + ", ".join(f"{name} {count}" for name, count in tally["size"].most_common(8)))
    if args.mips:
        print(f"MIP_CHECK: {len(mip_rows)} mipmapped textures; worst mean RGB difference of a stored level from the 2x2 "
              "reduction of the level above, by the level's smaller side: " +
              ", ".join(f"{label} px {worst_rgb[label]:.2f}" for _, label in SIZE_BANDS))
        print(f"MIP_ALPHA: {binary_alpha} mipmapped textures with only on/off alpha; a lower-level pixel is opaque for n opaque "
              "parents: " + ", ".join(f"n={n} {opaque}/{total}" for n, (opaque, total) in enumerate(rule)))
        for rgb, level, layout, name in sorted(mip_rows, reverse=True)[:8]:
            print(f"  MIP {name} level {level} ({layout}): RGB {rgb:.2f}")
    for failure in failures[:40]:
        print("PROBLEM " + failure)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
