#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The retail gate for tools/content_inventory.py: re-derive what only the real install can show, by a path that does
not run through the reader being checked, and fail on any disagreement.

tools/content_inventory_tests.py checks the rules on authored data. This reads a finished run's output and the game
folder it came from, and checks that:

  schema     every row the run wrote meets tools/content_inventory.schema.json (skipped, and said so, without jsonschema)
  files      an independent walk of the folder finds exactly the run's files and sizes and no link, special file or
             folder it cannot list, and each file can be read and still has the hash the run recorded
  judge      the mission-script judge read every level archive's worlds (otherwise no level folder's source was judged)
  account    every file's parts and spans sum to its logical size and its classes agree with its bytes
  envelope   every AYA, inflated here member by member with zlib alone, has the logical size the run reports
  chunks     every archive's top-level chunks, walked here, close exactly and reach the end of the stream
  records    every catalogue record placed by offset in an archive's inflated stream hashes, at those coordinates, to
             the SHA-256 the catalogue gave it, and lies on bytes the account does not call unknown
  images     Pillow opens every PNG, JPEG and TGA at the size the walkers report (skipped, and said so, without Pillow)
  decoders   every Ogg and Bink was read by the independent decoder and agreed (a run without one fails here)
  animation  every mesh's cached model-space frames equal its keys composed down the hierarchy
  items      item ids are unique, and every item's file is one of the run's files
  metadata   every texture, image, model, animation, sound and film item has one asset-metadata row, and the row says
             what its item says (kind, form, name, status, use and identity) and what the catalogue's record says
             (envelope, coordinates and hash). The row's own claims switch nothing off: its form must be one the file
             can hold (the file's family, the envelope, the archive chunk the bytes lie in, the stream and the magic
             the bytes open with, each stated here and read from the file), and a PE resource's type is read from the
             executable's resource tree. Every row but a mesh chain's links, their animations and the terrain mixer
             mips is placed, and its bytes, cut from the stored file or from the stream inflated here, hash to its
             SHA-256. Whether a DDS, texture record, Ogg or Bink is readable is the gate's reading of its bytes, not the
             row's status: a row that calls a readable asset unparsed fails, as does one that calls an unreadable one
             parsed. Every metadata field and every detail the bytes show equals what the gate reads from them itself (a
             DDS header, mip chain and, with Pillow, its top mip's alpha; a texture record's fields; an image, Ogg,
             Bink or bank sample header; an animation record; a damage texture's levels), or, for an unplaced row,
             what its details give
  sniffing   every file's own magic agrees with its family
  problems   no reader refused anything

The gate reads and writes nothing else. It prints counts; a failure names a file and what disagreed, never its bytes.
The exit code is 0 only when every check passes.

    python3 tools/content_inventory_gate.py --game GAME [--inventory local-data/content-inventory] [--no-compose]
"""
from __future__ import annotations

import argparse
import bisect
import collections
import errno
import hashlib
import io
import json
import math
import os
import re
import stat
import struct
import sys
import typing
import zlib
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import aya_texture_fidelity_census as texture_layout  # noqa: E402  (the PC texture record's field offsets)
import cmsh_animation_usage_census as meshcensus  # noqa: E402
import cmsh_grammar_walk as grammar  # noqa: E402
import content_inventory as inv  # noqa: E402
import install_discovery as discovery  # noqa: E402
import xap_bank_walk  # noqa: E402

try:
    from PIL import Image
except ImportError:  # the check says so; it never passes silently
    Image = None

# The catalogue envelopes whose offset and length are coordinates in the archive's inflated stream. A world body's
# records are placed inside the body instead, so they are not checked this way.
STREAM_ENVELOPE_RE = re.compile(r"^lvlr-chunk\([A-Z0-9]{4}(?:/PMSH/PMS2)?\)$")
IMAGE_SUFFIXES = (".png", ".jpg", ".tga")


class WalkError(ValueError):
    """The independent walk met a folder it cannot list, so the folder's files are not known."""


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


def walk_folder(game: Path) -> tuple[dict[str, int], list[str]]:
    """Every regular file below the folder and its size, and every other entry: a link (to a directory too, which
    os.walk lists among the directories and does not enter) or a special file, which no account can hold. A folder
    that cannot be listed, or lists its names but cannot be searched, raises WalkError instead of dropping its files."""
    if _has_traversal_or_reparse(game) or not game.is_dir():
        raise WalkError("the selected folder is a link or is not a directory")

    def unlistable(error: OSError) -> None:
        where = Path(error.filename) if error.filename else game
        name = where.relative_to(game).as_posix() if where.is_relative_to(game) else "the selected folder"
        raise WalkError(f"{name}: a folder the walk cannot list ({error.strerror})") from error

    found, irregular = {}, []
    for folder, dirs, names in os.walk(game, onerror=unlistable, followlinks=False):
        try:
            os.stat(os.path.join(folder, "."))
            reparse_dirs = [
                name for name in dirs
                if discovery.is_reparse((Path(folder) / name).lstat())
            ]
            if reparse_dirs:
                reparse_set = set(reparse_dirs)
                dirs[:] = [name for name in dirs if name not in reparse_set]
                irregular += [(Path(folder) / name).relative_to(game).as_posix() for name in reparse_dirs]
            for name in names:
                path = Path(folder) / name
                info = path.lstat()
                if not discovery.is_reparse(info) and stat.S_ISREG(info.st_mode):
                    found[path.relative_to(game).as_posix()] = info.st_size
                else:
                    irregular.append(path.relative_to(game).as_posix())
        except OSError as error:  # a folder that lists its names but cannot be searched
            raise WalkError(f"{Path(folder).relative_to(game).as_posix()}: a folder the walk cannot search "
                            f"({error.strerror})") from error
    return found, sorted(irregular)


MAX_INFLATED_ARCHIVE_BYTES = 256 * 1024 * 1024


# Intentionally independent of tools/aya_inflate.py so the inventory gate double-checks archive framing.
def inflate_members(data: bytes) -> bytes:
    """AYA's members, with nothing but zlib: u32 stored length, then a complete zlib stream."""
    out, position, total = [], 0, 0
    while position < len(data):
        if position + 4 > len(data):
            raise ValueError("truncated member length")
        (length,) = struct.unpack_from("<I", data, position)
        position += 4
        if not length or position + length > len(data):
            raise ValueError("member does not close")
        remaining = MAX_INFLATED_ARCHIVE_BYTES - total
        inflater = zlib.decompressobj()
        block = inflater.decompress(data[position:position + length], remaining + 1)
        if len(block) > remaining or inflater.unconsumed_tail:
            raise ValueError("inflated archive exceeds safety limit")
        if not inflater.eof or inflater.unused_data:
            raise ValueError("member does not close")
        total += len(block)
        out.append(block)
        position += length
    return b"".join(out)


def walk_chunks(raw: bytes) -> list[tuple[bytes, int, int]]:
    rows, position = [], 0
    while position < len(raw):
        if position + 8 > len(raw):
            raise ValueError("truncated chunk header")
        (size,) = struct.unpack_from("<I", raw, position + 4)
        if position + 8 + size > len(raw):
            raise ValueError("chunk runs past the stream")
        rows.append((raw[position:position + 4], position, size))
        position += 8 + size
    return rows


def spans_cover(spans: list, start: int, end: int) -> bool:
    return any(a < end and start < b for a, b in spans)


def _open_regular_nofollow(path: Path) -> int:
    raw = Path(path)
    if ".." in raw.parts:
        raise OSError(errno.EINVAL, "parent directory traversal is not allowed", os.fspath(path))
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
    if hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        dir_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        file_flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        current_fd: int | None = None
        try:
            current_fd = os.open(parts[0], dir_flags)
            for index, component in enumerate(parts[1:]):
                is_last = index == len(parts) - 2
                child_fd = os.open(component, file_flags if is_last else dir_flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = child_fd
            return current_fd
        except OSError:
            if current_fd is not None:
                os.close(current_fd)
            raise
    if _has_traversal_or_reparse(abs_path):
        raise OSError(errno.ELOOP, "symlink or reparse component in path", os.fspath(path))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    return os.open(abs_path, flags)


def check_files(game: Path, rows: list[dict], walked: tuple[dict[str, int], list[str]], report: "Report") -> None:
    found, irregular = walked
    listed = {row["path"]: row["storedBytes"] for row in rows}
    report.count("files walked", len(found))
    for path in irregular:
        report.fail(f"{path}: a link or special file, which no account holds")
    for path in sorted(set(found) ^ set(listed)):
        report.fail(f"{path}: in {'the folder' if path in found else 'the run'} only")
    for path in sorted(set(found) & set(listed)):
        if found[path] != listed[path]:
            report.fail(f"{path}: the run's size differs from the folder's")
    for row in rows:
        rel = row["path"]
        if rel not in found:
            continue
        path = game / rel
        try:
            fd = _open_regular_nofollow(path)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    report.fail(f"{rel}: a link or special file, which no account holds")
                    continue
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    data = handle.read()
            finally:
                os.close(fd)
        except OSError as error:
            report.fail(f"{rel}: a file the gate cannot read ({error.strerror})")
            continue
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            report.fail(f"{rel}: the file changed after the run")
        yield row, data


def check_account(row: dict, report: "Report") -> None:
    totals = row["bytes"]
    if sum(totals.values()) != row["logicalBytes"]:
        report.fail(f"{row['path']}: classes do not sum to the logical size")
    by_class: collections.Counter = collections.Counter()
    for part in row["parts"]:
        by_class[part["class"]] += part["bytes"]
    if any(by_class[klass] != totals[klass] for klass in inv.BYTE_CLASSES):
        report.fail(f"{row['path']}: parts do not sum to the classes")
    if sum(end - start for start, end, _part in row["unknownSpans"]) != totals[inv.UNKNOWN]:
        report.fail(f"{row['path']}: unknown spans do not sum to the unknown bytes")
    if sum(end - start for start, end in row["referencedSpans"]) != totals[inv.REFERENCED]:
        report.fail(f"{row['path']}: referenced spans do not sum to the referenced bytes")
    if row["class"] != inv.file_class(row["logicalBytes"], totals):
        report.fail(f"{row['path']}: its class disagrees with its bytes")
    report.count("accounts checked")


def stream_records(catalog_records: list[dict]) -> dict[str, list[dict]]:
    """The catalogue records placed in an archive's inflated stream, by folded container path."""
    out: dict[str, list[dict]] = collections.defaultdict(list)
    for record in catalog_records:
        source = record["source"]
        if STREAM_ENVELOPE_RE.match(source["envelope"]) and source["offset"] is not None and source["length"]:
            out[source["container"].casefold()].append(record)
    return out


def check_records(row: dict, raw: bytes, records: list[dict], report: "Report") -> None:
    unknown = [span[:2] for span in row["unknownSpans"]]
    for record in records:
        source = record["source"]
        start, length = source["offset"], source["length"]
        end = start + length
        if start < 0 or length < 0 or end > len(raw):
            report.fail(f"{record['id']}: its coordinates run past its stream")
        elif hashlib.sha256(raw[start:end]).hexdigest() != record["sha256"]:
            report.fail(f"{record['id']}: the bytes at its coordinates do not hash to its SHA-256")
        elif spans_cover(unknown, start, end):
            report.fail(f"{record['id']}: it lies on bytes the account calls unknown")
        else:
            report.count("records whose coordinates hash to their SHA-256")
            if spans_cover(row["referencedSpans"], start, end):
                report.count("records touching referenced bytes")


# The forms whose identity places no bytes: a mesh chain's links and their animations (the reader lists them without
# their offsets) and a terrain mixer mip (its item offset is the ERES payload's, not the mip's). Every other row must be
# placed by an envelope the gate can cut.
UNPLACED_FORMS = ("chained-mesh", "chained-animation", "terrain-mixer-mip")
ARCHIVE, MESH_FILE = "lvlr-resource-archive", "cmsh-mesh"
DDS_FILES = ("dds-texture-dxtn", "dds-texture-uncompressed")


class Home(typing.NamedTuple):
    """Where the file can hold an asset of one form, stated here and checked against the file, never read from a row."""
    kind: str                       # the item kind every asset of the form has
    envelopes: dict                 # file family -> the regular expression the row's envelope must match there
    stream: str                     # "stored" or "inflated": the file's stream its coordinates address
    chunk: str | None = None        # the archive chunk (top level) its bytes lie in, for a file of the archive family
    magic: bytes | None = None      # what its bytes open with
    whole: bool = False             # its coordinates are the whole stream


def home(kind: str, families: tuple, envelope: str, stream: str, **rest) -> Home:
    return Home(kind, {family: envelope for family in families}, stream, **rest)


MESH_ENVELOPES = {ARCHIVE: r"lvlr-chunk\(MESH/PMSH/PMS2\)", MESH_FILE: r"aya-zlib-members\(cmsh\)"}
CHAINED = {family: envelope + r"/chain#\d+" for family, envelope in MESH_ENVELOPES.items()}
FORM_HOMES = {
    "dds-file": home("texture", DDS_FILES, r"aya-zlib-members\(dds\)", "inflated", magic=b"DDS ", whole=True),
    "descriptor-text": home("texture", (ARCHIVE,), r"lvlr-chunk\(TEXT\)", "inflated", chunk="TEXT", magic=b"DXTX"),
    "descriptor-gdie": home("texture", (ARCHIVE,), r"lvlr-chunk\(GDIE\)", "inflated", chunk="GDIE", magic=b"DXTX"),
    "descriptor-imps": home("texture", (ARCHIVE,), r"lvlr-chunk\(IMPS\)", "inflated", chunk="IMPS", magic=b"DXTX"),
    "descriptor-plat": home("texture", (ARCHIVE,), r"lvlr-chunk\(PLAT\)", "inflated", chunk="PLAT", magic=b"DXTX"),
    "damage-texture": home("texture", (ARCHIVE,), r"lvlr-chunk\(DMKR\)", "inflated", chunk="DMKR"),
    "static-shadow-maps": home("texture", (ARCHIVE,), r"lvlr-chunk\(SSHD\)", "inflated", chunk="SSHD"),
    "terrain-mixer-mip": home("texture", (ARCHIVE,), r"lvlr-chunk\(ERES\)", "inflated", chunk="ERES"),
    "terrain-heightfield": home("model", (ARCHIVE,), r"lvlr-chunk\(ERES\)", "inflated", chunk="ERES"),
    "surface-strips": home("model", (ARCHIVE,), r"lvlr-chunk\(SURF\)", "inflated", chunk="SURF"),
    "loose-mesh": home("model", (MESH_FILE,), r"aya-zlib-members\(cmsh\)", "inflated", magic=b"CMSH", whole=True),
    "embedded-mesh": home("model", (ARCHIVE,), r"lvlr-chunk\(MESH/PMSH/PMS2\)", "inflated", chunk="MESH", magic=b"CMSH"),
    "chained-mesh": Home("model", CHAINED, "inflated"),
    "animation": Home("animation", MESH_ENVELOPES, "inflated", chunk="MESH"),
    "chained-animation": Home("animation", CHAINED, "inflated"),
    "voice": home("sound", ("ogg-voice",), "ogg", "stored", magic=b"OggS", whole=True),
    "music": home("sound", ("ogg-music",), "ogg", "stored", magic=b"OggS", whole=True),
    "bank-sample": home("sound", ("xap-sample-bank",), r"xap\(PCXP\)", "stored"),
    "video": home("film", ("bink-video",), "bink", "stored", magic=b"BIK", whole=True),
    "png": home("image", ("manual",), "whole file", "stored", magic=bytes((137, 80, 78, 71, 13, 10, 26, 10)), whole=True),
    "jpeg": home("image", ("manual",), "whole file", "stored", magic=bytes((255, 216, 255)), whole=True),
    "tga": home("image", ("splash-tga",), "whole file", "stored", whole=True),
    "byte-sprite": home("image", ("dial-raw",), "whole file", "stored", whole=True),
    "pe-icon": home("image", ("executable-code",), r"pe-resource\(icon\)", "stored"),
    "pe-bitmap": home("image", ("executable-code",), r"pe-resource\(bitmap\)", "stored"),
}
# The catalogue lists one record for each asset of these forms (records.jsonl), of the type given; every other form is one
# a reader finds that the catalogue does not list.
RECORD_TYPES = {"dds-file": "texture", "descriptor-text": "texture-descriptor", "descriptor-gdie": "texture-descriptor",
                "descriptor-imps": "texture-descriptor", "descriptor-plat": "texture-descriptor", "loose-mesh": "mesh",
                "embedded-mesh": "mesh", "animation": "animation", "voice": "audio", "music": "audio",
                "bank-sample": "audio", "video": "video"}
ITEM_KEYS = ("kind", "form", "name", "status", "used", "usedBy")
# Which detail says a form's reader parsed it, and what it says then.
PARSED_STATUS = {"dds-file": ("ddsStatus", "valid"), "descriptor-text": ("descriptorStatus", "parsed"),
                 "descriptor-gdie": ("descriptorStatus", "parsed"), "descriptor-imps": ("descriptorStatus", "parsed"),
                 "descriptor-plat": ("descriptorStatus", "parsed"), "voice": ("audioStatus", "parsed"),
                 "music": ("audioStatus", "parsed"), "video": ("videoStatus", "parsed")}


DESCRIPTOR_VIAS = frozenset({"gdie", "imps", "plat", "text"})


def _descriptor_vias(form: str) -> tuple[str, ...] | None:
    """Return sorted via tags for 'descriptor-<via>[+<via>...]', else None."""
    if not isinstance(form, str) or not form.startswith("descriptor-"):
        return None
    parts = form[len("descriptor-"):].split("+")
    if not parts or any(p not in DESCRIPTOR_VIAS for p in parts) or parts != sorted(set(parts)):
        return None
    return tuple(parts)


def form_home(form: str) -> Home | None:
    direct = FORM_HOMES.get(form)
    if direct is not None:
        return direct
    vias = _descriptor_vias(form)
    if vias is not None:
        tags = tuple(v.upper() for v in vias)
        return home("texture", (ARCHIVE,), r"lvlr-chunk\((?:" + "|".join(tags) + r")\)", "inflated",
                    chunk=tags, magic=b"DXTX")
    return None


def record_type_for_form(form: str) -> str | None:
    if form in RECORD_TYPES:
        return RECORD_TYPES[form]
    return "texture-descriptor" if _descriptor_vias(form) is not None else None


def parsed_status_for_form(form: str) -> tuple[str, str] | None:
    if form in PARSED_STATUS:
        return PARSED_STATUS[form]
    return ("descriptorStatus", "parsed") if _descriptor_vias(form) is not None else None


def check_metadata_rows(items: list[dict], metadata: list[dict], records: dict[str, dict], report: "Report") -> None:
    """Exactly one asset-metadata row per texture, image, model, animation, sound and film item, and no other; each row
    says what its item says, and what the catalogue's record says where the catalogue lists the asset."""
    by_id = {item["id"]: item for item in items}
    wanted = {name for name, item in by_id.items() if item["kind"] in inv.METADATA_KINDS}
    seen = collections.Counter(asset.get("id") for asset in metadata)
    for name in sorted(wanted - set(seen)):
        report.fail(f"{name}: an asset without an asset-metadata row")
    for name in sorted(set(seen) - wanted, key=str):
        report.fail(f"{name}: an asset-metadata row for no texture, image, model, animation, sound or film item")
    for name, count in sorted(seen.items(), key=lambda pair: str(pair[0])):
        if count > 1:
            report.fail(f"{name}: {count} asset-metadata rows")
    report.count("asset-metadata rows", len(metadata))
    for asset in metadata:
        item = by_id.get(asset.get("id"))
        if item is not None and item["kind"] in inv.METADATA_KINDS and isinstance(asset.get("identity"), dict):
            check_against_item(asset, item, records.get(item["id"]), by_id, report)


def check_against_item(asset: dict, item: dict, record: dict | None, by_id: dict[str, dict], report: "Report") -> None:
    """A row against its items.jsonl row and its catalogue record: what a row claims about itself (its kind, form,
    status, use, identity and where it lies) is what the rest of the run says, so a relabelled row fails here."""
    name, identity, form = asset["id"], asset["identity"], item["form"]
    for key in ITEM_KEYS:
        if asset.get(key) != item.get(key):
            report.fail(f"{name}: its {key} is not its item's")
    for key in ("file", "length", "sha256", "owner"):
        if identity.get(key) != item.get(key):
            report.fail(f"{name}: its identity's {key} is not its item's")
    placed = identity.get("offset") is not None
    if placed and identity["offset"] != item["offset"]:
        report.fail(f"{name}: its identity's offset is not its item's")
    if placed and form in UNPLACED_FORMS:
        report.fail(f"{name}: it places a {form}, which no reader places")
    if not placed and form not in UNPLACED_FORMS:
        report.fail(f"{name}: it leaves a {form} unplaced")
    if item.get("owner") is not None:
        owner = by_id.get(item["owner"])
        if owner is None or owner["file"] != item["file"] or owner["form"] not in ("loose-mesh", "embedded-mesh"):
            report.fail(f"{name}: its owner is not a mesh of the same file")
    wanted_type = record_type_for_form(form)
    if record is None and wanted_type is not None:
        report.fail(f"{name}: a {form} the catalogue does not list")
    elif record is not None and wanted_type is None:
        report.fail(f"{name}: the catalogue lists it, which a {form} is not")
    elif record is not None:
        source = record["source"]
        if record["type"] != wanted_type:
            report.fail(f"{name}: the catalogue lists it as a {record['type']}, not as a {form}")
        for key in ("envelope", "chunkPath", "offset", "length"):
            if identity.get(key) != source.get(key):
                report.fail(f"{name}: its identity's {key} is not its catalogue record's")
        if identity.get("sha256") != record["sha256"] or str(identity.get("file")).casefold() != source["container"].casefold():
            report.fail(f"{name}: its identity's hash or file is not its catalogue record's")


class Unreadable(ValueError):
    """The bytes at a row's coordinates do not hold what its form says."""


NOT_CHECKED = object()  # a field the gate cannot read again here (a DDS alpha without Pillow)


def expect(_details: dict | None = None, **values) -> dict:
    """A full set of metadata fields: the given values, every other field null; and the details the same bytes show
    (a key of a row's details the gate can read from them), which the row's details must equal."""
    return {**dict.fromkeys(inv.METADATA_FIELDS), **values, "_details": _details or {}}


def u32(data: bytes, at: int) -> int:
    return struct.unpack_from("<I", data, at)[0]


# The channels each texture format holds, stated here apart from the inventory's table: DXT1 counts as colour, and
# X8R8G8B8's fourth byte is unused.
FORMAT_CHANNELS = {"A8R8G8B8": 4, "X8R8G8B8": 3, "R5G6B5": 3, "A1R5G5B5": 4, "A4R4G4B4": 4, "DXT1": 3, "DXT2": 4,
                   "DXT3": 4, "DXT4": 4, "DXT5": 4}
DDS_BLOCK_BYTES = {"DXT1": 8, "DXT2": 16, "DXT3": 16, "DXT4": 16, "DXT5": 16}
DDS_TEXEL_BYTES = {"A1R5G5B5": 2, "A8R8G8B8": 4}
DDS_ALPHA_PIXELS = 4 * 1024 * 1024  # tools/dds_census.py leaves a larger top mip's alpha unknown


def dds_chain(dds: bytes) -> tuple[str, int, int, list[tuple[int, int, int, int]]]:
    """A DDS file's stored format, size and mip levels ((width, height, offset, length), largest first), from the
    legacy DDS header and pixel format; the levels must fill the file exactly."""
    if len(dds) < 128 or dds[:4] != b"DDS ":
        raise Unreadable("not a DDS file")
    size, flags, height, width, pitch, depth, count = struct.unpack_from("<7I", dds, 4)
    pf_size, pf_flags, fourcc, bits, *masks = struct.unpack_from("<2I4s5I", dds, 76)
    caps1, caps2 = struct.unpack_from("<2I", dds, 108)
    if size != 124 or pf_size != 32 or not width or not height:
        raise Unreadable("invalid DDS header or zero dimension")
    if flags & 0x1007 != 0x1007 or not caps1 & 0x1000 or caps2 or depth > 1 or flags & 0x800000:
        raise Unreadable("unsupported DDS surface flags or caps")
    if flags & 0x20000:
        if not count:
            raise Unreadable("DDS declares a mip count of zero")
    elif count > 1:
        raise Unreadable("DDS mip count lacks its header flag")
    mip_count = max(1, count) if flags & 0x20000 else 1
    if mip_count > max(width, height).bit_length():
        raise Unreadable("DDS mip count repeats levels below 1x1")
    if width > 16384 or height > 16384 or mip_count > 15:
        raise Unreadable("DDS dimensions or mip count exceed the admitted profile")
    if (mip_count > 1) != bool(caps1 & 0x400000) or (mip_count > 1 and not (caps1 & 0x8)):
        raise Unreadable("DDS mip capability flags disagree with its levels")
    if pf_flags & 0x4:
        layout = fourcc.decode("latin-1")
    elif pf_flags & 0x41 == 0x41 and (bits, *masks) == (16, 0x7C00, 0x3E0, 0x1F, 0x8000):
        layout = "A1R5G5B5"
    elif pf_flags & 0x41 == 0x41 and (bits, *masks) == (32, 0xFF0000, 0xFF00, 0xFF, 0xFF000000):
        layout = "A8R8G8B8"
    else:
        raise Unreadable("a pixel format the inventory does not admit")
    if layout not in DDS_BLOCK_BYTES and layout not in DDS_TEXEL_BYTES:
        raise Unreadable("a pixel format the inventory does not admit")
    levels, at, side_w, side_h = [], 128, width, height
    for _ in range(mip_count):
        if layout in DDS_BLOCK_BYTES:
            length = max(1, (side_w + 3) // 4) * max(1, (side_h + 3) // 4) * DDS_BLOCK_BYTES[layout]
        else:
            length = side_w * side_h * DDS_TEXEL_BYTES[layout]
        levels.append((side_w, side_h, at, length))
        at += length
        if at > len(dds):
            raise Unreadable("the mip levels run past the file")
        side_w, side_h = max(1, side_w // 2), max(1, side_h // 2)
    if at != len(dds):
        raise Unreadable("the mip levels do not fill the file")
    top_bytes = levels[0][3]
    if flags & 0x80000 and pitch != top_bytes:
        raise Unreadable("DDS linear size differs from the top mip length")
    row_bytes = width * (2 if layout == "A1R5G5B5" else 4)
    if flags & 0x8 and (layout in DDS_BLOCK_BYTES or pitch != row_bytes):
        raise Unreadable("DDS row pitch is inconsistent with the admitted tight layout")
    return layout, width, height, levels


def dds_alpha(dds: bytes, layout: str, width: int, height: int):
    """How the top mip uses alpha as Pillow decodes it: none (every texel opaque), binary (only transparent or opaque
    texels) or graded; unknown where tools/dds_census.py does not classify (DXT4, DXT5, or a top mip over its pixel
    budget). DXT2 stores its alpha as DXT3 does and only premultiplies its colour, so it is decoded as DXT3."""
    if layout in ("DXT4", "DXT5") or width * height > DDS_ALPHA_PIXELS:
        return "unknown"
    if Image is None:
        return NOT_CHECKED
    if layout == "DXT2":
        dds = dds[:84] + b"DXT3" + dds[88:]
    try:
        with Image.open(io.BytesIO(dds)) as image:
            image.load()
            if "A" not in image.getbands():
                return "none"
            histogram = image.getchannel("A").histogram()
    except Exception as error:  # Pillow raises many kinds; any of them means the gate could not read it
        raise Unreadable(f"Pillow refused the texture: {type(error).__name__}") from error
    values = {value for value, count in enumerate(histogram) if count}
    return "none" if values == {255} else "binary" if values <= {0, 255} else "graded"


def dds_fields(asset: dict, dds: bytes, report: "Report") -> dict:
    """A DDS file's row: its header's format, size and mip count, each mip's bytes hashed where the header puts them,
    its format's channels and its top mip's alpha. A DDS the gate cannot read is Unreadable, and a row may call it so
    (compare_fields); the row's status never decides whether the gate reads."""
    layout, width, height, levels = dds_chain(dds)
    mips = [{"index": number, "width": side_w, "height": side_h, "length": length,
             "sha256": hashlib.sha256(dds[at:at + length]).hexdigest()}
            for number, (side_w, side_h, at, length) in enumerate(levels)]
    if asset["details"].get("mips") != mips:
        report.fail(f"{asset['id']}: its mip details are not its header's chain")
    return expect(format=layout, width=width, height=height, mipLevels=len(levels),
                  alpha=dds_alpha(dds, layout, width, height), channels=FORMAT_CHANNELS.get(layout))


def texture_record_fields(asset: dict, record: bytes, report: "Report") -> dict:
    """A texture record's row: the PC record's own width, height, frame count and format (at the offsets
    tools/aya_texture_fidelity_census.py states) and each frame's mip count. Its format is the one the record names."""
    layout = texture_layout
    if (len(record) < layout.CTEX_END or record[:4] != b"DXTX" or u32(record, 4) != len(record) - 8
            or record[layout.CTEX_START:layout.CTEX_START + 4] != b"CTEX"
            or u32(record, layout.CTEX_START + 4) != layout.CTEX_BODY_SIZE):
        raise Unreadable("not a PC texture record")
    name_slice = record[layout.CTEX_NAME_OFFSET:layout.CTEX_NAME_OFFSET + layout.CTEX_NAME_LENGTH]
    nul = name_slice.find(b"\0")
    if nul <= 0 or any(not 0x20 <= b < 0x7F for b in name_slice[:nul]):
        raise Unreadable("invalid PC texture name")
    width = struct.unpack_from("<i", record, layout.CTEX_WIDTH_OFFSET)[0]
    height = struct.unpack_from("<h", record, layout.CTEX_HEIGHT_OFFSET)[0]
    frames = u32(record, layout.CTEX_FRAME_COUNT_OFFSET)
    code = struct.unpack_from("<i", record, layout.CTEX_FORMAT_OFFSET)[0]
    if width <= 0 or height <= 0 or width > 16_384 or height > 16_384 or code not in layout.SOURCE_FORMAT_NAMES:
        raise Unreadable("invalid PC texture dimensions or format")
    if not 0 < frames <= 256:
        raise Unreadable("a frame count outside the parser's bound")
    per_frame, at = [], layout.CTEX_END
    for _ in range(frames):
        if record[at:at + 4] != b"TFRM" or at + 12 > len(record):
            raise Unreadable("a frame record is missing")
        tfrm_size = u32(record, at + 4)
        mips = u32(record, at + 8)
        if tfrm_size != 4 or not 0 < mips <= 32 or at + 8 + tfrm_size > len(record):
            raise Unreadable("invalid TFRM record")
        per_frame.append(mips)
        at += 8 + tfrm_size
    if at != len(record):
        raise Unreadable("trailing bytes after TFRM records")
    if asset["details"].get("mipLevelsPerFrame") != per_frame:
        report.fail(f"{asset['id']}: its mips per frame are not its frame records'")
    name = inv.cc.TEX_FORMAT_NAMES[code]
    return expect(format=name, width=width, height=height, mipLevels=per_frame[0] if len(set(per_frame)) == 1 else None,
                  channels=FORMAT_CHANNELS.get(name), frames=frames)


PNG_SIGNATURE = bytes((137, 80, 78, 71, 13, 10, 26, 10))
PNG_SAMPLES = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}  # samples per pixel by colour type (the PNG specification)
PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
MAX_PNG_INFLATED = 256 << 20
_PNG_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
TGA_FOOTER = b"TRUEVISION-XFILE.\0"


def _png_rows(width: int, height: int, bits: int, interlace: int) -> list[tuple[int, int]]:
    if interlace == 0:
        return [(height, (width * bits + 7) // 8)]
    passes = []
    for x0, y0, dx, dy in _PNG_ADAM7:
        w = (width - x0 + dx - 1) // dx if width > x0 else 0
        h = (height - y0 + dy - 1) // dy if height > y0 else 0
        if w and h:
            passes.append((h, (w * bits + 7) // 8))
    return passes


def png_fields(data: bytes) -> dict:
    if data[:8] != PNG_SIGNATURE:
        raise Unreadable("not a PNG")
    at, header, idat, ended, transparency = 8, None, bytearray(), False, False
    while at < len(data) and not ended:
        if at + 12 > len(data):
            raise Unreadable("truncated PNG chunk")
        length, kind = struct.unpack_from(">I4s", data, at)
        end = at + 12 + length
        if end > len(data):
            raise Unreadable("PNG chunk runs past EOF")
        if zlib.crc32(data[at + 4:at + 8 + length]) != struct.unpack_from(">I", data, end - 4)[0]:
            raise Unreadable("PNG chunk checksum mismatch")
        if kind == b"IHDR":
            if header is not None or length != 13:
                raise Unreadable("invalid PNG image header")
            header = struct.unpack_from(">IIBBBBB", data, at + 8)
        elif header is None:
            raise Unreadable("first PNG chunk is not IHDR")
        elif kind == b"IDAT":
            idat += data[at + 8:at + 8 + length]
        elif kind == b"IEND":
            if length != 0:
                raise Unreadable("invalid PNG end chunk")
            ended = True
        elif kind == b"tRNS":
            transparency = True
        at = end
    if header is None or not ended:
        raise Unreadable("PNG has no end chunk")
    width, height, depth, colour, compression, filtering, interlace = header
    if (colour not in PNG_SAMPLES or depth not in PNG_DEPTHS[colour]
            or compression or filtering or interlace > 1 or not width or not height):
        raise Unreadable("unsupported PNG image header")
    bits = depth * PNG_SAMPLES[colour]
    passes = _png_rows(width, height, bits, interlace)
    expected_bytes = sum(rows * (size + 1) for rows, size in passes)
    if expected_bytes > MAX_PNG_INFLATED:
        raise Unreadable("inflated PNG image data has the wrong size")
    inflater = zlib.decompressobj()
    try:
        pixels = inflater.decompress(bytes(idat), expected_bytes + 1)
    except zlib.error as error:
        raise Unreadable("PNG image data does not inflate") from error
    if not inflater.eof or inflater.unconsumed_tail or inflater.unused_data or len(pixels) != expected_bytes:
        raise Unreadable("inflated PNG image data has the wrong size")
    pos = 0
    for rows, size in passes:
        for _ in range(rows):
            if pixels[pos] > 4:
                raise Unreadable("unknown PNG row filter")
            pos += size + 1
    alpha = "present" if colour in (4, 6) or transparency else "none"
    return expect({"bitDepth": depth, "colourType": colour, "interlace": interlace, "transparencyChunk": transparency},
                  format="png", width=width, height=height, alpha=alpha, channels=PNG_SAMPLES[colour])


def tga_fields(data: bytes) -> dict:
    if len(data) < 18 + 26:
        raise Unreadable("shorter than a TGA header and footer")
    (id_length, palette, image_type, _first, _count, _entry, _x, _y, width, height, bits, descriptor) = (
        struct.unpack_from("<BBBHHBHHHHBB", data, 0)
    )
    if data[-18:] != TGA_FOOTER:
        raise Unreadable("no TGA version 2 footer")
    if palette or image_type != 2 or bits not in (16, 24, 32) or not width or not height:
        raise Unreadable("not an uncompressed true-colour TGA image")
    extension, developer = struct.unpack_from("<II", data, len(data) - 26)
    if extension or developer:
        raise Unreadable("TGA extension or developer area present")
    pixels = width * height * bits // 8
    if 18 + id_length + pixels + 26 != len(data):
        raise Unreadable("TGA header size disagrees with the file")
    alpha_bits = descriptor & 0x0F
    return expect({"bitsPerPixel": bits, "alphaBits": alpha_bits, "firstRowAtTop": bool(descriptor & 0x20)},
                  format="tga", width=width, height=height, alpha="present" if alpha_bits else "none",
                  channels=4 if alpha_bits else 3)


JPEG_START = bytes((255, 216, 255))
JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
JPEG_PROCESS_NAMES = {0xC0: "baseline", 0xC1: "extended sequential", 0xC2: "progressive", 0xC3: "lossless"}


def _check_jpeg_dqt(body: bytes) -> None:
    at = 0
    while at < len(body):
        precision, destination = body[at] >> 4, body[at] & 15
        width = precision + 1
        if precision > 1 or destination > 3 or at + 1 + 64 * width > len(body):
            raise Unreadable("malformed JPEG quantization table segment")
        table = body[at + 1:at + 1 + 64 * width]
        if any(int.from_bytes(table[index:index + width], "big") == 0 for index in range(0, len(table), width)):
            raise Unreadable("JPEG quantization table holds a zero element")
        at += 1 + 64 * width


def _check_jpeg_dht(body: bytes) -> None:
    at = 0
    while at < len(body):
        if at + 17 > len(body) or body[at] >> 4 > 1 or body[at] & 15 > 3:
            raise Unreadable("malformed JPEG Huffman table segment")
        counts = body[at + 1:at + 17]
        if sum(counts) > 256 or at + 17 + sum(counts) > len(body):
            raise Unreadable("malformed JPEG Huffman table segment")
        if sum(count << (16 - length) for length, count in enumerate(counts, 1)) >= 1 << 16:
            raise Unreadable("JPEG Huffman table codes overfill their tree")
        at += 17 + sum(counts)


def _check_jpeg_sos(body: bytes, frame_marker: int, identifiers: list[int]) -> None:
    count = body[0] if body else 0
    if not 1 <= count <= 4 or len(body) != 4 + 2 * count:
        raise Unreadable("malformed JPEG scan header")
    selected = [body[1 + 2 * index] for index in range(count)]
    if any(body[2 + 2 * index] >> 4 > 3 or body[2 + 2 * index] & 15 > 3 for index in range(count)):
        raise Unreadable("malformed JPEG scan header")
    if len(set(selected)) != count or not set(selected) <= set(identifiers):
        raise Unreadable("JPEG scan names a component the frame lacks")
    start, end, approximation = body[1 + 2 * count], body[2 + 2 * count], body[3 + 2 * count]
    if end > 63 or start > end or approximation >> 4 > 13 or approximation & 15 > 13:
        raise Unreadable("malformed JPEG scan header")
    if frame_marker in (0xC0, 0xC1) and (start, end, approximation) != (0, 63, 0):
        raise Unreadable("malformed JPEG scan header")


def jpeg_fields(data: bytes) -> dict:
    """Walk the full JPEG segment stream from SOI to EOI and validate frame, table, and scan headers."""
    if len(data) < 3 or data[:3] != JPEG_START:
        raise Unreadable("no JPEG start of image")
    at, frame, scans, ended = 2, None, 0, False
    while at < len(data) and not ended:
        if data[at] != 0xFF:
            raise Unreadable("expected JPEG marker")
        while at < len(data) and data[at] == 0xFF:
            at += 1
        if at >= len(data):
            raise Unreadable("truncated JPEG marker")
        marker = data[at]
        at += 1
        if marker == 0x00:
            raise Unreadable("invalid JPEG marker 0x00")
        if marker == 0xD9:
            ended = True
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if at + 2 > len(data):
            raise Unreadable("truncated JPEG segment length")
        seg_len = struct.unpack_from(">H", data, at)[0]
        if seg_len < 2 or at + seg_len > len(data):
            raise Unreadable("truncated JPEG segment")
        body = data[at + 2:at + seg_len]
        if marker in JPEG_FRAMES:
            if seg_len < 8:
                raise Unreadable("truncated JPEG frame header")
            if frame is not None:
                raise Unreadable("more than one JPEG frame header")
            precision, height, width, components = struct.unpack_from(">BHHB", data, at + 2)
            if not width or not height or not components or seg_len != 8 + 3 * components:
                raise Unreadable("malformed JPEG frame header")
            identifiers = [body[6 + 3 * index] for index in range(components)]
            for index in range(components):
                sampling, table = body[7 + 3 * index], body[8 + 3 * index]
                if not 1 <= sampling >> 4 <= 4 or not 1 <= sampling & 15 <= 4 or table > 3:
                    raise Unreadable("malformed JPEG frame component specification")
            if len(set(identifiers)) != components:
                raise Unreadable("duplicate JPEG frame component identifiers")
            frame = (marker, precision, width, height, components, identifiers)
        elif marker == 0xDB:
            _check_jpeg_dqt(body)
        elif marker == 0xC4:
            _check_jpeg_dht(body)
        elif marker == 0xDD and len(body) != 2:
            raise Unreadable("malformed JPEG restart interval segment")
        elif marker == 0xDA:
            if frame is None:
                raise Unreadable("JPEG scan before frame header")
            _check_jpeg_sos(body, frame[0], frame[5])
        at += seg_len
        if marker == 0xDA:
            scans += 1
            while True:
                ff = data.find(b"\xff", at)
                if ff < 0 or ff + 1 >= len(data):
                    raise Unreadable("JPEG entropy-coded data runs past EOF")
                marker_pos = ff + 1
                while marker_pos < len(data) and data[marker_pos] == 0xFF:
                    marker_pos += 1
                if marker_pos >= len(data):
                    raise Unreadable("JPEG entropy-coded data runs past EOF")
                following = data[marker_pos]
                if (following == 0 and marker_pos == ff + 1) or 0xD0 <= following <= 0xD7:
                    at = marker_pos + 1
                    continue
                at = ff
                break
    if not ended:
        raise Unreadable("no JPEG end of image")
    if frame is None or not scans:
        raise Unreadable("no JPEG frame or scan")
    frame_marker, precision, width, height, components, _identifiers = frame
    return expect({"precision": precision, "process": JPEG_PROCESS_NAMES.get(frame_marker, "other")},
                  format="jpeg", width=width, height=height, alpha="none", channels=components)


def icon_fields(asset: dict, body: bytes) -> dict:
    """An icon resource: proved when it is a BITMAPINFOHEADER of twice the icon's height, then its palette, colour bits
    and mask, exactly; then its size, and alpha present in 32-bit colour or only a mask below it. A bitmap resource
    is never proved, whatever its bytes look like: its type comes from the executable's resource tree (check_resource),
    not from the row."""
    framed = expect({"bitCount": None, "resourceStatus": "framed"})
    if asset["form"] != "pe-icon" or len(body) < 40:
        return framed
    size, width, doubled, planes, bits, compression = struct.unpack_from("<IiiHHI", body, 0)
    used = u32(body, 32)
    if size != 40 or width <= 0 or doubled <= 0 or doubled % 2 or planes != 1 or compression or bits not in (1, 4, 8, 24, 32):
        return framed
    palette = 4 * (used or (1 << bits if bits <= 8 else 0))
    colour = ((width * bits + 31) // 32 * 4) * (doubled // 2)
    mask = ((width + 31) // 32 * 4) * (doubled // 2)
    if size + palette + colour + mask != len(body):
        return framed
    return expect({"bitCount": bits, "resourceStatus": "decoded"}, format="icon bitmap", width=width, height=doubled // 2,
                  alpha="present" if bits == 32 else "mask")


_OGG_REVERSED = bytes(int(f"{value:08b}"[::-1], 2) for value in range(256))
MAX_BINK_FRAMES = 1_000_000
MAX_BINK_TRACKS = 256


def _ogg_crc(data: bytes) -> int:
    reflected = zlib.crc32(data.translate(_OGG_REVERSED), 0xFFFFFFFF) ^ 0xFFFFFFFF
    return int(f"{reflected:032b}"[::-1], 2)


class _VorbisBits:
    def __init__(self, data: bytes, start: int) -> None:
        self.data, self.position, self.limit = data, 8 * start, 8 * len(data)

    def take(self, count: int) -> int:
        end = self.position + count
        if end > self.limit:
            raise Unreadable("Vorbis setup header ends inside a field")
        value = int.from_bytes(self.data[self.position >> 3:(end + 7) >> 3], "little") >> (self.position & 7)
        self.position = end
        return value & ((1 << count) - 1)

    def skip(self, count: int) -> None:
        if self.position + count > self.limit:
            raise Unreadable("Vorbis setup header ends inside a field")
        self.position += count


def _vorbis_ilog(value: int) -> int:
    return value.bit_length() if value > 0 else 0


def _vorbis_lookup1_values(entries: int, dimensions: int) -> int:
    value = int(entries ** (1.0 / dimensions)) if entries else 0
    while value ** dimensions > entries:
        value -= 1
    while (value + 1) ** dimensions <= entries:
        value += 1
    return value


def _check_vorbis_comment(packet: bytes) -> None:
    if packet[:7] != b"\x03vorbis":
        raise Unreadable("second packet is not a Vorbis comment header")
    at = 7
    if at + 4 > len(packet):
        raise Unreadable("truncated Vorbis comment header")
    (vendor_len,) = struct.unpack_from("<I", packet, at)
    at += 4
    if vendor_len > len(packet) - at:
        raise Unreadable("truncated Vorbis comment header")
    strings = [packet[at:at + vendor_len]]
    at += vendor_len
    if at + 4 > len(packet):
        raise Unreadable("truncated Vorbis comment header")
    (comments,) = struct.unpack_from("<I", packet, at)
    at += 4
    for _ in range(comments):
        if at + 4 > len(packet):
            raise Unreadable("truncated Vorbis comment list")
        (size,) = struct.unpack_from("<I", packet, at)
        at += 4
        if size > len(packet) - at:
            raise Unreadable("truncated Vorbis comment list")
        strings.append(packet[at:at + size])
        at += size
    if at + 1 != len(packet) or not (packet[at] & 1):
        raise Unreadable("Vorbis comment header does not end in its framing bit")
    for text in strings:
        try:
            text.decode("utf-8")
        except UnicodeDecodeError:
            raise Unreadable("Vorbis comment header holds non-UTF-8 text") from None


def _check_vorbis_codebook(bits: _VorbisBits) -> tuple[int, int, int]:
    if bits.take(24) != 0x564342:
        raise Unreadable("Vorbis codebook sync pattern missing")
    dimensions, entries = bits.take(16), bits.take(24)
    lengths: collections.Counter[int] = collections.Counter()
    if bits.take(1):
        at, length = 0, bits.take(5) + 1
        while at < entries:
            number = bits.take(_vorbis_ilog(entries - at))
            if length > 32:
                raise Unreadable("Vorbis ordered codebook length passes 32 bits")
            if number > entries - at:
                raise Unreadable("Vorbis ordered codebook lengths overrun its entries")
            lengths[length] += number
            at, length = at + number, length + 1
    else:
        sparse = bits.take(1)
        for _ in range(entries):
            if not sparse or bits.take(1):
                lengths[bits.take(5) + 1] += 1
    used = sum(lengths.values())
    if used == 1 and lengths[1] != 1:
        raise Unreadable("Vorbis codebook with one used entry gives it a codeword longer than one bit")
    if used > 1:
        filled = sum(count << (32 - length) for length, count in lengths.items())
        if filled != 1 << 32:
            raise Unreadable("Vorbis codebook codewords do not fill their prefix tree")
    lookup = bits.take(4)
    if lookup > 2:
        raise Unreadable("Vorbis codebook lookup type is reserved")
    if lookup:
        if not dimensions:
            raise Unreadable("Vorbis codebook lookup has no dimensions")
        bits.skip(64)
        value_bits = bits.take(4) + 1
        bits.take(1)
        bits.skip(value_bits * (_vorbis_lookup1_values(entries, dimensions) if lookup == 1 else entries * dimensions))
    return dimensions, entries, lookup


def _check_vorbis_floor(bits: _VorbisBits, books: list[tuple[int, int, int]]) -> None:
    kind = bits.take(16)
    if kind > 1:
        raise Unreadable("Vorbis floor type is reserved")
    if kind == 0:
        order, rate, bark_map = bits.take(8), bits.take(16), bits.take(16)
        bits.skip(14)
        if not (order and rate and bark_map):
            raise Unreadable("Vorbis floor 0 has a zero order, rate or bark map size")
        for _ in range(bits.take(4) + 1):
            book = bits.take(8)
            if book >= len(books) or not books[book][2]:
                raise Unreadable("Vorbis floor 0 names a codebook without vector lookup")
        return
    partitions = [bits.take(4) for _ in range(bits.take(5))]
    dimensions = []
    for _ in range(max(partitions, default=-1) + 1):
        dimensions.append(bits.take(3) + 1)
        subclasses = bits.take(2)
        if subclasses and bits.take(8) >= len(books):
            raise Unreadable("Vorbis floor 1 names a missing codebook")
        for _ in range(1 << subclasses):
            if bits.take(8) - 1 >= len(books):
                raise Unreadable("Vorbis floor 1 names a missing codebook")
    bits.skip(2)
    range_bits = bits.take(4)
    values = [0]
    for number in partitions:
        values += [bits.take(range_bits) for _ in range(dimensions[number])]
        if len(values) > 64:
            raise Unreadable("Vorbis floor 1 has too many X values")
    if len(set(values)) != len(values):
        raise Unreadable("Vorbis floor 1 repeats an X value")


def _check_vorbis_residue(bits: _VorbisBits, books: list[tuple[int, int, int]]) -> None:
    if bits.take(16) > 2:
        raise Unreadable("Vorbis residue type is reserved")
    begin, end = bits.take(24), bits.take(24)
    bits.skip(24)
    if begin > end:
        raise Unreadable("Vorbis residue range runs backwards")
    classes, classbook = bits.take(6) + 1, bits.take(8)
    if classbook >= len(books) or not books[classbook][0]:
        raise Unreadable("Vorbis residue classbook does not exist or has no dimensions")
    words = 1
    for _ in range(books[classbook][0] if classes > 1 else 1):
        words *= classes
        if words > books[classbook][1]:
            raise Unreadable("Vorbis residue classbook has too few entries")
    cascades = []
    for _ in range(classes):
        low = bits.take(3)
        cascades.append(low | (bits.take(5) << 3 if bits.take(1) else 0))
    for cascade in cascades:
        for stage in range(8):
            if (cascade >> stage) & 1:
                book = bits.take(8)
                if book >= len(books) or not books[book][2]:
                    raise Unreadable("Vorbis residue names a codebook without vector lookup")


def _check_vorbis_mapping(bits: _VorbisBits, channels: int, floors: int, residues: int) -> None:
    if bits.take(16):
        raise Unreadable("Vorbis mapping type is not zero")
    submaps = bits.take(4) + 1 if bits.take(1) else 1
    if bits.take(1):
        width = _vorbis_ilog(channels - 1)
        for _ in range(bits.take(8) + 1):
            magnitude, angle = bits.take(width), bits.take(width)
            if magnitude == angle or magnitude >= channels or angle >= channels:
                raise Unreadable("Vorbis mapping couples invalid channels")
    if bits.take(2):
        raise Unreadable("Vorbis mapping reserved bits are set")
    if submaps > 1 and any(bits.take(4) >= submaps for _ in range(channels)):
        raise Unreadable("Vorbis mapping assigns a channel to an invalid submap")
    for _ in range(submaps):
        bits.skip(8)
        if bits.take(8) >= floors:
            raise Unreadable("Vorbis mapping names a missing floor")
        if bits.take(8) >= residues:
            raise Unreadable("Vorbis mapping names a missing residue")


def _check_vorbis_setup(packet: bytes, channels: int) -> None:
    if packet[:7] != b"\x05vorbis":
        raise Unreadable("third packet is not a Vorbis setup header")
    bits = _VorbisBits(packet, 7)
    books = [_check_vorbis_codebook(bits) for _ in range(bits.take(8) + 1)]
    for _ in range(bits.take(6) + 1):
        if bits.take(16):
            raise Unreadable("Vorbis time domain transform type is not zero")
    floors = bits.take(6) + 1
    for _ in range(floors):
        _check_vorbis_floor(bits, books)
    residues = bits.take(6) + 1
    for _ in range(residues):
        _check_vorbis_residue(bits, books)
    mappings = bits.take(6) + 1
    for _ in range(mappings):
        _check_vorbis_mapping(bits, channels, floors, residues)
    modes = bits.take(6) + 1
    for _ in range(modes):
        bits.skip(1)
        if bits.take(16) or bits.take(16):
            raise Unreadable("Vorbis mode window or transform type is not zero")
        if bits.take(8) >= mappings:
            raise Unreadable("Vorbis mode names a missing mapping")
    if not bits.take(1):
        raise Unreadable("Vorbis setup header lacks its framing bit")
    if (bits.position + 7) >> 3 != len(packet):
        raise Unreadable("Vorbis setup header holds bytes after its framing bit")


def ogg_fields(asset: dict, data: bytes) -> dict:
    """Validate Ogg page framing, CRCs, sequence/flags and all three Vorbis headers, then return audio facts."""
    if data[:4] != b"OggS" or len(data) < 27:
        raise Unreadable("not an Ogg stream")
    at, pages, serial, open_packet = 0, 0, None, False
    expected_sequence, granule, last_flags = 0, None, 0
    headers: list[bytes] = []
    pending = bytearray()
    while at < len(data):
        if data[at:at + 4] != b"OggS" or at + 27 > len(data):
            raise Unreadable("a page does not start where the last one ends")
        if data[at + 4] != 0:
            raise Unreadable("unsupported Ogg stream structure version")
        flags = data[at + 5]
        if flags & ~7:
            raise Unreadable("reserved Ogg page flag set")
        page_granule, page_serial, sequence, stored_crc = struct.unpack_from("<qIII", data, at + 6)
        segments = data[at + 26]
        body = at + 27 + segments
        if body > len(data):
            raise Unreadable("truncated Ogg segment table")
        lacing = data[at + 27:body]
        end = body + sum(lacing)
        if end > len(data):
            raise Unreadable("truncated Ogg page body")
        checked = data[at:at + 22] + b"\0\0\0\0" + data[at + 26:end]
        if _ogg_crc(checked) != stored_crc:
            raise Unreadable("Ogg page checksum mismatch")
        if pages == 0:
            if not (flags & 2):
                raise Unreadable("first Ogg page lacks the beginning-of-stream flag")
            serial = page_serial
        else:
            if last_flags & 4:
                raise Unreadable("end-of-stream flag before the last Ogg page")
            if flags & 2:
                raise Unreadable("beginning-of-stream flag after the first Ogg page")
        if page_serial != serial:
            raise Unreadable("Ogg page belongs to another logical stream")
        if sequence != expected_sequence:
            raise Unreadable("Ogg page sequence is not contiguous")
        if bool(flags & 1) != open_packet:
            raise Unreadable("Ogg continuation flag disagrees with open packet state")
        expected_sequence += 1
        pos = body
        for value in lacing:
            if len(headers) < 3:
                pending += data[pos:pos + value]
            pos += value
            if value < 255:
                open_packet = False
                if len(headers) < 3:
                    headers.append(bytes(pending))
                    pending.clear()
            else:
                open_packet = True
        if page_granule < -1:
            raise Unreadable("negative Ogg granule position")
        if page_granule != -1:
            granule = page_granule
        last_flags = flags
        pages += 1
        at = end
    if open_packet:
        raise Unreadable("Ogg stream ends inside a packet")
    if not (last_flags & 4):
        raise Unreadable("last Ogg page lacks the end-of-stream flag")
    if len(headers) < 3:
        raise Unreadable("fewer than the three Vorbis headers")
    identification, comment, setup = headers
    if identification[:7] != b"\x01vorbis" or len(identification) != 30:
        raise Unreadable("the first packet is not a Vorbis identification header")
    version, channels, rate = struct.unpack_from("<IBI", identification, 7)
    nominal = struct.unpack_from("<i", identification, 20)[0]
    if version != 0 or channels == 0 or rate == 0 or not (identification[29] & 1):
        raise Unreadable("invalid Vorbis identification header")
    small, large = identification[28] & 15, identification[28] >> 4
    if not 6 <= small <= large <= 13:
        raise Unreadable("Vorbis block sizes out of range")
    _check_vorbis_comment(comment)
    _check_vorbis_setup(setup, channels)
    if granule is None:
        raise Unreadable("no Ogg page holds a non-negative granule position")
    return expect({"samples": granule, "nominalBitrate": nominal}, format="vorbis", channels=channels, sampleRate=rate,
                  durationSeconds=round(granule / rate, 3))


def bank_sample_fields(stream: bytes, start: int, length: int) -> dict:
    """A bank sample: the PCM byte size stored just before its ADPCM bytes, which hold a quarter of it rounded up; the
    bank's samples are one-channel 4-bit IMA ADPCM at the loader's fixed rate (tools/xap_bank_walk.py)."""
    if start < 4:
        raise Unreadable("no PCM size before the sample")
    pcm = u32(stream, start - 4)
    if length != (pcm + 3) // 4:
        raise Unreadable("the sample's length is not its PCM size's")
    rate = xap_bank_walk.SAMPLE_RATE
    return expect(format="ima-adpcm-4bit", channels=1, sampleRate=rate, durationSeconds=round(pcm / 2 / rate, 3))


def bink_fields(asset: dict, data: bytes) -> dict:
    """Validate the Bink header, frame index, largest-frame bound, and per-frame audio packet framing."""
    if data[:3] != b"BIK" or len(data) < 44:
        raise Unreadable("not a Bink file")
    size_field, frames, largest, _frames2, width, height, numerator, denominator, _flags, tracks = struct.unpack_from(
        "<10I", data, 4
    )
    if size_field + 8 != len(data):
        raise Unreadable("stored Bink file size disagrees with the file")
    if not 0 < frames <= MAX_BINK_FRAMES or tracks > MAX_BINK_TRACKS:
        raise Unreadable("Bink frame or track count out of bounds")
    if not (width and height and numerator and denominator):
        raise Unreadable("a zero header field")
    index = 44 + 12 * tracks
    table_end = index + 4 * (frames + 1)
    if table_end > len(data):
        raise Unreadable("Bink frame index runs past the file")
    offsets = struct.unpack_from(f"<{frames + 1}I", data, index)
    if offsets[0] & ~1 != table_end:
        raise Unreadable("first Bink frame does not follow the index")
    if offsets[frames] & ~1 != len(data):
        raise Unreadable("Bink frame index does not end at the end of the file")
    biggest = 0
    for number in range(frames):
        start, end = offsets[number] & ~1, offsets[number + 1] & ~1
        if end > len(data):
            raise Unreadable("Bink frame index runs past the file")
        if end <= start:
            raise Unreadable("Bink frame index is not increasing")
        biggest = max(biggest, end - start)
        at = start
        for _track in range(tracks):
            if at + 4 > end:
                raise Unreadable("Bink audio packet size runs past its frame")
            (packet_size,) = struct.unpack_from("<I", data, at)
            at += 4
            if packet_size > end - at:
                raise Unreadable("Bink audio packet runs past its frame")
            at += packet_size
    if biggest != largest:
        raise Unreadable("Bink largest-frame field disagrees with the index")
    return expect({"fps": round(numerator / denominator, 3), "fpsRational": [numerator, denominator],
                   "audioTracks": tracks},
                  format="bink-" + data[:4].decode("latin-1"), width=width, height=height,
                  durationSeconds=round(frames * denominator / numerator, 3), frames=frames)


def animation_fields(start: int, last: int, rate: float | None) -> dict:
    """An animation mode runs through the virtual frames from start to last, either way. Its phase grows by its rate
    once per game tick, 20 ticks a second, a rate up to 0.0001 counting as 1
    (onslaught-preservation/formats/cmsh-animation-keys.md); a rate that is not a finite number gives no duration."""
    seconds = None if rate is None else round(1 / (20 * (rate if rate > 0.0001 else 1.0)), 3)
    return expect(format="camd", frames=abs(last - start) + 1, durationSeconds=seconds)


def camd_fields(asset: dict, record: bytes, report: "Report") -> dict:
    """A 36-byte animation record: a 16-byte name, then the mode, start, last frame and frame scaler, then the rate."""
    if len(record) != 36:
        raise Unreadable("not a 36-byte animation record")
    mode, start, last, scaler = struct.unpack_from("<4i", record, 16)
    rate = struct.unpack_from("<f", record, 32)[0]
    rate = rate if math.isfinite(rate) else None
    details = asset["details"]
    if (details.get("startFrame"), details.get("lastFrame"), details.get("frameScaler"), details.get("rate")) != \
            (start, last, scaler, rate):
        report.fail(f"{asset['id']}: its frame range, scaler or rate details are not its record's")
    return {**animation_fields(start, last, rate), "_details": {"mode": mode}}


def damage_fields(payload: bytes) -> dict:
    """A damage texture: its level count, then each level n, a square of side 2**n at one byte per texel, smallest
    first, filling the payload exactly."""
    if len(payload) < 4:
        raise Unreadable("truncated damage texture header")
    (levels,) = struct.unpack_from("<i", payload, 0)
    if not -1 <= levels < 16 or 4 + sum(4 ** n for n in range(levels + 1)) != len(payload):
        raise Unreadable("the levels do not fill the payload")
    if levels < 0:
        return expect({"levels": levels}, mipLevels=0)
    return expect({"levels": levels}, format="one byte per texel", width=1 << levels, height=1 << levels,
                  mipLevels=levels + 1, channels=1)


def placed_fields(asset: dict, stream: bytes, start: int, length: int, report: "Report") -> dict | None:
    """The fields the gate reads itself from a placed row's bytes; None for a form it has no reader for."""
    form, body = asset["form"], stream[start:start + length]
    if form == "dds-file":
        return dds_fields(asset, body, report)
    if form.startswith("descriptor-"):
        return texture_record_fields(asset, body, report)
    readers = {"png": png_fields, "tga": tga_fields, "jpeg": jpeg_fields, "damage-texture": damage_fields}
    if form in readers:
        return readers[form](body)
    if form in ("pe-icon", "pe-bitmap"):
        return icon_fields(asset, body)
    if form in ("voice", "music"):
        return ogg_fields(asset, body)
    if form == "bank-sample":
        return bank_sample_fields(stream, start, length)
    if form == "video":
        return bink_fields(asset, body)
    if form == "animation":
        return camd_fields(asset, body, report)
    if form in ("loose-mesh", "embedded-mesh"):
        if body[:4] != b"CMSH":
            raise Unreadable("not a CMSH stream")
        return expect(format="cmsh")
    if form == "byte-sprite":
        whole = length // 256
        loaded = 0
        stop = None
        for fi in range(min(20, whole)):
            if any(b < 4 for b in body[fi * 256:(fi + 1) * 256]):
                loaded += 1
            else:
                stop = fi
                break
        has_frame = whole > 0
        return expect({"frameBytes": 256, "framesLoaded": loaded, "stoppingFrame": stop,
                       "maxFrames": 20, "transparencyKey": 4, "wholeFramesByLength": whole},
                      format="one-byte indices" if has_frame else None,
                      width=16 if has_frame else None, height=16 if has_frame else None,
                      channels=1 if has_frame else None, frames=loaded if has_frame else None)
    constants = {"terrain-heightfield": expect(format="heightfield"), "surface-strips": expect(format="surface strips"),
                 "static-shadow-maps": expect()}
    return constants.get(form)


def unplaced_fields(asset: dict) -> dict | None:
    """What an unplaced row's details give: a chained link is a mesh, its animation follows its record's frame range and
    rate, and nothing establishes a mixer mip's fields."""
    details = asset["details"]
    if asset["form"] == "chained-mesh":
        return expect(format="cmsh")
    if asset["form"] == "chained-animation":
        return animation_fields(details.get("startFrame"), details.get("lastFrame"), details.get("rate"))
    if asset["form"] == "terrain-mixer-mip":
        return expect()
    return None


def same(value, wanted) -> bool:
    if isinstance(value, float) or isinstance(wanted, float):
        return value is not None and wanted is not None and math.isclose(value, wanted, rel_tol=0, abs_tol=1e-9)
    return type(value) is type(wanted) and value == wanted


FIELD_READ_ERRORS = (Unreadable, struct.error, TypeError, KeyError, IndexError)


def compare_fields(asset: dict, read, report: "Report", counted: str) -> None:
    """Every metadata field and every detail the bytes show against the gate's own reading (read() returns it, or None for
    a form the gate has no reader for). Whether the bytes can be read is the gate's call: a row that calls readable
    bytes unparsed fails, and so does one that calls unreadable bytes parsed or claims fields for them. A failure names
    the field, never its value."""
    name, form = asset["id"], asset["form"]
    status = parsed_status_for_form(form)
    try:
        wanted, unreadable = read(), None
    except FIELD_READ_ERRORS as error:
        wanted, unreadable = None, error
    if unreadable is not None and status is not None and asset["details"].get(status[0]) != status[1] \
            and all(asset[field] is None for field in inv.METADATA_FIELDS):
        if form in ("voice", "music", "video") and asset.get("upscale") is not None:
            report.fail(f"{name}: its upscale notes claim values for bytes the gate reads unparsed")
            return
        report.count("rows neither the gate nor the row can read")  # the row says so and claims nothing
        return
    if unreadable is not None:
        report.fail(f"{name}: the gate cannot read its fields: {unreadable}")
        return
    if wanted is None:
        report.fail(f"{name}: a {form} row, which the gate has no reader for")
        return
    agrees = True
    if status is not None and asset["details"].get(status[0]) != status[1]:
        report.fail(f"{name}: its {status[0]} calls bytes the gate reads unparsed")
        agrees = False
    for field in inv.METADATA_FIELDS:
        if wanted[field] is NOT_CHECKED:
            report.count(f"{form} {field} not read again: Pillow is not installed")
        elif not same(asset[field], wanted[field]):
            report.fail(f"{name}: its {field} is not what the gate reads")
            agrees = False
    for key, value in wanted["_details"].items():
        if not same(asset["details"].get(key), value):
            report.fail(f"{name}: its {key} detail is not what the gate reads")
            agrees = False
    if agrees:
        report.count(counted)


class FileView:
    """One file as the gate holds it: its row, its stored bytes, the stream it inflated (for an AYA envelope), and what is
    walked from them on demand: an archive's top-level chunks and an executable's resource tree."""

    def __init__(self, row: dict, data: bytes, raw: bytes | None):
        self.row, self.data, self.raw = row, data, raw
        self.stream = raw if row["stream"] == "inflated" else data
        self._chunks: list | None | bool = False
        self._resources: list | None | bool = False
        self._starts: list[int] = []

    def chunks(self) -> list | None:
        if self._chunks is False:
            try:
                self._chunks = walk_chunks(self.stream) if self.stream is not None and self.row["family"] == ARCHIVE else None
            except ValueError:
                self._chunks = None  # run() names a stream whose chunks do not close
            self._starts = [position for _tag, position, _size in self._chunks or []]
        return self._chunks

    def chunk_tag(self, start: int, end: int) -> bytes | None:
        """The top-level chunk whose payload holds [start, end), or None."""
        chunks = self.chunks()
        index = bisect.bisect_right(self._starts, start) - 1
        if not chunks or index < 0:
            return None
        tag, position, size = chunks[index]
        return tag if position + 8 <= start and end <= position + 8 + size else None

    def resources(self) -> list | None:
        if self._resources is False:
            try:
                self._resources = inv.media.walk_pe(self.data).facts["resources"]
            except (inv.media.FormatError, struct.error):
                self._resources = None
        return self._resources


def check_metadata(view: FileView, metadata: list[dict], report: "Report", items: dict[str, dict]) -> None:
    """A file's asset-metadata rows: each names the file's hash, is a form the file can hold and lies where that form
    lies, and each placed row's bytes, cut at its coordinates from the stored file or from the stream inflated here, hash
    to its SHA-256 and give the fields and details the row carries. Only a mesh chain's links, their animations and a
    mixer mip may be unplaced; their fields follow their details. A row too malformed to check fails (the schema check
    names what it lacks)."""
    for asset in metadata:
        try:
            check_metadata_row(view, asset, report, items)
        except (KeyError, TypeError, AttributeError) as error:
            report.fail(f"{asset.get('id')}: an asset-metadata row the gate cannot check ({type(error).__name__})")


def check_home(view: FileView, asset: dict, report: "Report") -> Home | None:
    """The form's home against the file: its kind, the file's family, the envelope and the stream. None, with the
    failures reported, when the file cannot hold the form."""
    name, form, row = asset["id"], asset["form"], view.row
    home_of = form_home(form)
    if home_of is None:
        report.fail(f"{name}: a {form} row, whose place in a file the gate does not know")
        return None
    pattern = home_of.envelopes.get(row["family"])
    problems = []
    if asset["kind"] != home_of.kind:
        problems.append(f"a {form} is a {home_of.kind}, not a {asset['kind']}")
    if pattern is None:
        problems.append(f"a {form} is not held by a {row['family']} file")
    elif not re.fullmatch(pattern, asset["identity"]["envelope"] or ""):
        problems.append(f"its envelope is not a {form}'s in a {row['family']} file")
    if row["stream"] != home_of.stream:
        problems.append(f"a {form} lies in a {home_of.stream} stream, which this file's is not")
    for problem in problems:
        report.fail(f"{name}: {problem}")
    return None if problems else home_of


def check_resource(view: FileView, asset: dict, start: int, length: int, report: "Report") -> bool:
    """An executable's resource is an icon or a bitmap as its resource tree says, read here from the file."""
    resources = view.resources()
    found = next((r for r in resources or [] if (r["offset"], r["length"]) == (start, length)), None)
    if found is None:
        report.fail(f"{asset['id']}: the executable's resource tree lists no resource there")
        return False
    if "pe-" + found["type"] != asset["form"]:
        report.fail(f"{asset['id']}: the executable's resource tree makes it a {found['type']}, not what its form says")
        return False
    return True


def check_metadata_row(view: FileView, asset: dict, report: "Report", items: dict[str, dict]) -> None:
    row, identity, name, form = view.row, asset["identity"], asset["id"], asset["form"]
    if identity["fileSha256"] != row["sha256"]:
        report.fail(f"{name}: its file hash is not its file's")
        return
    home_of = check_home(view, asset, report)
    if home_of is None:
        return
    start, length = identity["offset"], identity["length"]
    if form in UNPLACED_FORMS:
        if start is not None:  # check_against_item has failed it
            return
        if form == "terrain-mixer-mip":
            at = items[name]["offset"]  # the mixer mips' item offset is their ERES chunk's payload
            if view.chunk_tag(at, at + 1) != b"ERES":
                report.fail(f"{name}: its item does not lie in an ERES chunk of the archive")
                return
        compare_fields(asset, lambda: unplaced_fields(asset), report,
                       "unplaced metadata rows whose fields follow their details")
        return
    if start is None or start < 0 or not length or length < 0:
        report.fail(f"{name}: a {form} row without coordinates")
        return
    stream = view.stream
    if stream is None or start + length > len(stream) \
            or hashlib.sha256(stream[start:start + length]).hexdigest() != identity["sha256"]:
        report.fail(f"{name}: the bytes at its coordinates do not hash to its SHA-256")
        return
    report.count("metadata rows whose coordinates hash to their SHA-256")
    if home_of.whole and (start, length) != (0, len(stream)):
        report.fail(f"{name}: a {form} covers its whole stream, which its coordinates do not")
        return
    if home_of.magic is not None and not stream.startswith(home_of.magic, start):
        report.fail(f"{name}: its bytes do not open as a {form}'s do")
        return
    if home_of.chunk is not None and row["family"] == ARCHIVE:
        allowed_chunks = (
            tuple(tag.encode("ascii") for tag in home_of.chunk)
            if isinstance(home_of.chunk, tuple)
            else (home_of.chunk.encode("ascii"),)
        )
        if view.chunk_tag(start, start + length) not in allowed_chunks:
            report.fail(f"{name}: its bytes do not lie in a {home_of.chunk} chunk of the archive")
            return
    if form in ("pe-icon", "pe-bitmap") and not check_resource(view, asset, start, length, report):
        return
    report.count("metadata rows whose form, envelope and place the gate re-derived from the file")
    compare_fields(asset, lambda: placed_fields(asset, stream, start, length, report), report,
                   "metadata rows whose every field equals the gate's reading")


def check_schema(rows: list[dict], items: list[dict], metadata: list[dict] | None, coverage: dict,
                 report: "Report") -> None:
    """Every row the run wrote meets its definition in tools/content_inventory.schema.json. A failure names the row
    and the field, never its value."""
    try:
        import jsonschema
    except ImportError:
        report.count("schema checks skipped: jsonschema is not installed")
        return
    schema = json.loads((TOOLS / "content_inventory.schema.json").read_text(encoding="utf-8"))
    for definition, name, batch in (("file", "files.jsonl", rows), ("item", "items.jsonl", items),
                                    ("assetMetadata", "asset-metadata.jsonl", metadata or []),
                                    ("coverage", "coverage.json", [coverage])):
        validator = jsonschema.Draft202012Validator({"$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"})
        for row in batch:
            errors = sorted(validator.iter_errors(row), key=lambda error: [str(step) for step in error.absolute_path])
            if errors:
                where = "/".join(str(step) for step in errors[0].absolute_path) or "the row"
                report.fail(f"{name}: {row.get('id') or row.get('path') or 'coverage'}: {where} fails the schema's "
                            f"{errors[0].validator} rule")
        report.count(f"{name} rows checked against the schema", len(batch))


def check_image(row: dict, data: bytes, report: "Report") -> None:
    if Image is None:
        return
    import io
    try:
        with Image.open(io.BytesIO(data)) as image:
            size = image.size
            image.load()
    except Exception as error:  # Pillow raises many kinds; any of them is this file's failure
        report.fail(f"{row['path']}: Pillow refused it: {type(error).__name__}")
        return
    if size != (row["facts"].get("width"), row["facts"].get("height")):
        report.fail(f"{row['path']}: Pillow's size differs from the walker's")
    report.count("images Pillow read at the walker's size")


def check_compose(data: bytes, totals: collections.Counter, worst: list[float], report: "Report", path: str) -> None:
    try:
        meshes = grammar.walk_stream(data, collections.defaultdict(collections.Counter))
    except (grammar.GrammarError, struct.error) as error:
        report.fail(f"{path}: the grammar walk refused it: {error}")
        return
    grammar.check_caches(meshes, totals, worst)


class Report:
    def __init__(self):
        self.counts: collections.Counter = collections.Counter()
        self.failures: list[str] = []

    def count(self, what: str, by: int = 1) -> None:
        self.counts[what] += by

    def fail(self, line: str) -> None:
        self.failures.append(line)


MAX_INVENTORY_TEXT_BYTES = 256 * 1024 * 1024


def _read_inventory_text(path: Path, max_bytes: int = MAX_INVENTORY_TEXT_BYTES) -> str:
    fd = _open_regular_nofollow(path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        if info.st_size > max_bytes:
            raise OSError(errno.EFBIG, f"file exceeds {max_bytes}-byte limit", os.fspath(path))
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise OSError(errno.EFBIG, f"file exceeds {max_bytes}-byte limit", os.fspath(path))
    return data.decode("utf-8")


def run(game: Path, inventory: Path, *, compose: bool = True) -> Report:
    report = Report()
    if _has_traversal_or_reparse(inventory) or not inventory.is_dir():
        report.fail("the selected inventory folder is a link or is not a directory")
        return report
    inventory = Path(os.path.abspath(inventory))
    try:
        coverage = json.loads(_read_inventory_text(inventory / "coverage.json"))
        rows = [json.loads(line) for line in _read_inventory_text(inventory / "files.jsonl").splitlines()]
        items = [json.loads(line) for line in _read_inventory_text(inventory / "items.jsonl").splitlines()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        report.fail(f"inventory artifact is a link, non-regular, or unreadable ({error})")
        return report
    if sum(row["storedBytes"] for row in rows) != coverage["installBytes"] or len(rows) != coverage["installFiles"]:
        report.fail("the run's files do not sum to its install")
    unread = coverage["proofs"].get(inv.MSL_UNREAD)
    if unread != 0:
        report.fail(f"the mission-script judge could not read {unread} level archives' worlds" if unread else
                    "the run does not say whether the mission-script judge read every level archive's worlds")
    try:
        walked = walk_folder(game)
    except WalkError as error:
        report.fail(str(error))
        return report
    if Image is None:
        report.count("image checks skipped: Pillow is not installed")
    try:
        record_rows = [json.loads(line) for line in _read_inventory_text(inventory / "records.jsonl").splitlines()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        report.fail(f"records.jsonl: inventory artifact is a link, non-regular, or unreadable ({error})")
        return report
    placed = stream_records(record_rows)
    records = {record["id"]: record for record in record_rows}
    items_by_id = {item["id"]: item for item in items}
    metadata_path = inventory / "asset-metadata.jsonl"
    metadata: list[dict] | None = None
    if os.path.lexists(metadata_path):
        try:
            metadata = [json.loads(line) for line in _read_inventory_text(metadata_path).splitlines()]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            report.fail(f"asset-metadata.jsonl: inventory artifact is a link, non-regular, or unreadable ({error})")
            return report
    by_file: dict[str, list[dict]] = collections.defaultdict(list)
    check_schema(rows, items, metadata, coverage, report)
    if metadata is None:
        report.fail("the run wrote no asset-metadata.jsonl")
    else:
        check_metadata_rows(items, metadata, records, report)
        for asset in metadata:
            identity = asset.get("identity")
            by_file[identity.get("file") if isinstance(identity, dict) else None].append(asset)
    totals: collections.Counter = collections.Counter()
    worst = [0.0, 0.0]
    for row, data in check_files(game, rows, walked, report):
        check_account(row, report)
        if not inv.sniff_agrees(row["family"], inv.sniff(data)):
            report.fail(f"{row['path']}: its magic disagrees with its family {row['family']}")
        if row["problems"]:
            report.fail(f"{row['path']}: {len(row['problems'])} reader problems")
        if row["stream"] != "inflated":
            check_metadata(FileView(row, data, None), by_file.pop(row["path"], []), report, items_by_id)
        if row["stream"] == "inflated":
            try:
                raw = inflate_members(data)
            except (ValueError, zlib.error) as error:
                report.fail(f"{row['path']}: the envelope does not inflate: {error}")
                continue
            if len(raw) != row["logicalBytes"]:
                report.fail(f"{row['path']}: inflated size differs from the run's")
            report.count("envelopes inflated independently")
            view = FileView(row, data, raw)
            check_records(row, raw, placed.pop(row["path"].casefold(), []), report)
            check_metadata(view, by_file.pop(row["path"], []), report, items_by_id)
            if row["family"] == "lvlr-resource-archive":
                try:
                    chunks = walk_chunks(raw)
                    report.count("archive chunks walked", len(chunks))
                except ValueError as error:
                    report.fail(f"{row['path']}: {error}")
                    chunks = []
                if compose:
                    for chunk_tag, at, size in chunks:
                        if chunk_tag == b"MESH":
                            payload = raw[at + 8:at + 8 + size]
                            if len(payload) < 8 or payload[:4] != b"PMSH" or u32(payload, 4) != len(payload) - 8:
                                continue
                            body_at = 8
                            if (body_at + 8 <= len(payload) and payload[body_at:body_at + 4] == b"PMS2"
                                    and body_at + 8 + u32(payload, body_at + 4) == len(payload)):
                                body_at += 8
                            rest_at = body_at + 309
                            if rest_at >= len(payload):
                                continue
                            if payload[rest_at:rest_at + 4] == b"CMSH":
                                check_compose(payload[rest_at:], totals, worst, report, row["path"])
                            elif payload[body_at] == 0 and payload[rest_at:rest_at + 4] != b"PMSH":
                                report.fail(f"{row['path']}: embedded MESH at {at} could not be unpacked: missing CMSH after 309-byte reference")
            elif row["family"] == "cmsh-mesh" and compose:
                check_compose(raw, totals, worst, report, row["path"])
        if row["family"] in inv.MEDIA_FAMILIES:
            if row["facts"].get("decoder") != "agrees":
                report.fail(f"{row['path']}: the independent decoder did not agree ({row['facts'].get('decoder')})")
            else:
                report.count("media files the independent decoder agreed with")
        if row["path"].casefold().endswith(IMAGE_SUFFIXES):
            check_image(row, data, report)
    for container, left in sorted(placed.items()):
        report.fail(f"{container}: {len(left)} records placed in a stream the gate did not inflate")
    for container, left in sorted(by_file.items(), key=lambda pair: str(pair[0])):
        report.fail(f"{container}: {len(left)} asset-metadata rows for a file the gate did not check")
    if compose:
        report.count("cached positions equal to composed keys", totals["position frames"])
        report.count("cached orientations equal to composed keys", totals["orientation frames"])
        for kind in ("position mismatches", "orientation mismatches"):
            if totals[kind]:
                report.fail(f"{totals[kind]} {kind}: a cached frame is not its composed keys")
    ids = collections.Counter(item["id"] for item in items)
    for name, count in ids.items():
        if count > 1:
            report.fail(f"item id {name} is used {count} times")
    paths = {row["path"] for row in rows}
    for item in items:
        if item["file"] not in paths:
            report.fail(f"{item['id']}: its file is not one of the run's")
    report.count("items checked", len(items))
    return report


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--game", required=True, type=_nonempty_path, help="the installed game folder the run read")
    parser.add_argument("--inventory", type=_nonempty_path, default=ROOT / "local-data" / "content-inventory")
    parser.add_argument("--no-compose", action="store_true", help="skip the animation composition check")
    args = parser.parse_args(argv)
    report = run(args.game, args.inventory, compose=not args.no_compose)
    for key in sorted(report.counts):
        print(f"{key}: {report.counts[key]}")
    for line in report.failures[:60]:
        print("FAIL", line)
    if len(report.failures) > 60:
        print(f"... and {len(report.failures) - 60} more")
    print("content inventory gate: " + ("failed" if report.failures else "passed") + f" ({len(report.failures)} failures)")
    return 1 if report.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
