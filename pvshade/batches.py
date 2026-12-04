"""Offline certificate batches: source attribution and pinned delivery claims."""
import json
from fractions import Fraction as F

from . import circuit, dispatch, rules as r
from .store import (Problem, dump, invalid, many, natural, one, ratio, require,
                    state, text)

PREFERENCE = 'max_certificates_then_energy'
CONVERSION = r.DISCHARGE * r.EFFICIENCY
LIMIT = 8


def applications(value):
    if not isinstance(value, list) or not 1 <= len(value) <= LIMIT:
        invalid(f'expected 1 to {LIMIT} applications')
    fields = {'certificate': text, 'source': text, 'step': text, 'start': natural,
              'energy': ratio}
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or item.keys() != fields.keys():
            invalid({'expected_application_fields': sorted(fields)})
        app = {key: fields[key](item[key]) for key in fields}
        if app['certificate'] in seen:
            invalid('duplicate certificate ID in batch')
        if F(app['energy']) <= 0:
            invalid('certificate energy must be positive')
        seen.add(app['certificate'])
        result.append(app)
    return result


def stores(energy):
    return F(energy) / CONVERSION


def opening(db):
    """Opening stock is its own source; no fragment has to exist yet."""
    row = db.execute('SELECT data FROM fragments ORDER BY start, rowid LIMIT 1').fetchone()
    if row:
        return F(json.loads(row[0])['inventory_start'])
    before = state(db, 'inverter')
    return F(before['inventory']) if before else F(0)


def shares(db, fragment):
    """Net buffer deposit split by actual bus voltage and string current shares."""
    amount = F(fragment['charge']) * r.CHARGE
    if not amount:
        return {}
    point = circuit.point(db, fragment['point'])
    selected = point['selected']
    total = F(selected['power'])
    if total <= 0:
        return {}
    return {source: amount * selected['voltage'] * value['current'] / total
            for source, value in selected['strings'].items() if value['current']}


def timeline(db):
    rows = db.execute('SELECT step,start,data FROM fragments ORDER BY start, rowid').fetchall()
    entries = []
    for index, (step, start, raw) in enumerate(rows):
        fragment = json.loads(raw)
        entries.append({'index': index, 'key': (step, start), 'step': step,
                        'start': start, 'end': fragment['end'], 'fragment': fragment,
                        'withdrawal': F(fragment['withdrawal']),
                        'deposits': shares(db, fragment)})
    return entries


def pins(db):
    result = {}
    for record in many(db, 'SELECT data FROM certificates ORDER BY rowid'):
        key = (record['step'], record['start'])
        result.setdefault(key, {}).setdefault(record['source'], F(0))
        result[key][record['source']] += F(record['stored'])
    return result


def merge(base, extra):
    result = {key: dict(value) for key, value in base.items()}
    for key, value in extra.items():
        result.setdefault(key, {})
        for source, amount in value.items():
            result[key][source] = result[key].get(source, F(0)) + amount
    return result


class Network:
    def __init__(self):
        self.nodes = []

    def node(self):
        self.nodes.append([])
        return len(self.nodes) - 1

    def edge(self, source, target, capacity):
        forward = [target, capacity, len(self.nodes[target])]
        backward = [source, F(0), len(self.nodes[source])]
        self.nodes[source].append(forward)
        self.nodes[target].append(backward)
        return source, len(self.nodes[source]) - 1, capacity

    def used(self, reference):
        source, index, _ = reference
        return self.nodes[reference[0]][index][1]


def route(entries, claims, *, opening_amount=F(0), trace=False):
    """Advance in time: every withdrawal draws only on earlier stock.

    Deposits carry a source name and the index of the fragment that made them.
    A withdrawal may use them only when that index is strictly smaller, so a
    later charge can never settle an earlier discharge.  `claims` pins part of
    each fragment's withdrawal to named sources; everything else is free to
    take any stock that already existed, opening stock included.
    """
    total = sum((entry['withdrawal'] for entry in entries), F(0))
    if not total:
        return True, []
    net = Network()
    source, sink = net.node(), net.node()
    capacity = total
    supplies, bounds = [], []
    opening_node = net.node()
    net.edge(source, opening_node, opening_amount)
    supplies.append(('unknown', -1, opening_node))
    for entry in entries:
        for name, amount in entry['deposits'].items():
            node = net.node()
            net.edge(source, node, amount)
            supplies.append((name, entry['index'], node))
    records = []
    for entry in entries:
        demand = entry['withdrawal']
        if demand <= 0:
            continue
        pinned = claims.get(entry['key'], {})
        pinned_total = sum(pinned.values(), F(0))
        if pinned_total > demand:
            return False, []
        free = demand - pinned_total
        if free > 0:
            node = net.node()
            net.edge(node, sink, free)
            edges = [(name, net.edge(supply, node, capacity))
                     for name, index, supply in supplies if index < entry['index']]
            records.append({'key': entry['key'], 'amount': free, 'source': None, 'edges': edges})
        for name, amount in pinned.items():
            node = net.node()
            net.edge(node, sink, amount)
            edges = [(name, net.edge(supply, node, capacity))
                     for supply_name, index, supply in supplies
                     if supply_name == name and index < entry['index']]
            records.append({'key': entry['key'], 'amount': amount, 'source': name, 'edges': edges})
    bounds = [F(0)] * len(net.nodes)

    def bfs():
        level = [-1] * len(net.nodes)
        level[source] = 0
        queue = [source]
        for node in queue:
            for target, remaining, _ in net.nodes[node]:
                if remaining > 0 and level[target] < 0:
                    level[target] = level[node] + 1
                    queue.append(target)
        return level

    flow = F(0)
    while True:
        level = bfs()
        if level[sink] < 0:
            break
        cursor = [0] * len(net.nodes)

        def augment(node, pushed):
            if node == sink:
                return pushed
            while cursor[node] < len(net.nodes[node]):
                edge = net.nodes[node][cursor[node]]
                target, remaining, reverse = edge
                if remaining > 0 and level[target] == level[node] + 1:
                    sent = augment(target, min(pushed, remaining))
                    if sent:
                        edge[1] -= sent
                        net.nodes[target][reverse][1] += sent
                        return sent
                cursor[node] += 1
            return F(0)

        sent = augment(source, total)
        if not sent:
            break
        flow += sent
    if flow != total:
        return False, []
    if not trace:
        return True, []
    allocations = []
    for record in records:
        for name, reference in record['edges']:
            used = reference[2] - net.used(reference)
            if used > 0:
                allocations.append({'step': record['key'][0], 'start': record['key'][1],
                                    'source': name, 'stored': str(used)})
    return True, allocations


def checked(db, app):
    record = one(db, 'SELECT data FROM fragments WHERE step=? AND start=?',
                 app['step'], app['start'])
    if record is None:
        raise Problem('not_found', {'step': app['step'], 'start': app['start']}, status=2)
    if one(db, 'SELECT data FROM strings WHERE id=?', app['source']) is None:
        raise Problem('not_found', app['source'], status=2)
    step = dispatch.step(db, app['step'])
    if step['status'] != 'settled':
        raise Problem('fragment_open', {'step': app['step'], 'start': app['start']})
    if F(record['withdrawal']) <= 0:
        raise Problem('no_withdrawal', {'step': app['step'], 'start': app['start']})
    return record, step


def claim_of(app):
    return {(app['step'], app['start']): {app['source']: stores(app['energy']) }}


def best(entries, base, apps, opening_amount):
    """Select a Pareto-maximal subset, preferring more certificates then energy."""
    candidates = []
    for mask in range(1 << len(apps)):
        chosen = [apps[index] for index in range(len(apps)) if mask & (1 << index)]
        added = {}
        for app in chosen:
            added.setdefault((app['step'], app['start']), {})
            cell = added[(app['step'], app['start'])]
            cell[app['source']] = cell.get(app['source'], F(0)) + stores(app['energy'])
        okay, _ = route(entries, merge(base, added), opening_amount=opening_amount)
        if okay:
            candidates.append({'apps': chosen, 'count': len(chosen),
                               'energy': sum((F(app['energy']) for app in chosen), F(0))})
    frontier = []
    for item in candidates:
        dominated = any(other['count'] >= item['count'] and other['energy'] >= item['energy']
                        and (other['count'] > item['count'] or other['energy'] > item['energy'])
                        for other in candidates)
        if not dominated:
            frontier.append(item)
    frontier.sort(key=lambda item: (-item['count'], -item['energy'],
                                    tuple(sorted(app['certificate'] for app in item['apps']))))
    return frontier[0], frontier


def report(db, args, context):
    require(db, 'dispatch')
    apps = args['applications']
    imported = pins(db)
    for app in apps:
        checked(db, app)
        if one(db, 'SELECT data FROM certificates WHERE id=?', app['certificate']):
            raise Problem('certificate_exists', app['certificate'])
    entries = timeline(db)
    opening_amount = opening(db)
    chosen, frontier = best(entries, imported, apps, opening_amount)
    if not chosen['apps']:
        raise Problem('insufficient_credit', [app['certificate'] for app in apps])
    selected = {app['certificate'] for app in chosen['apps']}
    signed = []
    for app in chosen['apps']:
        record, _ = checked(db, app)
        certificate = {'id': app['certificate'], 'batch': args['event_id'], 'seq': context['seq'],
                       'source': app['source'], 'step': app['step'], 'start': app['start'],
                       'end': record['end'], 'point': record['point'], 'energy': app['energy'],
                       'stored': str(stores(app['energy'])), 'fragment_event': record['event_id']}
        db.execute('INSERT INTO certificates VALUES (?,?,?)',
                   (certificate['id'], args['event_id'], dump(certificate)))
        signed.append(certificate)
    rejected = []
    for app in apps:
        if app['certificate'] in selected:
            continue
        okay, _ = route(entries, merge(imported, claim_of(app)), opening_amount=opening_amount)
        rejected.append({'certificate': app['certificate'],
                         'reason': 'not_selected' if okay else 'insufficient_credit',
                         'source': app['source'], 'energy': app['energy']})
    alternatives = [{'certificates': [app['certificate'] for app in item['apps']],
                     'count': item['count'], 'energy': str(item['energy'])} for item in frontier]
    receipt = {'batch': args['event_id'], 'preference': PREFERENCE,
               'tie_break': 'fewest_then_lexicographic_certificate_ids',
               'signed': signed, 'rejected': rejected, 'alternatives': alternatives,
               'count': len(signed),
               'energy': str(sum((F(item['energy']) for item in signed), F(0))),
               'stored': str(sum((F(item['stored']) for item in signed), F(0)))}
    return {'receipt': receipt}


def query(db, batch=None):
    require(db, 'dispatch')
    rows = db.execute('SELECT id,request,result FROM events ORDER BY seq').fetchall()
    receipts = []
    for event_id, raw, result in rows:
        request = json.loads(raw)
        if request['action'] != 'dispatch.report':
            continue
        receipt = json.loads(result).get('receipt')
        if receipt:
            receipts.append(receipt)
    if batch is not None and batch not in {item['batch'] for item in receipts}:
        raise Problem('not_found', batch, status=2)
    certificates = many(db, 'SELECT data FROM certificates ORDER BY rowid')
    if batch is not None:
        certificates = [item for item in certificates if item['batch'] == batch]
        receipts = [item for item in receipts if item['batch'] == batch]
    entries = timeline(db)
    opening_amount = opening(db)
    okay, allocations = route(entries, pins(db), opening_amount=opening_amount, trace=True)
    totals, certified = {}, {}
    for entry in entries:
        for source, amount in entry['deposits'].items():
            totals[source] = totals.get(source, F(0)) + amount
    for certificate in certificates:
        certified[certificate['source']] = certified.get(certificate['source'], F(0)) + F(certificate['stored'])
    sources = {source: {'deposited': str(amount), 'certified_stored': str(certified.get(source, F(0))),
                        'available_stored': str(amount - certified.get(source, F(0))),
                        'available_ac': str((amount - certified.get(source, F(0))) * CONVERSION)}
               for source, amount in totals.items()}
    return {'batches': [{'batch': item['batch'], 'count': item['count'], 'energy': item['energy'],
                         'preference': item['preference']} for item in receipts],
            'receipts': receipts, 'certificates': certificates, 'sources': sources,
            'opening': {'source': 'unknown', 'stored': str(opening_amount), 'signable': False},
            'feasible': okay, 'allocations': allocations,
            'fragments': [{'step': entry['step'], 'start': entry['start'],
                           'end': entry['end'], 'withdrawal': str(entry['withdrawal']),
                           'deposits': {name: str(amount) for name, amount in entry['deposits'].items()}}
                          for entry in entries]}


ACTIONS = {'dispatch.report': (report, {'applications': applications}, {})}
