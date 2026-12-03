"""Tracker plans, exclusive motion and observed light revisions."""
from . import rules as r
from .store import (Problem, choice, dump, event_time, integer, locate, many,
                    natural, one, require, save, state, text)


def limits(sun, angles):
    front, rear = (r.ANGLES.index(angles[row]) for row in ('F', 'R'))
    f, b = r.UNSHADED[sun]['F'][front], r.UNSHADED[sun]['R'][rear]
    return dict(zip((*r.SEGMENTS['F'], *r.SEGMENTS['R']),
                    (f, f, f, min(b, r.SHADE[sun][front]), b, b)))


def publish_light(db, args, context, source):
    angles = {row: get_tracker(db, row)['angle'] for row in ('F', 'R')}
    observation = state(db, 'sun')
    revision = db.execute('SELECT COALESCE(MAX(id),0)+1 FROM light').fetchone()[0]
    snapshot = {'revision': revision, 'sun': observation, 'angles': angles,
                'limits': limits(observation['slot'], angles), 'rule': r.LIGHT_VERSION,
                'source': source, 'event_id': args['event_id'], 'seq': context['seq'],
                'time': args['time']}
    db.execute('INSERT INTO light VALUES (?,?)', (revision, dump(snapshot)))
    return snapshot


def get_tracker(db, row):
    return locate(one(db, 'SELECT data FROM trackers WHERE id=?', row), row)


def get_move(db, move):
    return locate(one(db, 'SELECT data FROM moves WHERE id=?', move), move)


def moving(db):
    return state(db, 'motion')


def observe(db, args, context, *, origin='tracker'):
    observation = {'slot': args['slot'], 'time': args['time'], 'event_id': args['event_id'],
                   'seq': context['seq']}
    old = state(db, 'sun')
    db.execute('INSERT INTO observations VALUES (?,?)', (args['event_id'], dump(observation)))
    save(db, 'sun', observation)
    current = one(db, 'SELECT data FROM light ORDER BY id DESC LIMIT 1')
    if old is None or old['slot'] != args['slot']:
        current = publish_light(db, args, context, origin)
    return {'observation': observation, 'light': current}


def sun(db, args, context):
    require(db, 'tracker')
    event_time(db, args['time'])
    return observe(db, args, context)


def plan(db, args, context):
    require(db, 'tracker')
    row = args['row']
    tracker = get_tracker(db, row)
    event_time(db, args['time'])
    if one(db, 'SELECT data FROM moves WHERE id=?', args['move']):
        raise Problem('move_exists', args['move'])
    if 'version' in args and args['version'] != tracker['version']:
        raise Problem('stale_tracker', row)
    angles = {row: args['target'], tracker['neighbor']: get_tracker(db, tracker['neighbor'])['angle']}
    slot = state(db, 'sun')['slot']
    move = {'id': args['move'], 'row': row, 'target': args['target'], 'source': tracker['angle'],
            'version': tracker['version'], 'preview': limits(slot, angles), 'status': 'planned',
            'plan_event': args['event_id'], 'planned_at': args['time']}
    db.execute('INSERT INTO moves VALUES (?,?)', (move['id'], dump(move)))
    return {'move': move}


def update_move(db, move):
    db.execute('UPDATE moves SET data=? WHERE id=?', (dump(move), move['id']))
    return {'move': move}


def begin(db, args, context):
    require(db, 'tracker')
    move = get_move(db, args['move'])
    event_time(db, args['time'])
    tracker = get_tracker(db, move['row'])
    if move['status'] != 'planned':
        raise Problem('move_status', move['status'])
    if move['source'] == move['target']:
        raise Problem('same_angle', tracker['id'])
    if move['version'] != tracker['version']:
        raise Problem('stale_tracker', tracker['id'])
    for row in (tracker['id'], tracker['neighbor']):
        if get_tracker(db, row)['locked']:
            raise Problem('locked', row)
    if moving(db):
        raise Problem('motion_occupied', moving(db))
    save(db, 'motion', {'move': move['id'], 'row': move['row']})
    move.update(status='moving', begin_event=args['event_id'], began_at=args['time'])
    return update_move(db, move)


def lock_state(db, args, locked):
    require(db, 'tracker')
    tracker = get_tracker(db, args['row'])
    event_time(db, args['time'])
    if locked and not tracker['locked'] and moving(db):
        raise Problem('motion_occupied', moving(db))
    tracker.update(locked=locked)
    db.execute('UPDATE trackers SET data=? WHERE id=?', (dump(tracker), tracker['id']))
    return {'tracker': tracker}


def lock(db, args, context):
    return lock_state(db, args, True)


def unlock(db, args, context):
    return lock_state(db, args, False)


def angle(value):
    return choice(*r.ANGLES)(integer(value))


def receipt(db, args, context):
    require(db, 'tracker')
    move = get_move(db, args['move'])
    event_time(db, args['time'])
    if move['status'] != 'moving':
        raise Problem('move_status', move['status'])
    measured, outcome = args['angle'], args['outcome']
    if ((outcome == 'arrived' and measured != move['target']) or
            (outcome == 'cancelled' and measured != move['source'])):
        raise Problem('receipt_angle', move['id'])
    tracker = get_tracker(db, move['row'])
    result = {}
    if measured != tracker['angle']:
        tracker.update(angle=measured, version=tracker['version'] + 1)
        db.execute('UPDATE trackers SET data=? WHERE id=?', (dump(tracker), tracker['id']))
        result['light'] = publish_light(db, args, context, 'tracker_receipt')
    save(db, 'motion', None)
    move.update(status=outcome, measured=measured, receipt_event=args['event_id'], ended_at=args['time'])
    return result | update_move(db, move)


def inspect(db):
    require(db, 'tracker')
    return {'trackers': many(db, 'SELECT data FROM trackers ORDER BY id'),
            'observations': many(db, 'SELECT data FROM observations ORDER BY rowid'),
            'moves': many(db, 'SELECT data FROM moves ORDER BY rowid'), 'motion': moving(db),
            'light': many(db, 'SELECT data FROM light ORDER BY id')}


ACTIONS = {
    'tracker.sun': (sun, {'time': natural, 'slot': choice(*r.UNSHADED)}, {}),
    'tracker.plan': (plan, {'time': natural, 'row': text, 'move': text, 'target': angle},
                     {'version': (natural, None)}),
    'tracker.begin': (begin, {'time': natural, 'move': text}, {}),
    'tracker.lock': (lock, {'time': natural, 'row': text}, {}),
    'tracker.unlock': (unlock, {'time': natural, 'row': text}, {}),
    'tracker.receipt': (receipt, {'time': natural, 'move': text, 'angle': angle,
                                  'outcome': choice('arrived', 'jammed', 'cancelled')}, {}),
}
