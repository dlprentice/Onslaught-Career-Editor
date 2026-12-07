#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Descriptor-anchored, atomic generated-output writer for onslaught-toolkit.

Protects user game installations and source inputs from overwrite or symlink
redirection while writing generated catalogues, inventories, previews, or
staged mods. All directory traversal on POSIX uses O_DIRECTORY | O_NOFOLLOW
directory file descriptors and atomic temp-file publication; on Windows or
platforms without dir_fd support, it falls back to lstat/identity-verified
non-dir_fd operations while keeping symlink, reparse-point, hardlink,
directory-swap, traversal, and game-tree protections intact.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path
from typing import IO, Iterator, Sequence


class UnsafeGeneratedOutputError(RuntimeError):
    """Raised when a generated-output root or write target is unsafe."""


_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
_FILE_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)


_DIR_FD_SUPPORTED = (
    os.name != "nt"
    and os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
    and os.link in os.supports_dir_fd
)


def _supports_dir_fd() -> bool:
    return _DIR_FD_SUPPORTED


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_norm(path), _norm(root)]) == _norm(root)
    except ValueError:
        return False


def _is_symlink_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _validate_component_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise UnsafeGeneratedOutputError(f"unsafe path component: {name!r}")


def validate_local_absolute_path(path: Path, *, label: str) -> Path:
    raw = str(path)
    if not raw:
        raise UnsafeGeneratedOutputError(f"{label} must be a non-empty path")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise UnsafeGeneratedOutputError(f"refusing UNC or network {label} path: {path}")
    if ".." in Path(raw).parts:
        raise UnsafeGeneratedOutputError(f"refusing parent directory traversal in {label}: {path}")
    absolute = Path(os.path.abspath(raw))
    if not absolute.is_absolute():
        raise UnsafeGeneratedOutputError(f"{label} must be absolute: {path}")
    return absolute


def _check_no_symlinks_in_prefix(path: Path, *, label: str) -> Path:
    absolute = validate_local_absolute_path(path, label=label)
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        _validate_component_name(part)
        current /= part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise UnsafeGeneratedOutputError(f"cannot inspect {label} {current}: {exc}") from exc
        if _is_symlink_or_reparse(info):
            raise UnsafeGeneratedOutputError(f"refusing symlink or reparse point in {label}: {current}")
    return absolute


def _is_game_tree_root(directory: Path) -> bool:
    try:
        names = {entry.name.casefold() for entry in os.scandir(directory)}
    except OSError:
        return False
    return "bea.exe" in names and "data" in names


def validate_disjoint_output_root(
    output_root: Path,
    protected_sources: Sequence[Path] = (),
) -> Path:
    """Refuse symlinks, traversal, game installations, and overlaps with protected sources."""
    out = _check_no_symlinks_in_prefix(output_root, label="output root")
    for ancestor in (out, *out.parents):
        if ancestor.exists() and _is_game_tree_root(ancestor):
            raise UnsafeGeneratedOutputError(
                f"refusing output root inside a game tree: {out} (game root: {ancestor})"
            )
    for source in protected_sources:
        src = _check_no_symlinks_in_prefix(source, label="protected source")
        if _is_within(out, src) or _is_within(src, out):
            raise UnsafeGeneratedOutputError(
                f"refusing output root overlapping protected source: {out} vs {src}"
            )
    return out


def _open_dir_chain(path: Path, *, create: bool = False) -> list[tuple[Path, int, tuple[int, int]]]:
    absolute = validate_local_absolute_path(path, label="directory")
    parts = absolute.parts
    chain: list[tuple[Path, int, tuple[int, int]]] = []
    try:
        root_path = Path(parts[0])
        cur_fd = os.open(parts[0], _DIR_FLAGS)
        st = os.fstat(cur_fd)
        chain.append((root_path, cur_fd, (st.st_dev, st.st_ino)))
        cur_path = root_path
        for comp in parts[1:]:
            _validate_component_name(comp)
            cur_path = cur_path / comp
            try:
                child_fd = os.open(comp, _DIR_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(comp, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                child_fd = os.open(comp, _DIR_FLAGS, dir_fd=cur_fd)
            st = os.fstat(child_fd)
            if not stat.S_ISDIR(st.st_mode):
                os.close(child_fd)
                raise UnsafeGeneratedOutputError(f"not a directory: {cur_path}")
            chain.append((cur_path, child_fd, (st.st_dev, st.st_ino)))
            cur_fd = child_fd
        return chain
    except UnsafeGeneratedOutputError:
        for _, fd, _ in reversed(chain):
            os.close(fd)
        raise
    except OSError as exc:
        for _, fd, _ in reversed(chain):
            os.close(fd)
        raise UnsafeGeneratedOutputError(f"cannot open directory {path}: {exc}") from exc


def _open_dir_chain_no_dir_fd(path: Path, *, create: bool = False) -> list[tuple[Path, tuple[int, int]]]:
    absolute = validate_local_absolute_path(path, label="directory")
    parts = absolute.parts
    chain: list[tuple[Path, tuple[int, int]]] = []
    try:
        root_path = Path(parts[0])
        st = os.lstat(root_path)
        if _is_symlink_or_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise UnsafeGeneratedOutputError(f"not a safe directory: {root_path}")
        chain.append((root_path, (st.st_dev, st.st_ino)))
        cur_path = root_path
        for comp in parts[1:]:
            _validate_component_name(comp)
            cur_path = cur_path / comp
            try:
                st = os.lstat(cur_path)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(cur_path, 0o755)
                except FileExistsError:
                    pass
                st = os.lstat(cur_path)
            if _is_symlink_or_reparse(st):
                raise UnsafeGeneratedOutputError(f"refusing symlink or reparse point in directory: {cur_path}")
            if not stat.S_ISDIR(st.st_mode):
                raise UnsafeGeneratedOutputError(f"not a directory: {cur_path}")
            chain.append((cur_path, (st.st_dev, st.st_ino)))
        return chain
    except UnsafeGeneratedOutputError:
        raise
    except OSError as exc:
        raise UnsafeGeneratedOutputError(f"cannot open directory {path}: {exc}") from exc


class _HeldDirectory:
    """Holds open directory descriptors (or verified path identities on Windows) along a path."""

    def __init__(self, path: Path, *, create: bool = False) -> None:
        self.path = validate_local_absolute_path(path, label="directory")
        self._use_dir_fd = _supports_dir_fd()
        if self._use_dir_fd:
            self._chain = _open_dir_chain(self.path, create=create)
            self._path_chain: list[tuple[Path, tuple[int, int]]] = []
        else:
            self._chain = []
            self._path_chain = _open_dir_chain_no_dir_fd(self.path, create=create)

    @property
    def fd(self) -> int | None:
        if not self._chain:
            return None
        return self._chain[-1][1]

    @property
    def identity(self) -> tuple[int, int]:
        if self._chain:
            return self._chain[-1][2]
        return self._path_chain[-1][1]

    def verify(self) -> None:
        if self._use_dir_fd:
            for index in range(1, len(self._chain)):
                parent_fd = self._chain[index - 1][1]
                child_path, _, expected = self._chain[index]
                try:
                    st = os.stat(child_path.name, dir_fd=parent_fd, follow_symlinks=False)
                except OSError as exc:
                    raise UnsafeGeneratedOutputError(f"directory binding lost for {child_path}: {exc}") from exc
                if _is_symlink_or_reparse(st) or not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != expected:
                    raise UnsafeGeneratedOutputError(f"directory redirected or replaced: {child_path}")
        else:
            for child_path, expected in self._path_chain[1:]:
                try:
                    st = os.lstat(child_path)
                except OSError as exc:
                    raise UnsafeGeneratedOutputError(f"directory binding lost for {child_path}: {exc}") from exc
                if _is_symlink_or_reparse(st) or not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != expected:
                    raise UnsafeGeneratedOutputError(f"directory redirected or replaced: {child_path}")

    def close(self) -> None:
        while self._chain:
            _, fd, _ = self._chain.pop()
            try:
                os.close(fd)
            except OSError:
                pass
        self._path_chain.clear()


class _HeldFile:
    """Holds a read-only descriptor to a protected source file to detect swaps."""

    def __init__(self, path: Path) -> None:
        self.path = validate_local_absolute_path(path, label="protected source")
        self._parent = _HeldDirectory(self.path.parent, create=False)
        self.fd = -1
        try:
            if self._parent.fd is not None:
                self.fd = os.open(self.path.name, _FILE_READ_FLAGS, dir_fd=self._parent.fd)
                st = os.fstat(self.fd)
                if not stat.S_ISREG(st.st_mode):
                    os.close(self.fd)
                    self.fd = -1
                    raise UnsafeGeneratedOutputError(f"protected source is not a regular file: {self.path}")
                self.identity = (st.st_dev, st.st_ino)
            else:
                lst = os.lstat(self.path)
                if _is_symlink_or_reparse(lst) or not stat.S_ISREG(lst.st_mode):
                    raise UnsafeGeneratedOutputError(f"protected source is not a regular file: {self.path}")
                self.fd = os.open(os.fspath(self.path), _FILE_READ_FLAGS)
                st = os.fstat(self.fd)
                if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
                    os.close(self.fd)
                    self.fd = -1
                    raise UnsafeGeneratedOutputError(f"protected source changed while opening: {self.path}")
                self.identity = (st.st_dev, st.st_ino)
        except UnsafeGeneratedOutputError:
            self._parent.close()
            raise
        except OSError as exc:
            self._parent.close()
            raise UnsafeGeneratedOutputError(f"cannot hold protected source {self.path}: {exc}") from exc

    def verify(self) -> None:
        self._parent.verify()
        try:
            if self._parent.fd is not None:
                st = os.stat(self.path.name, dir_fd=self._parent.fd, follow_symlinks=False)
            else:
                st = os.lstat(self.path)
        except OSError as exc:
            raise UnsafeGeneratedOutputError(f"protected source binding lost for {self.path}: {exc}") from exc
        if _is_symlink_or_reparse(st) or (st.st_dev, st.st_ino) != self.identity:
            raise UnsafeGeneratedOutputError(f"protected source redirected: {self.path}")

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
        self._parent.close()


class SecuredOutputRoot:
    """Context manager pinning an output root and publishing files atomically beneath it."""

    def __init__(self, root: Path, *, protected_sources: Sequence[Path] = ()) -> None:
        self.root = validate_disjoint_output_root(root, protected_sources)
        self._protected_paths = [validate_local_absolute_path(p, label="protected source") for p in protected_sources]
        self._held_sources: list[_HeldDirectory | _HeldFile] = []
        self._dirs: dict[Path, _HeldDirectory] = {}
        self._open = False

    def __enter__(self) -> "SecuredOutputRoot":
        try:
            for src in self._protected_paths:
                if src.is_dir():
                    self._held_sources.append(_HeldDirectory(src, create=False))
                elif src.exists():
                    self._held_sources.append(_HeldFile(src))
            root_dir = _HeldDirectory(self.root, create=True)
            self._dirs[self.root] = root_dir
            self._open = True
            self._verify_all()
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        self._open = False
        for held in self._dirs.values():
            held.close()
        self._dirs.clear()
        for held in self._held_sources:
            held.close()
        self._held_sources.clear()

    def _assert_open(self) -> None:
        if not self._open:
            raise UnsafeGeneratedOutputError("SecuredOutputRoot is closed")

    def _verify_all(self) -> None:
        for held in self._held_sources:
            held.verify()
        for held in self._dirs.values():
            held.verify()
        validate_disjoint_output_root(self.root, self._protected_paths)

    def _assert_under_root(self, path: Path) -> Path:
        self._assert_open()
        target = validate_local_absolute_path(path, label="output path")
        if not _is_within(target, self.root):
            raise UnsafeGeneratedOutputError(f"path escapes output root {self.root}: {target}")
        return target

    def ensure_directory(self, path: Path) -> Path:
        target = self._assert_under_root(path)
        self._verify_all()
        if target not in self._dirs:
            self._dirs[target] = _HeldDirectory(target, create=True)
        else:
            self._dirs[target].verify()
        return target

    def refresh_tree(self) -> None:
        self._assert_open()
        self._verify_all()

    def destination(self, path: Path) -> Path:
        target = self._assert_under_root(path)
        self._verify_all()
        return target

    def _parent_dir(self, path: Path) -> tuple[Path, _HeldDirectory]:
        target = self._assert_under_root(path)
        if target == self.root:
            raise UnsafeGeneratedOutputError(f"file destination cannot be the output root itself: {target}")
        _validate_component_name(target.name)
        parent = self.ensure_directory(target.parent)
        return target, self._dirs[parent]

    def _check_existing_target(self, parent: _HeldDirectory, name: str, *, replace_existing: bool) -> None:
        try:
            if parent.fd is not None:
                st = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
            else:
                st = os.lstat(parent.path / name)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise UnsafeGeneratedOutputError(f"cannot inspect destination {name}: {exc}") from exc
        if _is_symlink_or_reparse(st):
            raise UnsafeGeneratedOutputError(f"refusing symlink destination: {name}")
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeGeneratedOutputError(f"refusing non-regular destination: {name}")
        if st.st_nlink > 1:
            raise UnsafeGeneratedOutputError(f"refusing hard-linked destination: {name}")
        if not replace_existing:
            raise UnsafeGeneratedOutputError(f"refusing to overwrite existing destination: {name}")

    def unlink_published(self, path: Path) -> None:
        target, parent = self._parent_dir(path)
        self._verify_all()
        try:
            if parent.fd is not None:
                st = os.stat(target.name, dir_fd=parent.fd, follow_symlinks=False)
            else:
                st = os.lstat(target)
        except FileNotFoundError:
            return
        if _is_symlink_or_reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise UnsafeGeneratedOutputError(f"refusing to unlink unsafe destination: {target}")
        if parent.fd is not None:
            os.unlink(target.name, dir_fd=parent.fd)
        else:
            os.unlink(target)

    @contextlib.contextmanager
    def _atomic_writer(self, path: Path, *, binary: bool, replace_existing: bool = True) -> Iterator[IO]:
        target, parent = self._parent_dir(path)
        self._verify_all()
        self._check_existing_target(parent, target.name, replace_existing=replace_existing)
        temp_name = f".{target.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
        temp_path = parent.path / temp_name
        if parent.fd is not None:
            fd = os.open(temp_name, _FILE_CREATE_FLAGS, 0o644, dir_fd=parent.fd)
        else:
            fd = os.open(os.fspath(temp_path), _FILE_CREATE_FLAGS, 0o644)
        published = False
        try:
            mode = "wb" if binary else "w"
            kwargs = {} if binary else {"encoding": "utf-8", "newline": "\n"}
            try:
                handle = os.fdopen(fd, mode, **kwargs)
            except BaseException:
                os.close(fd)
                raise
            with handle:
                yield handle
                handle.flush()
            self._verify_all()
            self._check_existing_target(parent, target.name, replace_existing=replace_existing)
            if parent.fd is not None:
                if replace_existing:
                    os.replace(temp_name, target.name, src_dir_fd=parent.fd, dst_dir_fd=parent.fd)
                else:
                    try:
                        os.link(temp_name, target.name, src_dir_fd=parent.fd, dst_dir_fd=parent.fd)
                    except FileExistsError as exc:
                        raise UnsafeGeneratedOutputError(
                            f"refusing to overwrite existing destination: {target}"
                        ) from exc
                    os.unlink(temp_name, dir_fd=parent.fd)
            else:
                if replace_existing:
                    os.replace(temp_path, target)
                else:
                    try:
                        os.link(temp_path, target)
                    except FileExistsError as exc:
                        raise UnsafeGeneratedOutputError(
                            f"refusing to overwrite existing destination: {target}"
                        ) from exc
                    os.unlink(temp_path)
            published = True
        finally:
            if not published:
                try:
                    if parent.fd is not None:
                        os.unlink(temp_name, dir_fd=parent.fd)
                    else:
                        os.unlink(temp_path)
                except OSError:
                    pass

    @contextlib.contextmanager
    def atomic_text_writer(self, path: Path, *, replace_existing: bool = True) -> Iterator[IO[str]]:
        with self._atomic_writer(path, binary=False, replace_existing=replace_existing) as handle:
            yield handle

    @contextlib.contextmanager
    def atomic_binary_writer(self, path: Path, *, replace_existing: bool = True) -> Iterator[IO[bytes]]:
        with self._atomic_writer(path, binary=True, replace_existing=replace_existing) as handle:
            yield handle

    def atomic_write_text(self, path: Path, text: str) -> None:
        with self.atomic_text_writer(path) as handle:
            handle.write(text)

    def atomic_write_bytes(self, path: Path, payload: bytes) -> None:
        with self.atomic_binary_writer(path) as handle:
            handle.write(payload)

    def atomic_write_new_bytes(self, path: Path, payload: bytes) -> None:
        with self.atomic_binary_writer(path, replace_existing=False) as handle:
            handle.write(payload)

    def atomic_write_json(self, path: Path, payload: object) -> None:
        self.atomic_write_text(path, json.dumps(payload, indent=2) + "\n")

    def atomic_write_new_json(self, path: Path, payload: object) -> None:
        with self.atomic_text_writer(path, replace_existing=False) as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "source"
        source.mkdir()
        (source / "input.txt").write_text("keep", encoding="utf-8")
        out = root / "out"
        with SecuredOutputRoot(out, protected_sources=[source]) as secured:
            secured.atomic_write_text(out / "hello.txt", "world\n")
            secured.atomic_write_new_bytes(out / "bin.dat", b"1234")
            try:
                secured.atomic_write_new_bytes(out / "bin.dat", b"5678")
            except UnsafeGeneratedOutputError:
                pass
            else:
                raise AssertionError("overwrite was not refused for atomic_write_new_bytes")
        assert (out / "hello.txt").read_text(encoding="utf-8") == "world\n"
        assert (out / "bin.dat").read_bytes() == b"1234"
        game = root / "game"
        (game / "DATA").mkdir(parents=True)
        (game / "BEA.EXE").write_bytes(b"stand-in")
        try:
            validate_disjoint_output_root(game / "exports")
        except UnsafeGeneratedOutputError:
            pass
        else:
            raise AssertionError("game tree output root was not refused")
    print("safe_generated_output self-test: PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe generated-output writer self-test.")
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args(argv)
    return run_self_test()


if __name__ == "__main__":
    raise SystemExit(main())
