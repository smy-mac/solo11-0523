"""Exact inverter accounting and original-step execution across outages."""
from fractions import Fraction as F

from . import circuit, rules as r
from .store import (Problem, dump, invalid, locate, many, natural, one, ratio,
                    require, save, state, text)

ENERGY = ('pv', 'startup', 'ac', 'target', 'shortfall', 'charge', 'withdrawal',
          'direct_pv', 'inverter_dc', 'inventory_change', 'inverter_loss', 'charge_loss', 'discharge_loss', 'curtailed')
POLICY = 'front_load'


def rating(voltage, power):
    if power <= 0:
        raise Problem('no_positive_power')
    if not r.MIN_V <= voltage <= r.MAX_V:
        raise Problem('voltage_out_of_range', voltage)


def verify_balance(flow):
    lhs = F(flow['pv']) + F(flow['inventory_start'])
    rhs = sum(F(flow[key]) for key in ('ac', 'inventory_end', 'startup', 'inverter_loss',
                                       'charge_loss', 'discharge_loss', 'curtailed'))
    if lhs != rhs:
        raise ArithmeticError('energy imbalance')


def account(duration, target, power, inventory, debt, direction):
    """Settle one constant-power slice. None power denotes confirmed outage."""
    target, inventory, debt = map(F, (target, inventory, debt))
    flow = dict.fromkeys(ENERGY, F(0))
    flow.update(inventory_start=inventory, inventory_end=inventory, target=target * duration,
                direction=direction, startup_seconds=F(0), generating_seconds=F(0),
                debt_start=debt, debt_end=F(r.STARTUP))
    if power is not None:
        power = F(power)
        startup = min(debt, power * duration)
        generating = duration - startup / power
        available = power * generating
        demand = min(target, r.AC_LIMIT) * generating / r.EFFICIENCY
        direct = min(available, demand)
        withdrawal = F(0) if direction == 'charge' else min(inventory, (demand - direct) / r.DISCHARGE)
        charge = F(0) if direction == 'discharge' else min(available - direct,
                                                            (r.CAPACITY - inventory) / r.CHARGE)
        dc = direct + r.DISCHARGE * withdrawal
        ac = dc * r.EFFICIENCY
        new_direction = 'charge' if charge else 'discharge' if withdrawal else direction
        flow.update(pv=power * duration, startup=startup, startup_seconds=startup / power,
                    generating_seconds=generating, ac=ac, charge=charge, withdrawal=withdrawal,
                    direct_pv=direct, inverter_dc=dc, inventory_change=charge * r.CHARGE - withdrawal,
                    inverter_loss=dc - ac, charge_loss=charge * (1 - r.CHARGE),
                    discharge_loss=withdrawal * (1 - r.DISCHARGE), curtailed=available - direct - charge,
                    inventory_end=inventory + charge * r.CHARGE - withdrawal,
                    direction=new_direction, debt_end=debt - startup)
    flow['shortfall'] = flow['target'] - flow['ac']
    verify_balance(flow)
    return flow


def inverter(db):
    return state(db, 'inverter')


def save_inverter(db, inventory, debt):
    debt = F(debt)
    mode = 'running' if debt == 0 else 'cold' if debt == r.STARTUP else 'starting'
    save(db, 'inverter', {'inventory': str(inventory), 'debt': str(debt), 'mode': mode})


def step(db, key):
    return locate(one(db, 'SELECT data FROM steps WHERE id=?', key), key)


def plan(db, args, context):
    site = require(db, 'dispatch')
    if args['end'] <= args['start']:
        invalid('end must follow start')
    if one(db, 'SELECT data FROM steps WHERE id=?', args['step']):
        raise Problem('step_exists', args['step'])
    record = {key: args[key] for key in ('step', 'start', 'end', 'target')}
    record.update(array=site['array'], status='planned', cursor=args['start'], direction=None,
                  plan_event=args['event_id'], rule=r.DISPATCH_VERSION)
    db.execute('INSERT INTO steps VALUES (?,?)', (args['step'], dump(record)))
    return {'step': record}


def order(db, args, context):
    """Accept a deferred energy order spanning one outage as a single business step."""
    site = require(db, 'dispatch')
    start, cut, resume_at, end = (args[key] for key in ('start', 'cut', 'resume', 'end'))
    if not start < cut < resume_at < end:
        invalid('expected start < cut < resume < end')
    minimum, total = F(args['minimum']), F(args['total'])
    if minimum > total:
        invalid('minimum exceeds total')
    cap = {'first': F(args['first_cap']), 'second': F(args['second_cap'])}
    if one(db, 'SELECT data FROM steps WHERE id=?', args['step']):
        raise Problem('step_exists', args['step'])
    repair = args.get('repair')
    if repair is not None and circuit.bypass_revision(db, repair)['state'] != 'open':
        invalid(f'segment {repair} is not an open bypass')
    before = inverter(db)
    preview = {'first': circuit.projected(db),
               'second': circuit.projected(db, (repair,) if repair else ())}
    power = {}
    for key, point in preview.items():
        rating(point['selected']['voltage'], point['selected']['power'])
        power[key] = point['selected']['power']
    duration = {'first': cut - start, 'second': end - resume_at}
    first = account(duration['first'], cap['first'], power['first'],
                    before['inventory'], before['debt'], None)
    delivery = min(total, F(first['ac']))
    if delivery < minimum:
        raise Problem('order_infeasible', {'minimum': str(minimum), 'deliverable': first['ac']})
    setpoint = {'first': cap['first'] if F(first['ac']) <= total else total / first['generating_seconds']}
    first = account(duration['first'], setpoint['first'], power['first'],
                    before['inventory'], before['debt'], None)
    delivery = F(first['ac'])
    remainder = total - delivery
    second = account(duration['second'], cap['second'], power['second'],
                     first['inventory_end'], r.STARTUP, first['direction'])
    if remainder > F(second['ac']):
        raise Problem('order_infeasible', {'remainder': str(remainder), 'deliverable': second['ac']})
    setpoint['second'] = F(0) if remainder == 0 else remainder / second['generating_seconds']
    expected = {'first': str(delivery), 'second': str(remainder)}
    record = {'step': args['step'], 'start': start, 'end': end, 'target': str(setpoint['first']),
              'array': site['array'], 'status': 'planned', 'cursor': start, 'direction': None,
              'plan_event': args['event_id'], 'rule': r.DISPATCH_VERSION,
              'order': {'minimum': str(minimum), 'total': str(total),
                        'caps': {key: str(value) for key, value in cap.items()},
                        'cut': cut, 'resume': resume_at, 'repair': repair, 'policy': POLICY,
                        'setpoints': {key: str(value) for key, value in setpoint.items()},
                        'expected': expected}}
    db.execute('INSERT INTO steps VALUES (?,?)', (args['step'], dump(record)))
    return {'step': record, 'order': {'policy': POLICY, 'setpoints': record['order']['setpoints'],
                                      'expected': expected, 'power': power}}


def accepted_point(db, record, key, array=None):
    if array is not None and array != record['array']:
        raise Problem('wrong_array', array)
    if key is None:
        invalid('point required for powered interval')
    point = circuit.point(db, key)
    if point['signature']['array'] != record['array']:
        raise Problem('wrong_array', point['signature']['array'])
    if point['signature'] != circuit.signature(db):
        raise Problem('stale_point', key)
    rating(point['selected']['voltage'], point['selected']['power'])
    return point


def assert_start(db, record):
    if record['status'] != 'planned':
        raise Problem('step_status', record['status'])
    active = state(db, 'active_step')
    if active is not None:
        raise Problem('step_occupied', active)
    frontier = state(db, 'frontier')
    if record['start'] != frontier:
        raise Problem('not_frontier', frontier)


def cutoff(args, start, end):
    if 'cut' not in args:
        if 'outage' in args:
            invalid('outage requires cut')
        return end
    if 'outage' not in args:
        invalid('cut requires named outage')
    if not start < args['cut'] < end:
        raise Problem('invalid_cut', {'start': start, 'end': end})
    return args['cut']


def append(db, record, end, args, context, point=None, *, outage=None, target=None):
    start = record['cursor']
    before = inverter(db)
    power = point['selected']['power'] if point else None
    flow = account(end - start, record['target'] if target is None else target, power,
                   before['inventory'], before['debt'], record['direction'])
    save_inverter(db, flow['inventory_end'], r.STARTUP if outage else flow['debt_end'])
    if context['after_inventory'] is not None:
        context['after_inventory']()
    fragment = {'start': start, 'end': end, 'kind': 'powered' if point else 'offline',
                'point': point['id'] if point else None, 'signature': point['signature'] if point else None,
                'event_id': args['event_id'], 'seq': context['seq'], 'outage': outage, 'power': power,
                'inverter_start': before, 'inverter_end': inverter(db), **flow}
    db.execute('INSERT INTO fragments VALUES (?,?,?,?,?)',
               (record['step'], start, fragment['point'], args['event_id'], dump(fragment)))
    record.update(cursor=end, direction=flow['direction'])
    save(db, 'frontier', end)
    return fragment


def report(db, record):
    fragments = many(db, 'SELECT data FROM fragments WHERE step=? ORDER BY start', record['step'])
    total = {key: sum((F(part[key]) for part in fragments), F(0)) for key in ENERGY}
    if fragments:
        total.update(inventory_start=fragments[0]['inventory_start'], inventory_end=fragments[-1]['inventory_end'])
        verify_balance(total)
    return {'step': record, 'fragments': fragments, 'total': total}


def finish(db, record, args):
    paused = record['cursor'] < record['end']
    record.update(status='paused' if paused else 'settled', last_event=args['event_id'])
    if paused:
        record['last_outage'] = args['outage']
    save(db, 'active_step', record['step'] if paused else None)
    db.execute('UPDATE steps SET data=? WHERE id=?', (dump(record), record['step']))
    return report(db, record)


def settle(db, args, context):
    require(db, 'dispatch')
    record = step(db, args['step'])
    assert_start(db, record)
    contracted = record.get('order')
    if contracted is not None and (args.get('cut') != contracted['cut'] or 'outage' not in args):
        raise Problem('invalid_cut', contracted['cut'])
    end = cutoff(args, record['start'], record['end'])
    point = accepted_point(db, record, args['point'], args.get('array'))
    fragment = append(db, record, end, args, context, point, outage=args.get('outage'))
    if contracted is not None:
        if F(fragment['ac']) < F(contracted['minimum']):
            raise Problem('order_shortfall', {'minimum': contracted['minimum'], 'ac': fragment['ac']})
        if F(fragment['ac']) > F(contracted['total']):
            raise Problem('order_infeasible', {'total': contracted['total'], 'ac': fragment['ac']})
    return finish(db, record, args)


def offline(db, args, context):
    require(db, 'dispatch')
    record = step(db, args['step'])
    if record.get('order') is not None:
        raise Problem('order_offline', record['step'])
    assert_start(db, record)
    append(db, record, record['end'], args, context, outage=args['outage'])
    return finish(db, record, args)


def resume(db, args, context):
    require(db, 'dispatch')
    record = step(db, args['step'])
    if record['status'] != 'paused':
        raise Problem('step_status', record['status'])
    cursor, end, start = record['cursor'], record['end'], args['time']
    if args['cursor'] != cursor:
        raise Problem('stale_cursor', cursor)
    if not cursor <= start <= end:
        raise Problem('invalid_resume_time', {'cursor': cursor, 'end': end})
    contracted = record.get('order')
    if contracted is not None:
        if 'target' in args:
            raise Problem('target_changed', record['target'])
        if 'cut' in args or 'outage' in args:
            raise Problem('invalid_cut', 'order steps span a single outage')
        if start != contracted['resume']:
            raise Problem('invalid_resume_time', contracted['resume'])
    if 'target' in args and args['target'] != record['target']:
        raise Problem('target_changed', record['target'])
    stop_at = cutoff(args, start, end)
    point = None
    if 'array' in args and args['array'] != record['array']:
        raise Problem('wrong_array', args['array'])
    if start < end or 'point' in args:
        point = accepted_point(db, record, args.get('point'))
    target = None
    if contracted is not None:
        delivered = sum((F(part['ac']) for part in
                         many(db, 'SELECT data FROM fragments WHERE step=?', record['step'])), F(0))
        remainder = F(contracted['total']) - delivered
        before = inverter(db)
        tail = account(end - start, contracted['caps']['second'], point['selected']['power'],
                       before['inventory'], before['debt'], record['direction'])
        if not F(0) <= remainder <= F(tail['ac']):
            raise Problem('order_infeasible', {'remainder': str(remainder), 'deliverable': tail['ac']})
        target = F(0) if remainder == 0 else remainder / tail['generating_seconds']
    if cursor < start:
        append(db, record, start, args, context, outage=record['last_outage'])
    if start < end:
        append(db, record, stop_at, args, context, point, outage=args.get('outage'), target=target)
    return finish(db, record, args)


def stop(db, args, context):
    require(db, 'dispatch')
    active = state(db, 'active_step')
    if active is not None:
        raise Problem('step_occupied', active)
    if args['time'] != state(db, 'frontier'):
        raise Problem('not_frontier', state(db, 'frontier'))
    before = inverter(db)
    save_inverter(db, before['inventory'], r.STARTUP)
    return {'before': before, 'inverter': inverter(db), 'receipt': args['receipt'], 'time': args['time']}


def inspect(db, key=None):
    require(db, 'dispatch')
    records = [step(db, key)] if key is not None else many(db, 'SELECT data FROM steps ORDER BY rowid')
    return {'inverter': inverter(db), 'frontier': state(db, 'frontier'),
            'active_step': state(db, 'active_step'), 'steps': [report(db, record) for record in records]}


INTERRUPTION = {'cut': (natural, None), 'outage': (text, None)}
ACTIONS = {
    'dispatch.plan': (plan, {'step': text, 'start': natural, 'end': natural, 'target': ratio}, {}),
    'dispatch.order': (order, {'step': text, 'start': natural, 'cut': natural, 'resume': natural,
                               'end': natural, 'minimum': ratio, 'total': ratio,
                               'first_cap': ratio, 'second_cap': ratio}, {'repair': (text, None)}),
    'dispatch.settle': (settle, {'step': text, 'point': text},
                        {**INTERRUPTION, 'array': (text, None)}),
    'dispatch.offline': (offline, {'step': text, 'outage': text}, {}),
    'dispatch.resume': (resume, {'step': text, 'cursor': natural, 'time': natural},
                        {**INTERRUPTION, 'target': (ratio, None), 'point': (text, None),
                         'array': (text, None)}),
    'dispatch.stop': (stop, {'time': natural, 'receipt': text}, {}),
}
