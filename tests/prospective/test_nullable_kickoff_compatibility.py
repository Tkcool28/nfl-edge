"""Prospective history stays immutable while unknown kickoffs abstain."""

from copy import deepcopy

import pytest

from nfl_edge.live.input_isolation_2026 import failure
from nfl_edge.prospective import runtime_v1 as runtime
from nfl_edge.prospective.common_v1 import ProspectiveCardError
from tests.live.test_schedule_verification_2026 import kickoff_sources


def test_null_quarantine_does_not_block_empty_or_existing_history(tmp_path, monkeypatch):
    schedule, _, _ = kickoff_sources()
    game = schedule["games"][0]
    gid = game["game_id"]
    previous = game["scheduled_start_utc"]
    game["scheduled_start_utc"] = None
    schedule["input_failures"] = {gid: [failure("KICKOFF_UNCERTAIN", detail="unconfirmed", source_value=None)]}
    runtime.require_prospective_kickoff_compatibility(schedule, runtime_root=tmp_path)
    publication = {
        "season": schedule["season"],
        "week": schedule["week"],
        "publication_id": "fixture",
        "lanes": {"ml": {"game_id": gid, "kickoff_at_utc": previous}},
    }
    frozen = deepcopy(publication)
    monkeypatch.setattr(runtime, "load_publications", lambda path: [publication])
    runtime.require_prospective_kickoff_compatibility(schedule, runtime_root=tmp_path)
    assert publication == frozen


def test_null_without_typed_quarantine_is_not_accepted(tmp_path):
    schedule, _, _ = kickoff_sources()
    schedule["games"][0]["scheduled_start_utc"] = None
    with pytest.raises((ProspectiveCardError, ValueError), match="quarantine|kickoff"):
        runtime.require_prospective_kickoff_compatibility(schedule, runtime_root=tmp_path)


def test_known_kickoff_conflict_stays_global_even_with_null_neighbor(tmp_path, monkeypatch):
    schedule, _, _ = kickoff_sources()
    null, known = schedule["games"]
    null["scheduled_start_utc"] = None
    schedule["input_failures"] = {
        null["game_id"]: [failure("KICKOFF_UNCERTAIN", detail="unconfirmed", source_value=None)]
    }
    publication = {
        "season": schedule["season"],
        "week": schedule["week"],
        "publication_id": "fixture",
        "lanes": {"ml": {"game_id": known["game_id"], "kickoff_at_utc": "2026-11-22T00:00:00Z"}},
    }
    monkeypatch.setattr(runtime, "load_publications", lambda path: [publication])
    with pytest.raises(ProspectiveCardError, match="prospective kickoff drift"):
        runtime.require_prospective_kickoff_compatibility(schedule, runtime_root=tmp_path)
