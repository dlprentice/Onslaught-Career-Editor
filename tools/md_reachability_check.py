#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Repo-wide offline Markdown reachability check.

Builds the reachability graph from the documented entry points (`AGENTS.md`,
`README.md`) and reports tracked Markdown files that cannot be reached.
Exit code is 0 unless a root file is missing or `--fail-on-orphans` is passed.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Set

try:
    from tools import md_link_check as _md_parser
except ImportError:
    _TOOLS_DIR = str(Path(__file__).resolve().parent)
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    import md_link_check as _md_parser

REPO_ROOT = Path(__file__).resolve().parents[1]
SUBMODULE_PATH_RE = re.compile(r"^\s*path\s*=\s*(.+?)\s*$")
DEFAULT_ROOTS = ("AGENTS.md", "README.md")
INDEX_BASENAMES = ("_index.md", "README.md", "README.MD", "readme.md", "index.md")
EXCLUDE_PREFIXES = (
    ".git/", ".venv/", ".pytest_cache/", ".worktrees/", "node_modules/",
    "release/artifacts/", ".artifacts/", "local-", "references/", "wave_",
)


def utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def include_markdown_path(path: Path) -> bool:
    rel_path = path.relative_to(REPO_ROOT).as_posix()
    return not any(rel_path.startswith(pfx) for pfx in EXCLUDE_PREFIXES) and "/bin/" not in rel_path and "/obj/" not in rel_path


def submodule_prefixes() -> tuple[str, ...]:
    gitmodules = REPO_ROOT / ".gitmodules"
    if not gitmodules.is_file():
        return ()
    prefixes: list[str] = []
    for line in gitmodules.read_text(encoding="utf-8", errors="replace").splitlines():
        m = SUBMODULE_PATH_RE.match(line)
        if m:
            path = m.group(1).strip().strip("/").replace("\\", "/")
            if path:
                prefixes.append(path + "/")
    return tuple(prefixes)


def tracked_markdown_files() -> List[Path]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "--", ":(icase)*.md"],
            cwd=REPO_ROOT, check=True, capture_output=True, text=True,
        )
        files = [REPO_ROOT / line for line in result.stdout.splitlines() if line.strip()]
        files = [p for p in files if p.is_file() and include_markdown_path(p)]
        if files:
            return sorted(set(files), key=lambda x: x.as_posix())
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return sorted(
        (p for p in REPO_ROOT.rglob("*.md", case_sensitive=False) if p.is_file() and include_markdown_path(p)),
        key=lambda x: x.as_posix(),
    )


def resolve_local_target(md_path: Path, target: str) -> Path | None:
    resolved = (REPO_ROOT / target.lstrip("/")).resolve() if target.startswith("/") else (md_path.parent / target).resolve()
    return resolved if resolved.is_relative_to(REPO_ROOT) else None


def outgoing_markdown_targets(md_path: Path, follow_backticks: bool) -> Set[Path]:
    text = _md_parser.read_text(md_path)
    index_names = {base.lower() for base in INDEX_BASENAMES}
    out: Set[Path] = set()
    for raw in _md_parser.extract_links(text):
        if _md_parser.is_external_target(raw) or raw.strip().startswith("#"):
            continue
        target = _md_parser.normalize_target(raw)
        if not target:
            continue
        resolved = resolve_local_target(md_path, target)
        if resolved is None:
            continue
        if resolved.is_dir():
            try:
                children = sorted(resolved.iterdir(), key=lambda p: p.name.casefold())
            except OSError:
                children = []
            for child in children:
                if child.name.lower() in index_names:
                    cand = child.resolve()
                    if cand.is_file() and cand.is_relative_to(REPO_ROOT):
                        out.add(cand)
            continue
        if resolved.is_file() and resolved.suffix.lower() == ".md":
            out.add(resolved)
    if follow_backticks:
        for candidate in _md_parser.extract_code_spans(text):
            if (
                not candidate
                or candidate != candidate.strip()
                or any(ch in candidate for ch in ("#", "?"))
                or not candidate.lower().endswith(".md")
                or _md_parser.is_external_target(candidate)
            ):
                continue
            resolved = resolve_local_target(md_path, candidate)
            if resolved is not None and resolved.is_file() and resolved.suffix.lower() == ".md":
                out.add(resolved)
    return out


def rel(p: Path) -> str:
    try:
        return p.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return p.as_posix()


def self_test() -> int:
    global REPO_ROOT
    saved_root = REPO_ROOT
    failures: list[str] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            REPO_ROOT = root
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / "Mixed.Md").write_text(
                '[titled-url](target.md "see https://example.com") '
                '[titled-parens](titled.md "see (notes)") '
                "`[not-a-link](orphan.md)` "
                "[label `a](b)`](code-label.md) "
                "[sub](sub/) "
                "[angled-mailto](<mailto:user@example.com>) "
                "[angled-anchor](<#sec>)\n"
                "```md\n[fenced](orphan.md)\n```\n"
                "~~~\n[tilde](orphan.md)\n~~~\n"
                "an odd ` tick\n\n[after-blank](target.md)\n\nanother ` tick\n\n"
                '[![img](titled.md)](target.md)\n'
                "Backtick ref: `backtick.md`\n",
                encoding="utf-8",
            )
            for name in ("target.md", "titled.md", "code-label.md", "orphan.md", "backtick.md"):
                (root / name).write_text(f"# {name}\n", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "README.MD").write_text("# Sub\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "Mixed.Md", "target.md", "titled.md", "code-label.md", "orphan.md", "backtick.md", "sub/README.MD"],
                cwd=root, check=True,
            )
            tracked = [rel(p) for p in tracked_markdown_files()]
            expected_tracked = ["Mixed.Md", "backtick.md", "code-label.md", "orphan.md", "sub/README.MD", "target.md", "titled.md"]
            if tracked != expected_tracked:
                failures.append(f"tracked_markdown_files={tracked}, expected {expected_tracked}")
            targets = {rel(p) for p in outgoing_markdown_targets(root / "Mixed.Md", False)}
            expected_targets = {"target.md", "titled.md", "code-label.md", "sub/README.MD"}
            if targets != expected_targets:
                failures.append(f"outgoing_markdown_targets={targets}, expected {expected_targets}")
            targets_bt = {rel(p) for p in outgoing_markdown_targets(root / "Mixed.Md", True)}
            if targets_bt != (expected_targets | {"backtick.md"}):
                failures.append(f"follow_backticks={targets_bt}")
    finally:
        REPO_ROOT = saved_root
    print("md_reachability_check self-test: " + ("PASS" if not failures else f"FAIL {failures}"))
    return 0 if not failures else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true", help="Run built-in parser/discovery checks and exit.")
    ap.add_argument("--root", action="append", default=None, help=f"Entry-point markdown file, repo-relative. Default: {', '.join(DEFAULT_ROOTS)}")
    ap.add_argument("--follow-backticks", action="store_true", help="Also treat `path/to/doc.md` in backticks as an edge.")
    ap.add_argument("--json", action="store_true", help="Emit JSON to stdout.")
    ap.add_argument("--fail-on-orphans", action="store_true", help="Exit 1 when any file is classified `orphan`.")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    root_rels = tuple(args.root) if args.root else DEFAULT_ROOTS
    roots, missing_roots = [], []
    for r in root_rels:
        p = (REPO_ROOT / r).resolve()
        (roots if p.is_file() else missing_roots).append(p if p.is_file() else r)

    all_md = tracked_markdown_files()
    all_set = {p.resolve() for p in all_md}
    reachable: Set[Path] = set(roots)
    queue: deque[Path] = deque(roots)
    while queue:
        cur = queue.popleft()
        for nxt in outgoing_markdown_targets(cur, args.follow_backticks):
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)

    reachable_dirs = {p.parent for p in reachable if p.parent != REPO_ROOT}

    def browse_covered(p: Path) -> bool:
        for anc in p.parents:
            if anc == REPO_ROOT:
                return False
            if anc in reachable_dirs:
                return True
        return False

    orphans, browse_reachable = [], []
    for p in sorted(all_set, key=lambda x: x.as_posix()):
        if p in reachable:
            continue
        (browse_reachable if browse_covered(p) else orphans).append(rel(p))

    submodules = submodule_prefixes()
    tracked_rels = {rel(p) for p in all_set}
    reachable_untracked = sorted(
        r for r in (rel(p) for p in reachable)
        if r not in tracked_rels and not any(r.startswith(pfx) for pfx in submodules)
    )

    payload: Dict[str, Any] = {
        "generated_utc": utc_now_iso(), "roots": list(root_rels), "missing_roots": missing_roots,
        "follow_backticks": bool(args.follow_backticks), "tracked_markdown_files": len(all_set),
        "reachable_count": len(reachable & all_set), "orphan_count": len(orphans),
        "orphans": orphans, "browse_reachable": browse_reachable, "reachable_but_untracked": reachable_untracked,
    }

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"Roots: {', '.join(root_rels)}")
        if missing_roots:
            print(f"MISSING ROOTS: {', '.join(missing_roots)}")
        print(f"Tracked markdown files: {len(all_set)}")
        print(f"Reachable from roots:   {len(reachable & all_set)}")
        print(f"Browse-reachable only:  {len(browse_reachable)}")
        print(f"Orphans:                {len(orphans)}")
        if reachable_untracked:
            print(f"Linked but UNTRACKED (breaks in a fresh clone): {len(reachable_untracked)}")
            for r in reachable_untracked[:25]:
                print(f"  ! {r}")
        for o in orphans:
            print(f"  - {o}")

    if missing_roots:
        if not args.json:
            print("Markdown reachability check: FAIL (missing root file)")
        return 1
    if args.fail_on_orphans and orphans:
        if not args.json:
            print("Markdown reachability check: FAIL")
        return 1
    if not args.json:
        print("Markdown reachability check: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
