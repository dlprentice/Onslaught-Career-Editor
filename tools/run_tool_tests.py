#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Run every host-supported tools/ test suite and report one summary.

Every supported suite runs, even after a failure. A suite that cannot run here
(it needs a Windows host, or a submodule checkout that is absent) is reported as
a named SKIP with its reason, never counted as a pass and never as a failure.
Output is streamed as it happens - a summary
is a navigation aid, not a replacement for the failing suite's own report - and
the exit code is non-zero when any suite failed, exactly as the chain was.

Order is not a dependency: the suites are independent, and running them in one
process would be wrong, because several compile executables or spawn engines.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import time
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]

# One entry per registered command. Paths are repository-relative
# and are resolved against ROOT so the gate behaves the same from any cwd.
SUITES: tuple[tuple[str, ...], ...] = (
    # Shared input-discovery and output-publication helpers behind Toolkit tools.
    ("tools/install_discovery_tests.py",),
    ("tools/safe_generated_output.py", "--self-test"),
    ("tools/safe_generated_output_tests.py",),
    # AYA archive, texture and CMSH mesh/animation inspection suites.
    ("tools/aya_archive_inventory_tests.py",),
    ("tools/aya_corpus_chunk_inventory.py", "--self-test"),
    ("tools/aya_cross_platform_compare_tests.py",),
    ("tools/aya_texture_fidelity_census_tests.py",),
    ("tools/cmsh_animation_usage_census_tests.py",),
    ("tools/cmsh_grammar_walk_tests.py",),
    ("tools/cmsh_static_preview_tests.py",),
    ("tools/model_transform_catalog_tests.py",),
    ("tools/level_asset_xref_tests.py",),
    ("tools/dds_census_tests.py",),
    ("tools/dds_metadata_tests.py",),
    # JSON Content Catalogue and Content Inventory suites.
    ("tools/content_catalog_tests.py",),
    ("tools/imposter_records_tests.py",),
    ("tools/content_inventory_tests.py",),
    ("tools/media_readers_tests.py",),
    ("tools/physics_values_decode_tests.py",),
    ("tools/particle_set_walk_tests.py",),
    ("tools/named_things_tests.py",),
    ("tools/game_tables_decode_tests.py",),
    ("tools/export_asset_catalog_tests.py",),
    ("tools/export_video_manifest.py", "--self-test"),
    ("tools/export_language_corpus.py", "--self-test"),
    # World codec, mod staging, terrain and MSL compiler/inspector suites.
    ("tools/world_resources_encode_tests.py",),
    ("tools/inline_mesh_walk_tests.py",),
    ("tools/world_mod_stage_tests.py",),
    ("tools/mod_starter_tests.py",),
    ("tools/level888_build_tests.py",),
    ("tools/level888_ps2_import_tests.py",),
    ("tools/ps2_mesh_tests.py",),
    ("tools/world_edit_preview_tests.py",),
    ("tools/world_edit_move_tests.py",),
    ("tools/world_thing_index_tests.py",),
    ("tools/heightfield_lookup_tests.py",),
    ("tools/msl_compile_tests.py",),
    ("tools/mission_script_inspect_tests.py",),
    # Format and decoder suites.
    ("tools/worldheaders_decode.py", "--self-test"),
    ("tools/worldheaders_decode_tests.py",),
    ("tools/battle_engine_config_decode_tests.py",),
    ("tools/goodie_resource_walk_tests.py",),
    ("tools/language_dat_decode_tests.py",),
    ("tools/options_entries_decode_tests.py",),
    ("tools/xap_bank_walk_tests.py",),
    ("tools/ps2_disc_tests.py",),
)

# Test files that are deliberately not in SUITES, each with why and where they run instead. The registry self-test fails for any
# *_tests.py (or test_*.py) file that is in neither place, so a new test file cannot silently fall outside the gate.
NOT_IN_THIS_GATE: dict[str, str] = {
    "tools/run_tool_tests.py": "this runner itself: npm run test:tools runs its --self-test before any suite",
}

# Directories that hold other checkouts, private data or build output, never this repository's own test files.
_NOT_REPOSITORY_SOURCE = frozenset({
    ".git", ".worktrees", ".claude", "local-data", "local-lab", ".artifacts", "references", "node_modules", "__pycache__",
})


def find_test_files(root: pathlib.Path = ROOT) -> set[str]:
    """Every *_tests.py and test_*.py file below root, repository-relative with forward slashes."""

    found: set[str] = set()
    for directory, names, files in os.walk(root):
        names[:] = [name for name in names if name not in _NOT_REPOSITORY_SOURCE]
        for name in files:
            if name.endswith("_tests.py") or (name.startswith("test_") and name.endswith(".py")):
                found.add(pathlib.Path(directory, name).relative_to(root).as_posix())
    return found


def unregistered_test_files(
    root: pathlib.Path = ROOT, registered: set[str] | None = None, excluded: set[str] | None = None
) -> list[str]:
    """Test files that are neither registered in SUITES nor excluded with a reason."""

    registered = {command[0] for command in SUITES} if registered is None else registered
    excluded = set(NOT_IN_THIS_GATE) if excluded is None else excluded
    return sorted(find_test_files(root) - registered - excluded)

# Suites that need a Windows host, by path, with the reason. None remain since the
# Windows runtime-probe lab moved to the private RE archive; the mechanism stays so a
# future one is reported as skipped rather than counted as a pass.
WINDOWS_ONLY: dict[str, str] = {}

# Suites that need submodule checkouts, by path. None are registered now, and the mechanism stays so a future suite whose
# submodule checkout is absent is reported as a named SKIP rather than a pass or failure.
NEEDS_SUBMODULES: dict[str, tuple[str, ...]] = {}

# Suites that check a local retail file when available. When BEA_GAME is unset and the default Steam install
# does not provide the file, report a named SKIP so public clones with zero game files pass npm run test:tools
# without claiming the retail check passed. When BEA_GAME is explicitly set (including empty), never skip.
NEEDS_RETAIL_FILE: dict[tuple[str, ...], str] = {
    ("tools/worldheaders_decode.py", "--self-test"): "data/worldheaders.dat",
}


def missing_submodules(path: str, root: pathlib.Path = ROOT) -> list[str]:
    """The submodules a suite needs whose checkout is absent (an initialised submodule has a .git entry)."""

    return [name for name in NEEDS_SUBMODULES.get(path, ()) if not (root / name / ".git").exists()]


def _find_case_insensitive_file(root: pathlib.Path, rel: str) -> pathlib.Path | None:
    """Resolve a POSIX-relative file path case-insensitively under root.

    Returns a path (so the caller runs the suite rather than skipping it) for a
    regular file, a symlink/reparse component along the matched path, or an
    ambiguous case collision, ensuring malformed or symlinked installs fail
    closed instead of silently skipping.
    """
    if root.is_symlink():
        return root
    if not root.is_dir():
        return None
    current = root
    parts = pathlib.PurePosixPath(rel).parts
    for index, part in enumerate(parts):
        wanted = part.casefold()
        try:
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.casefold() == wanted]
        except OSError:
            return None
        if not matches:
            return None
        if len(matches) > 1:
            # Ambiguous collision on disk: report present so the suite runs and fails closed instead of skipping.
            return pathlib.Path(matches[0].path)
        entry = matches[0]
        if entry.is_symlink():
            # Symlinked directory or file along the matched path: run and fail closed instead of skipping.
            return pathlib.Path(entry.path)
        is_last = index == len(parts) - 1
        if is_last:
            return pathlib.Path(entry.path) if entry.is_file(follow_symlinks=False) else None
        if not entry.is_dir(follow_symlinks=False):
            return None
        current = pathlib.Path(entry.path)
    return None


def _is_reparse_entry(path: pathlib.Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def missing_retail_file(command: tuple[str, ...], host_os: str) -> pathlib.Path | None:
    """The absent default-Steam retail file for a retail self-test when BEA_GAME is unset, or None when it can run."""

    rel = NEEDS_RETAIL_FILE.get(command)
    if rel is None or "BEA_GAME" in os.environ:
        return None
    if host_os == "nt":
        game = pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Battle Engine Aquila")
        candidate = game / rel
        if _is_reparse_entry(game):
            return None
        current = game
        for part in pathlib.PurePosixPath(rel).parts:
            current = current / part
            if _is_reparse_entry(current):
                return None
        if candidate.is_file():
            return None
        return candidate
    game = pathlib.Path.home() / ".local/share/Steam/steamapps/common/Battle Engine Aquila"
    candidate = game / rel
    if _find_case_insensitive_file(game, rel) is not None:
        return None
    return candidate


def skip_reason(command: tuple[str, ...], host_os: str, root: pathlib.Path = ROOT) -> str | None:
    """Why this suite cannot run on this host and checkout, or None when it can."""

    if host_os != "nt" and command[0] in WINDOWS_ONLY:
        return "Windows host required: " + WINDOWS_ONLY[command[0]]
    missing = missing_submodules(command[0], root)
    if missing:
        return "submodule not initialised: " + ", ".join(missing) + " (git submodule update --init " + " ".join(missing) + ")"
    absent_retail = missing_retail_file(command, host_os)
    if absent_retail is not None:
        return (
            f"retail file not found at {absent_retail} "
            "(set BEA_GAME to a retail install to run this retail self-test)"
        )
    return None


def format_summary(results: list[dict[str, object]]) -> str:
    """One line per suite, failures repeated at the end so none can be missed."""

    width = max((len(str(row["name"])) for row in results), default=0)
    lines = ["", "tools test summary", "=" * (width + 26)]
    for row in results:
        lines.append(
            "{status:4}  {name:<{width}}  exit={exit:<4} {seconds:>7.1f}s".format(
                status="SKIP" if row.get("skipReason") else "PASS" if row["exitCode"] == 0 else "FAIL",
                name=str(row["name"]),
                width=width,
                exit=str(row["exitCode"]),
                seconds=float(str(row["seconds"])),
            )
        )
        if row.get("skipReason"):
            lines.append(f"      {row['skipReason']}")
    failed = [row for row in results if row["exitCode"] not in (None, 0)]
    skipped = [row for row in results if row.get("skipReason")]
    passed = sum(row["exitCode"] == 0 for row in results)
    lines.append(
        f"{passed} passed, {len(failed)} failed, "
        f"{len(results) - len(skipped)} run"
        + (f", {len(skipped)} skipped" if skipped else "")
    )
    if failed:
        lines.append("failed suites:")
        lines.extend(f"  {row['name']} (exit {row['exitCode']})" for row in failed)
    if skipped:
        lines.append("skipped suites (not run, not passed):")
        lines.extend(f"  {row['name']}: {row['skipReason']}" for row in skipped)
    return "\n".join(lines) + "\n"


def run_suite(command: tuple[str, ...]) -> dict[str, object]:
    """Run one suite to completion, streaming its own output as it goes."""

    arguments = [sys.executable, str(ROOT / command[0]), *command[1:]]
    started = time.monotonic()
    completed = subprocess.run(arguments, cwd=ROOT, check=False)
    return {
        "name": " ".join(command),
        "exitCode": completed.returncode,
        "seconds": time.monotonic() - started,
    }


def run_all(suites: tuple[tuple[str, ...], ...] = SUITES, *, host_os: str | None = None) -> int:
    host_os = os.name if host_os is None else host_os
    results: list[dict[str, object]] = []
    for index, command in enumerate(suites, start=1):
        print(
            f"\n[{index}/{len(suites)}] {' '.join(command)}",
            flush=True,
        )
        reason = skip_reason(command, host_os)
        if reason:
            print("SKIP " + reason, flush=True)
            results.append({"name": " ".join(command), "exitCode": None,
                            "seconds": 0.0, "skipReason": reason})
        else:
            results.append(run_suite(command))
    print(format_summary(results), flush=True)
    return 1 if any(row["exitCode"] not in (None, 0) for row in results) else 0


class RunToolTestsSelfTest(unittest.TestCase):
    """The property that matters: a failure never stops a later suite running."""

    def test_every_suite_runs_even_when_an_early_one_fails(self) -> None:
        marker = "tools/run_tool_tests.py"
        suites = (
            (marker, "--emit-exit-code", "0"),
            (marker, "--emit-exit-code", "7"),
            (marker, "--emit-exit-code", "0"),
        )
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            self.assertEqual(1, run_all(suites))
        summary = captured.getvalue()
        self.assertIn("2 passed, 1 failed, 3 run", summary)
        self.assertIn("failed suites:", summary)
        self.assertIn("(exit 7)", summary)

    def test_the_run_succeeds_when_all_suites_succeed(self) -> None:
        marker = "tools/run_tool_tests.py"
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            self.assertEqual(0, run_all(((marker, "--emit-exit-code", "0"),)))
        self.assertIn("1 passed, 0 failed, 1 run", captured.getvalue())

    def test_the_suite_list_matches_the_files_on_disk(self) -> None:
        # A gate that silently skips a suite it cannot find is the failure this
        # runner exists to prevent.
        for command in SUITES:
            with self.subTest(suite=command[0]):
                self.assertTrue((ROOT / command[0]).is_file(), command[0])
        self.assertTrue(set(WINDOWS_ONLY) <= {command[0] for command in SUITES})
        self.assertTrue(set(NEEDS_RETAIL_FILE) <= set(SUITES))

    def test_every_test_file_is_registered_or_excluded_with_a_reason(self) -> None:
        # The converse of the check above: a gate also fails when a suite that exists is silently outside it.
        self.assertEqual([], unregistered_test_files(),
                         "a test file is outside the gate: register it in SUITES, or list it in NOT_IN_THIS_GATE with a reason")
        self.assertEqual(set(), {command[0] for command in SUITES} & set(NOT_IN_THIS_GATE), "both registered and excluded")
        self.assertEqual(set(), set(NOT_IN_THIS_GATE) - find_test_files(), "an exclusion names a file that does not exist")
        for path, reason in NOT_IN_THIS_GATE.items():
            with self.subTest(path=path):
                self.assertGreaterEqual(len(reason.split()), 5, "an exclusion needs a reason, not a placeholder")

    def test_a_stray_test_file_is_found_and_other_checkouts_are_not_scanned(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            for relative in (
                "tools/known_tests.py", "tools/new_tests.py", "rebuild/tools/stray_tests.py", "tools/test_pytest_style.py",
                "local-data/scratch_tests.py", ".worktrees/other/x_tests.py", "references/Onslaught/y_tests.py",
            ):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
            self.assertEqual(
                ["rebuild/tools/stray_tests.py", "tools/new_tests.py", "tools/test_pytest_style.py"],
                unregistered_test_files(root, registered={"tools/known_tests.py"}, excluded=set()),
            )
            self.assertEqual([], unregistered_test_files(
                root, registered={"tools/known_tests.py", "tools/new_tests.py", "tools/test_pytest_style.py"},
                excluded={"rebuild/tools/stray_tests.py"}))

    @mock.patch.dict(WINDOWS_ONLY, {f"tools/windows_only_{n}.py": "synthetic" for n in range(4)})
    def test_windows_suites_are_reported_without_launching_on_linux(self) -> None:
        windows = tuple((path,) for path in WINDOWS_ONLY)
        portable = ("tools/run_tool_tests.py", "--emit-exit-code", "0")

        def result(command):
            return {"name": " ".join(command), "exitCode": 0, "seconds": 0.0}

        for host, expected in [("posix", [portable]), ("nt", [*windows, portable])]:
            captured = io.StringIO()
            with mock.patch(__name__ + ".run_suite", side_effect=result) as run, contextlib.redirect_stdout(captured):
                self.assertEqual(0, run_all((*windows, portable), host_os=host))
            self.assertEqual(expected, [call.args[0] for call in run.call_args_list])
            if host == "posix":
                self.assertIn("1 passed, 0 failed, 1 run, 4 skipped", captured.getvalue())
                named = [line for line in captured.getvalue().splitlines()
                         if line.startswith("  tools/windows_only_") and line.endswith(": Windows host required: synthetic")]
                self.assertEqual(4, len(named))                    # each skip is named in the skipped-suites list, with its reason
            else:
                self.assertIn("5 passed, 0 failed, 5 run", captured.getvalue())

    def test_a_missing_submodule_is_a_named_skip_not_a_pass_or_a_failure(self) -> None:
        import tempfile

        suite = "tools/synthetic_submodule_audit_tests.py"
        with mock.patch.dict(NEEDS_SUBMODULES, {suite: ("references/AYAResourceExtractor", "references/Onslaught")}):
            with tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)
                for name in NEEDS_SUBMODULES[suite]:
                    (root / name).mkdir(parents=True)                  # an empty directory is an uninitialised submodule
                reason = skip_reason((suite,), "posix", root)
                self.assertIn("submodule not initialised", reason)
                for name in NEEDS_SUBMODULES[suite]:
                    self.assertIn(name, reason)
                (root / "references/Onslaught/.git").write_text("gitdir: elsewhere\n")
                self.assertEqual(["references/AYAResourceExtractor"], missing_submodules(suite, root))
                (root / "references/AYAResourceExtractor/.git").write_text("gitdir: elsewhere\n")
                self.assertIsNone(skip_reason((suite,), "posix", root))  # both present: the suite runs (and may fail)
        self.assertIsNone(skip_reason(("tools/content_catalog_tests.py",), "posix"))

    def test_skipped_suites_are_counted_and_named_apart_from_passes_and_do_not_fail_the_run(self) -> None:
        reason = "submodule not initialised: references/AYAResourceExtractor (git submodule update --init references/AYAResourceExtractor)"
        results = [
            {"name": "tools/a_tests.py", "exitCode": 0, "seconds": 0.1},
            {"name": "tools/needs_submodule_tests.py", "exitCode": None, "seconds": 0.0, "skipReason": reason},
        ]
        summary = format_summary(results)
        self.assertIn("1 passed, 0 failed, 1 run, 1 skipped", summary)
        self.assertIn("SKIP  tools/needs_submodule_tests.py", summary)
        self.assertIn("skipped suites (not run, not passed):", summary)
        self.assertIn("  tools/needs_submodule_tests.py: " + reason, summary)
        self.assertNotIn("PASS  tools/needs_submodule_tests.py", summary)
        with mock.patch(__name__ + ".run_suite", return_value=results[0]), \
                mock.patch.dict(NEEDS_SUBMODULES, {"tools/needs_submodule_tests.py": ("references/AYAResourceExtractor",)}), \
                mock.patch(__name__ + ".missing_submodules", return_value=["references/AYAResourceExtractor"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, run_all((("tools/needs_submodule_tests.py",),), host_os="posix"))

    def test_retail_worldheaders_self_test_skips_cleanly_without_install_and_runs_when_present_or_configured(self) -> None:
        import tempfile

        suite = ("tools/worldheaders_decode.py", "--self-test")
        with tempfile.TemporaryDirectory() as temporary:
            clean_env = {k: v for k, v in os.environ.items() if k != "BEA_GAME"}
            clean_env["HOME"] = temporary
            with mock.patch.dict(os.environ, clean_env, clear=True):
                reason = skip_reason(suite, "posix")
                self.assertIsNotNone(reason)
                self.assertIn("retail file not found", reason)
                captured = io.StringIO()
                with mock.patch(__name__ + ".run_suite", side_effect=AssertionError("should skip")) as run, \
                        contextlib.redirect_stdout(captured):
                    self.assertEqual(0, run_all((suite,), host_os="posix"))
                run.assert_not_called()
                self.assertIn("0 passed, 0 failed, 0 run, 1 skipped", captured.getvalue())
                # When default Steam worldheaders.dat exists, the suite runs.
                steam_file = (
                    pathlib.Path(temporary)
                    / ".local/share/Steam/steamapps/common/Battle Engine Aquila/data/worldheaders.dat"
                )
                steam_file.parent.mkdir(parents=True)
                steam_file.write_bytes(b"placeholder")
                self.assertIsNone(skip_reason(suite, "posix"))
                # Mixed-case DATA/WORLDHEADERS.DAT under default Steam on Linux must also be detected.
                steam_file.unlink()
                steam_file.parent.rmdir()
                mixed_file = (
                    pathlib.Path(temporary)
                    / ".local/share/Steam/steamapps/common/Battle Engine Aquila/DATA/WORLDHEADERS.DAT"
                )
                mixed_file.parent.mkdir(parents=True)
                mixed_file.write_bytes(b"placeholder")
                self.assertIsNone(skip_reason(suite, "posix"))
                # Symlinked files/directories (both lowercase and mixed-case) and case collisions must NOT skip:
                # they must report present so the suite runs and fails closed consistently.
                outside = pathlib.Path(temporary) / "outside_worldheaders.dat"
                outside.write_bytes(b"placeholder")
                mixed_file.unlink()
                mixed_file.symlink_to(outside)
                self.assertIsNone(skip_reason(suite, "posix"))
                mixed_file.unlink()
                mixed_file.parent.rmdir()
                outside_dir = pathlib.Path(temporary) / "outside_data"
                outside_dir.mkdir()
                (outside_dir / "WORLDHEADERS.DAT").write_bytes(b"placeholder")
                game_dir = pathlib.Path(temporary) / ".local/share/Steam/steamapps/common/Battle Engine Aquila"
                (game_dir / "DATA").symlink_to(outside_dir, target_is_directory=True)
                self.assertIsNone(skip_reason(suite, "posix"))
                (game_dir / "DATA").unlink()
                (game_dir / "data").symlink_to(outside_dir, target_is_directory=True)
                self.assertIsNone(skip_reason(suite, "posix"))
                (game_dir / "data").unlink()
                (game_dir / "data").mkdir()
                (game_dir / "data" / "worldheaders.dat").symlink_to(outside)
                self.assertIsNone(skip_reason(suite, "posix"))
                (game_dir / "data" / "worldheaders.dat").unlink()
                # Empty data/ with no worldheaders.dat still skips cleanly.
                self.assertIsNotNone(skip_reason(suite, "posix"))
                # Case-colliding data/ and DATA/ must run and fail closed instead of skipping.
                (game_dir / "DATA").mkdir()
                self.assertIsNone(skip_reason(suite, "posix"))
            # Explicit BEA_GAME (even empty) must never be silently skipped.
            with mock.patch.dict(os.environ, {**clean_env, "BEA_GAME": ""}, clear=True):
                self.assertIsNone(skip_reason(suite, "posix"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--emit-exit-code",
        type=int,
        default=None,
        help=argparse.SUPPRESS,  # self-test fixture: exit with the given code
    )
    arguments = parser.parse_args(argv)
    if arguments.emit_exit_code is not None:
        return arguments.emit_exit_code
    if arguments.self_test:
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(RunToolTestsSelfTest)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    return run_all()


if __name__ == "__main__":
    raise SystemExit(main())
