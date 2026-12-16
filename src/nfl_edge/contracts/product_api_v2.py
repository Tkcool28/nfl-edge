"""Explicit V2 product envelope: typed game-local quarantine, no V1 reinterpretation."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from typing import Any

from nfl_edge.contracts.common_v1 import GAME_STATUSES as V1_GAME_STATUSES
from nfl_edge.contracts.common_v1 import (
    SLATE_STATUSES,
    ContractValidationError,
    require_enum,
    require_exact_keys,
    require_map,
    require_string,
    validate_utc_timestamp,
    validate_warnings,
)
from nfl_edge.contracts.market_qb_v1 import (
    validate_freshness,
    validate_market_board,
    validate_qb_context,
)
from nfl_edge.contracts.product_api_v1 import (
    TOP_LEVEL_REQUIRED,
    validate_headline,
)
from nfl_edge.contracts.product_api_v1 import (
    _validate_model_output as _validate_v1_model_output,
)

PRODUCT_SCHEMA_VERSION = "NFL_EDGE_PRODUCT_API_V2"
GAME_STATUSES = V1_GAME_STATUSES | {"KICKOFF_UNCERTAIN"}
MODELS = ("qb_elo", "xgboost_v2", "expected_margin", "ridge_totals_r4")
# Closed, version-owned dependency taxonomy; unrelated runtime changes cannot widen V2.
QUARANTINE_DEPENDENCIES = {
    "SURFACE_AUTHORITY_UNRESOLVED": ("surface", ("ridge_totals_r4",)),
    "ROOF_INPUT_INVALID": ("roof", ("xgboost_v2", "ridge_totals_r4")),
    "REST_INPUT_INVALID": ("rest", ("xgboost_v2", "ridge_totals_r4")),
    "KICKOFF_UNCERTAIN": ("kickoff", MODELS),
}


def _validate_model_output(value: Any, path: str, model: str) -> None:
    obj = require_map(value, path)
    if obj.get("status") != "QUARANTINED":
        _validate_v1_model_output(obj, path)
        return
    require_exact_keys(
        obj,
        {
            "status",
            "prediction",
            "support",
            "input_identity",
            "artifact_version",
            "warnings",
            "reason_codes",
            "input_dependencies",
        },
        path,
    )
    require_string(obj["input_identity"], f"{path}.input_identity")
    require_string(obj["artifact_version"], f"{path}.artifact_version")
    validate_warnings(obj["warnings"], f"{path}.warnings")
    codes = obj["reason_codes"]
    if (
        obj["prediction"] is not None
        or obj["support"] != "UNSUPPORTED"
        or not isinstance(codes, list)
        or not codes
        or any(not isinstance(code, str) or code not in QUARANTINE_DEPENDENCIES for code in codes)
    ):
        raise ContractValidationError(f"{path} invalid quarantine state")
    if (
        codes != sorted(set(codes))
        or any(model not in QUARANTINE_DEPENDENCIES[code][1] for code in codes)
        or obj["input_dependencies"] != sorted({QUARANTINE_DEPENDENCIES[code][0] for code in codes})
    ):
        raise ContractValidationError(f"{path} invalid quarantine dependencies")


def validate_game(value: Any, path: str = "game") -> None:
    obj = require_map(value, path)
    required = {
        "game_id",
        "season",
        "week",
        "home_team",
        "away_team",
        "kickoff_at_utc",
        "game_status",
        "venue",
        "neutral_site",
        "updated_at_utc",
        "quarterbacks",
        "market_board",
        "football_outputs",
        "warnings",
    }
    require_exact_keys(obj, required, path)
    game_id = require_string(obj["game_id"], f"{path}.game_id")
    if not isinstance(obj["season"], int) or isinstance(obj["season"], bool):
        raise ContractValidationError(f"{path}.season must be an integer")
    if not isinstance(obj["week"], int) or isinstance(obj["week"], bool) or obj["week"] < 1:
        raise ContractValidationError(f"{path}.week must be a positive integer")
    require_string(obj["home_team"], f"{path}.home_team")
    require_string(obj["away_team"], f"{path}.away_team")
    validate_utc_timestamp(obj["kickoff_at_utc"], f"{path}.kickoff_at_utc", nullable=True)
    validate_utc_timestamp(obj["updated_at_utc"], f"{path}.updated_at_utc")
    require_enum(obj["game_status"], GAME_STATUSES, f"{path}.game_status")
    if obj["venue"] is not None:
        require_string(obj["venue"], f"{path}.venue")
    if not isinstance(obj["neutral_site"], bool):
        raise ContractValidationError(f"{path}.neutral_site must be boolean")
    validate_warnings(obj["warnings"], f"{path}.warnings")
    qbs = require_map(obj["quarterbacks"], f"{path}.quarterbacks")
    require_exact_keys(qbs, {"home", "away"}, f"{path}.quarterbacks")
    validate_qb_context(qbs["home"], f"{path}.quarterbacks.home")
    validate_qb_context(qbs["away"], f"{path}.quarterbacks.away")
    if qbs["home"]["team"] != obj["home_team"] or qbs["away"]["team"] != obj["away_team"]:
        raise ContractValidationError(f"{path}.quarterbacks team identities must match game teams")
    validate_market_board(obj["market_board"], game_id, f"{path}.market_board")
    outputs = require_map(obj["football_outputs"], f"{path}.football_outputs")
    output_fields = {
        "prediction_as_of_utc",
        "provenance_id",
        "qb_elo",
        "xgboost_v2",
        "expected_margin",
        "ridge_totals_r4",
    }
    require_exact_keys(outputs, output_fields, f"{path}.football_outputs")
    validate_utc_timestamp(outputs["prediction_as_of_utc"], f"{path}.football_outputs.prediction_as_of_utc")
    require_string(outputs["provenance_id"], f"{path}.football_outputs.provenance_id")
    for model in ("qb_elo", "xgboost_v2", "expected_margin", "ridge_totals_r4"):
        _validate_model_output(outputs[model], f"{path}.football_outputs.{model}", model)

    if obj["kickoff_at_utc"] is None:
        if obj["game_status"] != "KICKOFF_UNCERTAIN" or any(
            outputs[model]["status"] != "QUARANTINED" or "KICKOFF_UNCERTAIN" not in outputs[model]["reason_codes"]
            for model in MODELS
        ):
            raise ContractValidationError(f"{path}: null kickoff requires all dependent models quarantined")
    elif obj["game_status"] == "KICKOFF_UNCERTAIN":
        raise ContractValidationError(f"{path}: KICKOFF_UNCERTAIN requires null kickoff")


def validate_product_snapshot(payload: Any) -> dict[str, Any]:
    obj = require_map(payload, "product")
    require_exact_keys(obj, TOP_LEVEL_REQUIRED, "product")
    if obj["schema_version"] != PRODUCT_SCHEMA_VERSION:
        raise ContractValidationError(f"product.schema_version must equal {PRODUCT_SCHEMA_VERSION}")
    require_string(obj["product_version"], "product.product_version")
    validate_utc_timestamp(obj["generated_at_utc"], "product.generated_at_utc")
    validate_utc_timestamp(obj["prediction_as_of_utc"], "product.prediction_as_of_utc")
    generated = datetime.fromisoformat(obj["generated_at_utc"][:-1] + "+00:00")
    prediction = datetime.fromisoformat(obj["prediction_as_of_utc"][:-1] + "+00:00")
    if generated < prediction:
        raise ContractValidationError("product.generated_at_utc cannot precede prediction_as_of_utc")
    if not isinstance(obj["season"], int) or isinstance(obj["season"], bool):
        raise ContractValidationError("product.season must be an integer")
    if not isinstance(obj["week"], int) or isinstance(obj["week"], bool) or obj["week"] < 1:
        raise ContractValidationError("product.week must be a positive integer")
    require_enum(obj["slate_status"], SLATE_STATUSES, "product.slate_status")
    for field in ("football_data_version", "qb_snapshot_version", "market_snapshot_version"):
        require_string(obj[field], f"product.{field}")
    for field in ("model_versions", "evaluator_versions", "selector_versions"):
        versions = require_map(obj[field], f"product.{field}")
        if not versions:
            raise ContractValidationError(f"product.{field} must not be empty")
        for key, version in versions.items():
            require_string(str(key), f"product.{field}.key")
            require_string(version, f"product.{field}.{key}")
    validate_freshness(obj["freshness"], "product.freshness")
    if not isinstance(obj["stale"], bool):
        raise ContractValidationError("product.stale must be boolean")
    if obj["stale"] != (obj["freshness"]["state"] == "STALE"):
        raise ContractValidationError("product.stale must agree with product.freshness.state")
    validate_warnings(obj["warnings"], "product.warnings")
    headlines = require_map(obj["headlines"], "product.headlines")
    require_exact_keys(headlines, {"hit_rate", "balanced", "value"}, "product.headlines")
    for key, lane in (("hit_rate", "HIT_RATE"), ("balanced", "BALANCED"), ("value", "VALUE")):
        validate_headline(headlines[key], f"product.headlines.{key}")
        if headlines[key]["lane"] != lane:
            raise ContractValidationError(f"product.headlines.{key}.lane must equal {lane}")
    if not isinstance(obj["games"], list):
        raise ContractValidationError("product.games must be an array")
    seen: set[str] = set()
    for index, game in enumerate(obj["games"]):
        validate_game(game, f"product.games[{index}]")
        if game["game_id"] in seen:
            raise ContractValidationError(f"product.games[{index}].game_id is duplicated")
        seen.add(str(game["game_id"]))
    return deepcopy(dict(obj))
