from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nfl_edge.live import schedule_verification_2026 as verification
from nfl_edge.live.scorer_2026 import canonical_snapshot_bytes, football_snapshot_hash
from nfl_edge.operations import production_refresh_v1 as refresh
from tests.live.test_schedule_verification_2026 import kickoff_sources


class _FreshSleeper:
    snapshot_id = "sleeper-test-snapshot"
    observed_at_utc = "2026-09-09T00:00:00Z"
    freshness_state = "FRESH"
    source_warning_state = None

    @staticmethod
    def freshness_contract() -> dict[str, object]:
        return {"state": "FRESH"}


def _config(tmp_path: Path, *, live: bool = True) -> refresh.RefreshConfig:
    response = None if live else tmp_path / "saved-response.json"
    if response is not None:
        response.write_text("[]", encoding="utf-8")
    return refresh.RefreshConfig(
        repository_root=tmp_path,
        run_root=tmp_path / "runs",
        publication_dir=tmp_path / "publication",
        prediction_as_of_utc="2026-09-09T00:05:00Z",
        live=live,
        market_response=response,
    )


def _wire_active_schedule(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, week: int = 1) -> None:
    path = tmp_path / "data" / "live" / "2026" / f"week{week}_schedule_v1.json"
    monkeypatch.setattr(
        refresh,
        "resolve_active_schedule",
        lambda *args, **kwargs: SimpleNamespace(
            path=path,
            payload=kickoff_sources(week_number=week)[0],
            season=2026,
            week=week,
            rollover_at_utc="2026-09-08T12:00:00Z",
        ),
    )


def _wire_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: list[str]) -> None:
    _wire_active_schedule(monkeypatch, tmp_path)
    monkeypatch.setattr(refresh, "_validate_sleeper", lambda config: calls.append("sleeper") or _FreshSleeper())
    monkeypatch.setattr(refresh, "load_overrides", lambda path: {})
    monkeypatch.setattr(refresh, "SleeperExpectedQBResolver", lambda source, overrides: object())
    monkeypatch.setattr(
        refresh,
        "score_week",
        lambda **kwargs: calls.append("score") or {"games": [{"id": "g"}], "snapshot_sha256": "a" * 64},
    )
    monkeypatch.setattr(refresh, "prepare_week", lambda **kw: {"state": None})
    monkeypatch.setattr(refresh, "canonical_snapshot_bytes", lambda value: b"football")
    monkeypatch.setattr(
        refresh, "_validate_football", lambda path: {"games": [{"id": "g"}], "snapshot_sha256": "a" * 64}
    )
    monkeypatch.setattr(
        refresh,
        "acquire_live_response",
        lambda **kwargs: (
            kwargs["on_request"]()
            or calls.append("provider")
            or SimpleNamespace(
                response_path=tmp_path / "raw.json",
                metadata_path=tmp_path / "raw.meta.json",
                credits_consumed=3,
                credits_remaining=97,
            )
        ),
    )
    (tmp_path / "raw.json").write_text("[]", encoding="utf-8")
    (tmp_path / "raw.meta.json").write_text("{}", encoding="utf-8")
    metadata = {
        "acquired_at_utc": "2026-09-09T00:05:00Z",
        "response_sha256": "b" * 64,
        "credits_consumed": 3,
        "credits_remaining": 97,
    }
    monkeypatch.setattr(refresh, "load_capture", lambda *args, **kwargs: ([], metadata))
    market = {"snapshot_version": "market-test", "snapshot_sha256": "c" * 64}
    monkeypatch.setattr(refresh, "normalize_market_snapshot", lambda **kwargs: calls.append("normalize") or market)
    monkeypatch.setattr(refresh, "market_snapshot_bytes", lambda market: b"market")
    monkeypatch.setattr(refresh, "load_entering_2026_product_state", lambda path: {})
    product = {"product_version": "product-test"}
    monkeypatch.setattr(
        refresh, "build_product_snapshot", lambda **kwargs: calls.append("materialize") or (product, {"proof": "ok"})
    )
    monkeypatch.setattr(refresh, "product_snapshot_bytes", lambda product: b"product")
    monkeypatch.setattr(refresh, "validate_product_snapshot", lambda product: product)

    class Store:
        def __init__(self, root: Path) -> None:
            self.root = root

        def publish(self, product: dict[str, object]) -> Path:
            calls.append("publish")
            path = self.root / "product-test.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
            return path

        def load_latest(self, *, required: bool) -> dict[str, object]:
            return product

    monkeypatch.setattr(refresh, "ProductStore", Store)


def test_success_orders_stages_and_writes_secret_safe_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert calls == ["sleeper", "score", "provider", "normalize", "materialize", "materialize", "publish"]
    assert summary["schedule_reconciliation_status"] is None
    assert summary["provider_request_count"] == 1
    status = json.loads((tmp_path / "runs" / "latest-status.json").read_text())
    assert status["outcome"] == "SUCCESS"
    assert "ODDS_API_KEY" not in json.dumps(status)


def test_prospective_capture_runs_only_after_successful_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    def capture(product, **kwargs):
        calls.append("prospective")
        assert calls[-2] == "publish"
        assert kwargs["runtime_root"] == tmp_path / "prospective-runtime"
        return {
            "status": "CAPTURED",
            "publication_id": "publication-test",
            "source_product_sha256": hashlib.sha256(b"product").hexdigest(),
            "runtime_path": str(tmp_path / "prospective-runtime" / "record.json"),
        }

    monkeypatch.setattr(refresh, "capture_published_product", capture)
    config = _config(tmp_path)
    config = refresh.RefreshConfig(
        repository_root=config.repository_root,
        run_root=config.run_root,
        publication_dir=config.publication_dir,
        prediction_as_of_utc=config.prediction_as_of_utc,
        live=config.live,
        market_response=config.market_response,
        market_metadata=config.market_metadata,
        prospective_dir=tmp_path / "prospective-runtime",
    )

    outcome, summary = refresh.run_refresh(config)

    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert calls == [
        "sleeper",
        "score",
        "provider",
        "normalize",
        "materialize",
        "materialize",
        "publish",
        "prospective",
    ]
    assert summary["publication_result"] == "PUBLISHED"
    assert summary["prospective_capture_result"] == "CAPTURED"
    assert summary["prospective_publication_id"] == "publication-test"
    assert summary["prospective_source_product_sha256"] == hashlib.sha256(b"product").hexdigest()


def test_prospective_capture_failure_is_visible_but_never_blocks_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    def fail_capture(product, **kwargs):
        calls.append("prospective")
        raise RuntimeError("prospective token=super-secret-value failed")

    monkeypatch.setattr(refresh, "capture_published_product", fail_capture)
    config = _config(tmp_path)
    config = refresh.RefreshConfig(
        repository_root=config.repository_root,
        run_root=config.run_root,
        publication_dir=config.publication_dir,
        prediction_as_of_utc=config.prediction_as_of_utc,
        live=config.live,
        market_response=config.market_response,
        market_metadata=config.market_metadata,
        prospective_dir=tmp_path / "prospective-runtime",
    )

    outcome, summary = refresh.run_refresh(config)

    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert summary["publication_result"] == "PUBLISHED"
    assert summary["prospective_capture_result"] == "FAILED"
    assert summary["prospective_capture_error_type"] == "RuntimeError"
    assert "super-secret-value" not in str(summary["prospective_capture_error_message"])
    assert "[REDACTED]" in str(summary["prospective_capture_error_message"])
    persisted = json.loads((tmp_path / "runs" / "latest-status.json").read_text())
    assert persisted["outcome"] == "SUCCESS"
    assert persisted["prospective_capture_result"] == "FAILED"


def test_publication_failure_never_attempts_prospective_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    class FailingStore:
        def __init__(self, root: Path) -> None:
            self.root = root

        def publish(self, product: dict[str, object]) -> Path:
            calls.append("publish")
            raise RuntimeError("publish failed")

    monkeypatch.setattr(refresh, "ProductStore", FailingStore)
    monkeypatch.setattr(refresh, "capture_published_product", lambda *a, **k: calls.append("prospective"))
    config = _config(tmp_path)
    config = refresh.RefreshConfig(
        repository_root=config.repository_root,
        run_root=config.run_root,
        publication_dir=config.publication_dir,
        prediction_as_of_utc=config.prediction_as_of_utc,
        live=config.live,
        market_response=config.market_response,
        market_metadata=config.market_metadata,
        prospective_dir=tmp_path / "prospective-runtime",
    )

    outcome, summary = refresh.run_refresh(config)

    assert outcome is refresh.RefreshOutcome.PUBLICATION_FAILED
    assert "prospective" not in calls
    assert summary["prospective_capture_result"] == "PENDING"


def test_saved_response_replay_never_calls_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    outcome, summary = refresh.run_refresh(_config(tmp_path, live=False))

    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert "provider" not in calls
    assert summary["provider_request_count"] == 0
    assert summary["credits_consumed"] == 0
    assert summary["credits_remaining"] is None
    assert summary["capture_credits_consumed"] == 3
    assert summary["capture_credits_remaining"] == 97


def test_missing_active_week_fails_before_sleeper_or_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        refresh,
        "resolve_active_schedule",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("Week 2 schedule missing")),
    )
    monkeypatch.setattr(refresh, "_validate_sleeper", lambda config: calls.append("sleeper"))
    monkeypatch.setattr(refresh, "acquire_live_response", lambda **kwargs: calls.append("provider"))

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.SCHEDULE_NOT_READY
    assert calls == []
    assert summary["provider_request_count"] == 0
    assert summary["season"] is None
    assert summary["week"] is None


def test_week2_requires_settled_evidence_before_sleeper_or_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_active_schedule(monkeypatch, tmp_path, week=2)
    monkeypatch.setattr(refresh, "_validate_sleeper", lambda config: calls.append("sleeper"))
    monkeypatch.setattr(refresh, "acquire_live_response", lambda **kwargs: calls.append("provider"))

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.FOOTBALL_STATE_NOT_READY
    assert calls == []
    assert summary["provider_request_count"] == 0
    assert summary["week"] == 2


def test_sleeper_failure_prevents_scoring_and_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    _wire_active_schedule(monkeypatch, tmp_path)
    monkeypatch.setattr(refresh, "_validate_sleeper", lambda config: (_ for _ in ()).throw(RuntimeError("stale")))
    monkeypatch.setattr(refresh, "score_week", lambda **kwargs: calls.append("score"))
    monkeypatch.setattr(refresh, "acquire_live_response", lambda **kwargs: calls.append("provider"))

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.SLEEPER_NOT_READY
    assert calls == []
    assert summary["provider_request_count"] == 0


def test_scoring_failure_preflight_is_zero_cost(monkeypatch, tmp_path):
    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(refresh, "score_week", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("score failed")))
    outcome, summary = refresh.run_refresh(_config(tmp_path))
    assert outcome is refresh.RefreshOutcome.SCORING_FAILED
    assert calls == ["sleeper"]
    assert summary["provider_request_count"] == 0


def test_provider_failure_is_one_attempt_and_never_publishes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        refresh,
        "acquire_live_response",
        lambda **kwargs: (
            kwargs["on_request"]() or calls.append("provider") or (_ for _ in ()).throw(RuntimeError("HTTP 500"))
        ),
    )

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.MARKET_ACQUISITION_FAILED
    assert calls.count("provider") == 1
    assert "publish" not in calls
    assert summary["provider_request_count"] == 1


def test_normalization_failure_uses_saved_response_without_reacquiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        refresh, "normalize_market_snapshot", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("bad capture"))
    )

    outcome, _ = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.MARKET_NORMALIZATION_FAILED
    assert calls.count("provider") == 1
    assert "publish" not in calls


def test_lock_prevents_overlapping_provider_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)
    config = _config(tmp_path)

    with refresh._exclusive_lock(config.run_root):
        outcome, summary = refresh.run_refresh(config)

    assert outcome is refresh.RefreshOutcome.LOCKED
    assert summary["provider_request_count"] == 0
    assert calls == []


def test_replay_metadata_and_error_messages_are_secret_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)
    meta = tmp_path / "saved-response.meta.json"
    meta.write_text(
        json.dumps(
            {
                "acquired_at_utc": "2026-09-09T00:05:00Z",
                "response_sha256": "b" * 64,
                "apiKey": "super-secret-key",
                "Authorization": "Bearer abc123",
                "note": "api_key=abcd1234",
                "nested": {"secret_token": "zzz"},
            }
        ),
        encoding="utf-8",
    )

    def capture(*args, **kwargs):
        events = json.loads(Path(args[0] if args else kwargs["response_path"]).read_text()) if False else []
        metadata = json.loads(meta.read_text())
        metadata["acquired_at_utc"] = "2026-09-09T00:05:00Z"
        return events, dict(metadata)

    monkeypatch.setattr(refresh, "load_capture", capture)
    monkeypatch.setattr(
        refresh,
        "normalize_market_snapshot",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("request failed with api_key=sk-live-9999")),
    )

    outcome, summary = refresh.run_refresh(_config(tmp_path, live=False))

    assert outcome is refresh.RefreshOutcome.MARKET_NORMALIZATION_FAILED
    persisted = json.loads((tmp_path / "runs" / "latest-status.json").read_text())
    text = json.dumps(persisted)
    assert "super-secret-key" not in text
    assert "Bearer abc123" not in text
    assert "sk-live-9999" not in text
    assert "[REDACTED]" in text
    run_dirs = sorted((tmp_path / "runs").glob("refresh-*"))
    meta_copy = json.loads((run_dirs[-1] / "raw" / "saved-response.meta.json").read_text())
    assert meta_copy["apiKey"] == "[REDACTED]"
    assert meta_copy["Authorization"] == "[REDACTED]"
    assert meta_copy["nested"]["secret_token"] == "[REDACTED]"
    assert "abcd1234" not in meta_copy["note"]


def test_replay_preserves_capture_timestamp_regardless_of_cli_as_of(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)
    meta = tmp_path / "saved-response.meta.json"
    meta.write_text(
        json.dumps({"acquired_at_utc": "2026-09-08T23:00:00Z", "response_sha256": "b" * 64}),
        encoding="utf-8",
    )

    captured: dict[str, object] = {}

    def capture(*args, **kwargs):
        metadata = json.loads(meta.read_text())
        # Mimic the real load_capture: the explicit acquired_at_utc kwarg
        # overrides the saved metadata value.
        metadata["acquired_at_utc"] = str(kwargs.get("acquired_at_utc") or metadata["acquired_at_utc"])
        return [], dict(metadata)

    monkeypatch.setattr(refresh, "load_capture", capture)

    def normalize(**kwargs):
        captured["acquired_at_utc"] = kwargs["acquired_at_utc"]
        return {"snapshot_version": "market-test", "snapshot_sha256": "c" * 64}

    monkeypatch.setattr(refresh, "normalize_market_snapshot", normalize)

    config = _config(tmp_path, live=False)
    config = refresh.RefreshConfig(
        repository_root=config.repository_root,
        run_root=config.run_root,
        publication_dir=config.publication_dir,
        prediction_as_of_utc="2026-09-09T12:00:00Z",
        live=False,
        market_response=config.market_response,
        market_metadata=None,
    )
    outcome, summary = refresh.run_refresh(config)

    assert outcome is refresh.RefreshOutcome.SUCCESS
    # The CLI as-of must NOT override the saved capture timestamp.
    assert captured["acquired_at_utc"] == "2026-09-08T23:00:00Z"


def test_same_second_rerun_allocates_unique_run_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    _wire_success(monkeypatch, tmp_path, calls)

    first_id = refresh._run_id(refresh._utc_now())
    (tmp_path / "runs" / first_id).mkdir(parents=True)  # simulate same-second predecessor

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert summary["run_id"] != first_id
    assert (tmp_path / "runs" / summary["run_id"]).is_dir()


def test_same_second_pre_provider_failure_still_writes_truthful_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first_id = refresh._run_id(refresh._utc_now())
    (tmp_path / "runs" / first_id).mkdir(parents=True)
    _wire_active_schedule(monkeypatch, tmp_path)
    monkeypatch.setattr(refresh, "_validate_sleeper", lambda config: (_ for _ in ()).throw(RuntimeError("stale")))

    outcome, summary = refresh.run_refresh(_config(tmp_path))

    assert outcome is refresh.RefreshOutcome.SLEEPER_NOT_READY
    assert summary["run_id"] != first_id
    status = json.loads((tmp_path / "runs" / "latest-status.json").read_text())
    assert status["outcome"] == "SLEEPER_NOT_READY"


def test_football_snapshot_hash_excludes_itself_and_survives_round_trip() -> None:
    base_view = {
        "schema_version": "NFL_EDGE_2026_WEEK1_FOOTBALL_V1",
        "games": [{"game_id": "g1", "model": -2.5}],
    }
    expected = football_snapshot_hash(base_view)

    # snapshot_sha256 itself is excluded: any stored value must not shift identity.
    assert football_snapshot_hash({**base_view, "snapshot_sha256": "f" * 64}) == expected
    assert football_snapshot_hash({**base_view, "snapshot_sha256": "a" * 64}) == expected

    # Formatting changes (indentation, trailing newline) do not alter identity.
    snapshot = {**base_view, "snapshot_sha256": expected}
    pretty = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    compact = json.dumps(snapshot, separators=(",", ":"), sort_keys=True)
    assert json.loads(pretty) == json.loads(compact)
    assert football_snapshot_hash(json.loads(pretty)) == expected
    assert football_snapshot_hash(json.loads(compact)) == expected


def test_validate_football_rejects_tampered_fields_and_self_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = {
        "schema_version": "NFL_EDGE_2026_WEEK1_FOOTBALL_V1",
        "games": [{"game_id": "g1", "model": -2.5}],
        "prediction_as_of_utc": "2026-09-09T00:00:00Z",
    }
    snapshot["snapshot_sha256"] = football_snapshot_hash(snapshot)
    path = tmp_path / "football.json"
    path.write_bytes(canonical_snapshot_bytes(snapshot))
    assert refresh._validate_football(path) == snapshot

    # A: modify a real football field -> hash mismatch
    tampered = json.loads(path.read_text())
    tampered["games"][0]["model"] = -3.0
    bad = tmp_path / "tampered-field.json"
    bad.write_bytes(canonical_snapshot_bytes(tampered))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        refresh._validate_football(bad)

    # B: modify snapshot_sha256 alone -> mismatch
    self_tampered = json.loads(path.read_text())
    self_tampered["snapshot_sha256"] = "a" * 64
    bad_self = tmp_path / "tampered-self.json"
    bad_self.write_bytes(canonical_snapshot_bytes(self_tampered))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        refresh._validate_football(bad_self)

    # C: malformed / missing hash fails closed
    for value in (None, "xyz", "a" * 63):
        malformed = json.loads(path.read_text())
        malformed["snapshot_sha256"] = value
        bad_malformed = tmp_path / "malformed.json"
        bad_malformed.write_bytes(canonical_snapshot_bytes(malformed))
        with pytest.raises(RuntimeError, match="missing or malformed"):
            refresh._validate_football(bad_malformed)


def test_validate_football_accepts_real_scorer_output_bytes_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #113 orchestrator consumes real scorer output through the JSON round trip."""
    from nfl_edge.live.scorer_2026 import canonical_snapshot_bytes

    snapshot = {
        "schema_version": "NFL_EDGE_2026_WEEK1_FOOTBALL_V1",
        "prediction_as_of_utc": "2026-09-09T00:00:00Z",
        "generated_at_utc": "2026-09-09T00:00:00Z",
        "completed_football_state_version": "v9",
        "qb_snapshot_version": "sleeper-x",
        "model_versions": {"xgboost_v2": "post-v5-v2"},
        "games": [
            {
                "game_id": f"g{i}",
                "home_team": "KC",
                "away_team": "BAL",
                "xgboost": None,
                "expected_margin": 1.5 + i,
                "numpy_like": float(i * 2),  # would round-trip unstably under default=str
            }
            for i in range(16)
        ],
        "guardrails": {"market_data_read": False},
    }
    # Compute via the real scorer seam.
    snapshot["snapshot_sha256"] = football_snapshot_hash(snapshot)

    # in-memory verification
    assert football_snapshot_hash(snapshot) == snapshot["snapshot_sha256"]

    # write (deterministic file bytes) -> read -> verify
    path = tmp_path / "NFL_EDGE_2026_WEEK1_FOOTBALL_V1.json"
    path.write_bytes(canonical_snapshot_bytes(snapshot))
    reloaded = json.loads(path.read_text(encoding="utf-8"))
    assert refresh._validate_football(path)["snapshot_sha256"] == snapshot["snapshot_sha256"]
    assert football_snapshot_hash(reloaded) == snapshot["snapshot_sha256"]

    # repeated identical content retains the same hash (determinism)
    again = json.loads(json.dumps(snapshot))
    again["snapshot_sha256"] = football_snapshot_hash(again)
    assert again["snapshot_sha256"] == snapshot["snapshot_sha256"]


def test_systemd_contract_is_billable_safe() -> None:
    root = Path(__file__).resolve().parents[2]
    service = (root / "deploy/systemd/nfl-edge-production-refresh.service").read_text()
    timer = (root / "deploy/systemd/nfl-edge-production-refresh.timer").read_text()

    assert "Type=oneshot" in service
    assert "EnvironmentFile=/etc/nfl-edge/refresh.env" in service
    assert "ODDS_API_KEY=" not in service
    assert "Restart=no" in service
    assert "systemctl restart" not in service
    assert "--prospective-dir /var/lib/nfl-edge/prospective_card_log_v1" in service
    assert (
        "ReadWritePaths=/var/lib/nfl-edge/production_refresh_v1 "
        "/var/lib/nfl-edge/product_v1 /var/lib/nfl-edge/prospective_card_log_v1"
    ) in service
    assert "Persistent=false" in timer
    assert "00:05:00 UTC" in timer
    assert "12:05:00 UTC" in timer


@pytest.mark.parametrize("confirmed", [True, False])
def test_odds_kickoff_disagreement_checks_espn_after_single_pull(monkeypatch, tmp_path, confirmed):
    calls = []
    load_capture = refresh.load_capture
    _wire_success(monkeypatch, tmp_path, calls)
    # Week 1 fixture bypasses historical state advancement in this orchestration test.
    schedule, events, scoreboard = kickoff_sources(week_number=1)
    active = refresh.resolve_active_schedule()
    active.payload = schedule
    monkeypatch.setattr(refresh, "resolve_active_schedule", lambda *a, **kw: active)
    monkeypatch.setattr(refresh, "load_capture", load_capture)
    captured_at = "2026-09-09T00:05:00Z"
    raw = json.dumps(events).encode()
    sidecar = json.dumps({"acquired_at_utc": captured_at}).encode()
    (tmp_path / "raw.json").write_bytes(raw)
    (tmp_path / "raw.meta.json").write_bytes(sidecar)
    if not confirmed:
        scoreboard["events"].pop()
    # Partial confirmations must preserve the same immutable-history gate.
    from dataclasses import replace
    compatibility_calls = []
    monkeypatch.setattr(refresh, "require_prospective_kickoff_compatibility",
                        lambda schedule, **kw: compatibility_calls.append(schedule))

    def espn(url):
        calls.append("ESPN")
        return json.dumps(scoreboard).encode()

    monkeypatch.setattr(verification, "_espn_scoreboard", espn)
    monkeypatch.setattr(verification, "acquire_espn_evidence", lambda url: (espn(url), "2026-09-09T00:05:01Z"))
    from datetime import datetime

    from nfl_edge.live import active_input_recovery_2026 as recovery

    class RecoveryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat("2026-09-09T00:05:02+00:00")

    monkeypatch.setattr(recovery, "datetime", RecoveryClock)
    config = replace(_config(tmp_path), prospective_dir=tmp_path / "prospective-runtime")
    outcome, summary = refresh.run_refresh(config)
    assert len(compatibility_calls) == 1
    assert summary["provider_request_count"] == 1
    assert summary["credits_consumed"] == 3
    assert summary["credits_remaining"] == 97
    assert summary["credits_consumed"] == 3
    assert summary["credits_remaining"] == 97
    assert calls[:5] == ["sleeper", "score", "provider", "ESPN", "score"]
    assert calls.count("provider") == calls.count("ESPN") == 1
    run_dir = config.run_root / summary["run_id"]
    report = json.loads((run_dir / "schedule-reconciliation.json").read_text())
    assert report["odds_acquired_at_utc"] == captured_at
    assert report["odds_response_sha256"] == hashlib.sha256(raw).hexdigest()
    assert (tmp_path / "raw.json").read_bytes() == raw
    assert (tmp_path / "raw.meta.json").read_bytes() == sidecar
    if confirmed:
        assert outcome is refresh.RefreshOutcome.SUCCESS
        assert calls[5] == "normalize"
        assert calls.count("score") == 2  # Reconciliation invalidates the tentative score.
        assert report["status"] == "KICKOFF_CONFIRMED"
        assert (run_dir / "reconciled-schedule.json").is_file()
    else:
        assert outcome is refresh.RefreshOutcome.SUCCESS
        assert report["status"] == "GAMES_QUARANTINED"
        revised = json.loads((run_dir / "reconciled-schedule.json").read_text())
        assert set(revised["input_failures"]) == {"2026_01_PIT_PHI"}
        assert report["confirmed_game_ids"] == ["2026_01_JAX_NYG"]
        assert "publish" in calls


def test_missing_provider_configuration_records_no_request(monkeypatch, tmp_path):
    acquire = refresh.acquire_live_response
    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(refresh, "acquire_live_response", acquire)
    monkeypatch.delenv("ODDS_API_KEY", raising=False)
    outcome, summary = refresh.run_refresh(_config(tmp_path))
    assert outcome is refresh.RefreshOutcome.MARKET_ACQUISITION_FAILED
    assert summary["provider_request_count"] == 0
    assert summary["credits_consumed"] is None


def test_replayed_success_is_not_a_native_selector_proof(tmp_path):
    from nfl_edge.live.product_state_2026 import _successful_selector_proofs

    for mode in ("LIVE", "REPLAY"):
        root = tmp_path / mode
        (root / "product").mkdir(parents=True)
        (root / "run-status.json").write_text(json.dumps({"outcome": "SUCCESS", "execution_mode": mode}))
        (root / "product/deterministic-proof.json").write_text("{}")
    assert [path.parents[1].name for path, _ in _successful_selector_proofs(tmp_path)] == ["LIVE"]


def test_started_game_replay_reuses_football_and_retains_both_raw_captures(monkeypatch, tmp_path):
    from dataclasses import replace

    live_load_capture = refresh.load_capture
    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    schedule, events, scoreboard = kickoff_sources(week_number=1)
    active = refresh.resolve_active_schedule()
    active.payload = schedule
    monkeypatch.setattr(refresh, "resolve_active_schedule", lambda *a, **kw: active)
    monkeypatch.setattr(refresh, "load_capture", live_load_capture)
    monkeypatch.setattr(verification, "_espn_scoreboard", lambda *_: pytest.fail("unexpected network"))
    events[0]["commence_time"] = "2026-11-22T18:15:28Z"
    events[1]["commence_time"] = "2026-11-22T21:25:00Z"

    espn_file = tmp_path / "saved-espn.json"
    espn_raw = json.dumps(scoreboard).encode()
    espn_file.write_bytes(espn_raw)
    config = replace(
        _config(tmp_path, live=False), prediction_as_of_utc="2026-11-22T19:00:00Z",
        espn_response=espn_file,
    )
    raw = json.dumps(events).encode()
    config.market_response.write_bytes(raw)
    config.market_response.with_suffix(".meta.json").write_text(json.dumps({
        "acquired_at_utc": "2026-11-22T19:01:00Z", "response_sha256": hashlib.sha256(raw).hexdigest(),
        "credits_consumed": 3, "credits_remaining": 446,
    }))

    original_normalizer = refresh.normalize_market_snapshot

    def observe_normalization(**kwargs):
        assert kwargs["schedule"]["games"] == schedule["games"]
        assert set(kwargs["schedule"]["input_failures"]) == {"2026_01_JAX_NYG"}
        assert kwargs["schedule"]["input_failures"]["2026_01_JAX_NYG"][0]["reason_code"] == "KICKOFF_UNCERTAIN"
        assert len(kwargs["events"]) == 2
        assert [row["game_id"] for row in kwargs["started_game_exclusions"]] == ["2026_01_JAX_NYG"]
        return original_normalizer(**kwargs)

    monkeypatch.setattr(refresh, "normalize_market_snapshot", observe_normalization)
    outcome, summary = refresh.run_refresh(config)
    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert calls.count("score") == 2  # Reconciliation invalidates the tentative score.
    assert summary["schedule_reconciliation_status"] == "STARTED_GAMES_EXCLUDED"
    assert summary["credits_consumed"] == summary["provider_request_count"] == 0
    assert summary["capture_credits_consumed"] == 3 and summary["capture_credits_remaining"] == 446
    run = config.run_root / summary["run_id"]
    assert (run / "raw" / config.market_response.name).read_bytes() == raw
    assert (run / "raw/espn-scoreboard.json").read_bytes() == espn_raw
    assert json.loads((run / "reconciled-schedule.json").read_text())["input_failures"]

@pytest.mark.parametrize("defect", ["bootstrap artifact", "shared history", "feature contract"])
def test_shared_scoring_preparation_failure_is_zero_cost(monkeypatch, tmp_path, defect):
    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    from nfl_edge.live import scorer_2026 as scorer
    monkeypatch.setattr(refresh, "prepare_week", scorer.prepare_week)
    monkeypatch.setattr(scorer, "load_schedule", lambda path: kickoff_sources(week_number=1)[0])
    def fail(*a, **kw):
        raise RuntimeError(defect)
    if defect == "feature contract":
        monkeypatch.setattr(scorer, "bootstrap_entering_2026_state", lambda root: object())
        monkeypatch.setattr(scorer, "build_live_week_features", fail)
    else:
        monkeypatch.setattr(scorer, "bootstrap_entering_2026_state", fail)
    outcome, summary = refresh.run_refresh(_config(tmp_path))
    assert outcome is refresh.RefreshOutcome.SCORING_FAILED
    assert summary["provider_request_count"] == 0
    assert "provider" not in calls and "publish" not in calls

def test_scoring_failure_after_reconcile_discards_tentative_and_never_publishes(monkeypatch, tmp_path):
    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    def reconcile(schedule, events, **kwargs):
        revised = json.loads(json.dumps(schedule))
        revised['schedule_version'] += '_RECONCILED'
        return revised, {'status': 'KICKOFF_CONFIRMED'}
    monkeypatch.setattr(refresh, 'reconcile_market_kickoffs', reconcile)
    def score(**kwargs):
        calls.append('score')
        if calls.count('score') == 2:
            raise RuntimeError('post-reconcile scoring failed')
        return {'games': [{'id': 'g'}], 'snapshot_sha256': 'a' * 64}
    monkeypatch.setattr(refresh, 'score_week', score)
    outcome, summary = refresh.run_refresh(_config(tmp_path))
    assert outcome is refresh.RefreshOutcome.SCORING_FAILED
    assert calls == ['sleeper', 'score', 'provider', 'score']
    assert summary['provider_request_count'] == 1
    assert summary.get('football_snapshot_sha256') is None
    assert not list((tmp_path / 'runs').glob('*/football/*.json'))

def test_surface_recovery_is_wired_before_final_score_and_history_guard(monkeypatch, tmp_path):
    from dataclasses import replace

    from nfl_edge.live.schedule_materializer_2026 import build_week_schedule
    from nfl_edge.live.surface_authority_2026 import SurfaceAuthority, SurfaceGameInputError
    from tests.live.test_binary_surface_authority_2026 import registry_row

    calls = []
    _wire_success(monkeypatch, tmp_path, calls)
    authority = SurfaceAuthority()
    gid = next(g for g in authority.games if g.startswith('2026_01_'))
    row = dict(registry_row(gid, authority.games[gid]), gametime='13:00', away_rest='7', home_rest='7', roof='outdoors')
    observed = '2026-11-28T18:00:00Z'
    def unresolved(*a):
        raise SurfaceGameInputError('unavailable at first attempt')
    schedule = build_week_schedule([row], season=2026, week=1, observed_at_utc=observed,
        resolve_binary_surface=unresolved, isolate_game_inputs=True)
    active = refresh.resolve_active_schedule()
    active.path.parent.mkdir(parents=True)
    active.path.write_text(json.dumps(schedule))
    active.payload = schedule
    monkeypatch.setattr(refresh, 'resolve_active_schedule', lambda *a, **kw: active)
    scored = []
    original_score = refresh.score_week
    def score(**kw):
        scored.append(json.loads(kw['schedule_path'].read_text()))
        return original_score(**kw)
    monkeypatch.setattr(refresh, 'score_week', score)
    guarded = []
    monkeypatch.setattr(refresh, 'require_prospective_kickoff_compatibility', lambda s, **kw: guarded.append(s))
    config = replace(_config(tmp_path, live=False), prediction_as_of_utc=observed,
                     prospective_dir=tmp_path / 'prospective')
    outcome, summary = refresh.run_refresh(config)
    assert outcome is refresh.RefreshOutcome.SUCCESS
    assert len(scored) == 2
    assert scored[0]['games'][0]['surface'] is None
    assert scored[1]['surface_authority'][gid]['surface_class'] in {'grass', 'artificial'}
    assert len(guarded) == 1
    assert guarded[0] == scored[1]
    assert summary['provider_request_count'] == 0
    assert summary['schedule_reconciliation_status'] is None
