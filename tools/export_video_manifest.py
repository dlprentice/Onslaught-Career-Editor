#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""
Build a read-only manifest for the loose .vid/Bink corpus.

Examples:
    python ./tools/export_video_manifest.py
    python ./tools/export_video_manifest.py --video-root game/data/video --out-dir .artifacts/video-manifest
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from collections import Counter
from pathlib import Path

import install_discovery as discovery
from safe_generated_output import SecuredOutputRoot, UnsafeGeneratedOutputError


BRIEFING_RE = re.compile(r"^PC_(\d{3})_exact\.vid$", re.IGNORECASE)
CUTSCENE_RE = re.compile(r"^(\d{2})\.vid$", re.IGNORECASE)


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def _tsv_cell(value: object) -> str:
    return (
        str(value or "")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _absolutize_preserving_traversal(path: Path) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        return raw if raw.is_absolute() else (Path(os.getcwd()) / raw)
    return Path(os.path.abspath(raw))


def _assert_no_reparse_path(path: Path) -> Path:
    """Validate path has no '..' traversal or symlink/reparse components."""
    raw = Path(path)
    if ".." in raw.parts:
        raise UnsafeGeneratedOutputError(f"parent directory traversal is not allowed: {path}")
    abs_path = Path(os.path.abspath(raw))
    current = Path(abs_path.anchor)
    for component in abs_path.parts[1:]:
        current /= component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            raise FileNotFoundError(abs_path) from None
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            raise UnsafeGeneratedOutputError(f"reparse path component is not allowed: {current}")
    return abs_path


def _assert_regular_dir(path: Path) -> Path:
    """Validate path has no '..' traversal or symlink/reparse components and is a directory."""
    abs_path = _assert_no_reparse_path(path)
    if not abs_path.is_dir():
        raise FileNotFoundError(abs_path)
    return abs_path


def _iter_video_files(video_root: Path) -> list[Path]:
    """Return sorted regular non-symlink *.vid files under video_root, failing closed on links, collisions, or unreadable dirs."""
    video_root = _assert_regular_dir(video_root)
    try:
        return sorted(
            discovery.matching_files(video_root, lambda name: name.endswith(".vid"), recursive=True)
        )
    except discovery.ReparseError as exc:
        raise UnsafeGeneratedOutputError(str(exc)) from exc


def _read_video_facts(path: Path) -> tuple[int, str, str]:
    """Read size, 4-byte magic, and SHA-256 in a single component-verified O_NOFOLLOW regular-file pass."""
    raw = Path(path)
    if ".." in raw.parts:
        raise UnsafeGeneratedOutputError(f"parent directory traversal is not allowed: {path}")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise ValueError(f"video input is not a regular file: {path}")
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
        _assert_no_reparse_path(abs_path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(abs_path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"video input is not a regular file: {path}")
        h = hashlib.sha256()
        magic_bytes = bytearray()
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                if len(magic_bytes) < 4:
                    magic_bytes.extend(chunk[: 4 - len(magic_bytes)])
                h.update(chunk)
                total += len(chunk)
    finally:
        os.close(fd)
    return total, bytes(magic_bytes).decode("ascii", errors="replace"), h.hexdigest()


def sha256_path(path: Path) -> str:
    _, _, digest = _read_video_facts(path)
    return digest


def classify_family(relative_path: str) -> tuple[str, str | None]:
    name = Path(relative_path).name
    if (m := BRIEFING_RE.match(name)) is not None:
        return "briefing", m.group(1)
    if (m := CUTSCENE_RE.match(name)) is not None:
        return "cutscene_numeric", m.group(1)
    return "named_root", None


def build_manifest(
    video_root: Path,
    files: list[Path] | None = None,
) -> dict[str, object]:
    video_root = _assert_regular_dir(video_root)
    files = _iter_video_files(video_root) if files is None else files
    records: list[dict[str, object]] = []
    family_counts: Counter[str] = Counter()
    briefing_episode_counts: Counter[str] = Counter()
    cutscene_numbers: list[int] = []
    total_bytes = 0

    for path in files:
        relative_path = path.relative_to(video_root).as_posix()
        family, sequence_id = classify_family(relative_path)
        size, magic, sha256 = _read_video_facts(path)

        family_counts[family] += 1
        total_bytes += size

        if family == "briefing" and sequence_id is not None:
            briefing_episode_counts[sequence_id[0]] += 1
        if family == "cutscene_numeric" and sequence_id is not None:
            cutscene_numbers.append(int(sequence_id))

        records.append(
            {
                "relative_path": relative_path,
                "family": family,
                "sequence_id": sequence_id,
                "size": size,
                "sha256": sha256,
                "magic": magic,
            }
        )

    expected_cutscene_numbers = set(range(1, 34))
    present_cutscene_numbers = set(cutscene_numbers)
    missing_cutscene_numbers = sorted(expected_cutscene_numbers - present_cutscene_numbers)

    return {
        "video_root": str(video_root),
        "summary": {
            "file_count": len(records),
            "total_bytes": total_bytes,
            "family_counts": dict(sorted(family_counts.items())),
            "briefing_episode_counts": dict(sorted(briefing_episode_counts.items())),
            "cutscene_range_min": min(cutscene_numbers) if cutscene_numbers else None,
            "cutscene_range_max": max(cutscene_numbers) if cutscene_numbers else None,
            "missing_cutscene_numbers": missing_cutscene_numbers,
            "all_magic_values": sorted({record["magic"] for record in records}),
        },
        "files": records,
    }


def write_tsv(output: SecuredOutputRoot, path: Path, manifest: dict[str, object]) -> None:
    rows = [
        "relative_path\tfamily\tsequence_id\tsize\tsha256\tmagic",
    ]
    for record in manifest["files"]:
        rows.append(
            "\t".join(
                [
                    _tsv_cell(record["relative_path"]),
                    _tsv_cell(record["family"]),
                    _tsv_cell(record["sequence_id"] or ""),
                    str(record["size"]),
                    _tsv_cell(record["sha256"]),
                    _tsv_cell(record["magic"]),
                ]
            )
        )
    output.atomic_write_text(path, "\n".join(rows) + "\n")


def write_manifest_outputs(video_root: Path, out_dir: Path) -> tuple[Path, Path, Path]:
    video_root = _assert_regular_dir(video_root)
    out_dir = _absolutize_preserving_traversal(out_dir)
    video_files = _iter_video_files(video_root)
    json_path = out_dir / "manifest.json"
    tsv_path = out_dir / "manifest.tsv"
    summary_path = out_dir / "summary.json"

    with SecuredOutputRoot(
        out_dir,
        protected_sources=(video_root, *video_files),
    ) as output:
        manifest = build_manifest(video_root, video_files)
        output.atomic_write_json(json_path, manifest)
        write_tsv(output, tsv_path, manifest)
        output.atomic_write_json(summary_path, manifest["summary"])
    return json_path, tsv_path, summary_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video-root", type=_nonempty_path, default=Path("game/data/video"))
    ap.add_argument(
        "--out-dir",
        type=_nonempty_path,
        default=Path(".artifacts") / "video-manifest",
    )
    ap.add_argument("--self-test", action="store_true", help="Run built-in parser/guard checks without game assets")
    return ap.parse_args(argv)


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "video"
        briefing_dir = root / "briefings"
        briefing_dir.mkdir(parents=True)
        (briefing_dir / "PC_100_exact.vid").write_bytes(b"BIKi" + b"\x00" * 12)
        (root / "01.vid").write_bytes(b"BIKi" + b"\x01" * 8)
        (root / "intro.vid").write_bytes(b"A\t\r\n" + b"\x02" * 4)

        missing = Path(tmp) / "missing-video-root"
        if missing.is_dir():
            raise AssertionError("self-test missing root unexpectedly exists")

        manifest = build_manifest(root)
        summary = manifest["summary"]
        assert summary["file_count"] == 3
        assert summary["family_counts"] == {"briefing": 1, "cutscene_numeric": 1, "named_root": 1}
        assert summary["all_magic_values"] == ["A\t\r\n", "BIKi"]
        assert summary["cutscene_range_min"] == 1
        assert summary["cutscene_range_max"] == 1
        assert 32 in summary["missing_cutscene_numbers"]

        # Directories named *.vid, symlinked files/dirs, case collisions, and unreadable/unsearchable dirs must fail closed.
        dir_vid = root / "dir.vid"
        dir_vid.mkdir()
        try:
            build_manifest(root)
            raise AssertionError("directory named *.vid should fail closed")
        except discovery.DiscoveryError:
            pass
        finally:
            dir_vid.rmdir()

        outside_vid = Path(tmp) / "outside.vid"
        outside_vid.write_bytes(b"BIKi" + b"\x03" * 4)
        linked_vid = root / "linked.vid"
        linked_vid.symlink_to(outside_vid)
        try:
            build_manifest(root)
            raise AssertionError("symlinked .vid should fail closed")
        except UnsafeGeneratedOutputError:
            pass
        finally:
            linked_vid.unlink()

        outside_dir = Path(tmp) / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "nested.vid").write_bytes(b"BIKi" + b"\x04" * 4)
        linked_dir = root / "linked_dir"
        linked_dir.symlink_to(outside_dir, target_is_directory=True)
        try:
            build_manifest(root)
            raise AssertionError("symlinked subdirectory should fail closed")
        except UnsafeGeneratedOutputError:
            pass
        finally:
            linked_dir.unlink()

        for collision_path, make_collision in (
            (root / "01.VID", lambda p: p.write_bytes(b"BIKi" + b"\x09" * 8)),
            (root / "01.VID", lambda p: p.symlink_to(outside_vid)),
            (root / "BRIEFINGS", lambda p: p.mkdir()),
        ):
            make_collision(collision_path)
            try:
                build_manifest(root)
                raise AssertionError(f"case-colliding entry should fail closed: {collision_path}")
            except discovery.DiscoveryError as exc:
                assert "ambiguous case-colliding" in str(exc)
            finally:
                if collision_path.is_dir() and not collision_path.is_symlink():
                    collision_path.rmdir()
                else:
                    collision_path.unlink()

        if os.name != "nt" and os.geteuid() != 0:
            for mode in (0o000, 0o400, 0o100):
                briefing_dir.chmod(mode)
                try:
                    build_manifest(root)
                    raise AssertionError(f"unreadable/unsearchable dir mode {oct(mode)} should fail closed")
                except discovery.DiscoveryError:
                    pass
                finally:
                    briefing_dir.chmod(0o700)

        clean_out = Path(tmp) / "clean-out"
        _, tsv_path, _ = write_manifest_outputs(root, clean_out)
        tsv_lines = tsv_path.read_text(encoding="utf-8").splitlines()
        assert len(tsv_lines) == 4  # header + 3 regular files; no embedded newlines split rows
        assert all(len(line.split("\t")) == 6 for line in tsv_lines)
        assert any(line.endswith("A\\t\\r\\n") for line in tsv_lines[1:])

        out_dir = Path(tmp) / "out"
        out_dir.mkdir()
        external = Path(tmp) / "outside.json"
        external.write_text("outside-canary", encoding="utf-8")
        try:
            (out_dir / "manifest.json").hardlink_to(external)
        except OSError:
            pass
        else:
            try:
                write_manifest_outputs(root, out_dir)
                raise AssertionError("hardlinked child destination should be rejected")
            except UnsafeGeneratedOutputError:
                assert external.read_text(encoding="utf-8") == "outside-canary"

        # Ancestor symlinks and symlink/.. traversal must be refused before abspath in both build_manifest and write_manifest_outputs.
        real_parent = Path(tmp) / "real_parent"
        real_video = real_parent / "video"
        real_video.mkdir(parents=True)
        (real_video / "01.vid").write_bytes(b"BIKi" + b"\x05" * 8)
        sym_parent = Path(tmp) / "sym_parent"
        sym_parent.symlink_to(real_parent, target_is_directory=True)
        for bad_root in (sym_parent / "video", sym_parent / ".." / "real_parent" / "video"):
            bad_out = Path(tmp) / "bad-video-out"
            try:
                write_manifest_outputs(bad_root, bad_out)
                raise AssertionError(f"unsafe video root should be refused: {bad_root}")
            except UnsafeGeneratedOutputError:
                pass
            assert not bad_out.exists()
            try:
                build_manifest(bad_root)
                raise AssertionError(f"unsafe video root should be refused by build_manifest: {bad_root}")
            except UnsafeGeneratedOutputError:
                pass

        # Direct calls to sha256_path() / _read_video_facts() must refuse ancestor/leaf symlinks and '..'
        # in both POSIX descriptor-walk mode and the non-POSIX fallback when O_DIRECTORY/O_NOFOLLOW are absent.
        leaf_sym = Path(tmp) / "leaf.vid"
        leaf_sym.symlink_to(real_video / "01.vid")
        bad_files = (
            leaf_sym,
            sym_parent / "video" / "01.vid",
            sym_parent / ".." / "real_parent" / "video" / "01.vid",
        )
        for bad_file in bad_files:
            try:
                sha256_path(bad_file)
                raise AssertionError(f"unsafe video path should be refused by sha256_path: {bad_file}")
            except (UnsafeGeneratedOutputError, OSError):
                pass
        real_o_dir = getattr(os, "O_DIRECTORY", None)
        real_o_nofollow = getattr(os, "O_NOFOLLOW", None)
        try:
            if real_o_dir is not None:
                delattr(os, "O_DIRECTORY")
            if real_o_nofollow is not None:
                delattr(os, "O_NOFOLLOW")
            for bad_file in bad_files:
                try:
                    sha256_path(bad_file)
                    raise AssertionError(f"non-POSIX fallback should refuse unsafe path: {bad_file}")
                except UnsafeGeneratedOutputError:
                    pass
            assert len(sha256_path(real_video / "01.vid")) == 64
        finally:
            if real_o_dir is not None:
                setattr(os, "O_DIRECTORY", real_o_dir)
            if real_o_nofollow is not None:
                setattr(os, "O_NOFOLLOW", real_o_nofollow)

    print("export_video_manifest self-test: PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return run_self_test()

    try:
        _assert_regular_dir(args.video_root)
        json_path, tsv_path, summary_path = write_manifest_outputs(
            args.video_root,
            args.out_dir,
        )
    except (FileNotFoundError, UnsafeGeneratedOutputError, discovery.DiscoveryError) as exc:
        print(f"ERROR: video root cannot be exported safely: {exc}")
        return 1

    print(json.dumps({"json": str(json_path), "tsv": str(tsv_path), "summary": str(summary_path)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
