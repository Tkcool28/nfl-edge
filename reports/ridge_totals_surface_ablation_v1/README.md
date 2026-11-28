# Ridge Totals R4 playing-surface ablation

## Baseline and scope

The study starts from GitHub main `2afd81e6ddb7d36df2e9b9413aaa7780f367b770`. The research branch is `research/ridge-totals-surface-ablation-v1` and the review is [draft PR #155](https://github.com/Tkcool28/nfl-edge/pull/155). The [evaluation contract](contract.md) was committed at `3f6b7f784cb155d984456c55b9f3e8a392023a50` before challenger fits. The runner was verified against branch head `dcd0ac5855e5d5719502c8eb1d60892a5184f45d` before execution.

The accepted baseline is the Task05D R4 configuration, its frozen prediction ledger and its reference metrics. The scoring code constructs and fits a fresh R4 pipeline for each weekly block, including in the live adapter. Alpha is 100. Numeric columns use median imputation and standardization. Roof and surface use most-frequent imputation and full one-hot encoding with unknown categories ignored. Ridge uses an intercept and uniform observation weights. The 90 features are defined in `EXACT_90_COLUMNS` and recorded in the Task05C manifest and Task05D run manifest.

The original Task05D runner reproduced the R4 selection and its MAE 10.6872605964, RMSE 13.5453379336, Pearson 0.232815, Spearman 0.224261 and weekly RMSE standard deviation 3.876339. All 7,456 original candidate/game identities and observed targets matched. The largest R4 prediction difference was 2.49 × 10⁻¹³ points, inside the frozen 10⁻⁷ tolerance. The replay was numerically equivalent at that tolerance and produced a different logical prediction hash at full floating-point precision. Arm A is a fresh subtype refit checked against that frozen ledger.

The modeling table contains 1,942 games and 100 columns, including identity and targets. The availability input contains 151 blocks. The common 64-eligible-prior-game rule leaves 78 warmup games and 1,864 scored games across 146 chronological blocks, from 2018 REG W06 through 2024 SB W22. Every refit uses only blocks eligible before the corresponding prediction timestamp. Each arm uses the same history, outcomes and evaluation rows. The study uses the already-selected alpha 100 for every arm and has no separate tuning or validation partition. The 2018–2024 games informed the original R4 selection, so these are chronological retrospective development results. No 2025 holdout or 2026 outcomes entered the study.

Arm B maps `grass` and `grass ` to Grass and the five named turf tokens to Artificial. Blank values use an explicit unclassified category. Arm B keeps the missingness flag used by A. Arm C drops the label and its missingness flag. That flag was zero throughout the frozen table, even on blank-label rows, because the original feature builder sets it only for null. No historical labels were corrected for the comparison. The binary comparison combines physical subtype collapse with collapse of the trailing-space spelling alias.

## Production dependency audit

| Production football component | Playing-surface dependency |
| --- | --- |
| Ridge Totals R4 | Uses the exact surface label and its missingness flag. Active live and 2025 replay adapters use the accepted factory to refit by block. |
| XGBoost V2 | The inherited 132-column XGBoost predictor contract contains neither a surface label nor a grass/artificial flag. Roof terms and roof scenarios are separate. |
| QB-Elo | The QB state and predictor inputs contain no physical surface label or binary class. |
| Expected Margin | The prior-results team-strength, home-field and QB adjustment contract contains no physical surface label or binary class. |

The 2026 schedule materializer requires a usable surface field for canonical input and exports it as schedule context. That upstream requirement can affect availability of the shared live scoring path even where a model does not use surface as a predictor.

## Reproduce the study

Use the repository's training dependencies. The command writes a new research directory with metrics, the complete paired-game ledger, and primary and grouped coefficient paths.

```sh
PYTHONPATH=src POLARS_MAX_THREADS=2 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 \
  python scripts/run_ridge_totals_surface_ablation_v1.py --output /tmp/nfl-edge-surface-ablation-v1
```

The runner verifies the frozen modeling and availability checksums, the 146 ordered scoring blocks, and candidate A's game-level parity before fitting either challenger. Targeted Task05D, walk-forward and frozen 2025 adapter regression tests passed (29 tests, with synthetic 2025 adapter fixtures).

## 2026 sensitivity handoff for Hermes

The repository's reviewed recovery files cover specific blank schedule values. Work mode did not have the authenticated conflict registry paired with the original 2026 pregame Ridge inputs and entering history. The secondary diagnostic is deferred. The primary analysis runs entirely from the small tracked Task05D inputs.

1. In an isolated checkout, use the original retained pregame rows and exact strictly prior Ridge history for each affected block. Verify the recorded production scorer revision, input and evidence checksums, and match the registry by game ID, venue ID and game date. Start with the verified conflicting nonblank cases. Record missing-label incidents separately.
2. Reproduce the originally issued Ridge total with `predict_ridge_totals_r4_block` or its accepted R4 factory using the original inputs. Exclude unreproducible cases from measured effects and give a reason for each.
3. Keep the fitted model and all other fields fixed. Change only the current row's `surface_category` for an exact, documented subtype correction. When evidence only establishes that a grass label should be artificial, score the established artificial tokens individually and report the prediction interval across those alternatives. Record unseen encoder tokens, which use the all-zero surface encoding. A verified artificial-to-grass case can use the established grass token.
4. Return a compact table with game ID, original token, verified class, replacement token or alternatives, original total, corrected total or range, shift, and evidence ID or hash. Aggregate match coverage and absolute shifts, including the share over 0.50 points. Keep results outside production paths and original evidence. Use the retained inputs without provider calls or archive export.

## Results

**INCONCLUSIVE.** The aggregate MAE, RMSE and bias intervals all lie inside the predeclared margins. Both challengers exceed the half-point guard for the 95th percentile of absolute game-level prediction shifts. Neither meets the complete simplification contract, and the subtype case fails the required improvement tests. The study gives no evidence of a practically meaningful subtype advantage in aggregate scoring error on these games.

| Arm | Games | MAE | RMSE | Mean signed error |
| --- | ---: | ---: | ---: | ---: |
| A · Subtype | 1,864 | 10.6873 | 13.5453 | +0.2603 |
| B · Binary | 1,864 | 10.6901 | 13.5486 | +0.2620 |
| C · No surface | 1,864 | 10.6902 | 13.5452 | +0.2796 |

Differences below are challenger minus comparator, in points. Negative MAE and RMSE differences favor the challenger. Decision intervals are the envelope of two paired 95% percentile intervals from 5,000 replicates each. The first resamples circular four-week chunks within each season and the second resamples entire seasons. They retain the dependence of games in the same weeks and are conditional on these fitted forecasts. The prespecified margins are ±0.10 MAE, ±0.15 RMSE and ±0.25 bias.

| Pair | ΔMAE and interval | ΔRMSE and interval | Δbias and interval | P95 absolute shift | Games shifting >0.50 |
| --- | ---: | ---: | ---: | ---: | ---: |
| B-A | +0.0028 [-0.0204, +0.0268] | +0.0032 [-0.0198, +0.0267] | +0.0017 [-0.0557, +0.0712] | 1.028 | 478 (25.6%) |
| C-A | +0.0029 [-0.0258, +0.0370] | -0.0002 [-0.0325, +0.0363] | +0.0193 [-0.0485, +0.0865] | 1.276 | 802 (43.0%) |
| C-B | +0.0001 [-0.0238, +0.0332] | -0.0034 [-0.0392, +0.0373] | +0.0176 [-0.0091, +0.0533] | 1.013 | 586 (31.4%) |

The B−A signed prediction shifts run from −1.33 to +1.93 points, with a median of −0.08. C−A runs from −2.18 to +1.97, with a median of +0.16. No season or supported subgroup triggered the prespecified deterioration veto. These prediction shifts are relevant to a half-point totals line. The experiment used football forecasts and outcomes, so it does not establish offer, recommendation or economic equivalence.

[Paired game predictions](paired_game_predictions.csv) contain exact round-tripping predictions and actuals for all 1,864 games. Subtract the actual from each arm's prediction for signed error. The [machine-readable results](results.json) include paired distributions for prediction shifts, signed errors, absolute errors and squared errors, both interval estimates, group metrics and the frozen decision gates.

### Seasons

| Season | Games | A MAE | B MAE | C MAE | ΔMAE B−A | ΔMAE C−A |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2018 | 189 | 11.357 | 11.352 | 11.462 | -0.005 | +0.105 |
| 2019 | 267 | 10.918 | 10.944 | 10.915 | +0.025 | -0.003 |
| 2020 | 269 | 10.675 | 10.713 | 10.682 | +0.037 | +0.007 |
| 2021 | 285 | 10.788 | 10.778 | 10.810 | -0.010 | +0.022 |
| 2022 | 284 | 10.712 | 10.679 | 10.662 | -0.032 | -0.050 |
| 2023 | 285 | 10.579 | 10.560 | 10.533 | -0.019 | -0.046 |
| 2024 | 285 | 10.021 | 10.046 | 10.041 | +0.025 | +0.020 |

Binary had higher MAE than the subtype control in three of seven seasons. Removing surface had higher MAE in four. The scored training histories ranged from 78 to 1,941 games. The largest seasonal MAE penalty was 0.105 points for removing surface in 2018.

### Surface groups

| Surface | Full table | Scored | ΔMAE B−A | ΔMAE C−A |
| --- | ---: | ---: | ---: | ---: |
| `(blank)` | 43 | 43 | — | — |
| `a_turf` | 46 | 44 | — | — |
| `astroturf` | 100 | 98 | +0.126 | +0.012 |
| `fieldturf` | 444 | 425 | -0.025 | -0.035 |
| `grass` | 988 | 940 | -0.015 | +0.013 |
| `grass␠` | 93 | 93 | — | — |
| `matrixturf` | 129 | 127 | +0.051 | +0.005 |
| `sportturf` | 99 | 94 | +0.014 | -0.024 |
| **artificial · binary grouping** | 818 | 788 | +0.009 | -0.018 |
| **grass · binary grouping** | 1,081 | 1,033 | -0.004 | +0.024 |
| **unknown · binary grouping** | 43 | 43 | — | — |

Here ␠ marks the literal trailing space. The subgroup minimum is 75 games, three seasons and eight scored weeks. The grass alias occurs in one season, so it receives counts only despite having 93 games. Full per-arm subgroup and seasonal error metrics, plus subgroup intervals for supported groups, are in the results file.

### Venue, team, roof, weather and strength

The modal raw surface label accounts for 86.3% of games within stadium IDs and 84.3% within home teams, compared with 56.1% within roof categories and 52.1% within seasons. Of 1,033 grass games, 915 were outdoors. Of 788 artificial games, 324 were outdoors and 434 were in a dome or under a closed roof. The labels also track weather availability. Temperature and wind were recorded for 763 of 940 plain-grass games and 224 of 425 FieldTurf games, with none recorded for MatrixTurf or SportTurf. Among games with weather, mean temperature was 57.5°F for plain grass and 52.0°F for FieldTurf. The mean home-team rolling offensive total EPA was +5.51 for `a_turf` and −0.79 for FieldTurf, while mean home defensive EPA allowed was −3.45 and +1.95 respectively. These are observed associations conditional on the repository's context coverage.

Each grouped result comes from five deterministic folds of complete venue IDs or home teams, excluding the entire held-out fold from the strictly prior Ridge training rows. The pregame features retain their original causal histories, which may include those venues or teams. The table gives paired weekly block intervals.

| Held-out group | Games | Groups | Omitted | ΔMAE B−A | ΔMAE C−A |
| --- | ---: | ---: | ---: | ---: | ---: |
| Venue | 1,852 | 39 | 12 | +0.0109 [-0.0115, +0.0328] | -0.0091 [-0.0425, +0.0231] |
| Home team | 1,854 | 32 | 10 | +0.0019 [-0.0212, +0.0242] | +0.0120 [-0.0173, +0.0414] |

These diagnostics did not establish an MAE advantage for subtype at unfamiliar venues or unfamiliar home teams. Removing one venue, team or season at a time from the primary evaluation changes the sign of the pooled B−A and C−A effects in every grouping. Across all such single-group removals, the absolute MAE differences stay below 0.014 points. That sensitivity concerns effects already close to zero.

### Learned coefficients

Coefficients are in points for the original one-hot indicators and move with the intercept, category frequencies and correlated inputs. The table shows the last scoring fit of each season. A dash indicates that a label was absent in training. The [weekly coefficient path](weekly_coefficients.csv) shows all 146 fits, and the results JSON shows the coefficient ranges for the primary and grouped fits.

| Arm and label | 2018 | 2019 | 2020 | 2021 | 2022 | 2023 | 2024 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A · `(blank)` | — | — | — | — | +0.195 | +0.312 | +0.368 |
| A · `a_turf` | +0.020 | -0.114 | -0.044 | -0.013 | +0.364 | +0.321 | +0.497 |
| A · `astroturf` | -0.074 | -0.497 | -0.179 | +0.019 | -0.214 | -0.349 | -0.610 |
| A · `fieldturf` | +1.337 | +1.041 | +1.128 | +1.418 | +1.316 | +1.060 | +1.196 |
| A · `grass` | -1.566 | -0.424 | -0.044 | +0.153 | -0.078 | +0.032 | +0.090 |
| A · `grass␠` | — | — | — | -1.351 | -1.018 | -0.895 | -0.999 |
| A · `matrixturf` | -0.061 | -0.285 | -1.119 | -0.139 | -0.470 | -0.278 | -0.204 |
| A · `sportturf` | +0.344 | +0.279 | +0.259 | -0.087 | -0.096 | -0.203 | -0.339 |
| B · `artificial` | +1.411 | +0.472 | +0.252 | +0.631 | +0.489 | +0.286 | +0.279 |
| B · `grass` | -1.411 | -0.472 | -0.252 | -0.631 | -0.666 | -0.500 | -0.519 |
| B · `unknown` | — | — | — | — | +0.177 | +0.214 | +0.240 |

FieldTurf remained positive in all weekly subtype fits (range +0.524 to +1.692). Plain grass, AstroTurf, MatrixTurf and SportTurf each crossed zero over the weekly fits. The year-end subtype contrast between FieldTurf and plain grass narrowed from +2.903 points in 2018 to +1.106 in 2024. In the last available 2024 fits by venue fold, AstroTurf ranged from −0.984 to +0.539 and MatrixTurf from −0.788 to +0.706. Both also crossed zero across home-team folds. The subtype differences are sensitive to chronological and geographic composition. The surface missing indicator has a coefficient of zero in A and B. C has no surface coefficients.

Keep R4 in place and defer subtype-registry expansion justified solely by this model. If simplification remains attractive for operational reasons, a separately reviewed prospective comparison should test candidate forecasts and half-point totals-line consequences on independent games. The 2026 evidence check above can estimate the effect of correcting past labels without changing the primary comparison.
