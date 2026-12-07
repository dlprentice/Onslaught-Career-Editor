# Local Lab Overlay

Status: active — the ignored-directory boundary
Last updated: 2026-12-07
Summary: which ignored local paths own retail inputs and generated catalogue/inventory outputs, and what may be promoted into tracked source.

## Ignored local directories

Two git-ignored directories keep private retail inputs and generated outputs strictly out of Git:

- `local-data/` — local generated outputs from Toolkit commands (JSON Content Catalogues, byte-level Content Inventories, texture/animation censuses and preview renders). Never committed; guarded by `python3 tools/check.py safety`.
- `local-lab/` — optional maintainer symlink or local copy pointing at private read-only retail specimens and analysis artifacts outside the repository. Never committed and excluded from documentation checks.

## Promotion rule

Only authored Python code, schemas, format-contract metadata tables (field offsets, token/ID tables with zero retail bytes), authored unit tests and documentation may be promoted into tracked source. Verify every change with `python3 tools/check.py`.
