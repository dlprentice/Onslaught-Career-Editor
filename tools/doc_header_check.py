#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Header standard check for tracked Markdown documentation in onslaught-toolkit.

Every tracked Markdown file in scope (excluding lore/, lore-book/, .github/,
local-data/, and local-lab/) must carry three fields immediately after its H1:
  Status: <non-empty status>
  Last updated: YYYY-MM-DD
  Summary: <non-empty summary>

`Last updated:` must be a bare valid ISO-8601 date (no trailing changelogs).
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_PREFIXES = ("lore/", "lore-book/", ".github/", "local-data/", "local-lab/")
FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z ]*):\s*(.*)$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
PLACEHOLDERS = {"", "tbd", "todo", "wip", "placeholder", "none", "n/a", "unknown"}


def is_excluded(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    return any(norm.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def tracked_markdown(root: Path) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    paths = [p.decode("utf-8", errors="surrogateescape") for p in proc.stdout.split(b"\0") if p]
    return sorted(p for p in paths if p.casefold().endswith(".md") and not is_excluded(p))


def _valid_iso_date(value: str) -> bool:
    match = DATE_RE.fullmatch(value.strip())
    if not match:
        return False
    try:
        dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return False
    return True


def check_document(rel: str, text: str) -> list[tuple[str, str]]:
    """Return a list of (field, detail) violations for one Markdown document."""
    lines = text.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines) or not lines[idx].startswith("# "):
        return [("Title", "first non-empty line must be an H1 (# Title)")]
    idx += 1
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    fields: dict[str, str] = {}
    while idx < len(lines):
        line = lines[idx]
        if not line.strip() or line.startswith("#"):
            break
        match = FIELD_RE.match(line)
        if match:
            fields[match.group(1).strip().casefold()] = match.group(2).strip()
        elif fields:
            last_key = next(reversed(fields))
            fields[last_key] = (fields[last_key] + " " + line.strip()).strip()
        else:
            break
        idx += 1

    violations: list[tuple[str, str]] = []
    status = fields.get("status", "")
    if status.casefold() in PLACEHOLDERS:
        violations.append(("Status", "missing or placeholder Status header"))

    updated = fields.get("last updated", "")
    if not updated:
        violations.append(("Last updated", "missing Last updated header"))
    elif not _valid_iso_date(updated):
        violations.append(("Last updated", f"must be bare YYYY-MM-DD (got {updated!r})"))

    summary = fields.get("summary", "")
    if summary.casefold() in PLACEHOLDERS:
        violations.append(("Summary", "missing or placeholder Summary header"))

    return violations


def run_check(root: Path) -> int:
    docs = tracked_markdown(root)
    if docs is None:
        print("UNAVAILABLE: could not list tracked markdown (is this a git checkout?).", file=sys.stderr)
        return 2

    total_violations = 0
    for rel in docs:
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        issues = check_document(rel, text)
        for field, detail in issues:
            print(f"FAIL {rel} [{field}]: {detail}")
            total_violations += 1

    print(f"tracked markdown in scope : {len(docs)}")
    print(f"violations                : {total_violations}")
    print(f"Documentation header check: {'PASS' if total_violations == 0 else 'FAIL'}")
    return 0 if total_violations == 0 else 1


def run_self_test() -> int:
    cases: list[tuple[str, str, list[str]]] = [
        (
            "valid doc passes",
            "# Sample\n\nStatus: active\nLast updated: 2026-12-07\nSummary: Concise summary.\n",
            [],
        ),
        (
            "wrapped summary passes",
            "# Sample\n\nStatus: active\nLast updated: 2026-12-07\nSummary: First line\nsecond line.\n",
            [],
        ),
        (
            "missing status fails",
            "# Sample\n\nLast updated: 2026-12-07\nSummary: Ok.\n",
            ["Status"],
        ),
        (
            "placeholder status fails",
            "# Sample\n\nStatus: TBD\nLast updated: 2026-12-07\nSummary: Ok.\n",
            ["Status"],
        ),
        (
            "missing date fails",
            "# Sample\n\nStatus: active\nSummary: Ok.\n",
            ["Last updated"],
        ),
        (
            "changelog suffix after date fails",
            "# Sample\n\nStatus: active\nLast updated: 2026-12-07 (updated stuff)\nSummary: Ok.\n",
            ["Last updated"],
        ),
        (
            "impossible calendar date fails",
            "# Sample\n\nStatus: active\nLast updated: 2026-02-30\nSummary: Ok.\n",
            ["Last updated"],
        ),
        (
            "missing summary fails",
            "# Sample\n\nStatus: active\nLast updated: 2026-12-07\n",
            ["Summary"],
        ),
        (
            "missing H1 fails",
            "Status: active\nLast updated: 2026-12-07\nSummary: Ok.\n",
            ["Title"],
        ),
    ]
    failed = 0
    for label, text, expected in cases:
        got = [field for field, _ in check_document("docs/sample.md", text)]
        if got != expected:
            print(f"FAIL {label}: expected {expected}, got {got}")
            failed += 1

    assert is_excluded("lore/weapons.md")
    assert is_excluded("lore-book/BOOK.md")
    assert is_excluded(".github/ISSUE_TEMPLATE/bug_report.md")
    assert is_excluded("local-lab/NOTES.md")
    assert not is_excluded("docs/GOAL.md")

    with tempfile.TemporaryDirectory() as tmp:
        rc = run_check(Path(tmp))
        if rc != 2:
            print(f"FAIL non-repo abstention: expected 2, got {rc}")
            failed += 1

    print(f"doc_header_check self-test: {'PASS' if failed == 0 else 'FAIL'} ({len(cases) + 2} cases)")
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check documentation header standard.")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    return run_check(args.root)


if __name__ == "__main__":
    raise SystemExit(main())
