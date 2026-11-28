# Binary surface authority and Ridge Totals successor

## Decision and scope

This extends [draft PR #154](https://github.com/Tkcool28/nfl-edge/pull/154) from its verified head `44144d57905fe0388e8f7f0ab1714ae2e425cc05`, on main `2afd81e6ddb7d36df2e9b9413aaa7780f367b770`. [Draft PR #155](https://github.com/Tkcool28/nfl-edge/pull/155) remains the source of the preregistered comparison and its **INCONCLUSIVE** finding. Arm B achieved aggregate equivalence and missed its half-point game-level guard. This implementation follows the subsequent authorized operational choice.

The existing weekly inputs command selects the new path with `--binary-surface-authority`. This explicit activation choice allows Gate B to replay the same inputs in separate legacy and prospective roots and gives Gate C a single activation point. The resulting schedule tells the scorer which model to use. Existing schedules use the original R4 path, and saved products continue to use the same API keys. No production activation is part of this PR.

## Registry and resolution

The repository registry is a compact projection of Hermes' `surface-registry-20261126T165321Z` original artifacts. Each imported original was read in bounded chunks and matched its VPS SHA-256. The registry embeds those source checksums and the selected evidence receipts, literal surface descriptions, exact proof links, physical venues, source aliases and event bindings. The compact package existed but its one-line JSON exceeded the read interface's per-line cap. The gateway request for a scratch-only reformatted copy was approval-gated, so the integration used the independently hash-verified original research. No original research or runtime bytes were changed.

Coverage is 30 domestic venues across all 32 teams (16 grass, 14 artificial), eight international venues, nine international games, 50 exact official gamebook proofs, and all 272 regular-season identities. The registry and discrepancy artifacts preserve the original raw labels and wording. Verified reinforced natural fields appear under grass. Synthetic fields appear under artificial without assigning a product subtype. The inactive Buffalo stadium and the active 2026 physical stadium have separate identities. Tottenham is configuration-specific and uses its official NFL gamebook, even though generic ESPN metadata has reported grass.

Resolution checks canonical matchup, season, game date, venue ID and name, neutral status and applicable playing configuration. It prefers time-eligible exact-game proof, then a date-valid domestic NFL venue default, then a validated exact-game source checkpoint, then a recognized upstream token at a matched venue. New neutral or international configurations require exact proof. Dynamic ESPN corroboration is available only as a conditional preflight check on unresolved/revalidation cases, using the same bounded weekly scoreboard acquisition as kickoff verification. It cannot override an NFL-specific decision or supply proof on its own. An ESPN failure leaves local decisions intact.

A new authority decision records the original label, original class when recognized, resolution basis, registry hash, evidence IDs, configuration identity, disagreements and event-time revalidation. Future projections remain season defaults and retain revalidation flags. A pregame schedule carrying a binary decision cannot be scored with a prediction cutoff before its observation time.

## Model and selector isolation

`ridge-totals-r4-binary-surface-v1-alpha100` uses the frozen R4 estimator, non-surface feature columns, preprocessing, equal row weights and chronological fitting policy. The adapter collapses established tokens and preserves the original `surface_missing` indicator. An explicit `unknown` encoder category carries the unclassified rows and is distinct from both model surface classes. Normalization operates on fit/predict copies. The R4 builder, original feature definitions, holdout adapter, Task05D artifacts and inputs are unchanged.

The [model manifest](model_manifest.json) records the encoder categories, training input SHA-256s and full-development reference fit SHA-256 `6a7ae141a594654ada3c6d2f95f730d9c997c2c56fc55260e81fc35452320ac5`. The reference fit is a portable audit artifact. Production scoring constructs a separate strictly prior fit for each block. The migration reproduces 1,864 Arm B predictions over 146 blocks (MAE 10.690109, RMSE 13.548577, P95 prediction shift 1.028485 vs. subtype R4). This comparison supplies no totals profitability claim. The totals board can reflect the new predictions, using the existing evaluator and API contract.

QB-Elo, XGBoost V2 and Expected Margin have no direct playing-surface predictor. The live scoring regression compares their model outputs with the migration active. The headline candidate registry admits moneyline and spread regions only. The three lane selectors and Value's carried-forward state use only those families. The product regression changes Ridge totals forecasts by 12 points in both directions, checks equality of the complete Hit Rate, Balanced and Value cards and the moneyline/spread evaluator rows, and verifies that the totals rows change while staying ineligible. Selector, evaluator, ranking and staking code and configuration were preserved.

## Historical records and preflight

The legacy and successor schedule paths preserve immutable native checkpoint files. A confirmed later upstream correction can be recorded beside a legacy checkpoint without replacing its inputs, issued forecast or selector evidence. Historical replay remains based on the pinned original schedule. The [discrepancy ledger](discrepancy_ledger.json) retains the 25 affected identities, the 15 exact completed-game proofs, the 10 future cases requiring revalidation and the original observations. The original research snapshot contained 99 missing nflverse fields and 15 nonblank conflicts across 272 games. The ledger does not assign original model versions without native prediction evidence.

The [Week 13 preflight](week13_preflight.json) joins the 14 retained nflverse observations from the November 26 research capture to the independently verified game-identity crosswalk. All 14 match the registry, with zero blanks and zero unresolved venues. Washington at Tennessee is a grass-versus-artificial source disagreement. The output is `READY_WITH_EVENT_REVALIDATION` on that retained capture. The result covers surface inputs only and is not an authentic live rollover or a complete football evidence check.

```sh
PYTHONPATH=src python scripts/preflight_upcoming_surface_2026.py \
  --week 13 --schedule-csv reports/binary_surface_v1/week13_research_input.csv \
  --as-of-utc 2026-11-26T18:07:45Z
PYTHONPATH=src python scripts/verify_binary_totals_v1.py --output /tmp/binary-totals-reference
```

## Hermes Gate B

1. Check out the reviewed PR #154 revision in isolation. Verify the registry and reference fit hashes and replay the upcoming-week surface preflight against the latest retained nflverse capture. Check event-time renewals against configuration-specific authority, with special attention to Tennessee and any moved or nonstandard games.
2. Seed two isolated weekly input and product roots with the same immutable native evidence. Materialize one through the legacy command and one with `--binary-surface-authority --stored-kickoff-evidence-only`. Save the original checkpoints and record their hashes before and after. Preserve issued historical products, prior predictions and native selector evidence. Repeat the Week 12-to-13 transition with authentic availability.
3. Run the ordinary pre-provider football scorer on each schedule using the same settled/availability/Sleeper evidence. Compare QB-Elo, Expected Margin and XGBoost predictions, roof scenarios, support and coverage. Confirm the Ridge output's binary model version and keep the changed totals diagnostics separate from headline comparisons.
4. Replay the same saved sportsbook responses and compare all three complete cards, moneyline/spread candidate rows and the resulting Value selector state, including the started-game cutoff path. Report game/offer identity, lane decisions, recommended units and pre/post evidence hashes. Use only retained provider input, an isolated output directory and zero paid calls. Report the authentic rollover separately. Gate C activation still requires separate authorization.
