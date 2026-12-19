import json
from copy import deepcopy

import pytest

from nfl_edge.live.input_isolation_2026 import failure
from nfl_edge.live.schedule_verification_2026 import reconcile_live_game_inputs
from tests.live.test_schedule_verification_2026 import kickoff_sources


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr('requests.sessions.Session.request', lambda *a, **k: pytest.fail('network forbidden'))


def sources(tmp_path):
    schedule, odds, espn = kickoff_sources()
    path = tmp_path / 'espn.json'
    path.write_text(json.dumps(espn))
    return schedule, odds, espn, path


@pytest.mark.parametrize('mode', ['missing', 'malformed_provider', 'stale'])
def test_recover_kickoff_with_two_authorities(tmp_path, mode):
    schedule, odds, espn, path = sources(tmp_path)
    gid = '2026_11_JAX_NYG'
    game = next(g for g in schedule['games'] if g['game_id'] == gid)
    expected = odds[0]['commence_time']
    schedule['input_failures'] = {gid: [failure('KICKOFF_UNCERTAIN', detail='old', source_value=None),
                                         failure('REST_INPUT_INVALID', detail='unrelated', source_value=None)]}
    if mode == 'missing':
        game['scheduled_start_utc'] = None
        schedule['source_gamedays'] = {gid: '2026-11-22'}
    else:
        game['scheduled_start_utc'] = expected
    if mode == 'malformed_provider':
        odds[0]['commence_time'] = 'bad'
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    recovered = next(g for g in revised['games'] if g['game_id'] == gid)
    assert recovered['scheduled_start_utc'] == expected
    assert [r['reason_code'] for r in revised['input_failures'][gid]] == ['REST_INPUT_INVALID']
    audit = next(r for r in report['discrepancies'] if r['game_id'] == gid)
    assert audit['recovery_status'] == 'RECOVERED'
    assert audit['espn_event_id'] == espn['events'][0]['id']
    assert audit['verification_record_sha256']
    again, _ = reconcile_live_game_inputs(revised, odds, live=False, espn_response=path)
    assert again == revised


def test_espn_alone_cannot_create_missing_time(tmp_path):
    schedule, odds, _, path = sources(tmp_path)
    gid = schedule['games'][0]['game_id']
    schedule['games'][0]['scheduled_start_utc'] = None
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    schedule['source_gamedays'] = {gid: '2026-11-22'}
    schedule['input_failures'] = {gid: [failure('KICKOFF_UNCERTAIN', detail='missing', source_value=None)]}
    odds[0]['commence_time'] = None
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert next(g for g in revised['games'] if g['game_id'] == gid)['scheduled_start_utc'] is None
    assert report['status'] == 'GAMES_QUARANTINED'


def test_surface_retry_uses_retained_materializer_context(tmp_path):
    from nfl_edge.live.active_input_recovery_2026 import recover_active_surfaces
    from nfl_edge.live.schedule_materializer_2026 import build_week_schedule
    from nfl_edge.live.surface_authority_2026 import SurfaceAuthority, SurfaceGameInputError
    from tests.live.test_binary_surface_authority_2026 import registry_row

    authority = SurfaceAuthority()
    gid = next(g for g in authority.games if g.startswith('2026_01_'))
    row = dict(registry_row(gid, authority.games[gid]), gametime='13:00', away_rest='7', home_rest='7', roof='outdoors')
    observed = '2026-11-28T18:00:00Z'
    def unavailable(*a):
        raise SurfaceGameInputError('temporarily unavailable')
    schedule = build_week_schedule([row], season=2026, week=1, observed_at_utc=observed,
                                   resolve_binary_surface=unavailable, isolate_game_inputs=True)
    schedule['input_failures'][gid].append(failure('REST_INPUT_INVALID', detail='unrelated', source_value=None))
    repaired = recover_active_surfaces(schedule, evidence_root=tmp_path, observed_at_utc=observed)
    assert repaired['games'][0]['surface'] in {'grass', 'artificial'}
    assert repaired['surface_authority'][gid]['identity']['game_id'] == gid
    assert [r['reason_code'] for r in repaired['input_failures'][gid]] == ['REST_INPUT_INVALID']
    assert recover_active_surfaces(repaired, evidence_root=tmp_path, observed_at_utc=observed) == repaired
    conflict = deepcopy(schedule)
    conflict['games'][0]['venue_id'] = 'wrong'
    with pytest.raises(ValueError, match='context'):
        recover_active_surfaces(conflict, evidence_root=tmp_path, observed_at_utc=observed)

def test_repaired_provider_clock_does_not_fabricate_market_offer(tmp_path):
    from nfl_edge.live.markets_2026 import normalize_market_snapshot
    schedule, odds, espn, path = sources(tmp_path)
    game = next(g for g in schedule['games'] if g['away_team'] == 'JAX')
    game['scheduled_start_utc'] = odds[0]['commence_time']
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    odds[0]['commence_time'] = 'bad'
    revised, _ = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    market = normalize_market_snapshot(schedule=revised, events=odds,
        acquired_at_utc='2026-11-18T06:00:00Z', response_sha256='a' * 64)
    assert market['audit']['matched_canonical_games'] == 1


def test_unresolved_replay_is_idempotent(tmp_path):
    schedule, odds, _, path = sources(tmp_path)
    revised, _ = reconcile_live_game_inputs(schedule, odds, live=False)
    again, _ = reconcile_live_game_inputs(revised, odds, live=False)
    assert again == revised

@pytest.mark.parametrize('fault', ['wrong_week', 'reversed', 'duplicate', 'wrong_date'])
def test_shared_espn_identity_conflicts_fail_closed(tmp_path, fault):
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, espn, path = sources(tmp_path)
    first = espn['events'][0]
    if fault == 'wrong_week':
        first['week'] = {'number': 10}
    elif fault == 'reversed':
        first['competitions'][0]['competitors'][0]['homeAway'] = 'home'
    elif fault == 'duplicate':
        espn['events'].append(deepcopy(first))
    else:
        schedule['source_gamedays'] = {'2026_11_JAX_NYG': '2026-11-21'}
    path.write_text(json.dumps(espn))
    with pytest.raises(ScheduleVerificationError):
        reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)


def test_recovery_excludes_game_started_during_acquisition(tmp_path):
    schedule, odds, _, path = sources(tmp_path)
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path,
        prediction_as_of_utc='2026-11-22T17:59:00Z', odds_acquired_at_utc='2026-11-22T18:01:00Z')
    assert all(r['recovery_status'] == 'ALREADY_STARTED_EXCLUDED' for r in report['discrepancies'])
    assert revised['games'] == schedule['games']


def checkpoint_sources(tmp_path, binding='401873069'):
    from nfl_edge.live.historical_schedule_2026 import checkpoint, sha
    schedule, odds, espn, path = sources(tmp_path)
    # A separate immutable canonical checkpoint supplies the missing second authority.
    from nfl_edge.live.schedule_materializer_2026 import build_week_schedule
    from tests.live.test_schedule_materializer_2026 import _row
    row = dict(_row(), game_id='2026_11_JAX_NYG', season='2026', week='11', away_team='JAX', home_team='NYG',
               gameday='2026-11-22', gametime='16:25', stadium='Test Stadium', stadium_id='TEST')
    if binding is not None:
        row['espn'] = binding
    trusted = build_week_schedule([row], season=2026, week=11, observed_at_utc='2026-11-18T05:00:00Z')
    bundle = checkpoint([row], trusted)
    digest = sha(bundle)
    (tmp_path / 'schedule_checkpoints').mkdir()
    (tmp_path / 'schedule_checkpoints' / (digest + '.json')).write_text(json.dumps(bundle))
    (tmp_path / 'settled_evidence_manifest.json').write_text(json.dumps({
        'schema_version': 'nfl-edge-settled-2026-evidence-v1', 'season': 2026, 'active_week': 11,
        'schedule_checkpoints': {'11': digest}}))
    game = next(g for g in schedule['games'] if g['away_team'] == 'JAX')
    game['scheduled_start_utc'] = None
    gid = game['game_id']
    schedule['source_gamedays'] = {gid: '2026-11-22'}
    schedule['input_failures'] = {gid: [failure('KICKOFF_UNCERTAIN', detail='missing', source_value=None)]}
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    odds[0]['commence_time'] = None
    return schedule, odds, espn, path


def test_null_and_provider_missing_can_use_independent_exact_checkpoint(tmp_path):
    schedule, odds, espn, path = checkpoint_sources(tmp_path)
    gid = '2026_11_JAX_NYG'
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path,
        evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
        odds_acquired_at_utc='2026-11-18T06:01:00Z')
    assert next(g for g in revised['games'] if g['game_id'] == gid)['scheduled_start_utc'] == espn['events'][0]['date']

def persist_active_records(tmp_path, revised):
    from nfl_edge.live.active_input_recovery_2026 import _sha
    directory = tmp_path / 'active_kickoff_recoveries'
    directory.mkdir(exist_ok=True)
    for audit in revised['active_kickoff_recovery'].values():
        record = audit['record']
        (directory / (_sha(record['context']) + '.json')).write_text(
            json.dumps({'record': record, 'sha256': _sha(record)}))


@pytest.mark.parametrize('fault', ['missing_all', 'missing_top_week', 'missing_type', 'wrong_event_season',
                                  'wrong_top_week', 'malformed_season'])
def test_fresh_recovery_requires_authoritative_espn_identity(tmp_path, fault):
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, espn, path = sources(tmp_path)
    if fault == 'missing_all':
        for item in [espn, *espn['events']]:
            item.pop('season', None)
            item.pop('week', None)
    elif fault == 'missing_top_week':
        del espn['week']
    elif fault == 'missing_type':
        espn['season'] = {'year': 2026}
    elif fault == 'wrong_event_season':
        espn['events'][0]['season'] = {'year': 2025, 'type': 2}
    elif fault == 'wrong_top_week':
        espn['week'] = {'number': 10}
    else:
        espn['season'] = None
    path.write_text(json.dumps(espn))
    with pytest.raises(ScheduleVerificationError, match='ESPN'):
        reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)


def test_complete_top_level_identity_allows_absent_event_metadata(tmp_path):
    schedule, odds, espn, path = sources(tmp_path)
    for event in espn['events']:
        del event['season'], event['week']
    path.write_text(json.dumps(espn))
    _, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert report['status'] == 'KICKOFF_CONFIRMED'


@pytest.mark.parametrize('fault', ['week', 'missing', 'oversized'])
def test_rehashed_retained_espn_identity_is_revalidated(tmp_path, fault):
    import base64
    import hashlib

    from nfl_edge.live.schedule_verification_2026 import MAX_RESPONSE_BYTES, ScheduleVerificationError
    schedule, odds, _, path = sources(tmp_path)
    revised, _ = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    record = revised['active_kickoff_recovery']['2026_11_JAX_NYG']['record']
    espn = json.loads(base64.b64decode(record['espn']['response_base64']))
    if fault == 'week':
        espn['week']['number'] = 10
        for event in espn['events']:
            event['week']['number'] = 10
    elif fault == 'missing':
        for item in [espn, *espn['events']]:
            item.pop('season', None)
            item.pop('week', None)
    raw = json.dumps(espn).encode()
    if fault == 'oversized':
        raw += b' ' * (MAX_RESPONSE_BYTES + 1 - len(raw))
    record['espn']['response_base64'] = base64.b64encode(raw).decode()
    record['espn']['response_sha256'] = hashlib.sha256(raw).hexdigest()
    persist_active_records(tmp_path, revised)
    with pytest.raises(ScheduleVerificationError, match='persisted'):
        reconcile_live_game_inputs(schedule, odds, live=False, evidence_root=tmp_path)


def test_checkpoint_missing_event_binding_abstains_even_with_hashed_caller_context(tmp_path):
    from nfl_edge.live.active_input_recovery_2026 import source_context
    schedule, odds, _, path = checkpoint_sources(tmp_path, binding=None)
    gid = '2026_11_JAX_NYG'
    schedule['source_context'] = {gid: source_context({'espn': '401873069'}, '2026-11-18T05:00:00Z')}
    revised, _ = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path,
        evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
        odds_acquired_at_utc='2026-11-18T06:01:00Z')
    assert next(g for g in revised['games'] if g['game_id'] == gid)['scheduled_start_utc'] is None


def test_checkpoint_independent_event_binding_rejects_changed_espn_id(tmp_path):
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, espn, path = checkpoint_sources(tmp_path)
    espn['events'][0]['id'] = espn['events'][0]['competitions'][0]['id'] = '999999999'
    path.write_text(json.dumps(espn))
    with pytest.raises(ScheduleVerificationError, match='event identity'):
        reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path,
            evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
            odds_acquired_at_utc='2026-11-18T06:01:00Z')


@pytest.mark.parametrize('fault', ['none', 'fake_checkpoint', 'changed_event', 'missing_bundle'])
def test_retained_checkpoint_binding_revalidated_on_consumption(tmp_path, fault):
    import base64
    import hashlib

    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, _, path = checkpoint_sources(tmp_path)
    kwargs = dict(live=False, evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
                  odds_acquired_at_utc='2026-11-18T06:01:00Z')
    revised, _ = reconcile_live_game_inputs(schedule, odds, espn_response=path, **kwargs)
    record = revised['active_kickoff_recovery']['2026_11_JAX_NYG']['record']
    if fault == 'fake_checkpoint':
        record['independent_checkpoint'] = {'arbitrary': 'nonempty'}
    elif fault == 'changed_event':
        payload = json.loads(base64.b64decode(record['espn']['response_base64']))
        payload['events'][0]['id'] = payload['events'][0]['competitions'][0]['id'] = '999999999'
        raw = json.dumps(payload).encode()
        record['espn'].update(event_id='999999999', response_base64=base64.b64encode(raw).decode(),
                              response_sha256=hashlib.sha256(raw).hexdigest())
    elif fault == 'missing_bundle':
        for bundle in (tmp_path / 'schedule_checkpoints').iterdir():
            bundle.unlink()
    persist_active_records(tmp_path, revised)
    if fault == 'none':
        replay, report = reconcile_live_game_inputs(schedule, odds, **kwargs)
        assert replay['games'] == revised['games']
        assert report['status'] == 'KICKOFF_CONFIRMED'
    else:
        with pytest.raises(ScheduleVerificationError, match='persisted'):
            reconcile_live_game_inputs(schedule, odds, **kwargs)


@pytest.mark.parametrize('altered', [False, True])
def test_embedded_checkpoint_record_revalidated_before_idempotent_return(tmp_path, altered):
    from nfl_edge.live.active_input_recovery_2026 import _sha
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, _, path = checkpoint_sources(tmp_path)
    kwargs = dict(live=False, evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
                  odds_acquired_at_utc='2026-11-18T06:01:00Z')
    revised, _ = reconcile_live_game_inputs(schedule, odds, espn_response=path, **kwargs)
    if altered:
        audit = revised['active_kickoff_recovery']['2026_11_JAX_NYG']
        audit['record']['independent_checkpoint'] = {'arbitrary': 'nonempty'}
        audit['verification_record_sha256'] = _sha(audit['record'])
        with pytest.raises(ScheduleVerificationError, match='checkpoint'):
            reconcile_live_game_inputs(revised, odds, **kwargs)
    else:
        again, _ = reconcile_live_game_inputs(revised, odds, **kwargs)
        assert again == revised


@pytest.mark.parametrize('authority', ['canonical', 'odds'])
def test_known_second_authority_still_checks_available_pinned_event_binding(tmp_path, authority):
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, espn, path = checkpoint_sources(tmp_path)
    gid = '2026_11_JAX_NYG'
    if authority == 'canonical':
        next(g for g in schedule['games'] if g['game_id'] == gid)['scheduled_start_utc'] = espn['events'][0]['date']
        schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    else:
        odds[0]['commence_time'] = espn['events'][0]['date']
    espn['events'][0]['id'] = espn['events'][0]['competitions'][0]['id'] = '999999999'
    path.write_text(json.dumps(espn))
    with pytest.raises(ScheduleVerificationError, match='event identity'):
        reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path,
            evidence_root=tmp_path, prediction_as_of_utc='2026-11-18T06:00:00Z',
            odds_acquired_at_utc='2026-11-18T06:01:00Z')


@pytest.mark.parametrize('fault', ['none', 'missing_season', 'wrong_year', 'wrong_type', 'missing_week',
                                  'partial_event_season'])
def test_authentic_league_metadata_contract(tmp_path, fault):
    import gzip
    from pathlib import Path

    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, _, path = sources(tmp_path)
    payload = json.loads(gzip.decompress((Path(__file__).resolve().parents[1]
                         / 'fixtures/espn_nfl_2026-11-22.json.gz').read_bytes()))
    if fault == 'missing_season':
        del payload['leagues'][0]['season']
    elif fault == 'wrong_year':
        payload['leagues'][0]['season']['year'] = 2025
    elif fault == 'wrong_type':
        payload['leagues'][0]['season']['type']['type'] = 3
    elif fault == 'missing_week':
        del payload['week']
    elif fault == 'partial_event_season':
        del payload['events'][0]['season']['type']
    else:
        for event in payload['events']:
            del event['season'], event['week']
    path.write_text(json.dumps(payload))
    if fault == 'none':
        revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
        assert report['status'] == 'KICKOFF_CONFIRMED'
        persist_active_records(tmp_path, revised)
        _, replay = reconcile_live_game_inputs(schedule, odds, live=False, evidence_root=tmp_path)
        assert replay['status'] == 'KICKOFF_CONFIRMED'
    else:
        with pytest.raises(ScheduleVerificationError, match='ESPN'):
            reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)


def test_fresh_saved_response_byte_limit_is_enforced(tmp_path):
    from nfl_edge.live.schedule_verification_2026 import MAX_RESPONSE_BYTES
    schedule, odds, _, path = sources(tmp_path)
    raw = path.read_bytes()
    path.write_bytes(raw + b' ' * (MAX_RESPONSE_BYTES + 1 - len(raw)))
    revised, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert report['status'] == 'GAMES_QUARANTINED'
    assert revised['games'] == schedule['games']
    assert 'byte limit' in report['espn']['detail']


def test_saved_provenance_record_reuse_and_corruption_are_strict(tmp_path):
    from nfl_edge.live.active_input_recovery_2026 import _sha
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError
    schedule, odds, _, path = sources(tmp_path)
    revised, _ = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    directory = tmp_path / 'active_kickoff_recoveries'
    directory.mkdir()
    for audit in revised['active_kickoff_recovery'].values():
        record = audit['record']
        target = directory / (_sha(record['context']) + '.json')
        target.write_text(json.dumps({'record': record, 'sha256': _sha(record)}))
    replay, report = reconcile_live_game_inputs(schedule, odds, live=False, evidence_root=tmp_path)
    assert replay['games'] == revised['games']
    assert report['status'] == 'KICKOFF_CONFIRMED'
    target.write_text('{}')
    with pytest.raises(ScheduleVerificationError, match='persisted'):
        reconcile_live_game_inputs(schedule, odds, live=False, evidence_root=tmp_path, espn_response=path)

@pytest.mark.parametrize('conflict', [False, True])
def test_surface_retry_exact_checkpoint_and_conflict(tmp_path, monkeypatch, conflict):
    from nfl_edge.live.active_input_recovery_2026 import recover_active_surfaces
    from nfl_edge.live.historical_schedule_2026 import checkpoint, sha
    from nfl_edge.live.schedule_materializer_2026 import build_week_schedule
    from nfl_edge.live.surface_authority_2026 import SurfaceAuthority, SurfaceGameInputError
    from tests.live.test_historical_surface_recovery_2026 import rows
    authority = SurfaceAuthority()
    authority.games = {}
    for source in authority.sources.values():
        if source['retrieved_at_utc']:
            source['retrieved_at_utc'] = '2026-12-31T00:00:00Z'
    monkeypatch.setattr('nfl_edge.live.surface_authority_2026.SurfaceAuthority', lambda: authority)
    row = rows()[0]
    observed = '2026-11-28T18:00:00Z'
    trusted = build_week_schedule([row], season=2026, week=1, observed_at_utc=observed)
    bundle = checkpoint([row], trusted)
    digest = sha(bundle)
    directory = tmp_path / 'schedule_checkpoints'
    directory.mkdir()
    target = directory / (digest + '.json')
    original = json.dumps(bundle)
    target.write_text(original)
    (tmp_path / 'settled_evidence_manifest.json').write_text(json.dumps({
        'schema_version': 'nfl-edge-settled-2026-evidence-v1', 'season': 2026, 'active_week': 1,
        'schedule_checkpoints': {'1': digest}}))
    row['surface'] = ''
    if conflict:
        row['nfl_playing_configuration'] = 'unreviewed temporary field'
    def unavailable(*a):
        raise SurfaceGameInputError('fixture unavailable')
    degraded = build_week_schedule([row], season=2026, week=1, observed_at_utc=observed,
        resolve_binary_surface=unavailable, isolate_game_inputs=True)
    result = recover_active_surfaces(degraded, evidence_root=tmp_path, observed_at_utc=observed)
    gid = result['games'][0]['game_id']
    if conflict:
        assert result['games'][0]['surface'] is None
        assert result['surface_recovery_attempts'][gid]['status'] == 'MANUAL_REVIEW_REQUIRED'
    else:
        assert result['surface_authority'][gid]['basis'] == 'exact_checkpoint'
        assert result['surface_authority'][gid]['checkpoint']['source_checkpoint_sha256'] == digest
    assert target.read_text() == original


def test_live_changed_time_keeps_historical_record_contract(tmp_path, monkeypatch):
    from datetime import datetime

    from nfl_edge.live import active_input_recovery_2026 as active
    from nfl_edge.live import schedule_verification_2026 as verification
    schedule, odds, espn, path = sources(tmp_path)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat('2026-11-18T06:02:00+00:00')
    monkeypatch.setattr(active, 'datetime', Clock)
    monkeypatch.setattr(verification, 'datetime', Clock)
    calls = []
    raw = path.read_bytes()
    monkeypatch.setattr(verification, 'acquire_espn_evidence',
        lambda url: (calls.append(url) or raw, '2026-11-18T06:01:00Z'))
    repaired, report = reconcile_live_game_inputs(schedule, odds, live=True, evidence_root=tmp_path,
        prediction_as_of_utc='2026-11-18T06:00:00Z', odds_acquired_at_utc='2026-11-18T06:00:01Z')
    assert report['status'] == 'KICKOFF_CONFIRMED'
    assert len(calls) == 1
    for game in repaired['games']:
        audit = verification.historical_kickoff_evidence(tmp_path, schedule, game['game_id'],
            game['scheduled_start_utc'], checkpoint_sha256='a' * 64)
        assert audit['verified_before_corrected_kickoff']


def test_authentic_espn_capture_recovers_missing_canonical(tmp_path):
    import gzip
    from pathlib import Path

    schedule, odds, _, path = sources(tmp_path)
    raw = gzip.decompress((Path(__file__).resolve().parents[1]
                           / 'fixtures/espn_nfl_2026-11-22.json.gz').read_bytes())
    path.write_bytes(raw)
    gid = '2026_11_JAX_NYG'
    game = next(g for g in schedule['games'] if g['game_id'] == gid)
    game['scheduled_start_utc'] = None
    schedule['source_gamedays'] = {gid: '2026-11-22'}
    schedule['input_failures'] = {gid: [failure('KICKOFF_UNCERTAIN', detail='missing', source_value=None)]}
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    repaired, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert report['status'] == 'KICKOFF_CONFIRMED'
    assert report['espn']['response_sha256'] == 'cefbc941f6fc0f1b3b584830713411769dc853e9825e16b36adad2c4b04bcfe4'
    assert repaired['active_kickoff_recovery'][gid]['record']['original_kickoff_utc'] is None


def test_partial_recovery_retains_conflict_and_healthy_output(tmp_path):
    schedule, odds, espn, path = sources(tmp_path)
    healthy = deepcopy(schedule['games'][0])
    healthy.update(game_id='2026_11_KC_DEN', away_team='KC', home_team='DEN')
    schedule['games'].append(healthy)
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'], g['game_id']))
    odds.append(dict(id='healthy', away_team='KC', home_team='DEN', commence_time=healthy['scheduled_start_utc']))
    second = espn['events'][1]
    second['date'] = second['competitions'][0]['date'] = '2026-11-22T19:00:00Z'
    path.write_text(json.dumps(espn))
    repaired, report = reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)
    assert report['confirmed_game_ids'] == ['2026_11_JAX_NYG']
    assert set(repaired['input_failures']) == {'2026_11_PIT_PHI'}
    assert next(g for g in repaired['games'] if g['game_id'] == healthy['game_id']) == healthy


def test_surface_with_unknown_source_date_remains_local(tmp_path):
    from nfl_edge.live.active_input_recovery_2026 import recover_active_surfaces
    from nfl_edge.live.schedule_materializer_2026 import build_week_schedule
    from nfl_edge.live.surface_authority_2026 import SurfaceGameInputError
    from tests.live.test_schedule_materializer_2026 import _row

    def unresolved(*a):
        raise SurfaceGameInputError('no date')
    schedule = build_week_schedule([dict(_row(), gameday='bad')], season=2026, week=2,
        observed_at_utc='2026-09-15T21:00:00Z', isolate_game_inputs=True, resolve_binary_surface=unresolved)
    result = recover_active_surfaces(schedule, evidence_root=tmp_path, observed_at_utc='2026-09-15T21:00:00Z')
    assert result['games'] == schedule['games']
    assert result['input_failures'] == schedule['input_failures']


def test_one_recovery_cannot_cross_week_hidden_by_healthy_game(tmp_path):
    from nfl_edge.live.schedule_verification_2026 import ScheduleVerificationError

    schedule, odds, espn, path = sources(tmp_path)
    gid = '2026_11_JAX_NYG'
    next(g for g in schedule['games'] if g['game_id'] == gid)['scheduled_start_utc'] = None
    schedule['input_failures'] = {gid: [failure('KICKOFF_UNCERTAIN', detail='missing', source_value=None)]}
    schedule['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    odds[0]['commence_time'] = '2026-11-29T21:25:00Z'
    espn['events'][0]['date'] = espn['events'][0]['competitions'][0]['date'] = odds[0]['commence_time']
    path.write_text(json.dumps(espn))
    with pytest.raises(ScheduleVerificationError, match='ACTIVE_WEEK_BOUNDARY_CHANGED'):
        reconcile_live_game_inputs(schedule, odds, live=False, espn_response=path)


def test_espn_acquisition_limit_failure_is_local(tmp_path, monkeypatch):
    from nfl_edge.live import schedule_verification_2026 as verification

    schedule, odds, _, _ = sources(tmp_path)
    def unavailable(url):
        raise verification.ScheduleVerificationError('ESPN response exceeded the acquisition limit')
    monkeypatch.setattr(verification, 'acquire_espn_evidence', unavailable)
    repaired, report = reconcile_live_game_inputs(schedule, odds, live=True)
    assert repaired['games'] == schedule['games']
    assert report['status'] == 'GAMES_QUARANTINED'
    assert all(r['recovery_status'] == 'ESPN_UNAVAILABLE' for r in report['discrepancies'])
