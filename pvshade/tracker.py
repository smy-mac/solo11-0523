"""Tracker plans, exclusive motion and observed light revisions."""
import json

from . import circuit, dispatch, rules as r
from .store import (Problem, choice, dump, event_time, integer, invalid, locate, many,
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
    powered_move = bool(move.get('powered'))
    if move['version'] != tracker['version'] and not powered_move:
        raise Problem('stale_tracker', tracker['id'])
    # The powered gate is a live re-check against the current wiring, bypass
    # state and sun slot. It runs through the ordinary begin entry, so a
    # powered step cannot be started (or bypassed by a duplicate plain move)
    # on the strength of the signing-time certificate alone.
    gate = enforce_powered_begin(db, move)
    if move['version'] != tracker['version']:
        # Steps of a signed powered order are stamped at application time;
        # the live position/gate checks above establish freshness.
        move['version'] = tracker['version']
    for row in (tracker['id'], tracker['neighbor']):
        if get_tracker(db, row)['locked']:
            raise Problem('locked', row)
    if moving(db):
        raise Problem('motion_occupied', moving(db))
    save(db, 'motion', {'move': move['id'], 'row': move['row']})
    move.update(status='moving', begin_event=args['event_id'], began_at=args['time'])
    if gate is not None:
        mark_powered_step_moving(db, move, gate)
    result = update_move(db, move)
    if gate is not None:
        result['powered_gate'] = gate['report']
        result['powered_plan'] = gate['plan_id']
    return result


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
    result = result | update_move(db, move)
    if move.get('powered'):
        result['powered'] = advance_powered_receipt(db, move, outcome, measured, args)
    return result


def inspect(db):
    require(db, 'tracker')
    return {'trackers': many(db, 'SELECT data FROM trackers ORDER BY id'),
            'observations': many(db, 'SELECT data FROM observations ORDER BY rowid'),
            'moves': many(db, 'SELECT data FROM moves ORDER BY rowid'), 'motion': moving(db),
            'light': many(db, 'SELECT data FROM light ORDER BY id'),
            'powered_plans': powered_plans(db)}


# ---------------------------------------------------------------------------
# Optional powered verification (带电核定)
#
# The crew applies with both final angles, a cap on motor starts and a minimum
# common-bus DC power. Every posture a step can stop in -- the start angle,
# the normal arrival and every discrete jam angle the receipt accepts -- is
# handed to circuit.workpoint with the live wiring and bypass state, then to
# dispatch.rating for the voltage gate and positive-power rule. The floor is
# compared against that point's DC power only; buffer inventory cannot cover
# the gap. Signing is read-only with respect to light revisions and settle
# points: a trial never publishes observed performance or a usable point.
# ---------------------------------------------------------------------------

POWERED_KEY = 'powered_plans'


def powered_plans(db):
    return state(db, POWERED_KEY) or []


def store_powered_plans(db, plans):
    save(db, POWERED_KEY, plans)


def find_powered_plan(db, plan_id):
    return next((plan for plan in powered_plans(db) if plan['id'] == plan_id), None)


def get_powered_plan(db, plan_id):
    return locate(find_powered_plan(db, plan_id), plan_id)


def save_powered_plan(db, plan):
    plans = powered_plans(db)
    for index, existing in enumerate(plans):
        if existing['id'] == plan['id']:
            plans[index] = plan
            break
    else:
        plans.append(plan)
    store_powered_plans(db, plans)
    return plan


def electrical_context(db):
    """Current field wiring and bypass state for hypothetical postures."""
    require(db, 'circuit')
    strings = {key: json.loads(data)['segments']
               for key, data in db.execute('SELECT id,data FROM strings ORDER BY id')}
    segments = [row[0] for row in db.execute('SELECT segment FROM wiring ORDER BY segment')]
    states, revisions = {}, {}
    for segment in segments:
        bypass = circuit.bypass_revision(db, segment)
        states[segment] = bypass['state']
        revisions[segment] = bypass['revision']
    return {'strings': strings, 'states': states, 'bypass_revisions': revisions}


def evaluate_posture(slot, angles, context, min_power=None):
    """Common-bus working point of one hypothetical tracker posture."""
    limits_map = limits(slot, angles)
    work = circuit.workpoint(context['strings'], limits_map, context['states'])
    selected = work['selected']
    gate = 'ok'
    try:
        dispatch.rating(selected['voltage'], selected['power'])
    except Problem as exc:
        gate = exc.code
    passes = (gate == 'ok' and selected['power'] > 0 and
              (min_power is None or selected['power'] >= min_power))
    return {'angles': {'F': angles['F'], 'R': angles['R']}, 'limits': limits_map,
            'voltage': selected['voltage'], 'power': selected['power'], 'gate': gate,
            'ok': passes,
            'string_current': {key: bus['current'] for key, bus in selected['strings'].items()}}


def certify_step(slot, step, min_power, context, neighbor_angle=None):
    """All stop postures one action may report must meet the power floor."""
    fixed = step['neighbor_angle'] if neighbor_angle is None else neighbor_angle
    postures = []
    for reported in r.ANGLES:
        angles = {'F': fixed if step['row'] == 'R' else reported,
                  'R': fixed if step['row'] == 'F' else reported}
        if reported == step['from']:
            role = 'start'
        elif reported == step['to']:
            role = 'arrival'
        else:
            role = 'jam'
        report = evaluate_posture(slot, angles, context, min_power)
        report.update(role=role, reported_angle=reported)
        postures.append(report)
    failed = [{'role': p['role'], 'reported_angle': p['reported_angle'],
               'angles': p['angles'], 'power': p['power'], 'voltage': p['voltage'],
               'gate': p['gate']} for p in postures if not p['ok']]
    return {'ok': not failed, 'postures': postures, 'failed': failed,
            'worst_power': min(p['power'] for p in postures)}


def path_options(origin, goal):
    """Monotone discrete trajectories for one row: direct jump or via middle."""
    io, ig = r.ANGLES.index(origin), r.ANGLES.index(goal)
    if io == ig:
        return [[]]
    if abs(io - ig) == 1:
        return [[goal]]
    middle = r.ANGLES[1]
    return [[goal], [middle, goal]]


def interleave(first, second):
    """All interleavings preserving the internal order of each row's moves."""
    if not first:
        return [list(second)]
    if not second:
        return [list(first)]
    result = []
    for tail in interleave(first[1:], second):
        result.append([first[0], *tail])
    for tail in interleave(first, second[1:]):
        result.append([second[0], *tail])
    return result


def build_templates(origin, goal, budget):
    """Every one-row-at-a-time order within the start budget."""
    templates, seen = [], set()
    for f_path in path_options(origin['F'], goal['F']):
        f_actions, previous = [], origin['F']
        for target in f_path:
            f_actions.append({'row': 'F', 'from': previous, 'to': target})
            previous = target
        for r_path in path_options(origin['R'], goal['R']):
            r_actions, previous = [], origin['R']
            for target in r_path:
                r_actions.append({'row': 'R', 'from': previous, 'to': target})
                previous = target
            for sequence in interleave(f_actions, r_actions):
                if len(sequence) > budget:
                    continue
                key = tuple((action['row'], action['from'], action['to']) for action in sequence)
                if key in seen:
                    continue
                seen.add(key)
                planned = dict(origin)
                steps = []
                for index, action in enumerate(sequence):
                    neighbor = 'R' if action['row'] == 'F' else 'F'
                    steps.append({'index': index, 'row': action['row'], 'from': action['from'],
                                  'to': action['to'], 'neighbor': neighbor,
                                  'neighbor_angle': planned[neighbor]})
                    planned[action['row']] = action['to']
                templates.append(steps)
    return templates


def enumerate_routes(slot, context, origin, goal, budget, min_power):
    routes = []
    for number, template in enumerate(build_templates(origin, goal, budget), 1):
        steps = []
        for step in template:
            steps.append({**step,
                          'certificate': certify_step(slot, step, min_power, context)})
        postures = [posture for step in steps
                     for posture in step['certificate']['postures']]
        front_stuck = [posture['power'] for step in steps if step['row'] == 'F'
                       for posture in step['certificate']['postures']
                       if posture['reported_angle'] == 25]
        routes.append({'id': f'route-{number}', 'steps': steps,
                       'starts_used': len(steps),
                       'certified': all(step['certificate']['ok'] for step in steps),
                       'worst_power': min((posture['power'] for posture in postures),
                                          default=None),
                       'front_stuck_power': min(front_stuck) if front_stuck else None})
    return routes


def route_margin(route):
    """Headline robustness metric: front-row 25-degree jam power, else worst."""
    if route['front_stuck_power'] is not None:
        return route['front_stuck_power']
    return route['worst_power'] if route['worst_power'] is not None else 0


def route_tradeoff(fewest, safest, min_power):
    same = fewest['id'] == safest['id']
    front_fewest = fewest['front_stuck_power']
    front_text = str(front_fewest) if front_fewest is not None else '无前排动作'
    worst_text = str(fewest['worst_power']) if fewest['worst_power'] is not None else '—'
    text = (f"默认按少开一次电机办理：{fewest['starts_used']} 次开工，"
            f"全部可能姿态最低 {worst_text} W，"
            f"前排卡在 25° 时 {front_text} W，"
            f"功率底线 {min_power} W。")
    if not same and safest['front_stuck_power'] is not None:
        text += (f" 保住前排卡滞后余量的备选：{safest['starts_used']} 次开工，"
                 f"前排卡在 25° 时 {safest['front_stuck_power']} W。"
                 f"两条路线均为合格解，班组按默认顺序办理即可，回执同时保留备选。")
    return {'default_route': fewest['id'], 'default_starts': fewest['starts_used'],
            'default_front_stuck_power': fewest['front_stuck_power'],
            'default_worst_power': fewest['worst_power'],
            'margin_route': safest['id'], 'margin_starts': safest['starts_used'],
            'margin_front_stuck_power': safest['front_stuck_power'],
            'margin_worst_power': safest['worst_power'], 'min_power': min_power,
            'same_route': same, 'statement': text}


def final_targets(value):
    if not isinstance(value, dict):
        invalid('targets must be an object with F and R final angles')
    front = value.get('F', value.get('f'))
    rear = value.get('R', value.get('r'))
    if front is None or rear is None:
        invalid('targets must contain F and R final angles')
    return {'F': angle(front), 'R': angle(rear)}


def prefer_choice(value):
    if value in ('starts', 'fewest', 'min_starts', 'fewer_starts'):
        return 'starts'
    if value in ('margin', 'margin_first', 'safety', 'best_margin'):
        return 'margin'
    invalid({'expected_one_of': ['starts', 'margin']})


def _first_arg(args, *keys):
    for key in keys:
        if args.get(key) is not None:
            return args[key]
    return None


def verify(db, args, context):
    """Sign a powered verification order and recommend a certifiable route."""
    require(db, 'tracker')
    require(db, 'circuit')
    event_time(db, args['time'])
    plan_id = args.get('plan') or args['event_id']
    if find_powered_plan(db, plan_id) is not None:
        raise Problem('powered_exists', plan_id)
    target_f = _first_arg(args, 'target_f', 'front', 'f_final')
    target_r = _first_arg(args, 'target_r', 'rear', 'r_final')
    targets = args.get('targets')
    if target_f is None and targets is not None:
        target_f = targets['F']
    if target_r is None and targets is not None:
        target_r = targets['R']
    if target_f is None or target_r is None:
        invalid('target_f and target_r (or targets F/R) are required')
    goal = {'F': angle(target_f), 'R': angle(target_r)}
    budget = _first_arg(args, 'starts', 'max_starts', 'start_limit', 'attempts')
    if budget is None:
        invalid('starts is required')
    budget = natural(budget)
    if budget < 1:
        invalid('starts must be a positive integer')
    floor = _first_arg(args, 'min_power', 'power_floor', 'min_dc_power', 'floor')
    if floor is None:
        invalid('min_power is required')
    floor = natural(floor)
    prefer = args.get('prefer') or 'starts'

    origin = {row: get_tracker(db, row)['angle'] for row in ('F', 'R')}
    slot = state(db, 'sun')['slot']
    electrical = electrical_context(db)
    signature = circuit.signature(db)
    routes = enumerate_routes(slot, electrical, origin, goal, budget, floor)
    certified = [route for route in routes if route['certified']]
    if not certified:
        raise Problem('powered_infeasible', {
            'plan': plan_id, 'slot': slot, 'origin': origin, 'goal': goal,
            'starts': budget, 'min_power': floor, 'routes': routes,
            'rule': 'every start posture, normal arrival and reportable jam angle '
                    'must pass the voltage gate and the DC power floor'})
    by_starts = sorted(certified, key=lambda rt: (
        rt['starts_used'], -route_margin(rt), rt['id']))
    by_margin = sorted(certified, key=lambda rt: (
        -route_margin(rt), rt['starts_used'], rt['id']))
    requested_route = args.get('route')
    if requested_route:
        chosen = next((rt for rt in certified if rt['id'] == requested_route), None)
        if chosen is None:
            raise Problem('powered_route_not_found',
                          {'route': requested_route, 'routes': [rt['id'] for rt in certified]})
        policy = f'route:{requested_route}'
    elif prefer == 'margin':
        chosen, policy = by_margin[0], 'best_front_margin'
    else:
        chosen, policy = by_starts[0], 'fewer_starts'
    tradeoff = route_tradeoff(by_starts[0], by_margin[0], floor)

    # A fresh application from the actual position supersedes earlier open
    # orders; their history and recorded moves remain auditable.
    plans = powered_plans(db)
    for existing in plans:
        if existing['status'] == 'active':
            existing['status'] = 'superseded'
            existing['superseded_by'] = plan_id
    plan = {'id': plan_id, 'kind': 'powered_verification',
            'status': 'completed' if not chosen['steps'] else 'active',
            'created_event': args['event_id'], 'planned_at': args['time'],
            'request': {'target_f': goal['F'], 'target_r': goal['R'], 'starts': budget,
                        'min_power': floor, 'prefer': prefer},
            'origin': origin, 'goal': goal, 'slot': slot, 'signature': signature,
            'policy': policy, 'route_id': chosen['id'], 'tradeoff': tradeoff,
            'routes': routes, 'steps': []}
    for step in chosen['steps']:
        move_id = f'{plan_id}#{step["index"]}'
        if one(db, 'SELECT data FROM moves WHERE id=?', move_id):
            raise Problem('move_exists', move_id)
        tracker_row = get_tracker(db, step['row'])
        arrival_angles = {
            'F': step['to'] if step['row'] == 'F' else step['neighbor_angle'],
            'R': step['to'] if step['row'] == 'R' else step['neighbor_angle']}
        move = {'id': move_id, 'row': step['row'], 'target': step['to'],
                'source': step['from'], 'version': tracker_row['version'],
                'preview': limits(slot, arrival_angles), 'status': 'planned',
                'plan_event': args['event_id'], 'planned_at': args['time'],
                'powered': plan_id, 'powered_route': chosen['id'],
                'step_index': step['index']}
        db.execute('INSERT INTO moves VALUES (?,?)', (move_id, dump(move)))
        plan['steps'].append({'index': step['index'], 'row': step['row'],
                              'from': step['from'], 'to': step['to'],
                              'neighbor': step['neighbor'],
                              'neighbor_angle': step['neighbor_angle'],
                              'move': move_id, 'status': 'pending',
                              'certificate': step['certificate']})
    plans.append(plan)
    store_powered_plans(db, plans)
    return {'powered_plan': plan,
            'recommended': {'route_id': chosen['id'], 'policy': policy,
                            'starts_used': chosen['starts_used'],
                            'worst_power': chosen['worst_power'],
                            'front_stuck_power': chosen['front_stuck_power'],
                            'moves': [step['move'] for step in plan['steps']]},
            'routes': routes, 'tradeoff': tradeoff}


# Alias entry points keep the same offline report/query surface for callers
# that name the new order after its business object.
def powered_plan(db, args, context):
    return verify(db, args, context)


def verify_plan(db, args, context):
    return verify(db, args, context)


def live_step_report(db, plan, step):
    """Re-certify one signed step against current angles and field conditions."""
    slot = state(db, 'sun')['slot']
    context = electrical_context(db)
    moving_tracker = get_tracker(db, step['row'])
    neighbor_tracker = get_tracker(db, step['neighbor'])
    certificate = certify_step(slot, step, plan['request']['min_power'], context,
                               neighbor_angle=neighbor_tracker['angle'])
    position = {'moving_angle': moving_tracker['angle'], 'expected_from': step['from'],
                'neighbor_angle': neighbor_tracker['angle'],
                'expected_neighbor': step['neighbor_angle']}
    certificate.update(slot=slot, position=position,
                       position_ok=(moving_tracker['angle'] == step['from'] and
                                    neighbor_tracker['angle'] == step['neighbor_angle']),
                       plan=plan['id'], step_index=step['index'],
                       min_power=plan['request']['min_power'])
    if not certificate['position_ok']:
        certificate['ok'] = False
        certificate['failed'].append({'kind': 'position', 'position': position})
    return certificate


def find_matching_powered_step(db, move):
    for plan in powered_plans(db):
        if plan['status'] != 'active':
            continue
        for step in plan['steps']:
            if step['status'] != 'pending':
                continue
            if (step['row'] == move['row'] and step['to'] == move['target']
                    and step['from'] == move['source']):
                return plan, step
    return None


def enforce_powered_begin(db, move):
    """Return a gate report when this begin must satisfy a powered certificate."""
    plan_id = move.get('powered')
    if plan_id:
        plan = get_powered_plan(db, plan_id)
        index = move['step_index']
        step = next((item for item in plan['steps'] if item['index'] == index), None)
        if step is None:
            raise Problem('powered_step_missing', {'plan': plan_id, 'step': index})
        if plan['status'] != 'active':
            raise Problem('powered_plan_closed',
                          {'plan': plan_id, 'status': plan['status'], 'move': move['id']})
        if step['status'] == 'moving' and step.get('move') != move['id']:
            raise Problem('motion_occupied', {'plan': plan_id, 'move': step.get('move')})
        report = live_step_report(db, plan, step)
        if not report['ok']:
            raise Problem('power_gate', report)
        return {'plan_id': plan_id, 'step_index': index, 'report': report, 'adopted': False}
    match = find_matching_powered_step(db, move)
    if match is None:
        return None
    plan, step = match
    report = live_step_report(db, plan, step)
    if not report['ok']:
        raise Problem('power_gate', report)
    # A plain begin that matches a certified pending step performs that step;
    # adopt the move so the receipt advances the same powered order.
    move['powered'] = plan['id']
    move['step_index'] = step['index']
    step['move'] = move['id']
    save_powered_plan(db, plan)
    return {'plan_id': plan['id'], 'step_index': step['index'], 'report': report,
            'adopted': True}


def mark_powered_step_moving(db, move, gate):
    plan = get_powered_plan(db, gate['plan_id'])
    step = next(item for item in plan['steps'] if item['index'] == gate['step_index'])
    step['status'] = 'moving'
    step['move'] = move['id']
    step['last_gate'] = {'ok': True, 'slot': gate['report']['slot'],
                         'worst_power': gate['report']['worst_power']}
    save_powered_plan(db, plan)


def advance_powered_receipt(db, move, outcome, measured, args):
    """Record a terminal receipt on the powered order and its measured point."""
    plan = get_powered_plan(db, move['powered'])
    index = move['step_index']
    step = next(item for item in plan['steps'] if item['index'] == index)
    slot = state(db, 'sun')['slot']
    context = electrical_context(db)
    actual_angles = {row: get_tracker(db, row)['angle'] for row in ('F', 'R')}
    measured_point = evaluate_posture(slot, actual_angles, context,
                                      plan['request']['min_power'])
    step.update(status=outcome, measured=measured, receipt_event=args['event_id'],
                 ended_at=args['time'], measured_point=measured_point)
    if outcome == 'arrived':
        plan['status'] = 'completed' if index + 1 >= len(plan['steps']) else 'active'
    else:
        # Jam or cancel ends the order. Signed later moves stay on file but the
        # begin gate refuses them; a new application starts from the real pose.
        plan['status'] = outcome
    save_powered_plan(db, plan)
    return {'plan_id': plan['id'], 'plan_status': plan['status'],
            'step_index': index, 'step_status': outcome,
            'measured_point': measured_point,
            'remaining_moves': [item['move'] for item in plan['steps'][index + 1:]
                                if item['status'] == 'pending']}


VERIFY_REQUIRED = {'time': natural}
VERIFY_OPTIONAL = {
    'plan': (text, None),
    'target_f': (angle, None), 'target_r': (angle, None),
    'targets': (final_targets, None),
    'front': (angle, None), 'rear': (angle, None),
    'starts': (natural, None), 'max_starts': (natural, None),
    'start_limit': (natural, None), 'attempts': (natural, None),
    'min_power': (natural, None), 'power_floor': (natural, None),
    'min_dc_power': (natural, None), 'floor': (natural, None),
    'prefer': (prefer_choice, 'starts'), 'route': (text, None),
}


ACTIONS = {
    'tracker.sun': (sun, {'time': natural, 'slot': choice(*r.UNSHADED)}, {}),
    'tracker.plan': (plan, {'time': natural, 'row': text, 'move': text, 'target': angle},
                     {'version': (natural, None)}),
    'tracker.begin': (begin, {'time': natural, 'move': text}, {}),
    'tracker.lock': (lock, {'time': natural, 'row': text}, {}),
    'tracker.unlock': (unlock, {'time': natural, 'row': text}, {}),
    'tracker.receipt': (receipt, {'time': natural, 'move': text, 'angle': angle,
                                  'outcome': choice('arrived', 'jammed', 'cancelled')}, {}),
    'tracker.verify': (verify, VERIFY_REQUIRED, VERIFY_OPTIONAL),
    'tracker.powered_plan': (powered_plan, VERIFY_REQUIRED, VERIFY_OPTIONAL),
    'tracker.verify_plan': (verify_plan, VERIFY_REQUIRED, VERIFY_OPTIONAL),
}
