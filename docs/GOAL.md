# Onslaught Toolkit Goal

Status: active — repository scope and objective for `onslaught-toolkit`
Last updated: 2026-12-07
Summary: what `onslaught-toolkit` owns within the Onslaught preservation ecosystem, and where the rest of the ecosystem is tracked.

## Toolkit objective

`onslaught-toolkit` provides reproducible, standard-library-first Python tooling and offline lore for *Battle Engine Aquila* modders and preservation researchers:

1. **JSON Content Catalogue & Target Discovery** (`tools/content_catalog.py`) — survey a user-supplied PC retail install read-only, resolve loader-rule cross-asset joins, and list valid replaceable `data/...` mod targets (`--catalog PATH --list-targets`).
2. **Byte-Level Content Inventory** (`tools/content_inventory.py`) — account for every byte of a PC install (`decoded`, `referenced`, or `unknown`) and emit `asset-metadata.jsonl` for offline asset pipelines.
3. **Pure-Python Format Decoders & World/MSL Mod Staging** (`tools/`) — bounded, byte-exact decoders/encoders for AYA archives, CMSH meshes/animations, DDS textures, XAP banks, Goodies, particles, physics scripts, game tables, world headers, world bodies (`world_resources_decode.py` / `world_resources_encode.py` / `world_mod_stage.py`) and the Mission Script Language compiler (`msl_compile.py`).
4. **Canonical Lore Library** (`lore/`, `lore-book/`) — offline narrative, faction, unit, weapon, world and development-history reference.

## Ecosystem ownership

Ecosystem-wide roadmap, player-facing features, mod scaffolding (`port/tools/mods.py`), PS2 import, and the canonical cross-repo contribution map live in **[Onslaught CE `CONTRIBUTING.md`](https://github.com/dlprentice/onslaught-ce/blob/main/CONTRIBUTING.md#where-to-contribute)**:

- **Playable port & mod authoring UX:** [onslaught-ce](https://github.com/dlprentice/onslaught-ce)
- **Byte-matching decompilation:** [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp)
- **Format & mechanics specifications:** [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation)
- **Godot C# rebuild:** [onslaught-godot](https://github.com/dlprentice/onslaught-godot) (paused / frozen)

## Standing safety rules

- User game installs are strictly read-only; generated outputs stay outside the game tree via `tools/safe_generated_output.py` and inside ignored `local-data/`.
- Every tracked file passes `python3 tools/check.py` and `reuse lint`.
