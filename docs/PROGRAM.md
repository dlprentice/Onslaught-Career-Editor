# Onslaught Toolkit Program

Status: active — toolkit-scoped maintenance queue for `onslaught-toolkit`
Last updated: 2026-12-07
Summary: current maintenance focus and backlog strictly within `onslaught-toolkit`; ecosystem-wide work lives in `onslaught-ce`, `onslaught-decomp`, and `onslaught-preservation`.

## Current focus

1. **Catalogue & Inventory fidelity** — keep `tools/content_catalog.py`, `tools/content_inventory.py`, their JSON schemas (`content_catalog.schema.json`, `content_inventory.schema.json`), and their retail gates (`content_catalog_gate.py`, `content_inventory_gate.py`) aligned with verified loader rules from [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp) and format specs in [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation).
2. **World & MSL authoring codec** — maintain byte-exact round-trip fidelity in `world_resources_decode.py`, `world_resources_encode.py`, `world_mod_stage.py`, `inline_mesh_walk.py`, and `msl_compile.py` against Onslaught CE's schema-1 mod loader.
3. **Clean stdlib Python packaging & fast verification** — keep `python3 tools/check.py` zero-dependency, fast, free of silent skips, and 100% REUSE 3.3 compliant.
4. **Canonical lore preservation** — maintain [`lore/`](../lore/_index.md) and [`lore-book/BOOK.md`](../lore-book/BOOK.md) as the shared offline lore source consumed by Onslaught CE.

## Out of scope here

Player-facing gameplay/UI, mod scaffolding (`port/tools/mods.py`), PS2 import, decompilation matching, and format specification prose belong in their owning repositories listed in **[Onslaught CE `CONTRIBUTING.md`](https://github.com/dlprentice/onslaught-ce/blob/main/CONTRIBUTING.md#where-to-contribute)**.
