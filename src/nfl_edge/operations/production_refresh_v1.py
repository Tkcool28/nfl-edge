"""Bounded twice-daily production refresh orchestration.

This module intentionally composes existing scoring, market, product, and
publication contracts. It owns only ordering, locking, forensic artifacts, and
truthful terminal status; it does not implement model methodology.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from nfl_edge.backend.publication import ProductStore
from nfl_edge.contracts.live_product_v1 import validate_product_snapshot
from nfl_edge.live.evidence_2026 import load_settled_evidence
from nfl_edge.live.markets_2026 import (
    acquire_live_response,
    load_capture,
    market_snapshot_bytes,
    normalize_market_snapshot,
)
from nfl_edge.live.product_2026 import build_product_snapshot, product_snapshot_bytes
from nfl_edge.live.product_state_2026 import advance_live_value_state, load_entering_2026_product_state
from nfl_edge.live.schedule_2026 import resolve_active_schedule
from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
from nfl_edge.live.schedule_verification_2026 import reconcile_live_game_inputs as reconcile_market_kickoffs
from nfl_edge.live.scorer_2026 import canonical_snapshot_bytes, football_snapshot_hash, prepare_week, score_week
from nfl_edge.live.sleeper_qb import DEFAULT_OVERRIDES, SleeperExpectedQBResolver, SleeperQBSource, load_overrides
from nfl_edge.live.state_advancement_2026 import advance_entering_state_through_settled_weeks
from nfl_edge.prospective.runtime_v1 import capture_published_product, require_prospective_kickoff_compatibility


class RefreshOutcome(str, Enum):
    SUCCESS = "SUCCESS"
    LOCKED = "LOCKED"
    SCHEDULE_NOT_READY = "SCHEDULE_NOT_READY"
    FOOTBALL_STATE_NOT_READY = "FOOTBALL_STATE_NOT_READY"
    SLEEPER_NOT_READY = "SLEEPER_NOT_READY"
    SCORING_FAILED = "SCORING_FAILED"
    MARKET_ACQUISITION_FAILED = "MARKET_ACQUISITION_FAILED"
    MARKET_NORMALIZATION_FAILED = "MARKET_NORMALIZATION_FAILED"
    MATERIALIZATION_FAILED = "MATERIALIZATION_FAILED"
    PUBLICATION_FAILED = "PUBLICATION_FAILED"


EXIT_CODES = {
    RefreshOutcome.SUCCESS: 0,
    RefreshOutcome.LOCKED: 75,
    RefreshOutcome.SCHEDULE_NOT_READY: 19,
    RefreshOutcome.FOOTBALL_STATE_NOT_READY: 20,
    RefreshOutcome.SLEEPER_NOT_READY: 21,
    RefreshOutcome.SCORING_FAILED: 21,
    RefreshOutcome.MARKET_ACQUISITION_FAILED: 22,
    RefreshOutcome.MARKET_NORMALIZATION_FAILED: 23,
    RefreshOutcome.MATERIALIZATION_FAILED: 24,
    RefreshOutcome.PUBLICATION_FAILED: 25,
}


class RefreshLockedError(RuntimeError):
    """Raised when another production refresh owns the exclusive run lock."""


@dataclass(frozen=True)
class RefreshConfig:
    repository_root: Path
    run_root: Path
    publication_dir: Path
    prediction_as_of_utc: str
    live: bool
    market_response: Path | None = None
    market_metadata: Path | None = None
    prospective_dir: Path | None = None
    schedule_root: Path | None = None
    evidence_root: Path | None = None
    espn_response: Path | None = None


def _utc_now() -> str:
    now = datetime.now(timezone.utc)
    return now.isoformat(timespec="microseconds").replace("+00:00", "Z")


_SECRET_KEY_RE = re.compile(r"(api[-_]?key|authorization|token|secret|password|credential)", re.IGNORECASE)
_SECRET_TEXT_RE = re.compile(
    r"((?:api[-_]?key|authorization|token|secret|password|credential)[\"']?\s*[=:]\s*)(?:\S+)",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (_REDACTED if _SECRET_KEY_RE.search(str(key)) else _redact_value(item)) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        return _SECRET_TEXT_RE.sub(lambda match: match.group(1) + _REDACTED, value)
    return value


def _redact_error(error: BaseException | None) -> str | None:
    if error is None:
        return None
    return _SECRET_TEXT_RE.sub(lambda match: match.group(1) + _REDACTED, str(error))[:500]


def _run_id(now: str) -> str:
    return "refresh-" + now.replace("-", "").replace(":", "").replace("Z", "Z")


def _canonical_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _canonical_bytes(payload)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


@contextmanager
def _exclusive_lock(root: Path) -> Iterator[None]:
    import fcntl

    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".production-refresh.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RefreshLockedError("another production refresh run is active") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _validate_football(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("games"), list) or not payload["games"]:
        raise RuntimeError("football scorer did not create a non-empty canonical games snapshot")
    stored = payload.get("snapshot_sha256")
    if not isinstance(stored, str) or len(stored) != 64 or any(c not in "0123456789abcdef" for c in stored.lower()):
        raise RuntimeError("football scorer snapshot SHA-256 is missing or malformed")
    # Shared identity contract with the scorer: hash excludes snapshot_sha256
    # itself and is independent of file formatting.
    if football_snapshot_hash(payload) != stored:
        raise RuntimeError("football scorer canonical snapshot SHA-256 mismatch")
    return payload


def _validate_sleeper(config: RefreshConfig) -> SleeperQBSource:
    source = SleeperQBSource.load(config.repository_root, prediction_as_of_utc=config.prediction_as_of_utc)
    if source.freshness_state != "FRESH" or source.source_warning_state is not None:
        raise RuntimeError(
            f"Sleeper source is not ready: freshness={source.freshness_state} warning={source.source_warning_state}"
        )
    return source


def run_refresh(config: RefreshConfig) -> tuple[RefreshOutcome, dict[str, Any]]:
    """Execute exactly one staged refresh; only the explicit live branch acquires.

    A successful provider response is persisted by ``acquire_live_response`` before
    any parse or normalization. Every later stage uses that saved response in the
    same run directory and this function never retries the provider.
    """
    if config.live == (config.market_response is not None):
        raise ValueError("provide exactly one of live acquisition or a saved market response")
    started = _utc_now()
    run_id = _run_id(started)
    run_dir = config.run_root / run_id
    summary: dict[str, Any] = {
        "schema_version": "nfl-edge-production-refresh-v1",
        "run_id": run_id,
        "started_at_utc": started,
        "finished_at_utc": None,
        "outcome": None,
        "provider_request_count": 0,
        "credits_consumed": None if config.live else 0,
        "credits_remaining": None,
        "capture_credits_consumed": None,
        "capture_credits_remaining": None,
        "execution_mode": "LIVE" if config.live else "REPLAY",
        "season": None,
        "week": None,
        "schedule_version": None,
        "schedule_path": None,
        "schedule_rollover_at_utc": None,
        "schedule_reconciliation_status": None,
        "completed_2026_blocks": [],
        "football_state_version": None,
        "sleeper_snapshot_id": None,
        "prediction_as_of_utc": config.prediction_as_of_utc,
        "football_snapshot_sha256": None,
        "market_snapshot_version": None,
        "market_snapshot_sha256": None,
        "product_version": None,
        "product_sha256": None,
        "publication_result": None,
        "prospective_capture_result": "DISABLED" if config.prospective_dir is None else "PENDING",
        "prospective_publication_id": None,
        "prospective_source_product_sha256": None,
        "prospective_runtime_path": None,
        "prospective_capture_error_type": None,
        "prospective_capture_error_message": None,
        "error_type": None,
        "error_message": None,
    }

    def finish(outcome: RefreshOutcome, error: BaseException | None = None) -> tuple[RefreshOutcome, dict[str, Any]]:
        summary["outcome"] = outcome.value
        summary["finished_at_utc"] = _utc_now()
        if error is not None:
            summary["error_type"] = type(error).__name__
            summary["error_message"] = _redact_error(error)
        if outcome is RefreshOutcome.SUCCESS:
            summary["publication_result"] = "PUBLISHED"
        _atomic_json(run_dir / "run-status.json", summary)
        _atomic_json(config.run_root / "latest-status.json", summary)
        return outcome, summary

    def record_provider_dispatch() -> None:
        summary["provider_request_count"] = 1

    try:
        with _exclusive_lock(config.run_root):
            try:
                run_dir.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                # Subsecond uniqueness via a disambiguating suffix; the lock already
                # serializes runs, so this only guards same-second re-entry.
                for suffix in range(1, 100):
                    candidate = config.run_root / (run_id + f"-{suffix:02d}")
                    try:
                        candidate.mkdir(parents=True, exist_ok=False)
                    except FileExistsError:
                        continue
                    run_id = candidate.name
                    run_dir = candidate
                    break
                else:
                    raise RuntimeError("could not allocate a unique run directory within the same second")
                summary["run_id"] = run_id

            try:
                active_schedule = resolve_active_schedule(
                    config.repository_root,
                    prediction_as_of_utc=config.prediction_as_of_utc,
                    schedule_root=config.schedule_root,
                )
                schedule = active_schedule.payload
                schedule_path = active_schedule.path
                summary.update(
                    season=active_schedule.season,
                    week=active_schedule.week,
                    schedule_version=str(schedule["schedule_version"]),
                    schedule_path=str(schedule_path),
                    schedule_rollover_at_utc=active_schedule.rollover_at_utc,
                )
                _atomic_json(
                    run_dir / "active-schedule.json",
                    {
                        "season": active_schedule.season,
                        "week": active_schedule.week,
                        "schedule_version": str(schedule["schedule_version"]),
                        "schedule_path": str(schedule_path),
                        "rollover_at_utc": active_schedule.rollover_at_utc,
                    },
                )
            except Exception as exc:
                return finish(RefreshOutcome.SCHEDULE_NOT_READY, exc)

            advanced_state = None
            prior_live_inputs = None
            evidence = None
            if active_schedule.week > 1:
                try:
                    if config.evidence_root is None:
                        raise RuntimeError("active Week > 1 requires --evidence-root with settled prior-week evidence")
                    evidence = load_settled_evidence(config.evidence_root)
                    advanced_state = advance_entering_state_through_settled_weeks(
                        repository_root=config.repository_root,
                        active_schedule_path=active_schedule.path,
                        evidence=evidence,
                    )
                    prior_live_inputs = evidence.feature_inputs()
                    summary.update(
                        completed_2026_blocks=list(advanced_state.completed_2026_blocks),
                        football_state_version=advanced_state.state_version,
                    )
                    _atomic_json(run_dir / "advanced-football-state.json", advanced_state.summary())
                except Exception as exc:
                    return finish(RefreshOutcome.FOOTBALL_STATE_NOT_READY, exc)

            try:
                sleeper = _validate_sleeper(config)
                summary["sleeper_snapshot_id"] = sleeper.snapshot_id
                _atomic_json(
                    run_dir / "sleeper-source.json",
                    {
                        "snapshot_id": sleeper.snapshot_id,
                        "observed_at_utc": sleeper.observed_at_utc,
                        "freshness": sleeper.freshness_contract(),
                        "source_warning_state": sleeper.source_warning_state,
                    },
                )
            except Exception as exc:
                return finish(RefreshOutcome.SLEEPER_NOT_READY, exc)

            football_path = (
                run_dir / "football" / f"NFL_EDGE_{active_schedule.season}_WEEK{active_schedule.week}_FOOTBALL_V1.json"
            )
            def score_schedule(path: Path, output: Path) -> dict[str, Any]:
                snapshot = score_week(
                    repository_root=config.repository_root,
                    prediction_as_of_utc=config.prediction_as_of_utc,
                    resolver=resolver,
                    schedule_path=path,
                    entering_state=advanced_state,
                    prior_live_inputs=prior_live_inputs,
                )
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(canonical_snapshot_bytes(snapshot))
                checked = _validate_football(output)
                summary["football_snapshot_sha256"] = _sha256(output)
                return checked

            try:
                overrides = load_overrides(config.repository_root / DEFAULT_OVERRIDES)
                resolver = SleeperExpectedQBResolver(sleeper, overrides=overrides)
                prepared = prepare_week(
                    repository_root=config.repository_root,
                    prediction_as_of_utc=config.prediction_as_of_utc,
                    resolver=resolver, schedule_path=schedule_path,
                    entering_state=advanced_state, prior_live_inputs=prior_live_inputs,
                )
                advanced_state = prepared["state"]
                # Tentative only: verify every no-cost model adapter before paid acquisition.
                # Known quarantines are filtered by score_week; nothing is published yet.
                football = score_schedule(schedule_path, football_path)
                tentative_schedule = json.loads(json.dumps(schedule))
            except Exception as exc:
                return finish(RefreshOutcome.SCORING_FAILED, exc)

            # Selector trust and settled entering-state gates precede acquisition.
            # The tentative score is not actionable until reconciliation succeeds.
            try:
                decision_state = load_entering_2026_product_state(
                    config.repository_root / "data/live/2026/entering_product_state_v1.json"
                )
                if active_schedule.week > 1:
                    assert evidence is not None
                    selector_recovery: list[dict[str, Any]] = []
                    decision_state["value_state"] = advance_live_value_state(
                        entering=decision_state["value_state"],
                        evidence=evidence,
                        run_root=config.run_root,
                        repository_root=config.repository_root,
                        recovery_audit=selector_recovery,
                    )
                    if selector_recovery:
                        summary["selector_recovery"] = selector_recovery
                    summary["selector_state_observations"] = {
                        "moneyline": len(decision_state["value_state"].ml_observations),
                        "spread": len(decision_state["value_state"].spread_observations),
                    }
            except Exception as exc:
                return finish(RefreshOutcome.FOOTBALL_STATE_NOT_READY, exc)

            if config.live:
                try:
                    # This is the only live request. Quota belongs to the successful
                    # HTTP response and survives every later parse or pipeline failure.
                    capture = acquire_live_response(
                        schedule=schedule, output_dir=run_dir / "raw", live=True, on_request=record_provider_dispatch,
                    )
                    summary.update(
                        credits_consumed=capture.credits_consumed,
                        credits_remaining=capture.credits_remaining,
                        capture_credits_consumed=capture.credits_consumed,
                        capture_credits_remaining=capture.credits_remaining,
                    )
                except Exception as exc:
                    return finish(RefreshOutcome.MARKET_ACQUISITION_FAILED, exc)
                try:
                    events, metadata = load_capture(capture.response_path, metadata_path=capture.metadata_path)
                except Exception as exc:
                    return finish(RefreshOutcome.MARKET_NORMALIZATION_FAILED, exc)
                captured_at = metadata["acquired_at_utc"]
            else:
                try:
                    assert config.market_response is not None
                    events, metadata = load_capture(
                        config.market_response,
                        metadata_path=config.market_metadata,
                        fallback_acquired_at_utc=config.prediction_as_of_utc,
                    )
                    captured_at = metadata.get("captured_acquired_at_utc")
                    summary.update(
                        capture_credits_consumed=metadata.get("credits_consumed"),
                        capture_credits_remaining=metadata.get("credits_remaining"),
                    )
                    raw_copy = run_dir / "raw" / config.market_response.name
                    raw_copy.parent.mkdir(parents=True, exist_ok=True)
                    raw_copy.write_bytes(config.market_response.read_bytes())
                    _atomic_json(raw_copy.with_suffix(".meta.json"), _redact_value(dict(metadata)))
                except Exception as exc:
                    return finish(RefreshOutcome.MARKET_ACQUISITION_FAILED, exc)

            started_game_exclusions = []
            schedule_corrected = False
            try:
                from nfl_edge.live.active_input_recovery_2026 import recover_active_surfaces
                schedule = recover_active_surfaces(
                    schedule, evidence_root=(config.evidence_root or config.schedule_root
                                             or config.repository_root / "data/live/2026"),
                    observed_at_utc=config.prediction_as_of_utc,
                )
                schedule, reconciliation = reconcile_market_kickoffs(
                    schedule, events, live=config.live, espn_response=config.espn_response,
                    capture_path=(
                        run_dir / "raw" / "espn-scoreboard.json" if config.live or config.espn_response else None
                    ),
                    evidence_root=config.evidence_root,
                    prediction_as_of_utc=config.prediction_as_of_utc,
                    odds_acquired_at_utc=captured_at,
                )
                if reconciliation is not None:
                    reconciliation["odds_response_sha256"] = metadata["response_sha256"]
                    reconciliation["odds_acquired_at_utc"] = captured_at
                    summary["schedule_reconciliation_status"] = reconciliation["status"]
                    _atomic_json(run_dir / "schedule-reconciliation.json", reconciliation)
                    if reconciliation["status"] not in {
                        "KICKOFF_CONFIRMED", "STARTED_GAMES_EXCLUDED", "GAMES_QUARANTINED",
                    }:
                        raise ScheduleVerificationError(
                            f"{reconciliation['status']}: see schedule-reconciliation.json"
                        )
                    started_game_exclusions = reconciliation.get("started_game_exclusions", [])
                    if started_game_exclusions:
                        summary["started_game_exclusions"] = started_game_exclusions
                schedule_corrected = schedule != tentative_schedule
                if schedule_corrected:
                    if config.prospective_dir is not None:
                        require_prospective_kickoff_compatibility(schedule, runtime_root=config.prospective_dir)
                    schedule_path = (run_dir / "reconciled-schedule.json").resolve()
                    _atomic_json(schedule_path, schedule)
                    summary.update(schedule_path=str(schedule_path), schedule_version=schedule["schedule_version"])
            except Exception as exc:
                return finish(RefreshOutcome.SCHEDULE_NOT_READY, exc)

            try:
                if schedule != tentative_schedule:
                    # Discard the complete tentative result, including newly quarantined games.
                    football_path.unlink(missing_ok=True)
                    summary.pop("football_snapshot_sha256", None)
                    football = score_schedule(schedule_path, football_path)
            except Exception as exc:
                return finish(RefreshOutcome.SCORING_FAILED, exc)

            try:
                market = normalize_market_snapshot(
                    schedule=schedule,
                    events=events,
                    acquired_at_utc=str(metadata["acquired_at_utc"]),
                    response_sha256=str(metadata["response_sha256"]),
                    credits_consumed=metadata.get("credits_consumed"),
                    credits_remaining=metadata.get("credits_remaining"),
                    started_game_exclusions=started_game_exclusions,
                )
                market_path = run_dir / "market" / "NFL_EDGE_LIVE_MARKET_V1.json"
                market_path.parent.mkdir(parents=True, exist_ok=True)
                market_path.write_bytes(market_snapshot_bytes(market))
                summary["market_snapshot_version"] = market.get("market_snapshot_version") or market.get(
                    "snapshot_version"
                )
                summary["market_snapshot_sha256"] = market["snapshot_sha256"]
            except Exception as exc:
                return finish(RefreshOutcome.MARKET_NORMALIZATION_FAILED, exc)

            try:
                product, proof = build_product_snapshot(
                    root=config.repository_root,
                    football_snapshot=football,
                    market_snapshot=market,
                    decision_state=decision_state,
                )
                replay, replay_proof = build_product_snapshot(
                    root=config.repository_root,
                    football_snapshot=football,
                    market_snapshot=market,
                    decision_state=decision_state,
                )
                product_bytes = product_snapshot_bytes(product)
                if product_bytes != product_snapshot_bytes(replay) or proof != replay_proof:
                    raise RuntimeError("deterministic product replay failed")
                validate_product_snapshot(product)
                candidate_path = run_dir / "product" / "NFL_EDGE_PRODUCT_API_V2.json"
                candidate_path.parent.mkdir(parents=True, exist_ok=True)
                candidate_path.write_bytes(product_bytes)
                proof_payload = {
                    **proof,
                    "deterministic_replay": "PASS",
                    "provider_request_count": summary["provider_request_count"],
                }
                _atomic_json(run_dir / "product" / "deterministic-proof.json", proof_payload)
                summary["product_version"] = product["product_version"]
                summary["product_sha256"] = hashlib.sha256(product_bytes).hexdigest()
            except Exception as exc:
                return finish(RefreshOutcome.MATERIALIZATION_FAILED, exc)

            try:
                immutable = ProductStore(config.publication_dir).publish(product)
                if not immutable.is_file():
                    raise RuntimeError("publisher returned missing immutable snapshot")
                current = ProductStore(config.publication_dir).load_latest(required=True)
                if current is None or current["product_version"] != product["product_version"]:
                    raise RuntimeError("published latest product did not match candidate")
                summary["immutable_snapshot"] = str(immutable)
            except Exception as exc:
                return finish(RefreshOutcome.PUBLICATION_FAILED, exc)

            # Prospective evidence is observational and begins only after the product
            # is production-authoritative. Failure here is visible but cannot roll
            # back a successful publication or alter the refresh SUCCESS outcome.
            if config.prospective_dir is not None:
                try:
                    capture = capture_published_product(
                        current,
                        runtime_root=config.prospective_dir,
                        published_at_utc=_utc_now(),
                        capture_mode="NATIVE_PROSPECTIVE" if config.live else "REPO_SIMULATION",
                    )
                    if capture["source_product_sha256"] != summary["product_sha256"]:
                        raise RuntimeError("prospective source product hash did not match published product hash")
                    summary.update(
                        prospective_capture_result=str(capture["status"]),
                        prospective_publication_id=str(capture["publication_id"]),
                        prospective_source_product_sha256=str(capture["source_product_sha256"]),
                        prospective_runtime_path=str(capture["runtime_path"]),
                    )
                except Exception as exc:
                    summary["prospective_capture_result"] = "FAILED"
                    summary["prospective_capture_error_type"] = type(exc).__name__
                    summary["prospective_capture_error_message"] = _redact_error(exc)
            return finish(RefreshOutcome.SUCCESS)
    except RefreshLockedError as exc:
        # A locked invocation creates no run directory and therefore cannot interleave artifacts.
        summary.update(
            outcome=RefreshOutcome.LOCKED.value,
            finished_at_utc=_utc_now(),
            error_type=type(exc).__name__,
            error_message=str(exc),
        )
        return RefreshOutcome.LOCKED, summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--publication-dir", type=Path, required=True)
    parser.add_argument("--prospective-dir", type=Path)
    parser.add_argument("--prediction-as-of-utc", default=_utc_now())
    parser.add_argument("--repository-root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--schedule-root", type=Path)
    parser.add_argument("--evidence-root", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--live", action="store_true")
    source.add_argument("--market-response", type=Path)
    parser.add_argument("--market-metadata", type=Path)
    parser.add_argument("--espn-response", type=Path, help="Saved ESPN scoreboard for replaying a kickoff discrepancy")
    args = parser.parse_args(argv)
    if args.live and args.espn_response is not None:
        parser.error("--espn-response requires --market-response")
    outcome, summary = run_refresh(
        RefreshConfig(
            repository_root=args.repository_root,
            run_root=args.run_root,
            publication_dir=args.publication_dir,
            prediction_as_of_utc=args.prediction_as_of_utc,
            live=args.live,
            market_response=args.market_response,
            market_metadata=args.market_metadata,
            prospective_dir=args.prospective_dir,
            schedule_root=args.schedule_root,
            evidence_root=args.evidence_root,
            espn_response=args.espn_response,
        )
    )
    print(json.dumps(summary, sort_keys=True))
    return EXIT_CODES[outcome]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
