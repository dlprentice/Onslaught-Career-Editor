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
import datetime as _dt
import json
import re
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import unquote

try:
    from tools import md_link_check as _md_parser
except ImportError:
    _TOOLS_DIR = str(Path(__file__).resolve().parent)
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    import md_link_check as _md_parser

REPO_ROOT = Path(__file__).resolve().parents[1]

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
LINK_OPEN_RE = re.compile(r"\[[^\]]*\]\(")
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


_parse_blocks = _md_parser._parse_blocks
strip_fenced_code = _md_parser.strip_fenced_code
_iter_non_code_segments = _md_parser._iter_non_code_segments
_iter_inline_spans = _md_parser._iter_inline_spans
_scan_inline_code_in_span = _md_parser._scan_inline_code_in_span
_inline_code_ranges_from_spans = _md_parser._inline_code_ranges_from_spans
inline_code_ranges = _md_parser.inline_code_ranges
inside_any_range = _md_parser.inside_any_range
_scan_link_target = _md_parser._scan_link_target
_code_span_end = _md_parser._code_span_end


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

    doc = _md_parser._parse_markdown(text)
    code_ranges, ignored_html_ranges, html_tag_ranges = _md_parser._scan_inline_protected(text, doc.spans)
    protected_ranges = sorted(code_ranges + ignored_html_ranges + html_tag_ranges)
    protected_starts = [start for start, _end in protected_ranges]
    excluded = doc.fenced_lines | doc.indented_lines | doc.raw_html_lines
    raw_targets: List[str] = []
    for seg_start, seg_end in _iter_non_code_segments(len(text), doc.parsed_lines, excluded):
        raw_targets.extend(_iter_inline_links_range(text, seg_start, seg_end, protected_ranges, protected_starts))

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
    if follow_backticks:
        for start, end in code_ranges:
            candidate = _md_parser._unwrap_code_span(text[start:end])
            if (
                not candidate
                or candidate != candidate.strip()
                or any(ch in candidate for ch in ("#", "?"))
                or not candidate.lower().endswith(".md")
                or is_external_target(candidate)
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
            # CommonMark/GFM block boundaries must not let an unclosed backtick swallow links in later blocks.
            boundary_cases = [
                ("bullet list", "- odd ` tick\n- real [link](target.md) and another ` tick\n"),
                ("ordered list", "1. odd ` tick\n2. real [link](target.md) and another ` tick\n"),
                ("gfm table rows", "| Col 1 | Col 2 |\n| --- | --- |\n| odd ` tick | [link](target.md) |\n| another ` tick | ok |\n"),
                ("gfm table cells", "| Col 1 | Col 2 |\n| --- | --- |\n| odd ` tick | [link](target.md) and ` tick |\n"),
                ("gfm table in list item", "- | Col 1 | Col 2 |\n  | --- | --- |\n  | odd ` tick | [link](target.md) |\n  | another ` tick | ok |\n"),
                ("tab nested list", "- odd ` tick\n\t- nested [link](target.md) and another ` tick\n"),
                ("thematic break", "odd ` tick\n---\nreal [link](target.md) and another ` tick\n"),
                ("setext underline", "odd ` tick\n===\nreal [link](target.md) and another ` tick\n"),
                ("nested blockquote", "> odd ` tick\n>> [link](target.md) `\n"),
                ("html block", "odd ` tick\n<div>\nreal [link](target.md) and another ` tick\n</div>\n"),
                ("html comment", "odd ` tick\n<!-- comment ` -->\nreal [link](target.md) and another ` tick\n"),
                ("indented code 4 spaces", "    odd ` tick\nreal [link](target.md) and another ` tick\n"),
                ("indented code leading tab", "\todd ` tick\nreal [link](target.md) and another ` tick\n"),
                ("indented code 5 spaces after list marker", "-     odd ` tick\n  real [link](target.md) and another ` tick\n"),
                ("indented code in blockquote", ">     odd ` tick\n> real [link](target.md) and another ` tick\n"),
            ]
            for label, content in boundary_cases:
                case_md = root / f"bound_{label.replace(' ', '_')}.md"
                case_md.write_text(content, encoding="utf-8")
                got = {rel(p) for p in outgoing_markdown_targets(case_md, False)}
                if got != {"target.md"}:
                    failures.append(f"boundary {label}: outgoing={got}, expected {{'target.md'}}")
            # Valid multi-line inline code span inside a list item and escaped pipe in table cell stay ignored.
            valid_md = root / "valid_code.md"
            valid_md.write_text(
                "- `foo\n  [not-a-link](orphan.md)\n  bar`\n\n"
                "| Col 1 | Col 2 |\n| --- | --- |\n| `a \\| [not-a-link](orphan.md)` | [ok](target.md) |\n",
                encoding="utf-8",
            )
            got_valid = {rel(p) for p in outgoing_markdown_targets(valid_md, False)}
            if got_valid != {"target.md"}:
                failures.append(f"valid_code: outgoing={got_valid}, expected {{'target.md'}}")
            # Nested list/blockquote fences, HTML blocks, and indented code must not leak false reachability edges.
            nested_ignore_cases = [
                ("ordered list fence", "10. ```\n    code\n    ```\n\n`foo\n[not-a-link](orphan.md)\nbar`\n"),
                ("ordered list fence same item", "10. ```\n    code\n    ```\n    `foo\n    [not-a-link](orphan.md)\n    bar`\n"),
                ("nested list fence", "- outer\n  - ```\n    code\n    ```\n\n`inline [not-a-link](orphan.md)`\n"),
                ("indented fence in ordered item", "10. item\n\n    ```\n    code\n    ```\n\n`inline [not-a-link](orphan.md)`\n"),
                ("unclosed list fence dedent", "- ```\n  code\n\nreal `inline [not-a-link](orphan.md)`\n"),
                ("list blockquote fence", "- > ```\n  > code\n  > ```\n\n`inline [not-a-link](orphan.md)`\n"),
                ("list blockquote unclosed fence dedent", "- > ```\n  > code\n  `inline [not-a-link](orphan.md)`\n"),
                ("link inside list fence", "- ```\n  [not-a-link](orphan.md)\n  ```\n"),
                ("link inside indented code", "    [not-a-link](orphan.md)\n"),
                ("list blockquote html block", "- > <div>\n  > foo\n- `inline [not-a-link](orphan.md)`\n"),
                ("list html comment dedent", "- <!--\n  comment\n\nreal `inline [not-a-link](orphan.md)`\n"),
                ("list blockquote html dedent to list", "- > <div>\n  > foo\n  `inline [not-a-link](orphan.md)`\n"),
                ("multiline html comment", "<!--\n[not-a-link](orphan.md)\n-->\n"),
                ("singleline html comment", "<!-- [not-a-link](orphan.md) -->\n"),
                ("inline html comment", "Prose <!-- [not-a-link](orphan.md) --> text\n"),
                ("pre html block", "<pre>\n[not-a-link](orphan.md)\n</pre>\n"),
                ("script html block", "<script>\n[not-a-link](orphan.md)\n</script>\n"),
                ("style html block", "<style>\n[not-a-link](orphan.md)\n</style>\n"),
                ("textarea html block", "<textarea>\n[not-a-link](orphan.md)\n</textarea>\n"),
                ("div inline code", "<div>\n`inline [not-a-link](orphan.md)`\n</div>\n"),
                ("details summary inline code", "<details>\n<summary>`[not-a-link](orphan.md)`</summary>\n</details>\n"),
                ("div nested comment", "<div>\n<!--\n[not-a-link](orphan.md)\n-->\n</div>\n"),
                ("div nested pre", "<div>\n<pre>\n[not-a-link](orphan.md)\n</pre>\n</div>\n"),
                ("html attr fake link", '<a title="[fake](orphan.md)">ok</a>\n'),
                ("type2 trailing link suppressed", "<!-- note --> [not-a-link](orphan.md)\n"),
                ("type1 trailing link suppressed", "<pre>code</pre> [not-a-link](orphan.md)\n"),
            ]
            for label, content in nested_ignore_cases:
                case_md = root / f"nested_{label.replace(' ', '_')}.md"
                case_md.write_text(content, encoding="utf-8")
                got = {rel(p) for p in outgoing_markdown_targets(case_md, False)}
                if got != set():
                    failures.append(f"nested_ignore {label}: outgoing={got}, expected set()")
            # Inline HTML attributes and link titles with backticks or comment openers must not hide real links.
            for label, content in (
                ("html attr tick", '<a title="`">ok</a> [real](target.md) `\n'),
                ("html attr comment open", '<span title="<!--"> [real](target.md) -->\n'),
                ("link title tick", '[first](titled.md "see `") [real](target.md) `\n'),
                ("link title comment open", '[first](titled.md "see <!--") [real](target.md) -->\n'),
                ("empty label link", '[](target.md)\n'),
            ):
                case_md = root / f"inline_html_{label.replace(' ', '_')}.md"
                case_md.write_text(content, encoding="utf-8")
                got = {rel(p) for p in outgoing_markdown_targets(case_md, False)}
                expected_inline = {"titled.md", "target.md"} if label.startswith("link title") else {"target.md"}
                if got != expected_inline:
                    failures.append(f"inline_html {label}: outgoing={got}, expected {expected_inline}")
            # Under follow_backticks=True, HTML comments, raw HTML blocks, and indented code must not leak reachability,
            # while genuine inline backtick paths in prose and HTML containers still resolve.
            bt_ignore_cases = [
                ("comment backtick multiline", "<!--\n`orphan.md`\n-->\n"),
                ("comment backtick singleline", "<!-- `orphan.md` -->\n"),
                ("inline comment backtick", "Prose <!-- `orphan.md` --> text\n"),
                ("pre backtick", "<pre>\n`orphan.md`\n</pre>\n"),
                ("script backtick", "<script>\n`orphan.md`\n</script>\n"),
                ("div nested comment backtick", "<div>\n<!-- `orphan.md` -->\n</div>\n"),
                ("indented code backtick", "    `orphan.md`\n"),
                ("prose between code spans", "See `x` orphan.md`y`\n"),
                ("escaped backtick", "See \\`orphan.md` here\n"),
                ("double tick snippet", "See ``a `orphan.md` b`` here\n"),
                ("html attr backtick", '<a title="`orphan.md`">ok</a>\n'),
                ("link title backtick", '[ok](#top "see `orphan.md`")\n'),
                ("unbalanced space backtick", "See ` orphan.md` here\n"),
                ("anchor in backtick", "See `orphan.md#other.md` here\n"),
            ]
            for label, content in bt_ignore_cases:
                case_md = root / f"bt_ignore_{label.replace(' ', '_')}.md"
                case_md.write_text(content, encoding="utf-8")
                got = {rel(p) for p in outgoing_markdown_targets(case_md, True)}
                if got != set():
                    failures.append(f"bt_ignore {label}: outgoing={got}, expected set()")
            bt_live = root / "bt_live.md"
            bt_live.write_text(
                "See `target.md` and `` titled.md `` and <a title=\"`\">ok</a> `code-label.md` `\n\n"
                "<div>\n``\nsub/README.MD\n``\n</div>\n",
                encoding="utf-8",
            )
            got_bt_live = {rel(p) for p in outgoing_markdown_targets(bt_live, True)}
            if got_bt_live != {"target.md", "titled.md", "code-label.md", "sub/README.MD"}:
                failures.append(
                    f"bt_live: outgoing={got_bt_live}, expected {{'target.md', 'titled.md', 'code-label.md', 'sub/README.MD'}}"
                )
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
