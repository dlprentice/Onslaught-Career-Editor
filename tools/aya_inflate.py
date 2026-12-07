#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Shared bounded AYA zlib-member inflater for onslaught-toolkit decoders.

PC Battle Engine Aquila `.aya` archives consist of one or more concatenated
members, each framed as a little-endian uint32 compressed byte length followed
by a complete RFC 1950 zlib stream. This module enforces consistent bounds on
compressed size, member count, per-member inflated size, and total inflated
size so decoders fail closed without unbounded memory allocation.
"""
from __future__ import annotations

import struct
import zlib

DEFAULT_MAX_COMPRESSED_BYTES = 128 << 20
DEFAULT_MAX_INFLATED_BYTES = 256 << 20
DEFAULT_MAX_MEMBERS = 4096
DEFAULT_MAX_MEMBER_COMPRESSED_BYTES = 32 << 20


class AyaInflateError(ValueError):
    """Raised when an AYA stream is malformed or exceeds safety bounds."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        offset: int = 0,
        member_index: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.offset = offset
        self.member_index = member_index


def inflate_member_list(
    members: list[bytes],
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_inflated_bytes: int = DEFAULT_MAX_INFLATED_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_member_compressed_bytes: int = DEFAULT_MAX_MEMBER_COMPRESSED_BYTES,
    max_member_inflated_bytes: int | None = None,
) -> list[bytes]:
    """Inflate already-framed zlib members with strict compressed and inflated limits."""
    if not members or len(members) > max_members:
        raise AyaInflateError(
            "member_count_limit" if members else "empty_archive",
            "archive is empty or exceeds the member-count limit",
        )
    blocks: list[bytes] = []
    packed_total = 0
    inflated_total = 0
    for index, member in enumerate(members):
        packed_total += len(member) + 4
        if not 0 < len(member) <= max_member_compressed_bytes or packed_total > max_compressed_bytes:
            raise AyaInflateError(
                "member_length_limit" if len(member) > max_member_compressed_bytes else (
                    "invalid_member_length" if len(member) == 0 else "compressed_limit"
                ),
                f"compressed archive/member limit at member {index}",
                member_index=index,
            )
        remaining = max_inflated_bytes - inflated_total
        limit = remaining if max_member_inflated_bytes is None else min(max_member_inflated_bytes, remaining)
        decoder = zlib.decompressobj()
        try:
            block = decoder.decompress(member, limit + 1)
        except zlib.error as error:
            raise AyaInflateError(
                "zlib_member",
                f"invalid zlib data in member {index}",
                member_index=index,
            ) from error
        if len(block) > limit or decoder.unconsumed_tail:
            raise AyaInflateError(
                "inflate_limit",
                f"inflated archive/member limit at member {index}",
                member_index=index,
            )
        if not decoder.eof:
            raise AyaInflateError(
                "incomplete_zlib_member",
                f"truncated zlib stream in member {index}",
                member_index=index,
            )
        if decoder.unused_data:
            raise AyaInflateError(
                "trailing_zlib_data",
                f"trailing data after zlib stream in member {index}",
                member_index=index,
            )
        tail = decoder.flush()
        if tail:
            if len(block) + len(tail) > limit:
                raise AyaInflateError(
                    "inflate_limit",
                    f"inflated archive/member limit at member {index}",
                    member_index=index,
                )
            block += tail
        inflated_total += len(block)
        blocks.append(block)
    return blocks


def iter_aya_members(
    source: bytes,
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_inflated_bytes: int = DEFAULT_MAX_INFLATED_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_member_compressed_bytes: int = DEFAULT_MAX_MEMBER_COMPRESSED_BYTES,
    max_member_inflated_bytes: int | None = None,
    allow_empty: bool = False,
):
    """Yield each inflated member block of an AYA archive lazily with strict bounds."""
    if len(source) > max_compressed_bytes:
        raise AyaInflateError("compressed_limit", "AYA compressed size exceeds limit")
    if not source:
        if allow_empty:
            return
        raise AyaInflateError("empty_archive", "empty AYA archive")

    index = 0
    total_inflated = 0
    member_count = 0
    total_len = len(source)

    while index < total_len:
        header_offset = index
        if member_count >= max_members:
            raise AyaInflateError(
                "member_count_limit",
                "AYA member count exceeds limit",
                offset=header_offset,
                member_index=member_count,
            )
        if index + 4 > total_len:
            raise AyaInflateError(
                "truncated_member_header",
                "truncated AYA member length",
                offset=header_offset,
                member_index=member_count,
            )
        (size,) = struct.unpack_from("<I", source, index)
        index += 4
        if size == 0:
            raise AyaInflateError(
                "invalid_member_length",
                "bad AYA member length",
                offset=header_offset,
                member_index=member_count,
            )
        if size > max_member_compressed_bytes:
            raise AyaInflateError(
                "member_length_limit",
                "AYA member compressed length exceeds limit",
                offset=header_offset,
                member_index=member_count,
            )
        end = index + size
        if end > total_len:
            raise AyaInflateError(
                "member_overrun",
                "bad AYA member length",
                offset=header_offset,
                member_index=member_count,
            )
        remaining = max_inflated_bytes - total_inflated
        limit = remaining if max_member_inflated_bytes is None else min(max_member_inflated_bytes, remaining)
        decoder = zlib.decompressobj()
        try:
            inflated = decoder.decompress(source[index:end], limit + 1)
        except zlib.error as error:
            raise AyaInflateError(
                "zlib_member",
                f"invalid zlib stream in AYA member {member_count}",
                offset=header_offset,
                member_index=member_count,
            ) from error
        if len(inflated) > limit or decoder.unconsumed_tail:
            raise AyaInflateError(
                "inflate_limit",
                "AYA inflated size exceeds limit",
                offset=header_offset,
                member_index=member_count,
            )
        if not decoder.eof:
            raise AyaInflateError(
                "incomplete_zlib_member",
                "incomplete zlib stream in AYA member",
                offset=header_offset,
                member_index=member_count,
            )
        if decoder.unused_data:
            raise AyaInflateError(
                "trailing_zlib_data",
                "trailing bytes after zlib stream in AYA member",
                offset=header_offset,
                member_index=member_count,
            )
        tail = decoder.flush()
        if tail:
            if len(inflated) + len(tail) > limit:
                raise AyaInflateError(
                    "inflate_limit",
                    "AYA inflated size exceeds limit",
                    offset=header_offset,
                    member_index=member_count,
                )
            inflated += tail
        total_inflated += len(inflated)
        index = end
        member_count += 1
        yield inflated


def inflate_aya_with_count(
    source: bytes,
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_inflated_bytes: int = DEFAULT_MAX_INFLATED_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_member_compressed_bytes: int = DEFAULT_MAX_MEMBER_COMPRESSED_BYTES,
    max_member_inflated_bytes: int | None = None,
    allow_empty: bool = False,
) -> tuple[bytes, int]:
    """Inflate a concatenated u32le-length-prefixed AYA archive; return (bytes, member_count)."""
    out = bytearray()
    member_count = 0
    for block in iter_aya_members(
        source,
        max_compressed_bytes=max_compressed_bytes,
        max_inflated_bytes=max_inflated_bytes,
        max_members=max_members,
        max_member_compressed_bytes=max_member_compressed_bytes,
        max_member_inflated_bytes=max_member_inflated_bytes,
        allow_empty=allow_empty,
    ):
        out.extend(block)
        member_count += 1
    return bytes(out), member_count


def inflate_aya_bytes(
    source: bytes,
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_inflated_bytes: int = DEFAULT_MAX_INFLATED_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_member_compressed_bytes: int = DEFAULT_MAX_MEMBER_COMPRESSED_BYTES,
    max_member_inflated_bytes: int | None = None,
    allow_empty: bool = False,
) -> bytes:
    """Inflate an AYA archive and return its concatenated uncompressed bytes."""
    return inflate_aya_with_count(
        source,
        max_compressed_bytes=max_compressed_bytes,
        max_inflated_bytes=max_inflated_bytes,
        max_members=max_members,
        max_member_compressed_bytes=max_member_compressed_bytes,
        max_member_inflated_bytes=max_member_inflated_bytes,
        allow_empty=allow_empty,
    )[0]
