"""Materialize the active 2026 NFL regular-season schedule from nflverse."""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

import requests

from .nflverse_2026_identity import NFLVerse2026IdentityError, canonical_team
from .schedule_2026 import DENVER, ROLLOVER_LOCAL_TIME, LiveScheduleError, validate_schedule
from .surface_evidence_2026 import SurfaceEvidenceError, recover_missing_surface
from .venue_structure_2026 import VenueStructure2026Error, structure_for_blank_roof

NFLVERSE_GAMES_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
SOURCE_NAME = "nflverse/nfldata games.csv"
EASTERN = ZoneInfo("America/New_York")


SurfaceRecovery = tuple[str, dict[str, Any]] | None
SurfaceResolver = Callable[[Mapping[str, Any], str, SurfaceRecovery], SurfaceRecovery]
BinarySurfaceResolver = Callable[[Mapping[str, Any], str], dict[str, Any]]


class ScheduleMaterializationError(RuntimeError):
    """Raised when the upstream schedule cannot be materialized safely."""


def _utc(value: str) -> datetime:
    text = str(value)
    if not text.endswith("Z"):
        raise ScheduleMaterializationError("active-as-of must be RFC3339 UTC Z")
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00").astimezone(timezone.utc)
    except ValueError as exc:
        raise ScheduleMaterializationError(f"invalid active-as-of timestamp: {value!r}") from exc


def _required(row: Mapping[str, Any], field: str) -> str:
    value = str(row.get(field) or "").strip()
    if not value:
        raise ScheduleMaterializationError(
            f"nflverse row is missing required {field} "
            f"(season={row.get('season')!r}, week={row.get('week')!r}, "
            f"away={row.get('away_team')!r}, home={row.get('home_team')!r}, "
            f"stadium_id={row.get('stadium_id')!r})"
        )
    return value


def _canonical_team(row: Mapping[str, Any], field: str) -> str:
    try:
        return canonical_team(_required(row, field), field=field)
    except NFLVerse2026IdentityError as exc:
        raise ScheduleMaterializationError(str(exc)) from exc


def _integer(row: Mapping[str, Any], field: str) -> int:
    value = _required(row, field)
    try:
        number = float(value)
        if not number.is_integer():
            raise ValueError("not an integral value")
        return int(number)
    except ValueError as exc:
        raise ScheduleMaterializationError(f"invalid integer {field}={value!r}") from exc


def _kickoff_utc(row: Mapping[str, Any]) -> str:
    gameday = _required(row, "gameday")
    gametime = _required(row, "gametime")
    try:
        local = datetime.fromisoformat(f"{gameday}T{gametime}").replace(tzinfo=EASTERN)
    except ValueError as exc:
        raise ScheduleMaterializationError(f"invalid nflverse gameday/gametime: {gameday} {gametime}") from exc
    return local.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _roof(row: Mapping[str, Any]) -> tuple[str | None, str]:
    value = str(row.get("roof") or "").strip().lower()
    if not value:
        try:
            structure = structure_for_blank_roof(row)
        except VenueStructure2026Error as exc:
            raise ScheduleMaterializationError(str(exc)) from exc
        if structure == "OUTDOOR":
            return "outdoors", structure
        if structure == "FIXED":
            return "dome", structure
        return None, "RETRACTABLE"
    if value == "outdoors":
        return "outdoors", "OUTDOOR"
    if value == "dome":
        return "dome", "FIXED"
    if value in {"open", "closed"}:
        # nflverse's open/closed values identify a retractable-roof venue. The
        # current position is deliberately not carried into the canonical
        # schedule; RoofResolver owns point-in-time roof evidence separately.
        return None, "RETRACTABLE"
    raise ScheduleMaterializationError(f"unsupported nflverse roof value {value!r}")


def _observed_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_week_schedule(
    rows: Iterable[Mapping[str, Any]],
    *,
    season: int,
    week: int,
    observed_at_utc: str,
    resolve_surface: SurfaceResolver | None = None,
    resolve_binary_surface: BinarySurfaceResolver | None = None,
    isolate_game_inputs: bool = False,
) -> dict[str, Any]:
    _utc(observed_at_utc)
    selected = [
        row
        for row in rows
        if str(row.get("season") or "") == str(season)
        and str(row.get("game_type") or "").upper() == "REG"
        and str(row.get("week") or "") == str(week)
    ]
    if not selected:
        raise ScheduleMaterializationError(f"nflverse has no {season} REG Week {week} rows")

    games: list[dict[str, Any]] = []
    surface_recoveries: list[dict[str, Any]] = []
    binary_records: dict[str, Any] = {}
    input_failures: dict[str, Any] = {}
    source_gamedays = {}
    source_contexts = {}
    from .input_isolation_2026 import failure
    for row in selected:
        away = _canonical_team(row, "away_team")
        home = _canonical_team(row, "home_team")
        game_id = f"{season}_{week:02d}_{away}_{home}"
        if "game_id" in row:
            from .nflverse_2026_identity import canonical_game_id
            try:
                source_id = canonical_game_id(row["game_id"])
            except NFLVerse2026IdentityError as exc:
                raise ScheduleMaterializationError(f"source matchup identity mismatch: {exc}") from exc
            if source_id != game_id:
                raise ScheduleMaterializationError("source matchup identity mismatch")
        location = _required(row, "location").lower()
        if location not in {"home", "neutral"}:
            raise ScheduleMaterializationError(f"{game_id}: unknown site configuration {location!r}")
        kickoff = None
        if isolate_game_inputs:
            try:
                kickoff = _kickoff_utc(row)
            except ScheduleMaterializationError as exc:
                kickoff = None
                input_failures.setdefault(game_id, []).append(failure(
                    "KICKOFF_UNCERTAIN", detail=str(exc),
                    source_value={k: row.get(k) for k in ("gameday", "gametime")}))
                try:
                    source_gamedays[game_id] = datetime.strptime(str(row.get("gameday")), "%Y-%m-%d").date().isoformat()
                except ValueError:
                    source_gamedays[game_id] = None
        if resolve_binary_surface is not None:
            from .surface_authority_2026 import SurfaceGameInputError
            try:
                if game_id in source_gamedays and source_gamedays[game_id] is None:
                    raise SurfaceGameInputError(f"{game_id}: surface effective date unresolved")
                decision = resolve_binary_surface(row, game_id)
            except SurfaceGameInputError as exc:
                if not isolate_game_inputs:
                    raise ScheduleMaterializationError(str(exc)) from exc
                input_failures.setdefault(game_id, []).append(failure(
                    "SURFACE_AUTHORITY_UNRESOLVED", detail=str(exc), source_value=row.get("surface")))
                from .active_input_recovery_2026 import source_context
                source_contexts[game_id] = source_context(
                    {**row, "game_id": row.get("game_id", game_id)}, observed_at_utc)
                surface = None
            else:
                binary_records[game_id] = decision
                surface = decision["surface_class"]
        else:
            try:
                recovered = recover_missing_surface(row, canonical_game_id=game_id)
                if resolve_surface is not None:
                    recovered = resolve_surface(row, game_id, recovered)
            except SurfaceEvidenceError as exc:
                raise ScheduleMaterializationError(str(exc)) from exc
            if recovered is None:
                surface = _required(row, "surface").lower()
            else:
                surface, provenance = recovered
                surface_recoveries.append(provenance)
        if not isolate_game_inputs:
            kickoff = _kickoff_utc(row)
        rest = {}
        for field in ("away_rest", "home_rest"):
            try:
                value = _integer(row, field)
                if value < 0:
                    raise ScheduleMaterializationError(f"invalid {field}")
                rest[field] = value
            except ScheduleMaterializationError:
                if not isolate_game_inputs:
                    raise
                rest[field] = None
        if any(value is None for value in rest.values()):
            input_failures.setdefault(game_id, []).append(failure(
                "REST_INPUT_INVALID", detail="Missing or invalid pregame rest",
                source_value={field: row.get(field) for field in rest}))
        try:
            roof_type, roof_structure = _roof(row)
        except ScheduleMaterializationError as exc:
            if not isolate_game_inputs:
                raise
            roof_type, roof_structure = None, None
            input_failures.setdefault(game_id, []).append(failure(
                "ROOF_INPUT_INVALID", detail=str(exc), source_value=row.get("roof")))
        games.append(
            {
                "game_id": game_id,
                "away_team": away,
                "home_team": home,
                "scheduled_start_utc": kickoff,
                "neutral_site": location == "neutral",
                "venue": _required(row, "stadium"),
                "venue_id": _required(row, "stadium_id"),
                "away_rest": rest["away_rest"],
                "home_rest": rest["home_rest"],
                "surface": surface,
                "roof_type": roof_type,
                "roof_structure": roof_structure,
                "context_source_at_utc": observed_at_utc,
            }
        )
    games.sort(key=lambda game: (game["scheduled_start_utc"] or "9999", game["game_id"]))

    payload = {
        "schema_version": "nfl-edge-live-schedule-v1",
        "schedule_version": f"NFLVERSE_{season}_REG_WEEK{week}_{observed_at_utc}",
        "season": season,
        "week": week,
        "source": SOURCE_NAME,
        "source_url": NFLVERSE_GAMES_URL,
        "verified_at_utc": observed_at_utc,
        "context_version": f"NFLVERSE_{season}_REG_WEEK{week}_{observed_at_utc}",
        "context_source": SOURCE_NAME,
        "context_source_url": NFLVERSE_GAMES_URL,
        "context_verified_at_utc": observed_at_utc,
        "context_fields": ["away_rest", "home_rest", "roof", "surface", "stadium_id", "stadium"],
        "market_fields_consumed": [],
        "games": games,
    }
    if source_gamedays:
        payload["source_gamedays"] = source_gamedays
    if surface_recoveries:
        payload["surface_recovery"] = surface_recoveries
    if resolve_binary_surface is not None:
        payload["surface_authority"] = binary_records
    if input_failures:
        payload["input_failures"] = input_failures
    if source_contexts:
        payload["source_context"] = source_contexts
    try:
        return validate_schedule(payload)
    except LiveScheduleError as exc:
        raise ScheduleMaterializationError(str(exc)) from exc


def choose_active_schedule(
    rows: list[Mapping[str, Any]],
    *,
    season: int,
    active_as_of_utc: str,
    observed_at_utc: str,
    resolve_surface: SurfaceResolver | None = None,
    resolve_binary_surface: BinarySurfaceResolver | None = None,
) -> dict[str, Any]:
    now = _utc(active_as_of_utc)
    # Week selection needs only source identity and kickoff time. Requiring
    # complete venue/context data for weeks we are not publishing lets a
    # future incomplete nflverse row block the active betting product.
    by_week: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        if str(row.get("season") or "") != str(season):
            continue
        if str(row.get("game_type") or "").upper() != "REG":
            continue
        raw_week = str(row.get("week") or "")
        try:
            week = int(raw_week)
        except ValueError as exc:
            raise ScheduleMaterializationError(
                f"invalid {season} REG week {raw_week!r}"
            ) from exc
        if not 1 <= week <= 18:
            raise ScheduleMaterializationError(f"invalid {season} REG week {week}")
        by_week.setdefault(week, []).append(row)

    eligible: list[int] = []
    for week, week_rows in by_week.items():
        # Only kickoff coordinates are needed to locate the Tuesday boundary.
        # Surface, rest, roof and venue are validated for the selected week.
        # Date-level source coordinates establish the shared weekly boundary;
        # they are never substituted for an unknown kickoff timestamp.
        days = []
        for row in week_rows:
            try:
                days.append(datetime.strptime(str(row.get("gameday")), "%Y-%m-%d").date())
            except ValueError:
                continue
        if not days:
            raise ScheduleMaterializationError(f"Week {week}: cannot establish shared active-week boundary")
        local = datetime.combine(min(days), ROLLOVER_LOCAL_TIME, tzinfo=DENVER)
        days_since_tuesday = (local.weekday() - 1) % 7
        rollover_date = (local - timedelta(days=days_since_tuesday)).date()
        rollover = datetime.combine(
            rollover_date, ROLLOVER_LOCAL_TIME, tzinfo=DENVER
        ).astimezone(timezone.utc)
        if rollover <= now:
            eligible.append(week)

    if not eligible:
        raise ScheduleMaterializationError(
            f"no {season} regular-season week is active at {active_as_of_utc}"
        )
    # Validate every required field of the *active* slate, and fail closed if
    # it is incomplete after any evidence-backed surface recovery.
    return build_week_schedule(
        by_week[max(eligible)],
        season=season,
        week=max(eligible),
        observed_at_utc=observed_at_utc,
        resolve_surface=resolve_surface,
        resolve_binary_surface=resolve_binary_surface,
        isolate_game_inputs=True,
    )

def fetch_nflverse_rows(*, session: requests.Session | None = None) -> list[dict[str, str]]:
    client = session or requests.Session()
    response = client.get(NFLVERSE_GAMES_URL, timeout=30)
    response.raise_for_status()
    reader = csv.DictReader(io.StringIO(response.text))
    rows = [dict(row) for row in reader]
    if not rows:
        raise ScheduleMaterializationError("nflverse games.csv returned no rows")
    return rows


def _atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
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


def materialize_active_schedule(
    *,
    output_dir: str | Path,
    season: int = 2026,
    active_as_of_utc: str | None = None,
    rows: list[Mapping[str, Any]] | None = None,
) -> tuple[Path, dict[str, Any]]:
    from .historical_schedule_2026 import active_surface_resolver

    observed = _observed_now()
    active_as_of = active_as_of_utc or observed
    source_rows = list(rows) if rows is not None else fetch_nflverse_rows()
    payload = choose_active_schedule(
        source_rows,
        season=season,
        active_as_of_utc=active_as_of,
        observed_at_utc=observed,
        resolve_surface=active_surface_resolver(Path(output_dir), observed),
    )
    path = Path(output_dir) / f"week{int(payload['week'])}_schedule_v1.json"
    _atomic_write(path, payload)
    return path, payload
