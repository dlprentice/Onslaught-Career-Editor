# Onslaught Toolkit

Status: active — the project overview
Last updated: 2026-12-07
Summary: what `onslaught-toolkit` holds (JSON Content Catalogue, byte-level Content Inventory, pure-Python format decoders, world/MSL mod staging tools and canonical lore), how to run checks, and where the rest of the Onslaught ecosystem lives.

**Onslaught Toolkit** (`dlprentice/onslaught-toolkit`, formerly `Onslaught-Career-Editor`) is the public modding, content-cataloguing, binary format-inspection and lore repository for *Battle Engine Aquila* (2003, Lost Toys).

> **Migrating from `onslaught-ce v0.1.17.9` quickstart or older toolkit commands:**
> - Target discovery moved into [`tools/content_catalog.py`](tools/content_catalog.py): run `python3 tools/content_catalog.py --catalog local-data/content-catalog --list-targets` (replaces the retired `tools/mod_starter.py --catalog ... --list-targets`).
> - Mod scaffolding, packaging and `bea --check-mods` validation live natively in [Onslaught CE](https://github.com/dlprentice/onslaught-ce) (`port/tools/mods.py` and `docs/mod-author-quickstart.md`).
> - PS2 disc/mesh import and cut Level 888 support live natively in Onslaught CE (`ce_ps2_import.cpp`, `ce_flagship_duel.cpp`).
> - Verification uses stdlib Python (`python3 tools/check.py` or `just check`); Node/`package.json` has been removed.

To contribute to any part of the ecosystem, start with the canonical [Where to contribute](https://github.com/dlprentice/onslaught-ce/blob/main/CONTRIBUTING.md#where-to-contribute) map in `onslaught-ce` (mirrored locally in [`CONTRIBUTING.md`](CONTRIBUTING.md)).

| I want to | Start at |
| --- | --- |
| Play the game (including built-in Career, Backups, Mods & Editor) | [Onslaught CE](https://github.com/dlprentice/onslaught-ce) (you need your own copy of the game) |
| Scaffold and validate an Onslaught CE mod | [Onslaught CE Mod Author Quickstart](https://github.com/dlprentice/onslaught-ce/blob/main/docs/mod-author-quickstart.md) |
| Build the JSON Content Catalogue, discover targets or run Content Inventory | [Tools guide](tools/README.md#content-catalogue) |
| Inspect assets, decode formats or stage a world/MSL mod | [Tools guide](tools/README.md#assets-and-formats) |
| Read the game's lore and development history | [`lore/_index.md`](lore/_index.md) and [`lore-book/BOOK.md`](lore-book/BOOK.md) |
| Read game format specs, saves and mechanics | [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation) |
| Explore the byte-matching decompilation | [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp) |
| Ask a question or share an idea | [Onslaught CE Discussions](https://github.com/dlprentice/onslaught-ce/discussions) |
| Contribute a change | [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) |
| Choose the checks for a change | [`docs/VALIDATION.md`](docs/VALIDATION.md) |
| Find where code and documents live | [`docs/PROJECT-INDEX.md`](docs/PROJECT-INDEX.md) |
| See toolkit scope, queue and capabilities | [`docs/GOAL.md`](docs/GOAL.md), [`docs/PROGRAM.md`](docs/PROGRAM.md) and [`docs/CURRENT_CAPABILITIES.md`](docs/CURRENT_CAPABILITIES.md) |

## What this repository holds

- **JSON Content Catalogue (`tools/content_catalog.py`, `content_catalog.schema.json`, `content_catalog_gate.py`).** Surveys every file of a user-supplied PC installation, builds a verified JSON catalogue with cross-asset loader-rule joins from [onslaught-decomp](https://github.com/dlprentice/onslaught-decomp), and lists replaceable mod targets via `--catalog PATH --list-targets`.
- **Byte-Level Content Inventory (`tools/content_inventory.py`, `content_inventory.schema.json`, `content_inventory_gate.py`).** Accounts for every byte of a selected PC installation (`decoded`, `referenced` or `unknown`) and emits `asset-metadata.jsonl` for offline asset pipelines.
- **Format Decoders & World/MSL Mod Tools (`tools/`).** Pure-Python decoders, round-trip encoders and mod stagers for AYA archives (`aya_inflate.py`, `aya_archive_inventory.py`, `aya_cross_platform_compare.py`, `aya_texture_fidelity_census.py`), CMSH meshes and animations (`cmsh_static_preview.py`, `cmsh_grammar_walk.py`, `cmsh_animation_usage_census.py`, `model_transform_catalog.py`), DDS textures (`dds_census.py`), XAP sample banks (`xap_bank_walk.py`), Goodie archives (`goodie_resource_walk.py`), particle sets (`particle_set_walk.py`), physics scripts (`physics_values_decode.py`), language/options/game tables (`language_dat_decode.py`, `options_entries_decode.py`, `game_tables_decode.py`, `battle_engine_config_decode.py`, `worldheaders_decode.py`), world bodies & CE mod staging (`world_resources_decode.py`, `world_resources_encode.py`, `world_mod_stage.py`, `inline_mesh_walk.py`, `named_things.py`), and the Mission Script Language compiler (`msl_compile.py`, `msl_gate.py`, `mission_script_inspect.py`).
- **Canonical Lore Library (`lore/`, `lore-book/`).** Offline narrative, characters, factions, weapons, worlds and development history of *Battle Engine Aquila*.
- **Repository Safety & Documentation Gates (`tools/`).** Public payload/secret/retail-byte guard (`public_allowlist_safety_check.py`), Markdown link and header checks (`md_link_check.py`, `doc_header_check.py`), descriptor-anchored atomic output writer (`safe_generated_output.py`), registered test runner (`run_tool_tests.py`), and unified verifier (`check.py`).

## Related repositories

| Repository | Role |
| --- | --- |
| [`dlprentice/onslaught-ce`](https://github.com/dlprentice/onslaught-ce) | Native Linux/Windows port (*Onslaught CE*), including built-in Career, Backups, Mods, Editor, PS2 import, and canonical `CONTRIBUTING.md` |
| [`dlprentice/onslaught-decomp`](https://github.com/dlprentice/onslaught-decomp) | Byte-matching PC decompilation of `BEA.exe` |
| [`dlprentice/onslaught-preservation`](https://github.com/dlprentice/onslaught-preservation) | Maintained game documentation (formats, saves, mechanics, engine behaviour, history) |
| [`dlprentice/onslaught-godot`](https://github.com/dlprentice/onslaught-godot) | Godot 4 C# rebuild (**paused / frozen** while Onslaught CE settles) |
| [`stuart73/Onslaught`](https://github.com/stuart73/Onslaught) ([fork `dlprentice/Onslaught`](https://github.com/dlprentice/Onslaught)) | Original engine source release (external reference, not a contribution target) |
| [`stuart73/AYAResourceExtractor`](https://github.com/stuart73/AYAResourceExtractor) ([fork `dlprentice/AYAResourceExtractor`](https://github.com/dlprentice/AYAResourceExtractor)) | Original AYA extractor source (external reference, not a contribution target) |

## Repository layout

| Path | Owns |
| --- | --- |
| [`tools/`](tools/README.md) | Content Catalogue, Content Inventory, format decoders, world/MSL mod tools, format contract tables (`tools/format_contracts/`), safety/doc gates and authored tests |
| [`lore/`](lore/_index.md), [`lore-book/`](lore-book/BOOK.md) | Canonical offline *Battle Engine Aquila* lore library |
| [`docs/`](docs/PROJECT-INDEX.md) | Toolkit scope, capabilities, validation, documentation standard and local lab boundary |
| [`tests_shared/fixtures/`](tests_shared/fixtures/README.md) | One tracked retail save regression baseline (`gold_career_save.bin`, read-only) |
| `local-data/` (ignored) | Local generated catalogues, inventories and format reports (never committed) |

## Setup and checks

Prerequisites:

- Python 3.11+ (all checks and core decoders run on the standard library alone).
- Optional Python packages: `jsonschema` (enables JSON Schema validation assertions in catalogue/inventory tests; install via `pip install -e ".[schema]"`), `numpy` and `Pillow` (for `cmsh_static_preview.py` texture previews).
- Optional: `just` for shortcuts in [`justfile`](justfile), and `reuse` for REUSE 3.3 licence linting.

Run the full verification suite on a clean clone (no retail game files required):

```bash
git clone https://github.com/dlprentice/onslaught-toolkit.git
cd onslaught-toolkit
python3 tools/check.py
```

Individual targets (or via `just <target>`):

```bash
python3 tools/check.py safety     # public payload, secret and retail-text guard
python3 tools/check.py docs       # Markdown link check + doc header check
python3 tools/check.py tools      # all registered authored tool test suites
python3 tools/check.py catalog    # content catalogue tests
python3 tools/check.py inventory  # content inventory tests
```

See [`docs/VALIDATION.md`](docs/VALIDATION.md) for the smallest check matching each change.

## Licensing

Every tracked file is mapped in [`REUSE.toml`](REUSE.toml) and verified against REUSE 3.3 (`reuse lint`):

| Scope | Licence |
| --- | --- |
| Code, schemas and configuration (`tools/`, `pyproject.toml`, `justfile`, `REUSE.toml`) | GPL-3.0-only ([`LICENSE`](LICENSE)) |
| Documentation, format-contract tables and lore (`*.md`, `docs/`, `lore/`, `lore-book/`, `tools/format_contracts/`) | CC BY-SA 4.0 ([`LICENSES/CC-BY-SA-4.0.txt`](LICENSES/CC-BY-SA-4.0.txt)) |
| `tests_shared/fixtures/gold_career_save.bin` | `LicenseRef-Retail-Save-Fixture` ([`LICENSES/LicenseRef-Retail-Save-Fixture.txt`](LICENSES/LicenseRef-Retail-Save-Fixture.txt)) |

This repository contains no retail game binaries, extracted assets or generated retail catalogues. Contributions follow inbound = outbound licensing ([`CONTRIBUTING.md`](CONTRIBUTING.md)).
