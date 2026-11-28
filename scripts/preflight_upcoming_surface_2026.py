#!/usr/bin/env python3
"""Read-only surface preflight for an explicitly selected upcoming NFL week."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

import requests

from nfl_edge.live.binary_totals_v1 import surface_class
from nfl_edge.live.historical_schedule_2026 import binary_surface_resolver
from nfl_edge.live.nflverse_2026_identity import canonical_schedule_game_id
from nfl_edge.live.schedule_materializer_2026 import (
    _observed_now,
    _utc,
    fetch_nflverse_rows,
)
from nfl_edge.live.schedule_verification_2026 import (
    ScheduleVerificationError,
    _event_rows,
    acquire_espn_evidence,
    espn_week_url,
)
from nfl_edge.live.surface_authority_2026 import SurfaceAuthority


def _espn_annotations(records, raw):
    matchups = {tuple(gid.split("_")[2:]): gid for gid in records}
    events = _event_rows(raw, matchups=matchups)
    by_event = {entry["id"]: entry for entry in json.loads(raw)["events"]
                if isinstance(entry, dict) and "id" in entry}
    for gid, match in events.items():
        game = records[gid]
        if not game.get("expected_espn_event_id") or match["event_id"] != game["expected_espn_event_id"]:
            continue
        venue = by_event[match["event_id"]]["competitions"][0].get("venue") or {}
        if venue.get("id") != game["expected_espn_venue_id"] or not isinstance(venue.get("grass"), bool):
            continue
        reported = "grass" if venue["grass"] else "artificial"
        game["espn_corroboration"] = {"class": reported, "venue_id": venue["id"],
                                     "agrees_with_decision": reported == game.get("surface_class")}


def inspect_week(rows, *, week, observed, authority, evidence_root=None):
    _utc(observed)
    resolve = (binary_surface_resolver(authority, evidence_root, observed) if evidence_root is not None
               else lambda row, gid: authority.resolve(row, gid, observed))
    expected = {gid for gid in authority.games if int(gid.split("_")[1]) == week}
    games = {}
    invalid_rows = []
    for row in rows:
        if str(row.get("season")) != "2026" or row.get("game_type") != "REG" or str(row.get("week")) != str(week):
            continue
        original = row.get("surface")
        try:
            gid = canonical_schedule_game_id(row, season=2026, week=week)
        except ValueError as exc:
            invalid_rows.append(str(exc))
            continue
        if gid in games:
            invalid_rows.append(f"duplicate game {gid}")
            continue
        binding = authority.games.get(gid)
        report = {
            "original_surface": original, "original_binary_class": surface_class(original),
            "missing_nflverse": not str(original or "").strip(),
            "venue": row.get("stadium"), "venue_id": row.get("stadium_id"),
            "expected_espn_event_id": binding["espn_event_id"] if binding else None,
            "expected_espn_venue_id": authority.venues[binding["venue"]]["espn_venue_id"] if binding else None,
        }
        try:
            report.update(resolve(row, gid))
        except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
            report["unresolved"] = str(exc)
        games[gid] = report
    unresolved = [gid for gid, row in games.items() if "unresolved" in row]
    needs_review = [gid for gid, row in games.items() if row.get("event_time_revalidation_required")]
    missing_games = sorted(expected - games.keys())
    ready = bool(games) and not (missing_games or unresolved or invalid_rows)
    return {
        "season": 2026, "week": week, "as_of_utc": observed,
        "registry_sha256": authority.registry_sha256,
        "expected_games": len(expected), "observed_games": len(games),
        "missing_scheduled_games": missing_games,
        "registry_matches": dict(Counter(r["basis"] for r in games.values() if "basis" in r)),
        "missing_nflverse_fields": sorted(gid for gid, row in games.items() if row["missing_nflverse"]),
        "source_disagreements": sorted(gid for gid, row in games.items() if row.get("source_disagrees")),
        "event_time_revalidation": sorted(needs_review),
        "unresolved_venues": sorted(unresolved), "invalid_rows": invalid_rows,
        "ready_for_rollover": ready,
        "status": ("READY_WITH_EVENT_REVALIDATION" if needs_review else "READY") if ready else "BLOCKED",
        "games": games, "paid_provider_requests": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week", required=True, type=int, choices=range(1, 19))
    parser.add_argument("--schedule-csv", type=Path, help="Saved nflverse CSV. Defaults to free nflverse acquisition.")
    parser.add_argument("--as-of-utc", help="Observation time of a saved capture. Defaults to current UTC.")
    parser.add_argument("--evidence-root", type=Path, help="Optional read-only exact-game checkpoint root.")
    parser.add_argument("--corroborate-espn", action="store_true",
                        help="Optionally request one free scoreboard for unresolved/revalidation cases.")
    args = parser.parse_args()
    if args.schedule_csv:
        with args.schedule_csv.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
    else:
        rows = fetch_nflverse_rows()
    observed = args.as_of_utc or _observed_now()
    result = inspect_week(rows, week=args.week, observed=observed, authority=SurfaceAuthority(),
                          evidence_root=args.evidence_root)
    affected = set(result["unresolved_venues"]) | set(result["event_time_revalidation"])
    if args.corroborate_espn and affected:
        try:
            raw, _ = acquire_espn_evidence(espn_week_url(2026, args.week))
            _espn_annotations({gid: result["games"][gid] for gid in affected}, raw)
        except (ScheduleVerificationError, requests.RequestException, KeyError, ValueError, TypeError) as exc:
            result["espn_corroboration_error"] = str(exc)
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["ready_for_rollover"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
