"""Provenance-bearing, configuration-specific 2026 NFL surface resolution."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path

from .binary_totals_v1 import SURFACE_CLASSES, surface_class
from .nflverse_2026_identity import canonical_game_id, canonical_schedule_game_id

SCHEMA = "NFL_EDGE_BINARY_SURFACE_AUTHORITY_V1"
CHECKSUM = re.compile(r"[0-9a-f]{64}")
REGISTRY_PATH = Path(__file__).resolve().parents[3] / "config/surface_authority_2026_v1/registry.json"


class SurfaceAuthorityError(ValueError):
    """A surface decision cannot be made for the supplied game/configuration."""


class SurfaceGameInputError(SurfaceAuthorityError):
    """Identified game's unresolved venue/configuration; not shared registry corruption."""


def _name(value):
    return " ".join(str(value or "").casefold().split())


def game_context(row, game_id):
    season, week = int(row["season"]), int(row["week"])
    if (season != 2026 or row["game_type"] != "REG"
            or canonical_game_id(row["game_id"]) != game_id
            or canonical_schedule_game_id(row, season=season, week=week) != game_id):
        raise SurfaceAuthorityError(f"{game_id}: canonical NFL game identity mismatch")
    location = _name(row.get("location"))
    if location not in {"home", "neutral"}:
        raise SurfaceAuthorityError(f"{game_id}: unknown site configuration")
    return {
        "game_id": game_id, "gameday": date.fromisoformat(row["gameday"]).isoformat(),
        "venue_id": str(row["stadium_id"]).strip(), "venue_name": str(row["stadium"]).strip(),
        "neutral": location == "neutral",
        "configuration": row.get("nfl_playing_configuration") or None,
    }


def validate_record(record, game):
    original_class = surface_class(record.get("original_surface"))
    basis = record.get("basis")
    sources = record.get("source_ids")
    if (record.get("schema") != SCHEMA or record.get("surface_class") not in SURFACE_CLASSES
            or record["surface_class"] != game["surface"]
            or not CHECKSUM.fullmatch(str(record.get("registry_sha256", "")))
            or basis not in {"exact_game", "season_venue", "exact_checkpoint", "nflverse"}
            or not isinstance(sources, list) or bool(sources) != (basis in {"exact_game", "season_venue"})
            or (basis == "exact_checkpoint") != ("checkpoint" in record)
            or record["original_binary_class"] != original_class
            or record["source_disagrees"] is not (original_class is not None and original_class != game["surface"])
            or not isinstance(record["event_time_revalidation_required"], bool)):
        raise SurfaceAuthorityError(f"{game['game_id']}: invalid binary surface decision")
    identity = record["identity"]
    if any(identity[a] != game[b] for a, b in (
        ("game_id", "game_id"), ("venue_id", "venue_id"),
        ("venue_name", "venue"), ("neutral", "neutral_site"),
    )):
        raise SurfaceAuthorityError(f"{game['game_id']}: binary surface decision identity drift")


class SurfaceAuthority:
    def __init__(self, path: Path = REGISTRY_PATH):
        raw = path.read_bytes()
        self.registry_sha256 = hashlib.sha256(raw).hexdigest()
        self.data = json.loads(raw)
        if self.data["schema"] != SCHEMA or self.data["season"] != 2026:
            raise SurfaceAuthorityError("Unexpected surface registry schema or season")
        self.venues = self.data["venues"]
        self.games = self.data["games"]
        self.sources = self.data["sources"]
        for key, venue in self.venues.items():
            if (venue["surface_class"] not in SURFACE_CLASSES
                    or venue["scope"] not in {"domestic_regular", "exact_only"}
                    or not venue["aliases"] or not venue["nflverse_ids"] or not venue["source_ids"]
                    or any(ref not in self.sources for ref in venue["source_ids"])):
                raise SurfaceAuthorityError(f"{key}: incomplete surface authority")
        for gid, g in self.games.items():
            if (g["venue"] not in self.venues or g["surface_class"] not in SURFACE_CLASSES
                    or canonical_game_id(g["source_game_id"]) != gid
                    or any(ref not in self.sources for ref in g["exact_sources"])):
                raise SurfaceAuthorityError(f"{gid}: invalid game authority binding")

    def _applicable(self, row, context):
        gid, gameday = context["game_id"], context["gameday"]
        if not self.data["season_from"] <= gameday <= self.data["season_through"]:
            raise SurfaceGameInputError(f"{gid}: outside verified regular-season scope")
        vid, name = context["venue_id"], _name(context["venue_name"])
        known = self.games.get(gid)
        if known:
            key = known["venue"]
            venue = self.venues[key]
            observed_pair = vid == known["venue_id"] and name == _name(known["venue_name"])
            alias_pair = vid in venue["nflverse_ids"] and name in map(_name, venue["aliases"])
            if row.get("espn") and str(row["espn"]) != known["espn_event_id"]:
                raise SurfaceAuthorityError(f"{gid}: source event identity mismatch")
            if (known["gameday"] != gameday or known["neutral"] != context["neutral"]
                    or not (observed_pair or alias_pair)):
                raise SurfaceGameInputError(f"{gid}: changed date, venue, event, or site configuration")
        else:
            matches = [(key, venue) for key, venue in self.venues.items()
                       if vid in venue["nflverse_ids"] and name in map(_name, venue["aliases"])]
            if not matches:
                # A known alias or source ID with a different counterpart is
                # ambiguous, even if the upstream surface field is populated.
                if any(vid in v["nflverse_ids"] or name in map(_name, v["aliases"])
                       for v in self.venues.values()):
                    raise SurfaceGameInputError(f"{gid}: mismatched physical stadium alias or source ID")
                return None, None, known
            if len(matches) != 1:
                raise SurfaceGameInputError(f"{gid}: ambiguous physical stadium")
            key, venue = matches[0]
        if any(str(row.get("espn_venue_id") or "") == str(v["espn_venue_id"])
               for v in self.data["inactive_venues"]):
            raise SurfaceGameInputError(f"{gid}: inactive physical stadium ID")
        if key == "nfl-venue-highmark-stadium-new-2026" and not known:
            if name != "new highmark stadium" and str(row.get("espn_venue_id")) != venue["espn_venue_id"]:
                raise SurfaceGameInputError(f"{gid}: old/new Buffalo stadium requires an exact identity")
        if ((venue["effective_from"] and gameday < venue["effective_from"])
                or (venue["effective_until"] and gameday >= venue["effective_until"])
                or (context["configuration"] and context["configuration"] != venue["configuration"])):
            raise SurfaceGameInputError(f"{gid}: changed or out-of-scope NFL configuration")
        if (venue["scope"] == "exact_only" or context["neutral"]) and not (known and known["exact_sources"]):
            raise SurfaceGameInputError(f"{gid}: special or neutral-site game requires exact configuration evidence")
        return key, venue, known

    def resolve(self, row, game_id, observed_at_utc, *, checkpoint=None):
        context = game_context(row, game_id)
        key, venue, game = self._applicable(row, context)
        original = row.get("surface")
        upstream = surface_class(original)
        observed = datetime.fromisoformat(observed_at_utc.replace("Z", "+00:00"))

        def available(refs):
            return [ref for ref in refs if self.sources[ref]["retrieved_at_utc"] and
                    datetime.fromisoformat(self.sources[ref]["retrieved_at_utc"]) <= observed]

        exact = available(game["exact_sources"]) if game else []
        season_default = available(venue["source_ids"]) if venue else []
        if exact:
            resolved, basis, refs = game["surface_class"], "exact_game", exact
        elif season_default and venue["scope"] == "domestic_regular" and not context["neutral"]:
            resolved, basis, refs = venue["surface_class"], "season_venue", season_default
        elif venue and (venue["scope"] == "exact_only" or context["neutral"]):
            raise SurfaceGameInputError(f"{game_id}: exact NFL configuration evidence unavailable as of capture")
        else:
            saved = checkpoint(row, game_id) if checkpoint else None
            if saved is not None:
                resolved, basis, refs = surface_class(saved[0]), "exact_checkpoint", []
            elif upstream and venue:
                resolved, basis, refs = upstream, "nflverse", []
            else:
                status = "missing" if not str(original or "").strip() else "unrecognized"
                raise SurfaceGameInputError(
                    f"{game_id}: unresolved venue or {status} surface; independent verification required"
                )
            if resolved is None:
                raise SurfaceAuthorityError(f"{game_id}: unsupported checkpoint surface classification")

        record = {
            "schema": SCHEMA, "registry_sha256": self.registry_sha256, "identity": context,
            "physical_venue": key, "surface_class": resolved, "original_surface": original,
            "original_binary_class": upstream, "basis": basis, "source_ids": refs,
            "source_disagrees": upstream is not None and upstream != resolved,
            "event_time_revalidation_required": (
                basis == "season_venue" and (game is None or game["status_at_research"] == "pre"
                                             or game["revalidate_conflict_at_event"])
            ),
        }
        if basis == "exact_checkpoint":
            record["checkpoint"] = saved[1]
        return record
