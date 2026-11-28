#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""
Batch export Battle Engine Aquila LANGUAGE/*.DAT into TSV/JSON plus a merged matrix.

Default output root:
    .artifacts/language-export/YYYY-MM-DD
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import struct
import tempfile
from datetime import date
from pathlib import Path

import language_dat_decode as langdat
from safe_generated_output import SecuredOutputRoot


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def _absolutize_preserving_traversal(path: Path) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        return raw if raw.is_absolute() else (Path(os.getcwd()) / raw)
    return Path(os.path.abspath(raw))


def _has_traversal_or_reparse_component(path: Path, *, allow_missing_tail: bool = False) -> bool:
    raw = Path(path)
    if ".." in raw.parts:
        return True
    abs_path = Path(os.path.abspath(raw))
    current = Path(abs_path.anchor)
    for component in abs_path.parts[1:]:
        current /= component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return not allow_missing_tail
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            return True
    return False


def _read_regular_bytes(path: Path) -> bytes:
    """Read a regular file once without following symlinks or '..' traversal."""
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError(f"parent directory traversal is not allowed: {path}")
    abs_path = Path(os.path.abspath(raw))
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
        if _has_traversal_or_reparse_component(abs_path):
            raise ValueError(f"symlink or reparse component in path: {path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(abs_path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read()
    finally:
        os.close(fd)


def _tsv_cell(value: object) -> str:
    return (
        str(value or "")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _dump_tsv(output: SecuredOutputRoot, path: Path, rows: list[dict[str, object]]) -> None:
    lines = ["id\thex\tname\taudio\ttext"]
    for row in rows:
        lines.append(
            "{id}\t{hex}\t{name}\t{audio}\t{text}".format(
                id=row["id"],
                hex=row["hex"],
                name=_tsv_cell(row["name"]),
                audio=_tsv_cell(row["audio"]),
                text=_tsv_cell(row["text"]),
            )
        )
    output.atomic_write_text(path, "\n".join(lines) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--language-dir",
        type=_nonempty_path,
        default=Path("game/data/LANGUAGE"),
        help="Directory containing language DAT files (default: game/data/LANGUAGE)",
    )
    ap.add_argument(
        "--stf",
        type=_nonempty_path,
        default=Path("game/data/MissionScripts/text/text.stf"),
        help="Optional STF mapping file (default: game/data/MissionScripts/text/text.stf)",
    )
    ap.add_argument(
        "--out-dir",
        type=_nonempty_path,
        default=Path(".artifacts") / "language-export" / date.today().isoformat(),
        help="Output directory for TSV/JSON/matrix exports",
    )
    ap.add_argument("--self-test", action="store_true", help="Run built-in export/guard checks without game assets")
    return ap.parse_args(argv)


def export_corpus(language_dir: Path, stf_path: Path, out_dir: Path) -> dict[str, object]:
    raw_language_dir = Path(language_dir)
    if _has_traversal_or_reparse_component(raw_language_dir):
        raise SystemExit(f"language directory does not exist or is not a regular directory: {raw_language_dir}")
    language_dir = Path(os.path.abspath(raw_language_dir))
    if language_dir.is_symlink() or not language_dir.is_dir():
        raise SystemExit(f"language directory does not exist or is not a regular directory: {language_dir}")
    raw_stf_path = Path(stf_path)
    if _has_traversal_or_reparse_component(raw_stf_path, allow_missing_tail=True):
        raise SystemExit(f"refusing symlink or parent traversal in STF input: {raw_stf_path}")
    stf_path = Path(os.path.abspath(raw_stf_path))
    out_dir = _absolutize_preserving_traversal(out_dir)

    id_to_name: dict[int, str] = {}
    stf_exists = False
    if stf_path.is_symlink():
        raise SystemExit(f"refusing symlink STF input: {stf_path}")
    if stf_path.is_file():
        id_to_name = langdat.parse_text_stf_bytes(_read_regular_bytes(stf_path))
        stf_exists = True

    files = sorted(
        p for p in language_dir.glob("*.dat", case_sensitive=False)
        if not p.is_symlink() and p.is_file()
    )
    if not files:
        raise SystemExit(f"no language dat files found under {language_dir}")

    seen_stems: dict[str, Path] = {}
    for path in files:
        stem_key = path.stem.casefold()
        if stem_key in seen_stems:
            raise SystemExit(
                f"ambiguous case-colliding language files under {language_dir}: "
                f"{seen_stems[stem_key].name} and {path.name}"
            )
        if stem_key in ("merged_matrix", "summary"):
            raise SystemExit(
                f"language file stem collides with reserved export output: {path.name}"
            )
        seen_stems[stem_key] = path

    merged: dict[int, dict[str, object]] = {}
    language_summary: list[dict[str, object]] = []

    protected_sources = (
        (language_dir, *files, stf_path)
        if stf_exists
        else (language_dir, *files)
    )
    with SecuredOutputRoot(out_dir, protected_sources=protected_sources) as output:
        for path in files:
            data = _read_regular_bytes(path)
            lang = langdat.parse_lang_dat_bytes(data, path=path)
            rows = [langdat.entry_record(lang, data, entry, id_to_name=id_to_name) for entry in lang.entries]

            json_payload = {
                "path": str(path),
                "language": path.stem.lower(),
                "size": len(data),
                "ver": lang.ver,
                "wide_flag": lang.wide_flag,
                "count": lang.count,
                "uvar7": lang.uvar7,
                "text_pool_off": lang.text_pool_off,
                "audio_pool_off": lang.audio_pool_off,
                "audio_pool_size": lang.audio_pool_size,
                "rows": rows,
            }
            output.atomic_write_text(
                out_dir / f"{path.stem.lower()}.json",
                json.dumps(json_payload, indent=2, ensure_ascii=False),
            )
            _dump_tsv(output, out_dir / f"{path.stem.lower()}.tsv", rows)

            language_summary.append(
                {
                    "language": path.stem.lower(),
                    "path": str(path),
                    "count": lang.count,
                    "audio_named_count": sum(1 for row in rows if row["audio"]),
                    "named_count": sum(1 for row in rows if row["name"]),
                }
            )

            for row in rows:
                item = merged.setdefault(
                    row["id"],
                    {
                        "id": row["id"],
                        "hex": row["hex"],
                        "name": row["name"],
                        "languages": {},
                    },
                )
                if item["name"] is None and row["name"] is not None:
                    item["name"] = row["name"]
                item["languages"][path.stem.lower()] = {
                    "text": row["text"],
                    "audio": row["audio"],
                }

        merged_rows = [merged[key] for key in sorted(merged)]
        output.atomic_write_text(
            out_dir / "merged_matrix.json",
            json.dumps({"rows": merged_rows}, indent=2, ensure_ascii=False),
        )

        matrix_lines = ["id\thex\tname\tamerican\tenglish\tfrench\tgerman\titalian\tspanish"]
        for row in merged_rows:
            columns = [str(row["id"]), str(row["hex"]), _tsv_cell(row["name"])]
            for lang_name in ("american", "english", "french", "german", "italian", "spanish"):
                text = row["languages"].get(lang_name, {}).get("text", "")
                columns.append(_tsv_cell(text))
            matrix_lines.append("\t".join(columns))
        output.atomic_write_text(out_dir / "merged_matrix.tsv", "\n".join(matrix_lines) + "\n")

        summary = {
            "language_count": len(files),
            "languages": language_summary,
            "merged_row_count": len(merged_rows),
            "stf_names_loaded": len(id_to_name),
        }
        output.atomic_write_json(out_dir / "summary.json", summary)
    return summary


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        lang_dir = root / "language"
        lang_dir.mkdir()
        text_pool = "Hello\tWorld\0".encode("utf-16-le")
        dat = (
            struct.pack("<III", langdat.MAGIC_V3, 3, 1)
            + struct.pack("<III", 42, 0, 0xFFFFFFFF)
            + struct.pack("<I", len(text_pool))
            + text_pool
            + struct.pack("<I", 0)
        )
        (lang_dir / "ENGLISH.DAT").write_bytes(dat)
        # Directories named *.dat and symlinked .dat files must be skipped, not crashed on or followed.
        (lang_dir / "folder.dat").mkdir()
        outside = root / "outside.dat"
        outside.write_bytes(dat)
        (lang_dir / "french.dat").symlink_to(outside)

        stf = root / "text.stf"
        stf.write_text("#define TEXT_HELLO 42\n", encoding="utf-8")
        out_dir = root / "out"

        summary = export_corpus(lang_dir, stf, out_dir)
        assert summary["language_count"] == 1
        assert summary["merged_row_count"] == 1
        assert summary["stf_names_loaded"] == 1
        exported = json.loads((out_dir / "english.json").read_text(encoding="utf-8"))
        assert exported["size"] == len(dat)
        assert exported["rows"][0]["name"] == "TEXT_HELLO"
        tsv_lines = (out_dir / "english.tsv").read_text(encoding="utf-8").splitlines()
        assert len(tsv_lines) == 2
        assert len(tsv_lines[1].split("\t")) == 5
        assert "Hello\\tWorld" in tsv_lines[1]

        # Case-colliding stems on case-sensitive filesystems must be refused rather than silently overwriting.
        (lang_dir / "english.dat").write_bytes(dat)
        collide_out = root / "collide-out"
        try:
            export_corpus(lang_dir, stf, collide_out)
            raise AssertionError("case-colliding language files should be refused")
        except SystemExit as exc:
            assert "case-colliding" in str(exc)
        assert not collide_out.exists()
        (lang_dir / "english.dat").unlink()

        # Ancestor symlinks and symlink/.. traversal in language_dir or stf_path must be refused before abspath.
        sym_parent = root / "sym_parent"
        sym_parent.symlink_to(root, target_is_directory=True)
        for bad_lang, bad_stf in (
            (sym_parent / "language", stf),
            (sym_parent / ".." / root.name / "language", stf),
            (lang_dir, sym_parent / "text.stf"),
            (lang_dir, sym_parent / ".." / root.name / "text.stf"),
        ):
            bad_out = root / "bad-traversal-out"
            try:
                export_corpus(bad_lang, bad_stf, bad_out)
                raise AssertionError(f"unsafe traversal/symlink should be refused: {bad_lang}, {bad_stf}")
            except SystemExit:
                pass
            assert not bad_out.exists()

    print("export_language_corpus self-test: PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return run_self_test()
    summary = export_corpus(args.language_dir, args.stf, args.out_dir)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
