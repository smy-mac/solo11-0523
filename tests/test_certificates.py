"""Certificate batches: attributable sources, pinned claims and durable receipts."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from pvshade import batches, circuit, dispatch, fixtures, rules as r, tracker
from pvshade.store import Problem, audit, connect, execute, state

ROOT = Path(__file__).resolve().parents[1]
DUAL = {'S1': ['R1', 'R2', 'R3'], 'S2': ['F1', 'F2', 'F3']}


def solve(db, event):
    return execute(db, 'circuit.solve', {'event_id': event})['point']


def move(db, row, target, time, label):
    execute(db, 'tracker.plan', {'event_id': f'plan-{label}', 'time': time, 'row': row,
                                 'move': label, 'target': target})
    execute(db, 'tracker.begin', {'event_id': f'begin-{label}', 'time': time, 'move': label})
    execute(db, 'tracker.receipt', {'event_id': f'arrive-{label}', 'time': time,
                                    'move': label, 'outcome': 'arrived', 'angle': target})


def open_dual(db):
    execute(db, 'init', {'event_id': 'init', 'strings': DUAL})


def first_interval(db, *, rotate_front=False):
    if rotate_front:
        move(db, 'F', 0, 0, 'front-east')
    point = solve(db, 'point-east')
    execute(db, 'dispatch.plan', {'event_id': 'plan-east', 'step': 'east',
                                  'start': 0, 'end': 10, 'target': 0})
    execute(db, 'dispatch.settle', {'event_id': 'settle-east', 'step': 'east',
                                    'point': point['id']})
    return point


def through_second_interval(db):
    """Scenario three: cold first charge, both rows to 25 at t=10, discharge [10,50)."""
    first_interval(db)
    for row, label in (('F', 'front-noon'), ('R', 'rear-noon')):
        move(db, row, 25, 10, label)
    point = solve(db, 'point-noon')
    execute(db, 'dispatch.plan', {'event_id': 'plan-noon', 'step': 'noon',
                                  'start': 10, 'end': 50, 'target': 152})
    execute(db, 'dispatch.settle', {'event_id': 'settle-noon', 'step': 'noon',
                                    'point': point['id']})
    return point


def batch(db, event, applications):
    try:
        return execute(db, 'dispatch.report',
                       {'event_id': event, 'applications': applications})
    except Problem as exc:
        return exc.result


def app(name, source, energy, step='noon', start=10):
    return {'certificate': name, 'source': source, 'step': step, 'start': start,
            'energy': energy}


THREE = [app('first-s2', 'S2', 570), app('s1-half', 'S1', 280), app('s2-half', 'S2', 280)]


class CertificateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.db'
        self.db = self.enterContext(closing(connect(self.path)))

    def query(self, batch_id=None):
        return batches.query(self.db, batch_id)

    def assertCode(self, result, code):
        if isinstance(result, Problem):
            result = result.result
        self.assertEqual((result.get('ok'), result.get('code')), (False, code), result)

    def test_opening_stock_is_separate_unsignable_and_time_independent(self):
        open_dual(self.db)
        first_interval(self.db, rotate_front=False)
        report = self.query()
        self.assertEqual(report['sources']['S1']['deposited'], '2367/4')
        self.assertEqual(report['sources']['S2']['deposited'], '7101/4')
        self.assertEqual(report['sources']['S1']['available_ac'], '44973/100')
        self.assertEqual(report['opening'], {'source': 'unknown', 'stored': '0', 'signable': False})
        cold_charge = report['fragments'][0]
        self.assertEqual((cold_charge['withdrawal'], cold_charge['end']), ('0', 10))

        other_path = self.path.with_name('rotated.db')
        with closing(connect(other_path)) as other:
            execute(other, 'init', {'event_id': 'init', 'strings': DUAL})
            first_interval(other, rotate_front=True)
            rotated = batches.query(other)
        self.assertEqual(rotated['sources']['S1']['deposited'], '2367/2')
        self.assertEqual(rotated['sources']['S2']['deposited'], '2367/2')
        self.assertEqual(rotated['sources']['S1']['available_ac'], '44973/50')
        self.assertEqual(cold_charge['deposits']['S1'], '2367/4')
        self.assertEqual(cold_charge['deposits']['S2'], '7101/4')
        self.assertNotEqual(rotated['fragments'][0]['deposits'],
                            {'S1': '2367/4', 'S2': '7101/4'})

    def test_batch_prefers_count_and_explains_untouched_withdrawal(self):
        open_dual(self.db)
        through_second_interval(self.db)
        receipt = batch(self.db, 'batch-1', THREE)['receipt']
        self.assertEqual(receipt['preference'], batches.PREFERENCE)
        self.assertEqual(receipt['count'], 2)
        self.assertEqual(receipt['energy'], '560')
        self.assertEqual([item['id'] for item in receipt['signed']], ['s1-half', 's2-half'])
        self.assertEqual([item['stored'] for item in receipt['signed']], ['7000/19', '7000/19'])
        self.assertEqual(receipt['rejected'][0]['reason'], 'not_selected')
        self.assertEqual([(item['certificates'], item['count'], item['energy'])
                          for item in receipt['alternatives'] if item['count'] == 1],
                         [(['first-s2'], 1, '570')])

        report = self.query()
        self.assertTrue(report['feasible'])
        self.assertEqual([c['id'] for c in report['certificates']], ['s1-half', 's2-half'])
        self.assertEqual(report['sources']['S1']['available_ac'], '16973/100')
        self.assertEqual(report['sources']['S2']['available_ac'], '106919/100')
        noon = [item for item in report['allocations'] if (item['step'], item['start']) == ('noon', 10)]
        self.assertEqual(sum((F(item['stored']) for item in noon), F(0)), 800)
        self.assertEqual(sum((F(item['stored']) for item in noon if item['source'] != 'unknown'),
                             F(0)), F(7000, 19) * 2 + F(1200, 19))

        persisted = self.db.execute("SELECT data FROM fragments WHERE step='noon'").fetchone()[0]
        after = dispatch.inspect(self.db, 'noon')
        self.assertEqual(F(after['steps'][0]['total']['ac']), 6080)
        self.assertEqual(F(after['steps'][0]['total']['withdrawal']), 800)
        self.assertEqual(self.query()['fragments'][1]['withdrawal'], '800')
        self.assertEqual(json.loads(persisted)['inventory_end'], '1567')

    def test_single_application_batch_reports_its_preference(self):
        open_dual(self.db)
        through_second_interval(self.db)
        receipt = batch(self.db, 'batch-energy', [THREE[0]])['receipt']
        self.assertEqual([item['id'] for item in receipt['signed']], ['first-s2'])
        self.assertEqual((receipt['energy'], receipt['count'], receipt['preference']),
                         ('570', 1, batches.PREFERENCE))
        alternatives = [item for item in receipt['alternatives'] if item['count'] == 1]
        self.assertEqual([item['certificates'] for item in alternatives], [['first-s2']])

    def test_retry_returns_same_receipt_and_certificates_pin_across_reopens(self):
        open_dual(self.db)
        through_second_interval(self.db)
        receipt = batch(self.db, 'batch-1', THREE)['receipt']
        self.assertEqual(batch(self.db, 'batch-1', THREE)['receipt'], receipt)
        self.assertCode(batch(self.db, 'batch-1', [THREE[0]]), 'event_conflict')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM certificates').fetchone()[0], 2)
        self.assertCode(batch(self.db, 'batch-3', [app('s1-half', 'S1', 10)]), 'certificate_exists')

        with closing(connect(self.path)) as reopened:
            execute(reopened, 'dispatch.plan', {'event_id': 'plan-afternoon', 'step': 'afternoon',
                                               'start': 50, 'end': 90, 'target': 152})
            execute(reopened, 'dispatch.settle', {'event_id': 'settle-afternoon',
                                                  'step': 'afternoon', 'point': 'point-noon'})
            afternoon = dispatch.inspect(reopened, 'afternoon')['steps'][0]['total']
            self.assertEqual(F(afternoon['ac']), 6080)
            denied = batch(reopened, 'batch-2', [app('late-s1', 'S1', 180,
                                                    step='afternoon', start=50)])
            self.assertEqual(denied['code'], 'insufficient_credit')
            self.assertEqual(batch(reopened, 'batch-2', [app('late-s1', 'S1', 180,
                                                          step='afternoon', start=50)]),
                             denied)
            signed = batch(reopened, 'batch-2b', [app('late-s1', 'S1', 160,
                                                     step='afternoon', start=50)])['receipt']
            self.assertEqual([item['id'] for item in signed['signed']], ['late-s1'])
            self.assertEqual(signed['signed'][0]['stored'], '4000/19')
            report = self.query()
            self.assertEqual([c['id'] for c in report['certificates']],
                             ['s1-half', 's2-half', 'late-s1'])
            self.assertEqual(report['sources']['S1']['available_ac'], '973/100')
            self.assertTrue(audit(reopened)['ok'])

    def test_s2_only_batch_leaves_s1_credit_for_later_interval(self):
        open_dual(self.db)
        through_second_interval(self.db)
        batch(self.db, 'batch-s2', [THREE[0]])
        execute(self.db, 'dispatch.plan', {'event_id': 'plan-afternoon', 'step': 'afternoon',
                                          'start': 50, 'end': 90, 'target': 152})
        execute(self.db, 'dispatch.settle', {'event_id': 'settle-afternoon', 'step': 'afternoon',
                                             'point': 'point-noon'})
        signed = batch(self.db, 'batch-late-s1',
                       [app('late-s1', 'S1', 180, step='afternoon', start=50)])['receipt']
        self.assertEqual([item['id'] for item in signed['signed']], ['late-s1'])
        self.assertEqual(signed['signed'][0]['stored'], '4500/19')
        self.assertEqual([c['id'] for c in self.query()['certificates']], ['first-s2', 'late-s1'])
        self.assertEqual(self.query()['sources']['S1']['available_ac'], '26973/100')

    def test_certificate_rules_reject_wrong_units_and_keep_physical_ledger(self):
        open_dual(self.db)
        through_second_interval(self.db)
        before = self.db.execute('SELECT * FROM fragments ORDER BY rowid').fetchall()
        inverter = state(self.db, 'inverter')
        self.assertCode(batch(self.db, 'too-many-credit', [app('big', 'S1', 1700)]),
                        'insufficient_credit')
        self.assertCode(batch(self.db, 'wrong-step', [app('early', 'S1', 280, step='east')]),
                        'not_found')
        self.assertCode(batch(self.db, 'wrong-source', [app('bad', 'S9', 280)]), 'not_found')
        self.assertCode(batch(self.db, 'too-many', [app(f'x{i}', 'S1', 1) for i in range(9)]),
                        'invalid_input')
        self.assertCode(batch(self.db, 'dup-id', [app('dup', 'S1', 1), app('dup', 'S2', 1)]),
                        'invalid_input')
        self.assertEqual(self.db.execute('SELECT * FROM fragments ORDER BY rowid').fetchall(), before)
        self.assertEqual(state(self.db, 'inverter'), inverter)
        self.assertEqual(F(dispatch.inspect(self.db, 'noon')['steps'][0]['total']['ac']), 6080)

        execute(self.db, 'dispatch.plan', {'event_id': 'plan-late', 'step': 'late',
                                          'start': 50, 'end': 60, 'target': 100})
        execute(self.db, 'dispatch.settle', {'event_id': 'settle-late', 'step': 'late',
                                             'point': 'point-noon'})
        self.assertCode(batch(self.db, 'no-withdrawal', [app('empty', 'S1', 10,
                                                          step='late', start=50)]), 'no_withdrawal')

    def test_paused_fragment_is_not_settled_for_applications(self):
        open_dual(self.db)
        through_second_interval(self.db)
        execute(self.db, 'dispatch.plan', {'event_id': 'plan-torn', 'step': 'torn',
                                          'start': 50, 'end': 90, 'target': 400})
        execute(self.db, 'dispatch.settle', {'event_id': 'settle-torn', 'step': 'torn',
                                             'point': 'point-noon', 'cut': 60, 'outage': 'cut'})
        self.assertCode(batch(self.db, 'early', [app('early', 'S1', 50, step='torn', start=50)]),
                        'fragment_open')

    def test_old_schema_opens_and_gains_certificate_table(self):
        with closing(connect(self.path)) as db:
            open_dual(db)
            execute(db, 'circuit.solve', {'event_id': 'solved'})
            db.execute('DROP TABLE certificates')
            db.execute('PRAGMA user_version=1')
        with closing(connect(self.path)) as reopened:
            self.assertEqual(reopened.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertIsNotNone(reopened.execute(
                "SELECT name FROM sqlite_master WHERE name='certificates'").fetchone())
            self.assertEqual(circuit.inspect(reopened)['points'][0]['id'], 'solved')
            self.assertEqual(len(tracker.inspect(reopened)['trackers']), 2)

    def test_cli_receipt_and_durable_query(self):
        path = self.path.with_name('cli.db')
        with closing(connect(path)) as db:
            open_dual(db)
            through_second_interval(db)
        requests = path.with_name('request.json')

        def cli(*args):
            return subprocess.run([sys.executable or str(Path(sys.base_prefix) / 'bin' / 'python3'),
                                   '-B', '-m', 'pvshade', '--db', str(path), *args],
                                  cwd=ROOT, text=True, capture_output=True)

        requests.write_text(json.dumps({'event_id': 'batch-cli', 'applications': THREE}),
                            encoding='utf-8')
        done = cli('dispatch', 'report', '--input', str(requests))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)['receipt']
        self.assertEqual([item['id'] for item in receipt['signed']], ['s1-half', 's2-half'])
        again = cli('dispatch', 'report', '--input', str(requests))
        self.assertEqual(again.returncode, 0)
        self.assertEqual(json.loads(again.stdout)['receipt'], receipt)
        query = cli('dispatch', 'inspect', '--batch', 'batch-cli')
        self.assertEqual(query.returncode, 0, query.stdout + query.stderr)
        payload = json.loads(query.stdout)
        self.assertEqual(payload['certificates']['batches'][0]['count'], 2)
        self.assertEqual([c['id'] for c in payload['certificates']['certificates']],
                         ['s1-half', 's2-half'])
        hidden = cli('dispatch', 'inspect', '--batch', 'absent')
        self.assertEqual((hidden.returncode, json.loads(hidden.stdout)['code']), (2, 'not_found'))
        header = cli('audit')
        self.assertEqual(header.returncode, 0, header.stdout + header.stderr)
        self.assertTrue(json.loads(header.stdout)['ok'])
