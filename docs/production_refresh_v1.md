# NFL EDGE Twice-Daily Production Refresh V1

## Boundary

`nfl-edge-production-refresh.service` is the only production acquisition surface. It is a `Type=oneshot` service with no restart policy and no HTTP route. The FastAPI backend, frontend, health/product reads, game details, auth, profiles, exact-offer, and wagers cannot invoke it.

The refresh composes frozen existing contracts only:

```text
non-billable nflverse weekly inputs -> active-week resolution ->
settled-prior-week state advancement -> validated Sleeper audit ->
tentative canonical football score -> at most one Odds API capture -> kickoff reconciliation ->
reuse score if schedule unchanged, otherwise discard and rescore -> market normalization ->
deterministic materialization -> atomic publication -> observational prospective capture
```

It neither changes models, evaluators, selectors, staking, provider set, frontend, nor settlement. Prospective capture consumes only the already-published canonical product and makes no sportsbook-provider request.

## Schedule and time zone

The existing Sleeper timer uses fixed UTC triggers: `00:00` and `12:00 UTC`. Its latest observed scheduled run completed in about four seconds. The proposed refresh timer fires five minutes later:

- `00:05 UTC`
- `12:05 UTC`

During MDT this is approximately `18:05` and `06:05` America/Denver. During MST it is approximately `17:05` and `05:05`. Both timers deliberately use fixed UTC, so local Mountain wall-clock time shifts one hour at DST transitions; the sequencing relationship remains five minutes after Sleeper in UTC.

`Persistent=false` is intentional: a reboot or downtime does **not** cause a catch-up billable Odds API request. The next ordinary scheduled cycle is the next opportunity.

### Kickoff disagreements

The refresh uses nflverse when the Odds response agrees on a matchup's kickoff.
If the same home and away teams appear with different kickoff times, it makes
one ESPN scoreboard request for the active week. When ESPN confirms the Odds
kickoff, the refresh uses that time to rescore the affected slate and normalize
the original Odds response. It saves the revised schedule and both source
captures in the run directory. The nflverse schedule and historical checkpoints
stay intact.

If ESPN cannot confirm an identifiable game's disputed kickoff, that game is
quarantined while healthy games remain eligible. A shared active-week boundary,
identity or prospective-record conflict still preserves the last-good publication.
An absent Odds event alone does not trigger ESPN. Saved Odds
responses can be replayed without network access by supplying the corresponding
saved ESPN scoreboard with `--espn-response` when a discrepancy needs resolution.

### Rolling regular-season week contract

Production is no longer tied to the launch Week 1 fixture. The canonical active
week changes at **Tuesday 06:00 America/Denver**. That is the same weekly
boundary already frozen in `config/features.yaml` (Tuesday 12:00 UTC during
MDT). The week number is resolved from the canonical NFL schedule; production
does not increment a counter blindly.

The non-billable `nfl-edge-live-weekly-inputs.timer` runs at `00:01 UTC`
and `12:01 UTC`, four minutes before the paid production refresh. It
materializes `/var/lib/nfl-edge/live_inputs_v1/2026` from nflverse:

- canonical schedule files for every week through the active week;
- completed prior-week games and outcomes;
- weekly team statistics;
- weekly QB/player statistics;
- play-by-play required to advance Ridge Totals state;
- a source/row-count manifest.

At the Tuesday rollover, the new week is eligible only when every prior week is
fully settled and the current-season evidence contract validates. Missing or
partial evidence fails closed before Sleeper validation and before any Odds API
request. The last-good product remains published.

For Week 2 and later the scorer rebuilds the frozen entering-2026 state and
advances only completed prior 2026 weeks before scoring the active slate. The
active week's outcomes are never present in that state. Completed-game QB
identity/performance is postgame evidence and is eligible only for future-week
state, matching the no-same-game-leakage contract.


## Preconditions and safety

Before scoring or any paid request, the orchestrator first resolves the active schedule and validates/advances settled prior-week state. It then loads the accepted Sleeper pointer and requires `FRESH` evidence with a successful latest audit status. A missing, stale, failed, or unusable source exits `SLEEPER_NOT_READY`; provider requests remain zero.

Football scoring runs next and must produce a canonical non-empty valid snapshot.
This is a **tentative**, unpublished score using the initially trusted schedule,
with already typed local quarantines excluded from dependent model batches. It
exercises actual model preparation/inference, not just shared feature readiness:
any failure here exits `SCORING_FAILED` with zero provider requests. After market
kickoff reconciliation, an unchanged schedule reuses this score without a second
inference. A changed schedule discards the entire tentative result and rescores;
newly quarantined games cannot retain tentative predictions or roof scenarios.
A post-reconciliation scoring failure also exits `SCORING_FAILED`, but truthfully
retains the already consumed credits and never publishes the tentative result.

A normal successful provider request has an expected cost of **3 credits** (credits, not dollars) for DraftKings, FanDuel, Pinnacle × h2h/spreads/totals. The code calls the acquisition seam once only, with no retry loop. HTTP failure exits `MARKET_ACQUISITION_FAILED` after at most one attempt.

After a HTTP 200, the existing acquisition seam persists the raw response and metadata before JSON parsing. Normalization, materialization, validation, and publication therefore use the persisted response; they never reacquire. Failed downstream stages keep the previous atomic `latest.json` as last-good.

## Game/model-local input quarantine and drop-in compatibility

The existing weekly-input invocation already activates `--binary-surface-authority`.
Keep that flag in `deploy/systemd/nfl-edge-live-weekly-inputs.service`; this is a
compatible replacement of that activated path, **not** a new activation or a
request to re-enable services/timers. Legacy schedules without typed failures
retain their frozen model behavior. No provider set, model weights, selector,
staking or historical evidence trust policy is relaxed.

The closed `input_failures` taxonomy expresses actual frozen-model dependencies:

| Reason | Dependency | Quarantined models |
| --- | --- | --- |
| `SURFACE_AUTHORITY_UNRESOLVED` | surface | `ridge_totals_r4` |
| `REST_INPUT_INVALID` | rest | `xgboost_v2`, `ridge_totals_r4` |
| `ROOF_INPUT_INVALID` | roof | `xgboost_v2`, `ridge_totals_r4` |
| `KICKOFF_UNCERTAIN` | kickoff | all four models, including `expected_margin` and `qb_elo` |

Quarantined outputs have null predictions, explicit reasons/dependencies and no
fallback scenarios. Unaffected models/games remain eligible. Product, selector,
API and UI retain the game with visible abstention/input uncertainty, not a
fabricated value or actionable caller-supplied prediction. Unknown kickoff is
JSON null: no placeholder timestamp, local date or countdown is invented.
Request planning excludes typed kickoff-uncertain games from its window; an
untyped null is corruption and fails closed. If none has an eligible known
kickoff the explicit plan has zero requests/credits and live acquisition exits
`MARKET_ACQUISITION_FAILED` without dispatch. Saved-response replay can still
publish an all-quarantined slate if the other shared contracts validate.

A trustworthy source gameday can establish the shared weekly feature boundary
even when every kickoff time is unknown. All-null gamedays without any trusted
current-week boundary fail closed; historical dates are not a substitute.
Unknown home/neutral location is a global identity failure, validated before
surface/date resolution even in legacy mode. Duplicate/ambiguous identities,
schema errors, broken shared registries/state, and invalid settled-prior-week
evidence remain global fail-closed boundaries. Historical checkpoint creation,
loading and replay reject degraded schedules and null required context directly.
This isolates enumerated input failures, **not arbitrary programming exceptions**;
unknown exceptions do not become catch-and-continue local failures.

Offline regression coverage is in `tests/live/test_game_local_isolation_2026.py`
(real feature/scorer all-null kickoff, nullable planning/matching/normalization,
model batches, historical strictness, published HTTP evaluator),
`tests/operations/test_production_refresh_v1.py` (zero-cost preflight versus
post-reconcile failure, changed/unchanged scoring and publication), and
`tests/live/test_product_state_2026.py` (selector state compatibility).

Offline verification of this correction:

- These three focused files: **118 passed**. Adding
  `tests/live/test_historical_surface_recovery_2026.py`: **178 passed**.
- Broad scope `tests/live tests/operations tests/backend tests/contracts
  tests/deploy tests/evaluation tests/features tests/recommendation
  tests/prospective`: **1381 passed, 2 skipped, 1 failed**. The unchanged
  `tests/contracts/test_market_edge_census_repair.py::test_production_head_untouched`
  asserts production HEAD `b805534` but observes `3bbdbe9`; this independently
  reproduced base failure is not suppressed or altered.
- Full-suite collection: **2507 tests collected, 3 collection errors**, from
  missing `run_03c4b_execution` and Pillow (`PIL`, two frontend modules). No
  dependency installation, paid acquisition, production mutation or deployment
  was performed. These scoped results are not a full-suite-pass claim.

## Bounded active-input recovery (deployment remains separate)

Active refresh attempts evidence-backed repair before final scoring, eligibility,
normalization and publication. The existing tentative no-cost score still runs
before paid acquisition, excluding known quarantines; any revised schedule
invalidates that entire tentative score. Every revision, including a surface-only
repair or partial kickoff confirmation, passes the prospective immutable-history
compatibility guard before rescoring. A null former kickoff never supplies a
fabricated historical selector cutoff.

Kickoff authority is bounded to exact canonical season/week/home-away identity:

- Existing valid time changes and missing canonical times require Odds + ESPN.
- A missing/malformed provider clock can be repaired for football context by a
  trusted canonical schedule time + ESPN. Its malformed provider offer remains
  unmatched: repairing football context does not invent a market timestamp.
- If both times are absent, ESPN alone is insufficient. An independent,
  hash-pinned, replay-validated schedule checkpoint must supply the second
  observation, match that exact game/date/venue/site, and have been observed by
  the prediction cutoff. The exact canonical `source_rows` entry must also retain
  a positive ESPN event ID (`espn`), independently of the returned ESPN payload;
  it must equal both the ESPN event and competition ID. New non-binary checkpoints
  preserve a supplied `espn` column too; existing checkpoints are never rewritten.
  A checkpoint without that binding abstains, even if caller-supplied hashed
  `source_context` claims an ID. No team, nearby-game or home-stadium inference
  is used. When available, the pinned binding is checked for the normal
  canonical + ESPN and Odds + ESPN paths as well.
- Stale `KICKOFF_UNCERTAIN` is cleared only after corroboration, including when
  the corroborated time equals the existing time. Other reasons survive.

At most one ESPN acquisition is shared by all recovery candidates in the
refresh/week, through the existing 2 MiB / 18-second acquisition seam. The same
2 MiB (2,097,152-byte) decoded response limit applies to saved files and retained
base64 evidence; retained JSON envelopes are bounded to 4 MiB (4,194,304 bytes).
Fresh and retained evidence share one strict identity validator: authoritative
scoreboard season year/type plus top-level week are required. The supported
season placements are root `season: {year, type}` or the authentic single NFL
league (`id="28"`, `slug="nfl"`) `leagues[0].season`, whose type is
`{id: "2", type: 2, ...}`. Complete authoritative metadata allows absent per-event
season/week fields; any event fields that are present must be complete and
match. Missing/malformed/contradictory identity fails the whole refresh.
A saved response or validated retained active record can be replayed without network;
replay does not invent an ESPN retrieval time. Conflicting ESPN evidence does
not become an odds-only correction. Already-started games, including a game
that starts before acquisition/validation completes, remain non-actionable.
Shared identity corruption, corrupt persisted evidence and active-week boundary
changes fail globally rather than being hidden as game-local failures.

`active_kickoff_recovery` retains original/corrected values, original failures,
provider and ESPN event IDs, response and record hashes, observation/acquisition
and validation coordinates, and live-versus-saved evidence mode. Live records
are immutable under `active_kickoff_recoveries/`. Every consumption of a record
claiming `independent_checkpoint`, including an idempotent in-schedule replay,
re-loads the manifest-pinned bundle, verifies its digest, replays its canonical
rows, and compares the exact game/event/timestamp proof. A nonempty or rehashed
caller-created dictionary is not independent evidence. Valid, non-null changed times
also retain the existing strict `kickoff_reconciliations/` historical record
contract; null/same-time repairs never manufacture one. Historical helpers and
the rejection of degraded schedule checkpoints remain strict.

Surface retries apply only when the existing binary-authority path is active;
the activation flag and authority scopes are unchanged. Materialization retains
an allowlisted, hashed source context for unresolved games. Recovery checks its
canonical identity, game date, physical venue, neutral/configuration context and
observation cutoff, then invokes the existing canonical resolver with its normal
priority: reviewed exact game, season/config-scoped venue, verified exact
checkpoint, trusted upstream. Repaired schedules retain the authority decision
and recovery-attempt audit. A naked surface string or team heuristic cannot
clear totals quarantine. Missing retained context/date stays unresolved;
date/venue/event/configuration conflicts requiring review are not overridden.
Registry and checkpoint corruption remain strict failures, not fabricated
recoveries. No new web lookup, scraping, credential source or paid request is
introduced. Operational deployment and live acceptance require separate
authorization; this build/replay pass does not deploy or run production timers.

Source-trust blocker correction proof (offline, isolated worktree):

- Before the fix, the first adversarial/positive control selection produced
  **10 failed, 6 passed, 22 deselected**. Failures included acceptance of stripped
  fresh metadata, rehashed retained wrong-week metadata, a changed ESPN ID with a
  real pinned checkpoint, and arbitrary retained checkpoint dictionaries.
- Final focused command below: **321 passed**, with two dependency deprecation
  warnings. This covers recovery, source verification, game-local quarantine,
  product state, historical checkpoint replay, materialization, binary surface,
  refresh, and all prospective tests. This is not a full repository-suite claim.
- Changed-path Ruff and `git diff --check` pass. No frontend edits, real provider
  calls, production mutation, commit, push, service/timer changes or deployment
  were performed by this correction pass.

```bash
PYTHONPATH=src OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 POLARS_MAX_THREADS=1 \
  /root/nfl-edge/.venv/bin/python -m pytest -q \
  tests/live/test_active_input_recovery_2026.py \
  tests/live/test_schedule_verification_2026.py \
  tests/live/test_game_local_isolation_2026.py \
  tests/live/test_product_state_2026.py \
  tests/live/test_historical_surface_recovery_2026.py \
  tests/live/test_schedule_materializer_2026.py \
  tests/live/test_binary_surface_authority_2026.py \
  tests/operations/test_production_refresh_v1.py tests/prospective
```

## Artifacts and status

Every acquired/attempted run uses a unique directory below:

```text
/var/lib/nfl-edge/production_refresh_v1/refresh-<UTC timestamp>/
```

Artifacts include `sleeper-source.json`, football snapshot, raw response/metadata, normalized market, candidate product, deterministic proof, and `run-status.json` as applicable. The root `latest-status.json` is an atomically written concise pointer. Neither status nor artifacts include `ODDS_API_KEY`.

Outcomes are `SUCCESS`, `SCHEDULE_NOT_READY`, `FOOTBALL_STATE_NOT_READY`, `SLEEPER_NOT_READY`, `SCORING_FAILED`, `MARKET_ACQUISITION_FAILED`, `MARKET_NORMALIZATION_FAILED`, `MATERIALIZATION_FAILED`, `PUBLICATION_FAILED`, or `LOCKED`. An exclusive non-blocking `flock` on `/var/lib/nfl-edge/production_refresh_v1/.production-refresh.lock` makes a concurrent invocation return `LOCKED` before it can create artifacts or call the provider.

Publication uses the existing `ProductStore.publish()` atomic publisher. Only after publication succeeds and the authoritative latest product is re-read does the orchestrator attempt prospective capture under `/var/lib/nfl-edge/prospective_card_log_v1/`. A capture failure is recorded in `run-status.json` / `latest-status.json` as `prospective_capture_result=FAILED` with redacted error metadata, but the refresh remains `SUCCESS` because the product was already published. The backend is never restarted or reloaded by this unit. The merged ProductStore refresh-on-read behavior observes the new valid `latest.json` on future product-dependent requests in the same backend PID.

## Secret installation

The repository holds only `deploy/nfl-edge-refresh.env.example`. During **post-merge deployment**, create `/etc/nfl-edge/refresh.env` with root ownership and mode `0600`; it contains the existing `ODDS_API_KEY` only. Do not put that key in a systemd unit, backend environment, logs, Git, artifacts, or chat. If an existing secure source must be copied, compare only safe SHA-256 fingerprints and never rotate the key.

## Operator commands (after merge only)

Inspect status:

```bash
systemctl status --no-pager nfl-edge-production-refresh.service
systemctl list-timers --all nfl-edge-production-refresh.timer
journalctl -u nfl-edge-production-refresh.service -n 100 --no-pager
python -m json.tool /var/lib/nfl-edge/production_refresh_v1/latest-status.json
```

Disable safely:

```bash
systemctl disable --now nfl-edge-production-refresh.timer
```

Re-enable only after a separately authorized fixture acceptance:

```bash
systemctl enable --now nfl-edge-production-refresh.timer
systemctl list-timers --all nfl-edge-production-refresh.timer
```

A manual `--live` invocation is a billable request and requires explicit owner authorization. Do not use it merely to test the scheduler. Fixture/replay acceptance must use `--market-response`, an isolated runtime root, and an isolated publication directory.

## Post-merge deployment plan (not executed by this PR)

1. `git fetch origin`, require clean tracked state, and fast-forward `/root/nfl-edge` to the reviewed merged main SHA.
2. Install the reviewed production and live-weekly-input service/timer units under `/etc/systemd/system/`; create `/var/lib/nfl-edge/production_refresh_v1`, `/var/lib/nfl-edge/prospective_card_log_v1`, and `/var/lib/nfl-edge/live_inputs_v1` with root-only write access.
3. Install `/etc/nfl-edge/refresh.env` as `root:root 0600`, retaining the same existing key and checking only a safe fingerprint equality.
4. Run `systemctl daemon-reload` and `systemd-analyze verify` on all installed units.
5. Do **not** enable either timer yet.
6. Run a zero-credit replay fixture against isolated run/publication/prospective roots; verify candidate publication, one native-format prospective capture, capture idempotency, and backend hot-reload with unchanged backend PID where the fixture is suitable.
7. Materialize/validate the current live inputs first, then enable the non-billable input timer and production timer only after that acceptance. Inspect `systemctl list-timers --all` and record the next `00:05 UTC` and `12:05 UTC` triggers.
8. Observe the first ordinary scheduled live run as a separate acceptance event. Record one provider attempt, reported credits, artifacts, publication, unchanged backend PID, and public product transition. Do not manually trigger a second billable run merely to test scheduling.
