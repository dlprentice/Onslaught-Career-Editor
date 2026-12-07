# Format Contract Tables

Status: active — pinned format layout reference tables read by Toolkit tests
Last updated: 2026-12-07
Summary: machine-readable format layout tables kept locally for Toolkit decoder regression tests; their live documentation home is `onslaught-preservation`.

| File | Live home in `onslaught-preservation` | Consumer |
| --- | --- | --- |
| `battle-engine-config-layout.tsv` | [`formats/battle-engine-config-layout.tsv`](https://github.com/dlprentice/onslaught-preservation/blob/main/formats/battle-engine-config-layout.tsv) | [`tools/battle_engine_config_decode_tests.py`](../battle_engine_config_decode_tests.py) |
| `particle-set-contract.json` | [`formats/tokenarchive-semantics.md`](https://github.com/dlprentice/onslaught-preservation/blob/main/formats/tokenarchive-semantics.md) & [`formats/particle-par.md`](https://github.com/dlprentice/onslaught-preservation/blob/main/formats/particle-par.md) | [`tools/particle_set_walk_tests.py`](../particle_set_walk_tests.py) |
| `physics-value-ids.tsv` | [`formats/physics-round-value-ids.md`](https://github.com/dlprentice/onslaught-preservation/blob/main/formats/physics-round-value-ids.md) | [`tools/physics_values_decode_tests.py`](../physics_values_decode_tests.py) |

These tables contain field offsets, token sets, value signatures and layout metadata derived from [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation)—never retail game payloads.
