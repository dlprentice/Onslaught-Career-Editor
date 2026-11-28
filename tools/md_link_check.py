#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""
Repo-wide OFFLINE markdown link check.

Goal: catch broken *local* links (relative paths) and broken heading anchors early.

Notes:
- External links (http/https/mailto/etc.) are ignored.
- An anchor (`file.md#heading` or `#heading`) is checked against the headings of the
  Markdown file it names, by GitHub's slug rule (lower case, punctuation dropped, spaces
  to hyphens, a repeated heading numbered -1, -2) and against `id=` / `name=` attributes
  of raw HTML. Line anchors (`#L12`) and anchors into files that are not Markdown are not
  checked. Setext headings (underlined with === or ---) are not read as anchors.
- A link into a submodule declared in `.gitmodules` that this clone has not initialised cannot be resolved. Such a link is
  neither counted as broken nor silently passed: the run names each skipped submodule and the number of links skipped, and
  `--require-submodules` turns the skip into a failure.
- This is best-effort and intentionally conservative.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
LINK_OPEN_RE = re.compile(r"\[[^\]]+\]\(")
ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
HTML_ANCHOR_RE = re.compile(r"""<[^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)
LINE_ANCHOR_RE = re.compile(r"^L\d+(?:C\d+)?(?:-L\d+(?:C\d+)?)?$")
PUBLIC_CORE_MARKDOWN = (
    "README.MD",
    "GOAL.md",
    "PROGRAM.md",
    "PROJECT-INDEX.md",
    "CURRENT_CAPABILITIES.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "VALIDATION.md",
    "lore/_index.md",
    "tools/README.md",
)


# The frozen copy (reverse-engineering/) may not be edited, and many of its links point at dated sections that
# moved out of VALIDATION.md. A link from a frozen file into a moved file is accepted when the anchor exists in the new home;
# every other document must link to the new home directly. rebuild/ was a frozen copy too until 2026-11-11; it holds a pointer
# page now, which is checked like any live document.
FROZEN_PREFIXES = ("reverse-engineering/",)
MOVED_ANCHOR_HOMES = {"VALIDATION.md": "VALIDATION-HISTORY.md"}

# Frozen reverse-engineering pages link into rebuild/ and may not be edited, so those links cannot be repointed.
# Accepted only for these exact (page, target) pairs and only when the target is no longer in the
# working tree: any other frozen page, any other rebuild/ path and every live document must link to the real home. The
# value is the file's new home in tools/ (accepted while it exists), or None for a path that only the archive tag still holds.
# The accepted links stay relative, so on GitHub at main they lead to a missing page; the tag URL form is
# https://github.com/dlprentice/Onslaught-Career-Editor/blob/<tag>/<path>.
ARCHIVE_TAG = "archive/20261111-rebuild-frozen-copy"
_MOVED = "rebuild/tools/cmsh_static_preview.py"
FROZEN_LINKS_TO_REBUILD = {
    ("reverse-engineering/REVIEW-PROTOCOL.md", "rebuild/PROVENANCE.md"): None,
    ("reverse-engineering/asset-formats/cmsh-matrix-normal-deformation.md", _MOVED): "tools/cmsh_static_preview.py",
    ("reverse-engineering/asset-formats/cmsh-matrix-palette-skinning.md", _MOVED): "tools/cmsh_static_preview.py",
    ("reverse-engineering/asset-formats/cmsh-mesh.md", _MOVED): "tools/cmsh_static_preview.py",
    ("reverse-engineering/asset-formats/particle-par.md", "rebuild/OnslaughtRebuild.Client/ParticleSetFile.cs"): None,
    ("reverse-engineering/asset-formats/particle-par.md", "rebuild/OnslaughtRebuild.Client.Tests/ParticleSetTests.cs"): None,
    ("reverse-engineering/binary-analysis/functions/DXTrees.cpp.md", "rebuild/OnslaughtRebuild.Godot/Assets/Level100/README.md"): None,
    ("reverse-engineering/binary-analysis/functions/game.cpp/CGame__InitRestartLoop.md", "rebuild/OnslaughtRebuild.Core/RetailEventScheduler.cs"): None,
    ("reverse-engineering/binary-analysis/pc-native-source-coordinates-2026-08-12.md", "rebuild/PROVENANCE.md"): None,
    ("reverse-engineering/game-mechanics/world-110-initial-constructor-seeds.md", "rebuild/tools/materialize_retail_assets.py"): None,
    ("reverse-engineering/game-mechanics/world-110-player-start-admission.md", "rebuild/tools/materialize_retail_assets_tests.py"): None,
    ("reverse-engineering/source-code/_index.md", "rebuild/PROVENANCE.md"): None,
    ("reverse-engineering/source-code/io/event-system.md", "rebuild/OnslaughtRebuild.Core/RetailEventScheduler.cs"): None,
    ("reverse-engineering/source-code/io/event-system.md", "rebuild/OnslaughtRebuild.Core/RetailActiveReaderGraph.cs"): None,
    ("reverse-engineering/source-code/stuart-source-synthesis.md", "rebuild/PROVENANCE.md"): None,
}
ARCHIVED_TREE_PRESENT = "rebuild/OnslaughtRebuild.slnx"  # exists only while the whole tree is still in the working tree
ARCHIVED_TREE_TARGETS = frozenset(target for (_page, target), home in FROZEN_LINKS_TO_REBUILD.items() if home is None)


def relocated_target_accepted(from_rel: str, resolved: Path, root: Path) -> bool:
    """A frozen page's link to a path that moved to tools/ (the new home exists) or that only the archive tag holds,
    accepted for the exact (page, target) pairs in FROZEN_LINKS_TO_REBUILD."""
    root = root.resolve()
    if not resolved.is_relative_to(root):
        return False
    key = (from_rel, resolved.relative_to(root).as_posix())
    if key not in FROZEN_LINKS_TO_REBUILD:
        return False
    home = FROZEN_LINKS_TO_REBUILD[key]
    return home is None or (root / home).exists()


def archived_target_problems(root: Path) -> List[str]:
    """Why the archive-tag allowance cannot be trusted, or []. While the whole tree is still in the working tree every
    allowed path must be in it (so the list holds no typo); when the tag exists in this clone every allowed path must be
    in the tag's tree. A clone without the tag cannot check the second, and says so by returning nothing."""
    problems: List[str] = []
    if (root / ARCHIVED_TREE_PRESENT).exists():
        problems += [f"{rel} is allowed as archived but is not in the tree" for rel in sorted(ARCHIVED_TREE_TARGETS) if not (root / rel).exists()]
    if (root / "reverse-engineering").is_dir() and any((root / "reverse-engineering").rglob("*.md")):
        problems += [f"{page} is named in FROZEN_LINKS_TO_REBUILD but is not in the tree"
                     for page in sorted({page for page, _target in FROZEN_LINKS_TO_REBUILD}) if not (root / page).is_file()]
    try:
        tag = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{ARCHIVE_TAG}^{{commit}}"], cwd=root,
                             capture_output=True, text=True).stdout.strip()
        if tag:
            for rel in sorted(ARCHIVED_TREE_TARGETS):
                if subprocess.run(["git", "cat-file", "-e", f"{tag}:{rel}"], cwd=root, capture_output=True).returncode != 0:
                    problems.append(f"{rel} is allowed as archived but is not in the tree of tag {ARCHIVE_TAG}")
    except FileNotFoundError:
        pass
    return problems


def uninitialised_submodules(root: Path) -> Dict[str, Path]:
    """Submodule paths declared in root/.gitmodules whose checkout is absent: {declared path: directory}."""
    gitmodules = root / ".gitmodules"
    if not gitmodules.is_file():
        return {}
    declared = re.findall(r"^\s*path\s*=\s*(\S+)\s*$", read_text(gitmodules), flags=re.M)
    return {rel: (root / rel).resolve() for rel in declared if not (root / rel / ".git").exists()}


def utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_markdown_name(name: str) -> bool:
    """Markdown by extension, in any case: README.MD was once skipped because of its case."""
    return name.lower().endswith(".md")


def iter_filesystem_markdown_files() -> List[Path]:
    files: List[Path] = []
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file() or not is_markdown_name(p.name) or not include_markdown_path(p):
            continue
        files.append(p)
    files.sort(key=lambda x: x.as_posix())
    return files


def include_markdown_path(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT).as_posix()
    for prefix in (
        ".git/",
        ".venv/",
        ".pytest_cache/",
        ".worktrees/",
        "node_modules/",
        "release/artifacts/",
        ".artifacts/",
        "local-data/",
        "local-lab/",
        "references/",
        "wave_",
    ):
        if rel.startswith(prefix):
            return False
    if "/bin/" in rel or "/obj/" in rel:
        return False
    return True


def iter_markdown_files(scope: str = "all") -> List[Path]:
    if scope == "public-core":
        return sorted(
            [REPO_ROOT / rel for rel in PUBLIC_CORE_MARKDOWN if (REPO_ROOT / rel).is_file()],
            key=lambda x: x.as_posix(),
        )

    try:
        result = subprocess.run(
            ["git", "ls-files", "--", ":(icase)*.md"],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        files = [REPO_ROOT / line for line in result.stdout.splitlines() if line.strip()]
        files = [p for p in files if p.is_file() and is_markdown_name(p.name) and include_markdown_path(p)]
        files.sort(key=lambda x: x.as_posix())
        if files:
            return files
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass

    return iter_filesystem_markdown_files()


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")
_ATX_START_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_ORDERED_MARKER_RE = re.compile(r"^(?P<num>\d{1,9})[.)](?:[ \t]|$)")
_TABLE_DELIM_CELL_RE = re.compile(r"^[ \t]*:?-{1,}:?[ \t]*$")
_HTML_TYPE1_START_RE = re.compile(r"^ {0,3}<(?:pre|script|style|textarea)(?:[ \t>]|$)", re.I)
_HTML_TYPE1_END_RE = re.compile(r"</(?:pre|script|style|textarea)>", re.I)
_HTML_TYPE2_START_RE = re.compile(r"^ {0,3}<!--")
_HTML_TYPE3_START_RE = re.compile(r"^ {0,3}<\?")
_HTML_TYPE4_START_RE = re.compile(r"^ {0,3}<![A-Za-z]")
_HTML_TYPE5_START_RE = re.compile(r"^ {0,3}<!\[CDATA\[")
_HTML_TYPE6_START_RE = re.compile(
    r"^ {0,3}</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|"
    r"dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    r"h1|h2|h3|h4|h5|h6|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|"
    r"ol|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul)"
    r"(?:[ \t]|/?>|$)",
    re.I,
)
_HTML_ATTR_PATTERN = (
    r"""[ \t\r\n]+[A-Za-z_:][A-Za-z0-9_.:-]*"""
    r"""(?:[ \t\r\n]*=[ \t\r\n]*(?:[^\s"'=<>`]+|'[^']*'|"[^"]*"))?"""
)
_HTML_OPEN_TAG_RE = re.compile(rf"<[A-Za-z][A-Za-z0-9-]*(?:{_HTML_ATTR_PATTERN})*[ \t\r\n]*/?>")
_HTML_CLOSE_TAG_RE = re.compile(r"</[A-Za-z][A-Za-z0-9-]*[ \t\r\n]*>")
_HTML_DECL_RE = re.compile(r"<![A-Za-z]+[ \t\r\n]+[^>]*>")
_HTML_TAG_ATTR_ITER_RE = re.compile(
    r"""[ \t\r\n]+([A-Za-z_:][A-Za-z0-9_.:-]*)(?:[ \t\r\n]*=[ \t\r\n]*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?"""
)
_INLINE_RAW_HTML_OPEN_RE = re.compile(
    rf"<(pre|script|style|textarea)(?:{_HTML_ATTR_PATTERN})*[ \t\r\n]*/?>",
    re.I,
)
_HTML_TYPE7_START_RE = re.compile(
    r"^ {0,3}(?:<(?!(?i:pre|script|style|textarea)(?![A-Za-z0-9-]))[A-Za-z][A-Za-z0-9-]*"
    r"(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"(?:[ \t]*=[ \t]*(?:[^\s\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*[ \t]*/?>"
    r"|</(?!(?i:pre|script|style|textarea)(?![A-Za-z0-9-]))[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)
_HTML_TAG_OR_ESCAPE_RE = re.compile(
    rf"\\.|<!--(?:>|->|.*?-->)|<!\[CDATA\[.*?\]\]>|<![A-Za-z]+\s+[^>]*>|<\?.*?\?>|{_HTML_OPEN_TAG_RE.pattern}|{_HTML_CLOSE_TAG_RE.pattern}",
    re.S,
)
_ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


@dataclass
class _BlockQuote:
    pass


@dataclass
class _ListItem:
    indent: int
    empty_first_line: bool = False


def _peek_indent(raw: str, idx: int, col: int, pad: int) -> Tuple[int, int, int]:
    """Return ``(indent_cols, next_idx, next_col)`` for leading spaces/tabs from cursor ``(idx, col, pad)``.

    Invariant: ``col + pad`` is always the exact 0-based column of ``raw[idx]`` (4-space tab stops).
    """
    c = col + pad
    j = idx
    n = len(raw)
    while j < n:
        ch = raw[j]
        if ch == " ":
            c += 1
            j += 1
        elif ch == "\t":
            c += 4 - (c % 4)
            j += 1
        else:
            break
    return c - col, j, c


def _advance_cols(raw: str, idx: int, col: int, pad: int, target_cols: int) -> Tuple[int, int, int] | None:
    """Consume exactly ``target_cols`` columns of leading spaces/tabs from cursor ``(idx, col, pad)``."""
    if target_cols <= 0:
        return idx, col, pad
    if pad >= target_cols:
        return idx, col + target_cols, pad - target_cols
    need = target_cols - pad
    c = col + pad
    j = idx
    n = len(raw)
    while j < n and need > 0:
        ch = raw[j]
        if ch == " ":
            c += 1
            j += 1
            need -= 1
        elif ch == "\t":
            step = 4 - (c % 4)
            c += step
            j += 1
            if step >= need:
                return j, col + target_cols, step - need
            need -= step
        else:
            return None
    if need > 0:
        return None
    return j, col + target_cols, 0


def _match_bq_marker(raw: str, idx: int, col: int, pad: int) -> Tuple[int, int, int] | None:
    """Match a CommonMark blockquote marker (0..3 leading cols + ``>`` + optional 1 column of space/tab)."""
    indent, j, c = _peek_indent(raw, idx, col, pad)
    if indent > 3 or j >= len(raw) or raw[j] != ">":
        return None
    j += 1
    c += 1
    if j < len(raw):
        if raw[j] == " ":
            return j + 1, c + 1, 0
        if raw[j] == "\t":
            step = 4 - (c % 4)
            return j + 1, c + 1, step - 1
    return j, c, 0


def _is_fence_open(tail: str) -> Tuple[str, int] | None:
    m = _FENCE_OPEN_RE.match(tail)
    if not m:
        return None
    fence = m.group("fence")
    if fence[0] == "`" and "`" in m.group("info"):
        return None
    return fence[0], len(fence)


def _html_block_type(tail: str, *, in_paragraph: bool) -> int | None:
    if _HTML_TYPE1_START_RE.match(tail):
        return 1
    if _HTML_TYPE2_START_RE.match(tail):
        return 2
    if _HTML_TYPE3_START_RE.match(tail):
        return 3
    if _HTML_TYPE4_START_RE.match(tail):
        return 4
    if _HTML_TYPE5_START_RE.match(tail):
        return 5
    if _HTML_TYPE6_START_RE.match(tail):
        return 6
    if not in_paragraph and _HTML_TYPE7_START_RE.match(tail):
        return 7
    return None


def _html_block_end_offset(html_type: int, content: str) -> int | None:
    """Return the end index just past the closing delimiter in ``content`` for a Type 1-5 HTML block, or None."""
    if html_type == 1:
        m = _HTML_TYPE1_END_RE.search(content)
        return m.end() if m is not None else None
    if html_type == 2:
        idx = content.find("-->")
        return idx + 3 if idx >= 0 else None
    if html_type == 3:
        idx = content.find("?>")
        return idx + 2 if idx >= 0 else None
    if html_type == 4:
        idx = content.find(">")
        return idx + 1 if idx >= 0 else None
    if html_type == 5:
        idx = content.find("]]>")
        return idx + 3 if idx >= 0 else None
    return None


def _html_block_ends(html_type: int, content: str) -> bool:
    if html_type in (1, 2, 3, 4, 5):
        return _html_block_end_offset(html_type, content) is not None
    return not content.strip()


def _match_list_marker_cursor(
    raw: str,
    idx: int,
    col: int,
    pad: int,
    *,
    allow_empty: bool,
    allow_any_number: bool,
) -> Tuple[int, int, int, int, bool] | None:
    """Match a CommonMark bullet/ordered list marker at cursor ``(idx, col, pad)``.

    Returns ``(item_indent, next_idx, next_col, next_pad, rest_is_blank)`` or None.
    Per CommonMark §5.2, if 5+ columns of space/tab follow the marker on a non-blank line,
    only 1 column belongs to the list marker and the remaining >=4 columns start an indented code block.
    """
    indent, j, c = _peek_indent(raw, idx, col, pad)
    if indent > 3 or j >= len(raw):
        return None
    tail = raw[j:]
    if _THEMATIC_BREAK_RE.match(tail):
        return None
    ch = raw[j]
    if ch in "-+*":
        marker_width = 1
        marker_end = j + 1
        if marker_end < len(raw) and raw[marker_end] not in " \t":
            return None
    else:
        m = _ORDERED_MARKER_RE.match(tail)
        if not m:
            return None
        if not allow_any_number and m.group("num") != "1":
            return None
        marker_width = len(m.group("num")) + 1
        marker_end = j + marker_width
    c_after = c + marker_width
    ws_cols, content_idx, content_col = _peek_indent(raw, marker_end, c_after, 0)
    if content_idx >= len(raw):
        if not allow_empty:
            return None
        return indent + marker_width + 1, len(raw), content_col, 0, True
    if ws_cols >= 5:
        item_indent = indent + marker_width + 1
        advanced = _advance_cols(raw, marker_end, c_after, 0, 1)
        assert advanced is not None
        return item_indent, advanced[0], advanced[1], advanced[2], False
    return indent + marker_width + ws_cols, content_idx, content_col, 0, False


def _match_containers_exact(
    raw: str,
    containers: List[_BlockQuote | _ListItem],
) -> Tuple[int, int, int] | None:
    """Match every container in ``containers`` on a non-blank line, or return None."""
    idx, col, pad = 0, 0, 0
    for container in containers:
        if isinstance(container, _BlockQuote):
            nxt = _match_bq_marker(raw, idx, col, pad)
            if nxt is None:
                return None
            idx, col, pad = nxt
        else:
            if not raw[idx:].strip():
                return None
            nxt = _advance_cols(raw, idx, col, pad, container.indent)
            if nxt is None:
                return None
            idx, col, pad = nxt
    if not raw[idx:].strip():
        return None
    return idx, col, pad


def _is_escaped_at(text: str, index: int) -> bool:
    slashes = 0
    k = index - 1
    while k >= 0 and text[k] == "\\":
        slashes += 1
        k -= 1
    return (slashes & 1) == 1


def _table_cell_ranges(line: str, base_offset: int) -> List[Tuple[int, int]]:
    """Split a GFM pipe-table row into cell character ranges (splitting on unescaped '|')."""
    lo = 0
    hi = len(line)
    while lo < hi and line[lo] in " \t":
        lo += 1
    while hi > lo and line[hi - 1] in " \t":
        hi -= 1
    if lo < hi and line[lo] == "|":
        lo += 1
    if hi > lo and line[hi - 1] == "|" and not _is_escaped_at(line, hi - 1):
        hi -= 1
    cells: List[Tuple[int, int]] = []
    cell_start = lo
    for idx in range(lo, hi):
        if line[idx] == "|" and not _is_escaped_at(line, idx):
            cells.append((base_offset + cell_start, base_offset + idx))
            cell_start = idx + 1
    cells.append((base_offset + cell_start, base_offset + hi))
    return cells


def _table_delimiter_columns(content: str) -> int | None:
    """If ``content`` is a GFM table delimiter row (containing '|'), return its column count; else None."""
    if "|" not in content or content.startswith("    ") or content.startswith("\t"):
        return None
    if any(ch not in "-:| \t" for ch in content):
        return None
    cells = _table_cell_ranges(content, 0)
    if not cells:
        return None
    if all(_TABLE_DELIM_CELL_RE.match(content[s:e]) for s, e in cells):
        return len(cells)
    return None


@dataclass
class _ParsedDocument:
    spans: List[Tuple[int, int]]
    fenced_lines: Set[int]
    indented_lines: Set[int]
    raw_html_lines: Set[int]
    raw_html_ranges: List[Tuple[int, int]]
    raw_html_trailing_spans: List[Tuple[int, int]]
    atx_headings: List[str]
    parsed_lines: List[Tuple[int, int, int, str, str]]


def _parse_markdown(text: str) -> _ParsedDocument:
    """Parse CommonMark/GFM container and leaf blocks, tracking inline spans, code/raw-HTML lines, and ATX headings."""
    parsed_lines: List[Tuple[int, int, int, str, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        if nl < 0:
            parsed_lines.append((pos, n, n, text[pos:n], ""))
            break
        raw_end = nl + 1
        if nl > pos and text[nl - 1] == "\r":
            parsed_lines.append((pos, nl - 1, raw_end, text[pos:nl - 1], "\r\n"))
        else:
            parsed_lines.append((pos, nl, raw_end, text[pos:nl], "\n"))
        pos = raw_end

    spans: List[Tuple[int, int]] = []
    fenced_lines: Set[int] = set()
    indented_lines: Set[int] = set()
    raw_html_lines: Set[int] = set()
    raw_html_ranges: List[Tuple[int, int]] = []
    raw_html_trailing_spans: List[Tuple[int, int]] = []
    atx_headings: List[str] = []
    containers: List[_BlockQuote | _ListItem] = []
    leaf_kind: str | None = None
    para_start = 0
    para_end = 0
    html_start = 0
    html_end = 0
    fence_char = ""
    fence_len = 0
    html_type = 0

    def record_raw_html_line(
        line_idx: int,
        l_start: int,
        l_end: int,
        search_start: int,
        search_text: str,
        htype: int,
    ) -> bool:
        raw_html_lines.add(line_idx)
        end_rel = _html_block_end_offset(htype, search_text)
        if end_rel is not None:
            close_end = search_start + end_rel
            if l_start < close_end:
                raw_html_ranges.append((l_start, close_end))
            if close_end < l_end:
                raw_html_trailing_spans.append((close_end, l_end))
            return True
        if l_start < l_end:
            raw_html_ranges.append((l_start, l_end))
        return False

    def close_para() -> None:
        nonlocal leaf_kind
        if leaf_kind == "para":
            spans.append((para_start, para_end))
            leaf_kind = None

    def close_html() -> None:
        nonlocal leaf_kind
        if leaf_kind == "html":
            if html_type in (6, 7):
                spans.append((html_start, html_end))
            leaf_kind = None

    def mark_non_empty(count: int) -> None:
        for k in range(count):
            c = containers[k]
            if isinstance(c, _ListItem):
                c.empty_first_line = False

    def try_consume_table(
        header_idx: int,
        header_tail: str,
        header_offset: int,
        active_containers: List[_BlockQuote | _ListItem],
    ) -> int | None:
        if header_idx + 1 >= len(parsed_lines):
            return None
        _next_start, _next_end, _next_raw_end, next_raw, _next_eol = parsed_lines[header_idx + 1]
        next_cur = _match_containers_exact(next_raw, active_containers)
        if next_cur is None:
            return None
        next_indent, next_content_idx, _next_col = _peek_indent(next_raw, *next_cur)
        if next_indent >= 4:
            return None
        delim_cols = _table_delimiter_columns(next_raw[next_content_idx:])
        if delim_cols is None:
            return None
        header_cells = _table_cell_ranges(header_tail, header_offset)
        if len(header_cells) != delim_cols:
            return None
        close_para()
        spans.extend(header_cells)
        in_list = any(isinstance(c, _ListItem) for c in active_containers)
        j = header_idx + 2
        while j < len(parsed_lines):
            row_start, _row_end, _row_raw_end, row_raw, _row_eol = parsed_lines[j]
            row_cur = _match_containers_exact(row_raw, active_containers)
            if row_cur is None:
                break
            row_indent, row_content_idx, _row_col = _peek_indent(row_raw, *row_cur)
            row_tail = row_raw[row_content_idx:]
            if row_indent <= 3 and (
                _match_bq_marker(row_raw, *row_cur) is not None
                or _ATX_START_RE.match(row_tail)
                or _THEMATIC_BREAK_RE.match(row_tail)
                or _is_fence_open(row_tail) is not None
                or _html_block_type(row_tail, in_paragraph=True) is not None
                or _match_list_marker_cursor(row_raw, *row_cur, allow_empty=False, allow_any_number=in_list) is not None
            ):
                break
            spans.extend(_table_cell_ranges(row_tail, row_start + row_content_idx))
            j += 1
        return j

    i = 0
    total = len(parsed_lines)
    while i < total:
        line_start, line_end, _raw_end, raw, _eol = parsed_lines[i]
        idx, col, pad = 0, 0, 0

        # Phase 1: match existing open containers from outermost to innermost.
        matched = 0
        for container in containers:
            if isinstance(container, _BlockQuote):
                nxt = _match_bq_marker(raw, idx, col, pad)
                if nxt is None:
                    break
                idx, col, pad = nxt
                matched += 1
            else:
                if not raw[idx:].strip():
                    if container.empty_first_line:
                        break
                    matched += 1
                else:
                    nxt = _advance_cols(raw, idx, col, pad, container.indent)
                    if nxt is None:
                        break
                    idx, col, pad = nxt
                    matched += 1

        all_matched = matched == len(containers)

        # Phase 2: continue or close an open non-paragraph leaf block.
        if leaf_kind == "fence":
            if all_matched:
                fenced_lines.add(i)
                indent, content_idx, _c = _peek_indent(raw, idx, col, pad)
                if indent <= 3:
                    close_m = _FENCE_CLOSE_RE.match(raw[content_idx:])
                    if close_m and close_m.group("fence")[0] == fence_char and len(close_m.group("fence")) >= fence_len:
                        leaf_kind = None
                i += 1
                continue
            leaf_kind = None
            del containers[matched:]
            all_matched = True
        elif leaf_kind == "html":
            if all_matched:
                rest = (" " * pad) + raw[idx:]
                if html_type in (6, 7):
                    if not rest.strip():
                        close_html()
                    else:
                        html_end = line_end
                else:
                    if record_raw_html_line(i, line_start, line_end, line_start + idx, raw[idx:], html_type):
                        leaf_kind = None
                i += 1
                continue
            close_html()
            del containers[matched:]
            all_matched = True
        elif leaf_kind == "indented":
            if all_matched:
                if not raw[idx:].strip():
                    leaf_kind = None
                    i += 1
                    continue
                indent, _content_idx, _c = _peek_indent(raw, idx, col, pad)
                if indent >= 4:
                    indented_lines.add(i)
                    i += 1
                    continue
                leaf_kind = None
            else:
                leaf_kind = None
                del containers[matched:]
                all_matched = True

        # Blank line closes any open paragraph and any unmatched containers.
        if not raw[idx:].strip():
            close_para()
            del containers[matched:]
            i += 1
            continue

        # Phase 3: open any new nested containers on this line.
        opened_containers: List[_BlockQuote | _ListItem] = []
        cur_in_para = leaf_kind == "para"
        cur_sibling_list = cur_in_para and not all_matched and isinstance(containers[matched], _ListItem)
        while True:
            indent, _content_idx, _c = _peek_indent(raw, idx, col, pad)
            if indent >= 4:
                break
            bq_next = _match_bq_marker(raw, idx, col, pad)
            if bq_next is not None:
                idx, col, pad = bq_next
                opened_containers.append(_BlockQuote())
                cur_in_para = False
                cur_sibling_list = False
                continue
            lm = _match_list_marker_cursor(
                raw,
                idx,
                col,
                pad,
                allow_empty=(not cur_in_para or cur_sibling_list),
                allow_any_number=(not cur_in_para or cur_sibling_list),
            )
            if lm is not None:
                item_indent, next_idx, next_col, next_pad, rest_blank = lm
                idx, col, pad = next_idx, next_col, next_pad
                opened_containers.append(_ListItem(item_indent, empty_first_line=rest_blank))
                cur_in_para = False
                cur_sibling_list = False
                if rest_blank:
                    break
                continue
            break

        if opened_containers:
            close_para()
            mark_non_empty(matched)
            del containers[matched:]
            containers.extend(opened_containers)
            matched = len(containers)
            all_matched = True
            if not raw[idx:].strip():
                i += 1
                continue

        # Phase 4: identify or continue a leaf block on the remainder of the line.
        indent, content_idx, _c = _peek_indent(raw, idx, col, pad)
        tail = raw[content_idx:]
        tail_offset = line_start + content_idx

        if leaf_kind is None and indent >= 4:
            mark_non_empty(matched)
            del containers[matched:]
            leaf_kind = "indented"
            indented_lines.add(i)
            i += 1
            continue

        if indent <= 3:
            fence = _is_fence_open(tail)
            if fence is not None:
                close_para()
                mark_non_empty(matched)
                del containers[matched:]
                fence_char, fence_len = fence
                leaf_kind = "fence"
                fenced_lines.add(i)
                i += 1
                continue

            if leaf_kind == "para" and all_matched and not opened_containers and _SETEXT_UNDERLINE_RE.match(tail):
                close_para()
                i += 1
                continue

            if _THEMATIC_BREAK_RE.match(tail):
                close_para()
                mark_non_empty(matched)
                del containers[matched:]
                i += 1
                continue

            if _ATX_START_RE.match(tail):
                close_para()
                mark_non_empty(matched)
                del containers[matched:]
                spans.append((tail_offset, line_end))
                atx_headings.append(tail)
                i += 1
                continue

            ht = _html_block_type(tail, in_paragraph=(leaf_kind == "para"))
            if ht is not None:
                close_para()
                mark_non_empty(matched)
                del containers[matched:]
                if ht in (1, 2, 3, 4, 5):
                    if record_raw_html_line(i, line_start, line_end, tail_offset, tail, ht):
                        leaf_kind = None
                    else:
                        leaf_kind = "html"
                        html_type = ht
                else:
                    leaf_kind = "html"
                    html_type = ht
                    html_start = tail_offset
                    html_end = line_end
                i += 1
                continue

            table_next = try_consume_table(i, tail, tail_offset, containers[:matched])
            if table_next is not None:
                mark_non_empty(matched)
                del containers[matched:]
                i = table_next
                continue

        if leaf_kind == "para":
            if all_matched:
                mark_non_empty(matched)
            para_end = line_end
        else:
            mark_non_empty(matched)
            del containers[matched:]
            leaf_kind = "para"
            para_start = tail_offset
            para_end = line_end
        i += 1

    close_para()
    close_html()
    return _ParsedDocument(
        spans=spans,
        fenced_lines=fenced_lines,
        indented_lines=indented_lines,
        raw_html_lines=raw_html_lines,
        raw_html_ranges=raw_html_ranges,
        raw_html_trailing_spans=raw_html_trailing_spans,
        atx_headings=atx_headings,
        parsed_lines=parsed_lines,
    )


def _parse_blocks(
    text: str,
) -> Tuple[List[Tuple[int, int]], Set[int], Set[int], List[Tuple[int, int, int, str, str]]]:
    """Parse CommonMark/GFM container and leaf blocks.

    Returns ``(inline_spans, fenced_lines, indented_lines, parsed_lines)`` where each entry of
    ``parsed_lines`` is ``(line_start, line_end_no_eol, raw_end_with_eol, content_no_eol, eol)``.
    """
    doc = _parse_markdown(text)
    return doc.spans, doc.fenced_lines, doc.indented_lines, doc.parsed_lines


def strip_fenced_code(text: str) -> str:
    """Blank out CommonMark fenced code blocks (backtick or tilde, >=3 chars, length-matched), including inside lists/blockquotes."""
    doc = _parse_markdown(text)
    return "".join(
        eol if idx in doc.fenced_lines else content + eol
        for idx, (_start, _end, _raw_end, content, eol) in enumerate(doc.parsed_lines)
    )


def _mask_lines_and_ranges(
    text: str,
    parsed_lines: List[Tuple[int, int, int, str, str]],
    excluded_lines: Set[int],
    excluded_ranges: List[Tuple[int, int]],
) -> List[str]:
    """Return disjoint substrings of ``text`` outside ``excluded_lines`` and ``excluded_ranges``."""
    masked: List[Tuple[int, int]] = []
    for idx in excluded_lines:
        line_start, line_end, _raw_end, _content, _eol = parsed_lines[idx]
        if line_start < line_end:
            masked.append((line_start, line_end))
    for start, end in excluded_ranges:
        if start < end:
            masked.append((start, end))
    if not masked:
        return [text] if text else []
    masked.sort()
    out: List[str] = []
    pos = 0
    for start, end in masked:
        if start > pos:
            out.append(text[pos:start])
        if end > pos:
            pos = end
    if pos < len(text):
        out.append(text[pos:])
    return out


def strip_code_blocks_and_html_comments(text: str) -> str:
    """Remove fenced/indented code blocks, raw HTML blocks (Types 1-5 up to closing delimiter), and inline HTML comments/raw-text tags; keep inline code spans."""
    doc = _parse_markdown(text)
    _code_ranges, ignored_html_ranges, _html_tag_ranges = _scan_inline_protected(text, doc.spans)
    trailing_ignored, _trailing_tags = _scan_raw_html_spans(text, doc.raw_html_trailing_spans)
    excluded = doc.fenced_lines | doc.indented_lines
    return "\n".join(
        _mask_lines_and_ranges(
            text,
            doc.parsed_lines,
            excluded,
            doc.raw_html_ranges + ignored_html_ranges + trailing_ignored,
        )
    )


def _iter_non_code_segments(
    text_len: int,
    parsed_lines: List[Tuple[int, int, int, str, str]],
    excluded_lines: Set[int],
) -> List[Tuple[int, int]]:
    """Return disjoint ``[start, end)`` ranges of ``text`` outside ``excluded_lines``."""
    if not excluded_lines:
        return [(0, text_len)] if text_len else []
    segments: List[Tuple[int, int]] = []
    seg_start: int | None = None
    for idx, (line_start, _line_end, raw_end, _content, _eol) in enumerate(parsed_lines):
        if idx in excluded_lines:
            if seg_start is not None:
                segments.append((seg_start, line_start))
                seg_start = None
        elif seg_start is None:
            seg_start = line_start
    if seg_start is not None:
        segments.append((seg_start, text_len))
    return segments


def _iter_inline_spans(text: str) -> List[Tuple[int, int]]:
    """Split Markdown text into CommonMark/GFM inline-content spans (paragraphs, ATX headings, and table cells)."""
    return _parse_blocks(text)[0]


def _scan_inline_protected_in_span(
    text: str,
    span_start: int,
    span_end: int,
    *,
    markdown_inline: bool = True,
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]], List[Tuple[int, int]]]:
    """Find inline code spans, ignored HTML constructs, and regular HTML tags within ``[span_start, span_end)``.

    Returns ``(code_ranges, ignored_html_ranges, html_tag_ranges)``. When ``markdown_inline`` is False
    (raw HTML trailing after a Type 1-5 HTML block closing delimiter), backslash escapes and backtick
    code spans are not interpreted.
    """
    code_ranges: List[Tuple[int, int]] = []
    ignored_html_ranges: List[Tuple[int, int]] = []
    html_tag_ranges: List[Tuple[int, int]] = []
    open_brackets = 0
    i = span_start
    while i < span_end:
        ch = text[i]
        if markdown_inline and ch == "\\" and i + 1 < span_end:
            i += 2
            continue
        if markdown_inline and ch == "[":
            open_brackets += 1
            i += 1
            continue
        if markdown_inline and ch == "]":
            if open_brackets > 0:
                open_brackets -= 1
                if i + 1 < span_end and text[i + 1] == "(":
                    scanned = _scan_link_target(text, i + 2, limit=span_end, strict=True)
                    if scanned is not None:
                        _raw_target, end_pos = scanned
                        i = end_pos
                        continue
            i += 1
            continue
        if markdown_inline and ch == "`":
            start = i
            while i < span_end and text[i] == "`":
                i += 1
            ticks = i - start
            j = i
            found_end = -1
            while j < span_end:
                if text[j] == "`":
                    close_start = j
                    while j < span_end and text[j] == "`":
                        j += 1
                    if j - close_start == ticks:
                        found_end = j
                        break
                else:
                    j += 1
            if found_end >= 0:
                code_ranges.append((start, found_end))
                i = found_end
            continue
        if ch == "<":
            if text.startswith("<!--", i, span_end):
                if i + 4 < span_end and text[i + 4] == ">":
                    end = i + 5
                elif i + 5 < span_end and text[i + 4:i + 6] == "->":
                    end = i + 6
                else:
                    close = text.find("-->", i + 4, span_end)
                    end = close + 3 if close >= 0 else -1
                if end >= 0:
                    ignored_html_ranges.append((i, end))
                    i = end
                    continue
            elif text.startswith("<![CDATA[", i, span_end):
                close = text.find("]]>", i + 9, span_end)
                if close >= 0:
                    ignored_html_ranges.append((i, close + 3))
                    i = close + 3
                    continue
            elif text.startswith("<?", i, span_end):
                close = text.find("?>", i + 2, span_end)
                if close >= 0:
                    ignored_html_ranges.append((i, close + 2))
                    i = close + 2
                    continue
            else:
                decl_m = _HTML_DECL_RE.match(text, i, span_end)
                if decl_m is not None:
                    ignored_html_ranges.append((i, decl_m.end()))
                    i = decl_m.end()
                    continue
                raw_m = _INLINE_RAW_HTML_OPEN_RE.match(text, i, span_end)
                if raw_m is not None:
                    if raw_m.group(0).endswith("/>"):
                        ignored_html_ranges.append((i, raw_m.end()))
                        i = raw_m.end()
                        continue
                    tag = raw_m.group(1)
                    close_m = re.search(rf"</{tag}[ \t\r\n]*>", text[raw_m.end():span_end], re.I)
                    if close_m is not None:
                        end = raw_m.end() + close_m.end()
                        ignored_html_ranges.append((i, end))
                        i = end
                        continue
                    html_tag_ranges.append((i, raw_m.end()))
                    i = raw_m.end()
                    continue
                open_m = _HTML_OPEN_TAG_RE.match(text, i, span_end)
                if open_m is not None:
                    html_tag_ranges.append((i, open_m.end()))
                    i = open_m.end()
                    continue
                close_tag_m = _HTML_CLOSE_TAG_RE.match(text, i, span_end)
                if close_tag_m is not None:
                    html_tag_ranges.append((i, close_tag_m.end()))
                    i = close_tag_m.end()
                    continue
        i += 1
    return code_ranges, ignored_html_ranges, html_tag_ranges


def _scan_inline_protected(
    text: str,
    spans: List[Tuple[int, int]],
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]], List[Tuple[int, int]]]:
    code_ranges: List[Tuple[int, int]] = []
    ignored_html_ranges: List[Tuple[int, int]] = []
    html_tag_ranges: List[Tuple[int, int]] = []
    for span_start, span_end in spans:
        c_ranges, h_ranges, t_ranges = _scan_inline_protected_in_span(text, span_start, span_end)
        code_ranges.extend(c_ranges)
        ignored_html_ranges.extend(h_ranges)
        html_tag_ranges.extend(t_ranges)
    return code_ranges, ignored_html_ranges, html_tag_ranges


def _scan_raw_html_spans(
    text: str,
    spans: List[Tuple[int, int]],
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]]]:
    ignored_html_ranges: List[Tuple[int, int]] = []
    html_tag_ranges: List[Tuple[int, int]] = []
    for span_start, span_end in spans:
        _c_ranges, h_ranges, t_ranges = _scan_inline_protected_in_span(
            text, span_start, span_end, markdown_inline=False
        )
        ignored_html_ranges.extend(h_ranges)
        html_tag_ranges.extend(t_ranges)
    return ignored_html_ranges, html_tag_ranges


def _scan_inline_code_in_span(text: str, span_start: int, span_end: int) -> List[Tuple[int, int]]:
    """Find CommonMark backtick inline code spans within a single inline span ``[span_start, span_end)``."""
    return _scan_inline_protected_in_span(text, span_start, span_end)[0]


def _inline_code_ranges_from_spans(text: str, spans: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    return _scan_inline_protected(text, spans)[0]


def inline_code_ranges(text: str) -> List[Tuple[int, int]]:
    """Ranges whose apparent ``[label](target)`` syntax is literal code (including CommonMark multi-line spans)."""
    return _inline_code_ranges_from_spans(text, _iter_inline_spans(text))


def inside_any_range(position: int, ranges: List[Tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in ranges)


def _scan_link_target(
    text: str,
    start: int,
    limit: int | None = None,
    *,
    strict: bool = False,
) -> Tuple[str, int] | None:
    """Scan a Markdown inline-link target starting just after ``](``.

    Handles angle-bracketed destinations (``<path>``), balanced parentheses in
    destinations (``file_(1).md``), and quoted/parenthesized titles that contain
    parentheses (``b.md "see (notes)"``), with a same-line fallback (disabled
    when ``strict=True``) so malformed unquoted spaces are still reported as
    broken paths.
    """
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
            if strict:
                return None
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

    if strict:
        return None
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
) -> List[Tuple[int, str]]:
    links: List[Tuple[int, str]] = []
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
                links.append((i, raw_target))
                if saw_nested_bracket:
                    links.extend(
                        _iter_inline_links_range(text, i + 1, close_bracket, code_ranges, code_starts)
                    )
                i = end_pos
                continue
        i += 1
    return links


def iter_inline_links(text: str, code_ranges: List[Tuple[int, int]]) -> List[Tuple[int, str]]:
    """Return ``(start_offset, raw_target)`` pairs for Markdown inline links outside inline code spans."""
    code_starts = [start for start, _end in code_ranges]
    return _iter_inline_links_range(text, 0, len(text), code_ranges, code_starts)


def is_external_target(t: str) -> bool:
    t_l = _link_destination(t).lower()
    if t_l.startswith("#"):
        return True
    if t_l.startswith("http://") or t_l.startswith("https://"):
        return True
    if t_l.startswith("mailto:") or t_l.startswith("tel:"):
        return True
    if "://" in t_l:
        return True
    return False


def _link_destination(t: str) -> str:
    """Extract the URL/path destination from a raw Markdown link target, stripping <> and any optional title."""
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


def normalize_target(t: str) -> str:
    t = _link_destination(t)
    # drop anchor
    if "#" in t:
        t = t.split("#", 1)[0]
    # drop query
    if "?" in t:
        t = t.split("?", 1)[0]
    return unquote(t).strip()


def resolve_local_target(md_path: Path, target: str, root: Path = REPO_ROOT) -> Path:
    # Repo-root absolute links like "/reverse-engineering/..." are treated as repo-root relative.
    if target.startswith("/"):
        return (root / target.lstrip("/")).resolve()
    return (md_path.parent / target).resolve()


def _unwrap_inline_links(text: str, stash_label: Any = None) -> str:
    """Replace inline images/links (including parenthesized URLs/titles) and reference links with their label text."""
    code_ranges, ignored_html_ranges, html_tag_ranges = _scan_inline_protected_in_span(text, 0, len(text))
    protected_ranges = sorted(code_ranges + ignored_html_ranges + html_tag_ranges)
    protected_starts = [start for start, _end in protected_ranges]
    out: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        prot_end = _code_span_end(i, protected_ranges, protected_starts)
        if prot_end is not None:
            out.append(text[i:prot_end])
            i = prot_end
            continue
        if text[i] == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        is_image = text[i] == "!" and i + 1 < n and text[i + 1] == "["
        if text[i] == "[" or is_image:
            open_bracket = i + 1 if is_image else i
            j = open_bracket + 1
            bracket_depth = 0
            close_bracket = -1
            while j < n:
                span_end = _code_span_end(j, protected_ranges, protected_starts)
                if span_end is not None:
                    j = span_end
                    continue
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    j += 2
                    continue
                if ch == "[":
                    bracket_depth += 1
                elif ch == "]":
                    if bracket_depth == 0:
                        close_bracket = j
                        break
                    bracket_depth -= 1
                j += 1
            if close_bracket >= 0 and close_bracket + 1 < n and _code_span_end(close_bracket + 1, protected_ranges, protected_starts) is None:
                if text[close_bracket + 1] == "(":
                    scanned = _scan_link_target(text, close_bracket + 2, limit=n)
                    if scanned is not None:
                        _raw_target, end_pos = scanned
                        label = text[open_bracket + 1:close_bracket]
                        out.append(stash_label(label) if stash_label is not None else _unwrap_inline_links(label))
                        i = end_pos
                        continue
                elif text[close_bracket + 1] == "[":
                    k = close_bracket + 2
                    close_ref = -1
                    while k < n:
                        if text[k] == "\\" and k + 1 < n:
                            k += 2
                            continue
                        if text[k] == "[":
                            break
                        if text[k] == "]":
                            close_ref = k
                            break
                        k += 1
                    if close_ref >= 0:
                        ref_body = text[close_bracket + 2:close_ref]
                        if ref_body == "" or ref_body.strip():
                            label = text[open_bracket + 1:close_bracket]
                            out.append(stash_label(label) if stash_label is not None else _unwrap_inline_links(label))
                            i = close_ref + 1
                            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _unwrap_code_span(raw_span: str) -> str:
    ticks = 0
    while ticks < len(raw_span) and raw_span[ticks] == "`":
        ticks += 1
    inner = raw_span[ticks:len(raw_span) - ticks]
    inner = inner.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
        inner = inner[1:-1]
    return inner


def _strip_underscore_emphasis(text: str) -> str:
    """Strip CommonMark §6.2 underscore emphasis/strong delimiters while preserving intraword/literal underscores."""
    n = len(text)
    runs: List[List[Any]] = []  # [lo, hi, orig_count, can_open, can_close]
    i = 0
    while i < n:
        if text[i] != "_":
            i += 1
            continue
        start = i
        while i < n and text[i] == "_":
            i += 1
        count = i - start
        before = text[start - 1] if start > 0 else ""
        after = text[i] if i < n else ""
        before_ws = before == "" or before.isspace()
        after_ws = after == "" or after.isspace()
        before_punct = before != "" and (before == "\x00" or unicodedata.category(before)[0] in ("P", "S"))
        after_punct = after != "" and (after == "\x00" or unicodedata.category(after)[0] in ("P", "S"))
        left = not after_ws and (not after_punct or before_ws or before_punct)
        right = not before_ws and (not before_punct or after_ws or after_punct)
        can_open = left and (not right or before_punct)
        can_close = right and (not left or after_punct)
        runs.append([start, i, count, can_open, can_close])

    drop: Set[int] = set()
    for c_idx, closer in enumerate(runs):
        if not closer[4]:
            continue
        while closer[1] > closer[0]:
            matched_o = -1
            for o_idx in range(c_idx - 1, -1, -1):
                opener = runs[o_idx]
                if not opener[3] or opener[1] <= opener[0]:
                    continue
                if (opener[4] or closer[3]) and (opener[2] + closer[2]) % 3 == 0:
                    if not (opener[2] % 3 == 0 and closer[2] % 3 == 0):
                        continue
                matched_o = o_idx
                break
            if matched_o < 0:
                break
            opener = runs[matched_o]
            use = 2 if (opener[1] - opener[0] >= 2 and closer[1] - closer[0] >= 2) else 1
            for pos in range(opener[1] - use, opener[1]):
                drop.add(pos)
            opener[1] -= use
            for pos in range(closer[0], closer[0] + use):
                drop.add(pos)
            closer[0] += use
            for k in range(matched_o + 1, c_idx):
                runs[k][0] = runs[k][1]
    if not drop:
        return text
    return "".join(ch for idx, ch in enumerate(text) if idx not in drop)


def heading_text(markdown: str) -> str:
    """The text of a heading as it renders: images and links to their text, HTML tags, code ticks and emphasis marks dropped."""
    placeholders: List[str] = []
    sentinel = "\x00"
    while sentinel in markdown:
        sentinel += "\x00"

    def stash(literal: str) -> str:
        idx = len(placeholders)
        placeholders.append(literal)
        return f"{sentinel}{idx}{sentinel}"

    text = _unwrap_inline_links(markdown, stash_label=lambda label: stash(heading_text(label)))
    code_ranges = _scan_inline_code_in_span(text, 0, len(text))
    if code_ranges:
        parts: List[str] = []
        pos = 0
        for start, end in code_ranges:
            parts.append(text[pos:start])
            parts.append(stash(_unwrap_code_span(text[start:end])))
            pos = end
        parts.append(text[pos:])
        text = "".join(parts)

    def _replace_html_or_escape(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith("\\"):
            if len(token) == 2 and token[1] in _ASCII_PUNCTUATION:
                return stash(token[1])
            return token
        return stash("")

    text = _HTML_TAG_OR_ESCAPE_RE.sub(_replace_html_or_escape, text)
    text = _strip_underscore_emphasis(text)
    text = text.replace("`", "").replace("*", "").replace("~~", "")
    if placeholders:
        text = re.sub(
            rf"{re.escape(sentinel)}(\d+){re.escape(sentinel)}",
            lambda m: placeholders[int(m.group(1))],
            text,
        )
    return text


def slugify(markdown: str) -> str:
    """GitHub's heading slug: lower case; letters, marks, numbers, '-' and '_' kept; every space a hyphen; the rest dropped."""
    text = heading_text(markdown).strip().lower()
    kept = [ch for ch in text if ch in " -_" or unicodedata.category(ch)[0] in "LMN"]
    return "".join(kept).replace(" ", "-")


def _atx_heading_content(tail: str) -> str:
    m = re.match(r"^ {0,3}#{1,6}(?:[ \t]+(.*?))?[ \t]*$", tail)
    if not m or not m.group(1):
        return ""
    body = m.group(1)
    if re.fullmatch(r"#+", body):
        return ""
    return re.sub(r"[ \t]+#+$", "", body).rstrip(" \t")


def _extract_html_tag_anchors(tag: str) -> List[str]:
    if not tag.startswith("<") or tag.startswith("</"):
        return []
    name_end = 1
    while name_end < len(tag) and (tag[name_end].isalnum() or tag[name_end] == "-"):
        name_end += 1
    attr_body = tag[name_end:-2] if tag.endswith("/>") else tag[name_end:-1]
    found: List[str] = []
    for attr_m in _HTML_TAG_ATTR_ITER_RE.finditer(attr_body):
        if attr_m.group(1).lower() in ("id", "name"):
            val = attr_m.group(2) if attr_m.group(2) is not None else (
                attr_m.group(3) if attr_m.group(3) is not None else attr_m.group(4)
            )
            if val:
                found.append(val)
    return found


def _extract_html_anchors(piece: str) -> List[str]:
    found: List[str] = []
    for match in _HTML_TAG_OR_ESCAPE_RE.finditer(piece):
        token = match.group(0)
        if token.startswith("\\") or not _HTML_OPEN_TAG_RE.fullmatch(token):
            continue
        found.extend(_extract_html_tag_anchors(token))
    return found


def anchors_in(text: str) -> Set[str]:
    """Every anchor a Markdown document offers: its ATX headings' slugs (a repeated one numbered -1, -2, ...) and raw-HTML ids."""
    doc = _parse_markdown(text)
    _code_ranges, _ignored_html_ranges, html_tag_ranges = _scan_inline_protected(text, doc.spans)
    _trailing_ignored, trailing_tag_ranges = _scan_raw_html_spans(text, doc.raw_html_trailing_spans)
    anchors: Set[str] = set()
    for start, end in html_tag_ranges + trailing_tag_ranges:
        anchors.update(_extract_html_tag_anchors(text[start:end]))
    seen: Dict[str, int] = {}
    for tail in doc.atx_headings:
        content = _atx_heading_content(tail)
        if not content:
            continue
        base = slugify(content)
        slug, n = base, 0
        while slug in anchors or slug in seen:
            n += 1
            slug = f"{base}-{n}"
        seen[slug] = 1
        anchors.add(slug)
    return anchors


def fragment_of(raw_target: str) -> str:
    """The percent-decoded fragment of a link target (up to a title or a query), or ''."""
    dest = _link_destination(raw_target)
    _, hash_mark, rest = dest.partition("#")
    if not hash_mark or not rest.split():
        return ""
    return unquote(rest.split()[0].split("?", 1)[0])


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")


def check_links(md_files: List[Path], root: Path) -> Tuple[List[Dict[str, Any]], int, Dict[str, int]]:
    """(broken links and anchors, links checked, links skipped per uninitialised submodule) over the given Markdown files;
    local targets resolve against root."""
    broken: List[Dict[str, Any]] = []
    skip_roots = uninitialised_submodules(root)
    skipped: Dict[str, int] = {}
    total_links = 0
    anchor_cache: Dict[Path, Set[str]] = {}

    def anchors_of(path: Path) -> Set[str]:
        if path not in anchor_cache:
            anchor_cache[path] = {a.lower() for a in anchors_in(read_text(path))}
        return anchor_cache[path]

    def moved_anchor_exists(from_rel: str, target: Path, fragment: str) -> bool:
        if not from_rel.startswith(FROZEN_PREFIXES):
            return False
        home = MOVED_ANCHOR_HOMES.get(target.relative_to(root).as_posix()) if target.is_relative_to(root) else None
        return bool(home) and (root / home).is_file() and fragment.lower() in anchors_of(root / home)

    for p in md_files:
        rel = p.relative_to(root).as_posix()
        raw_text = read_text(p)
        doc = _parse_markdown(raw_text)
        code_ranges, ignored_html_ranges, html_tag_ranges = _scan_inline_protected(raw_text, doc.spans)
        protected_ranges = sorted(code_ranges + ignored_html_ranges + html_tag_ranges)
        protected_starts = [start for start, _end in protected_ranges]
        excluded = doc.fenced_lines | doc.indented_lines | doc.raw_html_lines
        links: List[Tuple[int, str]] = []
        for seg_start, seg_end in _iter_non_code_segments(len(raw_text), doc.parsed_lines, excluded):
            links.extend(_iter_inline_links_range(raw_text, seg_start, seg_end, protected_ranges, protected_starts))
        for _start, raw in links:
            raw_target = raw.strip()
            dest = _link_destination(raw_target)
            fragment = fragment_of(raw_target)
            if dest.startswith("#"):
                total_links += 1
                if fragment and not LINE_ANCHOR_RE.match(fragment) and fragment.lower() not in anchors_of(p):
                    broken.append({"path": rel, "target": "#" + fragment, "resolved": os.fspath(p), "kind": "anchor"})
                continue
            if is_external_target(dest):
                continue
            target = normalize_target(raw_target)
            if not target:
                continue
            total_links += 1
            resolved = resolve_local_target(p, target, root)
            if not resolved.exists():
                owner = next((name for name, directory in skip_roots.items() if resolved.is_relative_to(directory)), None)
                if owner:
                    skipped[owner] = skipped.get(owner, 0) + 1
                    continue
                if relocated_target_accepted(rel, resolved, root):
                    continue
                broken.append({"path": rel, "target": target, "resolved": os.fspath(resolved), "kind": "path"})
            elif fragment and not LINE_ANCHOR_RE.match(fragment) and resolved.is_file() and is_markdown_name(resolved.name):
                if fragment.lower() not in anchors_of(resolved) and not moved_anchor_exists(rel, resolved, fragment):
                    broken.append({"path": rel, "target": f"{target}#{fragment}", "resolved": os.fspath(resolved), "kind": "anchor"})
    return broken, total_links, skipped


def self_test() -> int:
    cases = [("README.MD", True), ("notes.md", True), ("Guide.Md", True), ("page.mdx", False), ("md", False)]
    failures = [name for name, expected in cases if is_markdown_name(name) != expected]
    tracked = [p.relative_to(REPO_ROOT).as_posix() for p in iter_markdown_files("all")]
    if (REPO_ROOT / "README.MD").is_file() and "README.MD" not in tracked:
        failures.append("README.MD is not scanned")
    slugs = [
        ("Hello World", "hello-world"), ("What's new?", "whats-new"), ("A `code` heading", "a-code-heading"),
        ("[A link](https://example.com/x) text", "a-link-text"), ("**Bold** and *italic*", "bold-and-italic"),
        ("C# notes", "c-notes"), ("1. Numbered", "1-numbered"), ("Under_score kept", "under_score-kept"),
        ("_Emphasised_ words", "emphasised-words"), ("Two  spaces", "two--spaces"), ("Ünïcode ok", "ünïcode-ok"),
        ("Native main menu / (draft)", "native-main-menu--draft"), ("<b>Tags</b> go", "tags-go"), ("Dashes - and – dashes", "dashes---and--dashes"),
        ("Re\u0301sume\u0301", "re\u0301sume\u0301"), ("Trailing <i>tag</i> ", "trailing-tag"), ("![Alt text](img.png) after", "alt-text-after"),
        ("[Ref][1] text", "ref-text"), ("snake_case_name", "snake_case_name"),
        ('See [B](b.md "my (note) extra")', "see-b"), ("See [X](foo_(1).md)", "see-x"),
        ('See ![Img](pic_(1).png "cap (1)") after', "see-img-after"),
        ('See [![Nested](pic_(1).png)](b.md "my (note)")', "see-nested"),
        ('See [A](a.md "note (1)") and [B](b.md "note (2)")', "see-a-and-b"),
        ("See [A][not-a-ref [B](b.md)]", "see-anot-a-ref-b"),
        ("`foo <bar>`", "foo-bar"),
        ("Command `tool --out <dir>` usage", "command-tool---out-dir-usage"),
        ("`foo <bar>` and <b>bold</b>", "foo-bar-and-bold"),
        ("<div>`foo <bar>`</div>", "foo-bar"),
        ("`_private_` and _emph_", "_private_-and-emph"),
        ("See [`foo <bar>`](b.md)", "see-foo-bar"),
        (r"Command tool --out \<dir\> usage", "command-tool---out-dir-usage"),
        ("__bold__", "bold"),
        ("___bold italic___", "bold-italic"),
        ("`__keep__` and __drop__", "__keep__-and-drop"),
        ("__foo_bar__", "foo_bar"),
        ("a__b__c", "a__b__c"),
        ("(__bold__)", "bold"),
        (r"foo \_bar\_ baz", "foo-_bar_-baz"),
        (r"foo \\_bar_ baz", "foo-bar-baz"),
        ("a*_b_*c", "abc"),
        ("a**_b_**c", "abc"),
        ("a~~_b_~~c", "abc"),
        ("a<span>_b_</span>c", "abc"),
        ("a[_b_](b.md)c", "abc"),
        ("a_[b](b.md)_c", "a_b_c"),
        ("_[a](b.md)_", "a"),
        ('<a id="foo_bar">_baz_</a>', "baz"),
        ('<a title="`">foo</a> and `bar`', "foo-and-bar"),
        ('<a title="[fake](b.md)">foo</a> and [real](c.md)', "foo-and-real"),
        ('<span title="<!--">foo</span> and `bar` -->', "foo-and-bar---"),
        ("if a<b + c>d", "if-ab--cd"),
        ("if a<b && c>d", "if-ab--cd"),
    ]
    failures += [f"slug of {text!r}: {slugify(text)!r}, expected {want!r}" for text, want in slugs if slugify(text) != want]
    if heading_text('<a title="`">foo</a> and `bar`') != "foo and bar":
        failures.append(
            f"heading_text('<a title=\"`\">foo</a> and `bar`')={heading_text('<a title=\"`\">foo</a> and `bar`')!r}, "
            "expected 'foo and bar'"
        )
    if heading_text('<a title="[fake](b.md)">foo</a> and [real](c.md)') != "foo and real":
        failures.append(
            f"heading_text with html attr link={heading_text('<a title=\"[fake](b.md)\">foo</a> and [real](c.md)')!r}, "
            "expected 'foo and real'"
        )
    if heading_text("if a<b + c>d") != "if a<b + c>d":
        failures.append(f"heading_text('if a<b + c>d')={heading_text('if a<b + c>d')!r}, expected 'if a<b + c>d'")
    if heading_text("See [X](foo_(1).md)") != "See X":
        failures.append(f"heading_text('See [X](foo_(1).md)')={heading_text('See [X](foo_(1).md)')!r}, expected 'See X'")
    if heading_text(r"foo \_bar\_ baz") != "foo _bar_ baz":
        failures.append(f"heading_text(r'foo \\_bar\\_ baz')={heading_text(r'foo \_bar\_ baz')!r}, expected 'foo _bar_ baz'")
    if heading_text("See [A][not-a-ref [B](b.md)]") != "See [A][not-a-ref B]":
        failures.append(
            f"heading_text('See [A][not-a-ref [B](b.md)]')={heading_text('See [A][not-a-ref [B](b.md)]')!r}, "
            "expected 'See [A][not-a-ref B]'"
        )
    doc = ("# Title\n\n## Same\n\n### Same\n\n## Same\n\n```\n# Not a heading\n```\n\n    # indented code\n\n#### Closed ####\n\n<a id=\"raw-id\"></a>\n\n"
           "####### Seven hashes\n\n#NoSpace\n\n## \n\n<a name='old-name'></a> <A NAME=\"Upper-Name\"></A>\n")
    expected = {"title", "same", "same-1", "same-2", "closed", "raw-id", "old-name", "Upper-Name"}
    if anchors_in(doc) != expected:
        failures.append(f"anchors_in: {sorted(anchors_in(doc))}, expected {sorted(expected)}")
    for non_heading_doc in (
        "- ```\n  # Not a heading\n  ```\n",
        "- > ```\n  > # Not a heading\n  > ```\n",
        "10. ```\n    # Not a heading\n    ```\n",
        "    <a id=\"indented-id\"></a>\n",
        "<!--\n# Fake Heading\n<a id=\"fake-id\"></a>\n-->\n",
        "<!-- <a id=\"inline-comment-id\"></a> -->\n",
        "Prose <!-- <a id=\"inline-comment-id\"></a> --> text\n",
        "<pre>\n# Pre Heading\n<a id=\"pre-id\"></a>\n</pre>\n",
        "<script>\n# Script Heading\n<a id=\"script-id\"></a>\n</script>\n",
        "Use `<a id=\"code-id\"></a>` here.\n",
        "<div>\n`<a id=\"div-code-id\"></a>`\n</div>\n",
        "<a title=\"not id='fake'\"></a>\n",
        "\\<a id=\"escaped\"></a>\n",
        "\\\\\\<a id=\"escaped3\"></a>\n",
        "<!-- c1 --> <!-- <a id=\"hidden-after-c1\"></a> -->\n",
        "<pre>a</pre> <pre><a id=\"hidden-after-pre\"></a></pre>\n",
        "[ok](b.md \"<a id='title-fake-anchor'>\")\n",
        "[ok](b.md '<a id=\"title-fake-anchor-sq\">')\n",
    ):
        if anchors_in(non_heading_doc) != set():
            failures.append(f"anchors_in({non_heading_doc!r})={sorted(anchors_in(non_heading_doc))}, expected []")
    escaped_anchors = _extract_html_anchors(r'\<a id="escaped"></a>')
    if escaped_anchors != []:
        failures.append(f"_extract_html_anchors escaped={escaped_anchors}, expected []")
    container_heading_cases = [
        ("> # Quoted Heading\n", {"quoted-heading"}),
        ("- # List Heading\n", {"list-heading"}),
        ("10. item\n\n    # Sub Heading\n", {"sub-heading"}),
        ("- > ## Nested Container Heading\n", {"nested-container-heading"}),
        ("<div>\n<a id=\"real-div-id\"></a>\n</div>\n", {"real-div-id"}),
        ("<a id=\"multi-1\" name=\"multi-2\"></a>\n", {"multi-1", "multi-2"}),
        ("<!-- anchor for old links --> <a id=\"legacy\"></a>\n", {"legacy"}),
        ("<!--\nnote\n--> <a id=\"after-ml-comment\"></a>\n", {"after-ml-comment"}),
        ("<pre>code</pre> <a id=\"after-pre\"></a>\n", {"after-pre"}),
        ("<script>var x = 1;</script> <a id=\"after-script\"></a>\n", {"after-script"}),
        ("<style>.a{}</style> <a id=\"after-style\"></a>\n", {"after-style"}),
        ("<textarea>txt</textarea> <a id=\"after-textarea\"></a>\n", {"after-textarea"}),
        ("<?xml version=\"1.0\"?> <a id=\"after-pi\"></a>\n", {"after-pi"}),
        ("<!DOCTYPE html> <a id=\"after-doctype\"></a>\n", {"after-doctype"}),
        ("<![CDATA[raw]]> <a id=\"after-cdata\"></a>\n", {"after-cdata"}),
        ("<!-- a --> <!-- <a id=\"hidden\"></a> --> <a id=\"visible\"></a>\n", {"visible"}),
        ("<pre>a</pre> <pre><a id=\"hidden-pre\"></a></pre> <a id=\"visible-pre\"></a>\n", {"visible-pre"}),
        ("<!-- a --> \\<a id=\"raw-after-comment\"></a>\n", {"raw-after-comment"}),
        ("\\\\<a id=\"unescaped\"></a>\n", {"unescaped"}),
        ("\\<!-- <a id=\"not-commented\"></a> -->\n", {"not-commented"}),
        ("<a id=\"real\" title=\"`\"></a> `<a id=\"in-code\"></a>`\n", {"real"}),
        ("## <a title=\"`\">foo</a> and `bar`\n", {"foo-and-bar"}),
    ]
    for c_doc, c_want in container_heading_cases:
        if anchors_in(c_doc) != c_want:
            failures.append(f"anchors_in({c_doc!r})={sorted(anchors_in(c_doc))}, expected {sorted(c_want)}")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "a.md").write_text(
            "# A\n\n## Local heading\n\n[ok](b.md#target-heading) [ok2](b.md#Target-Heading) [ok3](#local-heading) [ok4](b.md)\n"
            "[bad](b.md#missing-heading) [bad2](#nope) [bad3](missing.md#x) [line](b.md#L12) [code](notes.txt#anything) [web](https://x.test/a#b)\n"
            "[enc](b.md#target%2Dheading) [title](b.md#target-heading \"a title\") [title2](b.md \"Title\") [title3](b.md \"A #hash in title\") "
            "[space](my%20file.md) [angh](<b.md#target-heading> \"Angled\") `[inline](b.md#not-checked)`\n\n```\n[fenced](b.md#not-checked)\n```\n"
            "[ok5](#Local-Heading) [up](b.md#upper-name) [l1](b.md#L12C3) [l2](b.md#L12-L20) [l3](b.md#L12C3-L20C9) [q](b.md#target-heading?plain=1)\n"
            "[e](b.md#) [e2](#) [qp](b.md?plain=1) [ang](<b.md>) [root](/b.md) [dir](dir.md#x) `x`[after](b.md#bad-after)\n"
            "[ang-anchor-ok](<#local-heading>) [ang-anchor-bad](<#does-not-exist>) "
            "[title-url-bad](missing-titled.md \"see https://example.com\") "
            "[title-parens-ok](b.md \"see (notes)\") [title-parens-single](b.md 'see (notes)') "
            "[title-parens-bad](missing-parens.md \"see (notes)\") "
            "[ang-mailto](<mailto:user@example.com>) [ang-web](<https://example.com> \"Title\")\n"
            "See [note about `foo[0](missing-inside-code-in-brackets.md)` here].\n"
            "[label `a](b)`](b.md) [bad-label `a](b)`](missing-code-label.md)\n"
            "Inline `` ``` `` before a fenced block:\n"
            "```md\n[fenced-after-inline-ticks](missing-after-inline.md)\n```\n"
            "````md\n```python\n[nested-4tick](missing-4tick.md)\n```\n````\n"
            "~~~\n[tilde-fenced](missing-tilde.md)\n~~~\n"
            "an odd ` tick\n\n[odd](b.md#odd-tick-missing)\n\nanother ` tick\n\n"
            "`foo\n[not-a-link](missing-multiline-code.md)\nbar`\n\n"
            "> `quoted\n> [not-a-link](missing-quoted-code.md)\n> end`\n\n"
            "an unclosed ` tick\n## Heading [in-heading](b.md#heading-link-missing)\nanother ` tick\n\n"
            "[see-b](b.md#see-b) [see-x](b.md#see-x) [see-img](b.md#see-img-after)\n",
            encoding="utf-8")
        (root / "b.md").write_text(
            "# B\n\n## Target heading\n\n"
            '## See [B](b.md "my (note) extra")\n\n'
            "## See [X](foo_(1).md)\n\n"
            '## See ![Img](pic_(1).png "cap (1)") after\n\n'
            "<A NAME=\"Upper-Name\"></A>\n",
            encoding="utf-8")
        (root / "foo_(1).md").write_text("# Foo\n", encoding="utf-8")
        (root / "pic_(1).png").write_bytes(b"png")
        (root / "my file.md").write_text("# Space\n", encoding="utf-8")
        (root / "dir.md").mkdir()
        (root / "notes.txt").write_text("text", encoding="utf-8")
        (root / "VALIDATION.md").write_text("# Gate table\n", encoding="utf-8")
        (root / "VALIDATION-HISTORY.md").write_text("# History\n\n## Moved entry\n", encoding="utf-8")
        (root / "reverse-engineering").mkdir()
        (root / "reverse-engineering" / "frozen.md").write_text(
            "[moved](../VALIDATION.md#moved-entry) [absent](../VALIDATION.md#no-such-entry)\n", encoding="utf-8")
        (root / "live.md").write_text("[moved](VALIDATION.md#moved-entry)\n", encoding="utf-8")
        broken, total, skipped = check_links([root / "a.md", root / "b.md", root / "reverse-engineering" / "frozen.md", root / "live.md"], root)
        got = sorted((item["target"], item["kind"]) for item in broken)
        want = sorted([("b.md#missing-heading", "anchor"), ("#nope", "anchor"), ("missing.md", "path"),
                       ("#does-not-exist", "anchor"), ("missing-titled.md", "path"),
                       ("missing-parens.md", "path"), ("missing-code-label.md", "path"),
                       ("b.md#bad-after", "anchor"), ("b.md#odd-tick-missing", "anchor"),
                       ("b.md#heading-link-missing", "anchor"),
                       ("../VALIDATION.md#no-such-entry", "anchor"), ("VALIDATION.md#moved-entry", "anchor")])
        if got != want:
            failures.append(f"check_links found {got}, expected {want}")
        if total != 47:
            failures.append(f"check_links counted {total} links, expected 47")
        if skipped:
            failures.append(f"check_links skipped {skipped} with no submodule declared")
        # Nested brackets in a link label must only scan inside the label, never into the outer destination/title.
        (root / "nested.md").write_text(
            '[![img](b.md)](b.md "see [fake](missing.md)") '
            '[a [b]](b.md "see [fake2](missing2.md)") '
            '[![img2](b.md "inner [fake3](missing3.md)")](b.md "outer [fake4](missing4.md)")\n',
            encoding="utf-8",
        )
        n_broken, n_total, _n_skipped = check_links([root / "nested.md"], root)
        if n_broken or n_total != 5:
            failures.append(f"nested bracket links: broken={n_broken}, total={n_total}, expected [] and 5")
        # CommonMark/GFM block boundaries must terminate unclosed inline code spans so real broken links are caught.
        block_cases = [
            ("bullet list", "- odd ` tick\n- real [broken](missing-bullet.md) and another ` tick\n", "missing-bullet.md"),
            ("ordered list", "1. odd ` tick\n2. real [broken](missing-ordered.md) and another ` tick\n", "missing-ordered.md"),
            (
                "nested list",
                "- odd ` tick\n  - nested [broken](missing-nested-list.md) and another ` tick\n",
                "missing-nested-list.md",
            ),
            (
                "tab nested list",
                "- odd ` tick\n\t- nested [broken](missing-tab-list.md) and another ` tick\n",
                "missing-tab-list.md",
            ),
            (
                "gfm table in list item",
                "- | Col 1 | Col 2 |\n  | --- | --- |\n  | odd ` tick | [broken](missing-list-table.md) |\n  | another ` tick | ok |\n",
                "missing-list-table.md",
            ),
            (
                "gfm table rows",
                "| Col 1 | Col 2 |\n| --- | --- |\n| odd ` tick | [broken](missing-table-row.md) |\n| another ` tick | ok |\n",
                "missing-table-row.md",
            ),
            (
                "gfm table same-row cells",
                "| Col 1 | Col 2 |\n| --- | --- |\n| odd ` tick | [broken](missing-table-cell.md) and ` tick |\n",
                "missing-table-cell.md",
            ),
            (
                "thematic break / setext dash",
                "odd ` tick\n---\nreal [broken](missing-hr.md) and another ` tick\n",
                "missing-hr.md",
            ),
            (
                "setext equals underline",
                "odd ` tick\n===\nreal [broken](missing-setext.md) and another ` tick\n",
                "missing-setext.md",
            ),
            (
                "nested blockquote",
                "> odd ` tick\n>> [broken](missing-nested-bq.md) `\n",
                "missing-nested-bq.md",
            ),
            (
                "html block div",
                "odd ` tick\n<div>\nreal [broken](missing-html-div.md) and another ` tick\n</div>\n",
                "missing-html-div.md",
            ),
            (
                "html comment block",
                "odd ` tick\n<!-- comment ` -->\nreal [broken](missing-html-comment.md) and another ` tick\n",
                "missing-html-comment.md",
            ),
            (
                "indented code 4 spaces",
                "    odd ` tick\nreal [broken](missing-ind4.md) and another ` tick\n",
                "missing-ind4.md",
            ),
            (
                "indented code leading tab",
                "\todd ` tick\nreal [broken](missing-indtab.md) and another ` tick\n",
                "missing-indtab.md",
            ),
            (
                "indented code 5 spaces after list marker",
                "-     odd ` tick\n  real [broken](missing-list-ind5.md) and another ` tick\n",
                "missing-list-ind5.md",
            ),
            (
                "indented code in blockquote",
                ">     odd ` tick\n> real [broken](missing-bq-ind4.md) and another ` tick\n",
                "missing-bq-ind4.md",
            ),
        ]
        for label, content, want_target in block_cases:
            case_file = root / f"block_{label.replace(' ', '_').replace('/', '_')}.md"
            case_file.write_text(content, encoding="utf-8")
            b_broken, b_total, _b_skipped = check_links([case_file], root)
            got_targets = [item["target"] for item in b_broken]
            if got_targets != [want_target] or b_total != 1:
                failures.append(
                    f"block boundary {label}: broken={got_targets}, total={b_total}, expected [{want_target}] and 1"
                )
        # Valid multi-line inline code span inside a single list item and escaped pipe in GFM table cell stay ignored.
        valid_code = root / "valid_code_blocks.md"
        valid_code.write_text(
            "- `foo\n  [not-a-link](missing-list-cont.md)\n  bar`\n\n"
            "| Col 1 | Col 2 |\n| --- | --- |\n| `a \\| [not-a-link](missing-table-code.md)` | [ok](b.md) |\n",
            encoding="utf-8",
        )
        v_broken, v_total, _v_skipped = check_links([valid_code], root)
        if v_broken or v_total != 1:
            failures.append(f"valid_code_blocks: broken={v_broken}, total={v_total}, expected [] and 1")
        # Fenced code, indented code, and HTML blocks nested in lists/blockquotes must close cleanly and ignore code links.
        nested_block_cases = [
            ("ordered list fence", "10. ```\n    code\n    ```\n\n`foo\n[not-a-link](missing.md)\nbar`\n"),
            ("ordered list fence same item", "10. ```\n    code\n    ```\n    `foo\n    [not-a-link](missing.md)\n    bar`\n"),
            ("nested list fence", "- outer\n  - ```\n    code\n    ```\n\n`inline [not-a-link](missing.md)`\n"),
            ("indented fence in ordered item", "10. item\n\n    ```\n    code\n    ```\n\n`inline [not-a-link](missing.md)`\n"),
            ("unclosed list fence dedent", "- ```\n  code\n\nreal `inline [not-a-link](missing.md)`\n"),
            ("list blockquote fence", "- > ```\n  > code\n  > ```\n\n`inline [not-a-link](missing.md)`\n"),
            ("list blockquote unclosed fence dedent", "- > ```\n  > code\n  `inline [not-a-link](missing.md)`\n"),
            ("link inside list fence", "- ```\n  [not-a-link](missing.md)\n  ```\n"),
            ("link inside indented code", "    [not-a-link](missing.md)\n"),
            ("list blockquote html block", "- > <div>\n  > foo\n- `inline [not-a-link](missing.md)`\n"),
            ("list html comment dedent", "- <!--\n  comment\n\nreal `inline [not-a-link](missing.md)`\n"),
            ("list blockquote html dedent to list", "- > <div>\n  > foo\n  `inline [not-a-link](missing.md)`\n"),
            ("multiline html comment", "<!--\n[not-a-link](missing.md)\n-->\n"),
            ("singleline html comment", "<!-- [not-a-link](missing.md) -->\n"),
            ("inline html comment", "Prose <!-- [not-a-link](missing.md) --> end\n"),
            ("pre html block", "<pre>\n[not-a-link](missing.md)\n</pre>\n"),
            ("script html block", "<script>\n[not-a-link](missing.md)\n</script>\n"),
            ("style html block", "<style>\n[not-a-link](missing.md)\n</style>\n"),
            ("textarea html block", "<textarea>\n[not-a-link](missing.md)\n</textarea>\n"),
            ("div inline code", "<div>\n`inline [not-a-link](missing.md)`\n</div>\n"),
            ("details summary inline code", "<details>\n<summary>`[not-a-link](missing.md)`</summary>\n</details>\n"),
            ("div nested comment", "<div>\n<!--\n[not-a-link](missing.md)\n-->\n</div>\n"),
            ("div nested pre", "<div>\n<pre>\n[not-a-link](missing.md)\n</pre>\n</div>\n"),
            ("html tag attr fake link", '<a title="[fake](missing.md)">ok</a>\n'),
            ("type2 trailing markdown link suppressed", "<!-- note --> [not-a-link](missing.md)\n"),
            ("type1 trailing markdown link suppressed", "<pre>code</pre> [not-a-link](missing.md)\n"),
            ("multiline comment trailing link suppressed", "<!--\nnote\n--> [not-a-link](missing.md)\n"),
        ]
        for label, content in nested_block_cases:
            case_file = root / f"nested_{label.replace(' ', '_')}.md"
            case_file.write_text(content, encoding="utf-8")
            nb_broken, nb_total, _nb_skipped = check_links([case_file], root)
            if nb_broken or nb_total != 0:
                failures.append(f"nested block {label}: broken={nb_broken}, total={nb_total}, expected [] and 0")
        # Inline HTML open tags must protect attributes from code/comment/link scanning, and trailing anchors after Type 1-5 blocks resolve.
        inline_html_cases = [
            ("tick in html attr", '<a title="`">ok</a> [broken](missing-tick-attr.md) `\n', [("missing-tick-attr.md", "path")], 1),
            (
                "comment open in html attr",
                '<span title="<!--"> 0x004DD6B0 [broken](missing-comment-attr.md) -->\n',
                [("missing-comment-attr.md", "path")],
                1,
            ),
            (
                "inline unclosed pre attr tick",
                'Prose <pre title="`">ok [broken](missing-pre-attr.md) `\n',
                [("missing-pre-attr.md", "path")],
                1,
            ),
            (
                "bracket in html attr inside label",
                '[<span title="]">ok</span>](b.md)\n',
                [],
                1,
            ),
            (
                "trailing anchors after html blocks and escaped anchor",
                '<!-- anchor for old links --> <a id="legacy"></a>\n\n'
                '<!--\nnote\n--> <a id="after-ml-comment"></a>\n\n'
                '<pre>code</pre> <a id="after-pre"></a>\n\n'
                '\\<a id="escaped"></a>\n\n'
                '[ok1](#legacy) [ok2](#after-ml-comment) [ok3](#after-pre) [bad](#escaped)\n',
                [("#escaped", "anchor")],
                4,
            ),
            (
                "empty alt image and empty label link",
                '![](missing-empty-alt.png) [](missing-empty-label.md) ![](pic_(1).png) [](b.md) []()\n',
                [("missing-empty-alt.png", "path"), ("missing-empty-label.md", "path")],
                4,
            ),
            (
                "tick in link title does not swallow later broken link",
                '[ok](b.md "see `") [broken](missing-after-title-tick.md) `\n',
                [("missing-after-title-tick.md", "path")],
                2,
            ),
            (
                "html comment in link title does not swallow later broken link",
                '[ok](b.md "see <!--") [broken](missing-after-title-comment.md) -->\n',
                [("missing-after-title-comment.md", "path")],
                2,
            ),
            (
                "html anchor in link title does not inject anchor",
                '[ok](b.md "<a id=\'fake-title-id\'>") [bad](#fake-title-id)\n',
                [("#fake-title-id", "anchor")],
                2,
            ),
        ]
        for label, content, want_broken, want_total in inline_html_cases:
            case_file = root / f"inline_html_{label.replace(' ', '_')}.md"
            case_file.write_text(content, encoding="utf-8")
            ih_broken, ih_total, _ih_skipped = check_links([case_file], root)
            ih_got = sorted((item["target"], item["kind"]) for item in ih_broken)
            if ih_got != sorted(want_broken) or ih_total != want_total:
                failures.append(
                    f"inline_html {label}: broken={ih_got}, total={ih_total}, expected {sorted(want_broken)} and {want_total}"
                )
        # Inline code takes precedence over HTML comments; links after comments/raw blocks and container anchors still work.
        html_live = root / "html_live.md"
        html_live.write_text(
            "> # Quoted Heading\n\n- # List Heading\n\n10. item\n\n    # Sub Heading\n\n"
            "<!--\n# Fake Heading\n<a id=\"fake-id\"></a>\n-->\n\n"
            "<pre>\n# Pre Heading\n<a id=\"pre-id\"></a>\n</pre>\n\n"
            "Use `<a id=\"code-id\"></a>` here.\n\n"
            "[ok-q](#quoted-heading) [ok-l](#list-heading) [ok-s](#sub-heading) "
            "[bad-fh](#fake-heading) [bad-fi](#fake-id) [bad-ph](#pre-heading) [bad-pi](#pre-id) [bad-ci](#code-id) "
            "`<!--` [code-before-comment](missing-after-code-comment.md) `-->`\n"
            "<div>\n<!-- odd ` tick -->\n[real-in-div](missing-after-div-comment.md) and ` tick\n</div>\n",
            encoding="utf-8",
        )
        hl_broken, hl_total, _hl_skipped = check_links([html_live], root)
        hl_got = sorted((item["target"], item["kind"]) for item in hl_broken)
        hl_want = sorted([
            ("#fake-heading", "anchor"),
            ("#fake-id", "anchor"),
            ("#pre-heading", "anchor"),
            ("#pre-id", "anchor"),
            ("#code-id", "anchor"),
            ("missing-after-code-comment.md", "path"),
            ("missing-after-div-comment.md", "path"),
        ])
        if hl_got != hl_want or hl_total != 10:
            failures.append(f"html_live: broken={hl_got}, total={hl_total}, expected {hl_want} and 10")
        # Emphasized and backslash-escaped-underscore headings must resolve their anchors.
        emph_heading = root / "emph_headings.md"
        emph_heading.write_text(
            "## __bold__\n\n## ___bold italic___\n\n## foo \\_bar\\_ baz\n\n## `__keep__` and __drop__\n\n"
            "[a](#bold) [b](#bold-italic) [c](#foo-_bar_-baz) [d](#__keep__-and-drop)\n",
            encoding="utf-8",
        )
        eh_broken, eh_total, _eh_skipped = check_links([emph_heading], root)
        if eh_broken or eh_total != 4:
            failures.append(f"emph_headings: broken={eh_broken}, total={eh_total}, expected [] and 4")
    for excluded in (
        REPO_ROOT / ".worktrees" / "a.md",
        REPO_ROOT / "local-data" / "a.md",
        REPO_ROOT / "local-lab/" / "a.md",
        REPO_ROOT / "references" / "Onslaught" / "README.md",
    ):
        if include_markdown_path(excluded):
            failures.append(f"include_markdown_path should exclude {excluded.relative_to(REPO_ROOT).as_posix()}")
    with tempfile.TemporaryDirectory() as tmp:
        # Links into rebuild/ from a frozen page: accepted only for the exact (page, target) pairs on the list. A moved file also
        # needs its new home; an archived path needs nothing more. The same target from another page, another path from a listed
        # page, a typo and every link from a live page are broken.
        root = Path(tmp)
        (root / "reverse-engineering" / "asset-formats").mkdir(parents=True)
        (root / "reverse-engineering" / "source-code").mkdir(parents=True)
        (root / "tools").mkdir()
        moved = root / "reverse-engineering" / "asset-formats" / "cmsh-mesh.md"
        moved.write_text(
            "[moved](../../rebuild/tools/cmsh_static_preview.py) [other moved](../../rebuild/tools/frontend-parity-plan.json) "
            "[unlisted](../../rebuild/PARITY.md)\n", encoding="utf-8")
        archived = root / "reverse-engineering" / "source-code" / "_index.md"
        archived.write_text("[archived](../../rebuild/PROVENANCE.md) [other archived](../../rebuild/OnslaughtRebuild.Core/RetailEventScheduler.cs) "
                            "[typo](../../rebuild/tools/materialize_retail_assets_test.py)\n", encoding="utf-8")
        stranger = root / "reverse-engineering" / "asset-formats" / "other.md"
        stranger.write_text("[moved](../../rebuild/tools/cmsh_static_preview.py) [archived](../../rebuild/PROVENANCE.md)\n", encoding="utf-8")
        live = root / "live.md"
        live.write_text("[moved](rebuild/tools/cmsh_static_preview.py) [archived](rebuild/PROVENANCE.md)\n", encoding="utf-8")
        files = [moved, archived, stranger, live]
        broken, total, skipped = check_links(files, root)
        got = sorted((item["path"], item["target"]) for item in broken)
        want = sorted([("reverse-engineering/asset-formats/cmsh-mesh.md", "../../rebuild/tools/cmsh_static_preview.py"),  # new home absent
                       ("reverse-engineering/asset-formats/cmsh-mesh.md", "../../rebuild/tools/frontend-parity-plan.json"),
                       ("reverse-engineering/asset-formats/cmsh-mesh.md", "../../rebuild/PARITY.md"),
                       ("reverse-engineering/source-code/_index.md", "../../rebuild/OnslaughtRebuild.Core/RetailEventScheduler.cs"),
                       ("reverse-engineering/source-code/_index.md", "../../rebuild/tools/materialize_retail_assets_test.py"),
                       ("reverse-engineering/asset-formats/other.md", "../../rebuild/tools/cmsh_static_preview.py"),
                       ("reverse-engineering/asset-formats/other.md", "../../rebuild/PROVENANCE.md"),
                       ("live.md", "rebuild/tools/cmsh_static_preview.py"), ("live.md", "rebuild/PROVENANCE.md")])
        if got != want or total != 10:
            failures.append(f"relocated rebuild/ links (no new home): broken {got} of {total}, expected {want} of 10")
        (root / "tools" / "cmsh_static_preview.py").write_text("x", encoding="utf-8")
        broken, total, skipped = check_links(files, root)
        got = sorted((item["path"], item["target"]) for item in broken)
        want = [w for w in want if w != ("reverse-engineering/asset-formats/cmsh-mesh.md", "../../rebuild/tools/cmsh_static_preview.py")]
        if got != sorted(want):
            failures.append(f"relocated rebuild/ links (new home present): broken {got}, expected {sorted(want)}")
        if len(archived_target_problems(root)) != 0 and any("is allowed as archived" in x for x in archived_target_problems(root)):
            failures.append(f"archived_target_problems on a tree without rebuild/: {archived_target_problems(root)}")
        if not any("is named in FROZEN_LINKS_TO_REBUILD" in x for x in archived_target_problems(root)):
            failures.append("archived_target_problems must name a listed page that the tree lacks")
        (root / "rebuild").mkdir()
        (root / ARCHIVED_TREE_PRESENT).write_text("x", encoding="utf-8")
        if len([x for x in archived_target_problems(root) if "is allowed as archived" in x]) != len(ARCHIVED_TREE_TARGETS):
            failures.append("archived_target_problems must name every allowed path that a still-present tree lacks")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".gitmodules").write_text('[submodule "refs/absent"]\n\tpath = refs/absent\n\turl = https://example.test/x.git\n'
                                         '[submodule "refs/present"]\n\tpath = refs/present\n\turl = https://example.test/y.git\n', encoding="utf-8")
        (root / "refs" / "absent").mkdir(parents=True)
        (root / "refs" / "present").mkdir(parents=True)
        (root / "refs" / "present" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        (root / "refs" / "present" / "here.cpp").write_text("x", encoding="utf-8")
        (root / "doc.md").write_text(
            "[a](refs/absent/one.cpp) [b](refs/absent/two.h) [ok](refs/present/here.cpp) [gone](refs/present/gone.cpp) "
            "[miss](refs/other/x.cpp)\n", encoding="utf-8")
        broken, total, skipped = check_links([root / "doc.md"], root)
        if skipped != {"refs/absent": 2}:
            failures.append(f"uninitialised submodule skips {skipped}, expected {{'refs/absent': 2}}")
        got = sorted(item["target"] for item in broken)
        if got != ["refs/other/x.cpp", "refs/present/gone.cpp"]:
            failures.append(f"submodule case found broken {got}; links into an initialised or undeclared tree must still fail")
        if uninitialised_submodules(root) != {"refs/absent": (root / "refs" / "absent").resolve()}:
            failures.append("uninitialised_submodules did not report exactly the absent checkout")
    print("md_link_check self-test: " + ("PASS" if not failures else f"FAIL {failures}"))
    return 0 if not failures else 1


def _nonempty_str(value: str) -> str:
    if not value or not value.strip():
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return value


def main() -> int:
    if "--self-test" in sys.argv[1:]:
        return self_test()
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out-dir",
        type=_nonempty_str,
        default=".artifacts/md-link-check",
        help="Output dir (workspace-relative)",
    )
    ap.add_argument("--date", default=_dt.date.today().isoformat(), help="Date stamp (YYYY-MM-DD)")
    ap.add_argument(
        "--scope",
        choices=("all", "public-core"),
        default="all",
        help="Markdown file scope to scan.",
    )
    ap.add_argument(
        "--check-only",
        action="store_true",
        help="Validate without writing markdown/json report artifacts.",
    )
    ap.add_argument(
        "--require-submodules",
        action="store_true",
        help="Fail instead of skipping links into submodules this clone has not initialised.",
    )
    args = ap.parse_args()

    md_files = iter_markdown_files(args.scope)
    broken, total_links, skipped = check_links(md_files, REPO_ROOT)
    broken += [{"path": "tools/md_link_check.py", "target": problem, "resolved": "", "kind": "archived-target"}
               for problem in archived_target_problems(REPO_ROOT)]

    payload: Dict[str, Any] = {
        "generated_utc": utc_now_iso(),
        "scope": args.scope,
        "files_scanned": len(md_files),
        "total_local_links_checked": total_links,
        "broken_links": broken,
        "broken_count": len(broken),
        "skipped_into_uninitialised_submodules": skipped,
    }

    out_json: Path | None = None
    if not args.check_only:
        out_dir = (REPO_ROOT / args.out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_json = out_dir / f"md-link-check-{args.date}.json"
        out_md = out_dir / f"md-link-check-{args.date}.md"
        out_json.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

        lines: List[str] = []
        lines.append(f"# Markdown Link Check ({args.date})")
        lines.append("")
        lines.append(f"- Files scanned: `{len(md_files)}`")
        lines.append(f"- Local links checked: `{total_links}`")
        lines.append(f"- Broken links and anchors: `{len(broken)}`")
        # State the bound. A report that prints "0 broken" without naming the set
        # it scanned reads as a repo-wide result; it is not one. Gitignored trees
        # (notably local-lab/, ~470 markdown files) are structurally invisible
        # here, so this report must never be cited as evidence that their links
        # resolve. Added 2026-07-28.
        if args.scope == "public-core":
            scope_note = (
                "an explicit list of public-core documents only. Every other "
                "markdown file in the repository is **not** scanned"
            )
        else:
            scope_note = (
                "**git-tracked markdown only** (`git ls-files '*.md'`). Gitignored "
                "trees are structurally invisible to this check — including "
                "`local-lab/` — and `include_markdown_path()` additionally drops "
                "`.git/`, `.venv/`, `.pytest_cache/`, `.worktrees/`, `node_modules/`, "
                "`release/artifacts/`, `.artifacts/`, `local-data/`, `local-lab/`, "
                "`references/`, `wave_*`, and any `/bin/` or "
                "`/obj/` path. A `0` above is a result about that set, not about "
                "the repository"
            )
        lines.append(f"- Scope: `{args.scope}` — {scope_note}.")
        lines.append("")
        if broken:
            lines.append("## Broken Links (Top 200)")
            lines.append("")
            for item in broken[:200]:
                lines.append(f"- `{item['path']}` -> `{item['target']}` ({item['kind']}; resolved `{item['resolved']}`)")
            if len(broken) > 200:
                lines.append(f"- ... (see `{out_json.relative_to(REPO_ROOT).as_posix()}`)")
        else:
            lines.append("No broken local links or anchors detected.")

        out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(out_md.relative_to(REPO_ROOT).as_posix())
        print(out_json.relative_to(REPO_ROOT).as_posix())

    print(f"Markdown files scanned: {len(md_files)}")
    print(f"Local links checked: {total_links}")
    skipped_note = ""
    if skipped:
        names = ", ".join(f"{name} ({count} links)" for name, count in sorted(skipped.items()))
        skipped_note = f" - SKIPPED, not checked: uninitialised submodule(s) {names}; run `git submodule update --init --recursive`"
        print("SKIPPED: links into submodules this clone has not initialised were NOT checked: " + names)
        print("Run `git submodule update --init --recursive` and check again for the full result.")
    if broken:
        for item in broken[:25]:
            print(f"- {item['path']} -> {item['target']}")
        if len(broken) > 25:
            print(f"- ... ({len(broken) - 25} more)")
        print(f"Markdown link check: FAIL ({len(broken)} broken local links)" + (f"; {sum(1 for b in broken if b['kind'] == 'anchor')} of them anchors" if any(b["kind"] == "anchor" for b in broken) else ""))
        return 1
    if skipped and args.require_submodules:
        print("Markdown link check: FAIL (--require-submodules and submodules are not initialised)" + skipped_note)
        return 1
    print("Markdown link check: PASS" + skipped_note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
