#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Walk the PC sample banks (data/sounds/sounds_<language>_pc.xap) with the layout in
onslaught-preservation/formats/xap-sample-bank.md, decode every sample, and prove the layout accounts for every byte.

Each bank must end exactly where its last sample ends. Every sample's 4-bit IMA ADPCM data is decoded to 16-bit
mono PCM; the report counts samples, names and decoded seconds per bank (at the game's 44,100 Hz), and pins the banks
with a manifest digest (SHA-256 over sorted "name sha256" lines). With --pcm-digests it also prints one SHA-256 per
decoded sample and one over each bank's decoded PCM in order, for comparison with another decoder. The install is only read.

Run:  python ./tools/xap_bank_walk.py --game GAME_FOLDER    (or set BEA_GAME to the game folder)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import stat
import struct
import sys
from pathlib import Path

SAMPLE_RATE = 44_100
NAME_BYTES = 64
MAX_BANK_BYTES = 256 * 1024 * 1024

# The IMA ADPCM tables (public reference values).
INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107,
    118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894,
    6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
)


class BankError(ValueError):
    pass


def decode_ima(data: bytes, samples: int) -> bytes:
    """IMA ADPCM, four bits per sample, the high nibble of each byte first, from a zero prediction and step index."""
    if samples < 0 or (samples + 1) // 2 > len(data):
        raise BankError(f"ADPCM payload of {len(data)} bytes is too short for {samples} samples")
    out = bytearray(2 * samples)
    predicted, index = 0, 0
    for n in range(samples):
        byte = data[n >> 1]
        code = (byte >> 4) & 0xF if n % 2 == 0 else byte & 0xF
        step = STEP_TABLE[index]
        difference = step >> 3
        if code & 4:
            difference += step
        if code & 2:
            difference += step >> 1
        if code & 1:
            difference += step >> 2
        predicted = predicted - difference if code & 8 else predicted + difference
        predicted = max(-32768, min(32767, predicted))
        index = max(0, min(88, index + INDEX_TABLE[code]))
        struct.pack_into("<h", out, 2 * n, predicted)
    return bytes(out)


def read_bank(data: bytes) -> tuple[str, list[tuple[str, int, bytes]]]:
    """The bank's four-byte magic and its samples as (name, PCM byte size, ADPCM bytes)."""
    if len(data) < 8:
        raise BankError("the bank is shorter than its header")
    magic = data[:4].decode("latin-1")
    (count,) = struct.unpack_from("<i", data, 4)
    if count < 0:
        raise BankError("negative sample count")
    position, samples = 8, []
    for number in range(count):
        if position + 4 + NAME_BYTES + 4 > len(data):
            raise BankError(f"sample {number} runs past the end of the bank")
        position += 4  # the per-sample tag "PSMP", which the loader reads and does not check
        name = data[position:position + NAME_BYTES].split(b"\0", 1)[0].decode("latin-1")
        position += NAME_BYTES
        (size,) = struct.unpack_from("<I", data, position)
        position += 4
        packed = (size + 3) // 4
        if position + packed > len(data):
            raise BankError(f"sample {name!r} runs past the end of the bank")
        samples.append((name, size, data[position:position + packed]))
        position += packed
    if position != len(data):
        raise BankError(f"the bank's samples end at byte {position} of {len(data)}")
    return magic, samples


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


def _read_regular_bounded(path: Path, max_bytes: int = MAX_BANK_BYTES) -> bytes:
    raw = Path(path)
    if ".." in raw.parts:
        raise BankError(f"{path}: parent directory traversal is not allowed")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise BankError(f"{path}: not a regular file")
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
            raise BankError(f"{path}: cannot open ({error.strerror or error})") from None
    else:
        if _has_traversal_or_reparse(abs_path):
            raise BankError(f"{path}: symlink or reparse component is not allowed")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(abs_path, flags)
        except OSError as error:
            raise BankError(f"{path}: cannot open ({error.strerror or error})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BankError(f"{path}: not a regular file")
        if info.st_size > max_bytes:
            raise BankError(f"{path}: exceeds {max_bytes}-byte limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    except OSError as error:
        raise BankError(f"{path}: cannot read ({error.strerror or error})") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise BankError(f"{path}: exceeds {max_bytes}-byte limit")
    return data


def _resolve_subdir_ci(root: Path, *components: str) -> Path | None:
    current = root
    for part in components:
        wanted = part.lower()
        try:
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.lower() == wanted]
        except OSError as error:
            raise BankError(f"{current}: cannot list directory ({error.strerror or error})") from None
        if len(matches) > 1:
            names = ", ".join(sorted(entry.name for entry in matches))
            raise BankError(f"ambiguous case-colliding directory under {current}: {names}")
        if not matches:
            return None
        entry = matches[0]
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            raise BankError(f"{entry.path}: expected a regular directory")
        current = Path(entry.path)
    return current


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", type=_nonempty_path, default=os.environ.get("BEA_GAME") or None, help="the game folder, only read (default $BEA_GAME)")
    parser.add_argument("--pcm-digests", action="store_true", help="print a SHA-256 of every decoded sample")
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
        sounds_dir = _resolve_subdir_ci(game_dir, "data", "sounds")
        banks = []
        if sounds_dir is not None:
            with os.scandir(sounds_dir) as entries:
                banks = sorted(
                    (
                        Path(entry.path)
                        for entry in entries
                        if entry.name.lower().endswith(".xap")
                        and not entry.is_symlink()
                        and entry.is_file(follow_symlinks=False)
                    ),
                    key=lambda p: p.name.casefold(),
                )
    except BankError as error:
        print(str(error), file=sys.stderr)
        return 2
    if not banks:
        print(f"no sample banks under {args.game}", file=sys.stderr)
        return 2
    digest, failures = hashlib.sha256(), []
    for path in banks:
        try:
            raw = _read_regular_bounded(path)
        except BankError as error:
            failures.append(f"{path.name}: {error}")
            continue
        digest.update(f"{path.name} {hashlib.sha256(raw).hexdigest()}\n".encode())
        try:
            magic, samples = read_bank(raw)
        except BankError as error:
            failures.append(f"{path.name}: {error}")
            continue
        odd = sum(1 for _, size, _ in samples if size % 2)
        seconds = sum(size // 2 for _, size, _ in samples) / SAMPLE_RATE
        names = {name.lower() for name, _, _ in samples}
        print(f"XAP_BANK {path.name}: magic {magic!r}, {len(samples)} samples, {len(names)} distinct names, "
              f"{seconds:.1f} s of audio, {odd} odd PCM sizes")
        if args.pcm_digests:
            whole = hashlib.sha256()
            for name, size, packed in samples:
                pcm = decode_ima(packed, size // 2)
                whole.update(pcm)
                print(f"  PCM {path.name} {name} {hashlib.sha256(pcm).hexdigest()}")
            print(f"PCM_BANK {path.name} {whole.hexdigest()}")
    print(f"XAP_WALK: {len(banks) - len(failures)} of {len(banks)} banks parse to their exact end; manifest {digest.hexdigest()}")
    for failure in failures:
        print("FAIL " + failure)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
