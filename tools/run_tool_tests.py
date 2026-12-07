#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Registered test suite runner for onslaught-toolkit tools/.

Discovers every tools/*_tests.py file, fails closed if any test file is
unregistered, executes all registered suites, and reports exact pass/fail/skip
counts with zero silent skips.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SUITES: tuple[tuple[str, ...], ...] = (
    ("tools/public_allowlist_safety_check_tests.py",),
    ("tools/install_discovery_tests.py",),
    ("tools/safe_generated_output.py", "--self-test"),
    ("tools/safe_generated_output_tests.py",),
    ("tools/aya_inflate_tests.py",),
    ("tools/aya_archive_inventory_tests.py",),
    ("tools/aya_cross_platform_compare_tests.py",),
    ("tools/aya_texture_fidelity_census_tests.py",),
    ("tools/cmsh_animation_usage_census_tests.py",),
    ("tools/cmsh_grammar_walk_tests.py",),
    ("tools/cmsh_static_preview_tests.py",),
    ("tools/model_transform_catalog_tests.py",),
    ("tools/dds_census_tests.py",),
    ("tools/dds_metadata_tests.py",),
    ("tools/content_catalog_tests.py",),
    ("tools/imposter_records_tests.py",),
    ("tools/content_inventory_tests.py",),
    ("tools/media_readers_tests.py",),
    ("tools/physics_values_decode_tests.py",),
    ("tools/particle_set_walk_tests.py",),
    ("tools/named_things_tests.py",),
    ("tools/game_tables_decode_tests.py",),
    ("tools/world_resources_encode_tests.py",),
    ("tools/inline_mesh_walk_tests.py",),
    ("tools/world_mod_stage_tests.py",),
    ("tools/msl_compile_tests.py",),
    ("tools/mission_script_inspect_tests.py",),
    ("tools/worldheaders_decode_tests.py",),
    ("tools/battle_engine_config_decode_tests.py",),
    ("tools/goodie_resource_walk_tests.py",),
    ("tools/language_dat_decode_tests.py",),
    ("tools/options_entries_decode_tests.py",),
    ("tools/xap_bank_walk_tests.py",),
)

RAN_RE = re.compile(r"Ran (\d+) tests? in ")
SKIP_RE = re.compile(r"\(skipped=(\d+)\)")


def discover_test_files(root: Path = ROOT) -> list[str]:
    tools_dir = root / "tools"
    if not tools_dir.is_dir():
        return []
    return sorted(f"tools/{p.name}" for p in tools_dir.glob("*_tests.py") if p.is_file() and p.name != "run_tool_tests.py")


def unregistered_test_files(root: Path = ROOT, suites: tuple[tuple[str, ...], ...] = SUITES) -> list[str]:
    registered = {suite[0] for suite in suites}
    return [path for path in discover_test_files(root) if path not in registered]


def missing_suite_files(root: Path = ROOT, suites: tuple[tuple[str, ...], ...] = SUITES) -> list[str]:
    return [suite[0] for suite in suites if not (root / suite[0]).is_file()]


def run_suites(
    root: Path = ROOT,
    suites: tuple[tuple[str, ...], ...] = SUITES,
) -> tuple[int, list[dict[str, object]]]:
    missing = missing_suite_files(root, suites)
    stray = unregistered_test_files(root, suites)
    if missing or stray:
        for path in missing:
            print(f"FAIL missing registered suite: {path}", file=sys.stderr)
        for path in stray:
            print(f"FAIL unregistered test file: {path}", file=sys.stderr)
        return 1, []

    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    results: list[dict[str, object]] = []
    total_cases = 0
    total_skips = 0
    failed = 0

    for idx, suite in enumerate(suites, 1):
        label = " ".join(suite)
        print(f"[{idx}/{len(suites)}] {label}", flush=True)
        start = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-B", *suite],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - start
        combined = proc.stdout + "\n" + proc.stderr
        cases = sum(int(m) for m in RAN_RE.findall(combined))
        skips = sum(int(m) for m in SKIP_RE.findall(combined))
        total_cases += cases
        total_skips += skips
        ok = proc.returncode == 0
        if not ok:
            failed += 1
            sys.stdout.write(proc.stdout)
            sys.stderr.write(proc.stderr)
        results.append({"label": label, "ok": ok, "rc": proc.returncode, "elapsed": elapsed, "cases": cases, "skips": skips})

    print("\ntools test summary")
    print("=" * 78)
    for row in results:
        status = "PASS" if row["ok"] else "FAIL"
        skip_note = f"  skipped={row['skips']}" if row["skips"] else ""
        print(f"{status:4s}  {str(row['label']):46s} cases={row['cases']:<4d} {row['elapsed']:5.1f}s{skip_note}")
    passed = len(results) - failed
    print(f"\n{passed}/{len(results)} suites passed, {failed} failed, {total_cases} cases run, {total_skips} cases skipped")
    return (1 if failed else 0), results


class RunToolTestsSelfTest(unittest.TestCase):
    def test_suite_list_matches_disk_and_no_unregistered_tests(self) -> None:
        self.assertEqual([], missing_suite_files(ROOT, SUITES))
        self.assertEqual([], unregistered_test_files(ROOT, SUITES))

    def test_stray_test_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools/a_tests.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            (root / "tools/stray_tests.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            self.assertEqual(["tools/stray_tests.py"], unregistered_test_files(root, (("tools/a_tests.py",),)))
            rc, _ = run_suites(root, (("tools/a_tests.py",),))
            self.assertEqual(1, rc)

    def test_runs_all_suites_and_counts_skips_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools/fail_tests.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")
            (root / "tools/skip_tests.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    @unittest.skip('explicit')\n    def test_s(self): pass\n"
                "unittest.main()\n",
                encoding="utf-8",
            )
            rc, results = run_suites(root, (("tools/fail_tests.py",), ("tools/skip_tests.py",)))
            self.assertEqual(1, rc)
            self.assertEqual(2, len(results))
            self.assertEqual(1, results[1]["skips"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all registered onslaught-toolkit tool test suites.")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(RunToolTestsSelfTest)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    rc, _ = run_suites(ROOT, SUITES)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
