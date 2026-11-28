#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for fail-closed, case-insensitive installed-game discovery."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import install_discovery as discovery


class InstallDiscoveryTests(unittest.TestCase):
    def test_resolve_path_matches_case_insensitively_and_returns_none_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game"
            target = root / "DATA" / "Resources" / "WorldHeaders.DAT"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"ok")

            self.assertEqual(discovery.resolve_path(root, "data/resources/worldheaders.dat"), target.resolve())
            self.assertEqual(discovery.resolve_path(root, "data/resources", want_dir=True), target.parent.resolve())
            self.assertIsNone(discovery.resolve_path(root, "data/missing.dat"))
            self.assertIsNone(discovery.resolve_path(root, "missing/worldheaders.dat"))

    def test_resolve_path_rejects_invalid_relative_paths_and_parent_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game"
            (root / "data").mkdir(parents=True)
            for bad_rel in ("", "/", "data/", "/data", "data//x", ".", "data/.", "data/..", "data\\file"):
                with self.subTest(rel=bad_rel):
                    with self.assertRaises(discovery.DiscoveryError):
                        discovery.resolve_path(root, bad_rel)
            with self.assertRaisesRegex(discovery.DiscoveryError, "parent directory traversal"):
                discovery.resolve_path(root / "data" / ".." / "data", "x")

    def test_resolve_path_rejects_case_collisions_before_type_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            data = game / "data"
            data.mkdir(parents=True)
            real = data / "worldheaders.dat"
            real.write_bytes(b"real")
            outside = root / "outside.dat"
            outside.write_bytes(b"outside")

            # Colliding symlinked intermediate directory.
            (game / "DATA").symlink_to(data, target_is_directory=True)
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.resolve_path(game, "data/worldheaders.dat")
            (game / "DATA").unlink()

            # Colliding wrong-type intermediate entry (regular file named DATA).
            (game / "DATA").write_bytes(b"file")
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.resolve_path(game, "data", want_dir=True)
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.resolve_path(game, "data/worldheaders.dat")
            (game / "DATA").unlink()

            # Colliding symlinked leaf file.
            (data / "WORLDHEADERS.DAT").symlink_to(outside)
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.resolve_path(game, "data/worldheaders.dat")
            (data / "WORLDHEADERS.DAT").unlink()

            # Colliding directory leaf entry.
            (data / "WORLDHEADERS.DAT").mkdir()
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.resolve_path(game, "data/worldheaders.dat")
            (data / "WORLDHEADERS.DAT").rmdir()

    def test_resolve_path_distinguishes_reparse_errors_and_wrong_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            data = game / "data"
            data.mkdir(parents=True)
            outside = root / "outside.dat"
            outside.write_bytes(b"outside")
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()

            (data / "linked.dat").symlink_to(outside)
            with self.assertRaises(discovery.ReparseError):
                discovery.resolve_path(game, "data/linked.dat")

            (data / "linked_dir").symlink_to(outside_dir, target_is_directory=True)
            with self.assertRaises(discovery.ReparseError):
                discovery.resolve_path(game, "data/linked_dir", want_dir=True)
            with self.assertRaises(discovery.ReparseError):
                discovery.resolve_path(game, "data/linked_dir/missing.dat")

            # Wrong types raise DiscoveryError (not ReparseError).
            (data / "subdir").mkdir()
            with self.assertRaises(discovery.DiscoveryError) as caught_file:
                discovery.resolve_path(game, "data/subdir")
            self.assertNotIsInstance(caught_file.exception, discovery.ReparseError)
            (data / "plain.dat").write_bytes(b"x")
            with self.assertRaises(discovery.DiscoveryError) as caught_dir:
                discovery.resolve_path(game, "data/plain.dat", want_dir=True)
            self.assertNotIsInstance(caught_dir.exception, discovery.ReparseError)
            with self.assertRaises(discovery.DiscoveryError):
                discovery.resolve_path(game, "data/plain.dat/child")

            # Simulated Windows FILE_ATTRIBUTE_REPARSE_POINT (0x400) without S_ISLNK.
            fake_reparse = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x400)
            self.assertTrue(discovery.is_reparse(fake_reparse))  # type: ignore[arg-type]
            with patch.object(Path, "lstat", return_value=fake_reparse):
                with self.assertRaises(discovery.ReparseError):
                    discovery.resolve_path(game, "data", want_dir=True)

    def test_allow_dir_symlinks_permits_directory_links_but_refuses_file_links_and_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_game = root / "real_game"
            real_res = root / "real_res"
            (real_game / "data").mkdir(parents=True)
            real_res.mkdir()
            archive = real_res / "200_res_PC.aya"
            archive.write_bytes(b"aya")
            (real_game / "data" / "resources").symlink_to(real_res, target_is_directory=True)
            sym_game = root / "sym_game"
            sym_game.symlink_to(real_game, target_is_directory=True)

            with self.assertRaises(discovery.ReparseError):
                discovery.resolve_path(sym_game, "data/resources", want_dir=True)
            resolved = discovery.resolve_path(sym_game, "data/resources", want_dir=True, allow_dir_symlinks=True)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            files = discovery.matching_files(
                resolved, lambda name: name.endswith("_res_pc.aya"), allow_dir_symlinks=True,
            )
            self.assertEqual([p.name for p in files], ["200_res_PC.aya"])

            # Even with allow_dir_symlinks=True, symlinked archive files and collisions fail closed.
            (real_res / "201_res_PC.aya").symlink_to(archive)
            with self.assertRaises(discovery.ReparseError):
                discovery.matching_files(
                    resolved, lambda name: name.endswith("_res_pc.aya"), allow_dir_symlinks=True,
                )
            (real_res / "201_res_PC.aya").unlink()
            (real_res / "200_RES_PC.AYA").symlink_to(archive)
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.matching_files(
                    resolved, lambda name: name.endswith("_res_pc.aya"), allow_dir_symlinks=True,
                )

    def test_matching_files_flat_and_recursive_fail_closed_and_sort_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "scripts"
            (root / "level200").mkdir(parents=True)
            (root / "Level100").mkdir(parents=True)
            a = root / "Level100" / "Zeta.MSL"
            b = root / "level200" / "alpha.msl"
            a.write_text("a", encoding="utf-8")
            b.write_text("b", encoding="utf-8")
            (root / "notes.txt").write_text("ignored", encoding="utf-8")
            (root / "NOTES.TXT").write_text("ignored", encoding="utf-8")

            found = discovery.matching_files(root, lambda name: name.endswith(".msl"), recursive=True)
            self.assertEqual(found, [a, b])

            # Case-colliding subdirectories in recursive mode fail closed.
            (root / "LEVEL200").mkdir()
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.matching_files(root, lambda name: name.endswith(".msl"), recursive=True)
            (root / "LEVEL200").rmdir()

            # Subdirectory colliding with a regular file in recursive mode fails closed.
            (root / "LEVEL200").write_text("file", encoding="utf-8")
            with self.assertRaisesRegex(discovery.DiscoveryError, "ambiguous case-colliding"):
                discovery.matching_files(root, lambda name: name.endswith(".msl"), recursive=True)
            (root / "LEVEL200").unlink()

            # Any symlink (even non-matching or dangling) in recursive mode raises ReparseError.
            for link_name, target in (
                ("alias_dir", root / "level200"),
                ("alias.txt", root / "notes.txt"),
                ("dangling", root / "does-not-exist"),
            ):
                link = root / link_name
                link.symlink_to(target, target_is_directory=target.is_dir())
                try:
                    with self.subTest(link=link_name), self.assertRaises(discovery.ReparseError):
                        discovery.matching_files(root, lambda name: name.endswith(".msl"), recursive=True)
                finally:
                    link.unlink()

            # Directory matching the selected file predicate fails closed as non-regular.
            (root / "folder.msl").mkdir()
            with self.assertRaisesRegex(discovery.DiscoveryError, "expected a regular file"):
                discovery.matching_files(root, lambda name: name.endswith(".msl"), recursive=True)
            (root / "folder.msl").rmdir()

            # Non-matching symlink is ignored in flat mode, but matching symlink raises ReparseError.
            (root / "other.txt").symlink_to(root / "notes.txt")
            self.assertEqual(discovery.matching_files(root, lambda name: name.endswith(".msl")), [])
            (root / "linked.msl").symlink_to(a)
            with self.assertRaises(discovery.ReparseError):
                discovery.matching_files(root, lambda name: name.endswith(".msl"))

    def test_unreadable_and_unsearchable_directories_fail_closed(self) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX non-root chmod test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game"
            empty = root / "data" / "resources"
            nested = root / "data" / "MissionScripts" / "level100"
            empty.mkdir(parents=True)
            nested.mkdir(parents=True)

            for mode in (0o000, 0o400, 0o100):
                with self.subTest(dir="empty", mode=oct(mode)):
                    empty.chmod(mode)
                    try:
                        with self.assertRaises(discovery.DiscoveryError):
                            discovery.pc_resource_files(empty)
                        if mode in (0o000, 0o400):
                            with self.assertRaisesRegex(discovery.DiscoveryError, "cannot be searched"):
                                discovery.resolve_path(root, "data/resources", want_dir=True)
                    finally:
                        empty.chmod(0o700)

                with self.subTest(dir="nested", mode=oct(mode)):
                    nested.chmod(mode)
                    try:
                        with self.assertRaises(discovery.DiscoveryError):
                            discovery.matching_files(
                                root / "data" / "MissionScripts",
                                lambda name: name.endswith(".msl"),
                                recursive=True,
                            )
                    finally:
                        nested.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
