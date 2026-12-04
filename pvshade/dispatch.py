"""Exact inverter accounting and original-step execution across outages."""
from fractions import Fraction as F

from . import circuit, rules as r, selection
from .store import (Problem, choice, dump, invalid, locate, many, natural, one, ratio,
                    require, save, state, text)

ENERGY = ('pv', 'startup', 'ac', 'target', 'shortfall', 'charge', 'withdrawal',
          'direct_pv', 'inverter_dc', 'inventory_change', 'inverter_loss', 'charge_loss', 'discharge_loss', 'curtailed')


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


GEAR_SCHEDULE_FIELDS = ('schedule', 'gears', 'voltage_schedule')


def directive_from_args(args):
    """Interpret the gear-selection fields of a settle/resume request.

    Returns ``None`` for the legacy peak-gear settlement, ``('auto', priority)``
    or ``('schedule', canonical_entries)``.  Several harmless field aliases are
    accepted so normal submissions can name the feature either way.
    """
    schedules = [args[key] for key in GEAR_SCHEDULE_FIELDS if args.get(key) is not None]
    if any(schedule != schedules[0] for schedule in schedules[1:]):
        invalid('conflicting schedule fields')
    schedule = schedules[0] if schedules else None
    voltages, boundaries = args.get('voltages'), args.get('boundaries')
    if voltages is not None or boundaries is not None:
        if not voltages or boundaries is None or len(voltages) != len(boundaries):
            invalid('voltages and boundaries must be equal-length lists')
        compact = [{'voltage': voltage, 'end': end}
                   for voltage, end in zip(voltages, boundaries)]
        if schedule is not None and compact != schedule:
            invalid('conflicting schedule fields')
        schedule = compact
    auto_flags = [args[key] for key in ('auto', 'autoselect') if args.get(key) is not None]
    if any(flag is not True for flag in auto_flags):
        invalid('auto must be true')
    auto = bool(auto_flags) or args.get('mode') == 'auto'
    if schedule is not None:
        if auto:
            invalid('provide either an automatic selection or an explicit schedule')
        return 'schedule', schedule
    if auto or args.get('mode') == 'auto':
        return 'auto', args.get('priority') or 'bypass'
    return None


def gear_receipt(plan_info, assignment, t0):
    """Build the JSON-safe selection block persisted on a gear fragment."""
    receipt = {'mode': plan_info['mode']}
    if plan_info['mode'] == 'schedule':
        receipt['schedule'] = plan_info['schedule']
        receipt['priority'] = None
        receipt['rationale'] = ('explicit voltage sequence; every integer second was '
                                'checked against the registered conduction quota')
    else:
        info = plan_info['selection']
        chosen = plan_info['chosen']
        alternative = info['alternative']
        receipt.update({'priority': info['priority'], 'other_priority': info['other_priority'],
                        'stats': {key: info[key] for key in
                                  ('candidate_count', 'dp_transitions', 'dp_layers')},
                        'chosen': selection.candidate_summary(chosen, info['priority']),
                        'alternative': alternative})
        chosen_summary = receipt['chosen']
        receipt['tradeoff'] = {
            'chosen_ac': chosen_summary['ac'],
            'chosen_conduct_seconds': chosen_summary['conduct_count'],
            'chosen_inventory_end': chosen_summary['inventory_end'],
            'alternative_priority': alternative['priority'],
            'alternative_ac': alternative['ac'],
            'alternative_conduct_seconds': alternative['conduct_count'],
            'alternative_inventory_end': alternative['inventory_end'],
        }
        same_ac = F(alternative['ac']) == chosen['ac']
        more_stock = F(alternative['inventory_end']) > chosen['inventory_end']
        more_conduction = alternative['conduct_count'] > chosen['cond']
        if info['priority'] == 'bypass':
            if same_ac and more_conduction:
                receipt['rationale'] = (
                    f"AC delivery is maximal at {chosen['ac']} J. The default 'bypass' "
                    f"tie-break keeps registered-segment conduction at {chosen['cond']} "
                    f"second(s) and end inventory {chosen['inventory_end']} J; the equally "
                    f"delivering 'inventory' schedule ({alternative['ac']} J, end inventory "
                    f"{alternative['inventory_end']} J) spends {alternative['conduct_count']} "
                    f"conduction second(s), so it was abandoned to preserve the rolling quota "
                    f"margin for the next shift")
            else:
                receipt['rationale'] = (
                    f"Auto selection maximized AC at {chosen['ac']} J under the quota; the "
                    f"default 'bypass' tie-break then minimizes registered conduction "
                    f"({chosen['cond']} second(s), end inventory {chosen['inventory_end']} J). "
                    f"The alternative 'inventory' finalist delivers {alternative['ac']} J with "
                    f"{alternative['conduct_count']} conduction second(s) and end inventory "
                    f"{alternative['inventory_end']} J")
        else:
            if same_ac and more_stock:
                receipt['rationale'] = (
                    f"AC delivery is maximal at {chosen['ac']} J. The 'inventory' tie-break "
                    f"maximizes end buffer at {chosen['inventory_end']} J using "
                    f"{chosen['cond']} registered conduction second(s); the equally delivering "
                    f"'bypass' schedule ({alternative['ac']} J, end inventory "
                    f"{alternative['inventory_end']} J, {alternative['conduct_count']} "
                    f"conduction second(s)) was abandoned in favor of the buffer")
            else:
                receipt['rationale'] = (
                    f"Auto selection maximized AC at {chosen['ac']} J; the 'inventory' "
                    f"tie-break then maximizes end buffer ({chosen['inventory_end']} J) with "
                    f"{chosen['cond']} registered conduction second(s). The 'bypass' finalist "
                    f"delivers {alternative['ac']} J with {alternative['conduct_count']} "
                    f"conduction second(s) and end inventory {alternative['inventory_end']} J")
    receipt['runs'] = selection.gear_runs(assignment, t0)
    return receipt


def plan_gear_interval(db, record, start, end, point, directive):
    """Pure planning + quota validation for one powered gear interval."""
    before = inverter(db)
    quotas = selection.quota_registry(db)
    history = selection.conduct_history(db, set(quotas))
    gears = selection.usable_gears(point)
    kind, payload = directive
    if kind == 'schedule':
        assignment, entries = selection.resolve_schedule(payload, start, end, gears)
        selection.check_candidate(quotas, history, assignment, start)
        plan_info = {'mode': 'schedule', 'schedule': entries}
    else:
        priority = payload if payload in ('bypass', 'inventory') else 'bypass'
        planned = selection.plan_auto(
            point, start, end, record['target'], before['inventory'], before['debt'],
            record['direction'], quotas, history, priority)
        assignment = planned['assignment']
        # Defense in depth: the DP only emits legal sequences, but re-check the
        # exact persisted assignment against history before any write.
        selection.check_candidate(quotas, history, assignment, start)
        plan_info = {'mode': 'auto', 'priority': priority, 'selection': planned['info'],
                     'chosen': planned['chosen']}
    return before, quotas, assignment, plan_info


def append(db, record, end, args, context, point=None, *, outage=None):
    start = record['cursor']
    before = inverter(db)
    power = point['selected']['power'] if point else None
    flow = account(end - start, record['target'], power, before['inventory'], before['debt'], record['direction'])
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


def append_gears(db, record, start, end, args, context, point, plan, *, outage=None):
    """Settle a powered interval whose voltage varies at integer boundaries.

    ``plan`` is the tuple returned by :func:`plan_gear_interval`.  Accounting is
    run one second at a time with the authoritative :func:`account` so cold
    startup energy, the sticky direction lock and the exact conduction seconds
    all advance with the actual gear; the persisted fragment carries the
    aggregate balance plus the per-gear run detail.  Conduction rows are
    inserted in the same transaction, so a later quota failure (raised before
    this call) or write fault rolls the whole submission back.
    """
    before, quotas, assignment, plan_info = plan
    inventory = F(before['inventory'])
    debt = F(before['debt'])
    direction = record['direction']
    second_flows = []
    conduct_rows = []
    conduct_seconds = {}
    for offset, gear in enumerate(assignment):
        second = start + offset
        flow = account(1, record['target'], gear['power'], inventory, debt, direction)
        second_flows.append(flow)
        inventory = flow['inventory_end']
        debt = flow['debt_end']
        direction = flow['direction']
        for segment in gear['conducting']:
            conduct_rows.append((segment, second, gear['voltage'], record['step'], start,
                                 args['event_id'], context['seq']))
            conduct_seconds.setdefault(segment, []).append(second)
    aggregate = {key: sum((F(part[key]) for part in second_flows), F(0)) for key in ENERGY}
    aggregate.update(inventory_start=F(before['inventory']), inventory_end=inventory,
                     direction=direction, debt_start=F(before['debt']), debt_end=debt,
                     startup_seconds=sum((F(part['startup_seconds']) for part in second_flows), F(0)),
                     generating_seconds=sum((F(part['generating_seconds']) for part in second_flows), F(0)))
    verify_balance(aggregate)
    save_inverter(db, inventory, r.STARTUP if outage else debt)
    if context['after_inventory'] is not None:
        context['after_inventory']()
    inverter_after = inverter(db)
    receipt = gear_receipt(plan_info, assignment, start)
    fragment = {
        'start': start, 'end': end, 'kind': 'powered',
        'point': point['id'], 'signature': point['signature'],
        'event_id': args['event_id'], 'seq': context['seq'], 'outage': outage,
        'mode': plan_info['mode'], 'priority': plan_info.get('priority'),
        'selection': receipt,
        'voltage': receipt['runs'][0]['voltage'] if len(receipt['runs']) == 1 else None,
        'voltages': [run['voltage'] for run in receipt['runs']],
        'gears': receipt['runs'],
        'conducting': sorted(conduct_seconds),
        'conduct_seconds': {segment: seconds for segment, seconds in conduct_seconds.items()},
        'power': None,
        'inverter_start': before, 'inverter_end': inverter_after,
        **aggregate,
    }
    db.execute('INSERT INTO fragments VALUES (?,?,?,?,?)',
               (record['step'], start, point['id'], args['event_id'], dump(fragment)))
    db.executemany('INSERT INTO conduct (segment, second, voltage, step, fragment_start,'
                   ' event, seq) VALUES (?,?,?,?,?,?,?)', conduct_rows)
    record.update(cursor=end, direction=direction)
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
    directive = directive_from_args(args)
    point = accepted_point(db, record, args['point'], args.get('array'))
    if directive is None:
        append(db, record, end, args, context, point, outage=args.get('outage'))
    else:
        plan = plan_gear_interval(db, record, record['cursor'], end, point, directive)
        append_gears(db, record, record['cursor'], end, args, context, point, plan,
                     outage=args.get('outage'))
    return finish(db, record, args)


def offline(db, args, context):
    require(db, 'dispatch')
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
    if 'array' in args and args['array'] != record['array']:
        raise Problem('wrong_array', args['array'])
    directive = directive_from_args(args)
    powered = start < end
    if directive is not None and not powered:
        invalid('gear selection requires a powered interval')
    point = None
    if powered or 'point' in args or directive is not None:
        point = accepted_point(db, record, args.get('point'))
    gear_plan = None
    if directive is not None:
        # Plan and quota-check before any gap fragment is written so a rejected
        # schedule leaves cursor, fragments and conduction records untouched
        # (the surrounding savepoint rolls the action back regardless).
        gear_plan = plan_gear_interval(db, record, start, stop_at, point, directive)
    if cursor < start:
        append(db, record, start, args, context, outage=record['last_outage'])
    if powered:
        if directive is None:
            append(db, record, stop_at, args, context, point, outage=args.get('outage'))
        else:
            append_gears(db, record, start, stop_at, args, context, point, gear_plan,
                        outage=args.get('outage'))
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


def quota_status(db):
    """Rolling-window usage per registered segment relative to the frontier."""
    quotas = selection.quota_registry(db)
    frontier = state(db, 'frontier') or 0
    history = selection.conduct_history(db, set(quotas))
    status = {}
    for segment, quota in sorted(quotas.items()):
        seconds = history.get(segment, set())
        window = quota['window']
        recent = sorted(second for second in seconds
                        if frontier - window + 1 <= second <= frontier)
        worst = selection.first_violation(seconds, window, quota['max'])
        status[segment] = {
            'window': window, 'max': quota['max'],
            'last_window': [frontier - window + 1, frontier + 1],
            'used_last_window': len(recent), 'headroom': quota['max'] - len(recent),
            'last_window_seconds': recent,
            'cumulative_seconds': len(seconds),
            'violation': worst,
        }
    return status


def inspect(db, key=None):
    require(db, 'dispatch')
    records = [step(db, key)] if key is not None else many(db, 'SELECT data FROM steps ORDER BY rowid')
    conduct = [{'segment': segment, 'second': second, 'voltage': voltage, 'step': step_id,
                'fragment_start': fragment_start, 'event': event, 'seq': seq}
               for segment, second, voltage, step_id, fragment_start, event, seq in
               db.execute('SELECT segment, second, voltage, step, fragment_start, event, seq '
                          'FROM conduct ORDER BY segment, second')]
    return {'inverter': inverter(db), 'frontier': state(db, 'frontier'),
            'active_step': state(db, 'active_step'),
            'quotas': selection.quota_registry(db), 'quota_status': quota_status(db),
            'conduct': conduct,
            'steps': [report(db, record) for record in records]}


INTERRUPTION = {'cut': (natural, None), 'outage': (text, None)}
GEAR_FIELDS = {
    'schedule': (selection.gear_schedule, None),
    'gears': (selection.gear_schedule, None),
    'voltage_schedule': (selection.gear_schedule, None),
    'voltages': (selection.voltage_list, None),
    'boundaries': (selection.boundary_list, None),
    'auto': (selection.bool_flag, None),
    'autoselect': (selection.bool_flag, None),
    'priority': (selection.priority_choice, 'bypass'),
    'mode': (choice('auto', 'schedule', 'peak'), None),
}
ACTIONS = {
    'dispatch.plan': (plan, {'step': text, 'start': natural, 'end': natural, 'target': ratio}, {}),
    'dispatch.settle': (settle, {'step': text, 'point': text},
                        {**INTERRUPTION, 'array': (text, None), **GEAR_FIELDS}),
    'dispatch.offline': (offline, {'step': text, 'outage': text}, {}),
    'dispatch.resume': (resume, {'step': text, 'cursor': natural, 'time': natural},
                        {**INTERRUPTION, 'target': (ratio, None), 'point': (text, None),
                         'array': (text, None), **GEAR_FIELDS}),
    'dispatch.stop': (stop, {'time': natural, 'receipt': text}, {}),
}
