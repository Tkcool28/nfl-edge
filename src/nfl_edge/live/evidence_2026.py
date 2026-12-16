"""Runtime ingestion contract for settled 2026 football evidence.

This module deliberately separates postgame evidence from pregame scoring.
Only fully completed REG weeks strictly before the active week are eligible.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

import polars as pl
import requests

from nfl_edge.contracts.runtime_interfaces_v1 import ExpectedQBResolution
from nfl_edge.features.pipeline import FeatureInputs
from nfl_edge.features.totals_v1.pbp_semantics import REQUIRED_PBP_COLUMNS
from nfl_edge.live.historical_schedule_2026 import (
    HistoricalScheduleError,
    active_surface_resolver,
    binary_surface_resolver,
    checkpoint,
    reuse,
)
from nfl_edge.live.historical_schedule_2026 import (
    sha as checkpoint_sha,
)
from nfl_edge.live.nflverse_2026_identity import (
    NFLVerse2026IdentityError,
    canonical_team,
    normalize_frame,
)
from nfl_edge.live.schedule_materializer_2026 import (
    NFLVERSE_GAMES_URL,
    ScheduleMaterializationError,
    build_week_schedule,
    choose_active_schedule,
    fetch_nflverse_rows,
)
from nfl_edge.live.schedule_verification_2026 import acquire_espn_evidence
from nfl_edge.live.surface_authority_2026 import SurfaceAuthority

PLAYER_STATS_URL = (
    "https://github.com/nflverse/nflverse-data/releases/download/stats_player/stats_player_week_2026.parquet"
)
TEAM_STATS_URL = "https://github.com/nflverse/nflverse-data/releases/download/stats_team/stats_team_week_2026.parquet"
PBP_URL = "https://github.com/nflverse/nflverse-data/releases/download/pbp/play_by_play_2026.parquet"
EVIDENCE_SCHEMA = "nfl-edge-settled-2026-evidence-v1"

# nflverse weekly team/player tables already use the frozen feature builders'
# canonical names. Keep that direct mapping explicit, and reject an upstream
# schema change instead of silently substituting null features.
REQUIRED_TEAM_STAT_COLUMNS = frozenset(
    {
        "game_id",
        "season",
        "week",
        "team",
        "passing_epa",
        "rushing_epa",
        "passing_yards",
        "rushing_yards",
    }
)
REQUIRED_QB_STAT_COLUMNS = frozenset(
    {
        "game_id",
        "season",
        "week",
        "team",
        "player_id",
        "position",
        "attempts",
        "sacks_suffered",
        "passing_epa",
        "passing_cpoe",
        "passing_interceptions",
    }
)


class SettledEvidenceError(RuntimeError):
    """Raised when current-season evidence is incomplete or internally inconsistent."""


@contextmanager
def _evidence_lock(root: Path, *, exclusive: bool):
    """Coordinate the materializer and production reader as one evidence set."""
    import fcntl

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".live-inputs.lock").open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True)
class SettledSeasonEvidence:
    root: Path
    through_week: int
    observed_at_utc: str
    games: pl.DataFrame
    team_stats: pl.DataFrame
    qb_stats: pl.DataFrame
    pbp: pl.DataFrame
    manifest: dict[str, Any]

    def feature_inputs(self) -> FeatureInputs:
        return FeatureInputs(
            games=self.games,
            team_stats=self.team_stats,
            qb_stats=self.qb_stats,
            depth_charts=pl.DataFrame(),
            rosters=pl.DataFrame(),
        )


class SettledActualQBResolver:
    """Postgame-only resolver for advancing future model state.

    Actual starters are never exposed to the same game's live prediction.
    They are consumed only after the complete week is settled.
    """

    def __init__(self, games: pl.DataFrame, *, observed_at_utc: str) -> None:
        self.observed_at_utc = observed_at_utc
        self._games = {str(row["game_id"]): row for row in games.to_dicts()}

    def _side(self, *, game_id: str, team: str, side: str) -> ExpectedQBResolution:
        row = self._games.get(game_id)
        if row is None:
            raise SettledEvidenceError(f"settled QB resolver missing game {game_id}")
        qb_id = str(row.get(f"{side}_qb_id") or "").strip()
        qb_name = str(row.get(f"{side}_qb_name") or "").strip()
        if not qb_id or not qb_name:
            raise SettledEvidenceError(f"settled QB identity missing for {game_id} {side} ({team})")
        identity = f"{game_id}|{team}|{qb_id}|{self.observed_at_utc}".encode()
        provenance = "settled-actual-qb:" + hashlib.sha256(identity).hexdigest()[:24]
        return ExpectedQBResolution(
            team=team,
            game_id=game_id,
            expected_starter=qb_name,
            sleeper_player_id=None,
            canonical_qb_id=qb_id,
            gsis_id=qb_id,
            model_qb_state_id=qb_id,
            depth_designation="POSTGAME_ACTUAL_STARTER",
            injury_status=None,
            source_snapshot_at_utc=self.observed_at_utc,
            provenance_id=provenance,
            resolution_status="RESOLVED",
            freshness_state="FRESH",
            source_warning_state=None,
        ).validate()

    def resolve_game(self, game: Mapping[str, Any]) -> dict[str, Any]:
        game_id = str(game["game_id"])
        return {
            "home": self._side(game_id=game_id, team=str(game["home_team"]), side="home"),
            "away": self._side(game_id=game_id, team=str(game["away_team"]), side="away"),
            "overrides": [],
        }

    def to_product_context(self, resolution: ExpectedQBResolution) -> dict[str, Any]:
        return {
            "team": resolution.team,
            "game_id": resolution.game_id,
            "expected_starter": resolution.expected_starter,
            "sleeper_player_id": None,
            "canonical_qb_id": resolution.canonical_qb_id,
            "gsis_id": resolution.gsis_id,
            "depth_designation": resolution.depth_designation,
            "injury_status": None,
            "source": "NFLVERSE_SETTLED_ACTUAL_QB",
            "source_snapshot_at_utc": resolution.source_snapshot_at_utc,
            "provenance_id": resolution.provenance_id,
            "resolution_status": resolution.resolution_status,
            "freshness": {
                "state": "FRESH",
                "observed_at_utc": self.observed_at_utc,
                "age_seconds": 0.0,
                "threshold_seconds": 0.0,
            },
            "warning_state": None,
            "last_changed_at_utc": None,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _download_parquet(url: str, *, session: requests.Session | None = None) -> tuple[pl.DataFrame, str]:
    client = session or requests.Session()
    response = client.get(url, timeout=60)
    response.raise_for_status()
    raw = response.content
    if not raw:
        raise SettledEvidenceError(f"empty upstream parquet: {url}")
    try:
        frame = pl.read_parquet(io.BytesIO(raw))
    except Exception as exc:  # pragma: no cover - dependency-specific parse errors
        raise SettledEvidenceError(f"cannot parse upstream parquet: {url}") from exc
    return frame, _sha(raw)


def _write_parquet_atomic(path: Path, frame: pl.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
            temp = Path(handle.name)
        frame.write_parquet(temp)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _canonical_games(rows: list[Mapping[str, Any]], *, through_week: int) -> pl.DataFrame:
    selected: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("season") or "") != "2026" or str(row.get("game_type") or "").upper() != "REG":
            continue
        week = int(float(str(row.get("week") or "0")))
        if week < 1 or week > through_week:
            continue
        home_score = row.get("home_score")
        away_score = row.get("away_score")
        if home_score in (None, "") or away_score in (None, ""):
            raise SettledEvidenceError(f"2026 REG Week {week} is not fully settled")
        try:
            away = canonical_team(row.get("away_team"), field="away_team")
            home = canonical_team(row.get("home_team"), field="home_team")
        except NFLVerse2026IdentityError as exc:
            raise SettledEvidenceError(str(exc)) from exc
        selected.append(
            {
                "game_id": f"2026_{week:02d}_{away}_{home}",
                "season": 2026,
                "season_type": "REG",
                "week": week,
                "gameday": str(row.get("gameday") or "")[:10],
                "home_team": home,
                "away_team": away,
                "home_score": int(float(str(home_score))),
                "away_score": int(float(str(away_score))),
                "target_available": True,
                "target_margin": int(float(str(home_score))) - int(float(str(away_score))),
                "target_home_win": int(float(str(home_score))) > int(float(str(away_score))),
                "target_tie": int(float(str(home_score))) == int(float(str(away_score))),
                "target_total_points": int(float(str(home_score))) + int(float(str(away_score))),
                "home_qb_id": str(row.get("home_qb_id") or "").strip() or None,
                "away_qb_id": str(row.get("away_qb_id") or "").strip() or None,
                "home_qb_name": str(row.get("home_qb_name") or "").strip() or None,
                "away_qb_name": str(row.get("away_qb_name") or "").strip() or None,
                "roof_actual": str(row.get("roof") or "").strip().lower() or None,
            }
        )
    frame = pl.DataFrame(selected)
    if through_week == 0:
        return frame
    weeks = sorted(set(frame["week"].to_list())) if frame.height else []
    if weeks != list(range(1, through_week + 1)):
        raise SettledEvidenceError(f"settled 2026 game evidence has week gaps: expected 1..{through_week}, got {weeks}")
    duplicates = frame.group_by("game_id").len().filter(pl.col("len") > 1)
    if duplicates.height:
        raise SettledEvidenceError("settled game evidence has duplicate game_id")
    return frame.sort(["week", "game_id"])


def _filter_stats(
    frame: pl.DataFrame,
    *,
    game_ids: set[str],
    kind: str,
) -> pl.DataFrame:
    required = REQUIRED_QB_STAT_COLUMNS if kind == "player" else REQUIRED_TEAM_STAT_COLUMNS
    missing = sorted(required - set(frame.columns))
    if missing:
        raise SettledEvidenceError(f"{kind} stats missing required columns: {missing}")
    try:
        normalized = normalize_frame(frame, team_columns=("team", "opponent_team"))
    except NFLVerse2026IdentityError as exc:
        raise SettledEvidenceError(str(exc)) from exc
    selected = normalized.filter((pl.col("season") == 2026) & pl.col("game_id").cast(pl.Utf8).is_in(sorted(game_ids)))
    if kind == "player":
        if "position" in selected.columns:
            selected = selected.filter(pl.col("position").cast(pl.Utf8).str.to_uppercase() == "QB")
    return selected


def validate_settled_evidence(
    *,
    games: pl.DataFrame,
    team_stats: pl.DataFrame,
    qb_stats: pl.DataFrame,
    pbp: pl.DataFrame,
    through_week: int,
) -> None:
    if through_week == 0:
        return
    game_ids = set(str(x) for x in games["game_id"].to_list())
    expected_team_keys = {
        (str(row["game_id"]), str(team))
        for row in games.iter_rows(named=True)
        for team in (row["home_team"], row["away_team"])
    }
    actual_team_keys = set(
        (str(row["game_id"]), str(row["team"])) for row in team_stats.select("game_id", "team").iter_rows(named=True)
    )
    if actual_team_keys != expected_team_keys:
        missing = sorted(expected_team_keys - actual_team_keys)
        extra = sorted(actual_team_keys - expected_team_keys)
        raise SettledEvidenceError(f"team-stat coverage drift: missing={missing[:5]} extra={extra[:5]}")
    if not {"game_id", "player_id", "team"}.issubset(qb_stats.columns):
        raise SettledEvidenceError("QB stats contract missing identity columns")
    if qb_stats.filter(pl.col("player_id").is_not_null()).select("game_id", "team", "player_id").is_duplicated().sum():
        raise SettledEvidenceError("QB stats contain duplicate game/team/player rows")
    if "game_id" not in pbp.columns:
        raise SettledEvidenceError("PBP is missing game_id")
    missing_pbp_columns = sorted(set(REQUIRED_PBP_COLUMNS) - set(pbp.columns))
    if missing_pbp_columns:
        raise SettledEvidenceError(f"PBP is missing required totals columns: {missing_pbp_columns}")
    terminal_score_columns = {"total_home_score", "total_away_score"}
    missing_terminal_score_columns = sorted(terminal_score_columns - set(pbp.columns))
    if missing_terminal_score_columns:
        raise SettledEvidenceError(f"PBP is missing required terminal-score columns: {missing_terminal_score_columns}")
    pbp_ids = set(str(x) for x in pbp["game_id"].drop_nulls().unique().to_list())
    missing_pbp = sorted(game_ids - pbp_ids)
    if missing_pbp:
        raise SettledEvidenceError(f"PBP coverage missing completed games: {missing_pbp[:5]}")
    incomplete_pbp = []
    for game in sorted(games.iter_rows(named=True), key=lambda row: str(row["game_id"])):
        game_id = str(game["game_id"])
        game_pbp = pbp.filter(pl.col("game_id").cast(pl.Utf8) == game_id)
        terminal_rows = game_pbp.with_columns(
            pl.col("qtr").cast(pl.Int64, strict=False).alias("_terminal_qtr"),
            pl.col("game_seconds_remaining").cast(pl.Float64, strict=False).alias("_terminal_clock"),
            pl.col("play_id").cast(pl.Int64, strict=False).alias("_terminal_play_id"),
        ).filter(
            (pl.col("_terminal_qtr") >= 4)
            & pl.col("_terminal_clock").is_not_null()
            & pl.col("_terminal_clock").is_finite()
            & (pl.col("_terminal_clock") >= 0.0)
            & pl.col("_terminal_play_id").is_not_null()
        )
        if terminal_rows.is_empty():
            incomplete_pbp.append(game_id)
            continue
        # Use the actual terminal PBP row, not merely a regulation 0:00 row.
        # A Q4 terminal must end at 0:00. An OT terminal (Q5+) may retain time
        # after a walk-off score, but its scoreboard must still match the
        # official final; missing OT PBP therefore fails closed.
        terminal = terminal_rows.sort(["_terminal_qtr", "_terminal_play_id"], descending=[True, True]).row(
            0, named=True
        )
        if int(terminal["_terminal_qtr"]) == 4 and float(terminal["_terminal_clock"]) != 0.0:
            incomplete_pbp.append(game_id)
            continue
        try:
            terminal_home = int(terminal["total_home_score"])
            terminal_away = int(terminal["total_away_score"])
        except (TypeError, ValueError):
            incomplete_pbp.append(game_id)
            continue
        if terminal_home != int(game["home_score"]) or terminal_away != int(game["away_score"]):
            incomplete_pbp.append(game_id)
    if incomplete_pbp:
        raise SettledEvidenceError(
            "PBP completion invariant missing a terminal row matching the official final score for completed games: "
            f"{incomplete_pbp[:5]}"
        )


def _materialize_settled_evidence(
    *,
    output_dir: str | Path,
    active_as_of_utc: str | None = None,
    session: requests.Session | None = None,
    schedule_rows: list[Mapping[str, Any]] | None = None,
    verify_historical_kickoffs: bool = True,
    surface_authority: SurfaceAuthority | None = None,
) -> SettledSeasonEvidence:
    observed = _now()
    active_as_of = active_as_of_utc or observed
    rows = list(schedule_rows) if schedule_rows is not None else fetch_nflverse_rows(session=session)
    root = Path(output_dir)
    resolve_binary = binary_surface_resolver(surface_authority, root, observed) if surface_authority else None
    try:
        active = choose_active_schedule(
            rows,
            season=2026,
            active_as_of_utc=active_as_of,
            observed_at_utc=observed,
            resolve_surface=active_surface_resolver(root, observed),
            resolve_binary_surface=resolve_binary,
        )
    except ScheduleMaterializationError as exc:
        raise ScheduleMaterializationError(
            f"stage=ACTIVE_WEEK_SCHEDULE recovery=REJECTED blocked_stage=PUBLICATION: {exc}"
        ) from exc
    active_week = int(active["week"])
    through_week = active_week - 1

    surface_recoveries = []
    schedules = {}
    # Degraded active context is display-only, never reusable historical evidence.
    bundles = {} if active.get("input_failures") else {active_week: checkpoint(rows, active)}
    decisions = []
    # One bounded request per distinct disputed historical week per materialization.
    acquire_espn = lru_cache(maxsize=17)(acquire_espn_evidence) if verify_historical_kickoffs else None
    # Publish the strictly validated active schedule independently. No evaluator
    # may proceed without the separate complete settled-evidence/state gates.
    _write_json_atomic(root / f"week{active_week}_schedule_v1.json", active)
    schedules[active_week] = active
    for week in range(1, active_week):
        try:
            kickoff_audit = []
            surface_audit = []
            bundle = reuse(
                root, rows, week, acquire_espn=acquire_espn, kickoff_audit=kickoff_audit,
                resolve_binary_surface=resolve_binary, surface_audit=surface_audit,
            )
            if bundle is None:
                try:
                    payload = build_week_schedule(
                        rows, season=2026, week=week, observed_at_utc=observed,
                        resolve_binary_surface=resolve_binary,
                    )
                except ScheduleMaterializationError:
                    bundle = reuse(
                        root, rows, week, allow_reviewed=True,
                        acquire_espn=acquire_espn, kickoff_audit=kickoff_audit,
                        resolve_binary_surface=resolve_binary, surface_audit=surface_audit,
                    )
                    if bundle is None:
                        raise
                    payload = bundle["schedule"]
                    decision = "REVIEWED_IMMUTABLE_ARCHIVE_REPLAY"
                else:
                    bundle = checkpoint(rows, payload)
                    decision = "VERIFIED_SOURCE_REBUILD"
            else:
                payload = bundle["schedule"]
                decision = "HASH_VALIDATED_IMMUTABLE_REPLAY"
        except (ScheduleMaterializationError, HistoricalScheduleError, OSError, ValueError, KeyError) as exc:
            raise SettledEvidenceError(
                f"stage=HISTORICAL_SCHEDULE_METADATA week={week} recovery=REJECTED "
                f"blocked_stage=SETTLED_EVIDENCE_AND_FOOTBALL_STATE: {exc}"
            ) from exc
        schedules[week] = payload
        bundles[week] = bundle
        decisions.append({"week": week, "decision": decision, "checkpoint_sha256": checkpoint_sha(bundle)})
        if kickoff_audit:
            decisions[-1]["kickoff_reconciliations"] = kickoff_audit
        if surface_audit:
            decisions[-1]["surface_reconciliations"] = surface_audit
        _write_json_atomic(root / f"week{week}_schedule_v1.json", payload)
    for payload in schedules.values():
        surface_recoveries.extend(payload.get("surface_recovery", []))

    games = _canonical_games(rows, through_week=through_week)
    if through_week == 0:
        empties = {
            "games": pl.DataFrame(
                {
                    "game_id": [],
                    "season": [],
                    "season_type": [],
                    "week": [],
                }
            ),
            "team_stats": pl.DataFrame(
                {
                    "game_id": [],
                    "season": [],
                    "week": [],
                    "team": [],
                }
            ),
            "qb_stats": pl.DataFrame(
                {
                    "game_id": [],
                    "season": [],
                    "week": [],
                    "team": [],
                    "player_id": [],
                }
            ),
            "pbp": pl.DataFrame({"game_id": []}),
        }
        manifest = {
            "schema_version": EVIDENCE_SCHEMA,
            "season": 2026,
            "active_week": active_week,
            "through_week": 0,
            "observed_at_utc": observed,
            "source_urls": {"schedule": NFLVERSE_GAMES_URL},
            "row_counts": {"games": 0, "team_stats": 0, "qb_stats": 0, "pbp": 0},
        }
        manifest["schedule_checkpoints"] = {str(w): checkpoint_sha(b) for w, b in bundles.items()}
        manifest["schedule_recovery_decisions"] = decisions
        if surface_recoveries:
            manifest["surface_recovery"] = surface_recoveries
        for bundle in bundles.values():
            path = root / "schedule_checkpoints" / f"{checkpoint_sha(bundle)}.json"
            if path.exists():
                if checkpoint_sha(json.loads(path.read_text())) != checkpoint_sha(bundle):
                    raise SettledEvidenceError(f"immutable checkpoint corruption: {path}")
            else:
                _write_json_atomic(path, bundle)
        for name, frame in empties.items():
            _write_parquet_atomic(root / f"settled_{name}.parquet", frame)
        _write_json_atomic(root / "settled_evidence_manifest.json", manifest)
        return _load_settled_evidence(root)

    # Settled schedule construction and active-slate construction must produce
    # exactly the same canonical identity for every revealed week.
    schedule_ids = {
        game["game_id"]
        for week in range(1, through_week + 1)
        for game in schedules[week]["games"]
    }
    game_ids = set(str(x) for x in games["game_id"].to_list())
    if game_ids != schedule_ids:
        raise SettledEvidenceError(
            "canonical settled game IDs differ from canonical schedule IDs: "
            f"settled_only={sorted(game_ids - schedule_ids)[:5]} schedule_only={sorted(schedule_ids - game_ids)[:5]}"
        )
    team_raw, team_sha = _download_parquet(TEAM_STATS_URL, session=session)
    player_raw, player_sha = _download_parquet(PLAYER_STATS_URL, session=session)
    pbp_raw, pbp_sha = _download_parquet(PBP_URL, session=session)
    team_stats = _filter_stats(team_raw, game_ids=game_ids, kind="team")
    qb_stats = _filter_stats(player_raw, game_ids=game_ids, kind="player")
    try:
        pbp_normalized = normalize_frame(pbp_raw, team_columns=("home_team", "away_team", "posteam", "defteam"))
    except NFLVerse2026IdentityError as exc:
        raise SettledEvidenceError(str(exc)) from exc
    pbp = pbp_normalized.filter(pl.col("game_id").cast(pl.Utf8).is_in(sorted(game_ids)))

    validate_settled_evidence(
        games=games,
        team_stats=team_stats,
        qb_stats=qb_stats,
        pbp=pbp,
        through_week=through_week,
    )
    _write_parquet_atomic(root / "settled_games.parquet", games)
    _write_parquet_atomic(root / "settled_team_stats.parquet", team_stats)
    _write_parquet_atomic(root / "settled_qb_stats.parquet", qb_stats)
    _write_parquet_atomic(root / "settled_pbp.parquet", pbp)
    manifest = {
        "schema_version": EVIDENCE_SCHEMA,
        "season": 2026,
        "active_week": active_week,
        "through_week": through_week,
        "observed_at_utc": observed,
        "source_urls": {
            "schedule": NFLVERSE_GAMES_URL,
            "team_stats": TEAM_STATS_URL,
            "player_stats": PLAYER_STATS_URL,
            "pbp": PBP_URL,
        },
        "source_sha256": {
            "team_stats": team_sha,
            "player_stats": player_sha,
            "pbp": pbp_sha,
        },
        "row_counts": {
            "games": games.height,
            "team_stats": team_stats.height,
            "qb_stats": qb_stats.height,
            "pbp": pbp.height,
        },
    }
    # Checkpoints become eligible only after all results/stats/PBP checks pass.
    manifest["schedule_checkpoints"] = {str(w): checkpoint_sha(b) for w, b in bundles.items()}
    manifest["schedule_recovery_decisions"] = decisions
    for bundle in bundles.values():
        path = root / "schedule_checkpoints" / f"{checkpoint_sha(bundle)}.json"
        if path.exists() and checkpoint_sha(json.loads(path.read_text())) != checkpoint_sha(bundle):
            raise SettledEvidenceError(f"immutable checkpoint corruption: {path}")
        if not path.exists():
            _write_json_atomic(path, bundle)
    if surface_recoveries:
        manifest["surface_recovery"] = surface_recoveries
    _write_json_atomic(root / "settled_evidence_manifest.json", manifest)
    return _load_settled_evidence(root)


def materialize_settled_evidence(
    *,
    output_dir: str | Path,
    active_as_of_utc: str | None = None,
    session: requests.Session | None = None,
    schedule_rows: list[Mapping[str, Any]] | None = None,
    verify_historical_kickoffs: bool = True,
    surface_authority: SurfaceAuthority | None = None,
) -> SettledSeasonEvidence:
    root = Path(output_dir)
    with _evidence_lock(root, exclusive=True):
        return _materialize_settled_evidence(
            output_dir=root,
            active_as_of_utc=active_as_of_utc,
            session=session,
            schedule_rows=schedule_rows,
            verify_historical_kickoffs=verify_historical_kickoffs,
            surface_authority=surface_authority,
        )


def _load_settled_evidence(root: str | Path) -> SettledSeasonEvidence:
    base = Path(root)
    manifest_path = base / "settled_evidence_manifest.json"
    if not manifest_path.is_file():
        raise SettledEvidenceError(f"missing settled evidence manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != EVIDENCE_SCHEMA or int(manifest.get("season", -1)) != 2026:
        raise SettledEvidenceError("settled evidence manifest identity drift")
    through_week = int(manifest.get("through_week", -1))
    if not 0 <= through_week <= 17:
        raise SettledEvidenceError("settled evidence through_week is invalid")
    checkpoints = manifest.get("schedule_checkpoints", {})
    for decision in manifest.get("schedule_recovery_decisions", []):
        if decision.get("kickoff_reconciliations"):
            week = decision.get("week")
            if not isinstance(week, int) or not 1 <= week <= through_week or str(week) not in checkpoints:
                raise SettledEvidenceError("stage=HISTORICAL_REPLAY_INTEGRITY: unbound kickoff reconciliation week")
    for raw_week, ref in checkpoints.items():
        week = int(raw_week)
        try:
            bundle_path = base / "schedule_checkpoints" / f"{ref}.json"
            # reuse() validates digest/path, identity and current replay contract.
            if not isinstance(ref, str) or len(ref) != 64 or any(c not in "0123456789abcdef" for c in ref):
                raise HistoricalScheduleError("invalid checkpoint digest")
            bundle = json.loads(bundle_path.read_text())
            checked = reuse(base, bundle["source_rows"], week)
            actual = json.loads((base / f"week{week}_schedule_v1.json").read_text())
            if checked is None or actual != checked["schedule"]:
                raise HistoricalScheduleError("schedule differs from validated checkpoint")
        except (HistoricalScheduleError, OSError, ValueError, KeyError) as exc:
            raise SettledEvidenceError(f"stage=HISTORICAL_REPLAY_INTEGRITY week={week}: {exc}") from exc
    frames = {}
    for name in ("games", "team_stats", "qb_stats", "pbp"):
        path = base / f"settled_{name}.parquet"
        if not path.is_file():
            raise SettledEvidenceError(f"missing settled evidence artifact: {path}")
        frames[name] = pl.read_parquet(path)
        expected = int(manifest.get("row_counts", {}).get(name, -1))
        if frames[name].height != expected:
            raise SettledEvidenceError(f"settled {name} row-count drift")
    validate_settled_evidence(
        games=frames["games"],
        team_stats=frames["team_stats"],
        qb_stats=frames["qb_stats"],
        pbp=frames["pbp"],
        through_week=through_week,
    )
    return SettledSeasonEvidence(
        root=base,
        through_week=through_week,
        observed_at_utc=str(manifest["observed_at_utc"]),
        games=frames["games"],
        team_stats=frames["team_stats"],
        qb_stats=frames["qb_stats"],
        pbp=frames["pbp"],
        manifest=manifest,
    )


def load_settled_evidence(root: str | Path) -> SettledSeasonEvidence:
    base = Path(root)
    with _evidence_lock(base, exclusive=False):
        return _load_settled_evidence(base)
