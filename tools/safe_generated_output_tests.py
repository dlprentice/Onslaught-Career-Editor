#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Authored POSIX descriptor-relative publication controls; no game inputs or native Windows claims."""
from pathlib import Path
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import safe_generated_output as output


@unittest.skipIf(os.name == "nt", "POSIX descriptor-relative publication controls")
class DescriptorPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "sources"
        self.source.mkdir()
        self.original = self.source / "catalog.json"
        self.original.write_bytes(b"original source")
        self.destination_root = self.root / "output"

    def swap(self):
        held = self.root / "held-output"
        self.destination_root.rename(held)
        self.destination_root.symlink_to(self.source, target_is_directory=True)
        return held

    def test_text_and_binary_successful_replacements_are_complete(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            destination = self.destination_root / "catalog.json"
            secured.atomic_write_text(destination, "first\n")
            secured.atomic_write_bytes(destination, b"second\0payload")
            self.assertEqual(b"second\0payload", destination.read_bytes())
            self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_new_json_preserves_existing_destination_and_cleans_its_temporary(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            destination = self.destination_root / "catalog.json"
            secured.atomic_write_new_json(destination, {"first": True})
            first = destination.read_bytes()
            with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "already exists"):
                secured.atomic_write_new_json(destination, {"replacement": True})
            self.assertEqual(first, destination.read_bytes())
            self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_new_binary_preserves_existing_destination(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            destination = self.destination_root / "world.wrd"
            secured.atomic_write_new_bytes(destination, b"first\0payload")
            with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "already exists"):
                secured.atomic_write_new_bytes(destination, b"replacement")
            self.assertEqual(b"first\0payload", destination.read_bytes())
            self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_new_json_refuses_file_moved_into_destination_at_atomic_publish(self):
        destination = self.destination_root / "catalog.json"
        before = self.original.stat()
        rename = output._posix_rename_no_replace
        def move_original(directory_fd, source_name, destination_name):
            self.assertEqual("catalog.json", destination_name)
            os.rename(self.original, destination)
            return rename(directory_fd, source_name, destination_name)
        with output.SecuredOutputRoot(self.destination_root) as secured, \
                patch.object(output, "_posix_rename_no_replace", side_effect=move_original), \
                self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "already exists"):
            secured.atomic_write_new_json(destination, {"metadata": True})
        self.assertEqual(b"original source", destination.read_bytes())
        self.assertEqual((before.st_dev, before.st_ino), (destination.stat().st_dev, destination.stat().st_ino))
        self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_new_json_fails_closed_without_atomic_no_replace_support(self):
        with output.SecuredOutputRoot(self.destination_root) as secured, \
                patch.object(output.ctypes, "CDLL", side_effect=OSError("missing primitive")), \
                self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "no-replace publication unavailable"):
            secured.atomic_write_new_json(self.destination_root / "catalog.json", {"metadata": True})
        self.assertFalse((self.destination_root / "catalog.json").exists())
        self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_cached_output_parent_rename_and_symlink_refuses_before_creation(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            held = self.swap()
            for binary in (False, True):
                with self.subTest(binary=binary), self.assertRaises(output.UnsafeGeneratedOutputError):
                    if binary:
                        secured.atomic_write_bytes(self.destination_root / "catalog.json", b"new")
                    else:
                        secured.atomic_write_text(self.destination_root / "catalog.json", "new")
            self.assertEqual([], list(held.iterdir()))
            self.assertEqual(b"original source", self.original.read_bytes())

    def test_rename_during_writer_never_redirects_write_or_cleanup(self):
        for binary in (False, True):
            with self.subTest(binary=binary):
                root = self.root / ("binary" if binary else "text")
                root.mkdir()
                destination = root / "catalog.json"
                with output.SecuredOutputRoot(root) as secured:
                    writer = secured.atomic_binary_writer(destination) if binary else secured.atomic_text_writer(destination)
                    with self.assertRaises(output.UnsafeGeneratedOutputError):
                        with writer as stream:
                            stream.write(b"candidate" if binary else "candidate")
                            temporary = next(root.glob(".catalog.json.tmp-*"))
                            held = self.root / (root.name + "-held")
                            root.rename(held)
                            root.symlink_to(self.source, target_is_directory=True)
                            trap = self.source / temporary.name
                            trap.write_bytes(b"unrelated source-side temporary")
                    self.assertEqual(b"original source", self.original.read_bytes())
                    self.assertEqual(b"unrelated source-side temporary", trap.read_bytes())
                    self.assertEqual([], list(held.glob(".catalog.json.tmp-*")))

    def test_last_moment_directory_swap_cannot_redirect_replace(self):
        replace = os.replace
        with output.SecuredOutputRoot(self.destination_root) as secured:
            def swapping_replace(source, destination, **kwargs):
                self.assertEqual(self.destination_root / "catalog.json", secured.root / destination)
                self.assertIsInstance(kwargs.get("src_dir_fd"), int)
                self.assertEqual(kwargs["src_dir_fd"], kwargs.get("dst_dir_fd"))
                self.swap()
                return replace(source, destination, **kwargs)
            with patch.object(output.os, "replace", side_effect=swapping_replace), \
                    self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(self.destination_root / "catalog.json", "generated only in held output")
        self.assertEqual(b"original source", self.original.read_bytes())
        self.assertEqual("generated only in held output", (self.root / "held-output/catalog.json").read_text())

    def test_documented_limit_a_directory_moved_into_a_protected_tree_still_receives_the_inflight_file(self):
        # tools/README.md states this limit for every writer: the helper detects a moved held directory but does not lock it.
        # A directory renamed while a file is being published receives that file, here inside the protected tree; the writer
        # then refuses, and later writes are refused before anything is created. If the helper ever prevents this, update the README.
        game = self.root / "game"
        (game / "data").mkdir(parents=True)
        (game / "BEA.exe").write_bytes(b"authored stand-in")
        moved = game / "data" / "moved-output"
        replace = os.replace
        with output.SecuredOutputRoot(self.destination_root, protected_sources=[game]) as secured:
            def moving_replace(source, destination, **kwargs):
                self.destination_root.rename(moved)           # another process moves the output into the game folder
                return replace(source, destination, **kwargs)
            with patch.object(output.os, "replace", side_effect=moving_replace), \
                    self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "no longer named|changed identity"):
                secured.atomic_write_text(self.destination_root / "catalog.json", "generated while the directory was moved")
            self.assertEqual("generated while the directory was moved", (moved / "catalog.json").read_text())
            before = sorted(p.name for p in moved.iterdir())
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(self.destination_root / "later.json", "after the move")
            self.assertEqual(before, sorted(p.name for p in moved.iterdir()))      # the later write created nothing
        self.assertEqual(b"original source", self.original.read_bytes())

    def test_new_nested_directory_uses_held_parent_after_path_swap(self):
        mkdir = os.mkdir
        with output.SecuredOutputRoot(self.destination_root) as secured:
            def swapping_mkdir(name, *args, **kwargs):
                if name == "nested":
                    self.assertIsInstance(kwargs.get("dir_fd"), int)
                    self.swap()
                return mkdir(name, *args, **kwargs)
            with patch.object(output.os, "mkdir", side_effect=swapping_mkdir), \
                    self.assertRaises(output.UnsafeGeneratedOutputError):
                secured.atomic_write_text(self.destination_root / "nested/catalog.json", "new")
        self.assertFalse((self.source / "nested").exists())
        self.assertEqual(b"original source", self.original.read_bytes())

    def test_symlink_and_hardlink_destinations_remain_refused(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            for name, link in (("symbolic.json", os.symlink), ("hard.json", os.link)):
                destination = self.destination_root / name
                link(self.original, destination)
                with self.subTest(name=name), self.assertRaises(output.UnsafeGeneratedOutputError):
                    secured.atomic_write_bytes(destination, b"new")
        self.assertEqual(b"original source", self.original.read_bytes())

    def test_replaced_temporary_is_not_published_or_deleted_as_our_file(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            with self.assertRaises(output.UnsafeGeneratedOutputError):
                with secured.atomic_binary_writer(self.destination_root / "catalog.json") as stream:
                    stream.write(b"our private candidate")
                    temporary = next(self.destination_root.glob(".catalog.json.tmp-*"))
                    temporary.unlink()
                    os.link(self.original, temporary)
            self.assertEqual(b"original source", self.original.read_bytes())
            self.assertEqual(b"original source", temporary.read_bytes())
            self.assertFalse((self.destination_root / "catalog.json").exists())

    def test_writer_exception_preserves_destination_and_cleans_only_owned_temporary(self):
        with output.SecuredOutputRoot(self.destination_root) as secured:
            destination = self.destination_root / "catalog.json"
            destination.write_bytes(b"earlier generated result")
            with self.assertRaisesRegex(RuntimeError, "injected"):
                with secured.atomic_binary_writer(destination) as stream:
                    stream.write(b"partial")
                    raise RuntimeError("injected")
            self.assertEqual(b"earlier generated result", destination.read_bytes())
            self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_fdopen_setup_failure_closes_descriptor_and_removes_owned_temporary(self):
        native_open = os.open
        descriptors = []
        def record_open(name, flags, *args, **kwargs):
            fd = native_open(name, flags, *args, **kwargs)
            if flags & os.O_CREAT:
                descriptors.append(fd)
            return fd
        with output.SecuredOutputRoot(self.destination_root) as secured:
            with patch.object(output.os, "open", side_effect=record_open), \
                    patch.object(output.os, "fdopen", side_effect=OSError("injected fdopen setup")), \
                    self.assertRaisesRegex(OSError, "fdopen setup"):
                secured.atomic_write_text(self.destination_root / "catalog.json", "new")
            self.assertEqual(1, len(descriptors))
            with self.assertRaises(OSError):
                os.fstat(descriptors[0])
            self.assertEqual([], list(self.destination_root.glob(".*.tmp-*")))

    def test_actual_video_manifest_caller_still_publishes_complete_outputs(self):
        import export_video_manifest as video
        payload = b"AUTH authored video metadata fixture"
        (self.source / "01.vid").write_bytes(payload)
        paths = video.write_manifest_outputs(self.source, self.destination_root)
        manifest = json.loads(paths[0].read_text())
        self.assertEqual(1, manifest["summary"]["file_count"])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), manifest["files"][0]["sha256"])
        self.assertIn("01.vid", paths[1].read_text())
        self.assertEqual(payload, (self.source / "01.vid").read_bytes())

    def test_actual_video_manifest_caller_refuses_redirect_after_source_read(self):
        import export_video_manifest as video
        (self.source / "01.vid").write_bytes(b"AUTH authored fixture")
        original = self.source / "manifest.json"
        original.write_bytes(b"original manifest-shaped source")
        build = video.build_manifest
        def swap(*args, **kwargs):
            result = build(*args, **kwargs)
            self.swap()
            return result
        with patch.object(video, "build_manifest", side_effect=swap), \
                self.assertRaises(output.UnsafeGeneratedOutputError):
            video.write_manifest_outputs(self.source, self.destination_root)
        self.assertEqual(b"original manifest-shaped source", original.read_bytes())

    def test_case_variant_game_tree_is_rejected_on_case_sensitive_filesystems(self):
        for exe_name, data_name in (("bea.exe", "DATA"), ("Bea.Exe", "Data"), ("BEA.EXE", "data")):
            with self.subTest(exe=exe_name, data=data_name):
                game = self.root / f"game-{exe_name}-{data_name}"
                (game / data_name).mkdir(parents=True)
                (game / exe_name).write_bytes(b"authored stand-in")
                target = game / "exports"
                with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "game tree"):
                    output.SecuredOutputRoot(target, protected_sources=())
                self.assertFalse(target.exists())

    def test_dangling_symlink_and_symlink_loop_raise_unsafe_output_error(self):
        dangling = self.root / "dangling"
        dangling.symlink_to(self.root / "missing-target")
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.SecuredOutputRoot(dangling / "out")

        loop_a = self.root / "loop-a"
        loop_b = self.root / "loop-b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.SecuredOutputRoot(loop_a / "out")

    def test_protected_source_rejects_fifo_and_symlinked_ancestor(self):
        fifo = self.source / "pipe"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "regular file or directory"):
            output.SecuredOutputRoot(self.destination_root, protected_sources=(fifo,))
        self.assertFalse(self.destination_root.exists())

        linked_dir = self.root / "linked-sources"
        linked_dir.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(output.UnsafeGeneratedOutputError):
            output.SecuredOutputRoot(self.destination_root, protected_sources=(linked_dir / "catalog.json",))
        self.assertFalse(self.destination_root.exists())

    def test_held_file_uses_nonblock_checks_regular_and_closes_fd_on_stat_error(self):
        fifo = self.source / "pipe-held"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "not a regular file"):
            output._HeldFile(fifo)

        opened_fds: list[int] = []
        real_open = os.open

        def tracking_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened_fds.append(fd)
            return fd

        with patch.object(output.os, "open", side_effect=tracking_open), \
                patch.object(output.os, "fstat", side_effect=OSError("injected fstat failure")), \
                self.assertRaises(output.UnsafeGeneratedOutputError):
            output._HeldFile(self.original)
        self.assertEqual(1, len(opened_fds))
        with self.assertRaises(OSError):
            os.fstat(opened_fds[0])

    def test_windows_held_handles_reject_reparse_unc_and_junction_targets(self):
        class _FakeKernel32:
            def __init__(self):
                self.closed: list[int] = []

                def _create_file(*_args):
                    return 42

                def _close_handle(handle):
                    self.closed.append(handle.value)
                    return 1

                self.CreateFileW = _create_file
                self.CloseHandle = _close_handle

        fake_kernel = _FakeKernel32()
        dir_info = output._ByHandleFileInformation(FileAttributes=output._FILE_ATTRIBUTE_DIRECTORY)
        reparse_dir_info = output._ByHandleFileInformation(
            FileAttributes=output._FILE_ATTRIBUTE_DIRECTORY | output._FILE_ATTRIBUTE_REPARSE_POINT
        )
        file_info = output._ByHandleFileInformation(FileAttributes=0x80)
        reparse_file_info = output._ByHandleFileInformation(FileAttributes=output._FILE_ATTRIBUTE_REPARSE_POINT)

        # (1) Reparse point attribute on opened handle is rejected and closed
        with patch.object(output.ctypes, "WinDLL", return_value=fake_kernel, create=True), \
                patch.object(output, "_windows_handle_info", return_value=reparse_dir_info):
            held = object.__new__(output._HeldDirectory)
            held.path = self.destination_root
            held._handle = None
            held._sentinel_handle = None
            held._fd = None
            with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "reparse"):
                held._open_windows(guard_mutation=False)
            self.assertEqual([42], fake_kernel.closed)

        # (2) Junction/SUBST mismatch against lexical path (not .resolve()) is rejected
        fake_kernel.closed.clear()
        with patch.object(output.ctypes, "WinDLL", return_value=fake_kernel, create=True), \
                patch.object(output, "_windows_handle_info", return_value=dir_info), \
                patch.object(output, "_windows_final_handle_path", return_value=self.source):
            held = object.__new__(output._HeldDirectory)
            held.path = self.destination_root
            held._handle = None
            held._sentinel_handle = None
            held._fd = None
            with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "unexpected"):
                held._open_windows(guard_mutation=False)
            self.assertEqual([42], fake_kernel.closed)

        # (3) UNC final path is rejected even when guard_mutation=False
        fake_kernel.closed.clear()
        with patch.object(output.ctypes, "WinDLL", return_value=fake_kernel, create=True), \
                patch.object(output, "_windows_handle_info", return_value=dir_info), \
                patch.object(
                    output,
                    "_windows_final_handle_path",
                    side_effect=output.UnsafeGeneratedOutputError("network path"),
                ):
            held = object.__new__(output._HeldDirectory)
            held.path = self.destination_root
            held._handle = None
            held._sentinel_handle = None
            held._fd = None
            with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, "network"):
                held._open_windows(guard_mutation=False)
            self.assertEqual([42], fake_kernel.closed)

        # (4) _HeldFile._open_windows rejects reparse FileAttributes and lexical path mismatch
        for info, final_path, msg in (
            (reparse_file_info, self.original, "reparse"),
            (file_info, self.root / "elsewhere.json", "unexpected"),
        ):
            fake_kernel.closed.clear()
            with patch.object(output.ctypes, "WinDLL", return_value=fake_kernel, create=True), \
                    patch.object(output, "_windows_handle_info", return_value=info), \
                    patch.object(output, "_windows_final_handle_path", return_value=final_path):
                held_file = object.__new__(output._HeldFile)
                held_file.path = self.original
                held_file._handle = None
                held_file._fd = None
                with self.assertRaisesRegex(output.UnsafeGeneratedOutputError, msg):
                    held_file._open_windows()
                self.assertEqual([42], fake_kernel.closed)


if __name__ == "__main__":
    unittest.main()
