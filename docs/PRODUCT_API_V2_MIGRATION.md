# Product API V2: explicit game-local quarantine migration

The versioning rule in `LIVE_PRODUCT_BACKEND_CONTRACT_V1.md` requires a new
schema identity for semantic reinterpretation. Nullable kickoff and typed
`QUARANTINED` model outputs are **not V1**. The active 2026 product producer now
explicitly emits `schema_version = NFL_EDGE_PRODUCT_API_V2`, including healthy
slates. Its producer identity is `live-{season}-week{week}-product-v2`; its
candidate filename is `NFL_EDGE_PRODUCT_API_V2.json`.

## Frozen V1 and dual readers

`contracts/product_api_v1.py`, `contracts/common_v1.py` and
`schemas/NFL_EDGE_PRODUCT_API_V1.schema.json` retain byte-identical contents from
the pre-migration base `3bbdbe9a94d258b47e085b1ffc20ca4e9bb18515`.
The common V1 enum sets remain frozen too: importing them cannot silently make
V1 accept quarantine or uncertain kickoff. Existing V1 fixtures and archived
non-degraded artifacts remain valid V1; they are not relabeled or rewritten.

`contracts/product_api.py:validate_product_snapshot` dispatches strictly on the
artifact's explicit schema identity to the V1 or V2 validator. Unknown, missing,
or non-string versions fail closed. No fallback, coercion, or synthetic V1
validation envelope is used. `product_schema_filename(schema_version)` selects
the matching checked-in JSON Schema for supported identities only.

The established `contracts.live_product_v1` public import surface re-exports
this dispatcher, preserving caller imports for backend ProductStore,
publication, operations and prospective capture. Other V1 contracts and the
V1 `PRODUCT_SCHEMA_VERSION` constant retain their old meaning. Direct imports
from `product_api_v1` remain strictly V1. Version-aware consumers must use the
dispatcher; producers must explicitly select V2, not infer it from payload data.

ProductStore's atomic/immutable/last-good publication mechanism and API routes
remain unchanged. It can publish and reload either schema, including transitions
from V1 to V2; malformed V2 and mislabeled degraded V1 cannot replace last-good
content. Backend evaluators consume the validated snapshot's existing output
slots: healthy V1/V2 outputs take the same frozen evaluator path and quarantined
outputs never supply predictions. No model/evaluator/selector/staking formulas
or decision thresholds are changed by this migration.

## V2 degradation rules

V2 keeps the V1 envelope and unchanged non-degraded model/roof rules, and adds:

- `kickoff_at_utc: null` only with `game_status: KICKOFF_UNCERTAIN` and **all four**
  dependent model slots present and quarantined for `KICKOFF_UNCERTAIN`.
- `KICKOFF_UNCERTAIN` game status only with null kickoff. Strings such as
  `Unknown`, missing models, and partially quarantined null-kickoff games fail.
- Quarantined outputs require null prediction, `UNSUPPORTED` support, identity,
  artifact version, warnings, sorted unique typed `reason_codes` and exactly
  matching sorted `input_dependencies`. Roof/scenario prediction fields cannot
  survive quarantine.
- The closed taxonomy is surface→totals; roof/rest→XGBoost and totals;
  kickoff→all four models. Codes cannot quarantine unrelated model slots.

`product_api_v2.py` and `NFL_EDGE_PRODUCT_API_V2.schema.json` own the new rules.
The V2 validator reuses frozen V1 primitive and ordinary-model validation, never
mutates V1 globals, and validates the original V2 payload without substitutions.

## Gates and regression evidence

`tests/contracts/test_product_api_version_migration.py` protects frozen bytes,
V1 rejection semantics, dual-schema publication/reload, invalid typed quarantine,
unknown-version rejection, healthy evaluator parity and last-good retention.
Both existing backend/frontend acceptance steps run it. Their frozen methodology
and V1 path-diff guards remain intact; there is no exemption or broadened regex.
Live producer tests now validate producer output against V2, while archived V1
contract/fixture tests continue to validate against V1.

The CLI names and `/api/v1/` route namespace are transport compatibility names,
not a claim that all returned product envelopes have V1 schema identity. Clients
must read `schema_version`; rollout of the updated nullable/degraded renderer
and its service-worker revision precedes publication of V2 degraded products.
This source migration does not deploy, publish production artifacts, refresh
providers, change services/timers, or migrate a production database.
