from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, timedelta

import pandas as pd
import pytest

from nfl_edge.live import evidence_2026 as ev
from nfl_edge.live.binary_totals_v1 import binary_totals_predictors
from nfl_edge.live.surface_authority_2026 import SurfaceAuthority, SurfaceAuthorityError
from scripts.preflight_upcoming_surface_2026 import inspect_week
from tests.live.test_historical_surface_recovery_2026 import rows, stub_settled_sources

OBSERVED = "2026-11-28T18:00:00Z"


def registry_row(gid, match, surface=""):
    season, week, away, home = match["source_game_id"].split("_")
    return {
        "season": season, "week": str(int(week)), "away_team": away, "home_team": home,
        "game_type": "REG", "game_id": match["source_game_id"], "gameday": match["gameday"],
        "stadium": match["venue_name"], "stadium_id": match["venue_id"],
        "location": "Neutral" if match["neutral"] else "Home", "espn": match["espn_event_id"],
        "surface": surface,
    }


def test_complete_official_registry_resolves_every_scheduled_game_without_espn(monkeypatch):
    monkeypatch.setattr("requests.sessions.Session.request", lambda *_a, **_kw: pytest.fail("network request"))
    authority = SurfaceAuthority()
    assert len(authority.games) == 272
    domestic = {k for k, v in authority.venues.items() if v["scope"] == "domestic_regular"}
    assert len(domestic) == 30
    assert sum(authority.venues[k]["surface_class"] == "grass" for k in domestic) == 16
    assert len({team for k in domestic for team in authority.venues[k]["teams"]}) == 32
    decisions = {gid: authority.resolve(registry_row(gid, match), gid, OBSERVED)
                 for gid, match in authority.games.items()}
    assert {r["physical_venue"] for r in decisions.values()} == set(authority.venues)
    assert sum(r["basis"] == "exact_game" for r in decisions.values()) == 50
    assert sum(r["identity"]["neutral"] for r in decisions.values()) == 9
    assert all(r["surface_class"] == authority.games[gid]["surface_class"] for gid, r in decisions.items())
    assert {decisions[gid]["physical_venue"] for gid in ("2026_01_DAL_NYG", "2026_02_GB_NYJ")} == {
        "nfl-venue-metlife-stadium",
    }


@pytest.mark.parametrize("gid", ["2026_04_IND_WAS", "2026_05_PHI_JAX", "2026_01_CHI_CAR", "2026_01_NYJ_TEN"])
def test_exact_review_overrides_conflicting_source_and_preserves_raw(gid):
    authority = SurfaceAuthority()
    row = registry_row(gid, authority.games[gid], "grass")
    result = authority.resolve(row, gid, OBSERVED)
    assert result["basis"] == "exact_game"
    assert result["source_disagrees"]
    assert result["surface_class"] == "artificial"
    assert result["original_surface"] == row["surface"] == "grass"


def test_known_venue_new_match_and_changed_or_unknown_configuration():
    authority = SurfaceAuthority()
    gid = "2026_13_ARI_CAR"
    row = dict(registry_row("2026_01_CHI_CAR", authority.games["2026_01_CHI_CAR"]),
               week="13", game_id=gid, away_team="ARI", gameday="2026-12-06", espn="")
    assert authority.resolve(row, gid, OBSERVED)["basis"] == "season_venue"
    for replacement, diagnostic in (
        ({"stadium_id": "new-id"}, "mismatched physical"),
        ({"stadium_id": "new-id", "stadium": "Unknown", "surface": "grass"}, "unresolved venue"),
        ({"nfl_playing_configuration": "temporary field"}, "out-of-scope"),
        ({"location": "Neutral"}, "exact configuration"),
        ({"gameday": "2026-09-08"}, "outside verified"),
    ):
        with pytest.raises(SurfaceAuthorityError, match=diagnostic):
            authority.resolve({**row, **replacement}, gid, OBSERVED)
    venue = authority.venues["nfl-venue-bank-of-america-stadium"]
    venue["effective_from"], venue["effective_until"] = "2026-12-06", "2026-12-07"
    assert authority.resolve(row, gid, OBSERVED)["surface_class"] == "artificial"
    with pytest.raises(SurfaceAuthorityError, match="out-of-scope"):
        authority.resolve({**row, "gameday": "2026-12-07"}, gid, OBSERVED)


def test_buffalo_old_venue_is_not_the_verified_new_2026_field():
    authority = SurfaceAuthority()
    gid = "2026_02_DET_BUF"
    game = authority.games[gid]
    row = registry_row(gid, game, "a_turf")
    assert authority.resolve(row, gid, OBSERVED)["surface_class"] == "grass"
    with pytest.raises(SurfaceAuthorityError, match="inactive physical"):
        authority.resolve({**row, "espn_venue_id": "3883"}, gid, OBSERVED)
    with pytest.raises(SurfaceAuthorityError, match="changed date"):
        authority.resolve({**row, "gameday": "2026-09-18"}, gid, OBSERVED)


def test_future_conflict_remains_provisional_and_preflight_is_read_only(monkeypatch):
    monkeypatch.setattr("requests.sessions.Session.request", lambda *_a, **_kw: pytest.fail("network request"))
    authority = SurfaceAuthority()
    week = {gid: match for gid, match in authority.games.items() if gid.startswith("2026_13_")}
    slate = [registry_row(gid, match, "grass" if gid == "2026_13_WAS_TEN" else "")
             for gid, match in week.items()]
    original = deepcopy(slate)
    preflight = inspect_week(slate, week=13, observed=OBSERVED, authority=authority)
    assert preflight["observed_games"] == preflight["expected_games"] == 14
    assert preflight["status"] == "READY_WITH_EVENT_REVALIDATION"
    assert len(preflight["missing_nflverse_fields"]) == 13
    assert preflight["source_disagreements"] == ["2026_13_WAS_TEN"]
    conflict = preflight["games"]["2026_13_WAS_TEN"]
    assert conflict["basis"] == "season_venue" and conflict["event_time_revalidation_required"]
    assert slate == original
    assert inspect_week(slate[:-1], week=13, observed=OBSERVED, authority=authority)["status"] == "BLOCKED"


def test_binary_arm_normalizes_categories_but_keeps_missingness():
    data = pd.DataFrame({"surface_category": ["grass ", "fieldturf", "artificial", "", None, "invalid"],
                         "surface_missing": [0, 0, 0, 0, 1, 0], "other": list(range(6))})
    result = binary_totals_predictors(data)
    assert result["surface_category"].tolist() == ["grass", "artificial", "artificial", "unknown", "unknown", "unknown"]
    pd.testing.assert_frame_equal(data.drop(columns="surface_category"), result.drop(columns="surface_category"))


def test_binary_week12_to_13_preserves_original_checkpoints(tmp_path, monkeypatch):
    authority = SurfaceAuthority()
    authority.games = {}  # Synthetic matchups use independently verified domestic venue defaults.
    source = [
        {**rows()[0], "week": str(week), "game_id": f"2026_{week:02d}_SEA_DEN",
         "gameday": (date(2026, 9, 10) + timedelta(weeks=week - 1)).isoformat()}
        for week in range(1, 14)
    ]
    stub_settled_sources(monkeypatch, source, through_week=12)

    def run(timestamp, binary=True):
        monkeypatch.setattr(ev, "_now", lambda: timestamp)
        return ev.materialize_settled_evidence(
            output_dir=tmp_path, schedule_rows=source, active_as_of_utc=timestamp,
            verify_historical_kickoffs=False, surface_authority=authority if binary else None,
        )
    legacy = run("2026-11-27T12:00:00Z", binary=False)
    legacy_ref = legacy.manifest["schedule_checkpoints"]["12"]
    legacy_path = tmp_path / "schedule_checkpoints" / f"{legacy_ref}.json"
    original = legacy_path.read_bytes()
    source[11]["surface"] = ""
    first = run("2026-11-28T12:00:00Z")
    second = run("2026-11-29T12:00:00Z")
    latest = second.manifest["schedule_checkpoints"]["12"]
    binary_path = tmp_path / "schedule_checkpoints" / f"{latest}.json"
    binary_original = binary_path.read_bytes()
    first_ref = first.manifest["schedule_checkpoints"]["12"]
    assert latest != first_ref and original == legacy_path.read_bytes()
    for path in (binary_path, tmp_path / "schedule_checkpoints" / f"{first_ref}.json"):
        decision = json.loads(path.read_bytes())["schedule"]["surface_authority"]["2026_12_SEA_DEN"]
        assert decision["original_surface"] == ""
        assert decision["surface_class"] == "grass"
    source[11]["surface"] = "grass"
    source[12]["surface"] = ""
    result = run("2026-12-01T13:00:00Z")
    assert result.through_week == 12
    assert result.manifest["schedule_checkpoints"]["12"] == latest
    assert binary_path.read_bytes() == binary_original
    assert original == legacy_path.read_bytes()
    assert ev.load_settled_evidence(tmp_path).through_week == 12


def test_binary_checkpoint_fallback_retains_the_original_on_repeated_omission(tmp_path, monkeypatch):
    authority = SurfaceAuthority()
    authority.games = {}
    for source in authority.sources.values():
        if source["retrieved_at_utc"]:
            source["retrieved_at_utc"] = "2026-12-31T00:00:00Z"
    row = rows()[0]
    monkeypatch.setattr(ev, "_now", lambda: OBSERVED)
    common = dict(output_dir=tmp_path, active_as_of_utc="2026-09-10T16:00:00Z", schedule_rows=[row],
                  verify_historical_kickoffs=False)
    first = ev.materialize_settled_evidence(**common)
    ref = first.manifest["schedule_checkpoints"]["1"]
    original = (tmp_path / "schedule_checkpoints" / f"{ref}.json").read_bytes()
    row["surface"] = ""
    for observed in (OBSERVED, "2026-11-29T18:00:00Z"):
        monkeypatch.setattr(ev, "_now", lambda: observed)
        ev.materialize_settled_evidence(**common, surface_authority=authority)
        active = json.loads((tmp_path / "week1_schedule_v1.json").read_text())
        recovered = active["surface_authority"]["2026_01_SEA_DEN"]
        assert recovered["basis"] == "exact_checkpoint"
        assert recovered["checkpoint"]["source_checkpoint_sha256"] == ref
        assert recovered["surface_class"] == "grass"
        assert (tmp_path / "schedule_checkpoints" / f"{ref}.json").read_bytes() == original


def test_verified_upstream_correction_does_not_rewrite_legacy_checkpoint(tmp_path, monkeypatch):
    authority = SurfaceAuthority()
    authority.games = {}
    source = rows()[:2]
    source[0]["surface"] = "fieldturf"
    stub_settled_sources(monkeypatch, source, through_week=1)
    monkeypatch.setattr(ev, "_now", lambda: OBSERVED)
    common = dict(output_dir=tmp_path, schedule_rows=source, verify_historical_kickoffs=False)
    original = ev.materialize_settled_evidence(**common, active_as_of_utc="2026-09-10T16:00:00Z")
    ref = original.manifest["schedule_checkpoints"]["1"]
    path = tmp_path / "schedule_checkpoints" / f"{ref}.json"
    archived = path.read_bytes()
    source[0]["surface"] = "grass"
    new = ev.materialize_settled_evidence(**common, active_as_of_utc="2026-09-17T16:00:00Z",
                                          surface_authority=authority)
    assert path.read_bytes() == archived
    assert new.manifest["schedule_checkpoints"]["1"] == ref
    reconciliation, = new.manifest["schedule_recovery_decisions"][0]["surface_reconciliations"]
    assert reconciliation["archived_model_surface"] == "fieldturf"
    assert reconciliation["current_authority"]["surface_class"] == "grass"
    assert reconciliation["checkpoint_sha256"] == ref
