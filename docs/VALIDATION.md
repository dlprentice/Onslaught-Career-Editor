# Validation

Status: active — the gate-selection table
Last updated: 2026-12-07
Summary: choosing the smallest local check that proves the contract you changed. [`tools/check.py`](../tools/check.py) (and [`justfile`](../justfile)) own the standard commands.

| Change area | Required local check |
| --- | --- |
| Any file added, moved or edited | `python3 tools/check.py safety` (`public_allowlist_safety_check.py --self-test` + scan) |
| Markdown docs or links | `python3 tools/check.py docs` (`md_link_check.py` + `doc_header_check.py`) |
| Content Catalogue or schema | `python3 tools/check.py catalog` (plus `tools/content_catalog_gate.py --game /path/to/game` when verifying against a retail install) |
| Content Inventory or schema | `python3 tools/check.py inventory` (plus `tools/content_inventory_gate.py --game /path/to/game` when verifying against a retail install) |
| World codec, mod stager, MSL compiler or format decoders | Affected `python3 -B tools/<name>_tests.py`, plus `python3 tools/check.py tools`. Contract tables in `tools/format_contracts/` are verified automatically by `battle_engine_config_decode_tests.py`, `particle_set_walk_tests.py`, and `physics_values_decode_tests.py`. |
| Licensing or tracked file additions/removals | `reuse lint` (REUSE 3.3, 0 errors) |
| Full pre-PR verification | `python3 tools/check.py` and `reuse lint` |

## Rules

- `tools/run_tool_tests.py` fails closed if any `tools/*_tests.py` file is unregistered or missing.
- Never cite a skipped test case as a pass; `run_tool_tests.py` reports exact `cases` and `skipped` counts per suite.
- `tools/worldheaders_decode.py --self-test` requires an explicit path or `BEA_GAME` and never implicitly reads Steam.
