"""Runtime capture of already-published NFL EDGE products.

This module is observational only. It does not acquire markets, score football,
evaluate offers, select lanes, change staking, or publish the product itself.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from nfl_edge.prospective.capture_v1 import (
    build_publication_snapshot,
    load_publications,
    write_publication_snapshot,
)
from nfl_edge.prospective.common_v1 import ProspectiveCardError, parse_utc

RUNTIME_CAPTURE_SCHEMA_VERSION = "NFL_EDGE_PROSPECTIVE_CARD_RUNTIME_CAPTURE_V1"


def runtime_publications_dir(
    runtime_root: str | Path,
    *,
    season: int,
    week: int,
) -> Path:
    return Path(runtime_root) / str(int(season)) / f"week-{int(week):02d}" / "publications"


def require_prospective_kickoff_compatibility(
    schedule: Mapping[str, Any], *, runtime_root: str | Path,
) -> None:
    """Prevent a revised slate from conflicting with immutable lane history."""
    season, week = schedule["season"], schedule["week"]
    directory = runtime_publications_dir(runtime_root, season=season, week=week)
    from nfl_edge.live.input_isolation_2026 import validate_failures

    game_ids = [game["game_id"] for game in schedule["games"]]
    if len(game_ids) != len(set(game_ids)):
        raise ProspectiveCardError("duplicate active schedule game identity")
    validate_failures(schedule, set(game_ids))
    kickoffs = {}
    unknown = set()
    for game in schedule["games"]:
        gid = game["game_id"]
        if game["scheduled_start_utc"] is None:
            if not any(row["reason_code"] == "KICKOFF_UNCERTAIN"
                       for row in schedule.get("input_failures", {}).get(gid, [])):
                raise ProspectiveCardError("null kickoff requires explicit game quarantine")
            # Unknown is not a revision of immutable history. This game cannot
            # produce a new actionable lane; retain prior lane evidence verbatim.
            unknown.add(gid)
        else:
            kickoffs[gid] = parse_utc(game["scheduled_start_utc"])
    for publication in load_publications(directory):
        if (publication["season"], publication["week"]) != (season, week):
            raise ProspectiveCardError("prospective publication season or week differs from active schedule")
        for lane_key, lane in publication["lanes"].items():
            game_id = lane.get("game_id")
            if game_id is None:
                continue
            if lane.get("kickoff_at_utc", "MISSING") is None:
                provenance = publication.get("creation_provenance", {})
                if (
                    provenance.get("kickoff_boundary_status") != "INCOMPLETE_KICKOFF_UNCERTAIN"
                    or game_id not in provenance.get("unknown_kickoff_game_ids", [])
                    or lane.get("state") == "BET"
                    or lane.get("recommended_units") != 0
                    or game_id not in set(game_ids)
                ):
                    raise ProspectiveCardError("invalid null kickoff in immutable prospective lane")
                # Non-actionable unknown-time evidence is not a known kickoff
                # assertion and must never become pregame coverage after recovery.
                continue
            if game_id in unknown:
                continue
            if game_id not in kickoffs or parse_utc(lane["kickoff_at_utc"]) != kickoffs[game_id]:
                raise ProspectiveCardError(
                    f"prospective kickoff drift for {lane_key}/{game_id} in {publication['publication_id']}: "
                    f"recorded={lane['kickoff_at_utc']} active={kickoffs.get(game_id)}"
                )


def capture_published_product(
    product: Mapping[str, Any],
    *,
    runtime_root: str | Path,
    published_at_utc: str,
    source_commit_sha: str | None = None,
    capture_mode: str = "NATIVE_PROSPECTIVE",
) -> dict[str, Any]:
    """Capture one product that has already become production-authoritative.

    Re-observing the same canonical source product is idempotent. The first
    immutable capture remains authoritative and later encounters return
    DEDUPLICATED rather than creating another historical observation.
    """
    publication = build_publication_snapshot(
        product,
        published_at_utc=published_at_utc,
        source_commit_sha=source_commit_sha,
        capture_mode=capture_mode,
    )
    target_dir = runtime_publications_dir(
        runtime_root,
        season=int(publication["season"]),
        week=int(publication["week"]),
    )
    path, created = write_publication_snapshot(publication, target_dir)
    return {
        "schema_version": RUNTIME_CAPTURE_SCHEMA_VERSION,
        "status": "CAPTURED" if created else "DEDUPLICATED",
        "publication_id": publication["publication_id"],
        "source_product_version": publication["source_product_version"],
        "source_product_sha256": publication["source_product_sha256"],
        "published_at_utc": publication["published_at_utc"],
        "season": publication["season"],
        "week": publication["week"],
        "runtime_path": str(path),
    }


__all__ = [
    "RUNTIME_CAPTURE_SCHEMA_VERSION",
    "capture_published_product",
    "runtime_publications_dir",
]
