# Contributing

Status: active — the contributor entry point for `onslaught-toolkit`
Last updated: 2026-12-07
Summary: where each kind of Onslaught contribution belongs (pointing to `onslaught-ce/CONTRIBUTING.md` as the canonical ecosystem map), what a PR here needs, and what checks to run.

## Where to contribute

The canonical cross-repository contribution map lives in **[Onslaught CE `CONTRIBUTING.md`](https://github.com/dlprentice/onslaught-ce/blob/main/CONTRIBUTING.md#where-to-contribute)** (where [GitHub Discussions](https://github.com/dlprentice/onslaught-ce/discussions) are also hosted).

| Repository | Contribute here for |
| --- | --- |
| [`dlprentice/onslaught-ce`](https://github.com/dlprentice/onslaught-ce) | Native Linux/Windows port, gameplay/render/audio fixes, built-in Career/Backups/Mods/Editor UI, `port/tools/mods.py`, PS2 import, launcher/updater |
| [`dlprentice/onslaught-decomp`](https://github.com/dlprentice/onslaught-decomp) | Byte-matching `BEA.exe` decompilation, function identity and naming |
| [`dlprentice/onslaught-preservation`](https://github.com/dlprentice/onslaught-preservation) | Game format specifications, mechanics, saves, engine behaviour and history |
| **`dlprentice/onslaught-toolkit` (this repo)** | JSON Content Catalogue, byte-level Content Inventory, pure-Python format decoders, world/MSL mod staging tools, format-contract tables and canonical lore |
| [`dlprentice/onslaught-godot`](https://github.com/dlprentice/onslaught-godot) | Godot 4 C# rebuild (**paused / frozen** — not accepting active feature work while Onslaught CE settles) |

## Setup and pull requests

1. Fork `dlprentice/onslaught-toolkit` and clone your fork (no submodules or Node required):
   ```bash
   git clone https://github.com/<your-account>/onslaught-toolkit.git
   cd onslaught-toolkit
   ```
2. Make small, focused commits on a topic branch. Every new `tools/*_tests.py` suite must be registered in `tools/run_tool_tests.py` and use authored synthetic bytes only (zero retail game files).
3. Run the local verification gates before opening a pull request:
   ```bash
   python3 tools/check.py
   ```
   Or target individual checks (`safety`, `docs`, `tools`, `catalog`, `inventory`) per [`docs/VALIDATION.md`](docs/VALIDATION.md). If `reuse` is installed, also run `reuse lint`.

## Safety and licensing rules

- Never add retail game binaries, assets, saves, generated retail catalogues/inventories, debugger dumps, secrets or machine-local paths.
- Every tool must treat game installations as read-only and write generated outputs only to stdout or via `tools/safe_generated_output.py` outside the game tree.
- Contributions are licensed inbound = outbound under [`REUSE.toml`](REUSE.toml): GPL-3.0-only for code, schemas and config; CC BY-SA 4.0 for docs, format-contract tables and lore.
- Security or private-data issues must be reported privately per [`SECURITY.md`](SECURITY.md). Participation follows [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).
