#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Tests for tools/safe_generated_output.py."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import safe_generated_output as output


class SafeGeneratedOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.dest = self.root / "output"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_posix_uses_dir_fd_by_default(self) -> None:
        if os.name == "nt":
            self.assertFalse(output._supports_dir_fd())
        else:
            self.assertTrue(output._supports_dir_fd())
            with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
                self.assertIsNotNone(secured._dirs[self.dest].fd)

    def test_atomic_writes_and_unlink(self) -> None:
        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            secured.atomic_write_text(self.dest / "a.txt", "one\n")
            secured.atomic_write_json(self.dest / "sub" / "b.json", {"ok": True})
            secured.atomic_write_bytes(self.dest / "c.bin", b"abc")
            secured.atomic_write_new_bytes(self.dest / "d.bin", b"xyz")
            secured.atomic_write_new_json(self.dest / "e.json", {"new": 1})
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_new_bytes(self.dest / "d.bin", b"overwrite")
            secured.unlink_published(self.dest / "c.bin")
        self.assertEqual("one\n", (self.dest / "a.txt").read_text(encoding="utf-8"))
        self.assertEqual({"ok": True}, json.loads((self.dest / "sub" / "b.json").read_text(encoding="utf-8")))
        self.assertFalse((self.dest / "c.bin").exists())
        self.assertEqual(b"xyz", (self.dest / "d.bin").read_bytes())

    def test_refuses_game_tree_case_variants(self) -> None:
        for exe_name, data_name in (("bea.exe", "DATA"), ("Bea.Exe", "Data"), ("BEA.EXE", "data")):
            with self.subTest(exe=exe_name, data=data_name):
                game = self.root / f"game-{exe_name}-{data_name}"
                (game / data_name).mkdir(parents=True)
                (game / exe_name).write_bytes(b"authored stand-in")
                with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "game tree"):
                    output.validate_disjoint_output_root(game / "exports")

    def test_refuses_overlap_traversal_and_unc(self) -> None:
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.validate_disjoint_output_root(self.source / "sub", [self.source])
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.validate_disjoint_output_root(self.root / ".." / "out")
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.validate_local_absolute_path(Path("\\\\server\\share\\out"), label="output root")

    def test_refuses_symlinked_root_destination_and_hardlink(self) -> None:
        link_root = self.root / "link-out"
        link_root.symlink_to(self.source)
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.SecuredOutputRoot(link_root)

        self.dest.mkdir()
        target = self.dest / "sym.txt"
        target.symlink_to(self.source)
        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(target, "bad")

        plain = self.source / "plain.txt"
        plain.write_text("orig", encoding="utf-8")
        hard = self.dest / "hard.txt"
        os.link(plain, hard)
        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(hard, "bad")
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.unlink_published(hard)
        self.assertEqual("orig", plain.read_text(encoding="utf-8"))

    def test_refuses_directory_swap_during_publish(self) -> None:
        original = self.source / "manifest.json"
        original.write_bytes(b"original source")
        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            held = self.root / "held-out"
            self.dest.rename(held)
            self.dest.symlink_to(self.source)
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(self.dest / "manifest.json", "{}")
        self.assertEqual(b"original source", original.read_bytes())

    def test_fdopen_failure_closes_descriptor_and_cleans_temp(self) -> None:
        opened: list[int] = []
        real_open = os.open

        def record_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            if args and isinstance(args[0], str) and ".tmp-" in args[0]:
                opened.append(fd)
            return fd

        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            with patch.object(os, "open", side_effect=record_open), \
                    patch.object(os, "fdopen", side_effect=OSError("fdopen failed")), \
                    self.assertRaisesRegex(OSError, "fdopen failed"):
                secured.atomic_write_text(self.dest / "catalog.json", "new")
        self.assertEqual(1, len(opened))
        with self.assertRaises(OSError):
            os.fstat(opened[0])
        self.assertEqual([], list(self.dest.glob(".*.tmp-*")))

    def test_multi_file_publication_preserves_source(self) -> None:
        payload = b"AUTH authored metadata fixture"
        (self.source / "01.vid").write_bytes(payload)
        manifest = {"summary": {"file_count": 1}, "files": [{"name": "01.vid", "sha256": hashlib.sha256(payload).hexdigest()}]}
        json_path = self.dest / "manifest.json"
        txt_path = self.dest / "manifest.txt"
        with output.SecuredOutputRoot(self.dest, protected_sources=[self.source]) as secured:
            secured.atomic_write_text(json_path, json.dumps(manifest))
            secured.atomic_write_text(txt_path, "01.vid\n")
        self.assertEqual(1, json.loads(json_path.read_text())["summary"]["file_count"])
        self.assertEqual(payload, (self.source / "01.vid").read_bytes())

    def test_windows_non_dir_fd_fallback_avoids_dir_fd_and_keeps_guards(self) -> None:
        src_file = self.source / "input.bin"
        src_file.write_bytes(b"source bytes")

        def forbid_dir_fd(fn):
            def wrapper(*args, **kwargs):
                for bad in ("dir_fd", "src_dir_fd", "dst_dir_fd"):
                    if bad in kwargs and kwargs[bad] is not None:
                        raise NotImplementedError(f"{bad} unavailable on Windows")
                return fn(*args, **kwargs)
            return wrapper

        with (
            patch.object(output, "_supports_dir_fd", return_value=False),
            patch.object(os, "open", side_effect=forbid_dir_fd(os.open)),
            patch.object(os, "mkdir", side_effect=forbid_dir_fd(os.mkdir)),
            patch.object(os, "stat", side_effect=forbid_dir_fd(os.stat)),
            patch.object(os, "unlink", side_effect=forbid_dir_fd(os.unlink)),
            patch.object(os, "replace", side_effect=forbid_dir_fd(os.replace)),
            patch.object(os, "link", side_effect=forbid_dir_fd(os.link)),
        ):
            with output.SecuredOutputRoot(self.dest, protected_sources=[self.source, src_file]) as secured:
                secured.atomic_write_text(self.dest / "a.txt", "win-ok\n")
                secured.atomic_write_json(self.dest / "sub" / "b.json", {"win": True})
                secured.atomic_write_new_bytes(self.dest / "c.bin", b"fresh")
                with self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.atomic_write_new_bytes(self.dest / "c.bin", b"overwrite")
                secured.unlink_published(self.dest / "a.txt")

                # Symlink and hardlink destinations remain refused in fallback mode.
                sym = self.dest / "sym.txt"
                sym.symlink_to(src_file)
                with self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.atomic_write_text(sym, "bad")
                hard = self.dest / "hard.txt"
                os.link(src_file, hard)
                with self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.atomic_write_text(hard, "bad")
                with self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.unlink_published(hard)

                # Directory swap during publish remains refused in fallback mode.
                held = self.root / "held-win-out"
                self.dest.rename(held)
                self.dest.symlink_to(self.source)
                with self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.atomic_write_text(self.dest / "input.bin", "clobber")

            self.assertEqual(b"source bytes", src_file.read_bytes())
            self.assertEqual(b"fresh", (held / "c.bin").read_bytes())


if __name__ == "__main__":
    unittest.main()
