"""Enumerate string currents and select a single common array bus voltage."""
import json

from . import rules as r
from .store import (Problem, choice, dump, event_time, locate, many, natural, one,
                    require, text)


def bypass_revision(db, segment):
    return locate(one(db, 'SELECT data FROM bypass WHERE segment=? ORDER BY revision DESC LIMIT 1',
                      segment), segment)


def signature(db):
    site = require(db, 'circuit')
    light = one(db, 'SELECT data FROM light ORDER BY id DESC LIMIT 1')
    segments = [row[0] for row in db.execute('SELECT segment FROM wiring ORDER BY segment')]
    revisions = {segment: bypass_revision(db, segment)['revision'] for segment in segments}
    return {'array': site['array'], 'configuration': site['configuration'], 'light': light['revision'],
            'bypass': revisions, 'rule': r.ELECTRICAL_VERSION}


def bypass(db, args, context):
    require(db, 'circuit')
    segment = args['segment']
    old = bypass_revision(db, segment)
    event_time(db, args['time'])
    if old['revision'] != args['revision']:
        raise Problem('stale_bypass', {'segment': segment, 'revision': old['revision']})
    if old['state'] == args['state']:
        return {'bypass': old, 'changed': False}
    new = {'segment': segment, 'revision': old['revision'] + 1, 'state': args['state'],
           'event_id': args['event_id'], 'time': args['time'], 'seq': context['seq']}
    db.execute('INSERT INTO bypass VALUES (?,?,?)', (segment, new['revision'], dump(new)))
    return {'bypass': new, 'changed': True}


def enumerate_string(segments, limits, states):
    candidates = []
    for current in sorted({0, *(limits[s] for s in segments)}):
        contributions = {}
        excluded = []
        for segment in segments:
            if current == 0:
                contributions[segment] = 0
            elif current <= limits[segment]:
                contributions[segment] = r.SEGMENT_V
            elif states[segment] == 'open':
                excluded.append(segment)
                contributions[segment] = None
            else:
                contributions[segment] = r.BYPASS_V
        candidates.append({'current': current, 'voltage': None if excluded else sum(contributions.values()),
                           'segments': contributions, 'excluded_open': excluded})
    return candidates


def workpoint(strings, limits, states):
    by_string = {key: enumerate_string(strings[key], limits, states) for key in sorted(strings)}
    buses = []
    for voltage in range(3 * r.SEGMENT_V + 1):
        selections = {}
        for key, candidates in by_string.items():
            feasible = [c['current'] for c in candidates if c['current'] and voltage > 0
                        and c['voltage'] is not None and c['voltage'] >= voltage]
            selections[key] = {'current': max(feasible, default=0), 'feasible': feasible}
        power = voltage * sum(item['current'] for item in selections.values())
        buses.append({'voltage': voltage, 'power': power, 'strings': selections})
    selected = max(buses, key=lambda bus: (bus['power'], bus['voltage']))
    return {'selected': selected if selected['power'] else buses[0], 'buses': buses,
            'candidates': by_string}


def point(db, key):
    return locate(one(db, 'SELECT data FROM points WHERE id=?', key), key)


def projected(db, repairs=()):
    """In-memory work point for current inputs with named bypasses treated healthy."""
    sig = signature(db)
    rows = db.execute('SELECT id,data FROM strings ORDER BY id')
    strings = {key: json.loads(data)['segments'] for key, data in rows}
    light = one(db, 'SELECT data FROM light WHERE id=?', sig['light'])
    states = {segment: bypass_revision(db, segment)['state'] for segment in sig['bypass']}
    for segment in repairs:
        states[segment] = 'healthy'
    return workpoint(strings, light['limits'], states)


def solve(db, args, context):
    sig = signature(db)
    old = one(db, 'SELECT data FROM points WHERE signature=?', dump(sig))
    if old:
        return {'point': old, 'reused': True}
    data = projected(db)
    light = one(db, 'SELECT data FROM light WHERE id=?', sig['light'])
    bypasses = {segment: bypass_revision(db, segment) for segment in sig['bypass']}
    source = 'synthetic_array' if light['source'] == 'synthetic_light' else 'tracker_array'
    data.update(id=args['event_id'], signature=sig, light=light, bypass=bypasses,
                source=source, seq=context['seq'])
    db.execute('INSERT INTO points VALUES (?,?,?)', (data['id'], dump(sig), dump(data)))
    return {'point': data, 'reused': False}


def inspect(db, key=None, voltage=None):
    current = signature(db)
    if voltage is not None and not 0 <= voltage <= 3 * r.SEGMENT_V:
        raise Problem('invalid_voltage', voltage, status=2)
    points = [point(db, key)] if key is not None else many(db, 'SELECT data FROM points ORDER BY rowid')
    if voltage is not None:
        points = [{'id': p['id'], 'signature': p['signature'], 'bus': p['buses'][voltage],
                   'candidates': p['candidates']} for p in points]
    return {'signature': current, 'strings': many(db, 'SELECT data FROM strings ORDER BY id'),
            'bypass': many(db, 'SELECT data FROM bypass ORDER BY segment,revision'), 'points': points}


ACTIONS = {
    'circuit.bypass': (bypass, {'time': natural, 'segment': text, 'revision': natural,
                               'state': choice('healthy', 'open')}, {}),
    'circuit.solve': (solve, {}, {}),
}
