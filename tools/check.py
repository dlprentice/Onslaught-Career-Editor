#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unified standard-library verification runner for onslaught-toolkit.

Usage:
    python3 tools/check.py [all|docs|safety|tools|catalog|inventory]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TARGETS: dict[str, list[tuple[str, ...]]] = {
    "safety": [
        ("tools/public_allowlist_safety_check.py", "--self-test"),
        ("tools/public_allowlist_safety_check.py",),
    ],
    "docs": [
        ("tools/md_link_check.py", "--self-test"),
        ("tools/md_link_check.py", "--check-only"),
        ("tools/doc_header_check.py", "--self-test"),
        ("tools/doc_header_check.py",),
    ],
    "tools": [
        ("tools/run_tool_tests.py", "--self-test"),
        ("tools/run_tool_tests.py",),
    ],
    "catalog": [
        ("tools/content_catalog_tests.py",),
    ],
    "inventory": [
        ("tools/content_inventory_tests.py",),
    ],
}
ALL_ORDER = ("safety", "docs", "tools")


def run_step(args: tuple[str, ...]) -> int:
    label = " ".join(args)
    print(f"==> python3 -B {label}", flush=True)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    start = time.monotonic()
    result = subprocess.run([sys.executable, "-B", *args], cwd=ROOT, env=env)
    elapsed = time.monotonic() - start
    status = "PASS" if result.returncode == 0 else f"FAIL (exit={result.returncode})"
    print(f"    {status} [{elapsed:.1f}s] {label}", flush=True)
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run onslaught-toolkit verification checks.")
    parser.add_argument(
        "target",
        nargs="?",
        default="all",
        choices=("all", *TARGETS.keys()),
        help="Check target to run (default: all).",
    )
    args = parser.parse_args(argv)
    groups = ALL_ORDER if args.target == "all" else (args.target,)
    steps = [step for group in groups for step in TARGETS[group]]

    failures = 0
    for step in steps:
        if run_step(step) != 0:
            failures += 1

    passed = len(steps) - failures
    print(f"\ncheck.py ({args.target}): {passed}/{len(steps)} steps passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
