"""Exact inverter accounting and original-step execution across outages."""
from fractions import Fraction as F

from . import circuit, rules as r
from .store import (Problem, dump, invalid, locate, many, natural, one, ratio,
                    require, save, state, text)

ENERGY = ('pv', 'startup', 'ac', 'target', 'shortfall', 'charge', 'withdrawal',
          'direct_pv', 'inverter_dc', 'inventory_change', 'inverter_loss', 'charge_loss',
          'discharge_loss', 'curtailed', 'assist_startup', 'assist_withdrawal')
ASSIST_FIELDS = ('assist_cap', 'min_ac', 'min_inventory')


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


def account(duration, target, power, inventory, debt, direction, reserve=0):
    """Settle one constant-power slice. None power denotes confirmed outage."""
    target, inventory, debt, reserve = map(F, (target, inventory, debt, reserve))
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
        quota = max(inventory - reserve, F(0))
        withdrawal = F(0) if direction == 'charge' else min(quota, (demand - direct) / r.DISCHARGE)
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


def assist_request(args):
    present = [key for key in ASSIST_FIELDS if key in args]
    if present and len(present) != len(ASSIST_FIELDS):
        invalid({'assist_requires': list(ASSIST_FIELDS), 'received': sorted(present)})
    if not present:
        return None
    request = {key: F(args[key]) for key in ASSIST_FIELDS}
    return request


def assist_evaluate(duration, target, power, inventory, debt, direction, reserve, assist):
    """Account one constant-power slice under a constant assist power (W at the startup side)."""
    target, inventory, debt, reserve, cap = (F(target), F(inventory), F(debt), F(reserve),
                                             assist['assist_cap'])
    duration, power = F(duration), F(power)
    flow = dict.fromkeys(ENERGY, F(0))
    flow.update(inventory_start=inventory, inventory_end=inventory, target=target * duration,
                direction=direction, debt_start=debt, debt_end=debt,
                startup_seconds=F(0), generating_seconds=F(0), assist_power=F(0))
    repay_rate = power + cap
    startup_seconds = min(debt / repay_rate, duration)
    startup = min(debt, repay_rate * duration)
    assist_startup = cap * startup_seconds
    assist_withdrawal = assist_startup / r.DISCHARGE
    mid_inventory = inventory - assist_withdrawal
    new_direction = 'discharge' if cap > 0 else direction
    feasible = cap >= 0 and assist_withdrawal <= inventory
    if startup < debt:
        flow.update(pv=power * duration, startup=startup, startup_seconds=startup_seconds,
                    assist_power=cap, assist_startup=assist_startup,
                    assist_withdrawal=assist_withdrawal, ordinary_withdrawal=F(0),
                    withdrawal=assist_withdrawal,
                    debt_end=debt - startup, direction=new_direction,
                    inventory_change=-assist_withdrawal, inventory_end=mid_inventory,
                    discharge_loss=assist_withdrawal * (1 - r.DISCHARGE))
        flow['shortfall'] = flow['target'] - flow['ac']
        verify_balance(flow)
        feasible = (feasible and flow['ac'] >= assist['min_ac']
                    and mid_inventory >= assist['min_inventory'])
        return flow, feasible
    generating = duration - startup_seconds
    available = power * generating
    demand = min(target, r.AC_LIMIT) * generating / r.EFFICIENCY
    direct = min(available, demand)
    quota = max(mid_inventory - reserve, F(0))
    ordinary = F(0) if new_direction == 'charge' else min(quota, (demand - direct) / r.DISCHARGE)
    charge = F(0) if new_direction == 'discharge' else min(available - direct,
                                                            (r.CAPACITY - mid_inventory) / r.CHARGE)
    dc = direct + r.DISCHARGE * ordinary
    ac = dc * r.EFFICIENCY
    withdrawal = assist_withdrawal + ordinary
    inventory_end = mid_inventory + charge * r.CHARGE - ordinary
    final_direction = 'charge' if charge else 'discharge' if withdrawal else new_direction
    flow.update(pv=power * duration, startup=startup, startup_seconds=startup_seconds,
                generating_seconds=generating, assist_power=cap, assist_startup=assist_startup,
                assist_withdrawal=assist_withdrawal, ordinary_withdrawal=ordinary,
                withdrawal=withdrawal, ac=ac, charge=charge,
                direct_pv=direct, inverter_dc=dc,
                inventory_change=inventory_end - inventory, inverter_loss=dc - ac,
                charge_loss=charge * (1 - r.CHARGE),
                discharge_loss=withdrawal * (1 - r.DISCHARGE),
                curtailed=available - direct - charge, inventory_end=inventory_end,
                direction=final_direction, debt_end=F(0))
    flow['shortfall'] = flow['target'] - flow['ac']
    verify_balance(flow)
    feasible = feasible and ac >= assist['min_ac'] and inventory_end >= assist['min_inventory']
    return flow, feasible


def choose_assist(duration, target, power, inventory, debt, direction, reserve, assist):
    """Pick the smallest constant assist power that clears both settlement floors.

    The request carries only floors, never a gearbox: the stable house default is
    minimum assist. Every feasible candidate is evaluated; if none clears both the
    minimum AC energy and minimum closing inventory, the whole submission is refused.
    """
    duration, target, power, inventory, debt = (F(duration), F(target), F(power),
                                                F(inventory), F(debt))
    reserve, cap, min_ac = F(reserve), assist['assist_cap'], assist['min_ac']
    # A step already locked to charge cannot take any positive assist discharge:
    # assist is itself a discharge that flips the original-step lock. A zero-power
    # application is still admissible and leaves the charge direction untouched.
    charge_locked = direction == 'charge'
    candidates = {F(0)}
    if not charge_locked:
        startup_rate = power + cap
        if startup_rate * duration >= debt:
            # Target-limited regime: ordinary withdrawal stays at zero and direct
            # PV covers demand after the debt clears. Demand scales with generating
            # time g = T - D/(p+a), so delivered AC is q*g where q = min(target,
            # AC_LIMIT). Solving q*(T - D/(p+a)) = min_ac gives the smallest power
            # that still meets the AC floor.
            ac_rate = min(target, r.AC_LIMIT)
            denominator = duration - min_ac / ac_rate
            if denominator > 0:
                a_target = debt / denominator - power
                if F(0) <= a_target <= cap:
                    candidates.add(a_target)
            # Withdrawal-limited regime: the ordinary quota (inventory above the
            # reserve line) is fully used, so AC no longer grows with assist power.
            # Boundary where assist withdrawal alone reaches the quota:
            # a*D/(DISCHARGE*(p+a)) = inventory - reserve.
            quota = max(inventory - reserve, F(0))
            cover_denominator = debt - r.DISCHARGE * quota
            if cover_denominator > 0:
                a_cover = r.DISCHARGE * quota * power / cover_denominator
                if F(0) <= a_cover <= cap:
                    candidates.add(a_cover)
    checked = []
    for chosen in sorted(candidates):
        trial = dict(assist, assist_cap=chosen)
        flow, feasible = assist_evaluate(duration, target, power, inventory, debt, direction,
                                         reserve, trial)
        checked.append(str(chosen))
        if feasible:
            flow['assist_candidates'] = checked
            return flow
    if charge_locked:
        # The only admissible power under a charge lock is zero; if that cannot
        # clear the floors, a positive assist discharge would be required.
        raise Problem('direction_locked', {'step_direction': 'charge', 'candidates': checked})
    raise Problem('assist_unavailable', {'cap': str(cap), 'min_ac': str(min_ac),
                                         'min_inventory': str(assist['min_inventory']),
                                         'candidates': checked})


def inverter(db):
    return state(db, 'inverter')


def buffer_reserve(db):
    """Joule line reserved for the next cold start; legacy ledgers implicitly use zero."""
    saved = state(db, 'buffer_reserve')
    return F(saved) if saved is not None else F(0)


def assist_summary(flow):
    return {
        'assist_power': str(flow['assist_power']),
        'startup_withdrawal': str(flow['assist_withdrawal']),
        'ordinary_withdrawal': str(flow['ordinary_withdrawal']),
        'assist_startup_energy': str(flow['assist_startup']),
        'ac': str(flow['ac']),
        'inventory_end': str(flow['inventory_end']),
    }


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


def append(db, record, end, args, context, point=None, *, outage=None, assist=None):
    start = record['cursor']
    before = inverter(db)
    power = point['selected']['power'] if point else None
    if point is None:
        flow = account(end - start, record['target'], power, before['inventory'], before['debt'],
                       record['direction'])
    elif assist is None:
        flow = account(end - start, record['target'], power, before['inventory'], before['debt'],
                       record['direction'], buffer_reserve(db))
    else:
        flow = choose_assist(end - start, record['target'], power, before['inventory'],
                             before['debt'], record['direction'], buffer_reserve(db), assist)
    save_inverter(db, flow['inventory_end'], r.STARTUP if outage else flow['debt_end'])
    if context['after_inventory'] is not None:
        context['after_inventory']()
    fragment = {'start': start, 'end': end, 'kind': 'powered' if point else 'offline',
                'point': point['id'] if point else None, 'signature': point['signature'] if point else None,
                'event_id': args['event_id'], 'seq': context['seq'], 'outage': outage, 'power': power,
                'assist': assist,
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
    end = cutoff(args, record['start'], record['end'])
    point = accepted_point(db, record, args['point'], args.get('array'))
    assist = assist_request(args)
    fragment = append(db, record, end, args, context, point, outage=args.get('outage'), assist=assist)
    result = finish(db, record, args)
    if assist is not None:
        result['assist'] = assist_summary(fragment)
    return result


def offline(db, args, context):
    require(db, 'dispatch')
    if assist_request(args) is not None:
        invalid('assist only applies to a powered interval')
    record = step(db, args['step'])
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
    if 'target' in args and args['target'] != record['target']:
        raise Problem('target_changed', record['target'])
    stop_at = cutoff(args, start, end)
    point = None
    if 'array' in args and args['array'] != record['array']:
        raise Problem('wrong_array', args['array'])
    if start < end or 'point' in args:
        point = accepted_point(db, record, args.get('point'))
    assist = assist_request(args)
    if assist is not None and point is None:
        invalid('assist only applies to a powered interval')
    if cursor < start:
        append(db, record, start, args, context, outage=record['last_outage'])
    if start < end:
        fragment = append(db, record, stop_at, args, context, point, outage=args.get('outage'),
                          assist=assist)
    else:
        fragment = None
    result = finish(db, record, args)
    if assist is not None:
        result['assist'] = assist_summary(fragment)
    return result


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
ASSIST = {'assist_cap': (ratio, None), 'min_ac': (ratio, None), 'min_inventory': (ratio, None)}
ACTIONS = {
    'dispatch.plan': (plan, {'step': text, 'start': natural, 'end': natural, 'target': ratio}, {}),
    'dispatch.settle': (settle, {'step': text, 'point': text},
                        {**INTERRUPTION, 'array': (text, None), **ASSIST}),
    'dispatch.offline': (offline, {'step': text, 'outage': text}, {**ASSIST}),
    'dispatch.resume': (resume, {'step': text, 'cursor': natural, 'time': natural},
                        {**INTERRUPTION, 'target': (ratio, None), 'point': (text, None),
                         'array': (text, None), **ASSIST}),
    'dispatch.stop': (stop, {'time': natural, 'receipt': text}, {}),
}
