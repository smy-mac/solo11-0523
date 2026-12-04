"""Synthetic opening credentials and executable handover exercises."""
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from . import circuit, dispatch, rules as r, selection, tracker
from .store import (Problem, WriteFault, audit, choice, connect, dump, execute, invalid,
                    natural, ratio, save, state, text)


def wiring(value):
    if not isinstance(value, dict) or not value:
        invalid('strings must map names to triples')
    seen = set()
    segments = set(r.SEGMENTS['F'] + r.SEGMENTS['R'])
    for name, triple in value.items():
        text(name)
        if not isinstance(triple, list) or len(triple) != 3:
            invalid('each string needs three segments')
        for segment in triple:
            if text(segment) not in segments or segment in seen:
                invalid('unknown or repeated segment')
            seen.add(segment)
    return value


def initialize(db, args, context):
    if state(db, 'site') is not None:
        raise Problem('already_initialized')
    mode, time = args['mode'], args['time']
    features = {'linked': ['tracker', 'circuit', 'dispatch'], 'tracker': ['tracker'],
                'circuit': ['circuit'], 'dispatch': ['circuit', 'dispatch']}[mode]
    configured = args.get('strings', {'S1': list(r.SEGMENTS['R'])})
    inventory = Fraction(args['inventory'])
    if inventory > r.CAPACITY or (inventory and 'dispatch' not in features):
        invalid('invalid opening inventory')
    if 'strings' in args and 'circuit' not in features:
        invalid('tracker-only site has no electrical configuration')
    site = {'array': args['array'], 'mode': mode, 'features': features, 'configuration': 1, 'time': time}
    save(db, 'site', site)
    save(db, 'event_time', time)
    for row, neighbor, angle in (('F', 'R', -25), ('R', 'F', 0)):
        data = {'id': row, 'neighbor': neighbor, 'angle': angle, 'locked': False, 'version': 1}
        db.execute('INSERT INTO trackers VALUES (?,?)', (row, dump(data)))
    source = 'tracker' if 'tracker' in features else 'synthetic_light'
    observed = tracker.observe(db, {**args, 'slot': 'east'}, context, origin=source)
    result = {'site': site, **observed}
    if 'circuit' in features:
        for key, segments in sorted(configured.items()):
            db.execute('INSERT INTO strings VALUES (?,?)', (key, dump({'id': key, 'segments': segments})))
            for segment in segments:
                db.execute('INSERT INTO wiring VALUES (?,?)', (segment, key))
                data = {'segment': segment, 'state': 'healthy', 'revision': 1, 'time': time,
                        'event_id': args['event_id'], 'seq': context['seq']}
                db.execute('INSERT INTO bypass VALUES (?,?,?)', (segment, 1, dump(data)))
    if 'dispatch' in features:
        dispatch.save_inverter(db, inventory, r.STARTUP)
        save(db, 'frontier', time)
        result['inverter'] = dispatch.inverter(db)
    quotas = args.get('quotas')
    if quotas:
        registered = {}
        for entry in quotas:
            wired = db.execute('SELECT 1 FROM wiring WHERE segment=?', (entry['segment'],)).fetchone()
            if not wired:
                invalid({'quota_segment_not_wired': entry['segment']})
            registered[entry['segment']] = {'window': entry['window'], 'max': entry['max']}
        save(db, 'conduct_quotas', registered)
        result['quotas'] = registered
    return result


ACTIONS = {'init': (initialize, {}, {
    'mode': (choice('linked', 'tracker', 'circuit', 'dispatch'), 'linked'),
    'time': (natural, 0), 'array': (text, 'training'), 'strings': (wiring, None),
    'inventory': (ratio, '0'), 'quotas': (selection.quota_registration, None),
})}
DUAL = {'S1': ['R1', 'R2', 'R3'], 'S2': ['F1', 'F2', 'F3']}


class Exercise:
    def __init__(self, db):
        self.db = db
        self.actions = []

    def run(self, action, event_id, expect=None, **args):
        result = execute(self.db, action, {'event_id': event_id, **args})
        if result.get('code') != expect or (expect is None and not result['ok']):
            raise Problem('exercise_failed', {'event': event_id, 'expected': expect, 'result': result})
        self.actions.append({'action': action, 'event_id': event_id, 'code': result.get('code', 'ok')})
        return result

    def plan(self, step, start, end, target):
        return self.run('dispatch.plan', f'plan-{step}', step=step, start=start, end=end, target=target)

    def solve(self, label):
        return self.run('circuit.solve', label)['point']

    def settle(self, step, point, **args):
        return self.run('dispatch.settle', f'settle-{step}', step=step, point=point['id'], **args)

    def bypass(self, label, revision, bypass_state, time):
        return self.run('circuit.bypass', label, segment='R1', revision=revision, state=bypass_state, time=time)

    def motion(self, time, failure):
        self.run('tracker.plan', 'plan-front', time=time, row='F', move='front', target=0)
        if failure:
            self.run('tracker.plan', 'plan-rear', time=time, row='R', move='rear', target=25)
            self.run('tracker.lock', 'lock-front', time=time, row='F')
            self.run('tracker.begin', 'locked-front', 'locked', time=time, move='front')
            self.run('tracker.unlock', 'unlock-front', time=time, row='F')
        self.run('tracker.begin', 'begin-front', time=time, move='front')
        if failure:
            self.run('tracker.begin', 'occupied-rear', 'motion_occupied', time=time, move='rear')
            self.run('tracker.receipt', 'wrong-front', 'receipt_angle', time=time,
                     move='front', outcome='arrived', angle=25)
        result = self.run('tracker.receipt', 'arrive-front', time=time,
                          move='front', outcome='arrived', angle=0)
        check(result['light']['limits'] == {'F1': 4, 'F2': 4, 'F3': 4, 'R1': 4, 'R2': 6, 'R3': 6})
        return result


def check(condition):
    if not condition:
        raise Problem('exercise_failed', 'unexpected persisted training quantities')


def independent(db, system, case):
    ex = Exercise(db)
    failure = case == 'failure'
    options = {'strings': DUAL} if system == 'circuit' and not failure else {}
    ex.run('init', 'opening', mode=system, **options)
    if system == 'tracker':
        ex.motion(0, failure)
        data = tracker.inspect(db)
    elif system == 'circuit':
        initial = ex.solve('initial-point')
        check(initial['selected']['power'] == (138 if failure else 288))
        if failure:
            ex.bypass('open', 1, 'open', 0)
            opened = ex.solve('opened-point')
            check(opened['selected']['power'] == 72 and opened['candidates']['S1'][-1]['excluded_open'] == ['R1'])
            ex.bypass('repair', 2, 'healthy', 0)
            check(ex.solve('repaired-point')['selected']['power'] == 138)
        data = circuit.inspect(db)
    else:
        initial = ex.solve('initial-point')
        ex.plan('cold', 0, 10, 160)
        result = ex.settle('cold', initial)
        check(result['total']['ac'] == '2147/2')
        if failure:
            ex.bypass('open', 1, 'open', 10)
            ex.plan('next', 10, 20, 100)
            ex.settle('next', initial, expect='stale_point')
            current = ex.solve('opened-point')
            result = ex.run('dispatch.settle', 'retry-next', step='next', point=current['id'])
            check(result['total']['ac'] == '684')
        data = dispatch.inspect(db)
    return {'ok': True, 'system': system, 'case': case, 'actions': ex.actions, 'data': data}


def tracking_path(db, ex):
    ex.run('init', 'opening')
    old = ex.solve('old-point')
    ex.plan('cold', 0, 10, 160)
    check(ex.settle('cold', old)['total']['ac'] == '2147/2')
    ex.motion(10, True)
    ex.plan('after-move', 10, 20, 160)
    ex.settle('after-move', old, expect='stale_point')
    new = ex.solve('new-point')
    check(new['selected']['power'] == 144 and old['selected']['power'] == 138)
    ex.run('dispatch.settle', 'continue-after-move', step='after-move', point=new['id'])
    check(dispatch.inspect(db, 'cold')['steps'][0]['total']['ac'] == Fraction(2147, 2))
    return {'tracker': tracker.inspect(db), 'circuit': circuit.inspect(db), 'dispatch': dispatch.inspect(db)}


def bypass_path(db, ex, inventory):
    ex.run('init', 'opening', inventory=inventory)
    old = ex.solve('healthy-point')
    ex.plan('first', 0, 10, 160)
    ex.settle('first', old)
    ex.bypass('open', 1, 'open', 10)
    ex.plan('reduced', 10, 20, 100)
    ex.settle('reduced', old, expect='stale_point')
    current = ex.solve('open-point')
    result = ex.run('dispatch.settle', 'continue-open', step='reduced', point=current['id'])
    expected = ('1000', '7900/19', '1580/19') if inventory else ('684', '0', '0')
    check(tuple(result['total'][key] for key in ('ac', 'withdrawal', 'discharge_loss')) == expected)
    ex.bypass('repair', 2, 'healthy', 20)
    repaired = ex.solve('repaired-point')
    ex.plan('repaired', 20, 30, 100)
    ex.settle('repaired', repaired)
    check(repaired['selected']['power'] == 138 and current['selected']['power'] == 72)
    return {'circuit': circuit.inspect(db), 'dispatch': dispatch.inspect(db)}


def clipping_path(db, ex):
    ex.run('init', 'opening', strings=DUAL, inventory=18000)
    point = ex.solve('dual-point')
    ex.plan('warmup', 0, 2, 160)
    ex.settle('warmup', point)
    ex.plan('clipping', 2, 12, 200)
    result = ex.settle('clipping', point)['total']
    check((result['ac'], result['shortfall'], result['curtailed']) == ('1600', '400', '22720/19'))
    check(ex.run('dispatch.stop', 'stop', time=12, receipt='training-stop')['inverter']['mode'] == 'cold')
    ex.plan('restart', 12, 13, 160)
    check(ex.settle('restart', point)['total']['startup'] == '250')
    return dispatch.inspect(db)


def interrupt():
    raise WriteFault('fixture transaction interruption')


def outage_path(db, ex):
    ex.run('init', 'opening')
    point = ex.solve('point')
    ex.plan('outage', 0, 30, 160)
    prefix = ex.settle('outage', point, cut=10, outage='training-cut')
    check(prefix['step']['status'] == 'paused' and prefix['step']['cursor'] == 10)
    ex.plan('overlap', 10, 30, 160)
    ex.settle('overlap', point, expect='step_occupied')
    args = {'step': 'outage', 'cursor': 10, 'point': point['id']}
    ex.run('dispatch.resume', 'too-late', 'invalid_resume_time', time=31, **args)
    ex.run('dispatch.resume', 'different-load', 'target_changed', time=20, target=150, **args)
    before = dispatch.inspect(db)
    try:
        execute(db, 'dispatch.resume', {'event_id': 'restored', 'time': 20, **args},
                after_inventory=interrupt)
    except WriteFault:
        check(dispatch.inspect(db) == before)
    else:
        raise Problem('exercise_failed', 'write fault not raised')
    result = ex.run('dispatch.resume', 'restored', time=20, **args)
    check([(p['start'], p['end'], p['ac']) for p in result['fragments']] ==
          [(0, 10, '2147/2'), (10, 20, '0'), (20, 30, '2147/2')])
    check((result['total']['ac'], result['total']['shortfall']) == ('2147', '2653'))
    return dispatch.inspect(db)


def demo(db):
    ex = Exercise(db)
    result = {'A': {'data': tracking_path(db, ex), 'actions': ex.actions, 'audit': audit(db)}}
    paths = {'B': lambda conn, run: bypass_path(conn, run, 1000),
             'B_empty': lambda conn, run: bypass_path(conn, run, 0),
             'C_clipping': clipping_path, 'C_outage': outage_path}
    with TemporaryDirectory() as temporary:
        for label, path in paths.items():
            with closing(connect(Path(temporary) / f'{label}.db')) as exercise_db:
                ex = Exercise(exercise_db)
                result[label] = {'data': path(exercise_db, ex), 'actions': ex.actions, 'audit': audit(exercise_db)}
    return {'ok': True, 'exercises': result}
