"""Quota-aware bus-voltage selection for powered dispatch intervals.

The workpoint in :mod:`pvshade.circuit` already records, for every integer
bus voltage, the current each string adopts and whether every segment in the
matching candidate is generating normally (``SEGMENT_V``), running through its
bypass diode (``BYPASS_V``) or excluded because its bypass state is open
(``None``).  This module turns those per-second facts into:

* the set of usable gears (positive total power inside the inverter range);
* the rolling conduction quota for segments registered at account opening
  (default rule: at most ``BYPASS_MAX`` conducting seconds in any
  ``BYPASS_WINDOW`` consecutive integer seconds);
* an explicit schedule validator;
* an exact dynamic-programming auto selector that never enumerates the
  Cartesian product of per-second voltages.

Accounting itself stays in :func:`pvshade.dispatch.account`; the lightweight
:func:`fast_step` mirrors its one-second transition for the search only, and
every chosen path is re-simulated with the authoritative account before it is
persisted.
"""
from fractions import Fraction as F

from . import rules as r
from .store import Problem, invalid, state


def usable_gears(point):
    """Return the ordered usable gears of a persisted workpoint.

    Each gear carries the per-string adopted current, the full sorted list of
    segments whose bypass diode conducts at that gear and a per-segment
    boolean map used by quota accounting.
    """
    gears = []
    for voltage in range(r.MIN_V, r.MAX_V + 1):
        bus = point['buses'][voltage]
        power = bus['power']
        if power <= 0:
            continue
        currents = {}
        conducting = []
        by_segment = {}
        for string_id, selection in sorted(bus['strings'].items()):
            current = selection['current']
            currents[string_id] = current
            candidate = next(c for c in point['candidates'][string_id]
                            if c['current'] == current)
            for segment, contribution in candidate['segments'].items():
                if contribution == r.BYPASS_V:
                    conducting.append(segment)
                    by_segment[segment] = True
                else:
                    by_segment.setdefault(segment, False)
        gears.append({
            'voltage': voltage,
            'power': F(power),
            'currents': currents,
            'conducting': sorted(conducting),
            'conduct_map': by_segment,
        })
    if not gears:
        raise Problem('no_positive_power', {'voltage_range': [r.MIN_V, r.MAX_V]})
    return gears


def gear_by_voltage(gears):
    return {gear['voltage']: gear for gear in gears}


def quota_registry(db):
    """Registered conduction quotas ``{segment: {'window': W, 'max': M}}``."""
    return state(db, 'conduct_quotas') or {}


def conduct_history(db, segments=None):
    """Persisted conducting integer seconds per segment."""
    history = {}
    for segment, second in db.execute('SELECT segment, second FROM conduct').fetchall():
        if segments is None or segment in segments:
            history.setdefault(segment, set()).add(second)
    return history


def first_violation(seconds, window, maximum):
    """Return the first over-limit integer window for conduct seconds."""
    secs = sorted(set(seconds))
    if not secs:
        return None
    for start in range(secs[0] - window + 1, secs[-1] + 1):
        count = sum(1 for second in secs if start <= second < start + window)
        if count > maximum:
            return {'start': start, 'end': start + window, 'count': count,
                    'limit': maximum, 'window': window}
    return None


def check_candidate(quotas, history, assignment, t0):
    """Validate a full per-second assignment against every registered quota.

    Raises ``quota_exceeded`` naming the segment and the first offending
    window; returns the per-segment new conduction seconds.
    """
    new_seconds = {segment: [] for segment in quotas}
    for offset, gear in enumerate(assignment):
        second = t0 + offset
        for segment in quotas:
            if gear['conduct_map'].get(segment, False):
                new_seconds[segment].append(second)
    for segment, quota in quotas.items():
        combined = set(history.get(segment, ())) | set(new_seconds[segment])
        violation = first_violation(combined, quota['window'], quota['max'])
        if violation is not None:
            raise Problem('quota_exceeded',
                          {'segment': segment, **violation,
                           'conduct_seconds': sorted(combined)})
    return new_seconds


def fast_step(inventory, debt, direction, power, target):
    """One-second mirror of :func:`pvshade.dispatch.account`.

    Returns ``(inventory_end, debt_end, direction_end, ac)`` as Fractions.
    The search uses it to evaluate transitions cheaply; persisted fragments
    always use the authoritative ``account``.
    """
    inventory = F(inventory)
    debt = F(debt)
    power = F(power)
    target = F(target)
    startup = min(debt, power)
    generating = 1 - startup / power
    available = power * generating
    demand = min(target, r.AC_LIMIT) * generating / r.EFFICIENCY
    direct = min(available, demand)
    if direction == 'charge':
        withdrawal = F(0)
    else:
        withdrawal = min(inventory, (demand - direct) / r.DISCHARGE)
    if direction == 'discharge':
        charge = F(0)
    else:
        charge = min(available - direct, (r.CAPACITY - inventory) / r.CHARGE)
    dc = direct + r.DISCHARGE * withdrawal
    ac = dc * r.EFFICIENCY
    new_direction = 'charge' if charge else 'discharge' if withdrawal else direction
    inventory_end = inventory + charge * r.CHARGE - withdrawal
    return inventory_end, debt - startup, new_direction, ac


def _bits(gear, segments):
    return tuple(1 if gear['conduct_map'].get(segment, False) else 0
                 for segment in segments)


def resolve_schedule(schedule, t0, t1, gears):
    """Validate an explicit voltage sequence and expand it per second.

    Entries are canonical ``{'voltage': int, 'end': int}`` objects; each entry
    covers from the previous boundary (the interval start for the first) to
    its absolute ``end``.  Boundaries must be strictly increasing and the
    last must equal ``t1``; every voltage must be a usable gear.
    Returns ``(assignment, entries)``.
    """
    if not isinstance(schedule, list) or not schedule:
        invalid('schedule must be a nonempty list of voltage/boundary entries')
    by_voltage = gear_by_voltage(gears)
    entries = []
    previous = t0
    for raw in schedule:
        if isinstance(raw, dict):
            voltage = raw.get('voltage', raw.get('v'))
            end = raw.get('end', raw.get('until', raw.get('to')))
        elif isinstance(raw, (list, tuple)) and len(raw) == 2:
            voltage, end = raw
        else:
            invalid('schedule entries must be {"voltage": V, "end": T}')
        if type(voltage) is not int or isinstance(voltage, bool):
            invalid('schedule voltage must be an integer')
        if type(end) is not int or isinstance(end, bool):
            invalid('schedule boundary must be an integer time')
        if end <= previous or end > t1:
            raise Problem('schedule_coverage',
                          {'start': t0, 'end': t1, 'boundary': end, 'from': previous},
                          status=3)
        if voltage not in by_voltage:
            if not (r.MIN_V <= voltage <= r.MAX_V):
                raise Problem('voltage_out_of_range', voltage)
            raise Problem('no_positive_power', voltage)
        entries.append({'voltage': voltage, 'end': end})
        previous = end
    if previous != t1:
        raise Problem('schedule_coverage', {'start': t0, 'end': t1, 'last': previous},
                      status=3)
    assignment = []
    cursor = t0
    for entry in entries:
        gear = by_voltage[entry['voltage']]
        assignment.extend([gear] * (entry['end'] - cursor))
        cursor = entry['end']
    return assignment, entries


def runs_from_path(path):
    """Relative coalesced runs ``[{start,end,voltage}]`` for a voltage tuple."""
    runs = []
    for index, voltage in enumerate(path):
        if runs and runs[-1]['voltage'] == voltage and runs[-1]['end'] == index:
            runs[-1]['end'] = index + 1
        else:
            runs.append({'start': index, 'end': index + 1, 'voltage': voltage})
    return runs


def gear_runs(assignment, t0):
    """Coalesce a per-second gear assignment into absolute-time run records."""
    runs = []
    for offset, gear in enumerate(assignment):
        second = t0 + offset
        if runs and runs[-1]['voltage'] == gear['voltage'] and runs[-1]['end'] == second:
            runs[-1]['end'] = second + 1
        else:
            runs.append({'start': second, 'end': second + 1,
                         'voltage': gear['voltage'], 'power': str(gear['power']),
                         'strings': gear['currents'],
                         'conducting': gear['conducting']})
    return runs


def initial_masks(quotas, history, t0):
    """Pack each segment's trailing W-1 conduction bits into an int mask.

    Bit 0 is the most recent of the trailing seconds; the oldest sits at
    bit W-2.  A mask plus the next bit counts exactly one sliding W-second
    window via ``bit_count``.
    """
    masks = {}
    for segment, quota in quotas.items():
        window = quota['window']
        past = history.get(segment, set())
        mask = 0
        for offset in range(window - 1):
            second = t0 - window + 1 + offset  # oldest .. newest
            if second in past:
                position = (window - 2) - offset
                mask |= 1 << position
        masks[segment] = mask
    return masks


def advance_mask(mask, bit, window, maximum):
    """Append a new conduction bit; return the shifted mask or None on breach."""
    if (mask.bit_count() + bit) > maximum:
        return None
    return ((mask << 1) | bit) & ((1 << (window - 1)) - 1)


def plan_auto(point, t0, t1, target, inventory, debt, direction, quotas, history,
              priority='bypass'):
    """Select the quota-legal gear sequence maximizing delivered AC.

    Layered dynamic program over the finite sliding quota state (packed
    bitmasks); it never enumerates the Cartesian product of per-second
    voltages.  The sticky inverter direction latch is searched per branch; a
    fresh step seeds its first second with gears that actually lock the branch.
    Scalar lexicographic DPs cover the bypass-margin and buffer-stock
    trade-offs; finalists are re-simulated with the exact one-second mirror and
    ranked by real receipts.  The persisted fragment is produced by the
    authoritative ``account`` run in ``dispatch.append_gears``.
    """
    gears = usable_gears(point)
    segments = sorted(quotas)
    n = t1 - t0
    inventory0 = F(inventory)
    debt0 = F(debt)
    target_f = F(target)
    tcap = min(target_f, r.AC_LIMIT)
    masks0 = initial_masks(quotas, history, t0)
    mask_root = tuple(masks0[s] for s in segments)
    by_voltage = gear_by_voltage(gears)
    hot = debt0 == 0

    # Precompute exact per-gear one-second score constants for the common hot
    # start (debt already zero); cold starts use the general Fraction step.
    D = tcap / r.EFFICIENCY
    gear_info = []
    for gear in gears:
        p = gear['power']
        bits = _bits(gear, segments)
        if hot:
            direct = min(p, D)
            charge_ac = r.EFFICIENCY * direct
            inv_add = r.CHARGE * max(F(0), p - D)
            need = max(F(0), D - p) / r.DISCHARGE
        else:
            charge_ac = inv_add = need = None
        gear_info.append({'gear': gear, 'bits': bits, 'bit_sum': sum(bits),
                          'charge_ac': charge_ac, 'inv_add': inv_add, 'need': need})

    candidates = {}

    def evaluate(path, branch):
        key = tuple(path)
        if key in candidates:
            candidates[key]['branches'].add(branch)
            return candidates[key]
        inv, d, g = inventory0, debt0, direction
        ac_total = F(0)
        cond_total = 0
        cond_seconds = {seg: [] for seg in segments}
        for offset, voltage in enumerate(path):
            gear = by_voltage[voltage]
            inv, d, g, ac = fast_step(inv, d, g, gear['power'], target_f)
            ac_total += ac
            for seg in segments:
                if gear['conduct_map'].get(seg, False):
                    cond_total += 1
                    cond_seconds[seg].append(t0 + offset)
        candidate = {
            'path': list(path), 'branch': branch, 'branches': {branch},
            'ac': ac_total, 'inventory_end': inv, 'direction': g,
            'cond': cond_total, 'cond_seconds': cond_seconds,
        }
        candidates[key] = candidate
        return candidate

    stats = {'transitions': 0}

    def advance_state(mask_key, bits):
        new_masks = []
        for i, segment in enumerate(segments):
            quota = quotas[segment]
            moved = advance_mask(mask_key[i], bits[i], quota['window'], quota['max'])
            if moved is None:
                return None
            new_masks.append(moved)
        return tuple(new_masks)

    def seed_allows(info, mode):
        if direction is not None:
            return True
        return fast_step(inventory0, debt0, None, info['gear']['power'], target_f)[2] == mode

    def charge_dp(rank_kind):
        # Entry: (ac_sum, inv_add_sum, cond, power_sum, path, debt)
        root = (F(0), F(0), 0, F(0), (), debt0)
        dp = {(mask_root, debt0): root}
        for offset in range(n):
            nxt = {}
            for (masks, _debt), entry in dp.items():
                for info in gear_info:
                    stats['transitions'] += 1
                    if offset == 0 and not seed_allows(info, 'charge'):
                        continue
                    nm = advance_state(masks, info['bits'])
                    if nm is None:
                        continue
                    gear = info['gear']
                    if hot:
                        add_ac, add_x = info['charge_ac'], info['inv_add']
                        debt2 = F(0)
                    else:
                        _gen, available, demand, direct, debt2 = transition_scores(
                            gear, entry[5], tcap)
                        add_ac = r.EFFICIENCY * direct
                        add_x = r.CHARGE * (available - direct)
                    new_entry = (entry[0] + add_ac, entry[1] + add_x,
                                 entry[2] + info['bit_sum'], entry[3] + gear['power'],
                                 entry[4] + (gear['voltage'],), debt2)
                    key = (nm, debt2)
                    old = nxt.get(key)
                    if old is None or _charge_better(new_entry, old, rank_kind):
                        nxt[key] = new_entry
            dp = nxt
        for entry in dp.values():
            evaluate(entry[4], 'charge')

    def discharge_dp(rank_kind):
        # Entry: (cost_sum C, cond, power_sum, path, debt)
        root = (F(0), 0, F(0), (), debt0)
        dp = {(mask_root, debt0): root}
        for offset in range(n):
            nxt = {}
            for (masks, _debt), entry in dp.items():
                for info in gear_info:
                    stats['transitions'] += 1
                    if offset == 0 and not seed_allows(info, 'discharge'):
                        continue
                    nm = advance_state(masks, info['bits'])
                    if nm is None:
                        continue
                    gear = info['gear']
                    if hot:
                        add_need = info['need']
                        debt2 = F(0)
                    else:
                        _gen, _available, demand, direct, debt2 = transition_scores(
                            gear, entry[4], tcap)
                        add_need = (demand - direct) / r.DISCHARGE
                    new_entry = (entry[0] + add_need, entry[1] + info['bit_sum'],
                                  entry[2] + gear['power'], entry[3] + (gear['voltage'],),
                                  debt2)
                    key = (nm, debt2)
                    old = nxt.get(key)
                    if old is None or _discharge_better(new_entry, old, rank_kind):
                        nxt[key] = new_entry
            dp = nxt
        for entry in dp.values():
            evaluate(entry[3], 'discharge')

    if direction == 'charge':
        charge_dp('bypass')
        charge_dp('inventory')
    elif direction == 'discharge':
        discharge_dp('cost')
        discharge_dp('cond')
    else:
        charge_dp('bypass')
        charge_dp('inventory')
        discharge_dp('cost')
        discharge_dp('cond')

    if not candidates:
        raise Problem('no_legal_schedule', {'seconds': n, 'quotas': list(quotas)})

    pool = list(candidates.values())

    def rank_key(cand, pref):
        if pref == 'inventory':
            return (cand['ac'], cand['inventory_end'], -cand['cond'])
        return (cand['ac'], -cand['cond'], cand['inventory_end'])

    chosen = max(pool, key=lambda c: rank_key(c, priority))
    other_pref = 'inventory' if priority == 'bypass' else 'bypass'
    alternative = max(pool, key=lambda c: rank_key(c, other_pref))
    if alternative['path'] == chosen['path']:
        distinct = [c for c in pool
                    if c['path'] != chosen['path'] and c['ac'] == chosen['ac']]
        if distinct:
            alternative = max(distinct, key=lambda c: rank_key(c, other_pref))

    assignment = [by_voltage[voltage] for voltage in chosen['path']]
    info = {
        'priority': priority,
        'other_priority': other_pref,
        'candidate_count': len(pool),
        'dp_transitions': stats['transitions'],
        'dp_states': 0,
        'dp_layers': n,
        'alternative': candidate_summary(alternative, other_pref),
    }
    return {'assignment': assignment, 'chosen': chosen, 'info': info, 'pool': pool}


def transition_scores(gear, entry_debt, tcap):
    """General cold-aware one-second score components for the DP search."""
    p = gear['power']
    startup = min(entry_debt, p)
    gen = 1 - startup / p
    available = p * gen
    demand = tcap * gen / r.EFFICIENCY
    direct = min(available, demand)
    return gen, available, demand, direct, entry_debt - startup


def _charge_better(new, old, kind):
    """Compare charge entries ``(A, X, cond, power_sum, path, debt)``."""
    if kind == 'inventory':
        return (new[0], new[1], -new[2], new[3]) > (old[0], old[1], -old[2], old[3])
    return (new[0], -new[2], new[1], new[3]) > (old[0], -old[2], old[1], old[3])


def _discharge_better(new, old, kind):
    """Compare discharge entries ``(C, cond, power_sum, path, debt)``."""
    if kind == 'cond':
        return (new[1], new[0], -new[2]) < (old[1], old[0], -old[2])
    return (new[0], new[1], -new[2]) < (old[0], old[1], -old[2])




def candidate_summary(cand, priority):
    return {
        'priority': priority,
        'runs': runs_from_path(cand['path']),
        'ac': str(cand['ac']),
        'inventory_end': str(cand['inventory_end']),
        'direction': cand['direction'],
        'conduct_count': cand['cond'],
        'conduct_seconds': {seg: seconds for seg, seconds in cand['cond_seconds'].items()
                            if seconds},
    }


# ---------------------------------------------------------------------------
# Request normalization (used by store.normalize through ACTIONS declarations)
# ---------------------------------------------------------------------------

SEGMENT_UNIVERSE = tuple(r.SEGMENTS['F'] + r.SEGMENTS['R'])


def _strict_int(value):
    if type(value) is not int or isinstance(value, bool):
        invalid('expected integer')
    return value


def gear_schedule(value):
    """Normalize an explicit voltage sequence to ``[{'voltage','end'}]``.

    Accepts canonical objects, ``{"v": V, "until": T}`` aliases and
    ``[V, T]`` pairs.  Semantic coverage/range checks happen later with the
    concrete interval and workpoint.
    """
    if not isinstance(value, list) or not value:
        invalid('schedule must be a nonempty list')
    canonical = []
    for raw in value:
        if isinstance(raw, dict):
            voltage = raw.get('voltage', raw.get('v'))
            end = raw.get('end', raw.get('until', raw.get('to')))
        elif isinstance(raw, (list, tuple)) and len(raw) == 2:
            voltage, end = raw
        else:
            invalid('schedule entry must be {"voltage": V, "end": T} or [V, T]')
        voltage = _strict_int(voltage)
        end = _strict_int(end)
        if end < 0:
            invalid('schedule boundary must be nonnegative')
        canonical.append({'voltage': voltage, 'end': end})
    return canonical


def voltage_list(value):
    if not isinstance(value, list) or not value:
        invalid('voltages must be a nonempty list of integers')
    return [_strict_int(v) for v in value]


def boundary_list(value):
    if not isinstance(value, list) or not value:
        invalid('boundaries must be a nonempty list of integer times')
    return [_strict_int(v) for v in value]


def bool_flag(value):
    if type(value) is not bool:
        invalid('expected boolean')
    return value


def priority_choice(value):
    aliases = {
        'bypass': 'bypass', 'margin': 'bypass', 'bypass-margin': 'bypass',
        'bypass_margin': 'bypass', 'headroom': 'bypass', 'quota': 'bypass',
        'inventory': 'inventory', 'buffer': 'inventory', 'stock': 'inventory',
        'inventory-buffer': 'inventory', 'inventory_buffer': 'inventory',
        'reserve': 'inventory',
    }
    if not isinstance(value, str) or value not in aliases:
        invalid({'expected_one_of': ['bypass', 'inventory']})
    return aliases[value]


def quota_registration(value):
    """Normalize the opening ``quotas`` field.

    Forms: ``["R1"]``, ``[{"segment": "R1"}]`` or
    ``{"R1": {"window": 10, "max": 5}}``.  The fixed training rule is
    10 seconds window / 5 seconds max unless an entry overrides both.
    """
    entries = []
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = []
        for raw in value:
            if isinstance(raw, str):
                items.append((raw, None))
            elif isinstance(raw, dict) and isinstance(raw.get('segment'), str):
                spec = {k: raw.get(k) for k in ('window', 'max') if k in raw}
                items.append((raw['segment'], spec or None))
            else:
                invalid('quota entry must be a segment name or {"segment": ...}')
    else:
        invalid('quotas must be a list of segment names or objects')
    seen = set()
    for segment, spec in items:
        if not isinstance(segment, str) or not segment.strip():
            invalid('quota segment must be a nonempty string')
        segment = segment.strip()
        if segment not in SEGMENT_UNIVERSE:
            invalid({'unknown_quota_segment': segment, 'known': list(SEGMENT_UNIVERSE)})
        if segment in seen:
            invalid({'duplicate_quota_segment': segment})
        seen.add(segment)
        window = r.BYPASS_WINDOW
        maximum = r.BYPASS_MAX
        if spec:
            if not isinstance(spec, dict):
                invalid('quota spec must be an object')
            if 'window' in spec:
                window = _strict_int(spec['window'])
                if window <= 0:
                    invalid('quota window must be positive')
            if 'max' in spec:
                maximum = _strict_int(spec['max'])
                if not 0 <= maximum <= window:
                    invalid('quota max must be within the window')
        entries.append({'segment': segment, 'window': window, 'max': maximum})
    return sorted(entries, key=lambda entry: entry['segment'])
