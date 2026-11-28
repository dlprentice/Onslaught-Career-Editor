# SPDX-License-Identifier: GPL-3.0-only
"""Fail-closed, case-insensitive discovery for installed game inputs."""
from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path


class DiscoveryError(ValueError):
    """The input namespace could not be examined unambiguously."""


class ReparseError(DiscoveryError):
    """Discovery encountered a symlink or reparse point."""


def is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _check_directory(folder: Path, *, allow_dir_symlinks: bool = False) -> None:
    try:
        info = folder.stat(follow_symlinks=allow_dir_symlinks)
    except OSError as error:
        raise DiscoveryError(f"{folder}: cannot stat directory: {error}") from error
    if is_reparse(info):
        raise ReparseError(f"{folder}: symlink or reparse directory is not allowed")
    if not stat.S_ISDIR(info.st_mode):
        raise DiscoveryError(f"{folder}: expected a plain directory")
    try:
        # Listing an empty directory can succeed with read permission alone.
        os.stat(os.path.join(os.fspath(folder), "."))
    except OSError as error:
        raise DiscoveryError(f"{folder}: directory cannot be searched: {error}") from error


def _absolute_root(root: Path, *, allow_dir_symlinks: bool = False) -> Path:
    root = Path(root)
    if ".." in root.parts:
        raise DiscoveryError(f"{root}: parent directory traversal is not allowed")
    root = Path(os.path.abspath(root))
    if not allow_dir_symlinks:
        current = Path(root.anchor)
        for part in root.parts[1:]:
            current /= part
            try:
                info = current.lstat()
            except OSError as error:
                raise DiscoveryError(f"{current}: cannot stat input path: {error}") from error
            if is_reparse(info):
                raise ReparseError(f"{current}: symlink or reparse path component is not allowed")
    return root


def scan_directory(folder: Path, *, allow_dir_symlinks: bool = False) -> list[tuple[os.DirEntry, os.stat_result]]:
    """List a searchable directory, retaining the no-follow type of every entry."""
    _check_directory(folder, allow_dir_symlinks=allow_dir_symlinks)
    try:
        with os.scandir(folder) as entries:
            return sorted(((entry, entry.stat(follow_symlinks=False)) for entry in entries),
                          key=lambda row: row[0].name)
    except OSError as error:
        raise DiscoveryError(f"{folder}: cannot list directory: {error}") from error


def reject_collision(folder: Path, names: list[str]) -> None:
    if len(names) > 1:
        raise DiscoveryError(f"{folder}: ambiguous case-colliding entries ({', '.join(names)})")


def _require_file(path: Path, info: os.stat_result) -> None:
    if is_reparse(info):
        raise ReparseError(f"{path}: symlink or reparse file is not allowed")
    if not stat.S_ISREG(info.st_mode):
        raise DiscoveryError(f"{path}: expected a regular file")


def resolve_path(root: Path, rel: str, *, want_dir: bool = False, allow_dir_symlinks: bool = False) -> Path | None:
    """Find a plain input as an absolute path. Return None only for a missing component."""
    if not rel or "\\" in rel:
        raise DiscoveryError(f"{rel!r}: expected a POSIX relative path")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise DiscoveryError(f"{rel!r}: invalid relative path component")
    here = _absolute_root(root, allow_dir_symlinks=allow_dir_symlinks)
    for index, part in enumerate(parts):
        matches = [(entry, info) for entry, info in scan_directory(here, allow_dir_symlinks=allow_dir_symlinks)
                   if entry.name.casefold() == part.casefold()]
        if not matches:
            return None
        reject_collision(here, [entry.name for entry, _info in matches])
        entry, info = matches[0]
        here = Path(entry.path)
        if index < len(parts) - 1 or want_dir:
            # Intermediate directories are checked by the next scan.
            if index == len(parts) - 1:
                _check_directory(here, allow_dir_symlinks=allow_dir_symlinks)
        else:
            _require_file(here, info)
    return here


def matching_files(
    root: Path, matches_name: Callable[[str], bool], *, recursive: bool = False, allow_dir_symlinks: bool = False,
) -> list[Path]:
    """Select regular files by folded basename and reject ambiguous names before checking their types."""
    root = Path(root)
    absolute = _absolute_root(root, allow_dir_symlinks=allow_dir_symlinks)
    pending = [absolute]
    found: list[Path] = []
    while pending:
        folder = pending.pop()
        groups: dict[str, list[tuple[os.DirEntry, os.stat_result]]] = {}
        for entry, info in scan_directory(folder, allow_dir_symlinks=allow_dir_symlinks):
            groups.setdefault(entry.name.casefold(), []).append((entry, info))
        for name in sorted(groups):
            rows = groups[name]
            selected = matches_name(name)
            is_subtree = recursive and any(
                stat.S_ISDIR(info.st_mode) or is_reparse(info) for _entry, info in rows
            )
            if selected or is_subtree:
                reject_collision(folder, [entry.name for entry, _info in rows])
            entry, info = rows[0]
            path = Path(entry.path)
            if recursive and is_reparse(info):
                # A link can hide an entire subtree. Its target is not consulted.
                raise ReparseError(f"{path}: symlink or reparse entry is not allowed")
            if selected:
                _require_file(path, info)
                found.append(root / path.relative_to(absolute))
            elif recursive and stat.S_ISDIR(info.st_mode):
                pending.append(path)
    return sorted(found, key=lambda path: path.as_posix().casefold())


def pc_resource_files(resource_root: Path) -> list[Path]:
    return matching_files(resource_root, lambda name: name.endswith("_res_pc.aya"))
