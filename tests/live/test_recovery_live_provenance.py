"""Replay-only corrections must be reverified, not promoted to LIVE."""
from datetime import datetime

import pytest
import requests

from nfl_edge.live import active_input_recovery_2026 as active
from nfl_edge.live import schedule_verification_2026 as verification
from tests.live.test_active_input_recovery_2026 import sources


@pytest.mark.parametrize('available', [True, False])
def test_embedded_replay_recovery_requires_live_verification(tmp_path, monkeypatch, available):
    schedule, odds, _, path = sources(tmp_path)
    replay, _ = verification.reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert all(a['record']['evidence_mode'] == 'SAVED_REPLAY'
               for a in replay['active_kickoff_recovery'].values())

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat('2026-11-18T06:02:00+00:00')

    monkeypatch.setattr(active, 'datetime', Clock)
    calls = []

    def acquire(url):
        calls.append(url)
        if not available:
            raise requests.RequestException('unavailable')
        return path.read_bytes(), '2026-11-18T06:01:00Z'

    monkeypatch.setattr(verification, 'acquire_espn_evidence', acquire)
    result, report = verification.reconcile_live_game_inputs(
        replay, odds, live=True, prediction_as_of_utc='2026-11-18T06:00:00Z',
        odds_acquired_at_utc='2026-11-18T06:00:01Z',
    )
    assert len(calls) == 1
    if available:
        assert report['status'] == 'KICKOFF_CONFIRMED'
        assert all(a['record']['evidence_mode'] == 'LIVE'
                   and a['record']['espn']['retrieved_at_utc'] == '2026-11-18T06:01:00Z'
                   for a in result['active_kickoff_recovery'].values())
        assert not result.get('input_failures')
    else:
        assert report['status'] == 'GAMES_QUARANTINED'
        assert set(result['input_failures']) == {g['game_id'] for g in schedule['games']}
        assert all(any(f['reason_code'] == 'KICKOFF_UNCERTAIN' for f in rows)
                   for rows in result['input_failures'].values())


def test_live_promotion_preserves_checkpoint_authority_chain(tmp_path, monkeypatch):
    from tests.live.test_active_input_recovery_2026 import checkpoint_sources

    schedule, odds, _, path = checkpoint_sources(tmp_path)
    timings = dict(prediction_as_of_utc='2026-11-18T06:00:00Z',
                   odds_acquired_at_utc='2026-11-18T06:01:00Z', evidence_root=tmp_path)
    replay, _ = verification.reconcile_live_game_inputs(
        schedule, odds, live=False, espn_response=path, **timings)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat('2026-11-18T06:02:00+00:00')

    monkeypatch.setattr(active, 'datetime', Clock)
    monkeypatch.setattr(verification, 'acquire_espn_evidence',
                        lambda url: (path.read_bytes(), '2026-11-18T06:01:00Z'))
    promoted, _ = verification.reconcile_live_game_inputs(replay, odds, live=True, **timings)
    record = promoted['active_kickoff_recovery']['2026_11_JAX_NYG']['record']
    assert record['original_kickoff_utc'] is None
    assert record['independent_checkpoint']
    for bundle in (tmp_path / 'schedule_checkpoints').iterdir():
        bundle.unlink()
    with pytest.raises(verification.ScheduleVerificationError, match='checkpoint|persisted'):
        verification.reconcile_live_game_inputs(promoted, odds, live=True, **timings)
