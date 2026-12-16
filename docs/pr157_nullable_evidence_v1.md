# PR157 nullable kickoff evidence

## Evidence semantics

A contract-valid game with an unknown kickoff stays visible as `KICKOFF_UNCERTAIN` with typed quarantined football outputs. Publication capture preserves JSON null rather than the string `"None"`. Unknown-time games cannot furnish actionable prospective lanes.

A publication containing any unknown kickoff has `source_week_last_kickoff_at_utc: null`, including mixed slates. Its existing extensible `creation_provenance` object records `kickoff_boundary_status: INCOMPLETE_KICKOFF_UNCERTAIN` and the exact `unknown_kickoff_game_ids`. A maximum over known games alone is not a complete-week boundary. Automatic finalization remains pending if the latest canonical capture has that incomplete marker, even when an older capture has a known boundary. A later complete canonical capture may resolve scheduling incompleteness; it does not retroactively establish pregame observations.

Private native selector evidence retains null kickoff and adds `kickoff_exclusion_reason: KICKOFF_UNCERTAIN` only for the explicitly quarantined game. The reader validates the complete proof before accepting any healthy prefix. Duplicate identities, invalid timestamps, untyped nulls, contradictory exclusions, or rows outside the game identity set invalidate that proof. Typed null games with unsupported/non-predictive rows are skipped only for eligibility, not removed from the settled-game completeness requirement.

`required_game_ids` is unchanged: an unknown-time proof cannot cover that game or manufacture a training observation. An independently captured known-time pregame proof can still supply its coverage; the mixed proof can advance healthy games to their later authentic board. Later post-kickoff recovery does not turn earlier unknown-time evidence into pregame coverage. Existing historical cutoff and audited Week 9/10/12 exceptions retain their authority.

A nonactionable prospective lane may reference an unknown-time game. Schedule compatibility accepts that explicitly diagnosed null without rewriting the immutable record or asserting it was pregame. An undiagnosed null remains invalid.

## Changed source and schema dependencies

- `src/nfl_edge/prospective/capture_v1.py`: nullable capture, incomplete full-week boundary, typed provenance, actionability guard.
- `src/nfl_edge/prospective/runtime_v1.py`: compatibility for explicitly nonactionable null lane history after schedule recovery.
- `src/nfl_edge/prospective/persistence_v1.py`: automatic finalization refuses latest incomplete canonical scheduling.
- `src/nfl_edge/live/product_2026.py`: **private selector-evidence construction only**; nullable time and exact typed exclusion. No producer contract-version edits in this lane.
- `src/nfl_edge/live/product_state_2026.py`: typed per-game exclusion and atomic proof acceptance; no changes to selector/evaluator/staking math or historical week authority.
- Public source validation continues through `contracts/live_product_v1.py` (separate contract-migration lane owns dispatch/version schemas).
- `schemas/NFL_EDGE_PROSPECTIVE_CARD_PUBLICATION_V1.schema.json` already permits null boundary/lane timestamps and extensible `creation_provenance`; unchanged and exercised by the integration regression.
- No prospective schema version bump, schema edits, backend import edits, or common contract edits in this lane.

## Regression evidence

`tests/live/test_nullable_evidence_pr157.py` exercises real native product construction, `ProductStore.publish` and readback, immutable capture/digest/idempotency, native saved SUCCESS proofs, actual selector reader and state advancement, and HTTP evaluator denial of forged caller predictions for moneyline/spread/total. Fixture sportsbook prices are controlled **before normalization**, creating an actual spread Value frontier and one genuine settled spread-family observation without injected evaluator rows. Unknown-first/last, all-null, malformed/duplicate/untyped data, late recovery, nonactionable references, and automatic-freeze incompleteness are covered.

TDD red runs exposed capture parsing `"None"`, healthy-board loss when unknown appeared first, invalid-proof healthy-prefix leakage, automatic finalization using an older known boundary, actionable unknown-time headline capture, and schedule compatibility parsing a prior nonactionable null lane. All have focused regression coverage.
