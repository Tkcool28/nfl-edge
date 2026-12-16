"""Deterministic market-independent 2026 regular-season football scorer."""
from __future__ import annotations

import decimal
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

import polars as pl

from nfl_edge.contracts.common_v1 import MODEL_OUTPUT_STATUSES as V1_MODEL_OUTPUT_STATUSES
from nfl_edge.contracts.common_v1 import SUPPORT_STATES
from nfl_edge.contracts.runtime_interfaces_v1 import LiveScorerRequest
from nfl_edge.features.pipeline import FeatureInputs
from nfl_edge.live.binary_totals_v1 import BINARY_TOTALS_VERSION
from nfl_edge.live.features_2026 import (
    QB_SCOREABLE_STATES,
    LiveWeekFeatures,
    build_live_week_features,
)
from nfl_edge.live.model_adapters import (
    build_live_block,
    predict_expected_margin_block,
    predict_qb_elo_block,
    predict_ridge_totals_r4_block,
    predict_xgboost_v2_block,
)
from nfl_edge.live.qb_inputs import build_qb_adjustment_resolver, build_totals_qb_surface
from nfl_edge.live.roof import DEFAULT_ROOF_STATUS_PATH, RoofResolver
from nfl_edge.live.roof_scenarios import missing_roof_scenario_evaluation
from nfl_edge.live.schedule_2026 import _utc as _schedule_utc
from nfl_edge.live.schedule_2026 import load_schedule
from nfl_edge.live.sleeper_qb import SleeperExpectedQBResolver
from nfl_edge.live.state_2026 import Entering2026FootballState, bootstrap_entering_2026_state
from nfl_edge.live.totals_features import materialize_live_totals_feature_block

MODEL_OUTPUT_STATUSES = V1_MODEL_OUTPUT_STATUSES | {"QUARANTINED"}
SNAPSHOT_SCHEMA = "NFL_EDGE_LIVE_FOOTBALL_SNAPSHOT_V1"
MODEL_VERSIONS = {
    "qb_elo": "qb-elo-v1.0.0",
    "xgboost_v2": "post-v5-v2-conservative-adaptive-tail",
    "expected_margin": "expected-margin-v1-stable",
    "ridge_totals_r4": "ridge-totals-r4-alpha100",
}
QB_FRESHNESS_USABLE = frozenset({"FRESH", "AGING"})


class LiveScoringError(RuntimeError):
    pass


def _sha(value: Any) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_SNAPSHOT_IDENTITY_EXCLUDED_FIELDS = ("snapshot_sha256",)


def _normalize_identity_value(value: Any) -> Any:
    """Normalize non-JSON-native scalars deterministically without changing data.

    numpy/pandas scalars are converted to their JSON-native equivalents; NaN and
    +-inf (not JSON-representable) are preserved via their float identity so the
    hash stays deterministic. Values are never altered, only re-typed.
    """
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, decimal.Decimal):
        return float(value)
    # numpy/pandas scalar bridge without importing numpy eagerly.
    item = getattr(value, "item", None)
    if callable(item) and not isinstance(value, (list, tuple, dict)):
        try:
            return _normalize_identity_value(item())
        except Exception:
            return str(value)
    if isinstance(value, dict):
        return {str(key): _normalize_identity_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_normalize_identity_value(item) for item in value]
    return value


def football_snapshot_hash(snapshot: dict[str, Any]) -> str:
    """Single canonical football snapshot identity contract (V1).

    SHA-256 over compact sorted-key JSON of the complete snapshot EXCLUDING the
    ``snapshot_sha256`` field itself. Shared by the scorer (creation) and the
    production-refresh orchestrator (validation) so producer and validator can
    never diverge. File formatting (indentation, trailing newline) is not part
    of the identity.
    """
    identity_view = {
        key: _normalize_identity_value(value)
        for key, value in snapshot.items()
        if key not in _SNAPSHOT_IDENTITY_EXCLUDED_FIELDS
    }
    raw = json.dumps(
        identity_view, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _model_output(
    *,
    status: str,
    prediction: float | None,
    support: str,
    input_identity: str,
    artifact_version: str,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    if status not in MODEL_OUTPUT_STATUSES:
        raise LiveScoringError(f"unknown model status {status}")
    if support not in SUPPORT_STATES:
        raise LiveScoringError(f"unknown model support {support}")
    if status == "AVAILABLE" and prediction is None:
        raise LiveScoringError("AVAILABLE model output requires a prediction")
    if prediction is not None:
        prediction = float(prediction)
    return {
        "status": status,
        "prediction": prediction,
        "support": support,
        "input_identity": input_identity,
        "artifact_version": artifact_version,
        "warnings": list(warnings or []),
    }


def _current_expected_frame(features: LiveWeekFeatures) -> pl.DataFrame:
    return features.current_games.with_columns(
        pl.lit(None, dtype=pl.Float64).alias("target_margin"),
        pl.lit(None, dtype=pl.Boolean).alias("target_home_win"),
        pl.lit(None, dtype=pl.Boolean).alias("target_tie"),
    )


def _qb_usable_game_ids(features: LiveWeekFeatures) -> tuple[str, ...]:
    usable: list[str] = []
    for game in features.current_games.sort("game_id").to_dicts():
        gid = str(game["game_id"])
        sides = (
            features.resolutions[(gid, str(game["home_team"]))],
            features.resolutions[(gid, str(game["away_team"]))],
        )
        if all(
            side.resolution_status in QB_SCOREABLE_STATES
            and side.freshness_state in QB_FRESHNESS_USABLE
            for side in sides
        ):
            usable.append(gid)
    return tuple(usable)


def _unavailable_reason(
    features: LiveWeekFeatures, game: dict[str, Any]
) -> tuple[str, list[str]]:
    gid = str(game["game_id"])
    sides = (
        features.resolutions[(gid, str(game["home_team"]))],
        features.resolutions[(gid, str(game["away_team"]))],
    )
    if any(side.freshness_state in {"STALE", "UNAVAILABLE"} for side in sides):
        return "STALE_INPUT", [
            "Expected-QB source is stale or unavailable; QB-dependent scoring suppressed."
        ]
    labels = [
        f"{side.team}:{side.resolution_status}"
        for side in sides
        if side.resolution_status not in QB_SCOREABLE_STATES
    ]
    return "UNAVAILABLE", [
        "Expected-QB identity is not scoreable: " + ", ".join(labels)
    ]


def _prediction_identity(
    *,
    state_version: str,
    game_id: str,
    model: str,
    football_context: Mapping[str, Any],
    qb_provenance: list[str] | None = None,
) -> str:
    payload = {
        "state_version": state_version,
        "game_id": game_id,
        "model": model,
        "football_context": dict(football_context),
        "qb_provenance": sorted(qb_provenance or []),
    }
    return f"football-input:{_sha(payload)[:24]}"


def prepare_week(**kwargs) -> dict[str, Any]:
    """Run the real bootstrap, history, feature and request gates without inference.

    Reconciliation may change the schedule, so inference rebuilds current features;
    the validated entering state can be reused. No prediction is produced here.
    """
    return score_week(**kwargs, _prepare_only=True)


def score_week(
    *,
    repository_root: str | Path,
    prediction_as_of_utc: str,
    resolver: SleeperExpectedQBResolver,
    schedule_path: str | Path,
    entering_state: Entering2026FootballState | None = None,
    roof_resolver: RoofResolver | None = None,
    prior_live_inputs: FeatureInputs | None = None,
    _prepare_only: bool = False,
) -> dict[str, Any]:
    """Score one canonical 2026 regular-season week without reading market data."""
    root = Path(repository_root).resolve()
    state = entering_state or bootstrap_entering_2026_state(root)
    schedule = load_schedule(root / schedule_path)
    binary_surface = "surface_authority" in schedule
    model_versions = dict(MODEL_VERSIONS)
    if binary_surface:
        if _schedule_utc(schedule["verified_at_utc"], field="surface observed time") > _schedule_utc(
            prediction_as_of_utc, field="prediction_as_of_utc"
        ):
            raise LiveScoringError("binary surface authority postdates the prediction cutoff")
        model_versions["ridge_totals_r4"] = BINARY_TOTALS_VERSION
    season = int(schedule["season"])
    week = int(schedule["week"])
    game_count = len(schedule["games"])
    features = build_live_week_features(
        repository_root=root,
        prediction_as_of_utc=prediction_as_of_utc,
        resolver=resolver,
        schedule_path=schedule_path,
        prior_live_inputs=prior_live_inputs,
    )
    active_roof_resolver = roof_resolver or RoofResolver.from_file(
        root / DEFAULT_ROOF_STATUS_PATH
    )
    from .roof import RoofResolution
    roof_by = {
        str(game["game_id"]): (
            RoofResolution(game["game_id"], None, "UNAVAILABLE", "input quarantine",
                           game["context_source_at_utc"], None)
            if game["roof_structure"] is None else active_roof_resolver.resolve(game))
        for game in schedule["games"]
    }
    if features.current_games.height != game_count:
        raise LiveScoringError(f"Week {week} schedule coverage drift")

    resolved_identity = {
        f"{gid}:{team}": resolution.provenance_id
        for (gid, team), resolution in sorted(features.resolutions.items())
    }
    request = LiveScorerRequest(
        schedule_version=str(schedule["schedule_version"]),
        prediction_as_of_utc=prediction_as_of_utc,
        completed_football_state_version=state.state_version,
        history_complete_through_utc=state.history_complete_through_utc,
        qb_state_version=f"{state.state_version}:qb-elo",
        qb_snapshot_version=resolver.source.snapshot_id,
        resolved_expected_qb_version=f"resolved-qb:{_sha(resolved_identity)[:24]}",
        frozen_model_artifact_versions=model_versions,
        feature_state_versions={
            "live_football_features": f"features-v1+live-{season}-week{week}-v1",
            "live_football_context": str(schedule["context_version"]),
            "totals": "totals-v1-exact90-binary-surface" if binary_surface else "totals-v1-exact90",
        },
    ).validate()

    if _prepare_only:
        return {"state": state, "features": features, "request": request, "roof_by": roof_by}

    from .input_isolation_2026 import model_failures, quarantine_output
    def eligible(gid, model):
        return not model_failures(schedule, gid, model)
    current_expected = _current_expected_frame(features)
    expected_current = current_expected.filter(pl.col("game_id").is_in([
        gid for gid in current_expected["game_id"].to_list() if eligible(gid, "expected_margin")]))
    expected_by = {}
    if not expected_current.is_empty():
        expected_result = predict_expected_margin_block(
            history_games=state.expected_history,
            current_games=expected_current,
            prior_oos_predictions=list(state.expected_oos),
            block=build_live_block(expected_current),
            candidate=state.expected_candidate,
            shared=state.expected_shared,
            run_id=f"live_{season}_week{week}_v1",
            created_at=features.block.as_of_utc,
        )
        expected_by = {
            str(row["game_id"]): float(row["expected_home_margin"])
            for row in expected_result["predictions"]
        }
    qb_usable_ids = tuple(gid for gid in _qb_usable_game_ids(features) if eligible(gid, "qb_elo"))
    qb_usable_set = set(qb_usable_ids)
    fixed_xgb_ids = tuple(sorted(
        game_id for game_id, resolution in roof_by.items()
        if game_id in qb_usable_set and eligible(game_id, "xgboost_v2") and resolution.structure != "RETRACTABLE"
    ))
    retractable_xgb_ids = tuple(sorted(
        game_id for game_id, resolution in roof_by.items()
        if game_id in qb_usable_set and eligible(game_id, "xgboost_v2") and resolution.structure == "RETRACTABLE"
    ))
    qb_by: dict[str, float] = {}
    xgb_by: dict[str, float] = {}
    xgb_open_by: dict[str, float] = {}
    xgb_closed_by: dict[str, float] = {}
    totals_by: dict[str, float] = {}
    xgb_warmup = False
    xgb_warmup_reason: str | None = None

    if qb_usable_ids:
        current_qb_usable = current_expected.filter(
            pl.col("game_id").is_in(list(qb_usable_ids))
        )
        qb_usable_block = build_live_block(current_qb_usable)
        qb_resolver = build_qb_adjustment_resolver(
            features.qb_features,
            game_ids=qb_usable_ids,
            config_path=root / "config/qb_elo_v1.yaml",
        )
        qb_result = predict_qb_elo_block(
            history_games=state.expected_history,
            current_games=current_qb_usable,
            block=qb_usable_block,
            state=state.qb_state,
            config=state.qb_config,
            qb_adjustment_resolver=qb_resolver,
            run_id=f"live_{season}_week{week}_v1",
            created_at=qb_usable_block.as_of_utc,
        )
        qb_by = {
            str(row["game_id"]): float(row["predicted_home_win_probability"])
            for row in qb_result["predictions"]
        }

    totals_ids = tuple(gid for gid in qb_usable_ids if eligible(gid, "ridge_totals_r4"))
    if totals_ids:
        totals_qb = build_totals_qb_surface(
            features.qb_features, game_ids=totals_ids
        )
        totals_current = features.game_features.filter(
            pl.col("game_id").is_in(list(totals_ids))
        )
        totals_frozen = materialize_live_totals_feature_block(
            state=state.totals_state,
            current_games=totals_current,
            qb_surface=totals_qb,
            block=build_live_block(current_expected.filter(pl.col("game_id").is_in(list(totals_ids)))),
        )
        totals_result = predict_ridge_totals_r4_block(
            prior_history=state.totals_training,
            current_games=totals_frozen.model_frame,
            block=build_live_block(current_expected.filter(pl.col("game_id").is_in(list(totals_ids)))),
            binary_surface=binary_surface,
        )
        totals_by = {
            str(gid): float(value)
            for gid, value in zip(
                totals_result["game_ids"], totals_result["predicted_totals"], strict=True
            )
        }

    def score_xgb_surface(
        game_ids: tuple[str, ...], *, scenario_category: str | None = None
    ) -> dict[str, float]:
        nonlocal xgb_warmup, xgb_warmup_reason
        if not game_ids:
            return {}
        current_xgb = features.xgboost_surface.filter(
            pl.col("game_id").is_in(list(game_ids))
        )
        if scenario_category is not None:
            current_xgb = current_xgb.with_columns(
                pl.lit(scenario_category).alias("roof_category"),
                pl.lit(False).alias("roof_missing"),
            )
        categories = set(
            str(value) for value in current_xgb["roof_category"].drop_nulls().to_list()
        )
        if "unknown" in categories:
            raise LiveScoringError("unknown roof_category cannot reach frozen XGBoost")
        xgb_block = build_live_block(current_xgb)
        xgb_result = predict_xgboost_v2_block(
            development_reference=state.xgb_development,
            prior_history=state.xgb_history,
            current_games=current_xgb,
            block=xgb_block,
            feature_cols=list(state.xgb_feature_cols),
        )
        if bool(xgb_result.get("warmup")):
            xgb_warmup = True
            xgb_warmup_reason = xgb_result.get("warmup_reason")
            return {}
        return {
            str(gid): float(probability)
            for gid, probability in zip(
                xgb_result["game_ids"], xgb_result["probabilities"], strict=True
            )
        }

    xgb_by = score_xgb_surface(fixed_xgb_ids)
    xgb_open_by = score_xgb_surface(
        retractable_xgb_ids, scenario_category="open"
    )
    xgb_closed_by = score_xgb_surface(
        retractable_xgb_ids, scenario_category="closed"
    )

    schedule_by = {str(row["game_id"]): row for row in schedule["games"]}
    qb_usable_set = set(qb_usable_ids)
    game_rows: list[dict[str, Any]] = []
    for game in features.current_games.sort("scheduled_start_utc", "game_id").to_dicts():
        gid = str(game["game_id"])
        home_team, away_team = str(game["home_team"]), str(game["away_team"])
        home_qb = features.qb_contexts[(gid, home_team)]
        away_qb = features.qb_contexts[(gid, away_team)]
        qb_provenance = [home_qb["provenance_id"], away_qb["provenance_id"]]
        schedule_row = schedule_by[gid]
        football_context = {
            "context_version": schedule["context_version"],
            "scheduled_start_utc": schedule_row["scheduled_start_utc"],
            "input_failures": schedule.get("input_failures", {}).get(gid, []),
            "surface_authority": schedule.get("surface_authority", {}).get(gid),
            "neutral_site": bool(schedule_row["neutral_site"]),
            "venue_id": schedule_row["venue_id"],
            "away_rest": schedule_row["away_rest"],
            "home_rest": schedule_row["home_rest"],
            "surface": schedule_row["surface"],
            "roof_type": schedule_row["roof_type"],
            "roof_structure": roof_by[gid].structure,
            "roof_resolution_status": roof_by[gid].status,
            "roof_source": roof_by[gid].source,
            "roof_source_at_utc": roof_by[gid].source_at_utc,
            "roof_model_category": roof_by[gid].model_category,
        }
        base_identity = {
            model: _prediction_identity(
                state_version=state.state_version,
                game_id=gid,
                model=model,
                football_context=(
                    {**football_context, "totals_model_version": BINARY_TOTALS_VERSION}
                    if binary_surface and model == "ridge_totals_r4" else football_context
                ),
                qb_provenance=qb_provenance if model != "expected_margin" else None,
            )
            for model in MODEL_VERSIONS
        }

        if gid in qb_usable_set:
            qb_output = _model_output(
                status="AVAILABLE",
                prediction=qb_by[gid],
                support="SUPPORTED",
                input_identity=base_identity["qb_elo"],
                artifact_version=MODEL_VERSIONS["qb_elo"],
            )
            totals_output = _model_output(
                status="AVAILABLE" if eligible(gid, "ridge_totals_r4") else "UNAVAILABLE",
                prediction=totals_by.get(gid),
                support="SUPPORTED",
                input_identity=base_identity["ridge_totals_r4"],
                artifact_version=model_versions["ridge_totals_r4"],
            )
            roof = roof_by[gid]
            if xgb_warmup:
                xgb_output = _model_output(
                    status="UNSUPPORTED",
                    prediction=None,
                    support="UNSUPPORTED",
                    input_identity=base_identity["xgboost_v2"],
                    artifact_version=MODEL_VERSIONS["xgboost_v2"],
                    warnings=[f"Frozen XGBoost V2 warmup: {xgb_warmup_reason}"],
                )
            elif roof.structure == "RETRACTABLE" and eligible(gid, "xgboost_v2"):
                scenarios = {
                    "open": xgb_open_by[gid],
                    "closed": xgb_closed_by[gid],
                }
                if roof.status == "PENDING":
                    xgb_output = _model_output(
                        status="AVAILABLE_WITH_ROOF_SCENARIOS",
                        prediction=None,
                        support="PARTIAL",
                        input_identity=base_identity["xgboost_v2"],
                        artifact_version=MODEL_VERSIONS["xgboost_v2"],
                        warnings=[
                            "Retractable roof status is pending; open and closed "
                            "scenarios are preserved without selection."
                        ],
                    )
                    selected_scenario = None
                else:
                    selected_scenario = roof.model_category
                    xgb_output = _model_output(
                        status="AVAILABLE",
                        prediction=scenarios[selected_scenario],
                        support="SUPPORTED",
                        input_identity=base_identity["xgboost_v2"],
                        artifact_version=MODEL_VERSIONS["xgboost_v2"],
                    )
                xgb_output.update({
                    "roof_resolution_status": roof.status,
                    "roof_selected_scenario": selected_scenario,
                    "xgboost_open_probability": scenarios["open"],
                    "xgboost_closed_probability": scenarios["closed"],
                })
                if roof.status == "PENDING":
                    xgb_output.update({
                        "xgboost_scenario_delta": scenarios["closed"] - scenarios["open"],
                        "roof_scenario_downstream": missing_roof_scenario_evaluation(),
                    })
            else:
                xgb_output = _model_output(
                    status="AVAILABLE" if eligible(gid, "xgboost_v2") else "UNAVAILABLE",
                    prediction=xgb_by.get(gid),
                    support="SUPPORTED",
                    input_identity=base_identity["xgboost_v2"],
                    artifact_version=MODEL_VERSIONS["xgboost_v2"],
                )
        else:
            status, warnings = _unavailable_reason(features, game)
            support = "UNSUPPORTED" if status in {"UNAVAILABLE", "STALE_INPUT"} else "PARTIAL"
            qb_output = _model_output(
                status=status,
                prediction=None,
                support=support,
                input_identity=base_identity["qb_elo"],
                artifact_version=MODEL_VERSIONS["qb_elo"],
                warnings=warnings,
            )
            xgb_output = _model_output(
                status=status,
                prediction=None,
                support=support,
                input_identity=base_identity["xgboost_v2"],
                artifact_version=MODEL_VERSIONS["xgboost_v2"],
                warnings=warnings,
            )
            totals_output = _model_output(
                status=status,
                prediction=None,
                support=support,
                input_identity=base_identity["ridge_totals_r4"],
                artifact_version=model_versions["ridge_totals_r4"],
                warnings=warnings,
            )

        expected_output = _model_output(
            status="AVAILABLE" if eligible(gid, "expected_margin") else "UNAVAILABLE",
            prediction=expected_by.get(gid),
            support="SUPPORTED",
            input_identity=base_identity["expected_margin"],
            artifact_version=MODEL_VERSIONS["expected_margin"],
        )
        qb_output = quarantine_output(qb_output, model_failures(schedule, gid, "qb_elo"))
        xgb_output = quarantine_output(xgb_output, model_failures(schedule, gid, "xgboost_v2"))
        totals_output = quarantine_output(totals_output, model_failures(schedule, gid, "ridge_totals_r4"))
        expected_output = quarantine_output(expected_output, model_failures(schedule, gid, "expected_margin"))
        game_rows.append(
            {
                "game_id": gid,
                "season": season,
                "week": week,
                "away_team": away_team,
                "home_team": home_team,
                "kickoff_at_utc": schedule_row["scheduled_start_utc"],
                "neutral_site": bool(schedule_row["neutral_site"]),
                "venue": schedule_row["venue"],
                "roof": roof_by[gid].provenance(),
                "input_failures": schedule.get("input_failures", {}).get(gid, []),
                "surface_authority": schedule.get("surface_authority", {}).get(gid),
                "quarterbacks": {"home": home_qb, "away": away_qb},
                "football_outputs": {
                    "qb_elo": qb_output,
                    "xgboost_v2": xgb_output,
                    "expected_margin": expected_output,
                    "ridge_totals_r4": totals_output,
                },
            }
        )

    resolution_counts = Counter(
        resolution.resolution_status for resolution in features.resolutions.values()
    )
    model_counts = {
        model: dict(
            Counter(game["football_outputs"][model]["status"] for game in game_rows)
        )
        for model in MODEL_VERSIONS
    }
    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA,
        "generated_at_utc": prediction_as_of_utc,
        "prediction_as_of_utc": prediction_as_of_utc,
        "season": season,
        "week": week,
        "schedule_version": request.schedule_version,
        "football_context_version": schedule["context_version"],
        "football_context_source": schedule["context_source"],
        "football_context_missing_roof_game_ids": [],
        "xgboost_scenario_coverage": {
            "normal_games": len(fixed_xgb_ids),
            "retractable_games": len(retractable_xgb_ids),
            "scenario_covered_games": len(fixed_xgb_ids) + len(retractable_xgb_ids),
            "pending_game_ids": sorted(
                gid for gid in retractable_xgb_ids if roof_by[gid].status == "PENDING"
            ),
        },
        "completed_football_state_version": request.completed_football_state_version,
        "history_complete_through_utc": request.history_complete_through_utc,
        "qb_snapshot_version": request.qb_snapshot_version,
        "resolved_expected_qb_version": request.resolved_expected_qb_version,
        "model_versions": model_versions,
        "sleeper_source": {
            "path": str(resolver.source.audit_root),
            "snapshot_id": resolver.source.snapshot_id,
            "observed_at_utc": resolver.source.observed_at_utc,
            "freshness_state": resolver.source.freshness_state,
            "staleness_threshold_seconds": resolver.source.staleness_threshold_seconds,
        },
        "qb_resolution_counts": dict(sorted(resolution_counts.items())),
        "model_scoring_counts": {
            model: dict(sorted(counts.items()))
            for model, counts in sorted(model_counts.items())
        },
        "override_audit_count": len(features.override_audits),
        "games": game_rows,
        "guardrails": {
            "market_data_read": False,
            "odds_api_called": False,
            "methodology_changed": binary_surface,
            "tuning_performed": False,
            "current_outcomes_read": False,
            "xgboost_chronological_refit_preserved": True,
            "xgboost_frozen_category_guard_preserved": True,
            "expected_margin_chronological_refit_preserved": True,
            "ridge_r4_chronological_refit_preserved": True,
        },
    }
    if len(snapshot["games"]) != game_count:
        raise LiveScoringError(
            f"football snapshot must contain exactly {game_count} Week {week} games"
        )
    snapshot["snapshot_sha256"] = football_snapshot_hash(snapshot)
    return snapshot


def canonical_snapshot_bytes(snapshot: dict[str, Any]) -> bytes:
    return (
        json.dumps(snapshot, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")



def score_week1(
    *,
    repository_root: str | Path,
    prediction_as_of_utc: str,
    resolver: SleeperExpectedQBResolver,
    entering_state: Entering2026FootballState | None = None,
    roof_resolver: RoofResolver | None = None,
    prior_live_inputs: FeatureInputs | None = None,
) -> dict[str, Any]:
    """Backward-compatible frozen Week 1 scorer wrapper."""
    return score_week(
        repository_root=repository_root,
        prediction_as_of_utc=prediction_as_of_utc,
        resolver=resolver,
        schedule_path="data/live/2026/week1_schedule_v1.json",
        entering_state=entering_state,
        roof_resolver=roof_resolver,
        prior_live_inputs=prior_live_inputs,
    )
