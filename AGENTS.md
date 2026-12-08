# Onslaught Toolkit: agent guide

Status: active — the single instruction file for this repository
Last updated: 2026-12-08
Summary: what `onslaught-toolkit` holds, which documents own its state, and the evidence, data, safety and licensing rules that apply here.

## What this is

Read any ancestor `AGENTS.md` files above this Git root first. This repository (`dlprentice/onslaught-toolkit`) is the **Onslaught Toolkit** for *Battle Engine Aquila*: pure-Python JSON Content Catalogue and Content Inventory generators, binary format decoders, world/MSL mod staging tools, pinned format-contract tables, and the canonical offline lore library.

- Native playable port, Career/Backups/Mods/Editor UI, PS2 import and canonical cross-repo contribution map live in [onslaught-ce](https://github.com/dlprentice/onslaught-ce).
- Byte-matching decompilation lives in [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp).
- Maintained game format and mechanics documentation lives in [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation).
- The active Godot 4.8 .NET Forward+ remaster rebuild lives in [onslaught-godot](https://github.com/dlprentice/onslaught-godot).

## Rules

- **No retail payloads or secrets:** Never commit retail game binaries, `.aya`/`.vid`/`.sav` files, extracted assets, generated retail catalogues/inventories, raw captures, secrets or machine-local paths. The one tracked fixture is [`tests_shared/fixtures/gold_career_save.bin`](tests_shared/fixtures/README.md).
- **Read-only on game installs:** Every Toolkit reader, catalogue, inventory and mod-staging tool must treat user game installations as read-only and publish outputs only to stdout or outside the game tree through `tools/safe_generated_output.py`.
- **Keep local outputs ignored:** Retail inputs and generated catalogues/inventories live only under ignored `local-data/` or `local-lab/` ([`docs/LOCAL_LAB_OVERLAY.md`](docs/LOCAL_LAB_OVERLAY.md)).
- **Evidence and tests:** Every format or behaviour claim cites a focused authored test, byte comparison or public `onslaught-decomp` / `onslaught-preservation` reference. Never cite a skipped test as a pass.
- **No hosted CI automation:** Verification is run locally via `python3 tools/check.py` (or `just check`).
- **Licensing:** Every tracked file must stay REUSE 3.3 compliant (`REUSE.toml`, `reuse lint`). Code/schemas are GPL-3.0-only; docs, lore and format-contract tables are CC BY-SA 4.0.

## Key pointers

- Commands and layout: [`README.md`](README.md#setup-and-checks), [`pyproject.toml`](pyproject.toml), [`justfile`](justfile)
- Gate selection: [`docs/VALIDATION.md`](docs/VALIDATION.md)
- Tool reference: [`tools/README.md`](tools/README.md)
- Repository map: [`docs/PROJECT-INDEX.md`](docs/PROJECT-INDEX.md)
- Documentation header standard: [`docs/DOCUMENTATION.md`](docs/DOCUMENTATION.md)
