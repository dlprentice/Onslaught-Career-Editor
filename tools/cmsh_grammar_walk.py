#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Walk PC CMSH mesh streams with the loader grammar in
onslaught-preservation/formats/cmsh-fields.md and prove it accounts for every byte.

Each `.aya` mesh file is inflated (onslaught-preservation/formats/aya-container.md) and parsed in the loader's order:
every leaf payload must be consumed exactly and the stream must end where the grammar ends. The report counts the tag
seen in each grammar slot and pins the corpus with a manifest digest (SHA-256 over sorted "name sha256" lines). The
install is only read.

With --compose it also checks the animation lanes (onslaught-preservation/formats/cmsh-animation-keys.md): each
part's cached model-space frames (CPOS, CORI) must equal its parent-relative keys (VHFM, HORI, HPOS) composed down the
hierarchy, to within single-precision rounding.

Run:  python ./tools/cmsh_grammar_walk.py --game GAME_FOLDER    (or set BEA_GAME to the game folder)
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import os
import stat
import struct
import sys
import zlib
from pathlib import Path

MESH_RECORD, PART_RECORD, VB_RECORD = 372, 316, 296
MESH_REFERENCE = 309
MESH_NAME = 300  # the reference's name buffer, read as tools/goodie_resource_walk.py reads a Goodie's mesh reference


class GrammarError(ValueError):
    pass


MAX_INFLATED_BYTES = 64 << 20
MAX_SOURCE_BYTES = 64 << 20


def inflate_aya(data: bytes) -> bytes:
    """Concatenated members of u32le stored length + zlib stream."""
    out, pos = bytearray(), 0
    while pos < len(data):
        if pos + 4 > len(data):
            raise GrammarError("truncated AYA member length")
        (length,) = struct.unpack_from("<I", data, pos)
        member = data[pos + 4:pos + 4 + length]
        if length == 0 or len(member) != length:
            raise GrammarError("bad AYA member length")
        remaining = MAX_INFLATED_BYTES - len(out)
        decoder = zlib.decompressobj()
        chunk = decoder.decompress(member, remaining + 1)
        if len(chunk) > remaining or decoder.unconsumed_tail:
            raise GrammarError("AYA inflated size exceeds limit")
        if not decoder.eof or decoder.unused_data:
            raise GrammarError("truncated or trailing bytes in AYA member")
        out += chunk
        pos += 4 + length
    return bytes(out)


class Stream:
    """The loader's reader: a header is read, then exactly the grammar's bytes of its payload."""

    def __init__(self, data: bytes, slots: dict[str, collections.Counter]):
        self.data, self.pos, self.size, self.used, self.slots = data, 0, 0, 0, slots
        self.ends: list[int] = [len(data)]
        self.meshes: list[list[dict]] = []  # each mesh's parts' animation lanes, in part order

    def finish_leaf(self) -> None:
        if self.used != self.size:
            raise GrammarError(f"leaf chunk consumed {self.used} of {self.size} declared bytes at offset {self.pos}")

    def _read_header(self, slot: str) -> tuple[str, int]:
        self.finish_leaf()
        limit = self.ends[-1]
        if self.pos + 8 > limit:
            raise GrammarError(f"stream ends before the {slot} header")
        tag = self.data[self.pos:self.pos + 4].decode("latin-1")
        (size,) = struct.unpack_from("<I", self.data, self.pos + 4)
        self.pos += 8
        if self.pos + size > limit:
            raise GrammarError(f"{slot} chunk size {size} runs past enclosing bound {limit} at offset {self.pos - 8}")
        self.slots[slot][tag] += 1
        return tag, size

    def header(self, slot: str) -> str:
        tag, size = self._read_header(slot)
        self.size = size
        self.used = 0
        return tag

    @contextlib.contextmanager
    def container(self, slot: str):
        tag, size = self._read_header(slot)
        end = self.pos + size
        self.size = 0
        self.used = 0
        self.ends.append(end)
        try:
            yield tag
            self.finish_leaf()
            if self.pos != end:
                raise GrammarError(f"{slot} container ends at byte {self.pos}, declared end is {end}")
        finally:
            self.ends.pop()

    def take_prefix(self, count: int) -> bytes:
        self.finish_leaf()
        limit = self.ends[-1]
        if count < 0 or self.pos + count > limit:
            raise GrammarError(f"read of {count} prefix bytes runs past container bound {limit} at offset {self.pos}")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def take(self, count: int) -> bytes:
        if count < 0 or self.used + count > self.size or self.pos + count > self.ends[-1]:
            raise GrammarError(f"read of {count} bytes runs past the chunk at offset {self.pos}")
        self.used += count
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def skip(self) -> None:
        remaining = self.size - self.used
        if remaining < 0 or self.pos + remaining > self.ends[-1]:
            raise GrammarError(f"skip of {remaining} bytes runs past the stream at offset {self.pos}")
        self.pos += remaining
        self.used = self.size


def i32(record: bytes, offset: int) -> int:
    return struct.unpack_from("<i", record, offset)[0]


def floats(data: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(data) // 4}f", data))


MAX_CHAIN_DEPTH = 16
MAX_GRID_CELLS = 1 << 20


def walk_mesh(s: Stream, depth: int = 0) -> None:
    if depth >= MAX_CHAIN_DEPTH:
        raise GrammarError(f"chained mesh depth exceeds {MAX_CHAIN_DEPTH}")
    s.meshes.append([])
    s.header("mesh")
    mesh = s.take(MESH_RECORD)
    textures, chained, sequences, modes, emitters, parts = (i32(mesh, o) for o in (0x04, 0x08, 0x0C, 0x14, 0x1C, 0x15C))
    if textures < 0 or parts < 0 or sequences < 0 or modes < 0 or emitters < 0:
        raise GrammarError("negative mesh header count")
    s.header("mesh textures")
    records = s.take(36 * textures)
    for t in range(textures):
        frames = i32(records, 36 * t + 8)
        if frames < 0:
            raise GrammarError(f"negative texture frame count {frames}")
        with s.container("texture wrapper"):
            s.header("texture lanes")
            s.take(4 * 5 * frames + 128)
    for _ in range(parts):
        walk_part(s)
    if sequences > 0:
        with s.container("sequences"):
            table = s.take_prefix(12 * sequences)
            cameras = sum(1 for q in range(sequences) if i32(table, 12 * q))
            if s.pos == s.ends[-1]:
                # Camera chunks follow the sequences chunk as siblings.
                inside_cameras = 0
            else:
                inside_cameras = cameras
            for _ in range(inside_cameras):
                s.header("sequence camera")
                s.take(4)
        for _ in range(cameras - inside_cameras):
            s.header("sequence camera")
            s.take(4)
    if modes > 0:
        s.header("animation modes")
        s.take(36 * modes)
    walk_box(s, "mesh")
    if emitters > 0:
        s.header("emitters")
        size = i32(s.take(4), 0)
        if size < 0x44:
            raise GrammarError(f"emitter record size {size} smaller than 0x44")
        for _ in range(emitters):
            if i32(s.take(size), 0x40):
                s.take(4)
    if chained:
        # A loose mesh's next-in-chain is a direct PMS2 child; a mesh carried inside a resource archive wraps it as the
        # resource record does, PMSH holding PMS2 with the 309-byte reference header in front of the mesh.
        with s.container("chained mesh") as chain_tag:
            if chain_tag == "PMSH":
                with s.container("chained reference"):
                    if b"\0" not in s.take_prefix(MESH_REFERENCE)[:MESH_NAME]:
                        raise GrammarError("the chained reference's name has no terminator")
                    walk_mesh(s, depth + 1)
            else:
                walk_mesh(s, depth + 1)


def walk_box(s: Stream, owner: str) -> None:
    with s.container(f"{owner} box wrapper"):
        s.header(f"{owner} box")
        s.take(40)


def walk_part(s: Stream) -> None:
    with s.container("part wrapper"):
        s.header("part")
        part = s.take(s.size)
        if len(part) < PART_RECORD:
            raise GrammarError(f"part record of {len(part)} bytes")
        f = lambda offset: i32(part, offset)
        dvertices, pvertices, triangles, aframes, vframes, hframes, bones = (f(o) for o in range(0xA8, 0xC4, 4))
        lanes = {"vframes": vframes, "cached": f(0x118), "parent": None}
        s.meshes[-1].append(lanes)
        if dvertices > 0:
            s.header("dvertices")
            s.take(i32(s.take(4), 0) * dvertices)
        if triangles > 0:
            s.header("triangles")
            s.take(12 * triangles)
        if pvertices > 0:
            s.header("pvertices")
            s.take(16 * pvertices * aframes)
        if f(0x90) > 0:
            s.header("children")
            s.take(4 * f(0x90))
        if f(0x98):
            s.header("parent")
            lanes["parent"] = i32(s.take(4), 0)
        if f(0x9C):
            s.header("chain next")
            s.take(4)
        walk_box(s, "part")
        if vframes > 0:
            s.header("virtual frame map")
            lanes["map"] = s.take(vframes)
        if hframes > 0:
            if f(0x10C):
                if s.header("frame orientations") != "HORI":
                    raise GrammarError("the frame-orientation slot is not HORI")
                lanes["orientations"] = floats(s.take(48 * hframes))
            if f(0xC8):
                s.header("frame positions")
                lanes["positions"] = floats(s.take(16 * hframes))
            if f(0xCC):
                s.header("frame fields of view")
                s.take(4 * hframes)
        if bones > 0:
            s.header("bones")
            s.take(4 * bones)
            if f(0xD4):
                s.header("bone weights")
                s.take(4 * bones * pvertices)
            if f(0xD8):
                s.header("bone slots")
                s.take(12 * pvertices)
        if f(0x100):
            walk_grid(s)
        if f(0x104):
            s.header("cached positions")
            lanes["cached positions"] = floats(s.take(16 * f(0x118)))
        if f(0x108):
            if s.header("cached orientations") != "CORI":
                raise GrammarError("the cached-orientation slot is not CORI")
            lanes["cached orientations"] = floats(s.take(48 * f(0x118)))
        if f(0x124):
            s.header("reference")
            s.take(4)
        walk_vertex_buffer(s)


def walk_grid(s: Stream) -> None:
    with s.container("grid wrapper"):
        s.header("grid")
        grid = s.take(s.size)
        if len(grid) < 0x70:
            raise GrammarError(f"grid record of {len(grid)} bytes")
        width, height = i32(grid, 0x68), i32(grid, 0x6C)
        if width < 0 or height < 0 or width * height > MAX_GRID_CELLS:
            raise GrammarError(f"implausible grid dimensions {width}x{height}")
        s.header("grid sizes")
        s.take(8)
        for _ in range(width * height):
            with s.container("grid cell"):
                if i32(s.take_prefix(4), 0) == 1:
                    with s.container("grid list wrapper"):
                        s.header("grid list")
                        list_len = i32(s.take(4), 0)
                        if list_len < 0:
                            raise GrammarError(f"negative grid list count {list_len}")
                        s.take(2 * list_len)
        s.header("grid triangle count")
        triangles = i32(s.take(4), 0)
        if triangles < 0:
            raise GrammarError(f"negative grid triangle count {triangles}")
        with s.container("grid triangles"):
            for _ in range(triangles):
                s.header("grid triangle")
                s.take(12)
        s.header("grid vertex count")
        vertices = i32(s.take(4), 0)
        if vertices < 0:
            raise GrammarError(f"negative grid vertex count {vertices}")
        for _ in range(vertices):
            s.header("grid vertex")
            s.take(6)


def walk_vertex_buffer(s: Stream) -> None:
    with s.container("vertex buffer wrapper"):
        s.header("vertex buffer")
        vb = s.take(VB_RECORD)
        pieces, stride = i32(vb, 0x108), i32(vb, 0x114)
        if pieces < 0 or (pieces > 0 and stride < 0):
            raise GrammarError(f"negative vertex buffer pieces ({pieces}) or stride ({stride})")
        for piece in range(pieces):
            s.header("piece counts")
            counts = struct.unpack("<6i", s.take(24))
            if counts[2] < 0 or counts[3] < 0:
                raise GrammarError("negative vertex buffer piece count")
            s.header("piece indices")
            s.take(2 * counts[2])
            s.header("piece vertices")
            if piece == 0:
                s.take(stride * counts[3])
            else:
                s.skip()
            s.header("piece textures")
            s.take(24)


def walk_stream(data: bytes, slots: dict[str, collections.Counter]) -> list[list[dict]]:
    s = Stream(data, slots)
    walk_mesh(s)
    s.finish_leaf()
    if s.pos != len(data):
        raise GrammarError(f"the grammar ends at byte {s.pos} of {len(data)}")
    return s.meshes


def key(part: dict, frame: int) -> tuple[list[list[float]], list[float]]:
    """A part's parent-relative key at a virtual frame: the frame is clamped, then mapped through VHFM."""
    frame_map = part.get("map")
    orientations = part.get("orientations")
    positions = part.get("positions")
    if not frame_map or orientations is None or positions is None or part["vframes"] <= 0:
        raise GrammarError("part lacks animation key lanes required for --compose")
    k = frame_map[min(frame, part["vframes"] - 1)]
    if 12 * k + 12 > len(orientations) or 4 * k + 3 > len(positions):
        raise GrammarError("VHFM index runs past stored orientations or positions")
    o = orientations[12 * k:12 * k + 12]
    return [o[0:3], o[4:7], o[8:11]], positions[4 * k:4 * k + 3]


def model_space(parts: list[dict], index: int, frame: int, _visiting: set[int] | None = None) -> tuple[list[list[float]], list[float]]:
    """Composes keys from the root: position = Pp + Op p, orientation = Op O (column vectors, rows as stored)."""
    if not 0 <= index < len(parts):
        raise GrammarError(f"PRNT parent index {index} out of bounds")
    visiting = set() if _visiting is None else _visiting
    if index in visiting:
        raise GrammarError(f"PRNT parent cycle at part {index}")
    part = parts[index]
    if part["parent"] is None:
        po, pp = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], [0.0, 0.0, 0.0]
    else:
        visiting.add(index)
        try:
            po, pp = model_space(parts, part["parent"], frame, visiting)
        finally:
            visiting.remove(index)
    o, p = key(part, frame)
    position = [pp[r] + sum(po[r][c] * p[c] for c in range(3)) for r in range(3)]
    orientation = [[sum(po[r][k] * o[k][c] for k in range(3)) for c in range(3)] for r in range(3)]
    return orientation, position


def check_caches(meshes: list[list[dict]], totals: collections.Counter, worst: list[float]) -> None:
    for parts in meshes:
        for index, part in enumerate(parts):
            if "cached positions" not in part and "cached orientations" not in part:
                continue
            for frame in range(part["cached"]):
                orientation, position = model_space(parts, index, frame)
                if "cached positions" in part:
                    stored = part["cached positions"][4 * frame:4 * frame + 3]
                    scale = 1.0 + max(abs(v) for v in position)
                    error = max(abs(a - b) for a, b in zip(stored, position)) / scale
                    worst[0] = max(worst[0], error)
                    totals["position frames" if error <= 1e-5 else "position mismatches"] += 1
                if "cached orientations" in part:
                    stored = part["cached orientations"][12 * frame:12 * frame + 12]
                    error = max(abs(stored[4 * r + c] - orientation[r][c]) for r in range(3) for c in range(3))
                    worst[1] = max(worst[1], error)
                    totals["orientation frames" if error <= 1e-5 else "orientation mismatches"] += 1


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


def _read_regular_bounded(path: Path, max_bytes: int = MAX_SOURCE_BYTES) -> bytes:
    raw = Path(path)
    if ".." in raw.parts:
        raise GrammarError(f"{path}: parent directory traversal is not allowed")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise GrammarError(f"{path}: not a regular file")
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
            raise GrammarError(f"{path}: cannot open ({error.strerror or error})") from None
    else:
        if _has_traversal_or_reparse(abs_path):
            raise GrammarError(f"{path}: symlink or reparse component is not allowed")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(abs_path, flags)
        except OSError as error:
            raise GrammarError(f"{path}: cannot open ({error.strerror or error})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GrammarError(f"{path}: not a regular file")
        if info.st_size > max_bytes:
            raise GrammarError(f"{path}: exceeds {max_bytes}-byte limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    except OSError as error:
        raise GrammarError(f"{path}: cannot read ({error.strerror or error})") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise GrammarError(f"{path}: exceeds {max_bytes}-byte limit")
    return data


def _resolve_subdir_ci(root: Path, *components: str) -> Path | None:
    current = root
    for part in components:
        wanted = part.lower()
        try:
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.lower() == wanted]
        except OSError as error:
            raise GrammarError(f"{current}: cannot list directory ({error.strerror or error})") from None
        if len(matches) > 1:
            names = ", ".join(sorted(entry.name for entry in matches))
            raise GrammarError(f"ambiguous case-colliding directory under {current}: {names}")
        if not matches:
            return None
        entry = matches[0]
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            raise GrammarError(f"{entry.path}: expected a regular directory")
        current = Path(entry.path)
    return current


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", type=_nonempty_path, default=os.environ.get("BEA_GAME") or None,
                        help="the game folder, which is only read (default: $BEA_GAME)")
    parser.add_argument("--compose", action="store_true",
                        help="also check every cached frame against the composed parent-relative keys")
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
    try:
        mesh_dir = _resolve_subdir_ci(game_dir, "data", "resources", "meshes")
        files: list[Path] = []
        if mesh_dir is not None:
            with os.scandir(mesh_dir) as entries:
                files = sorted(
                    (
                        Path(entry.path)
                        for entry in entries
                        if entry.name.lower().endswith(".aya")
                        and not entry.is_symlink()
                        and entry.is_file(follow_symlinks=False)
                    ),
                    key=lambda p: p.name.casefold(),
                )
    except GrammarError as error:
        print(str(error), file=sys.stderr)
        return 2
    if not files:
        print(f"no mesh files under {args.game}", file=sys.stderr)
        return 2
    slots: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    digest, failures = hashlib.sha256(), []
    totals: collections.Counter = collections.Counter()
    worst = [0.0, 0.0]
    for path in files:
        try:
            raw = _read_regular_bounded(path)
        except GrammarError as error:
            failures.append(f"{path.name}: {error}")
            continue
        digest.update(f"{path.name} {hashlib.sha256(raw).hexdigest()}\n".encode())
        try:
            meshes = walk_stream(inflate_aya(raw), slots)
            if args.compose:
                check_caches(meshes, totals, worst)
        except (GrammarError, zlib.error, struct.error) as error:
            failures.append(f"{path.name}: {error}")
    print(f"CMSH_WALK: {len(files) - len(failures)} of {len(files)} streams parse to their exact end; "
          f"manifest {digest.hexdigest()}")
    for slot, tags in slots.items():
        print(f"  {slot:22} " + ", ".join(f"{tag} {count}" for tag, count in tags.most_common()))
    if args.compose:
        print(f"CMSH_COMPOSE: {totals['position frames']} cached positions and {totals['orientation frames']} cached "
              f"orientations equal the composed keys; {totals['position mismatches']} and "
              f"{totals['orientation mismatches']} differ; worst relative position error {worst[0]:.2e}, worst "
              f"orientation element error {worst[1]:.2e}")
    for failure in failures:
        print("FAIL " + failure)
    mismatched = totals["position mismatches"] + totals["orientation mismatches"]
    return 1 if failures or mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
