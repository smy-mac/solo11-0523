import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from pvshade import circuit, dispatch, fixtures, tracker
from pvshade.store import Problem, WriteFault, audit, connect, execute, state

ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    for module in (tracker, circuit, dispatch):
        print(module.__file__, flush=True)
        path = Path(module.__file__).resolve(strict=True)
        if path.parent != ROOT / 'pvshade':
            raise AssertionError(f'foreign business module {path}')


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.db'
        self.db = self.enterContext(closing(connect(self.path)))
        self.exercise = fixtures.Exercise(self.db)

    def run_action(self, action, event_id, **args):
        return execute(self.db, action, {'event_id': event_id, **args})

    def cli(self, *args):
        python = sys.executable or str(Path(sys.base_prefix) / 'bin' / 'python3')
        return subprocess.run([python, '-B', '-m', 'pvshade', '--db', str(self.path), *args],
                              cwd=ROOT, text=True, capture_output=True)

    def request(self, system, action, **data):
        path = self.path.with_name('request.json')
        path.write_text(json.dumps(data), encoding='utf-8')
        return self.cli(system, action, '--input', str(path))

    def test_independent_fixtures(self):
        for system in ('tracker', 'circuit', 'dispatch'):
            for case in ('normal', 'failure'):
                fixture_path = self.path.with_name(f'{system}-{case}.db')
                with self.subTest(system=system, case=case), closing(connect(fixture_path)) as db:
                    report = fixtures.independent(db, system, case)
                    self.assertTrue(report['ok'])
                    self.assertTrue(audit(db)['ok'])
                    if system == 'tracker':
                        data = report['data']
                        self.assertEqual(len(data['light']), 2)
                        self.assertIsNone(data['motion'])
                        self.assertEqual(data['moves'][0]['status'], 'arrived')
                    elif system == 'circuit':
                        points = report['data']['points']
                        self.assertEqual(points[0]['source'], 'synthetic_array')
                        if case == 'normal':
                            self.assertEqual(points[0]['buses'][23]['power'], 276)
                            self.assertEqual(points[0]['selected']['power'], 288)
                        else:
                            self.assertEqual([p['selected']['power'] for p in points], [138, 72, 138])
                    else:
                        part = report['data']['steps'][0]['fragments'][0]
                        self.assertEqual((part['startup'], part['ac'], part['shortfall']), ('250', '2147/2', '1053/2'))

    def test_demo_all_paths(self):
        result = self.cli('demo')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        exercises = json.loads(result.stdout)['exercises']
        self.assertTrue(all(path['audit']['ok'] for path in exercises.values()))
        a = exercises['A']['data']
        self.assertEqual([p['selected']['power'] for p in a['circuit']['points']], [138, 144])
        self.assertEqual(a['dispatch']['steps'][0]['fragments'][0]['signature']['light'], 1)
        self.assertEqual(a['dispatch']['steps'][1]['fragments'][0]['signature']['light'], 2)
        self.assertEqual([b['state'] for b in exercises['B']['data']['circuit']['bypass'] if b['segment'] == 'R1'],
                         ['healthy', 'open', 'healthy'])
        self.assertEqual(exercises['B']['data']['dispatch']['steps'][1]['total']['withdrawal'], '7900/19')
        self.assertEqual(exercises['B_empty']['data']['dispatch']['steps'][1]['total']['shortfall'], '316')
        self.assertEqual(exercises['C_clipping']['data']['steps'][-1]['fragments'][0]['inverter_start']['mode'], 'cold')
        self.assertEqual(exercises['C_outage']['data']['steps'][0]['total']['shortfall'], '2653')
        with closing(connect(self.path)) as reopened:
            self.assertTrue(audit(reopened)['ok'])

    def test_circuit_boundaries_and_inspection(self):
        self.exercise.run('init', 'opening')
        old = self.exercise.solve('old')
        self.assertEqual((old['selected']['voltage'], old['selected']['power']), (23, 138))
        self.assertEqual(old['buses'][36]['power'], 72)
        self.assertEqual(old['candidates']['S1'][-1]['segments'], {'R1': -1, 'R2': 12, 'R3': 12})
        self.exercise.bypass('open', 1, 'open', 0)
        new = self.exercise.solve('new')
        self.assertEqual(new['buses'][23]['power'], 46)
        self.assertEqual(circuit.inspect(self.db, 'old', 23)['points'][0]['bus']['strings']['S1']['current'], 6)
        self.assertEqual(self.exercise.solve('reuse')['id'], 'new')
        zero = circuit.workpoint({'S1': ['a', 'b', 'c']}, dict.fromkeys('abc', 0), dict.fromkeys('abc', 'open'))
        self.assertEqual((zero['selected']['voltage'], zero['selected']['power']), (0, 0))
        tied = circuit.workpoint({'S1': ['a', 'b', 'c']}, {'a': 23, 'b': 36, 'c': 36},
                                 dict.fromkeys('abc', 'healthy'))
        self.assertEqual(tied['buses'][23]['power'], tied['buses'][36]['power'])
        self.assertEqual(tied['selected']['voltage'], 36)

    def test_rate_and_energy_arithmetic(self):
        for voltage in (19, 37):
            with self.assertRaisesRegex(Problem, 'voltage_out_of_range'):
                dispatch.rating(voltage, 1)
        for voltage in (20, 36):
            dispatch.rating(voltage, 1)
        with self.assertRaisesRegex(Problem, 'no_positive_power'):
            dispatch.rating(36, 0)
        charged = dispatch.account(10, 100, 138, 17900, 0, None)
        self.assertEqual((charged['charge'], charged['inventory_end'], charged['charge_loss'], charged['curtailed']),
                         (F(1000, 9), 18000, F(100, 9), F(36980, 171)))
        first = dispatch.account(1, 160, 138, 0, 250, None)
        self.assertEqual((first['ac'], first['debt_end'], first['startup_seconds']), (0, 112, 1))
        next_slice = dispatch.account(9, 160, 138, 0, first['debt_end'], None)
        self.assertEqual((next_slice['ac'], next_slice['startup_seconds']), (F(2147, 2), F(56, 69)))

    def test_startup_debt_persists_between_powered_steps(self):
        ex = self.exercise
        ex.run('init', 'opening')
        point = ex.solve('point')
        ex.plan('pulse', 0, 1, 160)
        first = ex.settle('pulse', point)
        self.assertEqual(first['total']['ac'], '0')
        self.assertEqual(dispatch.inverter(self.db), {'inventory': '0', 'debt': '112', 'mode': 'starting'})
        ex.plan('next', 1, 10, 160)
        ex.run('dispatch.settle', 'wrong-site', 'wrong_array', step='next', point='point', array='other')
        self.assertEqual(state(self.db, 'frontier'), 1)
        result = ex.settle('next', point)
        self.assertEqual(result['total']['startup'], '112')
        self.assertEqual(result['total']['ac'], '2147/2')
        self.assertEqual(dispatch.inverter(self.db)['mode'], 'running')

    def test_direction_survives_repair_and_outage(self):
        ex = self.exercise
        ex.run('init', 'opening', inventory=2000)
        point = ex.solve('old')
        ex.plan('fixed-direction', 0, 32, 100)
        prefix = ex.settle('fixed-direction', point, cut=10, outage='interruption')
        self.assertEqual(prefix['step']['direction'], 'charge')
        ex.bypass('open', 1, 'open', 10)
        ex.run('dispatch.resume', 'stale', 'stale_point', step='fixed-direction', cursor=10, time=22, point='old')
        self.assertEqual(state(self.db, 'frontier'), 10)
        point = ex.solve('new')
        data = ex.run('dispatch.resume', 'restored', step='fixed-direction', cursor=10, time=22, point=point['id'])
        self.assertEqual(data['total']['withdrawal'], '0')
        self.assertEqual(data['fragments'][-1]['ac'], '893/2')
        self.assertEqual(data['fragments'][-1]['inventory_end'], prefix['total']['inventory_end'])
        self.assertTrue(audit(self.db)['ok'])

    def test_transaction_rollback_then_restart_and_concurrent_cursor(self):
        ex = self.exercise
        ex.run('init', 'opening')
        point = ex.solve('point')
        ex.plan('interrupted', 0, 40, 100)
        ex.settle('interrupted', point, cut=10, outage='cut')
        before = dispatch.inspect(self.db)
        self.assertGreater(F(before['inverter']['inventory']), 0)
        last_seq = self.db.execute('SELECT MAX(seq) FROM events').fetchone()[0]
        args = {'event_id': 'retry', 'step': 'interrupted', 'cursor': 10, 'time': 10,
                'point': 'point', 'cut': 20, 'outage': 'second-cut'}
        def fail_after_inventory():
            self.assertGreater(F(dispatch.inverter(self.db)['inventory']), F(before['inverter']['inventory']))
            raise WriteFault('interrupted')

        with self.assertRaises(WriteFault):
            execute(self.db, 'dispatch.resume', args, after_inventory=fail_after_inventory)
        with closing(connect(self.path)) as restored:
            self.assertEqual(dispatch.inspect(restored), before)
            self.assertEqual(restored.execute('SELECT MAX(seq) FROM events').fetchone()[0], last_seq)
            self.assertIsNone(restored.execute('SELECT result FROM events WHERE id=?', ('retry',)).fetchone())
            retried = execute(restored, 'dispatch.resume', args)
            self.assertEqual(retried['seq'], last_seq + 1)
            self.assertEqual(retried['step']['cursor'], 20)
            self.assertEqual(execute(restored, 'dispatch.resume', args), retried)
        race_args = {**args, 'cursor': 20, 'time': 20, 'cut': 30}
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def contender(event_id):
            try:
                with closing(connect(self.path)) as connection:
                    barrier.wait(timeout=10)
                    outcomes.append(execute(connection, 'dispatch.resume', {**race_args, 'event_id': event_id}))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=contender, args=(event,)) for event in ('contender-a', 'contender-b')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertFalse(errors)
        self.assertEqual(sorted(result.get('code', 'ok') for result in outcomes), ['ok', 'stale_cursor'])
        self.assertEqual(dispatch.step(self.db, 'interrupted')['cursor'], 30)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM fragments').fetchone()[0], 3)
        self.assertEqual(min(result['seq'] for result in outcomes), last_seq + 2)
        self.assertTrue(audit(self.db)['ok'])

    def test_time_stop_offline_and_end_only_resume(self):
        ex = self.exercise
        ex.run('init', 'opening', time=5)
        point = ex.solve('point')
        ex.plan('later', 10, 20, 160)
        ex.settle('later', point, expect='not_frontier')
        ex.plan('gap', 5, 10, 50)
        gap = ex.run('dispatch.offline', 'record-gap', step='gap', outage='maintenance')
        self.assertEqual((gap['total']['pv'], gap['total']['shortfall']), ('0', '250'))
        ex.run('dispatch.settle', 'start-later', step='later', point='point', cut=15, outage='cut')
        ex.run('tracker.sun', 'backdate', 'not_frontier', time=14, slot='west')
        ex.run('tracker.sun', 'future-date', 'not_frontier', time=17, slot='west')
        ex.run('tracker.sun', 'at-cut', time=15, slot='west')
        complete = ex.run('dispatch.resume', 'finish-offline', step='later', cursor=15, time=20)
        self.assertEqual(complete['fragments'][-1]['kind'], 'offline')
        self.assertEqual(complete['fragments'][-1]['shortfall'], '800')
        self.assertEqual(state(self.db, 'frontier'), 20)

    def test_event_idempotence_and_tracker_receipts(self):
        ex = self.exercise
        ex.run('init', 'opening')
        first = self.run_action('dispatch.plan', 'planned', step='rational', start=0, end=1, target='2/4')
        self.assertEqual(first, self.run_action('dispatch.plan', 'planned', step='rational', start=0, end=1, target='1/2'))
        with self.assertRaisesRegex(Problem, 'event_conflict'):
            self.run_action('dispatch.plan', 'planned', step='rational', start=0, end=1, target=1)
        ex.run('tracker.plan', 'plan', row='F', time=0, move='move', target=0)
        ex.run('tracker.lock', 'lock-neighbor', row='R', time=0)
        denied = ex.run('tracker.begin', 'denied', 'locked', time=0, move='move')
        self.assertEqual(denied['detail'], 'R')
        ex.run('tracker.unlock', 'unlock-neighbor', row='R', time=0)
        self.assertEqual(denied, self.run_action('tracker.begin', 'denied', time=0, move='move'))
        ex.run('tracker.begin', 'begun', time=0, move='move')
        ex.run('tracker.lock', 'blocked-lock', 'motion_occupied', time=0, row='R')
        ex.run('tracker.receipt', 'wrong-cancel', 'receipt_angle', time=0, move='move', outcome='cancelled', angle=0)
        self.assertEqual(tracker.moving(self.db)['move'], 'move')
        ex.run('tracker.receipt', 'cancel', time=0, move='move', outcome='cancelled', angle=-25)
        ex.run('tracker.sun', 'same-sun', time=0, slot='east')
        self.assertEqual(len(tracker.inspect(self.db)['light']), 1)
        self.assertTrue(audit(self.db)['ok'])

    def test_cli_exit_codes_and_audit_detects_tampering(self):
        self.assertEqual(self.cli('init').returncode, 0)
        solved = self.request('circuit', 'solve', event_id='usable')
        self.assertEqual(solved.returncode, 0, solved.stdout)
        self.assertEqual(self.request('dispatch', 'plan', event_id='plan', step='s', start=0, end=10, target=160).returncode, 0)
        result = self.request('dispatch', 'settle', event_id='settle', step='s', point='usable')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)['total']['ac'], '2147/2')
        self.assertEqual(self.request('dispatch', 'settle', event_id='twice', step='s', point='usable').returncode, 3)
        self.assertEqual(self.request('tracker', 'sun', event_id='bad', slot='east', time=False).returncode, 2)
        missing = self.request('dispatch', 'settle', event_id='missing', step='unknown', point='usable')
        self.assertEqual((missing.returncode, json.loads(missing.stdout)['code']), (2, 'not_found'))
        failure = self.cli('audit')
        self.assertEqual(failure.returncode, 0)
        self.db.execute("UPDATE fragments SET data=json_set(data,'$.ac','0')")
        failure = self.cli('audit')
        self.assertEqual((failure.returncode, json.loads(failure.stdout)['code']), (3, 'audit_mismatch'))
        self.db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'fault'); END")
        failed = self.request('circuit', 'solve', event_id='write-fault')
        self.assertEqual((failed.returncode, json.loads(failed.stdout)['code']), (4, 'write_failure'))
        self.assertEqual(self.db.execute('PRAGMA foreign_keys').fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO wiring VALUES ('absent', 'missing-string')")
