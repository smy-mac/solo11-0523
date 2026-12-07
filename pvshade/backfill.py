"""Offline backfill reconciliation: replay split-recorder receipts past a handoff.

Two field recorders may continue their logs from the same handoff position and
return receipts that are individually valid but mutually exclusive. Reviewing a
backfill package never touches the main ledger: every candidate order is replayed
in a sandbox copy. Confirmation posts the chosen actions as one compound
transaction at the original handoff, remapping point names and event ids while
keeping every recorder's internal order and every receipt's business values.
"""
import json
import sqlite3
from fractions import Fraction

from . import circuit, dispatch
from .store import (Problem, apply_event, connect, dump, invalid, many, natural,
                    one, ratio, require, save, state, text)
ENTRY_TYPES = ('bypass', 'solve', 'settle')
POLICIES = ('power_first', 'trace_first')
SETTLE_FIELDS = ('ac', 'charge', 'withdrawal', 'inventory_end', 'direction')
CONFIRM_VERSION = 1


# ---------------------------------------------------------------- validation

def _entry(value):
    if not isinstance(value, dict):
        invalid('each entry must be an object')
    kind = value.get('type')
    if kind not in ENTRY_TYPES:
        invalid({'expected_one_of': ENTRY_TYPES})
    common = {'type': text, 'recorder': text, 'order': natural, 'event_id': text}
    allowed = set(common) | set(_extra_fields(kind))
    if set(value) != allowed:
        invalid({'missing': sorted(allowed - set(value)), 'extra': sorted(set(value) - allowed)})
    args = {key: validator(value[key]) for key, validator in common.items()}
    if kind == 'bypass':
        args['time'] = natural(value['time'])
        args['segment'] = text(value['segment'])
        args['revision'] = natural(value['revision'])
        args['state'] = _state(value['state'])
    elif kind == 'solve':
        args['point'] = text(value['point'])
        args['signature'] = _signature(value['signature'])
        args['power'] = natural(value['power'])
        args['voltage'] = natural(value['voltage'])
    else:
        args['step'] = text(value['step'])
        args['point'] = text(value['point'])
        args['signature'] = _signature(value['signature'])
        args['start'] = natural(value['start'])
        args['end'] = natural(value['end'])
        if not args['start'] < args['end']:
            invalid('settlement interval must be nonempty')
        receipt = value['receipt']
        if not isinstance(receipt, dict) or set(receipt) != set(SETTLE_FIELDS):
            invalid({'receipt_fields': SETTLE_FIELDS})
        if receipt['direction'] not in ('charge', 'discharge'):
            invalid('direction must be charge or discharge')
        args['receipt'] = {
            **{key: ratio(receipt[key]) for key in SETTLE_FIELDS if key != 'direction'},
            'direction': receipt['direction']}
    return args


def _extra_fields(kind):
    if kind == 'bypass':
        return ('time', 'segment', 'revision', 'state')
    if kind == 'solve':
        return ('point', 'signature', 'power', 'voltage')
    return ('step', 'point', 'signature', 'start', 'end', 'receipt')


def _state(value):
    if value not in ('open', 'healthy') or isinstance(value, bool):
        invalid({'expected_one_of': ['open', 'healthy']})
    return value


def _signature(value):
    if not isinstance(value, dict) or not value:
        invalid('signature must be a nonempty object')
    return json.loads(json.dumps(value))


def _validate_package(payload):
    if not isinstance(payload, dict):
        invalid('expected JSON object')
    for key in ('anchor', 'recorders', 'entries'):
        if key not in payload:
            invalid(f'missing {key}')
    anchor = natural(payload['anchor'])
    recorders = payload['recorders']
    if not isinstance(recorders, list) or not recorders or any(
            not isinstance(name, str) or not name.strip() for name in recorders):
        invalid('recorders must be a nonempty list of names')
    if len(set(recorders)) != len(recorders):
        invalid('recorder names must be unique')
    entries = payload['entries']
    if not isinstance(entries, list) or not entries:
        invalid('entries must be a nonempty list')
    parsed = [_entry(item) for item in entries]
    seen = set()
    event_ids = set()
    per_recorder = {}
    for entry in parsed:
        if entry['recorder'] not in recorders:
            invalid('unknown recorder')
        key = (entry['recorder'], entry['order'])
        if key in seen:
            invalid('duplicate recorder order')
        seen.add(key)
        if entry['event_id'] in event_ids:
            invalid('duplicate event_id in backfill package')
        event_ids.add(entry['event_id'])
        per_recorder.setdefault(entry['recorder'], []).append(entry)
    for name, items in per_recorder.items():
        items.sort(key=lambda item: item['order'])
    return anchor, recorders, parsed, per_recorder


# --------------------------------------------------------------------- anchor

def fingerprint(db):
    """Business state the review was computed against.

    Deliberately excludes the events table: the confirm event itself is
    inserted (consuming a seq) before its handler runs, and rejected requests
    also consume seqs without changing business state. The listed entities are
    exactly what a concurrent business write would mutate.
    """
    return {'frontier': state(db, 'frontier'),
            'inverter': state(db, 'inverter'), 'signature': circuit.signature(db),
            'bypass': many(db, 'SELECT data FROM bypass ORDER BY segment,revision'),
            'points': many(db, 'SELECT data FROM points ORDER BY rowid'),
            'steps': many(db, 'SELECT data FROM steps ORDER BY rowid'),
            'fragments': many(db, 'SELECT data FROM fragments ORDER BY rowid')}


def _check_anchor(db, anchor):
    tip = db.execute('SELECT MAX(seq) FROM events').fetchone()[0]
    if anchor < 0 or anchor > (tip or 0):
        raise Problem('not_found', {'anchor': anchor}, status=2)


# ------------------------------------------------------------- sandbox replay

def _sandbox_copy(db):
    """Transaction-safe snapshot.

    The online backup API and VACUUM INTO both block while the caller holds a
    write lock (confirm runs inside BEGIN IMMEDIATE). The ledger is small and
    fully JSON-backed, so copy every table into an in-memory database instead.
    """
    from .store import SCHEMA, TABLES
    sandbox = sqlite3.connect(':memory:', isolation_level=None)
    sandbox.execute('PRAGMA foreign_keys=ON')
    sandbox.executescript(SCHEMA)
    sandbox.execute('PRAGMA user_version=1')
    for table in TABLES:
        rows = db.execute(f'SELECT * FROM {table}').fetchall()
        if rows:
            placeholders = ','.join('?' * len(rows[0]))
            sandbox.executemany(f'INSERT INTO {table} VALUES ({placeholders})', rows)
    return sandbox, None


def _close_sandbox(sandbox, directory):
    sandbox.close()


def _point_id(recorder, name):
    return f'bf::{recorder}::{name}'


def _resolve_point(sandbox, entry, aliases):
    """Return a persisted sandbox point id for an entry's local name.

    Local names from different files only merge onto the same point when the
    full signature matches and that point exists at this position. Equal power
    alone is never enough.
    """
    key = (entry['recorder'], entry['point'])
    if key in aliases:
        point_id = aliases[key]
        point = one(sandbox, 'SELECT data FROM points WHERE id=?', point_id)
        if point is None or point['signature'] != entry['signature']:
            raise Problem('backfill_receipt', 'aliased point signature diverged')
        return point_id
    matches = many(sandbox, 'SELECT data FROM points WHERE signature=?',
                   dump(entry['signature']))
    if matches:
        point_id = matches[0]['id']
        aliases[key] = point_id
        return point_id
    return None


def _trial_bypass(sandbox, entry, context):
    # circuit.bypass enforces the expected revision and raises stale_bypass or
    # event-time errors; an unchanged-state receipt is still a valid registration.
    result, _, _ = apply_event(sandbox, 'circuit.bypass', {
        'event_id': f'bf::bypass::{entry["recorder"]}::{entry["order"]}',
        'time': entry['time'], 'segment': entry['segment'],
        'revision': entry['revision'], 'state': entry['state']}, context)
    if not result['ok']:
        raise Problem('backfill_receipt', result.get('code'))
    return result


def _trial_solve(sandbox, entry, context, aliases):
    result, _, _ = apply_event(sandbox, 'circuit.solve',
                               {'event_id': _point_id(entry['recorder'], entry['point'])}, context)
    if not result['ok']:
        raise Problem('backfill_receipt', result.get('code'))
    point = result['point']
    if point['signature'] != entry['signature']:
        raise Problem('backfill_receipt', 'solve signature mismatch')
    if (point['selected']['power'], point['selected']['voltage']) != (entry['power'], entry['voltage']):
        raise Problem('backfill_receipt', 'solve workpoint mismatch')
    aliases[(entry['recorder'], entry['point'])] = point['id']
    return result


def _trial_settle(sandbox, entry, context, aliases):
    point_id = _resolve_point(sandbox, entry, aliases)
    if point_id is None:
        raise Problem('backfill_receipt', 'point not established by any package solve')
    record = dispatch.step(sandbox, entry['step'])
    if record['cursor'] != entry['start'] or state(sandbox, 'frontier') != entry['start']:
        raise Problem('backfill_receipt', 'settlement cannot start at receipt position')
    result, _, _ = apply_event(sandbox, 'dispatch.settle', {
        'event_id': f'bf::settle::{entry["recorder"]}::{entry["order"]}',
        'step': entry['step'], 'point': point_id}, context)
    if not result['ok']:
        raise Problem('backfill_receipt', result.get('code'))
    step = result['step']
    if step['status'] != 'settled' or step['cursor'] != entry['end']:
        raise Problem('backfill_receipt', 'only full step settlement is accepted offline')
    fragment = result['fragments'][-1]
    if (fragment['start'], fragment['end']) != (entry['start'], entry['end']):
        raise Problem('backfill_receipt', 'fragment interval mismatch')
    actual = {key: fragment[key] for key in SETTLE_FIELDS}
    claimed = entry['receipt']
    for key, value in claimed.items():
        if key == 'direction':
            if actual[key] != value:
                raise Problem('backfill_receipt', {'field': key, 'receipt': value, 'actual': actual[key]})
        elif str(Fraction(actual[key])) != value:
            raise Problem('backfill_receipt', {'field': key, 'receipt': value, 'actual': actual[key]})
    if fragment['signature'] != entry['signature']:
        raise Problem('backfill_receipt', 'settled point signature mismatch')
    return result


def _apply_trial(sandbox, entry, context, aliases):
    if entry['type'] == 'bypass':
        return _trial_bypass(sandbox, entry, context)
    if entry['type'] == 'solve':
        return _trial_solve(sandbox, entry, context, aliases)
    return _trial_settle(sandbox, entry, context, aliases)


# ------------------------------------------------------------------ searching

def _search(sandbox, per_recorder, recorders, virtual_tip):
    """Find every feasible full path; each recorder's order is preserved."""
    cursors = {name: 0 for name in recorders}
    paths = []
    counter = {'n': virtual_tip, 'depth': 0}

    def dfs(chosen, aliases):
        progressed = False
        for name in recorders:
            items = per_recorder.get(name, ())
            index = cursors[name]
            if index >= len(items):
                continue
            entry = items[index]
            counter['depth'] += 1
            point = f"trial_{counter['depth']}"
            sandbox.execute(f'SAVEPOINT {point}')
            counter['n'] += 1
            next_aliases = dict(aliases)
            try:
                _apply_trial(sandbox, entry, {'seq': counter['n'],
                                             'after_inventory': None}, next_aliases)
            except Problem:
                sandbox.execute(f'ROLLBACK TO {point}')
                sandbox.execute(f'RELEASE {point}')
                counter['depth'] -= 1
                continue
            cursors[name] += 1
            chosen.append(entry)
            dfs(chosen, next_aliases)
            chosen.pop()
            cursors[name] -= 1
            sandbox.execute(f'ROLLBACK TO {point}')
            sandbox.execute(f'RELEASE {point}')
            counter['depth'] -= 1
            progressed = True
        if not progressed:
            paths.append(list(chosen))

    dfs([], {})
    return paths


def _path_key(path):
    return tuple((entry['recorder'], entry['order'], entry['type']) for entry in path)


def _choose(paths, policy):
    # inclusion-maximal: no feasible path is a strict prefix of another full
    # path ending with all remaining recorders exhausted; filter first.
    maximal = []
    for path in paths:
        if not any(other is not path and len(other) > len(path)
                   and _path_key(other)[:len(path)] == _path_key(path) for other in paths):
            maximal.append(path)
    if not maximal:
        return []
    if policy == 'trace_first':
        ranking = lambda path: (-len(path), _path_key(path))
    else:
        bypass_count = lambda path: sum(1 for entry in path if entry['type'] == 'bypass')
        ranking = lambda path: (bypass_count(path), -len(path), _path_key(path))
    return sorted(maximal, key=ranking)[0]


def _shelved_reasons(sandbox_factory, chosen, entries):
    chosen_keys = {(entry['recorder'], entry['order']) for entry in chosen}
    sandbox, directory = sandbox_factory()
    aliases = {}
    tip = sandbox.execute('SELECT MAX(seq) FROM events').fetchone()[0]
    counter = {'n': tip}
    for entry in chosen:
        counter['n'] += 1
        _apply_trial(sandbox, entry, {'seq': counter['n'], 'after_inventory': None}, aliases)
    shelved = []
    probe = 0
    for entry in entries:
        if (entry['recorder'], entry['order']) in chosen_keys:
            continue
        probe += 1
        sandbox.execute(f'SAVEPOINT shelve_{probe}')
        counter['n'] += 1
        try:
            _apply_trial(sandbox, entry, {'seq': counter['n'], 'after_inventory': None}, dict(aliases))
        except Problem as exc:
            reason = exc.result['code']
            detail = exc.result.get('detail')
        else:
            reason, detail = 'conflicting_choice', None
        sandbox.execute(f'ROLLBACK TO shelve_{probe}')
        sandbox.execute(f'RELEASE shelve_{probe}')
        shelved.append({'recorder': entry['recorder'], 'order': entry['order'],
                        'type': entry['type'], 'event_id': entry['event_id'],
                        'reason': reason, 'detail': detail})
    return sandbox, directory, shelved


# -------------------------------------------------------------------- review

def review(db, payload):
    require(db, 'dispatch')
    policy = payload.get('policy', 'power_first')
    if policy not in POLICIES:
        invalid({'expected_one_of': POLICIES})
    anchor, recorders, entries, per_recorder = _validate_package(payload)
    _check_anchor(db, anchor)

    def factory():
        return _sandbox_copy(db)

    search_box, search_tmp = factory()
    try:
        virtual_tip = search_box.execute('SELECT MAX(seq) FROM events').fetchone()[0] or 0
        paths = _search(search_box, per_recorder, recorders, virtual_tip)
    finally:
        _close_sandbox(search_box, search_tmp)
    chosen = _choose(paths, policy)
    reason_box, reason_tmp, shelved = _shelved_reasons(factory, chosen, entries)
    try:
        ending = {
            'frontier': state(reason_box, 'frontier'),
            'inverter': state(reason_box, 'inverter'),
            'signature': circuit.signature(reason_box),
        }
        points = many(reason_box, 'SELECT data FROM points ORDER BY rowid')
        new_points = [{'id': point['id'], 'power': point['selected']['power'],
                       'voltage': point['selected']['voltage'], 'signature': point['signature']}
                      for point in points if point['id'].startswith('bf::')]
    finally:
        _close_sandbox(reason_box, reason_tmp)

    accepted = [{'recorder': entry['recorder'], 'order': entry['order'], 'type': entry['type'],
                 'event_id': entry['event_id']} for entry in chosen]
    rationale = _rationale(policy, chosen, shelved)
    plan = {
        'version': CONFIRM_VERSION, 'anchor': anchor, 'policy': policy,
        'recorders': recorders, 'entries': entries, 'accepted': accepted, 'shelved': shelved,
        'ending': ending, 'new_points': new_points, 'rationale': rationale,
        'fingerprint': fingerprint(db),
    }
    return {'ok': True, **plan}


def _rationale(policy, chosen, shelved):
    if policy == 'trace_first':
        return ('trace_first: keep the longest recorder chain, including named '
                'bypass state changes whose downstream solve and settlement reproduce; '
                'receipts outside that chain are held for verification.')
    return ('power_first: prefer the chain that needs no disputed equipment state '
            'change; conflicting bypass reports and the settlement depending on them '
            'are held for verification. Accepted receipts alone determine all values.')


# ------------------------------------------------------------------- confirm

def _confirm_args(payload):
    if not isinstance(payload, dict):
        invalid('expected JSON object')
    plan = payload.get('plan')
    if not isinstance(plan, dict):
        invalid('plan required')
    if plan.get('version') != CONFIRM_VERSION:
        invalid('unsupported backfill plan version')
    return plan


def confirm(db, payload, context):
    require(db, 'dispatch')
    plan = _confirm_args(payload)
    anchor = plan['anchor']
    _check_anchor(db, anchor)
    current = fingerprint(db)
    # Business entities must be byte-identical to the reviewed position. The
    # events table is excluded from the fingerprint: this confirm event is
    # inserted before its handler runs, and rejected requests consume seqs
    # without changing business state.
    if current != plan['fingerprint']:
        raise Problem('stale_backfill', {'anchor': anchor})
    anchor2, recorders, entries, per_recorder = _validate_package({
        'anchor': anchor, 'recorders': plan['recorders'], 'entries': plan['entries']})
    assert anchor2 == anchor
    entry_keys = {(entry['recorder'], entry['order']) for entry in entries}
    accepted_keys = {(item['recorder'], item['order']) for item in plan['accepted']}
    if not accepted_keys <= entry_keys:
        invalid('plan accepted references an entry absent from the package')
    if any(not {'recorder', 'order', 'type', 'event_id'} <= set(item) for item in plan['accepted']):
        invalid('plan accepted entries need recorder, order, type and event_id')
    chosen = [entry for entry in entries if (entry['recorder'], entry['order']) in accepted_keys]
    order_index = {(item['recorder'], item['order']): i
                   for i, item in enumerate(plan['accepted'])}
    chosen.sort(key=lambda entry: order_index[(entry['recorder'], entry['order'])])

    # Re-derive the same plan in a sandbox before any main-ledger write.
    sandbox, sandbox_tmp = _sandbox_copy(db)
    aliases = {}
    posted = []
    try:
        tip = sandbox.execute('SELECT MAX(seq) FROM events').fetchone()[0] or 0
        counter = {'n': tip}
        for entry in chosen:
            counter['n'] += 1
            _apply_trial(sandbox, entry, {'seq': counter['n'], 'after_inventory': None}, aliases)
        sandbox_fingerprint = {
            'frontier': state(sandbox, 'frontier'),
            'inverter': state(sandbox, 'inverter'),
            'signature': circuit.signature(sandbox)}
        if sandbox_fingerprint != plan['ending']:
            raise Problem('backfill_receipt', 'recomputed plan no longer matches review')
    finally:
        _close_sandbox(sandbox, sandbox_tmp)

    confirm_id = payload['event_id']
    real_aliases = {}
    for index, entry in enumerate(chosen):
        action, inner_payload = _post_payload(db, entry, confirm_id, index, real_aliases)
        result, _, _ = apply_event(db, action, inner_payload, {'backfill': confirm_id})
        if entry['type'] == 'solve':
            real_aliases[(entry['recorder'], entry['point'])] = inner_payload['event_id']
        posted.append({'event_id': inner_payload['event_id'], 'original_event_id': entry['event_id'],
                       'recorder': entry['recorder'], 'order': entry['order'],
                       'type': entry['type'], 'result': result})
    save(db, 'last_backfill', {'confirm_event': confirm_id, 'anchor': anchor,
                               'posted': [item['event_id'] for item in posted]})
    return {'confirm_event': confirm_id, 'anchor': anchor, 'posted': posted,
            'shelved': plan['shelved'], 'rationale': plan['rationale'],
            'ending': fingerprint(db)}


def _post_payload(db, entry, confirm_id, index, aliases):
    posted_id = f'{confirm_id}/{index}'
    if entry['type'] == 'bypass':
        return 'circuit.bypass', {
            'event_id': posted_id, 'time': entry['time'], 'segment': entry['segment'],
            'revision': entry['revision'], 'state': entry['state']}
    if entry['type'] == 'solve':
        return 'circuit.solve', {'event_id': posted_id}
    key = (entry['recorder'], entry['point'])
    point_id = aliases.get(key)
    if point_id is None:
        # A package settle may reference an already-posted main-ledger point.
        # Only an exact full-signature match may supply it; equal power is not
        # enough, and the main-ledger id is what must be recorded.
        match = one(db, 'SELECT data FROM points WHERE signature=?', dump(entry['signature']))
        if match is None:
            raise Problem('backfill_receipt', 'no main-ledger point matches receipt signature')
        point_id = match['id']
        aliases[key] = point_id
    return 'dispatch.settle', {'event_id': posted_id, 'step': entry['step'], 'point': point_id}


ACTIONS = {
    # Ellipsis: the nested plan package is validated by confirm() itself.
    'backfill.confirm': (confirm, {}, ...),
}
