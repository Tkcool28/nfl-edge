"""Closed taxonomy of identifiable live input failures, never exception catch-all."""

from __future__ import annotations

MODELS = ("expected_margin", "qb_elo", "xgboost_v2", "ridge_totals_r4")
# Current frozen models: surface is consumed only by totals; rest by XGB/totals.
DEPENDENCIES = {
    "SURFACE_AUTHORITY_UNRESOLVED": ("surface", ("ridge_totals_r4",)),
    "ROOF_INPUT_INVALID": ("roof", ("xgboost_v2", "ridge_totals_r4")),
    "REST_INPUT_INVALID": ("rest", ("xgboost_v2", "ridge_totals_r4")),
    "KICKOFF_UNCERTAIN": ("kickoff", MODELS),
}


def failure(code, *, detail, source_value):
    return {"reason_code": code, "detail": str(detail), "source_value": source_value}


def model_failures(schedule, game_id, model):
    return [
        row
        for row in schedule.get("input_failures", {}).get(game_id, [])
        if model in DEPENDENCIES[row["reason_code"]][1]
    ]


def validate_failures(payload, game_ids):
    failures = payload.get("input_failures", {})
    if not isinstance(failures, dict) or not set(failures) <= game_ids:
        raise ValueError("input failure identity/coverage drift")
    for rows in failures.values():
        if not isinstance(rows, list) or not rows:
            raise ValueError("input failures must be nonempty lists")
        codes = []
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row) != {"reason_code", "detail", "source_value"}
                or row["reason_code"] not in DEPENDENCIES
                or not isinstance(row["detail"], str)
            ):
                raise ValueError("input failure schema drift")
            codes.append(row["reason_code"])
        if len(codes) != len(set(codes)):
            raise ValueError("duplicate input failure reason")


def quarantine_output(output, failures):
    """Erase predictions AND roof scenarios; no stale/scenario fallback survives."""
    if not failures:
        return output
    return {
        "status": "QUARANTINED",
        "prediction": None,
        "support": "UNSUPPORTED",
        "input_identity": output["input_identity"],
        "artifact_version": output["artifact_version"],
        "warnings": [f"INPUT_QUARANTINED:{row['reason_code']}: {row['detail']}" for row in failures],
        "reason_codes": sorted(row["reason_code"] for row in failures),
        "input_dependencies": sorted({DEPENDENCIES[row["reason_code"]][0] for row in failures}),
    }
