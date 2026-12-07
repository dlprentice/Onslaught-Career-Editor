# Repository and Toolkit Map

Status: active source-routing index
Last updated: 2026-12-07
Summary: stable ownership, dependency direction, and entry-point routing for `onslaught-toolkit`, with links to the companion repositories in the ecosystem.

## Repository roots

| Path | Owns |
| --- | --- |
| [`README.md`](../README.md) | Overview, quick migration map, setup and checks |
| [`pyproject.toml`](../pyproject.toml), [`justfile`](../justfile) | Python package metadata and thin task shortcuts |
| [`tools/check.py`](../tools/check.py) | Unified stdlib verification entrypoint (`all`, `docs`, `safety`, `tools`, `catalog`, `inventory`) |
| [`tools/`](../tools/README.md) | Content Catalogue, Content Inventory, format decoders, world/MSL mod tools, safety/doc gates and authored tests |
| [`tools/format_contracts/`](../tools/format_contracts/README.md) | Machine-readable format contract tables (`battle-engine-config-layout.tsv`, `particle-set-contract.json`, `physics-value-ids.tsv`) pinned from `onslaught-preservation` |
| [`lore/`](../lore/_index.md), [`lore-book/BOOK.md`](../lore-book/BOOK.md) | Canonical offline *Battle Engine Aquila* lore library |
| [`tests_shared/fixtures/`](../tests_shared/fixtures/README.md) | One tracked retail save regression baseline (`gold_career_save.bin`, read-only) |
| [`REUSE.toml`](../REUSE.toml), [`LICENSES/`](../LICENSES/) | REUSE 3.3 licence mapping |
| `local-data/`, `local-lab/` (ignored) | Private retail inputs and local generated outputs ([`LOCAL_LAB_OVERLAY.md`](LOCAL_LAB_OVERLAY.md)) |

## Key tool families

| Family | Modules |
| --- | --- |
| Content Catalogue & target discovery | [`tools/content_catalog.py`](../tools/content_catalog.py), [`tools/content_catalog.schema.json`](../tools/content_catalog.schema.json), [`tools/content_catalog_gate.py`](../tools/content_catalog_gate.py), [`tools/imposter_records.py`](../tools/imposter_records.py) |
| Byte-Level Content Inventory | [`tools/content_inventory.py`](../tools/content_inventory.py), [`tools/content_inventory.schema.json`](../tools/content_inventory.schema.json), [`tools/content_inventory_gate.py`](../tools/content_inventory_gate.py) |
| World & MSL Mod Pipeline | [`tools/world_resources_decode.py`](../tools/world_resources_decode.py), [`tools/world_resources_encode.py`](../tools/world_resources_encode.py), [`tools/world_mod_stage.py`](../tools/world_mod_stage.py), [`tools/inline_mesh_walk.py`](../tools/inline_mesh_walk.py), [`tools/named_things.py`](../tools/named_things.py), [`tools/msl_compile.py`](../tools/msl_compile.py), [`tools/msl_gate.py`](../tools/msl_gate.py), [`tools/mission_script_inspect.py`](../tools/mission_script_inspect.py) |
| AYA, CMSH & Texture Decoders | [`tools/aya_inflate.py`](../tools/aya_inflate.py), [`tools/aya_archive_inventory.py`](../tools/aya_archive_inventory.py), [`tools/aya_cross_platform_compare.py`](../tools/aya_cross_platform_compare.py), [`tools/aya_texture_fidelity_census.py`](../tools/aya_texture_fidelity_census.py), [`tools/cmsh_static_preview.py`](../tools/cmsh_static_preview.py), [`tools/cmsh_grammar_walk.py`](../tools/cmsh_grammar_walk.py), [`tools/cmsh_animation_usage_census.py`](../tools/cmsh_animation_usage_census.py), [`tools/model_transform_catalog.py`](../tools/model_transform_catalog.py), [`tools/dds_census.py`](../tools/dds_census.py) |
| Tables, Media & Audio | [`tools/battle_engine_config_decode.py`](../tools/battle_engine_config_decode.py), [`tools/game_tables_decode.py`](../tools/game_tables_decode.py), [`tools/worldheaders_decode.py`](../tools/worldheaders_decode.py), [`tools/particle_set_walk.py`](../tools/particle_set_walk.py), [`tools/physics_values_decode.py`](../tools/physics_values_decode.py), [`tools/goodie_resource_walk.py`](../tools/goodie_resource_walk.py), [`tools/xap_bank_walk.py`](../tools/xap_bank_walk.py), [`tools/media_readers.py`](../tools/media_readers.py), [`tools/language_dat_decode.py`](../tools/language_dat_decode.py), [`tools/options_entries_decode.py`](../tools/options_entries_decode.py) |
| Shared Infrastructure & Gates | [`tools/install_discovery.py`](../tools/install_discovery.py), [`tools/safe_generated_output.py`](../tools/safe_generated_output.py), [`tools/catalog_test_fixtures.py`](../tools/catalog_test_fixtures.py), [`tools/public_allowlist_safety_check.py`](../tools/public_allowlist_safety_check.py), [`tools/md_link_check.py`](../tools/md_link_check.py), [`tools/doc_header_check.py`](../tools/doc_header_check.py), [`tools/run_tool_tests.py`](../tools/run_tool_tests.py), [`tools/check.py`](../tools/check.py) |

## Companion repositories

- [onslaught-ce](https://github.com/dlprentice/onslaught-ce) — native port, Career/Backups/Mods/Editor UI, `port/tools/mods.py`, canonical `CONTRIBUTING.md`
- [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp) — byte-matching `BEA.exe` decompilation
- [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation) — format, save and mechanics documentation
- [onslaught-godot](https://github.com/dlprentice/onslaught-godot) — Godot 4 C# rebuild (paused / frozen)
