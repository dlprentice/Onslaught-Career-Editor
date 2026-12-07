# Documentation Standard

Status: active — the header and link contract for tracked Markdown documentation
Last updated: 2026-12-07
Summary: every tracked documentation file carries three header fields (`Status`, bare `Last updated`, `Summary`) and zero broken local links, enforced by `python3 tools/check.py docs`.

## Scope

Every tracked `.md` file in the repository is checked by `tools/md_link_check.py` (local links) and `tools/doc_header_check.py` (headers), **except** header checks exclude:

- `lore/` and `lore-book/` (narrative prose consumed by Onslaught CE),
- `.github/` (GitHub issue and PR templates),
- ignored local directories (`local-data/` and `local-lab/`).

## Required header fields

Immediately after the H1 title (`# Title`), every in-scope Markdown file declares three fields:

```markdown
# Document Title

Status: active — brief role description
Last updated: YYYY-MM-DD
Summary: one- or two-sentence statement of what this document owns.
```

Rules:

- **`Status:`** must be non-empty and not a placeholder (`TBD`, `TODO`, `WIP`, `placeholder`, `none`, `N/A`, `unknown`).
- **`Last updated:`** must be a **bare** valid ISO-8601 calendar date (`YYYY-MM-DD`) with no trailing parenthetical changelog. Git history records edits.
- **`Summary:`** must be non-empty (continuation lines immediately following `Summary:` are allowed).

## Enforcement

Run both documentation checks together:

```bash
python3 tools/check.py docs
```

This runs `tools/md_link_check.py --self-test`, `tools/md_link_check.py --check-only`, `tools/doc_header_check.py --self-test`, and `tools/doc_header_check.py`.
