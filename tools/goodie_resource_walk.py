#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Walk every Goodie resource (data/resources/goodie_N_res_PC.aya) with the layout in
onslaught-preservation/formats/goodie-resources.md and resolve what each Goodie shows.

Each archive must be the LVLR prefix and one GDIE chunk that ends exactly at the end of the stream. Its GDAT record
must carry the archive's own number and the type the game's number rule gives. An image Goodie names one texture,
and a model Goodie names its textures and its mesh. Every name must resolve to exactly one installed file by the
game's own path rule. Video and level Goodies carry no content; the report lists the file or level the game picks for
each from its number. GOODIE_CONTENT is a SHA-256 over one "number type item | item" line per archive. The install is
only read.

Run:  python ./tools/goodie_resource_walk.py --game GAME_FOLDER    (or set BEA_GAME to the game folder)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import struct
import sys
import zlib
from pathlib import Path

IMAGE, MODEL, VIDEO, LEVEL = 0, 1, 2, 3
TYPE_NAMES = {IMAGE: "image", MODEL: "model", VIDEO: "video", LEVEL: "level"}
TEXTURE_RECORD = 344
FORMATS = ("UNKNOWN", "A1R5G5B5", "A4R4G4B4", "X8R8G8B8", "A8R8G8B8", "R5G6B5", "DXT1", "DXT2", "DXT4", "V8U8", "Q8W8V8U8")
MESH_REFERENCE = 309
MAX_GOODIE_ARCHIVE_BYTES = 64 * 1024 * 1024


class GoodieError(ValueError):
    pass


def goodie_type(number: int) -> int:
    """The type the PC resource writer gives a Goodie number (pinned by every installed archive)."""
    if number <= 7 or number in (12, 13, 24, 33, 34, 35):
        return IMAGE
    if number <= 57:
        return MODEL
    if number <= 65:
        return IMAGE
    if number <= 70:
        return LEVEL
    if number <= 74:
        return IMAGE
    if number in (75, 77) or number > 200:
        return VIDEO
    if number == 76:
        return MODEL
    return IMAGE


def video_file(number: int) -> str | None:
    """The video a video Goodie plays, as a path under data/video without the .vid extension."""
    if 201 <= number <= 231:
        return f"cutscenes/{number - 200:02d}"
    if number == 232:
        return "cutscenes/33"
    return {75: "GILL_M_on_a_fork", 77: "UsTheMovie"}.get(number)


def level_number(number: int) -> int | None:
    return {66: 901, 67: 902, 68: 903, 69: 904, 70: 905}.get(number)


MAX_INFLATED_BYTES = 64 << 20


def inflate_aya(data: bytes) -> bytes:
    out, position = bytearray(), 0
    while position < len(data):
        if position + 4 > len(data):
            raise GoodieError("truncated AYA member length")
        (length,) = struct.unpack_from("<I", data, position)
        member = data[position + 4:position + 4 + length]
        if length == 0 or len(member) != length:
            raise GoodieError("bad AYA member length")
        remaining = MAX_INFLATED_BYTES - len(out)
        decoder = zlib.decompressobj()
        chunk = decoder.decompress(member, remaining + 1)
        if len(chunk) > remaining or decoder.unconsumed_tail:
            raise GoodieError("AYA inflated size exceeds limit")
        if not decoder.eof or decoder.unused_data:
            raise GoodieError("truncated or trailing bytes in AYA member")
        out += chunk
        position += 4 + length
    return bytes(out)


class Chunks:
    """Reads nested chunks (four-character tag, u32 size, payload) and checks that each closes exactly."""

    def __init__(self, data: bytes, start: int = 0, end: int | None = None):
        self.data, self.position, self.end = data, start, len(data) if end is None else end

    def take(self, tag: bytes) -> "Chunks":
        if self.position + 8 > self.end:
            raise GoodieError(f"expected {tag.decode()} at {self.position}, found the end")
        found = self.data[self.position:self.position + 4]
        (size,) = struct.unpack_from("<I", self.data, self.position + 4)
        if found != tag:
            raise GoodieError(f"expected {tag.decode()} at {self.position}, found {found!r}")
        start = self.position + 8
        if start + size > self.end:
            raise GoodieError(f"{tag.decode()} at {self.position} runs past its parent")
        self.position = start + size
        return Chunks(self.data, start, start + size)

    def read(self, count: int) -> bytes:
        if count < 0 or self.position + count > self.end:
            raise GoodieError(f"a field at {self.position} runs past its chunk")
        value = self.data[self.position:self.position + count]
        self.position += count
        return value

    def closed(self, what: str) -> None:
        if self.position != self.end:
            raise GoodieError(f"{what} has {self.end - self.position} unread bytes")


def texture_reference(chunks: Chunks) -> dict:
    """A DXTX chunk: the texture record, then one TFRM (mip level count) per frame."""
    dxtx = chunks.take(b"DXTX")
    record = dxtx.take(b"CTEX")
    raw = record.read(TEXTURE_RECORD)
    record.closed("CTEX")
    name = raw[8:136].split(b"\0", 1)[0].decode("latin-1")
    (width,) = struct.unpack_from("<i", raw, 172)
    (height,) = struct.unpack_from("<h", raw, 176)
    (frames,) = struct.unpack_from("<i", raw, 312)
    (texture_format,) = struct.unpack_from("<i", raw, 324)
    compressible = raw[340] != 0
    if not 1 <= frames <= 16:
        raise GoodieError(f"texture {name!r} has {frames} frames")
    levels = []
    for _ in range(frames):
        frame = dxtx.take(b"TFRM")
        levels.append(struct.unpack("<i", frame.read(4))[0])
        frame.closed("TFRM")
    dxtx.closed("DXTX")
    if not 0 <= texture_format < len(FORMATS):
        raise GoodieError(f"texture {name!r} has format {texture_format}")
    return {"name": name, "width": width, "height": height, "frames": frames, "format": FORMATS[texture_format],
            "compressible": compressible, "levels": levels, "terminated": b"\0" in raw[8:136]}


def texture_candidates(texture: dict, frame: int = 0) -> list[str]:
    """The game's file names for one frame, in the order it tries them with DXTn textures enabled."""
    name = texture["name"].replace("\\", "%")

    def cut(prefix: str, body: str) -> str:
        # The whole path may be at most the prefix plus 65 characters; a longer one keeps 61 and gets ".aya".
        path = body + ".aya"
        return prefix + (body[:61] + ".aya" if len(path) > 65 else path)

    stem = f"{name}({frame}){texture['format']}"
    dxtn = cut("dxtntextures/", stem)
    plain = cut("textures/", stem if texture["compressible"] else "mustbe_" + stem)
    return [dxtn] if texture["compressible"] else [plain]


def read_goodie(data: bytes) -> dict:
    stream = Chunks(data)
    for tag in (b"LVLR", b"TARG", b"AYAD"):
        stream.take(tag)
    gdie = stream.take(b"GDIE")
    stream.closed("the stream after GDIE")
    gdat = gdie.take(b"GDAT")
    gdie.closed("GDIE")
    number, kind = struct.unpack("<2i", gdat.read(8))
    goodie = {"number": number, "type": kind, "textures": [], "mesh": None}
    if kind == IMAGE:
        goodie["textures"].append(texture_reference(gdat))
    elif kind == MODEL:
        mdat = gdat.take(b"MDAT")
        (count,) = struct.unpack("<i", mdat.read(4))
        mdat.closed("MDAT")
        if count < 0:
            raise GoodieError(f"negative Goodie texture count {count}")
        for _ in range(count):
            txtr = gdat.take(b"TXTR")
            goodie["textures"].append(texture_reference(txtr))
            txtr.closed("TXTR")
        mesh = gdat.take(b"MESH")
        pmsh = mesh.take(b"PMSH")
        mesh.closed("MESH")
        pms2 = pmsh.take(b"PMS2")
        pmsh.closed("PMSH")
        raw = pms2.read(MESH_REFERENCE)
        pms2.closed("PMS2")
        name = raw[:300].split(b"\0", 1)[0].decode("latin-1")
        runtime_id, optional = struct.unpack_from("<2i", raw, 300)
        goodie["mesh"] = {"name": name, "runtime_id": runtime_id, "optional": optional, "keep_buckets": raw[308],
                          "terminated": b"\0" in raw[:300]}
    elif kind not in (VIDEO, LEVEL):
        raise GoodieError(f"unknown Goodie type {kind}")
    gdat.closed("GDAT")
    return goodie


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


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


def _read_regular_bounded(path: Path, max_bytes: int = MAX_GOODIE_ARCHIVE_BYTES) -> bytes:
    raw = Path(path)
    if ".." in raw.parts:
        raise GoodieError(f"{path}: parent directory traversal is not allowed")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise GoodieError(f"{path}: not a regular file")
    if hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
        current_fd: int | None = None
        try:
            current_fd = os.open(parts[0], dir_flags)
            for index, component in enumerate(parts[1:]):
                is_last = index == len(parts) - 2
                child_fd = os.open(component, file_flags if is_last else dir_flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = child_fd
            fd = current_fd
            current_fd = None
        except OSError as error:
            if current_fd is not None:
                os.close(current_fd)
            raise GoodieError(f"{path}: cannot open ({error.strerror or error})") from None
    else:
        if _has_traversal_or_reparse(abs_path):
            raise GoodieError(f"{path}: symlink or reparse component is not allowed")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(abs_path, flags)
        except OSError as error:
            raise GoodieError(f"{path}: cannot open ({error.strerror or error})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GoodieError(f"{path}: not a regular file")
        if info.st_size > max_bytes:
            raise GoodieError(f"{path}: exceeds {max_bytes}-byte limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    except OSError as error:
        raise GoodieError(f"{path}: cannot read ({error.strerror or error})") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise GoodieError(f"{path}: exceeds {max_bytes}-byte limit")
    return data


def _resolve_subdir_ci(root: Path, *components: str) -> Path | None:
    current = root
    for part in components:
        wanted = part.lower()
        try:
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.lower() == wanted]
        except OSError as error:
            raise GoodieError(f"{current}: cannot list directory ({error.strerror or error})") from None
        if len(matches) > 1:
            names = ", ".join(sorted(entry.name for entry in matches))
            raise GoodieError(f"ambiguous case-colliding directory under {current}: {names}")
        if not matches:
            return None
        entry = matches[0]
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            raise GoodieError(f"{entry.path}: expected a regular directory")
        current = Path(entry.path)
    return current


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", type=_nonempty_path, default=os.environ.get("BEA_GAME") or None, help="the game folder, only read (default $BEA_GAME)")
    parser.add_argument("--list", action="store_true", help="print one line per Goodie")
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
    matched_files: list[tuple[int, Path]] = []
    shelf: dict[str, Path] = {}
    videos: set[str] = set()
    try:
        resources = _resolve_subdir_ci(game_dir, "data", "resources")
        if resources is not None:
            with os.scandir(resources) as entries:
                for entry in entries:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    m = re.fullmatch(r"goodie_(\d+)_res_pc\.aya", entry.name, re.IGNORECASE)
                    if m:
                        matched_files.append((int(m.group(1)), Path(entry.path)))
            for folder in ("dxtntextures", "textures", "meshes"):
                folder_dir = _resolve_subdir_ci(resources, folder)
                if folder_dir is None:
                    continue
                with os.scandir(folder_dir) as entries:
                    for entry in entries:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        if entry.name.lower().endswith(".aya"):
                            shelf[f"{folder}/{entry.name}".lower()] = Path(entry.path)
        video_root = _resolve_subdir_ci(game_dir, "data", "video")
        if video_root is not None:
            for root_dir, dirnames, filenames in os.walk(video_root, followlinks=False):
                root_path = Path(root_dir)
                dirnames[:] = sorted(d for d in dirnames if not (root_path / d).is_symlink())
                for fname in filenames:
                    if not fname.lower().endswith(".vid"):
                        continue
                    candidate = root_path / fname
                    if not candidate.is_symlink() and candidate.is_file():
                        videos.add(candidate.relative_to(video_root).as_posix().lower()[:-4])
    except GoodieError as error:
        print(str(error), file=sys.stderr)
        return 2
    matched_files.sort(key=lambda pair: (pair[0], pair[1].name.lower()))
    if not matched_files:
        print(f"no Goodie resources under {args.game}", file=sys.stderr)
        return 2
    digest, content, failures, failed_archives, tally = hashlib.sha256(), hashlib.sha256(), [], set(), {}
    references = set()
    for expected, path in matched_files:
        try:
            raw = _read_regular_bounded(path)
        except GoodieError as error:
            failures.append(f"{path.name}: {error}")
            failed_archives.add(path.name)
            continue
        digest.update(f"{path.name} {hashlib.sha256(raw).hexdigest()}\n".encode())
        before_failures = len(failures)
        try:
            goodie = read_goodie(inflate_aya(raw))
        except (GoodieError, zlib.error, struct.error) as error:
            failures.append(f"{path.name}: {error}")
            failed_archives.add(path.name)
            continue
        number, kind = goodie["number"], goodie["type"]
        if number != expected:
            failures.append(f"{path.name}: carries number {number}")
        if kind != goodie_type(number):
            failures.append(f"{path.name}: type {kind}, the number rule gives {goodie_type(number)}")
        tally[TYPE_NAMES.get(kind, kind)] = tally.get(TYPE_NAMES.get(kind, kind), 0) + 1
        shown = []
        for texture in goodie["textures"]:
            for frame in range(texture["frames"]):
                found = [c for c in texture_candidates(texture, frame) if c.lower() in shelf]
                if len(found) != 1:
                    failures.append(f"{path.name}: texture {texture['name']!r} frame {frame} resolves to {found}")
                else:
                    references.add(found[0].lower())
                    shown.append(found[0])
        if goodie["mesh"]:
            mesh = f"meshes/m_{goodie['mesh']['name']}.aya"
            if mesh.lower() not in shelf:
                failures.append(f"{path.name}: mesh {mesh} is not installed")
            else:
                references.add(mesh.lower())
            shown.append(mesh)
        if kind == VIDEO:
            video = video_file(number)
            if video is None or video.lower() not in videos:
                failures.append(f"{path.name}: video {video} is not installed")
            shown.append(f"video/{video}.vid")
        if kind == LEVEL:
            shown.append(f"level {level_number(number)}")
        if len(failures) > before_failures:
            failed_archives.add(path.name)
        content.update(f"{number} {kind} {' | '.join(shown)}\n".encode())
        if args.list:
            print(f"GOODIE {number:3d} {TYPE_NAMES.get(kind, kind):5s} " + " | ".join(shown))
    counts = ", ".join(f"{name} {count}" for name, count in sorted(tally.items()))
    print(f"GOODIE_WALK: {len(matched_files) - len(failed_archives)} of {len(matched_files)} archives clean; {counts}; "
          f"{len(references)} distinct installed files referenced; manifest {digest.hexdigest()}")
    print(f"GOODIE_CONTENT {content.hexdigest()}")
    for failure in failures[:40]:
        print("FAIL " + failure)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
