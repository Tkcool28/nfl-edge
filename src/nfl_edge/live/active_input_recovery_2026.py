"""Bounded active-only recovery; never an authority for immutable lane history."""
from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .input_isolation_2026 import failure
from .markets_2026 import LiveMarketError, _normalized_team, _parse_utc
from .schedule_2026 import rollover_at_utc, validate_schedule


def clear_reason(schedule, gid, reason):
    rows = schedule.get('input_failures', {}).get(gid, [])
    remaining = [r for r in rows if r['reason_code'] != reason]
    if remaining:
        schedule['input_failures'][gid] = remaining
    elif gid in schedule.get('input_failures', {}):
        del schedule['input_failures'][gid]


def source_context(row, observed):
    fields = ('season', 'week', 'game_type', 'game_id', 'gameday', 'gametime',
              'away_team', 'home_team', 'stadium', 'stadium_id', 'location', 'roof',
              'surface', 'espn', 'espn_venue_id', 'nfl_playing_configuration')
    body = {'row': {k: row.get(k) for k in fields}, 'observed_at_utc': observed}
    return {**body, 'sha256': _sha(body)}


def _sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _active_event_rows(raw, *, season, week, matchups):
    """Active weekly contract: complete scoreboard identity, consistent event metadata."""
    from . import schedule_verification_2026 as v

    if len(raw) > v.MAX_RESPONSE_BYTES:
        raise ValueError('ESPN response exceeds the byte limit')
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get('events'), list):
        raise ValueError('ESPN response has no events list')
    # Authentic ESPN captures place scoreboard season under leagues[0], with
    # season.type as an object; synthetic/weekly responses also use root season.
    league_season = None
    if 'leagues' in payload:
        leagues = payload['leagues']
        if (not isinstance(leagues, list) or len(leagues) != 1
                or not isinstance(leagues[0], dict)
                or leagues[0].get('id') != '28' or leagues[0].get('slug') != 'nfl'):
            raise ValueError('ESPN ambiguous NFL league identity')
        league_season = leagues[0].get('season')
        if (not isinstance(league_season, dict) or type(league_season.get('year')) is not int
                or league_season['year'] != season or not isinstance(league_season.get('type'), dict)
                or type(league_season['type'].get('type')) is not int
                or league_season['type']['type'] != 2 or league_season['type'].get('id') != '2'):
            raise ValueError('ESPN league season/type identity missing or conflicting')
    if 'season' not in payload and league_season is not None:
        payload = {**payload, 'season': {'year': league_season['year'], 'type': league_season['type']['type']}}
    for index, item in enumerate([payload, *payload['events']]):
        if not isinstance(item, dict):
            raise ValueError('ESPN invalid identity metadata')
        for field, expected in (('season', {'year': season, 'type': 2}), ('week', {'number': week})):
            if index and field not in item:
                continue  # Actual ESPN date scoreboards can omit per-event metadata.
            metadata = item.get(field)
            if not isinstance(metadata, dict) or any(
                    type(metadata.get(key)) is not int or metadata[key] != value
                    for key, value in expected.items()):
                raise ValueError('ESPN season/type/week identity missing or conflicting')
    return v._event_rows(raw, matchups=matchups)


def _read_active_record(path, context, *, evidence_root=None, schedule=None):
    from . import schedule_verification_2026 as v

    try:
        with path.open('rb') as handle:
            stored = handle.read(2 * v.MAX_RESPONSE_BYTES + 1)
    except FileNotFoundError:
        return None
    try:
        if len(stored) > 2 * v.MAX_RESPONSE_BYTES:
            raise ValueError('oversized record')
        envelope = json.loads(stored)
        record = envelope['record']
        if set(envelope) != {'record', 'sha256'} or envelope['sha256'] != _sha(record):
            raise ValueError('record digest mismatch')
        return _validate_active_record(record, context, evidence_root=evidence_root, schedule=schedule)
    except (KeyError, TypeError, ValueError) as exc:
        raise v.ScheduleVerificationError(f'invalid persisted active kickoff evidence: {exc}') from exc


def _validate_active_record(record, context, *, evidence_root=None, schedule=None):
    from . import schedule_verification_2026 as v
    from .historical_schedule_2026 import HistoricalScheduleError

    try:
        if (record['context'] != context
                or record['schema_version'] != 'NFL_EDGE_ACTIVE_KICKOFF_RECOVERY_V1'):
            raise ValueError('record binding mismatch')
        espn = record['espn']
        if len(espn['response_base64']) > 4 * ((v.MAX_RESPONSE_BYTES + 2) // 3):
            raise ValueError('oversized ESPN evidence')
        raw = base64.b64decode(espn['response_base64'], validate=True)
        game = context['game']
        rows = _active_event_rows(raw, season=context['season'], week=context['week'],
                                  matchups={(game['away_team'], game['home_team']): game['game_id']})
        event = rows[game['game_id']]
        if (hashlib.sha256(raw).hexdigest() != espn['response_sha256']
                or event['event_id'] != espn['event_id']
                or event['kickoff_utc'] != record['corrected_kickoff_utc']
                or record['original_kickoff_utc'] != context['game']['scheduled_start_utc']
                or record['authority'] not in {'ODDS_ESPN', 'SCHEDULE_ESPN'}):
            raise ValueError('record evidence mismatch')
        corrected = record['corrected_kickoff_utc']
        checkpoint = record.get('independent_checkpoint')
        if checkpoint is not None:
            if schedule is None:
                raise ValueError('checkpoint replay context required')
            expected = _checkpoint_kickoff(evidence_root, schedule, game, record['prediction_as_of_utc'])
            if (expected is None or checkpoint != expected or not expected.get('espn_event_id')
                    or expected['espn_event_id'] != event['event_id']
                    or expected['kickoff_utc'] != corrected):
                raise ValueError('independent checkpoint/event identity mismatch')
        if record['authority'] == 'ODDS_ESPN':
            if (not record['odds_event_id'] or _parse_utc(record['provider_source_value']) != _parse_utc(corrected)):
                raise ValueError('record lacks corroborating provider authority')
        elif (record['original_kickoff_utc'] != corrected
              and not record.get('independent_checkpoint')):
            raise ValueError('record lacks independent schedule authority')
        clocks = [record.get(k) for k in ('validated_at_utc', 'prediction_as_of_utc', 'odds_acquired_at_utc')]
        clocks.append(espn.get('retrieved_at_utc'))
        if any(_parse_utc(t) >= _parse_utc(corrected) for t in clocks if t):
            raise ValueError('record was not verified pregame')
        if record['evidence_mode'] == 'LIVE' and (
                not record['validated_at_utc'] or not espn.get('retrieved_at_utc')
                or _parse_utc(espn['retrieved_at_utc']) > _parse_utc(record['validated_at_utc'])):
            raise ValueError('record acquisition/validation chronology mismatch')
        return record
    except (KeyError, TypeError, ValueError, OSError, HistoricalScheduleError) as exc:
        raise v.ScheduleVerificationError(f'invalid persisted active kickoff evidence: {exc}') from exc


def _checkpoint_kickoff(root, schedule, game, cutoff):
    """Independent source observation only, not an ESPN-derived prior recovery."""
    from .historical_schedule_2026 import _load_bundle, _manifest, _pinned_ref, _replay

    if root is None or cutoff is None:
        return None
    root = Path(root)
    ref = _pinned_ref(_manifest(root), schedule['week'])
    if ref is None:
        return None
    bundle = _load_bundle(root / 'schedule_checkpoints', ref, schedule['week'])
    _replay(root, bundle)
    saved = bundle['schedule']
    if _parse_utc(saved['verified_at_utc']) > _parse_utc(cutoff):
        return None
    old = next((g for g in saved['games'] if g['game_id'] == game['game_id']), None)
    if old is None:
        return None
    if any(old[k] != game[k] for k in ('game_id', 'away_team', 'home_team', 'venue', 'venue_id', 'neutral_site')):
        return None
    from .nflverse_2026_identity import canonical_schedule_game_id

    day = schedule.get('source_gamedays', {}).get(game['game_id'])
    if day is None and game['scheduled_start_utc']:
        day = (_parse_utc(game['scheduled_start_utc']).astimezone(ZoneInfo('America/New_York'))
               .date().isoformat())
    old_day = _parse_utc(old['scheduled_start_utc']).astimezone(ZoneInfo('America/New_York')).date().isoformat()
    if not day or old_day != day:
        return None
    matches = [row for row in bundle['source_rows'] if canonical_schedule_game_id(
        row, season=schedule['season'], week=schedule['week']) == game['game_id']]
    if len(matches) != 1:
        raise ValueError('missing or ambiguous canonical checkpoint source row')
    event_id = matches[0].get('espn')
    if event_id is not None and event_id != '':
        if (not isinstance(event_id, (str, int)) or isinstance(event_id, bool)
                or not str(event_id).isascii() or not str(event_id).isdigit() or int(event_id) <= 0):
            raise ValueError('invalid checkpoint ESPN event identity')
        event_id = str(event_id)
    else:
        event_id = None
    # The event binding comes only from the manifest-pinned canonical row.
    # A checkpoint without it can never authorize the ESPN-only exception.
    return {'kickoff_utc': old['scheduled_start_utc'], 'checkpoint_sha256': ref,
            'observed_at_utc': saved['verified_at_utc'], 'espn_event_id': event_id}


def recover_active_surfaces(schedule, *, evidence_root, observed_at_utc):
    """Retry only retained materializer inputs using the canonical resolver."""
    from .historical_schedule_2026 import binary_surface_resolver
    from .surface_authority_2026 import SurfaceAuthority, SurfaceGameInputError, game_context

    validate_schedule(schedule)
    pending = {gid for gid, rows in schedule.get('input_failures', {}).items()
               if any(r['reason_code'] == 'SURFACE_AUTHORITY_UNRESOLVED' for r in rows)}
    if not pending or 'surface_authority' not in schedule:
        return schedule
    revised = deepcopy(schedule)
    resolve = binary_surface_resolver(SurfaceAuthority(), Path(evidence_root), observed_at_utc)
    for game in revised['games']:
        gid = game['game_id']
        if gid not in pending:
            continue
        context = schedule.get('source_context', {}).get(gid)
        audit = {'game_id': gid, 'reason_code': 'SURFACE_AUTHORITY_UNRESOLVED'}
        if context is None:
            audit['status'] = 'SOURCE_CONTEXT_UNAVAILABLE'
        else:
            body = {k: v for k, v in context.items() if k != 'sha256'}
            if context['sha256'] != _sha(body):
                raise ValueError(f'{gid}: corrupt retained source context')
            row = context['row']
            from .nflverse_2026_identity import canonical_game_id, canonical_schedule_game_id
            if (canonical_game_id(row['game_id']) != gid
                    or canonical_schedule_game_id(row, season=schedule['season'], week=schedule['week']) != gid
                    or str(row['season']) != str(schedule['season']) or int(row['week']) != schedule['week']
                    or row['game_type'] != 'REG'
                    or row['stadium_id'] != game['venue_id'] or row['stadium'] != game['venue']
                    or str(row['location']).lower() != ('neutral' if game['neutral_site'] else 'home')
                    or context['observed_at_utc'] != game['context_source_at_utc']
                    or _parse_utc(context['observed_at_utc']) > _parse_utc(observed_at_utc)):
                raise ValueError(f'{gid}: retained source context identity mismatch')
            try:
                datetime.strptime(str(row.get('gameday')), '%Y-%m-%d')
            except ValueError:
                if game['scheduled_start_utc'] is not None:
                    raise ValueError(f'{gid}: retained source context date mismatch') from None
                audit['status'] = 'SOURCE_DATE_UNAVAILABLE'
                revised.setdefault('surface_recovery_attempts', {})[gid] = audit
                continue
            identity = game_context(row, gid)
            day = (datetime.fromisoformat(game['scheduled_start_utc'].replace('Z', '+00:00'))
                   .astimezone(ZoneInfo('America/New_York')).date().isoformat()
                   if game['scheduled_start_utc'] else schedule.get('source_gamedays', {}).get(gid))
            if (str(row['season']) != str(schedule['season']) or int(row['week']) != schedule['week']
                    or identity['venue_id'] != game['venue_id'] or identity['venue_name'] != game['venue']
                    or identity['neutral'] != game['neutral_site'] or identity['gameday'] != day
                    or context['observed_at_utc'] != game['context_source_at_utc']
                    or _parse_utc(context['observed_at_utc']) > _parse_utc(observed_at_utc)):
                raise ValueError(f'{gid}: retained source context mismatch')
            try:
                decision = resolve(row, gid)
            except SurfaceGameInputError as exc:
                audit.update(status='MANUAL_REVIEW_REQUIRED', detail=str(exc))
            else:
                game['surface'] = decision['surface_class']
                revised['surface_authority'][gid] = decision
                clear_reason(revised, gid, 'SURFACE_AUTHORITY_UNRESOLVED')
                audit.update(status='RECOVERED', source_context_sha256=context['sha256'],
                             decision_sha256=_sha(decision), validated_at_utc=observed_at_utc)
        revised.setdefault('surface_recovery_attempts', {})[gid] = audit
    if revised != schedule:
        revised['schedule_version'] = 'LIVE_SURFACE_' + _sha(revised)
    return validate_schedule(revised)


def reconcile_active_kickoffs(schedule, events, **kwargs):
    from . import schedule_verification_2026 as v

    validate_schedule(schedule)
    ids = [e.get('id') for e in events]
    pairs = [(_normalized_team(e.get('away_team')), _normalized_team(e.get('home_team'))) for e in events]
    if any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise v.ScheduleVerificationError('invalid or duplicate provider event identity')
    if len(pairs) != len(set(pairs)):
        raise v.ScheduleVerificationError('multiple Odds events for canonical matchup')
    provider = dict(zip(pairs, events))
    pending = []
    for game in schedule['games']:
        event = provider.get((game['away_team'], game['home_team']))
        try:
            odds = v._utc_text(_parse_utc(event.get('commence_time'))) if event else None
        except LiveMarketError:
            odds = None
        original = game['scheduled_start_utc']
        stale = any(r['reason_code'] == 'KICKOFF_UNCERTAIN'
                    for r in schedule.get('input_failures', {}).get(game['game_id'], []))
        # An unchanged prior recovery is idempotent, including unusable provider clocks.
        prior = schedule.get('active_kickoff_recovery', {}).get(game['game_id'])
        expired = original and any(_parse_utc(t) >= _parse_utc(original)
                                   for t in (kwargs.get('prediction_as_of_utc'),
                                             kwargs.get('odds_acquired_at_utc')) if t)
        requires_live_verification = False
        if (prior and not stale and not expired and prior['corrected_kickoff_utc'] == original
                and prior['odds_event_id'] == (event or {}).get('id')
                and prior['provider_source_value'] == (event or {}).get('commence_time')):
            # The idempotent in-schedule path consumes evidence too; do not let
            # it bypass the same raw identity and pinned-checkpoint checks.
            context = v._context(schedule, game['game_id'])
            context['game']['scheduled_start_utc'] = prior['nflverse_kickoff_utc']
            record = _validate_active_record(prior['record'], context,
                evidence_root=kwargs.get('evidence_root'), schedule=schedule)
            if _sha(record) != prior['verification_record_sha256']:
                raise v.ScheduleVerificationError('invalid persisted active kickoff evidence: audit digest mismatch')
            requires_live_verification = bool(kwargs.get('live') and record['evidence_mode'] != 'LIVE')
            if not requires_live_verification:
                continue
        if (requires_live_verification or stale or original is None or (prior and expired)
                or (event and (odds is None or odds != original))):
            pending.append({'game_id': game['game_id'], 'odds_event_id': (event or {}).get('id'),
                            'provider_source_value': (event or {}).get('commence_time'),
                            'nflverse_kickoff_utc': prior['nflverse_kickoff_utc'] if prior else original,
                            'odds_kickoff_utc': odds})
    if not pending:
        return schedule, None
    cutoff, acquired = kwargs.get('prediction_as_of_utc'), kwargs.get('odds_acquired_at_utc')
    if cutoff is not None or acquired is not None:
        try:
            if _parse_utc(acquired) < _parse_utc(cutoff):
                raise LiveMarketError('market acquisition precedes prediction as-of')
        except LiveMarketError as exc:
            raise v.ScheduleVerificationError('INVALID_ELIGIBILITY_TIMING') from exc
    report = {'schema_version': 'NFL_EDGE_KICKOFF_RECONCILIATION_V1', 'season': schedule['season'],
              'week': schedule['week'], 'original_schedule_version': schedule['schedule_version'],
              'espn': {'url': v.espn_week_url(schedule['season'], schedule['week'])}, 'discrepancies': pending}
    retained = {}
    if kwargs.get('evidence_root') is not None:
        for row in pending:
            context = v._context(schedule, row['game_id'])
            context['game']['scheduled_start_utc'] = row['nflverse_kickoff_utc']
            path = Path(kwargs['evidence_root']) / 'active_kickoff_recoveries' / (_sha(context) + '.json')
            record = _read_active_record(path, context, evidence_root=kwargs['evidence_root'], schedule=schedule)
            if record is not None and (not kwargs.get('live') or record['evidence_mode'] == 'LIVE'):
                retained[row['game_id']] = record
    started = [r for r in pending if cutoff and r['nflverse_kickoff_utc'] and r['odds_kickoff_utc']
               and r['nflverse_kickoff_utc'] != r['odds_kickoff_utc']
               and max(_parse_utc(r['nflverse_kickoff_utc']), _parse_utc(r['odds_kickoff_utc'])) <= _parse_utc(cutoff)]
    if started:
        report['started_game_exclusions'] = [
            {**r, 'eligibility_cutoff_utc': cutoff, 'disposition': 'ALREADY_STARTED_EXCLUDED'} for r in started]
    raw, retrieved, secondary = None, None, {}
    unavailable = 'ESPN_CAPTURE_REQUIRED'
    try:
        if kwargs.get('live') and len(started) != len(pending) and len(retained) != len(pending):
            raw, retrieved = v.acquire_espn_evidence(report['espn']['url'])
            report['espn']['retrieved_at_utc'] = retrieved
        elif kwargs.get('espn_response') is not None:
            with Path(kwargs['espn_response']).open('rb') as handle:
                raw = handle.read(v.MAX_RESPONSE_BYTES + 1)
            report['espn']['saved_response'] = str(kwargs['espn_response'])
        if raw is not None:
            if len(raw) > v.MAX_RESPONSE_BYTES:
                raise v.ScheduleVerificationError('ESPN response exceeds the byte limit')
            if kwargs.get('capture_path') is not None:
                capture = Path(kwargs['capture_path'])
                capture.parent.mkdir(parents=True, exist_ok=True)
                capture.write_bytes(raw)
            report['espn']['response_sha256'] = hashlib.sha256(raw).hexdigest()
            secondary = _active_event_rows(raw, season=schedule['season'], week=schedule['week'], matchups={
                (g['away_team'], g['home_team']): g['game_id'] for g in schedule['games']})
    except (OSError, requests.RequestException) as exc:
        unavailable = 'ESPN_UNAVAILABLE'
        report['espn']['detail'] = str(exc)
    except v.ScheduleVerificationError as exc:
        unavailable = 'ESPN_UNAVAILABLE'
        report['espn']['detail'] = str(exc)
    except (KeyError, TypeError, ValueError) as exc:
        raise v.ScheduleVerificationError(f'ESPN_INVALID_RESPONSE: {exc}') from exc
    revised = deepcopy(schedule)
    games = {g['game_id']: g for g in revised['games']}
    recovered = []
    for row in pending:
        gid = row['game_id']
        game = games[gid]
        retained_record = retained.get(gid)
        game_raw, game_espn, game_retrieved = raw, report['espn'], retrieved
        espn = secondary.get(gid, {})
        if raw is None and retained_record is not None:
            game_espn = retained_record['espn']
            game_raw = base64.b64decode(game_espn['response_base64'], validate=True)
            game_retrieved = game_espn.get('retrieved_at_utc')
            espn = v._verified_event(game_raw, retained_record['context'])
            row['evidence_reused'] = True
        row.update(espn_event_id=espn.get('event_id'), espn_kickoff_utc=espn.get('kickoff_utc'))
        target = row['odds_kickoff_utc'] or row['nflverse_kickoff_utc']
        independent = _checkpoint_kickoff(kwargs.get('evidence_root'), schedule, game, cutoff)
        expected_id = independent.get('espn_event_id') if independent else None
        if expected_id and espn.get('event_id') and expected_id != espn['event_id']:
            raise v.ScheduleVerificationError(f'{gid}: ESPN source event identity mismatch')
        checkpoint = None
        if target is None and expected_id:
            checkpoint = independent
            target = checkpoint['kickoff_utc']
        status = unavailable if game_raw is None else 'KICKOFF_UNCONFIRMED'
        if row in started:
            status = 'ALREADY_STARTED_EXCLUDED'
        elif target and espn.get('kickoff_utc') == target:
            # Exact provider+ESPN, or trusted canonical schedule+ESPN. ESPN alone is insufficient.
            validated = v._utc_text(datetime.now(timezone.utc)) if kwargs.get('live') else cutoff
            if game_retrieved and validated and _parse_utc(game_retrieved) > _parse_utc(validated):
                raise v.ScheduleVerificationError('INVALID_ELIGIBILITY_TIMING: ESPN acquisition after validation')
            clocks = [t for t in (cutoff, acquired, game_retrieved, validated) if t]
            starts = [t for t in (row['nflverse_kickoff_utc'], target) if t]
            if clocks and min(map(_parse_utc, starts)) <= max(map(_parse_utc, clocks)):
                status = 'ALREADY_STARTED_EXCLUDED'
            else:
                day = schedule.get('source_gamedays', {}).get(gid)
                if day is None and row['nflverse_kickoff_utc']:
                    day = (_parse_utc(row['nflverse_kickoff_utc']).astimezone(ZoneInfo('America/New_York'))
                           .date().isoformat())
                if day and _parse_utc(target).astimezone(ZoneInfo('America/New_York')).date().isoformat() != day:
                    raise v.ScheduleVerificationError(f'{gid}: ESPN source date identity mismatch')
                status = 'RECOVERED'
                context = v._context(schedule, gid)
                context['game']['scheduled_start_utc'] = row['nflverse_kickoff_utc']
                record = {'schema_version': 'NFL_EDGE_ACTIVE_KICKOFF_RECOVERY_V1',
                          'context': context, 'original_kickoff_utc': row['nflverse_kickoff_utc'],
                          'original_input_failures': [r for r in schedule.get('input_failures', {}).get(gid, [])
                                                      if r['reason_code'] == 'KICKOFF_UNCERTAIN'],
                          'corrected_kickoff_utc': target, 'odds_event_id': row['odds_event_id'],
                          'provider_source_value': row['provider_source_value'],
                          'authority': 'ODDS_ESPN' if row['odds_kickoff_utc'] else 'SCHEDULE_ESPN',
                          'independent_checkpoint': checkpoint,
                          'prediction_as_of_utc': cutoff, 'odds_acquired_at_utc': acquired,
                          'espn': {**game_espn, 'event_id': espn['event_id'],
                                   'response_base64': base64.b64encode(game_raw).decode('ascii')},
                          'evidence_mode': 'LIVE' if kwargs.get('live') else 'SAVED_REPLAY',
                          'validated_at_utc': validated}
                digest = _sha(record)
                row['verification_record_sha256'] = digest
                game['scheduled_start_utc'] = target
                clear_reason(revised, gid, 'KICKOFF_UNCERTAIN')
                revised.setdefault('active_kickoff_recovery', {})[gid] = {
                    **row, 'recovery_status': 'RECOVERED', 'corrected_kickoff_utc': target, 'record': record}
                recovered.append(gid)
        row['recovery_status'] = status
        if status != 'RECOVERED':
            clear_reason(revised, gid, 'KICKOFF_UNCERTAIN')
            revised.setdefault('input_failures', {}).setdefault(gid, []).append(failure(
                'KICKOFF_UNCERTAIN', detail=status, source_value=dict(row)))
    revised['games'].sort(key=lambda g: (g['scheduled_start_utc'] or '9999', g['game_id']))
    boundary = rollover_at_utc(schedule)
    if rollover_at_utc(revised) != boundary:
        raise v.ScheduleVerificationError('ACTIVE_WEEK_BOUNDARY_CHANGED')
    for gid in recovered:
        # A healthy earlier game must not conceal one recovered game moving
        # across the active-week boundary in an otherwise partially good slate.
        singleton = {**revised, 'games': [games[gid]], 'source_gamedays': {},
                     'input_failures': {key: rows for key, rows in revised.get('input_failures', {}).items()
                                        if key == gid}}
        if 'surface_authority' in singleton:
            singleton['surface_authority'] = {
                key: value for key, value in revised['surface_authority'].items() if key == gid}
        if rollover_at_utc(singleton) != boundary:
            raise v.ScheduleVerificationError('ACTIVE_WEEK_BOUNDARY_CHANGED')
    # No immutable evidence is issued until the complete revised slate passes
    # its shared week/identity gates, including partial recovery.
    if kwargs.get('live') and kwargs.get('evidence_root') is not None:
        for row in pending:
            gid = row['game_id']
            if gid not in recovered:
                continue
            audit = revised['active_kickoff_recovery'][gid]
            record = audit['record']
            target = record['corrected_kickoff_utc']
            context = record['context']
            path = Path(kwargs['evidence_root']) / 'active_kickoff_recoveries' / (_sha(context) + '.json')
            v._persist_record(path, record)
            stored = _read_active_record(path, context, evidence_root=kwargs['evidence_root'], schedule=schedule)
            if stored is None or stored['corrected_kickoff_utc'] != target:
                raise v.ScheduleVerificationError('conflicting persisted active kickoff evidence')
            audit['record'] = stored
            row['verification_record_sha256'] = audit['verification_record_sha256'] = _sha(stored)
            original = row['nflverse_kickoff_utc']
            espn_source = record['espn']
            if original and original != target and espn_source.get('retrieved_at_utc'):
                # Null/same-time repairs never manufacture old immutable cutoffs.
                raw = base64.b64decode(espn_source['response_base64'], validate=True)
                historical_path = v._record_path(Path(kwargs['evidence_root']), context)
                historical = v._verified_record(
                    context, target, raw=raw, retrieved=espn_source['retrieved_at_utc'],
                    verified=record['validated_at_utc'], event=v._verified_event(raw, context), checkpoint_sha256=None)
                v._persist_record(historical_path, historical)
                v._read_record(historical_path, context, target, None)
    status = ('STARTED_GAMES_EXCLUDED' if len(started) == len(pending) else
              'KICKOFF_CONFIRMED' if len(recovered) == len(pending) else 'GAMES_QUARANTINED')
    report.update(status=status, confirmed_game_ids=sorted(recovered))
    prior_report = schedule.get('kickoff_reconciliation', {})
    if ({k: val for k, val in report.items() if k != 'original_schedule_version'} ==
            {k: val for k, val in prior_report.items() if k != 'original_schedule_version'}):
        report['original_schedule_version'] = prior_report['original_schedule_version']
    revised['kickoff_reconciliation'] = deepcopy(report)
    if revised == schedule:
        return schedule, report
    revised['schedule_version'] = 'LIVE_INPUTS_' + _sha(revised)
    return validate_schedule(revised), report
