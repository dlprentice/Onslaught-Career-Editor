# SPDX-License-Identifier: GPL-3.0-only
"""Corpus-wide AYA chunk inventory.

Read-only. Walks every ``.aya`` under a retail ``data/resources`` tree, inflates
it, and enumerates every tagged chunk with its total byte volume, occurrence
count, container family, and parent tag.

This answers "what does the retail format contain" independently of what any
extraction path chooses to read. It reports framing and byte volume only and
makes no claim about the semantics of any tag.

Framing rules established empirically against the retail corpus:

* An AYA file is a sequence of ``<u32 compressedLength><zlib member>`` records.
* An inflated payload is a stream of ``<4-byte tag><u32 payloadSize><payload>``
  records. Tag bytes are printable ASCII; ``MAP!`` shows the alphabet is not
  restricted to ``[A-Z]``.
* Some container payloads carry a fixed header before the record stream
  (4 bytes for ``ENGN``/``MAP!``/``SURF``, 8 for ``HFLD``, 24 for ``CSSD``,
  20 for ``SSPT``). The walker recovers those by trying a small set of header
  sizes and accepting the first that consumes the payload exactly.

Usage:
    python ./tools/aya_corpus_chunk_inventory.py --resources <path> --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import struct
import sys
import time
import zlib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_discovery as discovery  # noqa: E402
from safe_generated_output import SecuredOutputRoot  # noqa: E402

MAX_SOURCE = 64 * 1024 * 1024
MAX_INFLATED = 256 * 1024 * 1024
MAX_MEMBERS = 4096
MAX_DEPTH = 10
HEADER_CANDIDATES = (0, 4, 8, 20, 24)

# Tags whose payload is bulk data, not a record stream. Treating them as
# containers risks framing noise. Membership is asserted by the mesh-format
# contract in onslaught-godot's rebuild/tools/aya_battleengine_identity_analyzer.py and by the
# world parsers in its rebuild/tools/materialize_retail_assets.py.
OPAQUE_TAGS = frozenset(
    {
        b"VBUF", b"IBUF", b"TEXR", b"CMVB", b"CMSP", b"CMST", b"TEXB",
        b"HORI", b"HPOS", b"HFOV", b"VHFM", b"CHLD", b"PRNT", b"NMIC",
        b"REFR", b"CPOS", b"CORI", b"CEMT", b"PMS2", b"CAMD",
        b"BONE", b"BONW", b"BONS",
        b"DATA", b"PALT", b"MSHD", b"MXRS", b"CTEX", b"TFRM",
        b"RLWD", b"BSWD", b"WDAT", b"OUTL", b"IMPO", b"GDAT", b"DXFT",
        b"FGEN", b"AYAD", b"LVLR", b"TARG", b"LNDS", b"VSDS", b"PMIB",
        b"DMKR", b"CHFD", b"CMTX", b"CMCL", b"SMAP",
    }
)


def _valid_tag(tag: bytes) -> bool:
    return (
        len(tag) == 4
        and 65 <= tag[0] <= 90
        and all(32 <= byte < 127 for byte in tag)
    )


def inflate_aya(source: bytes) -> bytes:
    if len(source) > MAX_SOURCE:
        raise ValueError("source limit")
    out = bytearray()
    pos = 0
    members = 0
    while pos < len(source):
        if members >= MAX_MEMBERS:
            raise ValueError("member limit")
        if len(source) - pos < 4:
            raise ValueError("truncated member header")
        length = struct.unpack_from("<I", source, pos)[0]
        pos += 4
        if length == 0 or length > len(source) - pos:
            raise ValueError("member length")
        member = source[pos : pos + length]
        pos += length
        dec = zlib.decompressobj()
        remaining = MAX_INFLATED - len(out)
        inflated = dec.decompress(member, remaining + 1)
        if len(inflated) > remaining or dec.unconsumed_tail:
            raise ValueError("inflate limit")
        if not dec.eof:
            raise ValueError("incomplete zlib member")
        if dec.unused_data:
            raise ValueError("trailing zlib data")
        out.extend(inflated + dec.flush())
        members += 1
    return bytes(out)


def frame_records(data: bytes, start: int) -> list[tuple[bytes, int, int]] | None:
    """Return [(tag, payloadOffset, payloadSize)] when ``data[start:]`` frames exactly."""
    pos = start
    records: list[tuple[bytes, int, int]] = []
    while pos < len(data):
        if pos + 8 > len(data):
            return None
        tag = data[pos : pos + 4]
        if not _valid_tag(tag):
            return None
        size = struct.unpack_from("<I", data, pos + 4)[0]
        end = pos + 8 + size
        if end > len(data) or end < pos + 8:
            return None
        records.append((tag, pos + 8, size))
        pos = end
        if len(records) > 500_000:
            return None
    return records if records else None


def frame_any(data: bytes) -> tuple[int, list[tuple[bytes, int, int]]] | None:
    for header in HEADER_CANDIDATES:
        if header >= len(data):
            continue
        records = frame_records(data, header)
        if records is not None:
            return header, records
    return None


def walk(data: bytes, start: int, family: str, out: dict, depth: int, parent: str) -> None:
    records = frame_records(data, start)
    if records is None:
        return
    for tag, offset, size in records:
        name = tag.decode("ascii", "replace")
        rec = out.setdefault(
            name,
            {
                "count": 0,
                "payloadBytes": 0,
                "leafBytes": 0,
                "families": Counter(),
                "parents": Counter(),
                "children": Counter(),
                "sizes": Counter(),
                "container": False,
                "headerBytes": Counter(),
            },
        )
        rec["count"] += 1
        rec["payloadBytes"] += size
        rec["families"][family] += 1
        rec["parents"][parent] += 1
        if size in rec["sizes"] or len(rec["sizes"]) < 40:
            rec["sizes"][size] += 1
        payload = data[offset : offset + size]
        framed = None
        if depth < MAX_DEPTH and tag not in OPAQUE_TAGS and size >= 8:
            framed = frame_any(payload)
        if framed is None:
            rec["leafBytes"] += size
        else:
            header, children = framed
            rec["container"] = True
            rec["headerBytes"][header] += 1
            rec["leafBytes"] += header
            for child_tag, _, _ in children:
                rec["children"][child_tag.decode("ascii", "replace")] += 1
            walk(payload, header, family, out, depth + 1, name)


def classify(inflated: bytes) -> tuple[str, int]:
    head = inflated[:4]
    if head == b"DDS ":
        return "DDS", -1
    if head == b"CMSH" and len(inflated) >= 380:
        return "CMSH", 380
    if head == b"LVLR":
        return "LVLR", 0
    return "OTHER:" + head.decode("ascii", "replace"), 0


def _absolutize_preserving_traversal(path: Path) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        return raw if raw.is_absolute() else (Path(os.getcwd()) / raw)
    return Path(os.path.abspath(raw))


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


def _read_bounded_aya(path: Path) -> bytes:
    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise ValueError(f"parent directory traversal is not allowed: {path}")
    abs_path = Path(os.path.abspath(raw_path))
    parts = abs_path.parts
    if len(parts) < 2:
        raise ValueError(f"not a regular file: {path}")
    if hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
        current_fd = os.open(parts[0], dir_flags)
        try:
            for index, component in enumerate(parts[1:]):
                is_last = index == len(parts) - 2
                child_fd = os.open(component, file_flags if is_last else dir_flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = child_fd
            fd = current_fd
        except BaseException:
            os.close(current_fd)
            raise
    else:
        if _has_traversal_or_reparse(abs_path):
            raise ValueError(f"symlink or reparse component is not allowed: {path}")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(abs_path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(MAX_SOURCE + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_SOURCE:
        raise ValueError("source limit")
    return raw


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def _iter_regular_ayas(resources: Path) -> list[Path]:
    return sorted(discovery.matching_files(resources, lambda name: name.endswith(".aya"), recursive=True))


def run_self_test() -> int:
    import tempfile
    from unittest import mock

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        res = root / "resources"
        res.mkdir()
        payload = b"TEST" + struct.pack("<I", 4) + b"\x1a\r\n\x00"
        compressed = zlib.compress(payload)
        aya_bytes = struct.pack("<I", len(compressed)) + compressed
        aya_path = res / "sample.aya"
        aya_path.write_bytes(aya_bytes)
        assert _iter_regular_ayas(res) == [aya_path]
        alias = res / "SAMPLE.AYA"
        alias.symlink_to(aya_path)
        try:
            _iter_regular_ayas(res)
        except discovery.DiscoveryError as error:
            assert "ambiguous case-colliding" in str(error)
        else:
            raise AssertionError("case-colliding archive was accepted")
        alias.unlink()

        # Normal POSIX read + inflate round-trip.
        assert _read_bounded_aya(aya_path) == aya_bytes
        assert inflate_aya(aya_bytes) == payload

        # Non-POSIX/Windows fallback must include O_BINARY and still reject ancestor symlinks/traversal.
        recorded_flags: list[int] = []
        real_os = os
        real_open = real_os.open
        fake_o_binary = 0x8000

        class _FakeOs:
            O_RDONLY = real_os.O_RDONLY
            O_NOFOLLOW = getattr(real_os, "O_NOFOLLOW", 0)
            O_NONBLOCK = getattr(real_os, "O_NONBLOCK", 0)
            O_CLOEXEC = getattr(real_os, "O_CLOEXEC", 0)
            O_BINARY = fake_o_binary

            def __getattr__(self, name: str):
                if name == "O_DIRECTORY":
                    raise AttributeError(name)
                return getattr(real_os, name)

            def open(self, path, flags, *args, **kwargs):
                recorded_flags.append(flags)
                return real_open(path, flags & ~fake_o_binary, *args, **kwargs)

        with mock.patch.object(sys.modules[__name__], "os", _FakeOs()):
            assert _read_bounded_aya(aya_path) == aya_bytes
        assert recorded_flags and (recorded_flags[0] & fake_o_binary) == fake_o_binary

        # Symlinked ancestor and '..' traversal must fail closed on both paths.
        sym_res = root / "sym_resources"
        sym_res.symlink_to(res, target_is_directory=True)
        for bad_path in (sym_res / "sample.aya", res / ".." / "resources" / "sample.aya"):
            for fake in (False, True):
                ctx = mock.patch.object(sys.modules[__name__], "os", _FakeOs()) if fake else None
                try:
                    if ctx is not None:
                        ctx.__enter__()
                    try:
                        _read_bounded_aya(bad_path)
                    except (ValueError, OSError):
                        pass
                    else:
                        raise AssertionError(f"expected refusal for {bad_path} (fallback={fake})")
                finally:
                    if ctx is not None:
                        ctx.__exit__(None, None, None)

        # File exceeding MAX_SOURCE must be refused.
        with mock.patch.object(sys.modules[__name__], "MAX_SOURCE", 4):
            try:
                _read_bounded_aya(aya_path)
            except ValueError as err:
                assert "source limit" in str(err)
            else:
                raise AssertionError("expected MAX_SOURCE refusal")

    print("aya_corpus_chunk_inventory self-test: PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resources", type=_nonempty_path)
    ap.add_argument("--json", type=_nonempty_path)
    ap.add_argument("--self-test", action="store_true", help="Run built-in reader and framing checks without game assets")
    args = ap.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if args.resources is None:
        ap.error("--resources is required")

    if _has_traversal_or_reparse(args.resources):
        raise SystemExit(f"resources directory does not exist or is not a regular directory: {args.resources}")
    resources = Path(os.path.abspath(args.resources))
    if resources.is_symlink() or not resources.is_dir():
        raise SystemExit(f"resources directory does not exist or is not a regular directory: {resources}")
    json_out = _absolutize_preserving_traversal(args.json) if args.json is not None else None

    started = time.perf_counter()
    tags: dict[str, dict] = {}
    families = Counter()
    family_bytes = Counter()
    family_compressed = Counter()
    dds_fourcc = Counter()
    inflate_seconds = 0.0
    total_files = 0

    try:
        paths = _iter_regular_ayas(resources)
    except discovery.DiscoveryError as error:
        raise SystemExit(str(error)) from error
    for path in paths:
        raw = _read_bounded_aya(path)
        t0 = time.perf_counter()
        data = inflate_aya(raw)
        inflate_seconds += time.perf_counter() - t0
        total_files += 1
        family, start = classify(data)
        families[family] += 1
        family_bytes[family] += len(data)
        family_compressed[family] += len(raw)
        if family == "DDS":
            dds_fourcc[data[84:88].decode("ascii", "replace")] += 1
            continue
        if family == "CMSH":
            tags.setdefault(
                "CMSH:header",
                {
                    "count": 0, "payloadBytes": 0, "leafBytes": 0,
                    "families": Counter(), "parents": Counter(), "children": Counter(),
                    "sizes": Counter(), "container": False, "headerBytes": Counter(),
                },
            )
            rec = tags["CMSH:header"]
            rec["count"] += 1
            rec["payloadBytes"] += 380
            rec["leafBytes"] += 380
            rec["families"]["CMSH"] += 1
            rec["parents"]["<file>"] += 1
        walk(data, start, family, tags, 0, "<file>")

    elapsed = time.perf_counter() - started
    report = {
        "files": total_files,
        "elapsedSeconds": round(elapsed, 3),
        "inflateSeconds": round(inflate_seconds, 3),
        "families": dict(families),
        "familyInflatedBytes": dict(family_bytes),
        "familyCompressedBytes": dict(family_compressed),
        "ddsFourCC": dict(dds_fourcc),
        "tags": {
            name: {
                "count": rec["count"],
                "payloadBytes": rec["payloadBytes"],
                "leafBytes": rec["leafBytes"],
                "container": rec["container"],
                "families": dict(rec["families"]),
                "parents": dict(rec["parents"]),
                "children": dict(rec["children"]),
                "headerBytes": dict(rec["headerBytes"]),
                "distinctSizes": len(rec["sizes"]),
                "commonSizes": rec["sizes"].most_common(4),
            }
            for name, rec in sorted(tags.items(), key=lambda kv: -kv[1]["leafBytes"])
        },
    }
    text = json.dumps(report, indent=2)
    if json_out is not None:
        with SecuredOutputRoot(json_out.parent, protected_sources=(resources,)) as output:
            output.atomic_write_text(json_out, text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
