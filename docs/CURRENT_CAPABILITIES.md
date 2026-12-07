# Current Capabilities

Status: active — what `onslaught-toolkit` demonstrates today, and what it does not
Last updated: 2026-12-07
Summary: the demonstrated capabilities and measured boundaries of `onslaught-toolkit`'s JSON Content Catalogue, Content Inventory, format/modding tools and lore library.

This repository (`dlprentice/onslaught-toolkit`) is the **Onslaught Toolkit**. Player-facing gameplay, Career/Backups/Mods/Editor UI, `port/tools/mods.py` scaffolding and PS2 import live in [Onslaught CE](https://github.com/dlprentice/onslaught-ce); byte-matching decompilation lives in [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp); format specifications live in [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation); and [onslaught-godot](https://github.com/dlprentice/onslaught-godot) is paused/frozen.

## JSON Content Catalogue & Target Discovery

[`tools/content_catalog.py`](../tools/README.md#content-catalogue) surveys every file of a selected PC retail installation and emits a structured JSON catalogue (`manifest.json`, `survey.json`, `coverage.json`, `assets.jsonl`) validated against [`tools/content_catalog.schema.json`](../tools/content_catalog.schema.json).

- **Covered asset families:** loose DDS textures (including per-mip encoded-byte SHA-256 and raw header fields), packed archive `TEXT` / imposter / font / goodie texture records, loose and embedded CMSH meshes (part hierarchies, `CMSP`/`MESP` hashes, bounding boxes, animation modes), framed `IMPT` imposter records (`tools/imposter_records.py`), levels and world bodies (`WRES`, `ERES`, `SURF`, `SSHD`, `VSDS`, `PMIB`, `DMKR`), placed things, waypoint paths, compiled mission scripts, physics definitions, battle engine configurations, sound effects, XAP sample banks, Ogg streams, Bink films, Goodie archives, particle sets and language tables.
- **Mod target discovery:** `python3 tools/content_catalog.py --catalog PATH --list-targets [--type ...] [--filter ...] [--limit N] [--json]` lists valid replaceable `data/...` paths and level IDs for Onslaught CE mods.
- **Gates:** [`tools/content_catalog_tests.py`](../tools/content_catalog_tests.py) and [`tools/imposter_records_tests.py`](../tools/imposter_records_tests.py) verify authored installs without retail bytes; [`tools/content_catalog_gate.py`](../tools/content_catalog_gate.py) validates against a selected retail install read-only.
- **Limits:** generated outputs are retail-derived, stay in ignored `local-data/`, and are refused from Git by `python3 tools/check.py safety`.

## Byte-Level Content Inventory

[`tools/content_inventory.py`](../tools/README.md#content-inventory) builds a complete byte-level accounting of a selected PC installation (`manifest.json`, `coverage.json`, `files.jsonl`, `items.jsonl`, `asset-metadata.jsonl`, `records.jsonl`) conforming to [`tools/content_inventory.schema.json`](../tools/content_inventory.schema.json).

- Every byte of every file is classified as **decoded**, **referenced**, or **unknown**.
- Uses pure-Python walkers (`media_readers.py`, `particle_set_walk.py`, `physics_values_decode.py`, `cmsh_grammar_walk.py`, `goodie_resource_walk.py`, `xap_bank_walk.py`, `msl_compile.py`, `msl_gate.py`) and independent verification in [`tools/content_inventory_gate.py`](../tools/content_inventory_gate.py).

## Format Decoders, World Codec & MSL Compiler

All tools under [`tools/`](../tools/README.md) treat retail installations as read-only and write outputs only to stdout or via [`tools/safe_generated_output.py`](../tools/safe_generated_output.py):

- **AYA & CMSH inspection:** `aya_inflate.py` (shared bounded inflater), `aya_archive_inventory.py`, `aya_cross_platform_compare.py`, `aya_texture_fidelity_census.py`, `cmsh_static_preview.py`, `cmsh_grammar_walk.py`, `cmsh_animation_usage_census.py`, `model_transform_catalog.py`, `dds_census.py`.
- **World & CE mod staging:** `world_resources_decode.py`, `world_resources_encode.py` (byte-exact world body round-trip and WDAT shadow archives), `world_mod_stage.py`, `inline_mesh_walk.py`, `named_things.py`.
- **Mission Script Language (MSL):** `msl_compile.py`, `msl_gate.py`, `mission_script_inspect.py`.
- **Game tables, media & localization:** `battle_engine_config_decode.py`, `game_tables_decode.py`, `goodie_resource_walk.py`, `language_dat_decode.py`, `media_readers.py`, `options_entries_decode.py`, `particle_set_walk.py`, `physics_values_decode.py`, `worldheaders_decode.py`, `xap_bank_walk.py`.

## Canonical Lore Library

[`lore/`](../lore/_index.md) and [`lore-book/BOOK.md`](../lore-book/BOOK.md) provide the offline *Battle Engine Aquila* lore library consumed by Onslaught CE's built-in Lore reader.
