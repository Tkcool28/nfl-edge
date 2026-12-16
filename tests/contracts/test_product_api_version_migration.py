"""V1 byte/semantic freeze and explicitly versioned quarantine migration."""

import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from nfl_edge.backend.publication import ProductStore
from nfl_edge.contracts.common_v1 import ContractValidationError
from nfl_edge.contracts.live_product_v1 import validate_product_snapshot
from nfl_edge.contracts.product_api_v1 import validate_product_snapshot as validate_v1

ROOT = Path(__file__).resolve().parents[2]
BASE = "3bbdbe9a94d258b47e085b1ffc20ca4e9bb18515"
MODELS = ("qb_elo", "xgboost_v2", "expected_margin", "ridge_totals_r4")


def product(version="V1", quarantine=False):
    payload = json.loads((ROOT / "fixtures/contracts/nfl_edge_product_api_v1_week1_mock.json").read_text())
    payload["schema_version"] = f"NFL_EDGE_PRODUCT_API_{version}"
    if quarantine:
        game = payload["games"][0]
        game["kickoff_at_utc"] = None
        game["game_status"] = "KICKOFF_UNCERTAIN"
        for model in MODELS:
            old = game["football_outputs"][model]
            game["football_outputs"][model] = {
                "status": "QUARANTINED",
                "prediction": None,
                "support": "UNSUPPORTED",
                "input_identity": old["input_identity"],
                "artifact_version": old["artifact_version"],
                "warnings": ["INPUT_QUARANTINED:KICKOFF_UNCERTAIN"],
                "reason_codes": ["KICKOFF_UNCERTAIN"],
                "input_dependencies": ["kickoff"],
            }
    return payload


@pytest.mark.parametrize(
    "path",
    [
        "src/nfl_edge/contracts/product_api_v1.py",
        "schemas/NFL_EDGE_PRODUCT_API_V1.schema.json",
        "src/nfl_edge/contracts/common_v1.py",
    ],
)
def test_v1_frozen_bytes(path):
    frozen = subprocess.check_output(["git", "show", f"{BASE}:{path}"], cwd=ROOT)
    assert (ROOT / path).read_bytes() == frozen


@pytest.mark.parametrize("quarantine_only", [False, True])
def test_v1_rejects_new_semantics_even_through_shared_imports(quarantine_only):
    payload = product(quarantine=True)
    if quarantine_only:
        payload["games"][0]["kickoff_at_utc"] = "2026-09-10T20:00:00Z"
        payload["games"][0]["game_status"] = "PREGAME"
    with pytest.raises(ContractValidationError):
        validate_v1(payload)
    with pytest.raises(ContractValidationError):
        validate_product_snapshot(payload)
    schema = json.loads((ROOT / "schemas/NFL_EDGE_PRODUCT_API_V1.schema.json").read_text())
    assert not Draft202012Validator(schema).is_valid(payload)


@pytest.mark.parametrize("version,quarantine", [("V1", False), ("V2", False), ("V2", True)])
def test_dispatch_schema_and_atomic_store_round_trip(tmp_path, version, quarantine):
    payload = product(version, quarantine)
    assert validate_product_snapshot(payload) == payload
    schema = json.loads((ROOT / f"schemas/NFL_EDGE_PRODUCT_API_{version}.schema.json").read_text())
    Draft202012Validator(schema).validate(payload)
    store = ProductStore(tmp_path)
    store.publish(payload)
    assert ProductStore(tmp_path).load_latest(required=True) == payload


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown_time",
        "missing_model",
        "available_model",
        "bad_reason",
        "bad_dependency",
        "untyped",
        "unknown_version",
    ],
)
def test_v2_rejects_untyped_or_incomplete_quarantine(mutation):
    payload = product("V2", True)
    game = payload["games"][0]
    output = game["football_outputs"]["qb_elo"]
    if mutation == "unknown_time":
        game["kickoff_at_utc"] = "Unknown"
    elif mutation == "missing_model":
        del game["football_outputs"]["qb_elo"]
    elif mutation == "available_model":
        game["football_outputs"]["qb_elo"] = product()["games"][0]["football_outputs"]["qb_elo"]
    elif mutation == "bad_reason":
        output["reason_codes"] = ["UNKNOWN"]
    elif mutation == "bad_dependency":
        output["input_dependencies"] = ["roof"]
    elif mutation == "untyped":
        output["reason_codes"] = "KICKOFF_UNCERTAIN"
    else:
        payload["schema_version"] = "NFL_EDGE_PRODUCT_API_V999"
    with pytest.raises(ContractValidationError):
        validate_product_snapshot(payload)
    schema = json.loads((ROOT / "schemas/NFL_EDGE_PRODUCT_API_V2.schema.json").read_text())
    assert not Draft202012Validator(schema).is_valid(payload)


def test_backend_evaluator_healthy_v1_v2_parity():
    from nfl_edge.backend.exact_offer import ExactOfferEngine

    engine = ExactOfferEngine(ROOT / "data/live/2026/entering_product_state_v1.json")
    old = product()
    game = old["games"][0]
    request = {
        "game_id": game["game_id"],
        "market_type": "MONEYLINE",
        "selection": game["home_team"],
        "book": "DRAFTKINGS",
        "line": None,
        "price": -110,
    }
    assert engine.evaluate(validate_product_snapshot(old), request) == engine.evaluate(
        validate_product_snapshot(product("V2")), request
    )


def test_live_producer_explicit_v2_identity():
    from nfl_edge.live.product_2026 import PRODUCT_VERSION, product_version_for_week

    assert PRODUCT_VERSION == "live-2026-week1-product-v2"
    assert product_version_for_week(2026, 2) == "live-2026-week2-product-v2"


def test_publication_version_transition_preserves_last_good(tmp_path):
    store = ProductStore(tmp_path)
    old = product()
    store.publish(old)
    new = product("V2", True)
    new["product_version"] += "-quarantine-v2"
    store.publish(new)
    assert ProductStore(tmp_path).load_latest(required=True) == new
    bad = deepcopy(new)
    bad["schema_version"] = "NFL_EDGE_PRODUCT_API_V1"
    with pytest.raises(ContractValidationError):
        store.publish(bad)
    assert ProductStore(tmp_path).load_latest(required=True) == new
