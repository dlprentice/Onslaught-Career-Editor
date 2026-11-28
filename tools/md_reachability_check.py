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
