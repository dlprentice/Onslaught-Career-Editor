# Tools

Status: active — the Onslaught Toolkit command surface
Last updated: 2026-12-07
Summary: what each tool in `tools/` does, Python prerequisites, how to run the JSON Content Catalogue, target discovery, Content Inventory, format decoders, and verification gates.

All tools run on Python 3.11+ using the standard library unless noted below, treat retail game installations as strictly read-only, and publish outputs only to stdout or through [`safe_generated_output.py`](safe_generated_output.py) outside the game tree.

## Verification gates

Run everything with [`check.py`](check.py) (or `just check` via [`../justfile`](../justfile)):

```bash
python3 tools/check.py           # safety + docs + all registered tool tests
python3 tools/check.py safety    # public_allowlist_safety_check.py (--self-test + scan)
python3 tools/check.py docs      # md_link_check.py + doc_header_check.py
python3 tools/check.py tools     # run_tool_tests.py (--self-test + all suites)
python3 tools/check.py catalog   # content_catalog_tests.py
python3 tools/check.py inventory # content_inventory_tests.py
```

| Gate | Purpose |
| --- | --- |
| [`public_allowlist_safety_check.py`](public_allowlist_safety_check.py) | Refuses retail payloads, secrets, debugger dumps, retail-derived markers, hex dumps, private paths and stale allowlist entries |
| [`md_link_check.py`](md_link_check.py) | Checks every local Markdown link and anchor |
| [`doc_header_check.py`](doc_header_check.py) | Enforces `Status`, bare `Last updated: YYYY-MM-DD`, and `Summary` headers |
| [`run_tool_tests.py`](run_tool_tests.py) | Runs every registered `tools/*_tests.py` suite, fails closed on stray test files, and prints exact pass/skip counts |

## Content Catalogue

[`content_catalog.py`](content_catalog.py) ([schema](content_catalog.schema.json), [tests](content_catalog_tests.py), [retail gate](content_catalog_gate.py), [`imposter_records.py`](imposter_records.py)) surveys a selected PC retail installation into ignored `local-data/content-catalog/`:

```bash
python3 tools/content_catalog.py --game /path/to/game --out local-data/content-catalog
python3 tools/content_catalog.py --catalog local-data/content-catalog --list-targets
python3 tools/content_catalog.py --catalog local-data/content-catalog --list-targets --type texture --filter sky --json
```

For scaffolding and validating Onslaught CE mods from those targets, use Onslaught CE's `port/tools/mods.py` and [Mod Author Quickstart](https://github.com/dlprentice/onslaught-ce/blob/main/docs/mod-author-quickstart.md).

## Content Inventory

[`content_inventory.py`](content_inventory.py) ([schema](content_inventory.schema.json), [tests](content_inventory_tests.py), [independent gate](content_inventory_gate.py)) accounts for every byte of a selected PC installation (`decoded`, `referenced`, or `unknown`) and emits `asset-metadata.jsonl` into ignored `local-data/content-inventory/`:

```bash
python3 tools/content_inventory.py --game /path/to/game --out local-data/content-inventory
```

Optional: install `jsonschema` (`pip install -e ".[schema]"`) to run JSON Schema assertions in `content_catalog_tests.py` and `content_inventory_tests.py`.

## Assets and formats

Format specifications live in [onslaught-preservation/formats](https://github.com/dlprentice/onslaught-preservation/blob/main/formats/README.md).

- **Shared helpers:** [`aya_inflate.py`](aya_inflate.py) ([tests](aya_inflate_tests.py)) (bounded AYA zlib-member inflater), [`install_discovery.py`](install_discovery.py) ([tests](install_discovery_tests.py)) (fail-closed case-insensitive install file lookup), [`safe_generated_output.py`](safe_generated_output.py) ([tests](safe_generated_output_tests.py)) (descriptor-anchored atomic output writer), [`catalog_test_fixtures.py`](catalog_test_fixtures.py) (shared authored-byte test fixtures).
- **AYA archives:** [`aya_archive_inventory.py`](aya_archive_inventory.py) ([tests](aya_archive_inventory_tests.py)), [`aya_cross_platform_compare.py`](aya_cross_platform_compare.py) ([tests](aya_cross_platform_compare_tests.py)), [`aya_texture_fidelity_census.py`](aya_texture_fidelity_census.py) ([tests](aya_texture_fidelity_census_tests.py)).
- **CMSH meshes & animations:** [`cmsh_static_preview.py`](cmsh_static_preview.py) ([tests](cmsh_static_preview_tests.py)) (bounded CMSH parser & OBJ preview; optional `numpy`/`Pillow` for texture output), [`cmsh_grammar_walk.py`](cmsh_grammar_walk.py) ([tests](cmsh_grammar_walk_tests.py)), [`cmsh_animation_usage_census.py`](cmsh_animation_usage_census.py) ([tests](cmsh_animation_usage_census_tests.py)), [`model_transform_catalog.py`](model_transform_catalog.py) ([schemas](model_transform_catalog.schema.json), [v2](model_transform_catalog.v2.schema.json), [tests](model_transform_catalog_tests.py)).
- **World codec, mod staging & MSL:** [`world_resources_decode.py`](world_resources_decode.py), [`world_resources_encode.py`](world_resources_encode.py) ([tests](world_resources_encode_tests.py)), [`world_mod_stage.py`](world_mod_stage.py) ([tests](world_mod_stage_tests.py)), [`inline_mesh_walk.py`](inline_mesh_walk.py) ([tests](inline_mesh_walk_tests.py)), [`named_things.py`](named_things.py) ([tests](named_things_tests.py)), [`msl_compile.py`](msl_compile.py) ([tests](msl_compile_tests.py)), [`msl_gate.py`](msl_gate.py), [`mission_script_inspect.py`](mission_script_inspect.py) ([tests](mission_script_inspect_tests.py)).
- **Textures, goodies & sound banks:** [`dds_census.py`](dds_census.py) ([tests](dds_census_tests.py), [metadata tests](dds_metadata_tests.py)), [`goodie_resource_walk.py`](goodie_resource_walk.py) ([tests](goodie_resource_walk_tests.py)), [`xap_bank_walk.py`](xap_bank_walk.py) ([tests](xap_bank_walk_tests.py)).
- **Game tables, physics, particles, media & localization:** [`battle_engine_config_decode.py`](battle_engine_config_decode.py) ([tests](battle_engine_config_decode_tests.py)), [`game_tables_decode.py`](game_tables_decode.py) ([tests](game_tables_decode_tests.py)), [`worldheaders_decode.py`](worldheaders_decode.py) ([tests](worldheaders_decode_tests.py)), [`particle_set_walk.py`](particle_set_walk.py) ([tests](particle_set_walk_tests.py)), [`physics_values_decode.py`](physics_values_decode.py) ([tests](physics_values_decode_tests.py)), [`media_readers.py`](media_readers.py) ([tests](media_readers_tests.py)), [`language_dat_decode.py`](language_dat_decode.py) ([tests](language_dat_decode_tests.py)), [`options_entries_decode.py`](options_entries_decode.py) ([tests](options_entries_decode_tests.py)).
- **Format contract tables:** [`format_contracts/`](format_contracts/README.md) holds pinned machine-readable tables (`battle-engine-config-layout.tsv`, `particle-set-contract.json`, `physics-value-ids.tsv`) verified by decoder tests.
