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
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_BULLET_LIST_RE = re.compile(r"^ {0,3}[-+*](?:[ \t]+|$)")
_ORDERED_LIST_RE = re.compile(r"^ {0,3}(?P<num>\d{1,9})[.)](?:[ \t]+|$)")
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
_HTML_TYPE7_START_RE = re.compile(
    r"^ {0,3}(?:<[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"(?:[ \t]*=[ \t]*(?:[^\s\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*[ \t]*/?>"
    r"|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)
_HTML_TAG_OR_ESCAPE_RE = re.compile(
    r"\\.|<!--.*?-->|<!\[CDATA\[.*?\]\]>|<!.*?>|<\?.*?\?>|</?[A-Za-z][A-Za-z0-9-]*(?:[\s/][^>]*)?>",
    re.S,
)


def _strip_bq_all(line: str) -> Tuple[int, str, int]:
    depth = 0
    pos = 0
    rest = line
    while True:
        m = re.match(r"^ {0,3}> ?", rest)
        if not m:
            break
        depth += 1
        pos += m.end()
        rest = rest[m.end():]
    return depth, rest, pos


def _is_fence_open(content: str) -> Tuple[str, int] | None:
    m = _FENCE_OPEN_RE.match(content)
    if not m or m.group("bq"):
        return None
    fence = m.group("fence")
    if fence[0] == "`" and "`" in m.group("info"):
        return None
    return fence[0], len(fence)


def _html_block_type(content: str, *, in_paragraph: bool) -> int | None:
    if _HTML_TYPE1_START_RE.match(content):
        return 1
    if _HTML_TYPE2_START_RE.match(content):
        return 2
    if _HTML_TYPE3_START_RE.match(content):
        return 3
    if _HTML_TYPE4_START_RE.match(content):
        return 4
    if _HTML_TYPE5_START_RE.match(content):
        return 5
    if _HTML_TYPE6_START_RE.match(content):
        return 6
    if not in_paragraph and _HTML_TYPE7_START_RE.match(content):
        return 7
    return None


def _html_block_ends(html_type: int, content: str) -> bool:
    if html_type == 1:
        return bool(_HTML_TYPE1_END_RE.search(content))
    if html_type == 2:
        return "-->" in content
    if html_type == 3:
        return "?>" in content
    if html_type == 4:
        return ">" in content
    if html_type == 5:
        return "]]>" in content
    return not content.strip()


def _match_list_marker(content: str, *, allow_empty: bool, allow_any_number: bool) -> Tuple[int, int, str] | None:
    """Return ``(marker_col, content_col, rest)`` for a CommonMark bullet/ordered list marker, or None."""
    if _THEMATIC_BREAK_RE.match(content):
        return None
    m = _BULLET_LIST_RE.match(content)
    if m:
        rest = content[m.end():]
        if not allow_empty and not rest.strip():
            return None
        marker_col = len(content) - len(content.lstrip(" "))
        content_col = m.end() if rest.strip() else marker_col + 2
        return marker_col, content_col, rest
    m = _ORDERED_LIST_RE.match(content)
    if m:
        rest = content[m.end():]
        if not allow_empty and not rest.strip():
            return None
        if not allow_any_number and m.group("num") != "1":
            return None
        marker_col = len(content) - len(content.lstrip(" "))
        content_col = m.end() if rest.strip() else (m.end() if content.endswith((" ", "\t")) else m.end() + 1)
        return marker_col, content_col, rest
    return None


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


def _strip_list_indent(line: str, target_cols: int) -> Tuple[int, str] | None:
    """Consume leading spaces/tabs covering at least ``target_cols`` columns (4-space tab stops)."""
    if target_cols <= 0:
        return 0, line
    cols = 0
    idx = 0
    n = len(line)
    while idx < n and cols < target_cols:
        ch = line[idx]
        if ch == " ":
            cols += 1
            idx += 1
        elif ch == "\t":
            cols += 4 - (cols % 4)
            idx += 1
        else:
            return None
    if cols < target_cols:
        return None
    return idx, (" " * (cols - target_cols)) + line[idx:]


def _leading_columns(line: str) -> int:
    cols = 0
    for ch in line:
        if ch == " ":
            cols += 1
        elif ch == "\t":
            cols += 4 - (cols % 4)
        else:
            break
    return cols


def _iter_inline_spans(text: str) -> List[Tuple[int, int]]:
    """Split Markdown text into CommonMark/GFM inline-content spans (paragraphs, ATX headings, and table cells)."""
    lines: List[Tuple[int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        raw_end = n if nl < 0 else nl
        end_no_eol = raw_end - 1 if raw_end > pos and text[raw_end - 1] == "\r" else raw_end
        lines.append((pos, end_no_eol, text[pos:end_no_eol]))
        if nl < 0:
            break
        pos = nl + 1

    spans: List[Tuple[int, int]] = []
    para_start: int | None = None
    para_end = 0
    para_bq = 0
    para_inner_bq = 0
    list_indents: List[int] = []
    list_bq = 0
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_bq = 0
    html_type: int | None = None
    html_bq = 0

    def close_para() -> None:
        nonlocal para_start, para_inner_bq
        if para_start is not None:
            spans.append((para_start, para_end))
            para_start = None
        para_inner_bq = 0

    def try_consume_table(
        header_idx: int,
        header_content: str,
        header_offset: int,
        bq_depth: int,
        strip_indent: int,
        in_list: bool,
    ) -> int | None:
        if header_idx + 1 >= len(lines) or header_content.startswith("    ") or header_content.startswith("\t"):
            return None
        _next_start, _next_end, next_raw = lines[header_idx + 1]
        next_bq, next_after_bq, _next_bq_len = _strip_bq_all(next_raw)
        if next_bq != bq_depth:
            return None
        stripped_next = _strip_list_indent(next_after_bq, strip_indent)
        if stripped_next is None:
            return None
        _next_chars, next_content = stripped_next
        delim_cols = _table_delimiter_columns(next_content)
        if delim_cols is None:
            return None
        header_cells = _table_cell_ranges(header_content, header_offset)
        if len(header_cells) != delim_cols:
            return None
        close_para()
        spans.extend(header_cells)
        j = header_idx + 2
        while j < len(lines):
            row_start, _row_end, row_raw = lines[j]
            row_bq, row_after_bq, row_bq_len = _strip_bq_all(row_raw)
            if row_bq != bq_depth or not row_after_bq.strip():
                break
            stripped_row = _strip_list_indent(row_after_bq, strip_indent)
            if stripped_row is None:
                break
            row_chars, row_content = stripped_row
            row_offset = row_start + row_bq_len + row_chars
            if (
                _ATX_START_RE.match(row_content)
                or _THEMATIC_BREAK_RE.match(row_content)
                or _is_fence_open(row_content) is not None
                or _html_block_type(row_content, in_paragraph=True) is not None
                or _match_list_marker(row_content, allow_empty=False, allow_any_number=in_list) is not None
                or re.match(r"^ {0,3}>", row_content)
            ):
                break
            extra_pad = len(row_content) - len(row_after_bq[row_chars:])
            row_cells = _table_cell_ranges(row_content, row_offset - extra_pad)
            spans.extend((max(row_offset, s), max(row_offset, e)) for s, e in row_cells)
            j += 1
        return j

    i = 0
    total = len(lines)
    while i < total:
        line_start, line_end, raw = lines[i]
        if in_fence:
            rest = _strip_bq_prefix(raw, fence_bq) if fence_bq else raw
            if rest is None:
                in_fence = False
            else:
                close_m = _FENCE_CLOSE_RE.match(rest)
                if close_m and close_m.group("fence")[0] == fence_char and len(close_m.group("fence")) >= fence_len:
                    in_fence = False
                i += 1
                continue

        if html_type is not None:
            rest = _strip_bq_prefix(raw, html_bq) if html_bq else raw
            if rest is None:
                html_type = None
            elif html_type in (6, 7):
                if not rest.strip():
                    html_type = None
                i += 1
                continue
            else:
                if _html_block_ends(html_type, rest):
                    html_type = None
                i += 1
                continue

        bq_depth, after_bq, bq_len = _strip_bq_all(raw)
        if not after_bq.strip():
            close_para()
            if bq_depth != list_bq:
                list_indents = []
            i += 1
            continue

        if para_start is not None and bq_depth > para_bq:
            close_para()
            list_indents = []

        if bq_depth != list_bq:
            list_indents = []
            list_bq = bq_depth

        lead_cols = _leading_columns(after_bq)
        if para_start is None:
            while list_indents and list_indents[-1] > lead_cols:
                list_indents.pop()

        strip_indent = 0
        for ind in list_indents:
            if ind <= lead_cols:
                strip_indent = ind
        stripped = _strip_list_indent(after_bq, strip_indent)
        assert stripped is not None
        strip_chars, content = stripped
        content_extra_pad = len(content) - len(after_bq[strip_chars:])
        content_offset = line_start + bq_len + strip_chars

        inner_bq = 0
        if strip_indent > 0:
            inner_bq, inner_rest, inner_bq_len = _strip_bq_all(content)
            if inner_bq > 0:
                if para_start is not None and inner_bq > para_inner_bq:
                    close_para()
                content_offset += max(0, inner_bq_len - content_extra_pad)
                content_extra_pad = max(0, content_extra_pad - inner_bq_len)
                content = inner_rest
                if not content.strip():
                    close_para()
                    i += 1
                    continue

        fence = _is_fence_open(content)
        if fence is not None:
            close_para()
            fence_char, fence_len = fence
            fence_bq = bq_depth
            in_fence = True
            i += 1
            continue

        if _THEMATIC_BREAK_RE.match(content):
            close_para()
            i += 1
            continue

        if para_start is not None and bq_depth == para_bq and _SETEXT_UNDERLINE_RE.match(content):
            close_para()
            i += 1
            continue

        if _ATX_START_RE.match(content):
            close_para()
            spans.append((content_offset, line_end))
            i += 1
            continue

        ht = _html_block_type(content, in_paragraph=(para_start is not None))
        if ht is not None:
            close_para()
            if ht in (1, 2, 3, 4, 5) and _html_block_ends(ht, content):
                html_type = None
            else:
                html_type = ht
                html_bq = bq_depth
            i += 1
            continue

        in_list_context = bool(list_indents)
        lm = _match_list_marker(
            content,
            allow_empty=(para_start is None or in_list_context),
            allow_any_number=(para_start is None or in_list_context),
        )
        if lm is not None:
            close_para()
            marker_col, content_col, rest = lm
            abs_marker_col = strip_indent + marker_col
            while list_indents and list_indents[-1] > abs_marker_col:
                list_indents.pop()
            new_indent = strip_indent + content_col
            list_indents.append(new_indent)
            list_bq = bq_depth
            rest_offset = content_offset + max(0, content_col - content_extra_pad)
            rest_bq, rest_after_bq, rest_bq_len = _strip_bq_all(rest)
            if rest_bq > 0:
                rest = rest_after_bq
                rest_offset += rest_bq_len
            if not rest.strip():
                i += 1
                continue
            rest_fence = _is_fence_open(rest)
            if rest_fence is not None:
                fence_char, fence_len = rest_fence
                fence_bq = bq_depth
                in_fence = True
                i += 1
                continue
            if _THEMATIC_BREAK_RE.match(rest):
                i += 1
                continue
            if _ATX_START_RE.match(rest):
                spans.append((rest_offset, line_end))
                i += 1
                continue
            rest_ht = _html_block_type(rest, in_paragraph=False)
            if rest_ht is not None:
                if not (rest_ht in (1, 2, 3, 4, 5) and _html_block_ends(rest_ht, rest)):
                    html_type = rest_ht
                    html_bq = bq_depth
                i += 1
                continue
            if rest_bq == 0:
                table_next = try_consume_table(i, rest, rest_offset, bq_depth, new_indent, True)
                if table_next is not None:
                    i = table_next
                    continue
            para_start = rest_offset
            para_end = line_end
            para_bq = bq_depth
            para_inner_bq = rest_bq
            i += 1
            continue

        table_next = try_consume_table(i, content, content_offset - content_extra_pad, bq_depth, strip_indent, in_list_context)
        if table_next is not None:
            i = table_next
            continue

        if para_start is None:
            para_start = content_offset
            para_end = line_end
            para_bq = bq_depth
            para_inner_bq = inner_bq
        else:
            para_end = line_end
        i += 1

    close_para()
    return spans


def _scan_inline_code_in_span(text: str, span_start: int, span_end: int) -> List[Tuple[int, int]]:
    """Find CommonMark backtick inline code spans within a single inline span ``[span_start, span_end)``."""
    ranges: List[Tuple[int, int]] = []
    i = span_start
    while i < span_end:
        if text[i] == "\\" and i + 1 < span_end:
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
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
            ranges.append((start, found_end))
            i = found_end
    return ranges


def inline_code_ranges(text: str) -> List[Tuple[int, int]]:
    """Ranges whose apparent ``[label](target)`` syntax is literal code (including CommonMark multi-line spans)."""
    ranges: List[Tuple[int, int]] = []
    for span_start, span_end in _iter_inline_spans(text):
        ranges.extend(_scan_inline_code_in_span(text, span_start, span_end))
    return ranges


def inside_any_range(position: int, ranges: List[Tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in ranges)


def _scan_link_target(text: str, start: int, limit: int | None = None) -> Tuple[str, int] | None:
    """Scan a Markdown inline-link target starting just after ``](``.

    Handles angle-bracketed destinations (``<path>``), balanced parentheses in
    destinations (``file_(1).md``), and quoted/parenthesized titles that contain
    parentheses (``b.md "see (notes)"``), with a same-line fallback so malformed
    unquoted spaces are still reported as broken paths.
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
        has_label = False
        close_bracket = -1
        while j < end:
            span_end = _code_span_end(j, code_ranges, code_starts)
            if span_end is not None:
                has_label = True
                j = min(span_end, end)
                continue
            ch = text[j]
            if ch == "\\" and j + 1 < end:
                has_label = True
                j += 2
                continue
            if ch == "\n" and j + 1 < end and text[j + 1] == "\n":
                break
            if ch == "[":
                bracket_depth += 1
                saw_nested_bracket = True
                has_label = True
                j += 1
                continue
            if ch == "]":
                if bracket_depth == 0:
                    close_bracket = j
                    break
                bracket_depth -= 1
                has_label = True
                j += 1
                continue
            has_label = True
            j += 1
        if (
            close_bracket >= 0
            and has_label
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


def _unwrap_inline_links(text: str) -> str:
    """Replace inline images/links (including parenthesized URLs/titles) and reference links with their label text."""
    code_ranges = _scan_inline_code_in_span(text, 0, len(text))
    code_starts = [start for start, _end in code_ranges]
    out: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        code_end = _code_span_end(i, code_ranges, code_starts)
        if code_end is not None:
            out.append(text[i:code_end])
            i = code_end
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
                span_end = _code_span_end(j, code_ranges, code_starts)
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
            if close_bracket >= 0 and close_bracket + 1 < n and _code_span_end(close_bracket + 1, code_ranges, code_starts) is None:
                if text[close_bracket + 1] == "(":
                    scanned = _scan_link_target(text, close_bracket + 2, limit=n)
                    if scanned is not None:
                        _raw_target, end_pos = scanned
                        out.append(_unwrap_inline_links(text[open_bracket + 1:close_bracket]))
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
                            out.append(_unwrap_inline_links(text[open_bracket + 1:close_bracket]))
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
    if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
        inner = inner[1:-1]
    return inner


def heading_text(markdown: str) -> str:
    """The text of a heading as it renders: images and links to their text, HTML tags, code ticks and emphasis marks dropped."""
    text = _unwrap_inline_links(markdown)
    code_ranges = _scan_inline_code_in_span(text, 0, len(text))
    placeholders: List[str] = []
    sentinel = "\x00"
    while sentinel in text:
        sentinel += "\x00"
    if code_ranges:
        parts: List[str] = []
        pos = 0
        for start, end in code_ranges:
            parts.append(text[pos:start])
            idx = len(placeholders)
            placeholders.append(_unwrap_code_span(text[start:end]))
            parts.append(f"{sentinel}{idx}{sentinel}")
            pos = end
        parts.append(text[pos:])
        text = "".join(parts)
    text = _HTML_TAG_OR_ESCAPE_RE.sub(lambda m: m.group(0) if m.group(0).startswith("\\") else "", text)
    text = text.replace("`", "").replace("*", "").replace("~~", "")
    text = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", text)
    for idx, content in enumerate(placeholders):
        text = text.replace(f"{sentinel}{idx}{sentinel}", content)
    return text


def slugify(markdown: str) -> str:
    """GitHub's heading slug: lower case; letters, marks, numbers, '-' and '_' kept; every space a hyphen; the rest dropped."""
    text = heading_text(markdown).strip().lower()
    kept = [ch for ch in text if ch in " -_" or unicodedata.category(ch)[0] in "LMN"]
    return "".join(kept).replace(" ", "-")


def anchors_in(text: str) -> Set[str]:
    """Every anchor a Markdown document offers: its ATX headings' slugs (a repeated one numbered -1, -2, ...) and raw-HTML ids."""
    scan = strip_fenced_code(text)
    anchors: Set[str] = set(HTML_ANCHOR_RE.findall(scan))
    seen: Dict[str, int] = {}
    for line in scan.splitlines():
        match = ATX_HEADING_RE.match(line)
        if not match or not match.group(2).strip():
            continue
        base = slugify(match.group(2))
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
        scan = strip_fenced_code(read_text(p))
        code_ranges = inline_code_ranges(scan)
        for _start, raw in iter_inline_links(scan, code_ranges):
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
    ]
    failures += [f"slug of {text!r}: {slugify(text)!r}, expected {want!r}" for text, want in slugs if slugify(text) != want]
    if heading_text("See [X](foo_(1).md)") != "See X":
        failures.append(f"heading_text('See [X](foo_(1).md)')={heading_text('See [X](foo_(1).md)')!r}, expected 'See X'")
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
