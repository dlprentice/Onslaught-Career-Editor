#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""
Repo-wide OFFLINE markdown REACHABILITY check.

`tools/md_link_check.py` answers "does every link resolve?". It does not answer
"can a reader who starts at the front door ever arrive at this document?".

A tracked document that nothing links to is invisible in practice: it is found
only by accident, by `git ls-files`, or by a lucky grep. This project has
already been bitten by it -- a root-level policy document sat referenced from
nowhere for weeks and was acted on by nobody. This gate builds the reachability graph from the
documented entry points and reports what cannot be reached.

Design notes:
- Roots default to the files a new session is actually told to read:
  `CLAUDE.md`, `AGENTS.md`, `README.MD`.
- A link to a directory counts as reaching that directory's `_index.md` or
  `README.md`, because that is how the repository is browsed.
- Non-markdown link targets are followed only as far as recording them; they
  cannot themselves contain links.
- A file is classified `browse-reachable` rather than `orphan` when some
  ancestor directory (other than the repository root) already contains a
  reachable document. A reader who was sent into `binary-analysis/functions/`
  and told to "browse the directory tree" will find its children; that is a
  weaker guarantee than a link, but it is not invisibility. The repository root
  is deliberately excluded: a stray top-level `.md` is exactly the case this
  gate exists to catch.

Exit code is 0 unless `--fail-on-orphans` is passed.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as _dt
import json
import re
import subprocess
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
LINK_OPEN_RE = re.compile(r"\[[^\]]*\]\(")
# Bare relative paths inside backticks, e.g. `docs/MOD-AUTHOR-QUICKSTART.md`.
BACKTICK_PATH_RE = re.compile(r"`([^`\n]*?\.md)`", re.IGNORECASE)
SUBMODULE_PATH_RE = re.compile(r"^\s*path\s*=\s*(.+?)\s*$")

DEFAULT_ROOTS = ("CLAUDE.md", "AGENTS.md", "README.MD")

INDEX_BASENAMES = ("_index.md", "README.md", "README.MD", "readme.md", "index.md")

EXCLUDE_PREFIXES = (
    ".git/",
    ".venv/",
    ".pytest_cache/",
    ".worktrees/",
    "node_modules/",
    "release/artifacts/",
    ".artifacts/",
    "local-",
    "references/",
    "wave_",
)


def utc_now_iso() -> str:
    return (
        _dt.datetime.now(tz=_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def include_markdown_path(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT).as_posix()
    for pfx in EXCLUDE_PREFIXES:
        if rel.startswith(pfx):
            return False
    if "/bin/" in rel or "/obj/" in rel:
        return False
    return True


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
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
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


_FENCE_OPEN_RE = re.compile(r"^(?P<bq>(?: {0,3}> ?)*) {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")


def _strip_bq_prefix(line: str, depth: int) -> str | None:
    rest = line
    for _ in range(depth):
        m = re.match(r"^ {0,3}> ?", rest)
        if not m:
            return None
        rest = rest[m.end():]
    return rest


def strip_fenced_code(text: str) -> str:
    """Blank out CommonMark fenced code blocks (backtick or tilde, >=3 chars, length-matched)."""
    out: List[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    bq_depth = 0
    for raw_line in text.splitlines(keepends=True):
        nl = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else "")
        line = raw_line[:-len(nl)] if nl else raw_line
        if in_fence:
            rest = _strip_bq_prefix(line, bq_depth) if bq_depth else line
            if rest is None:
                in_fence = False
                bq_depth = 0
            else:
                close_m = _FENCE_CLOSE_RE.match(rest)
                if close_m and close_m.group("fence")[0] == fence_char and len(close_m.group("fence")) >= fence_len:
                    in_fence = False
                    bq_depth = 0
                out.append(nl)
                continue
        open_m = _FENCE_OPEN_RE.match(line)
        if open_m:
            fence = open_m.group("fence")
            info = open_m.group("info")
            if fence[0] != "`" or "`" not in info:
                in_fence = True
                fence_char = fence[0]
                fence_len = len(fence)
                bq_depth = open_m.group("bq").count(">")
                out.append(nl)
                continue
        out.append(raw_line)
    return "".join(out)


_ATX_START_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")


def _inline_block_end(text: str, pos: int) -> int:
    """Return the end offset of the CommonMark inline block (paragraph or ATX heading) containing pos."""
    n = len(text)
    line_start = text.rfind("\n", 0, pos) + 1
    nl = text.find("\n", pos)
    line_end = n if nl < 0 else nl
    first_line = text[line_start:line_end].rstrip("\r")
    bq_depth = 0
    first_content = first_line
    while True:
        m = re.match(r"^ {0,3}> ?", first_content)
        if not m:
            break
        bq_depth += 1
        first_content = first_content[m.end():]
    if _ATX_START_RE.match(first_content):
        return line_end
    block_end = line_end
    cursor = line_end + 1 if nl >= 0 else n
    while cursor < n:
        next_nl = text.find("\n", cursor)
        next_end = n if next_nl < 0 else next_nl
        raw = text[cursor:next_end].rstrip("\r")
        if bq_depth:
            content = _strip_bq_prefix(raw, bq_depth)
            if content is None:
                if not raw.strip():
                    break
                content = raw
        else:
            if re.match(r"^ {0,3}>", raw):
                break
            content = raw
        if not content.strip() or _ATX_START_RE.match(content):
            break
        block_end = next_end
        if next_nl < 0:
            break
        cursor = next_nl + 1
    return block_end


def inline_code_ranges(text: str) -> List[Tuple[int, int]]:
    """Ranges whose apparent ``[label](target)`` syntax is literal code (including CommonMark multi-line spans)."""
    ranges: List[Tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        start = i
        while i < n and text[i] == "`":
            i += 1
        ticks = i - start
        block_end = _inline_block_end(text, start)
        j = i
        found_end = -1
        while j < block_end:
            if text[j] == "`":
                close_start = j
                while j < block_end and text[j] == "`":
                    j += 1
                if j - close_start == ticks:
                    found_end = j
                    break
            else:
                j += 1
        if found_end >= 0:
            ranges.append((start, found_end))
            i = found_end
    return ranges


def inside_any_range(position: int, ranges: List[Tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in ranges)


def _scan_link_target(text: str, start: int, limit: int | None = None) -> Tuple[str, int] | None:
    """Scan a Markdown inline-link target starting just after ``](``, preserving parenthesized titles."""
    n = len(text) if limit is None else min(limit, len(text))
    i = start
    while i < n and text[i] in " \t":
        i += 1
    if i >= n or text[i] == "\n":
        return None
    if text[i] == ")":
        return text[start:i], i + 1

    if text[i] == "<":
        i += 1
        while i < n and text[i] not in ">\n":
            if text[i] == "\\" and i + 1 < n and text[i + 1] != "\n":
                i += 2
            else:
                i += 1
        if i >= n or text[i] != ">":
            return None
        i += 1
    else:
        paren_depth = 0
        while i < n and text[i] not in " \t\r\n":
            ch = text[i]
            if ch == "\\" and i + 1 < n and text[i + 1] != "\n":
                i += 2
                continue
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    return text[start:i], i + 1
                paren_depth -= 1
            i += 1
        if paren_depth != 0:
            line_end = text.find("\n", start, n)
            close = text.find(")", start, n if line_end < 0 else line_end)
            return (text[start:close], close + 1) if close >= 0 else None

    ws_start = i
    while i < n and text[i] in " \t\r\n":
        if text[i] == "\n" and i + 1 < n and text[i + 1] == "\n":
            return None
        i += 1
    if i < n and text[i] == ")":
        return text[start:i], i + 1

    if i > ws_start and i < n and text[i] in ('"', "'", "("):
        open_ch = text[i]
        close_ch = ")" if open_ch == "(" else open_ch
        j = i + 1
        ok = False
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "\n" and j + 1 < n and text[j + 1] == "\n":
                break
            if open_ch == "(" and ch == "(":
                break
            if ch == close_ch:
                j += 1
                ok = True
                break
            j += 1
        if ok:
            while j < n and text[j] in " \t\r\n":
                if text[j] == "\n" and j + 1 < n and text[j + 1] == "\n":
                    break
                j += 1
            if j < n and text[j] == ")":
                return text[start:j], j + 1

    line_end = text.find("\n", start, n)
    close = text.find(")", start, n if line_end < 0 else line_end)
    if close >= 0:
        return text[start:close], close + 1
    return None


def _code_span_end(position: int, code_ranges: List[Tuple[int, int]], code_starts: List[int]) -> int | None:
    idx = bisect.bisect_right(code_starts, position) - 1
    if idx >= 0:
        start, end = code_ranges[idx]
        if start <= position < end:
            return end
    return None


def _iter_inline_links_range(
    text: str,
    start: int,
    end: int,
    code_ranges: List[Tuple[int, int]],
    code_starts: List[int],
) -> List[str]:
    targets: List[str] = []
    i = start
    while i < end:
        code_end = _code_span_end(i, code_ranges, code_starts)
        if code_end is not None:
            i = min(code_end, end)
            continue
        if text[i] == "\\" and i + 1 < end:
            i += 2
            continue
        if text[i] != "[":
            i += 1
            continue
        j = i + 1
        bracket_depth = 0
        saw_nested_bracket = False
        close_bracket = -1
        while j < end:
            span_end = _code_span_end(j, code_ranges, code_starts)
            if span_end is not None:
                j = min(span_end, end)
                continue
            ch = text[j]
            if ch == "\\" and j + 1 < end:
                j += 2
                continue
            if ch == "\n" and j + 1 < end and text[j + 1] == "\n":
                break
            if ch == "[":
                bracket_depth += 1
                saw_nested_bracket = True
                j += 1
                continue
            if ch == "]":
                if bracket_depth == 0:
                    close_bracket = j
                    break
                bracket_depth -= 1
                j += 1
                continue
            j += 1
        if (
            close_bracket >= 0
            and close_bracket + 1 < end
            and text[close_bracket + 1] == "("
            and _code_span_end(close_bracket + 1, code_ranges, code_starts) is None
        ):
            scanned = _scan_link_target(text, close_bracket + 2, limit=end)
            if scanned is not None:
                raw_target, end_pos = scanned
                targets.append(raw_target)
                if saw_nested_bracket:
                    targets.extend(
                        _iter_inline_links_range(text, i + 1, close_bracket, code_ranges, code_starts)
                    )
                i = end_pos
                continue
        i += 1
    return targets


def iter_inline_links(text: str, code_ranges: List[Tuple[int, int]]) -> List[str]:
    code_starts = [start for start, _end in code_ranges]
    return _iter_inline_links_range(text, 0, len(text), code_ranges, code_starts)


def _link_destination(t: str) -> str:
    t = t.strip()
    if t.startswith("<"):
        close = t.find(">")
        if close > 0:
            return t[1:close].strip()
    title_match = re.match(
        r'^(\S+)\s+(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\((?:\\.|[^()\\])*\))\s*$',
        t,
        flags=re.S,
    )
    if title_match:
        return title_match.group(1)
    return t


def is_external_target(t: str) -> bool:
    t_l = _link_destination(t).lower()
    return (
        t_l.startswith("#")
        or t_l.startswith("http://")
        or t_l.startswith("https://")
        or t_l.startswith("mailto:")
        or t_l.startswith("tel:")
        or "://" in t_l
    )


def normalize_target(t: str) -> str:
    t = _link_destination(t)
    for sep in ("#", "?"):
        if sep in t:
            t = t.split(sep, 1)[0]
    return unquote(t).strip()


def resolve_local_target(md_path: Path, target: str) -> Path | None:
    if target.startswith("/"):
        resolved = (REPO_ROOT / target.lstrip("/")).resolve()
    else:
        resolved = (md_path.parent / target).resolve()
    if not resolved.is_relative_to(REPO_ROOT):
        return None
    return resolved


def outgoing_markdown_targets(md_path: Path, follow_backticks: bool) -> Set[Path]:
    try:
        text = md_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = md_path.read_text(encoding="latin-1")

    body = strip_fenced_code(text)
    code_ranges = inline_code_ranges(body)
    raw_targets: List[str] = iter_inline_links(body, code_ranges)
    if follow_backticks:
        raw_targets.extend(m.group(1) for m in BACKTICK_PATH_RE.finditer(body))

    index_names = {base.lower() for base in INDEX_BASENAMES}
    out: Set[Path] = set()
    for raw in raw_targets:
        dest = _link_destination(raw)
        if is_external_target(dest):
            continue
        target = normalize_target(dest)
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
                "See [note about `foo[0](orphan.md)` here]. "
                "[label `a](b)`](code-label.md) "
                "[sub](sub/) "
                "[angled-mailto](<mailto:user@example.com>) "
                "[angled-anchor](<#sec>)\n"
                "Inline `` ``` `` before fence:\n"
                "```md\n[fenced](orphan.md)\n```\n"
                "````md\n```\n[nested](orphan.md)\n```\n````\n"
                "~~~\n[tilde](orphan.md)\n~~~\n"
                "`foo\n[not-a-link](orphan.md)\nbar`\n"
                "> `quoted\n> [not-a-link](orphan.md)\n> end`\n"
                "an odd ` tick\n\n[after-blank](target.md)\n\nanother ` tick\n"
                '[a [b]](target.md "see [fake](orphan.md)") '
                '[![img](titled.md "inner [fake2](orphan.md)")](target.md "outer [fake3](orphan.md)")\n',
                encoding="utf-8",
            )
            (root / "target.md").write_text("# Target\n", encoding="utf-8")
            (root / "titled.md").write_text("# Titled\n", encoding="utf-8")
            (root / "code-label.md").write_text("# Code Label\n", encoding="utf-8")
            (root / "orphan.md").write_text("# Orphan\n", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "README.MD").write_text("# Sub\n", encoding="utf-8")
            subprocess.run(
                ["git", "add", "Mixed.Md", "target.md", "titled.md", "code-label.md", "orphan.md", "sub/README.MD"],
                cwd=root,
                check=True,
            )
            tracked = [rel(p) for p in tracked_markdown_files()]
            expected_tracked = ["Mixed.Md", "code-label.md", "orphan.md", "sub/README.MD", "target.md", "titled.md"]
            if tracked != expected_tracked:
                failures.append(f"tracked_markdown_files={tracked}, expected {expected_tracked}")
            targets = {rel(p) for p in outgoing_markdown_targets(root / "Mixed.Md", False)}
            expected_targets = {"target.md", "titled.md", "code-label.md", "sub/README.MD"}
            if targets != expected_targets:
                failures.append(f"outgoing_markdown_targets={targets}, expected {expected_targets}")
    finally:
        REPO_ROOT = saved_root
    print("md_reachability_check self-test: " + ("PASS" if not failures else f"FAIL {failures}"))
    return 0 if not failures else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true", help="Run built-in parser/discovery checks and exit.")
    ap.add_argument(
        "--root",
        action="append",
        default=None,
        help="Entry-point markdown file, repo-relative. Repeatable. "
        f"Default: {', '.join(DEFAULT_ROOTS)}",
    )
    ap.add_argument(
        "--follow-backticks",
        action="store_true",
        help="Also treat `path/to/doc.md` in backticks as an edge. Many documents "
        "in this repository name their neighbours this way instead of linking.",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON to stdout.")
    ap.add_argument(
        "--fail-on-orphans",
        action="store_true",
        help="Exit 1 when any file is classified `orphan`.",
    )
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    root_rels = tuple(args.root) if args.root else DEFAULT_ROOTS
    roots: List[Path] = []
    missing_roots: List[str] = []
    for r in root_rels:
        p = (REPO_ROOT / r).resolve()
        if p.is_file():
            roots.append(p)
        else:
            missing_roots.append(r)

    all_md = tracked_markdown_files()
    all_set = {p.resolve() for p in all_md}

    reachable: Set[Path] = set()
    queue: deque[Path] = deque()
    for r in roots:
        if r not in reachable:
            reachable.add(r)
            queue.append(r)

    while queue:
        cur = queue.popleft()
        for nxt in outgoing_markdown_targets(cur, args.follow_backticks):
            if nxt in reachable:
                continue
            reachable.add(nxt)
            queue.append(nxt)

    # Directories that a reader can already be standing in, having followed a
    # link. The repository root is excluded on purpose (see module docstring).
    reachable_dirs = {p.parent for p in reachable if p.parent != REPO_ROOT}

    def browse_covered(p: Path) -> bool:
        for anc in p.parents:
            if anc == REPO_ROOT:
                return False
            if anc in reachable_dirs:
                return True
        return False

    orphans: List[str] = []
    browse_reachable: List[str] = []
    for p in sorted(all_set, key=lambda x: x.as_posix()):
        if p in reachable:
            continue
        if browse_covered(p):
            browse_reachable.append(rel(p))
        else:
            orphans.append(rel(p))

    # Untracked-but-present markdown that IS linked from tracked docs is a
    # separate hazard: the link resolves locally and breaks in a fresh clone.
    # Files inside tracked Git submodules (.gitmodules) are submodule-tracked, not untracked.
    submodules = submodule_prefixes()
    tracked_rels = {rel(p) for p in all_set}
    reachable_untracked = sorted(
        r for r in (rel(p) for p in reachable)
        if r not in tracked_rels and not any(r.startswith(pfx) for pfx in submodules)
    )

    payload: Dict[str, Any] = {
        "generated_utc": utc_now_iso(),
        "roots": list(root_rels),
        "missing_roots": missing_roots,
        "follow_backticks": bool(args.follow_backticks),
        "tracked_markdown_files": len(all_set),
        "reachable_count": len(reachable & all_set),
        "orphan_count": len(orphans),
        "orphans": orphans,
        "browse_reachable": browse_reachable,
        "reachable_but_untracked": reachable_untracked,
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
        if browse_reachable:
            by_dir: Dict[str, int] = {}
            for r in browse_reachable:
                by_dir[r.rsplit("/", 1)[0] if "/" in r else "."] = (
                    by_dir.get(r.rsplit("/", 1)[0] if "/" in r else ".", 0) + 1
                )
            print("  Link-unreachable but browse-covered, by directory (top 15):")
            for d, n in sorted(by_dir.items(), key=lambda kv: -kv[1])[:15]:
                print(f"    {n:5d}  {d}/")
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
