#!/usr/bin/env python3
"""Reproduce frozen Arm B and emit a portable reference fit and manifest."""
from __future__ import annotations

import argparse
import hashlib
import json
from importlib.metadata import version
from pathlib import Path

import polars as pl

from nfl_edge.backtest.totals_bake_off import (
    EXACT_90_COLUMNS,
    _pandas_predictors,
    _validated_block_frames,
    configure_serial_execution,
    scoring_blocks_from_prepared,
)
from nfl_edge.backtest.totals_walk_forward import run_totals_walk_forward
from nfl_edge.live.binary_totals_v1 import (
    BINARY_TOTALS_VERSION,
    HISTORICAL_SURFACE_CLASSES,
    binary_totals_predictors,
    fit_binary_totals,
)

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "reports/task05d"
INPUTS = {
    "modeling_table": "data/derived/totals_v1_modeling_table_2018_2024.parquet",
    "weekly_availability": "data/derived/features_v1/weekly_availability_2018_2024.parquet",
}


def write_json(path, payload):
    path.write_text(json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New reference output directory")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("--output must be new")

    configure_serial_execution()
    import numpy as np
    from threadpoolctl import threadpool_limits

    frozen = json.loads((REFERENCE / "task05d_ridge_run_manifest.json").read_text())
    hashes = {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in INPUTS.values()}
    for name, path in INPUTS.items():
        if hashes[path] != frozen["inputs"][name]["byte_sha256"]:
            raise ValueError(f"Task05D input checksum drift: {path}")
    table, availability = (pl.read_parquet(ROOT / path) for path in INPUTS.values())
    if sorted(table["season"].unique()) != list(range(2018, 2025)):
        raise ValueError("Only Task05D development seasons may enter this run")
    blocks = scoring_blocks_from_prepared(run_totals_walk_forward(table, availability))
    if [str(b.target_block.block_id) for b in blocks] != frozen["scoring_universe"]["block_ids"]:
        raise ValueError("Task05D block identity drift")
    # Committed, compact result table extracted unchanged from PR #155's full paired ledger.
    ledger = pl.read_csv(Path(__file__).resolve().parents[1] / "reports/binary_surface_v1/arm_b_reference.csv")
    predictions = []
    with threadpool_limits(limits=1):
        for block in blocks:
            training, scoring, target, observed, _ = _validated_block_frames(block, "ridge")
            model = fit_binary_totals(training, target)
            forecast = model.predict(binary_totals_predictors(scoring)).tolist()
            predictions.extend(zip(block.prediction_rows["game_id"], observed, forecast, strict=True))
        complete = _pandas_predictors(table.select(EXACT_90_COLUMNS), "ridge")
        fit = fit_binary_totals(complete, table["target_total_points"].to_list())

    paired = pl.DataFrame(predictions, schema=["game_id", "actual", "prediction"], orient="row").join(
        ledger, on="game_id", how="inner", validate="1:1"
    )
    if len(predictions) != 1864 or paired.height != 1864 or not paired.select(
        (pl.col("actual") == pl.col("observed")).all()
    ).item():
        raise ValueError("Frozen research scoring identity/target drift")
    maximum = paired.select((pl.col("prediction") - pl.col("B")).abs().max()).item()
    if not np.isfinite(maximum) or maximum > 1e-7:
        raise ValueError(f"Arm B reproduction differs by {maximum:.12g} points")
    error = paired["prediction"].to_numpy() - paired["actual"].to_numpy()
    shift_p95 = float(np.quantile((paired["prediction"] - paired["A"]).abs().to_numpy(), .95))

    def portable_reference(fit):
        transformer = fit["features"]
        numeric = transformer.named_transformers_["numeric"]
        categorical = transformer.named_transformers_["categorical"]
        model = fit["model"]
        return {
            "model_version": BINARY_TOTALS_VERSION,
            "encoded_columns": transformer.get_feature_names_out().tolist(),
            "numeric_medians": numeric["impute"].statistics_.tolist(),
            "numeric_means": numeric["scale"].mean_.tolist(),
            "numeric_scales": numeric["scale"].scale_.tolist(),
            "categorical_modes": categorical["impute"].statistics_.tolist(),
            "encoder_categories": [x.tolist() for x in categorical["one_hot"].categories_],
            "coefficients": model.coef_.tolist(), "intercept": float(model.intercept_),
        }

    args.output.mkdir()
    artifact = portable_reference(fit)
    artifact_sha = write_json(args.output / "reference_fit.json", artifact)
    write_json(args.output / "model_manifest.json", {
        "model_version": BINARY_TOTALS_VERSION,
        "feature_columns": list(EXACT_90_COLUMNS),
        "categorical_features": ["roof_category", "surface_category"],
        "surface_category_mapping": HISTORICAL_SURFACE_CLASSES,
        "unclassified_encoder_category": "unknown",
        "historical_surface_missing_flag": "preserved verbatim",
        "estimator": {"family": "ridge", "alpha": 100, "fit_intercept": True},
        "training_policy": "Task05D chronological expanding eligible history, uniform weights, 64-row floor",
        "training_input_sha256": hashes,
        "reference_fit_rows": table.height,
        "reference_artifact_sha256": artifact_sha,
        "reference_artifact_role": "full development reference only; live uses strictly prior block refits",
        "encoder_categories": artifact["encoder_categories"],
        "reproduction": {
            "rows": paired.height, "blocks": len(blocks), "largest_deviation_from_arm_b": maximum,
            "mae": float(np.abs(error).mean()), "rmse": float(np.sqrt(np.mean(error ** 2))),
            "p95_shift_vs_subtype": shift_p95, "prior_research_classification": "INCONCLUSIVE",
            "reference_ledger_sha256": hashlib.sha256(
                (ROOT / "reports/binary_surface_v1/arm_b_reference.csv").read_bytes()).hexdigest(),
        },
        "packages": {name: version(name) for name in ("numpy", "pandas", "polars", "pyarrow", "scikit-learn", "scipy")},
    })
    print(json.dumps({"reference_artifact_sha256": artifact_sha, "max_arm_b_prediction_difference": maximum}))


if __name__ == "__main__":
    main()
