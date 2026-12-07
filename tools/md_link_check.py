#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Repo-wide offline Markdown link and heading-anchor checker.

Checks relative local links and `#anchor` fragments across git-tracked Markdown
files. External URLs, line anchors (`#L12`), and links inside code blocks,
inline code spans, or HTML comments are ignored. Links into uninitialised
submodules declared in `.gitmodules` are skipped and reported unless
`--require-submodules` is passed.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]

PUBLIC_CORE_MARKDOWN = (
    "README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md",
    "docs/GOAL.md", "docs/PROGRAM.md", "docs/PROJECT-INDEX.md",
    "docs/CURRENT_CAPABILITIES.md", "docs/VALIDATION.md",
    "lore/_index.md", "tools/README.md",
)
EXCLUDED_PREFIXES = (
    ".git/", ".venv/", ".pytest_cache/", ".worktrees/", "node_modules/",
    "release/artifacts/", ".artifacts/", "local-data/", "local-lab/",
    "references/", "wave_",
)

_FENCE_OPEN_RE = re.compile(r"^([`~]{3,})(.*)$")
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])(?:([ \t]+)|$)")
_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}(?:>[ \t]?)*[ \t]{0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_HTML_ANCHOR_RE = re.compile(r"""<(?!/)[^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)
_LINE_ANCHOR_RE = re.compile(r"^L\d+(?:C\d+)?(?:-L\d+(?:C\d+)?)?$")
_REF_DEF_RE = re.compile(r"""^[ \t]{0,3}\[([^\]]+)\]:[ \t]*<?([^>\s]+)>?(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^)]*\)))?[ \t]*$""")
_RAW_OPEN_RE = re.compile(r"<(pre|script|style|textarea)(?:\s[^>]*)?>", re.I)
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n")
_CODE_SPAN_BREAK_RE = re.compile(r"\r?\n[ \t]*(?:\r?\n|(?:[-*+]|\d+[.)])[ \t]+)")
_TABLE_DELIM_RE = re.compile(r"^[ \t]*\|?(?:[ \t]*:?-{1,}:?[ \t]*\|)+[ \t]*(?::?-{1,}:?[ \t]*)?\|?[ \t]*$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)(?:\\\\)*\|")
_HTML_TAG_RE = re.compile(
    r"""<(?:[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][A-Za-z0-9_.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?|/[A-Za-z][A-Za-z0-9-]*\s*)>"""
)
_TITLE_RE = re.compile(r"""\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\))\s*""", re.S)


def is_markdown_name(name: str) -> bool:
    return name.lower().endswith(".md")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")


def include_markdown_path(path: Path) -> bool:
    rel = path.relative_to(REPO_ROOT).as_posix()
    return not any(rel.startswith(p) for p in EXCLUDED_PREFIXES) and "/bin/" not in rel and "/obj/" not in rel


def iter_markdown_files(scope: str = "all") -> List[Path]:
    if scope == "public-core":
        return sorted([REPO_ROOT / r for r in PUBLIC_CORE_MARKDOWN if (REPO_ROOT / r).is_file()], key=lambda p: p.as_posix())
    try:
        res = subprocess.run(["git", "ls-files", "--", ":(icase)*.md"], cwd=REPO_ROOT, check=True, capture_output=True, text=True)
        files = [REPO_ROOT / l for l in res.stdout.splitlines() if l.strip()]
        files = [p for p in files if p.is_file() and is_markdown_name(p.name) and include_markdown_path(p)]
        if files:
            return sorted(files, key=lambda p: p.as_posix())
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return sorted([p for p in REPO_ROOT.rglob("*") if p.is_file() and is_markdown_name(p.name) and include_markdown_path(p)], key=lambda p: p.as_posix())


def uninitialised_submodules(root: Path) -> Dict[str, Path]:
    gm = root / ".gitmodules"
    if not gm.is_file():
        return {}
    declared = re.findall(r"^\s*path\s*=\s*(\S+)\s*$", read_text(gm), flags=re.M)
    return {rel: (root / rel).resolve() for rel in declared if not (root / rel / ".git").exists()}


def _strip_containers(line: str) -> Tuple[str, int, int | None]:
    """Strip nested blockquote/list prefixes; return (content, leading_spaces, list_content_col)."""
    rest, col, list_col = line.expandtabs(4), 0, None
    while True:
        s = rest.lstrip(" ")
        ind = len(rest) - len(s)
        if ind <= 3 and s.startswith(">"):
            step = 2 if s.startswith("> ") else 1
            rest, col = s[step:], col + ind + step
            continue
        m = _LIST_MARKER_RE.match(s) if ind <= 3 else None
        if m:
            ws = m.group(1) or ""
            consumed = m.end() - max(0, len(ws) - 1) if len(ws) >= 5 else m.end()
            col += ind + consumed
            list_col, rest = col, s[consumed:]
            continue
        return s, ind, list_col


def _strip_blockquotes(line: str) -> Tuple[str, int]:
    """Strip nested blockquote prefixes (<= 3 leading spaces each); return (content, leading_spaces)."""
    rest = line.expandtabs(4)
    while True:
        s = rest.lstrip(" ")
        ind = len(rest) - len(s)
        if ind <= 3 and s.startswith(">"):
            rest = s[2:] if s.startswith("> ") else s[1:]
            continue
        return s, ind


def _mask_lines(text: str, mask_indented: bool) -> str:
    """Replace fenced (and optionally indented) code blocks with spaces, preserving line count."""
    out: List[str] = []
    fence_char, fence_len, fence_base, prev_blank, in_indented, list_cont = "", 0, 0, True, False, None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        nl = line[len(body):]
        if fence_char:
            s, close_ind = _strip_blockquotes(body)
            if close_ind <= fence_base + 3 and s.startswith(fence_char * fence_len) and s.strip(fence_char + " \t") == "":
                fence_char, fence_len, fence_base = "", 0, 0
            out.append(" " * len(body) + nl); prev_blank = False; continue
        if not body.strip():
            in_indented, prev_blank = False, True; out.append(line); continue
        raw_ind = len(body.expandtabs(4)) - len(body.expandtabs(4).lstrip(" "))
        rest, ind, list_col = _strip_containers(body)
        if list_col is not None:
            list_cont, in_indented = list_col, False
        elif list_cont is not None and raw_ind < list_cont:
            list_cont = None
        eff_ind = (ind - list_cont) if (list_col is None and list_cont is not None and ind >= list_cont) else ind
        m_fence = _FENCE_OPEN_RE.match(rest) if eff_ind <= 3 else None
        if m_fence and not (m_fence.group(1)[0] == "`" and "`" in m_fence.group(2)):
            fence_char, fence_len = m_fence.group(1)[0], len(m_fence.group(1))
            fence_base = list_cont if list_cont is not None else 0
            in_indented, prev_blank = False, False; out.append(" " * len(body) + nl); continue
        if mask_indented and (
            (list_col is not None and ind >= 4) or (in_indented and ind >= 4)
            or (prev_blank and list_col is None and ind >= 4 and (list_cont is None or raw_ind >= list_cont + 4))
        ):
            in_indented, prev_blank = True, False; out.append(" " * len(body) + nl); continue
        in_indented, prev_blank = False, False; out.append(line)
    return "".join(out)


def _is_table_row(text: str, line_start: int, line_end: int) -> bool:
    line = text[line_start:line_end].rstrip("\r")
    if line.lstrip(" \t").startswith("|"):
        return True
    if not _UNESCAPED_PIPE_RE.search(line):
        return False
    # Check adjacent lines for a GFM table delimiter row (or pipe-started row).
    if line_end < len(text):
        n_end = text.find("\n", line_end + 1)
        nxt = text[line_end + 1 : len(text) if n_end == -1 else n_end].rstrip("\r")
        if _TABLE_DELIM_RE.match(nxt):
            return True
    pos = line_start
    while pos > 0:
        prev_start = text.rfind("\n", 0, pos - 1) + 1
        prev = text[prev_start : pos - 1].rstrip("\r")
        if _TABLE_DELIM_RE.match(prev):
            return True
        if not prev.strip() or not _UNESCAPED_PIPE_RE.search(prev):
            break
        pos = prev_start
    return False


def _code_span_end(text: str, pos: int) -> int | None:
    m = re.match(r"`+", text[pos:])
    if not m:
        return None
    ticks, start = m.group(0), pos + len(m.group(0))
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    if line_end == -1:
        line_end = len(text)
    limit = len(text)
    if _is_table_row(text, line_start, line_end):
        limit = line_end
        pm = _UNESCAPED_PIPE_RE.search(text, start, limit)
        if pm:
            limit = pm.start()
    else:
        bm = _CODE_SPAN_BREAK_RE.search(text, start)
        if bm:
            limit = bm.start()
    close = re.search(rf"(?<!`){re.escape(ticks)}(?!`)", text[start:limit])
    return (start + close.end()) if close else None


def _is_block_start(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    s, ind = _strip_blockquotes(text[line_start:pos])
    return s == "" and ind <= 3


def _mask_html(text: str) -> str:
    """Mask HTML comments, PIs, DOCTYPE, CDATA, and raw HTML blocks, respecting inline code and tag attributes."""
    blank = lambda seg: "".join("\n" if c == "\n" else " " for c in seg)
    n, i, out = len(text), 0, []
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2]); i += 2; continue
        if ch == "`" and (end := _code_span_end(text, i)) is not None:
            out.append(text[i:end]); i = end; continue
        if ch == "<":
            for opener, closer in (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>")):
                if text.startswith(opener, i):
                    c = text.find(closer, i + len(opener))
                    end = c + len(closer) if c != -1 else n
                    out.append(blank(text[i:end])); i = end; break
            else:
                if re.match(r"<!DOCTYPE\b", text[i : i + 12], re.I):
                    c = text.find(">", i + 9)
                    end = c + 1 if c != -1 else n
                    out.append(blank(text[i:end])); i = end; continue
                if m_raw := _RAW_OPEN_RE.match(text, i):
                    if _is_block_start(text, i):
                        mc = re.search(rf"</{m_raw.group(1)}\s*>", text[m_raw.end():], re.I)
                        end = (m_raw.end() + mc.end()) if mc else n
                        out.append(blank(text[i:end])); i = end; continue
                    bm = _BLANK_LINE_RE.search(text, m_raw.end())
                    search_end = bm.start() if bm else n
                    mc = re.search(rf"</{m_raw.group(1)}\s*>", text[m_raw.end():search_end], re.I)
                    if mc:
                        end = m_raw.end() + mc.end()
                        out.append(blank(text[i:end])); i = end; continue
                if m_tag := _HTML_TAG_RE.match(text, i):
                    out.append(m_tag.group(0)); i = m_tag.end(); continue
                out.append(ch); i += 1
            continue
        out.append(ch); i += 1
    return "".join(out)


def strip_fenced_code(text: str) -> str:
    return _mask_lines(text, mask_indented=False)


def strip_code_blocks_and_html_comments(text: str) -> str:
    return _mask_html(_mask_lines(text, mask_indented=True))


def extract_code_spans(text: str) -> List[str]:
    """Return unwrapped text of inline code spans outside code blocks and HTML comments."""
    cleaned, spans, i, n = strip_code_blocks_and_html_comments(text), [], 0, 0
    n = len(cleaned)
    while i < n:
        if cleaned[i] == "\\" and i + 1 < n:
            i += 2; continue
        if cleaned[i] == "`" and (end := _code_span_end(cleaned, i)) is not None:
            ticks = len(re.match(r"`+", cleaned[i:]).group(0))
            inner = cleaned[i + ticks : end - ticks]
            if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                inner = inner[1:-1]
            spans.append(inner); i = end; continue
        i += 1
    return spans


def _scan_dest(text: str, start: int) -> Tuple[str, int] | None:
    """Scan `(target [title])` starting after `(`, returning `(target, index_after_close_paren)`."""
    n, i = len(text), start
    while i < n and text[i] in " \t\r\n":
        i += 1
    if i >= n:
        return None
    if text[i] == ")":
        return "", i + 1
    if text[i] == "<":
        close = text.find(">", i + 1)
        if close == -1 or "\n" in text[i:close]:
            return None
        dest, j = text[i + 1 : close].strip(), close + 1
    else:
        j, depth = i, 0
        while j < n and text[j] not in " \t\r\n":
            if text[j] == "\\" and j + 1 < n:
                j += 2; continue
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                if depth == 0:
                    break
                depth -= 1
            j += 1
        dest = text[i:j]
    if m_title := _TITLE_RE.match(text, j):
        j = m_title.end()
    else:
        while j < n and text[j] in " \t\r\n":
            j += 1
    return (dest, j + 1) if (j < n and text[j] == ")") else None


def extract_links(text: str) -> List[str]:
    """Extract inline and reference link/image destinations outside code blocks and HTML comments."""
    cleaned = strip_code_blocks_and_html_comments(text)
    ref_defs = {" ".join(m.group(1).strip().lower().split()): m.group(2) for line in cleaned.splitlines() if (m := _REF_DEF_RE.match(line))}
    targets: List[str] = []

    def _scan(start: int, end: int) -> None:
        i = start
        while i < end:
            if cleaned[i] == "\\" and i + 1 < end:
                i += 2; continue
            if cleaned[i] == "`":
                i = min(se, end) if (se := _code_span_end(cleaned, i)) is not None else i + 1; continue
            if cleaned[i] != "[":
                i += 1; continue
            j, depth, nested, close = i + 1, 0, False, -1
            while j < end:
                if cleaned[j] == "\\" and j + 1 < end:
                    j += 2; continue
                if cleaned[j] == "`" and (se := _code_span_end(cleaned, j)) is not None:
                    j = min(se, end); continue
                if cleaned[j] == "\n" and j + 1 < end and cleaned[j + 1] == "\n":
                    break
                if cleaned[j] == "[":
                    depth += 1; nested = True
                elif cleaned[j] == "]":
                    if depth == 0:
                        close = j; break
                    depth -= 1
                j += 1
            if close != -1 and close + 1 < end and cleaned[close + 1] == "(" and (sc := _scan_dest(cleaned, close + 2)):
                targets.append(sc[0])
                if nested:
                    _scan(i + 1, close)
                i = sc[1]; continue
            if close != -1 and close + 1 < end and cleaned[close + 1] == "[":
                rc = cleaned.find("]", close + 2, end)
                if rc != -1 and "\n" not in cleaned[close + 2 : rc]:
                    key = " ".join((cleaned[close + 2 : rc] or cleaned[i + 1 : close]).strip().lower().split())
                    if key in ref_defs:
                        targets.append(ref_defs[key])
                        if nested:
                            _scan(i + 1, close)
                        i = rc + 1; continue
            i += 1

    _scan(0, len(cleaned))
    return targets


def is_external_target(target: str) -> bool:
    t = target.strip().lower()
    return not t or t.startswith(("http://", "https://", "mailto:", "tel:")) or "://" in t


def normalize_target(target: str) -> str:
    return unquote(re.split(r"[#?]", target.strip(), maxsplit=1)[0]).strip()


def fragment_of(target: str) -> str:
    return unquote(target.strip().split("#", 1)[1]).strip() if "#" in target else ""


def resolve_local_target(md_path: Path, target: str, root: Path = REPO_ROOT) -> Path:
    return (root / target.lstrip("/")).resolve() if target.startswith("/") else (md_path.parent / target).resolve()


def heading_text(raw: str) -> str:
    """Plain text of an ATX heading as GitHub slugifies it."""
    s, out, i, n = raw.strip(), [], 0, len(raw.strip())
    while i < n:
        bang = s[i] == "!" and i + 1 < n and s[i + 1] == "["
        if (s[i] == "[" or bang) and (cb := s.find("]", (ob := i + 1 if bang else i) + 1)) != -1 and cb + 1 < n and s[cb + 1] == "(" and (sc := _scan_dest(s, cb + 2)):
            out.append(s[ob + 1 : cb]); i = sc[1]; continue
        out.append(s[i]); i += 1
    s = re.sub(r"(`+)(.+?)\1", r"\2", "".join(out))
    s = _HTML_TAG_RE.sub("", s)
    s = re.sub(r"(?<!\\)[*~]+", "", s)
    s = re.sub(r"(?<!\\)(?<!\w)_+|(?<!\\)_+(?!\w)", "", s)
    return re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])", r"\1", s).strip()


def slugify(text: str) -> str:
    s = unicodedata.normalize("NFKC", text).lower()
    return "".join(c for c in s if c in (" ", "-", "_") or unicodedata.category(c)[0] in ("L", "N")).replace(" ", "-")


def anchors_in(text: str) -> Set[str]:
    cleaned, anchors, seen = strip_code_blocks_and_html_comments(text), set(), {}
    for line in cleaned.splitlines():
        if m := _ATX_HEADING_RE.match(line):
            if base := slugify(heading_text(m.group(2))):
                cnt = seen.get(base, 0)
                anchors.add(base if cnt == 0 else f"{base}-{cnt}")
                seen[base] = cnt + 1
    no_code = re.sub(r"(`+)(?:(?!\1).)+?\1", "", cleaned, flags=re.S)
    anchors.update(m.group(1).strip().lower() for m in _HTML_ANCHOR_RE.finditer(re.sub(r"\\<", "", no_code)))
    return anchors


def check_links(md_files: List[Path], root: Path = REPO_ROOT) -> Tuple[List[Dict[str, str]], int, Dict[str, int]]:
    broken, total_links, skipped, anchor_cache = [], 0, {}, {}
    absent_subs = uninitialised_submodules(root)
    anchors_for = lambda p: anchor_cache.setdefault(p, anchors_in(read_text(p)))
    for md in md_files:
        rel_md = md.relative_to(root).as_posix()
        for raw in extract_links(read_text(md)):
            if is_external_target(raw):
                continue
            frag, target = fragment_of(raw), normalize_target(raw)
            total_links += 1
            if not target:
                if frag and not _LINE_ANCHOR_RE.match(frag) and frag.lower() not in anchors_for(md):
                    broken.append({"path": rel_md, "target": raw, "resolved": md.as_posix(), "kind": "anchor"})
                continue
            resolved = resolve_local_target(md, target, root)
            if (sub := next((k for k, d in absent_subs.items() if resolved.is_relative_to(d)), None)) is not None:
                skipped[sub] = skipped.get(sub, 0) + 1; total_links -= 1; continue
            if not resolved.exists():
                broken.append({"path": rel_md, "target": raw, "resolved": resolved.as_posix(), "kind": "file"})
            elif frag and not _LINE_ANCHOR_RE.match(frag) and resolved.is_file() and is_markdown_name(resolved.name) and frag.lower() not in anchors_for(resolved):
                broken.append({"path": rel_md, "target": raw, "resolved": resolved.as_posix(), "kind": "anchor"})
    return broken, total_links, skipped


def self_test() -> int:
    failures: List[str] = []
    if not is_markdown_name("README.MD") or not is_markdown_name("doc.md") or is_markdown_name("notes.txt"):
        failures.append("is_markdown_name")
    for raw, want in (("if a<b + c>d", "if a<b + c>d"), ("See [X](foo_(1).md)", "See X"), (r"foo \_bar\_ baz", "foo _bar_ baz")):
        if heading_text(raw) != want:
            failures.append(f"heading_text({raw!r})={heading_text(raw)!r}")
    sample = '# Hello, World!\n## Repeat\n## Repeat\n<a id="custom-id"></a>\n```md\n# Fake\n<a id="fake-id"></a>\n```\n<!-- # Cmt <a id="c-id"></a> -->\n'
    if anchors_in(sample) != {"hello-world", "repeat", "repeat-1", "custom-id"}:
        failures.append(f"anchors_in={sorted(anchors_in(sample))}")
    for rel in ("local-lab/" + "a.md", "local-data/a.md", "references/a.md", ".artifacts/a.md"):
        if include_markdown_path(REPO_ROOT / rel):
            failures.append(f"should exclude {rel}")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        (root / "target.md").write_text("# Good Heading\n## Dup\n## Dup\n", encoding="utf-8")
        (root / "foo_(1).md").write_text("# Paren\n", encoding="utf-8")
        (root / "with space.md").write_text("# Space\n", encoding="utf-8")
        (root / "img.png").write_bytes(b"PNG")
        (root / "index.md").write_text(
            "[ok](target.md#good-heading)\n[dup](target.md#dup-1)\n[paren](foo_(1).md)\n"
            '[angle](<with space.md>)\n[titled](target.md "a title")\n[![img](img.png)](target.md)\n'
            "[ref-ok][r1]\n[line](target.md#L12-L20)\n[ext](https://example.com/404)\n"
            "`[code](missing-code.md)`\n<!-- [cmt](missing-cmt.md) -->\n```\n[fence](missing-f.md)\n```\n"
            "[broken-file](missing.md)\n[broken-anchor](target.md#nope)\n[r1]: target.md#good-heading\n",
            encoding="utf-8",
        )
        broken, total, skipped = check_links([root / "index.md"], root)
        if [(b["target"], b["kind"]) for b in broken] != [("missing.md", "file"), ("target.md#nope", "anchor")] or total != 11 or skipped:
            failures.append(f"check_links broken={broken} total={total} skipped={skipped}")
        (root / ".gitmodules").write_text('[submodule "absent"]\n\tpath = refs/absent\n[submodule "present"]\n\tpath = refs/present\n', encoding="utf-8")
        (root / "refs" / "present").mkdir(parents=True)
        (root / "refs" / "present" / ".git").write_text("gitdir: ../../.git/modules/present\n", encoding="utf-8")
        (root / "sub.md").write_text("[s](refs/absent/a.md)\n[f1](refs/present/g.md)\n[f2](refs/other/g.md)\n", encoding="utf-8")
        sb, _, ss = check_links([root / "sub.md"], root)
        if ss != {"refs/absent": 1} or [b["target"] for b in sb] != ["refs/present/g.md", "refs/other/g.md"]:
            failures.append(f"submodules broken={sb} skipped={ss}")
        regressions = [
            ("4space_indented_fence_hides_EOF", "Intro\n\n    ```\n    example\n\n[broken](missing.md)\n", ["missing.md"]),
            ("4space_indented_closing_fence", "```\n    ```\n[inside](ignored.md)\n```\n[broken](missing.md)\n", ["missing.md"]),
            ("space_blank_line_backtick", "odd ` tick\n   \n[broken](missing.md) and `code`\n", ["missing.md"]),
            ("list_item_backtick", "- odd `\n- [broken](missing.md) and `code`\n", ["missing.md"]),
            ("table_cell_backtick", "| col1 | col2 |\n| --- | --- |\n| odd ` | [broken](missing.md) and `code` |\n", ["missing.md"]),
            ("table_escaped_pipe_code", "| `a \\| [ignored](x.md)` | [broken](missing.md) |\n", ["missing.md"]),
            ("midline_unclosed_pre", "literal <pre> then [broken](missing.md)\n", ["missing.md"]),
        ]
        for rname, rtxt, rwant in regressions:
            rp = root / f"reg_{rname}.md"
            rp.write_text(rtxt, encoding="utf-8")
            rb, _, _ = check_links([rp], root)
            if [b["target"] for b in rb] != rwant:
                failures.append(f"regression {rname}: got {[b[target] for b in rb]} want {rwant}")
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
    ap.add_argument("--out-dir", type=_nonempty_str, default=".artifacts/md-link-check")
    ap.add_argument("--date", default=_dt.date.today().isoformat())
    ap.add_argument("--scope", choices=("all", "public-core"), default="all")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--require-submodules", action="store_true")
    args = ap.parse_args()

    md_files = iter_markdown_files(args.scope)
    broken, total_links, skipped = check_links(md_files, REPO_ROOT)
    now = _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload: Dict[str, Any] = {
        "generated_utc": now, "scope": args.scope, "files_scanned": len(md_files),
        "total_local_links_checked": total_links, "broken_links": broken,
        "broken_count": len(broken), "skipped_into_uninitialised_submodules": skipped,
    }
    if not args.check_only:
        out_dir = (REPO_ROOT / args.out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_json, out_md = out_dir / f"md-link-check-{args.date}.json", out_dir / f"md-link-check-{args.date}.md"
        out_json.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        scope_note = "public-core documents only" if args.scope == "public-core" else "git-tracked markdown only (gitignored trees such as `local-lab/` are not scanned)"
        lines = [
            f"# Markdown Link Check ({args.date})", "", f"- Files scanned: `{len(md_files)}`",
            f"- Local links checked: `{total_links}`", f"- Broken links and anchors: `{len(broken)}`",
            f"- Scope: `{args.scope}` — {scope_note}.", "",
        ]
        lines += (["## Broken Links (Top 200)", ""] + [f"- `{b['path']}` -> `{b['target']}` ({b['kind']}; resolved `{b['resolved']}`)" for b in broken[:200]]) if broken else ["No broken local links or anchors detected."]
        out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(out_md.relative_to(REPO_ROOT).as_posix()); print(out_json.relative_to(REPO_ROOT).as_posix())

    print(f"Markdown files scanned: {len(md_files)}\nLocal links checked: {total_links}")
    if skipped:
        print("SKIPPED: links into uninitialised submodule(s): " + ", ".join(f"{k} ({v} links)" for k, v in sorted(skipped.items())))
    if broken:
        for b in broken[:25]:
            print(f"- {b['path']} -> {b['target']}")
        print(f"Markdown link check: FAIL ({len(broken)} broken local links)")
        return 1
    if skipped and args.require_submodules:
        print("Markdown link check: FAIL (--require-submodules and submodules are not initialised)")
        return 1
    print("Markdown link check: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
