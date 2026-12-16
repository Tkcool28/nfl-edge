from copy import deepcopy
from pathlib import Path

import pytest

from nfl_edge.live.schedule_2026 import LiveScheduleError, validate_schedule
from nfl_edge.live.schedule_materializer_2026 import ScheduleMaterializationError, build_week_schedule
from nfl_edge.live.surface_authority_2026 import SurfaceAuthorityError, SurfaceGameInputError
from tests.live.test_schedule_materializer_2026 import _row

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **kw: pytest.fail("network forbidden"))


def test_active_surface_failure_is_local_but_historical_default_stays_strict():
    row = _row()

    def resolve(row, gid):
        raise SurfaceGameInputError("configuration conflict")

    kwargs = dict(season=2026, week=2, observed_at_utc="2026-09-15T21:00:00Z", resolve_binary_surface=resolve)
    with pytest.raises(ScheduleMaterializationError):
        build_week_schedule([row], **kwargs)
    schedule = build_week_schedule([row], isolate_game_inputs=True, **kwargs)
    assert schedule["games"][0]["surface"] is None
    assert schedule["surface_authority"] == {}
    assert schedule["input_failures"]["2026_02_SF_LAR"][0]["reason_code"] == "SURFACE_AUTHORITY_UNRESOLVED"
    validate_schedule(schedule)
    duplicate = deepcopy(schedule)
    duplicate["games"] *= 2
    with pytest.raises(LiveScheduleError, match="duplicate"):
        validate_schedule(duplicate)


def test_real_authority_mixed_slate_keeps_healthy_decision_and_source_identity():
    from nfl_edge.live.surface_authority_2026 import SurfaceAuthority
    from tests.live.test_binary_surface_authority_2026 import registry_row

    authority = SurfaceAuthority()
    gids = [gid for gid in authority.games if gid.startswith("2026_01_")][:2]
    rows = [
        dict(registry_row(gid, authority.games[gid]), gametime="13:00", away_rest="7", home_rest="7", roof="outdoors")
        for gid in gids
    ]
    rows[0]["nfl_playing_configuration"] = "unverified temporary field"
    observed = "2026-11-28T18:00:00Z"
    schedule = build_week_schedule(
        rows,
        season=2026,
        week=1,
        observed_at_utc=observed,
        resolve_binary_surface=lambda row, gid: authority.resolve(row, gid, observed),
        isolate_game_inputs=True,
    )
    assert set(schedule["input_failures"]) == {gids[0]}
    assert set(schedule["surface_authority"]) == {gids[1]}
    assert schedule["surface_authority"][gids[1]]["identity"]["game_id"] == gids[1]
    assert {g["game_id"] for g in schedule["games"]} == set(gids)


def test_unknown_site_is_global_identity_not_surface_only():
    from nfl_edge.live.surface_authority_2026 import SurfaceAuthority
    from tests.live.test_binary_surface_authority_2026 import registry_row

    authority = SurfaceAuthority()
    gids = [gid for gid in authority.games if gid.startswith("2026_01_")][:2]
    rows = [
        dict(registry_row(gid, authority.games[gid]), gametime="13:00", away_rest="7", home_rest="7", roof="outdoors")
        for gid in gids
    ]
    rows[0]["location"] = "unknown"
    observed = "2026-11-28T18:00:00Z"
    with pytest.raises(ScheduleMaterializationError, match="unknown site configuration") as exc:
        build_week_schedule(
            rows,
            season=2026,
            week=1,
            observed_at_utc=observed,
            resolve_binary_surface=lambda row, gid: authority.resolve(row, gid, observed),
            isolate_game_inputs=True,
        )
    assert not isinstance(exc.value, SurfaceGameInputError)


@pytest.mark.parametrize("field,bad", [("gametime", ""), ("gametime", "bad"), ("gameday", "bad")])
def test_source_kickoff_null_is_local_with_trusted_week(field, bad):
    from nfl_edge.live.schedule_materializer_2026 import choose_active_schedule

    healthy = _row(away_team="KC", home_team="DEN")
    broken = _row()
    broken[field] = bad
    result = choose_active_schedule(
        [broken, healthy], season=2026, active_as_of_utc="2026-09-16T00:00:00Z", observed_at_utc="2026-09-15T21:00:00Z"
    )
    by = {g["game_id"]: g for g in result["games"]}
    assert by["2026_02_SF_LAR"]["scheduled_start_utc"] is None
    assert by["2026_02_KC_DEN"]["scheduled_start_utc"] is not None
    assert result["input_failures"]["2026_02_SF_LAR"][0]["reason_code"] == "KICKOFF_UNCERTAIN"
    with pytest.raises(ScheduleMaterializationError):
        build_week_schedule([broken, healthy], season=2026, week=2, observed_at_utc="2026-09-15T21:00:00Z")


def test_unknown_roof_is_game_local_and_null_in_active_materialization():
    row = _row()
    row["roof"] = "unknown-position"
    payload = build_week_schedule(
        [row], season=2026, week=2, observed_at_utc="2026-09-15T21:00:00Z", isolate_game_inputs=True
    )
    game = payload["games"][0]
    assert game["roof_type"] is None and game["roof_structure"] is None
    assert payload["input_failures"][game["game_id"]][0]["reason_code"] == "ROOF_INPUT_INVALID"


def test_degraded_active_schedule_never_becomes_historical_evidence(tmp_path, monkeypatch):
    import json

    from nfl_edge.live import evidence_2026 as ev
    from tests.live.test_historical_surface_recovery_2026 import rows

    class Authority:
        def resolve(self, row, game_id, observed, **kw):
            raise SurfaceGameInputError("fixture venue conflict")

    monkeypatch.setattr(ev, "_now", lambda: "2026-09-10T16:00:00Z")
    for _ in range(2):
        result = ev.materialize_settled_evidence(
            output_dir=tmp_path,
            schedule_rows=rows()[:1],
            active_as_of_utc="2026-09-10T16:00:00Z",
            verify_historical_kickoffs=False,
            surface_authority=Authority(),
        )
        assert result.manifest["schedule_checkpoints"] == {}
        active = json.loads((tmp_path / "week1_schedule_v1.json").read_text())
        assert active["games"][0]["surface"] is None
    with pytest.raises(ev.SettledEvidenceError, match="HISTORICAL_SCHEDULE_METADATA"):
        ev.materialize_settled_evidence(
            output_dir=tmp_path,
            schedule_rows=rows()[:2],
            active_as_of_utc="2026-09-17T16:00:00Z",
            verify_historical_kickoffs=False,
            surface_authority=Authority(),
        )


def test_shared_authority_defect_is_not_quarantined():
    def resolve(row, gid):
        raise SurfaceAuthorityError("registry schema defect")

    with pytest.raises(SurfaceAuthorityError, match="registry"):
        build_week_schedule(
            [_row()],
            season=2026,
            week=2,
            observed_at_utc="2026-09-15T21:00:00Z",
            resolve_binary_surface=resolve,
            isolate_game_inputs=True,
        )


def test_programming_error_is_not_quarantined():
    def resolve(row, gid):
        raise KeyError("programming defect")

    with pytest.raises(KeyError):
        build_week_schedule(
            [_row()],
            season=2026,
            week=2,
            observed_at_utc="2026-09-15T21:00:00Z",
            resolve_binary_surface=resolve,
            isolate_game_inputs=True,
        )


def test_deployment_preserves_existing_binary_surface_activation():
    unit = (ROOT / "deploy/systemd/nfl-edge-live-weekly-inputs.service").read_text()
    assert "--binary-surface-authority" in unit.split("ExecStart=")[1].splitlines()[0]


@pytest.mark.parametrize(
    "field,code",
    [
        ("surface", "SURFACE_AUTHORITY_UNRESOLVED"),
        ("away_rest", "REST_INPUT_INVALID"),
        ("roof_type", "ROOF_INPUT_INVALID"),
        ("scheduled_start_utc", "KICKOFF_UNCERTAIN"),
    ],
)
def test_real_feature_pipeline_keeps_unknown_inputs_null(tmp_path, monkeypatch, field, code):
    import json

    import polars as pl

    from nfl_edge.live.features_2026 import FeatureInputs, build_live_week_features
    from nfl_edge.live.input_isolation_2026 import failure
    from nfl_edge.live.schedule_2026 import schedule_to_frame
    from nfl_edge.live.sleeper_qb import SleeperExpectedQBResolver
    from tests.live.test_live_2026_scoring import _synthetic_source

    schedule = json.loads((ROOT / "data/live/2026/week1_schedule_v1.json").read_text())
    game = schedule["games"][0]
    game[field] = None
    if field == "scheduled_start_utc":
        schedule["source_gamedays"] = {game["game_id"]: "2026-09-10"}
        schedule["games"].sort(key=lambda g: (g["scheduled_start_utc"] or "9999", g["game_id"]))
    if field == "roof_type":
        game["roof_structure"] = None
    schedule["input_failures"] = {game["game_id"]: [failure(code, detail="fixture missing value", source_value="")]}
    path = tmp_path / "schedule.json"
    path.write_text(json.dumps(schedule))
    current = schedule_to_frame(schedule, prediction_as_of_utc="2026-09-02T13:00:00Z")
    inputs = FeatureInputs(
        games=current.head(0),
        team_stats=pl.DataFrame(schema={"game_id": pl.String, "team": pl.String}),
        qb_stats=pl.DataFrame(),
        depth_charts=pl.DataFrame(),
        rosters=pl.DataFrame(),
    )
    monkeypatch.setattr(FeatureInputs, "from_repository", classmethod(lambda cls, root: inputs))
    features = build_live_week_features(
        repository_root=ROOT,
        prediction_as_of_utc="2026-09-02T13:00:00Z",
        resolver=SleeperExpectedQBResolver(_synthetic_source()),
        schedule_path=path,
    )
    assert features.current_games.height == features.game_features.height == features.xgboost_surface.height == 16
    row = features.game_features.filter(pl.col("game_id") == game["game_id"]).to_dicts()[0]
    assert row[field] is None


@pytest.mark.parametrize("bad", [None, "", "not-a-timestamp"])
def test_identified_malformed_market_kickoff_is_local(bad):
    from nfl_edge.live.schedule_verification_2026 import reconcile_live_game_inputs
    from tests.live.test_schedule_verification_2026 import kickoff_sources

    schedule, events, _ = kickoff_sources()
    for event in events:
        event["commence_time"] = next(
            g["scheduled_start_utc"] for g in schedule["games"] if g["away_team"] == event["away_team"]
        )
    events[0]["commence_time"] = bad
    revised, report = reconcile_live_game_inputs(schedule, events, live=False)
    assert report["status"] == "GAMES_QUARANTINED"
    assert set(revised["input_failures"]) == {"2026_11_JAX_NYG"}
    assert revised["games"] == schedule["games"]


def test_kickoff_uncertainty_quarantines_only_disputed_games():
    from nfl_edge.live.schedule_verification_2026 import reconcile_live_game_inputs
    from tests.live.test_schedule_verification_2026 import kickoff_sources

    schedule, odds, _ = kickoff_sources()
    # One disagreement, one healthy event.
    odds[1]["commence_time"] = next(
        g["scheduled_start_utc"] for g in schedule["games"] if g["away_team"] == odds[1]["away_team"]
    )
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False)
    assert report["status"] == "GAMES_QUARANTINED"
    assert set(revised["input_failures"]) == {"2026_11_JAX_NYG"}
    assert revised["games"] == schedule["games"]  # no invented kickoff
    from nfl_edge.live.markets_2026 import normalize_market_snapshot

    market = normalize_market_snapshot(
        schedule=revised, events=odds, acquired_at_utc="2026-11-18T06:00:00Z", response_sha256="a" * 64
    )
    assert market["audit"]["matched_canonical_games"] == 1


@pytest.mark.parametrize(
    "code,all_games",
    [
        ("SURFACE_AUTHORITY_UNRESOLVED", False),
        ("KICKOFF_UNCERTAIN", False),
        ("KICKOFF_UNCERTAIN", True),
        ("REST_INPUT_INVALID", False),
        ("ROOF_INPUT_INVALID", False),
        ("SURFACE_AUTHORITY_UNRESOLVED", True),
    ],
)
def test_scorer_filters_model_batches_and_preserves_abstentions(tmp_path, monkeypatch, code, all_games):
    from types import SimpleNamespace as NS

    import polars as pl

    from nfl_edge.live import scorer_2026 as scorer
    from nfl_edge.live.input_isolation_2026 import DEPENDENCIES, failure
    from nfl_edge.live.model_adapters import build_live_block
    from nfl_edge.live.schedule_2026 import schedule_to_frame
    from tests.live.test_live_product_2026 import _football_snapshot

    schedule = __import__("json").loads((ROOT / "data/live/2026/week1_schedule_v1.json").read_text())
    ids = [g["game_id"] for g in schedule["games"]]
    affected = ids if all_games else ids[:1]
    schedule["input_failures"] = {
        gid: [failure(code, detail="fixture conflict", source_value=None)] for gid in affected
    }
    if code == "SURFACE_AUTHORITY_UNRESOLVED":
        schedule["games"][0]["surface"] = None
    if code == "KICKOFF_UNCERTAIN":
        schedule["source_gamedays"] = {
            g["game_id"]: g["scheduled_start_utc"][:10] for g in schedule["games"] if g["game_id"] in affected
        }
        for g in schedule["games"]:
            if g["game_id"] in affected:
                g["scheduled_start_utc"] = None
        schedule["games"].sort(key=lambda g: (g["scheduled_start_utc"] or "9999", g["game_id"]))
    if code == "REST_INPUT_INVALID":
        schedule["games"][0]["away_rest"] = None
    if code == "ROOF_INPUT_INVALID":
        schedule["games"][0]["roof_type"] = None
        schedule["games"][0]["roof_structure"] = None
    path = tmp_path / "schedule.json"
    path.write_text(__import__("json").dumps(schedule))
    current = schedule_to_frame(schedule, prediction_as_of_utc="2026-09-02T13:00:00Z")
    contexts, resolutions = {}, {}
    fixture = _football_snapshot(schedule)
    for game in fixture["games"]:
        for side in ("home", "away"):
            key = (game["game_id"], game[side + "_team"])
            contexts[key] = game["quarterbacks"][side]
            resolutions[key] = NS(provenance_id="fixture", resolution_status="RESOLVED", freshness_state="FRESH")
    features = NS(
        current_games=current,
        game_features=current,
        xgboost_surface=current.with_columns(pl.lit("outdoors").alias("roof_category")),
        qb_features=current,
        resolutions=resolutions,
        qb_contexts=contexts,
        override_audits=(),
        block=build_live_block(current),
    )
    if all_games and code == "KICKOFF_UNCERTAIN":
        from nfl_edge.live.features_2026 import FeatureInputs

        inputs = FeatureInputs(
            games=current.head(0),
            team_stats=pl.DataFrame(schema={"game_id": pl.String, "team": pl.String}),
            qb_stats=pl.DataFrame(),
            depth_charts=pl.DataFrame(),
            rosters=pl.DataFrame(),
        )
        monkeypatch.setattr(FeatureInputs, "from_repository", classmethod(lambda cls, root: inputs))
    else:
        monkeypatch.setattr(scorer, "build_live_week_features", lambda **kw: features)
    calls = {}

    def record(model, frame):
        got = frame["game_id"].to_list()
        calls.setdefault(model, []).extend(got)
        assert not (set(got) & set(affected)) if model in DEPENDENCIES[code][1] else True
        return got

    monkeypatch.setattr(
        scorer,
        "predict_expected_margin_block",
        lambda **kw: {
            "predictions": [
                {"game_id": gid, "expected_home_margin": 1.0} for gid in record("expected_margin", kw["current_games"])
            ]
        },
    )
    monkeypatch.setattr(scorer, "build_qb_adjustment_resolver", lambda *a, **kw: None)
    monkeypatch.setattr(
        scorer,
        "predict_qb_elo_block",
        lambda **kw: {
            "predictions": [
                {"game_id": gid, "predicted_home_win_probability": 0.5} for gid in record("qb_elo", kw["current_games"])
            ]
        },
    )
    monkeypatch.setattr(scorer, "build_totals_qb_surface", lambda *a, **kw: None)
    monkeypatch.setattr(
        scorer, "materialize_live_totals_feature_block", lambda **kw: NS(model_frame=kw["current_games"])
    )
    monkeypatch.setattr(
        scorer,
        "predict_ridge_totals_r4_block",
        lambda **kw: {
            "game_ids": record("ridge_totals_r4", kw["current_games"]),
            "predicted_totals": [44.0] * kw["current_games"].height,
        },
    )
    monkeypatch.setattr(
        scorer,
        "predict_xgboost_v2_block",
        lambda **kw: {
            "game_ids": record("xgboost_v2", kw["current_games"]),
            "probabilities": [0.5] * kw["current_games"].height,
        },
    )
    state = NS(
        state_version="fixture",
        history_complete_through_utc="2026-09-01T00:00:00Z",
        expected_history=None,
        expected_oos=(),
        expected_candidate=None,
        expected_shared=None,
        qb_state=None,
        qb_config=None,
        totals_state=None,
        totals_training=None,
        xgb_development=None,
        xgb_history=None,
        xgb_feature_cols=(),
    )
    from nfl_edge.live.sleeper_qb import SleeperExpectedQBResolver
    from tests.live.test_live_2026_scoring import _synthetic_source

    snapshot = scorer.score_week(
        repository_root=ROOT,
        prediction_as_of_utc="2026-09-02T13:00:00Z",
        resolver=SleeperExpectedQBResolver(_synthetic_source()),
        entering_state=state,
        schedule_path=path,
    )
    assert len(snapshot["games"]) == 16
    for game in snapshot["games"]:
        for model, output in game["football_outputs"].items():
            if game["game_id"] in affected and model in DEPENDENCIES[code][1]:
                assert output["status"] == "QUARANTINED" and output["prediction"] is None
                assert output["reason_codes"] == [code]
            else:
                assert output["status"] in {"AVAILABLE", "AVAILABLE_WITH_ROOF_SCENARIOS"}
    if all_games and code == "KICKOFF_UNCERTAIN":
        assert calls == {}
    if all_games and code == "SURFACE_AUTHORITY_UNRESOLVED":
        assert "ridge_totals_r4" not in calls
        assert set(calls) == {"expected_margin", "qb_elo", "xgboost_v2"}


@pytest.mark.parametrize(
    "code,all_games",
    [("SURFACE_AUTHORITY_UNRESOLVED", False), ("KICKOFF_UNCERTAIN", False), ("KICKOFF_UNCERTAIN", True)],
)
def test_product_selector_api_contract_deny_quarantined_models(code, all_games):
    import json

    from jsonschema import Draft202012Validator

    from nfl_edge.live.input_isolation_2026 import DEPENDENCIES, failure, quarantine_output
    from nfl_edge.live.product_2026 import build_product_snapshot, product_snapshot_bytes
    from nfl_edge.live.product_state_2026 import load_entering_2026_product_state
    from nfl_edge.live.scorer_2026 import football_snapshot_hash
    from tests.live.test_live_product_2026 import _football_snapshot, _market_snapshot

    schedule = json.loads((ROOT / "data/live/2026/week1_schedule_v1.json").read_text())
    football = _football_snapshot(schedule)
    affected = football["games"] if all_games else football["games"][1:2]
    affected_ids = {g["game_id"] for g in affected}
    for game in affected:
        if code == "KICKOFF_UNCERTAIN":
            game["kickoff_at_utc"] = None
        for model in DEPENDENCIES[code][1]:
            game["football_outputs"][model] = quarantine_output(
                game["football_outputs"][model], [failure(code, detail="fixture conflict", source_value=None)]
            )
    football["snapshot_sha256"] = football_snapshot_hash(football)
    # Deliberately retain offers: model gates must deny actionability independently of normalization.
    market = _market_snapshot(schedule)
    state = load_entering_2026_product_state(ROOT / "data/live/2026/entering_product_state_v1.json")
    first, proof = build_product_snapshot(
        root=ROOT, football_snapshot=football, market_snapshot=market, decision_state=state
    )
    second, _ = build_product_snapshot(
        root=ROOT, football_snapshot=football, market_snapshot=market, decision_state=state
    )
    assert product_snapshot_bytes(first) == product_snapshot_bytes(second)
    Draft202012Validator(json.loads((ROOT / "schemas/NFL_EDGE_PRODUCT_API_V2.schema.json").read_text())).validate(first)
    assert len(first["games"]) == 16
    for game in first["games"]:
        if game["game_id"] in affected_ids:
            assert any("INPUT_QUARANTINED" in warning for warning in game["warnings"])
    rows = proof["selector_evidence"]["rows"]
    for row in rows:
        if row["game_id"] in affected_ids and (code == "KICKOFF_UNCERTAIN" or row["market_type"] == "total"):
            assert row["supported"] is False
            assert row["raw_model_output"] is None
            assert row["price_status"] == "UNSUPPORTED"
    for headline in first["headlines"].values():
        if headline.get("game_id") in affected_ids:
            assert code != "KICKOFF_UNCERTAIN"
            assert headline["market_type"].lower() != "total"


@pytest.mark.parametrize(
    "code,market,selection,line",
    [
        ("SURFACE_AUTHORITY_UNRESOLVED", "TOTAL", "OVER", 44.5),
        ("KICKOFF_UNCERTAIN", "MONEYLINE", "BBB", None),
        ("KICKOFF_UNCERTAIN", "SPREAD", "AAA", 2.5),
        ("KICKOFF_UNCERTAIN", "TOTAL", "OVER", 44.5),
    ],
)
def test_http_evaluator_uses_published_quarantine_not_caller_predictions(
    tmp_path, monkeypatch, code, market, selection, line
):
    # Set import defaults BEFORE importing the app factory: never open production DB.
    monkeypatch.setenv("NFL_EDGE_DB_PATH", str(tmp_path / "import.sqlite3"))
    monkeypatch.setenv("NFL_EDGE_PRODUCT_DIR", str(tmp_path / "import-product"))
    from nfl_edge.live.input_isolation_2026 import DEPENDENCIES, failure, quarantine_output
    from tests.backend.test_backend_v1 import ProductStore, _client, _exact_request, _product

    baseline = _product()
    client, settings = _client(tmp_path, baseline)
    request = _exact_request(market=market, selection=selection, line=line)
    before = client.post("/api/v1/evaluate-offer", json=request)
    assert before.status_code == 200, before.text
    degraded = deepcopy(baseline)
    degraded["product_version"] = "quarantined-test-v2"
    degraded["schema_version"] = "NFL_EDGE_PRODUCT_API_V2"
    for model in DEPENDENCIES[code][1]:
        game = degraded["games"][0]
        game["football_outputs"][model] = quarantine_output(
            game["football_outputs"][model], [failure(code, detail="isolated test", source_value=None)]
        )
    ProductStore(settings.product_dir).publish(degraded)
    served = client.get("/api/v1/product/latest")
    assert served.status_code == 200
    response = client.post("/api/v1/evaluate-offer", json=request)
    assert response.status_code == 200, response.text
    result = response.json()["evaluation"]
    assert result["supported"] is False
    assert result["verdict"] == "UNSUPPORTED"
    assert result["recommended_units"] == 0
    forged = client.post(
        "/api/v1/evaluate-offer",
        json={**request, "prediction": 100, "football_outputs": baseline["games"][0]["football_outputs"]},
    )
    assert forged.status_code in {400, 422} or (
        forged.status_code == 200 and not forged.json()["evaluation"]["supported"]
    )
    if code == "SURFACE_AUTHORITY_UNRESOLVED":
        healthy = _exact_request(market="MONEYLINE", selection="BBB")
        after = client.post("/api/v1/evaluate-offer", json=healthy).json()["evaluation"]
        baseline["product_version"] = "restored-test-v3"
        ProductStore(settings.product_dir).publish(baseline)
        assert client.post("/api/v1/evaluate-offer", json=healthy).json()["evaluation"] == after


@pytest.mark.parametrize("all_null", [False, True])
def test_nullable_kickoff_request_matching_and_normalization(all_null, tmp_path):
    from nfl_edge.live.input_isolation_2026 import failure
    from nfl_edge.live.markets_2026 import (
        LiveMarketError,
        acquire_live_response,
        build_request_plan,
        match_provider_events,
        normalize_market_snapshot,
    )
    from tests.live.test_schedule_verification_2026 import kickoff_sources

    schedule, events, _ = kickoff_sources()
    for event in events:
        event["commence_time"] = next(
            g["scheduled_start_utc"] for g in schedule["games"] if g["away_team"] == event["away_team"]
        )
    affected = schedule["games"] if all_null else schedule["games"][:1]
    schedule["input_failures"] = {
        g["game_id"]: [failure("KICKOFF_UNCERTAIN", detail="missing time", source_value=None)] for g in affected
    }
    for game in affected:
        game["scheduled_start_utc"] = None
    plan = build_request_plan(schedule)
    assert plan["expected_credit_cost"] == (0 if all_null else 3)
    mapping, _ = match_provider_events(schedule, events)
    assert len(mapping) == (0 if all_null else 1)
    market = normalize_market_snapshot(
        schedule=schedule, events=events, acquired_at_utc="2026-11-18T06:00:00Z", response_sha256="a" * 64
    )
    assert market["audit"]["matched_canonical_games"] == len(mapping)
    if all_null:
        assert plan["params"] == {} and plan["request_count"] == 0
        with pytest.raises(LiveMarketError, match="no eligible known kickoff"):
            acquire_live_response(schedule=schedule, output_dir=tmp_path, live=True)
    schedule.pop("input_failures")
    with pytest.raises(LiveMarketError, match="KICKOFF_UNCERTAIN"):
        build_request_plan(schedule)


@pytest.mark.parametrize("binary", [False, True])
def test_unknown_location_rejected_even_without_gameday(binary):
    row = dict(_row(), location="unknown", gameday="")
    kwargs = {"resolve_binary_surface": lambda *a: pytest.fail("location must be validated first")} if binary else {}
    with pytest.raises(ScheduleMaterializationError, match="unknown site configuration"):
        build_week_schedule(
            [row], season=2026, week=2, observed_at_utc="2026-09-15T21:00:00Z", isolate_game_inputs=True, **kwargs
        )


@pytest.mark.parametrize("field", ["surface", "scheduled_start_utc", "away_rest", "roof_type"])
def test_historical_checkpoint_direct_entry_rejects_degraded_schedule(field):
    from nfl_edge.live.historical_schedule_2026 import HistoricalScheduleError, _replay, checkpoint

    schedule = build_week_schedule([_row()], season=2026, week=2, observed_at_utc="2026-09-15T21:00:00Z")
    bundle = checkpoint([_row()], schedule)
    schedule["games"][0][field] = None
    for call in (lambda: checkpoint([_row()], schedule), lambda: _replay(ROOT, bundle)):
        with pytest.raises(HistoricalScheduleError, match="degraded"):
            call()


def test_all_missing_dates_without_shared_week_boundary_fails_closed(tmp_path, monkeypatch):
    import json

    import polars as pl

    from nfl_edge.live.features_2026 import FeatureInputs, LiveFeatureError, build_live_week_features
    from nfl_edge.live.input_isolation_2026 import failure
    from nfl_edge.live.schedule_2026 import schedule_to_frame
    from nfl_edge.live.sleeper_qb import SleeperExpectedQBResolver
    from tests.live.test_live_2026_scoring import _synthetic_source

    schedule = json.loads((ROOT / "data/live/2026/week1_schedule_v1.json").read_text())
    schedule["source_gamedays"] = {}
    schedule["input_failures"] = {}
    for game in schedule["games"]:
        game["scheduled_start_utc"] = None
        schedule["input_failures"][game["game_id"]] = [
            failure("KICKOFF_UNCERTAIN", detail="no date", source_value=None)
        ]
    schedule["games"].sort(key=lambda g: g["game_id"])
    path = tmp_path / "schedule.json"
    path.write_text(json.dumps(schedule))
    current = schedule_to_frame(schedule, prediction_as_of_utc="2026-09-02T13:00:00Z")
    inputs = FeatureInputs(
        games=current.head(0),
        team_stats=pl.DataFrame(),
        qb_stats=pl.DataFrame(),
        depth_charts=pl.DataFrame(),
        rosters=pl.DataFrame(),
    )
    monkeypatch.setattr(FeatureInputs, "from_repository", classmethod(lambda cls, root: inputs))
    with pytest.raises(LiveFeatureError, match="week boundary"):
        build_live_week_features(
            repository_root=ROOT,
            prediction_as_of_utc="2026-09-02T13:00:00Z",
            resolver=SleeperExpectedQBResolver(_synthetic_source()),
            schedule_path=path,
        )


@pytest.mark.parametrize("partial", [False, True])
def test_reconcile_confirmation_sorts_known_and_null_kickoffs(tmp_path, partial):
    import json

    from nfl_edge.live.input_isolation_2026 import failure
    from nfl_edge.live.schedule_verification_2026 import reconcile_live_game_inputs
    from tests.live.test_schedule_verification_2026 import kickoff_sources

    schedule, events, espn = kickoff_sources()
    unknown = deepcopy(schedule["games"][0])
    unknown.update(game_id="2026_11_SF_LAR", away_team="SF", home_team="LAR", scheduled_start_utc=None)
    schedule["games"].append(unknown)
    schedule["input_failures"] = {
        unknown["game_id"]: [failure("KICKOFF_UNCERTAIN", detail="no time", source_value=None)]
    }
    schedule["source_gamedays"] = {unknown["game_id"]: "2026-11-22"}
    if partial:
        espn["events"].pop()
    path = tmp_path / "espn.json"
    path.write_text(json.dumps(espn))
    revised, report = reconcile_live_game_inputs(schedule, events, live=False, espn_response=path)
    assert report["status"] == "GAMES_QUARANTINED"  # Unknown game also receives a truthful failed recovery attempt.
    assert revised["games"][-1]["game_id"] == unknown["game_id"]
    assert revised["games"][-1]["scheduled_start_utc"] is None
    validate_schedule(revised)
