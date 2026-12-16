"""Native mixed-slate publication and causal selector evidence regression."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from nfl_edge.backend.publication import ProductStore
from nfl_edge.live.input_isolation_2026 import MODELS, failure, quarantine_output
from nfl_edge.live.product_2026 import build_product_snapshot
from nfl_edge.live.product_state_2026 import (
    Entering2026ProductStateError,
    _final_pregame_selector_rows,
    advance_live_value_state,
    load_entering_2026_product_state,
)
from nfl_edge.live.scorer_2026 import football_snapshot_hash
from nfl_edge.prospective.runtime_v1 import capture_published_product
from nfl_edge.recommendation.final_selectors_v1 import ValueSelectorState
from tests.live.test_live_product_2026 import _football_snapshot

ROOT = Path(__file__).resolve().parents[2]


def _native(*, all_null=False):
    schedule = json.loads((ROOT / "data/live/2026/week1_schedule_v1.json").read_text())
    schedule["week"] = 2
    for game in schedule["games"]:
        game["week"] = 2
        game["game_id"] = game["game_id"].replace("2026_01_", "2026_02_")
    football = _football_snapshot(schedule)
    # Controlled fixture prices create a genuine native spread Value frontier;
    # do not manufacture evaluator rows or training observations.
    from nfl_edge.live.markets_2026 import normalize_market_snapshot
    from tests.live.odds_api_week1_fixture import build_synthetic_week1_response

    events = build_synthetic_week1_response(schedule, observed_at_utc="2026-09-03T18:00:00Z")
    for event in events:
        for book in event["bookmakers"]:
            if book["key"] == "pinnacle":
                continue
            for market_row in book["markets"]:
                if market_row["key"] == "spreads":
                    for outcome in market_row["outcomes"]:
                        outcome["price"] = 110
    raw = (json.dumps(events, sort_keys=True, separators=(",", ":")) + "\n").encode()
    market = normalize_market_snapshot(
        schedule=schedule,
        events=events,
        acquired_at_utc="2026-09-03T18:00:00Z",
        response_sha256=hashlib.sha256(raw).hexdigest(),
        credits_consumed=0,
        credits_remaining=None,
    )
    state = load_entering_2026_product_state(ROOT / "data/live/2026/entering_product_state_v1.json")
    baseline, baseline_proof = build_product_snapshot(
        root=ROOT, football_snapshot=football, market_snapshot=market, decision_state=state
    )
    affected = football["games"] if all_null else football["games"][1:2]
    unknown = {g["game_id"] for g in affected}
    for game in affected:
        game["kickoff_at_utc"] = None
        for model in MODELS:
            game["football_outputs"][model] = quarantine_output(
                game["football_outputs"][model],
                [failure("KICKOFF_UNCERTAIN", detail="unconfirmed start", source_value=None)],
            )
    football["snapshot_sha256"] = football_snapshot_hash(football)
    product, proof = build_product_snapshot(
        root=ROOT, football_snapshot=football, market_snapshot=market, decision_state=state
    )
    return baseline, baseline_proof, product, proof, unknown


def _save(root, name, proof):
    run = root / name
    (run / "product").mkdir(parents=True)
    (run / "run-status.json").write_text(json.dumps({"outcome": "SUCCESS", "execution_mode": "NATIVE"}))
    (run / "product/deterministic-proof.json").write_text(json.dumps(proof))


@pytest.mark.parametrize("all_null", [False, True])
def test_native_publish_capture_nullable_boundary_and_digest(tmp_path, all_null):
    _, _, product, proof, unknown = _native(all_null=all_null)
    store = ProductStore(tmp_path / "published")
    store.publish(product)
    current = store.load_latest(required=True)
    assert current == product
    assert {g["game_id"] for g in current["games"] if g["kickoff_at_utc"] is None} == unknown
    assert all(g["game_status"] == "KICKOFF_UNCERTAIN" for g in current["games"] if g["game_id"] in unknown)
    first = capture_published_product(
        current, runtime_root=tmp_path / "runtime", published_at_utc="2026-09-03T18:01:00Z"
    )
    path = Path(first["runtime_path"])
    before = path.read_bytes()
    evidence = json.loads(before)
    from jsonschema import Draft202012Validator

    Draft202012Validator(
        json.loads((ROOT / "schemas/NFL_EDGE_PROSPECTIVE_CARD_PUBLICATION_V1.schema.json").read_text())
    ).validate(evidence)
    assert evidence["creation_provenance"]["kickoff_boundary_status"] == "INCOMPLETE_KICKOFF_UNCERTAIN"
    assert evidence["creation_provenance"]["unknown_kickoff_game_ids"] == sorted(unknown)
    assert evidence["source_week_last_kickoff_at_utc"] is None
    assert (
        evidence["source_product_sha256"]
        == hashlib.sha256((json.dumps(current, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()).hexdigest()
    )
    for lane, headline in product["headlines"].items():
        assert evidence["lanes"][lane]["canonical_headline"] == headline
        assert headline["game_id"] not in unknown
    second = capture_published_product(
        current, runtime_root=tmp_path / "runtime", published_at_utc="2026-09-03T18:02:00Z"
    )
    assert second["status"] == "DEDUPLICATED"
    assert path.read_bytes() == before
    assert {g["game_id"] for g in proof["selector_evidence"]["games"] if g["kickoff_at_utc"] is None} == unknown


@pytest.mark.parametrize("unknown_first", [True, False])
def test_native_nullable_proof_preserves_healthy_coverage_and_state(tmp_path, unknown_first):
    baseline, original, product, proof, unknown = _native()
    games = proof["selector_evidence"]["games"]
    games.sort(key=lambda g: (g["game_id"] not in unknown) == unknown_first)
    # Earlier fully known native proof supplies the unknown game's real pregame
    # coverage; the later unknown proof must not replace it or erase healthy rows.
    original["selector_evidence"]["captured_at_utc"] = "2026-09-03T17:54:00Z"
    _save(tmp_path, "known", original)
    _save(tmp_path, "mixed", proof)
    required = {g["game_id"] for g in product["games"]}
    selected = {}
    rows = _final_pregame_selector_rows(run_root=tmp_path, week=2, required_game_ids=required, selected_runs=selected)
    assert selected == {gid: "known" if gid in unknown else "mixed" for gid in required}
    assert all(row["game_id"] in required for row in rows)
    settled = SimpleNamespace(
        through_week=2,
        games=pl.DataFrame([{"game_id": g["game_id"], "home_score": 24, "away_score": 17} for g in baseline["games"]]),
    )
    actual = advance_live_value_state(entering=ValueSelectorState(), evidence=settled, run_root=tmp_path)
    known_only = tmp_path / "control"
    _save(known_only, "known", original)
    expected = advance_live_value_state(entering=ValueSelectorState(), evidence=settled, run_root=known_only)
    assert actual == expected
    assert len(actual.spread_observations) == 1
    assert actual.spread_observations[0].realized_edge != 0
    # Without independently known pregame evidence the complete-state guard stays closed.
    (tmp_path / "known/run-status.json").unlink()
    with pytest.raises(Entering2026ProductStateError, match=next(iter(unknown))):
        _final_pregame_selector_rows(run_root=tmp_path, week=2, required_game_ids=required)


@pytest.mark.parametrize("bad", [None, "not-a-timestamp", "duplicate"])
def test_corrupt_native_proof_never_contributes_partial_healthy_board(tmp_path, bad):
    _, _, product, proof, unknown = _native()
    games = proof["selector_evidence"]["games"]
    # Put corruption last: no prefix of this proof may leak into accepted coverage.
    target = next(g for g in games if g["game_id"] in unknown)
    games.remove(target)
    games.append(target)
    if bad == "duplicate":
        games.append(deepcopy(games[0]))
    else:
        target["kickoff_at_utc"] = bad
        target.pop("kickoff_exclusion_reason", None)
    _save(tmp_path, "corrupt", proof)
    healthy = {g["game_id"] for g in product["games"]} - unknown
    with pytest.raises(Entering2026ProductStateError, match="missing successful"):
        _final_pregame_selector_rows(run_root=tmp_path, week=2, required_game_ids=healthy)


def test_incomplete_latest_capture_does_not_finalize_using_older_known_boundary(tmp_path):
    from nfl_edge.prospective.persistence_v1 import finalize_ready_weeks

    baseline, _, product, _, _ = _native()
    runtime = tmp_path / "prospective/cards"
    capture_published_product(baseline, runtime_root=runtime, published_at_utc="2026-09-03T18:00:00Z")
    capture_published_product(product, runtime_root=runtime, published_at_utc="2026-09-03T18:01:00Z")
    result = finalize_ready_weeks(evidence_root=tmp_path, as_of_utc="2026-09-30T00:00:00Z")
    assert result["weeks_finalized"] == []
    assert result["weeks_pending"][0]["reason"] == "INCOMPLETE_KICKOFF_UNCERTAIN"
    assert not (runtime / "2026/week-02/official.json").exists()


@pytest.mark.parametrize("market", ["MONEYLINE", "SPREAD", "TOTAL"])
def test_native_published_null_game_http_evaluator_denies_forged_outputs(tmp_path, monkeypatch, market):
    monkeypatch.setenv("NFL_EDGE_DB_PATH", str(tmp_path / "import.sqlite3"))
    monkeypatch.setenv("NFL_EDGE_PRODUCT_DIR", str(tmp_path / "import-product"))
    from tests.backend.test_backend_v1 import _client

    baseline, _, product, _, unknown = _native()
    client, settings = _client(tmp_path, product)
    served = client.get("/api/v1/product/latest")
    assert served.status_code == 200
    assert ProductStore(settings.product_dir).load_latest(required=True) == product
    game = next(g for g in product["games"] if g["game_id"] in unknown)
    request = dict(
        game_id=game["game_id"],
        market_type=market,
        book="DRAFTKINGS",
        selection="OVER" if market == "TOTAL" else game["home_team"],
        price=-110,
        line=None if market == "MONEYLINE" else 44.5 if market == "TOTAL" else -2.5,
    )
    response = client.post("/api/v1/evaluate-offer", json=request)
    assert response.status_code == 200, response.text
    result = response.json()["evaluation"]
    assert result["supported"] is False
    assert result["verdict"] == "UNSUPPORTED"
    assert result["recommended_units"] == 0
    forged = client.post(
        "/api/v1/evaluate-offer",
        json={
            **request,
            "prediction": 100,
            "football_outputs": next(g for g in baseline["games"] if g["game_id"] in unknown)["football_outputs"],
        },
    )
    assert forged.status_code in {400, 422} or (
        forged.status_code == 200 and not forged.json()["evaluation"]["supported"]
    )


def test_all_null_native_proof_cannot_certify_coverage_or_advance(tmp_path):
    _, _, product, proof, unknown = _native(all_null=True)
    _save(tmp_path, "unknown", proof)
    assert all(
        g["kickoff_at_utc"] is None and g["kickoff_exclusion_reason"] == "KICKOFF_UNCERTAIN"
        for g in proof["selector_evidence"]["games"]
    )
    with pytest.raises(Entering2026ProductStateError, match="missing successful"):
        _final_pregame_selector_rows(run_root=tmp_path, week=2, required_game_ids=unknown)
    settled = SimpleNamespace(
        through_week=2,
        games=pl.DataFrame([{"game_id": g["game_id"], "home_score": 24, "away_score": 17} for g in product["games"]]),
    )
    with pytest.raises(Entering2026ProductStateError, match="missing successful"):
        advance_live_value_state(entering=ValueSelectorState(), evidence=settled, run_root=tmp_path)


def test_nonactionable_reference_to_unknown_kickoff_retains_json_null(tmp_path):
    _, _, product, _, unknown = _native()
    game = next(g for g in product["games"] if g["game_id"] in unknown)
    headline = product["headlines"]["hit_rate"]
    headline.update(
        state="UNSUPPORTED",
        game_id=game["game_id"],
        matchup={"home_team": game["home_team"], "away_team": game["away_team"]},
        market="MONEYLINE",
        selection=game["home_team"],
        recommended_units=0,
    )
    capture = capture_published_product(product, runtime_root=tmp_path, published_at_utc="2026-09-03T18:01:00Z")
    row = json.loads(Path(capture["runtime_path"]).read_text())["lanes"]["hit_rate"]
    assert row["kickoff_at_utc"] is None
    assert row["state"] == "UNSUPPORTED" and row["recommended_units"] == 0


def test_actionable_headline_for_unknown_time_is_rejected(tmp_path):
    _, _, product, _, unknown = _native()
    game = next(g for g in product["games"] if g["game_id"] in unknown)
    product["headlines"]["hit_rate"].update(
        state="BET",
        game_id=game["game_id"],
        matchup={"home_team": game["home_team"], "away_team": game["away_team"]},
        market="MONEYLINE",
        selection=game["home_team"],
        book="DRAFTKINGS",
        american_odds=-110,
        recommended_units=1,
    )
    with pytest.raises(ValueError):
        capture_published_product(product, runtime_root=tmp_path, published_at_utc="2026-09-03T18:01:00Z")
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("defect", ["untyped_null", "malformed_known", "duplicate"])
def test_invalid_source_product_fails_before_any_capture(tmp_path, defect):
    baseline, _, _, _, _ = _native()
    if defect == "untyped_null":
        baseline["games"][1]["kickoff_at_utc"] = None
    elif defect == "malformed_known":
        baseline["games"][1]["kickoff_at_utc"] = "not-a-timestamp"
    else:
        baseline["games"].append(deepcopy(baseline["games"][0]))
    with pytest.raises(ValueError):
        capture_published_product(baseline, runtime_root=tmp_path, published_at_utc="2026-09-03T18:01:00Z")
    assert not list(tmp_path.rglob("*.json"))


def test_later_known_timestamp_does_not_retroactively_certify_unknown_proof(tmp_path):
    _, known, product, unknown_proof, unknown = _native()
    _save(tmp_path, "unknown", unknown_proof)
    # Once actual kickoff is known, only independently pre-kickoff known-time
    # evidence may cover that game. A later (post-kickoff) recovery cannot.
    known["selector_evidence"]["captured_at_utc"] = "2026-09-30T00:00:00Z"
    _save(tmp_path, "recovered-too-late", known)
    with pytest.raises(Entering2026ProductStateError, match=next(iter(unknown))):
        _final_pregame_selector_rows(
            run_root=tmp_path, week=2, required_game_ids={g["game_id"] for g in product["games"]}
        )


def test_recovered_schedule_does_not_parse_prior_nonactionable_null_lane_as_time(tmp_path):
    from nfl_edge.prospective.runtime_v1 import require_prospective_kickoff_compatibility

    _, _, product, _, unknown = _native()
    game = next(g for g in product["games"] if g["game_id"] in unknown)
    product["headlines"]["hit_rate"].update(
        state="UNSUPPORTED",
        game_id=game["game_id"],
        recommended_units=0,
        market="MONEYLINE",
        selection=game["home_team"],
        matchup={"home_team": game["home_team"], "away_team": game["away_team"]},
    )
    capture = capture_published_product(product, runtime_root=tmp_path, published_at_utc="2026-09-03T18:01:00Z")
    path = Path(capture["runtime_path"])
    prior = path.read_bytes()
    baseline, _, _, _, _ = _native()
    recovered = {
        "season": 2026,
        "week": 2,
        "games": [{"game_id": g["game_id"], "scheduled_start_utc": g["kickoff_at_utc"]} for g in baseline["games"]],
    }
    require_prospective_kickoff_compatibility(recovered, runtime_root=tmp_path)
    assert path.read_bytes() == prior
    # A null without the typed capture diagnostic is corruption, not quarantine.
    corrupt = json.loads(prior)
    corrupt["creation_provenance"].pop("unknown_kickoff_game_ids")
    path.write_text(json.dumps(corrupt))
    with pytest.raises(ValueError):
        require_prospective_kickoff_compatibility(recovered, runtime_root=tmp_path)
