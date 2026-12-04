"""Acceptance tests for quota-aware voltage selection.

These tests reproduce the hand-over scenarios from the task brief through the
normal submission entry point (:func:`pvshade.store.execute`, the same pipeline
the CLI uses) and the query entry point (:func:`pvshade.dispatch.inspect` /
``dispatch inspect``), plus a subprocess CLI walk-through.

The fixed training setup is the default east light with the single string
``[R1, R2, R3]`` and a registered 10-second / 5-second conduction quota on R1,
opened with ``4829/5`` J so that a manual 36 V / target 0 W settlement of
``[0, 4)`` leaves the inverter hot with exactly 1000 J and no R1 conduction.
"""
import json
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from pvshade import dispatch, selection
from pvshade.store import Problem, audit, connect, execute

ROOT = Path(__file__).resolve().parents[1]
QUOTA = {'R1': {'window': 10, 'max': 5}}


class Ledger:
    def __init__(self, testcase, name, *, quota=True, inventory='4829/5', mode='dispatch'):
        self.testcase = testcase
        self.directory = Path(testcase.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / f'{name}.db'
        self.db = testcase.enterContext(closing(connect(self.path)))
        self.events = []
        opening = {'mode': mode, 'inventory': inventory}
        if quota:
            opening['quotas'] = ['R1']
        self.run('init', 'init', **opening)
        self.point = self.run('circuit.solve', 'solve-point')['point']

    def run(self, action, event_id, **args):
        payload = {'event_id': event_id, **args}
        try:
            result = execute(self.db, action, payload)
        except Problem as exc:
            result = exc.result
        self.events.append((action, event_id, result))
        return result

    def inspect(self, step=None):
        return dispatch.inspect(self.db, step)

    def conduct_seconds(self, segment='R1'):
        return [row[0] for row in self.db.execute(
            'SELECT second FROM conduct WHERE segment=? ORDER BY second', (segment,))]

    def close(self):
        self.db.close()


def warm_shift_ledger(testcase, name, *, quota=True):
    """Ledger already warmed through [0,4) at 36 V: hot, inventory 1000 J."""
    ledger = Ledger(testcase, name, quota=quota)
    ledger.run('dispatch.plan', 'plan-warm', step='warm', start=0, end=4, target=0)
    warm = ledger.run('dispatch.settle', 'settle-warm', step='warm',
                      point=ledger.point['id'],
                      schedule=[{'voltage': 36, 'end': 4}])
    assert warm['ok'], warm
    fragment = warm['fragments'][0]
    assert fragment['inventory_end'] == '1000'
    assert fragment['debt_end'] == '0'
    assert dispatch.inverter(ledger.db)['mode'] == 'running'
    return ledger


class TestOpeningAndWarmup(unittest.TestCase):
    def test_quota_registration_and_warmup_exact_quantities(self):
        ledger = warm_shift_ledger(self, 'warm')
        self.assertEqual(selection.quota_registry(ledger.db), QUOTA)
        self.assertEqual(ledger.conduct_seconds(), [])
        fragment = dispatch.inspect(ledger.db, 'warm')['steps'][0]['fragments'][0]
        self.assertEqual(fragment['mode'], 'schedule')
        self.assertEqual([(g['voltage'], g['start'], g['end']) for g in fragment['gears']],
                         [(36, 0, 4)])
        self.assertEqual(fragment['conducting'], [])
        self.assertTrue(audit(ledger.db)['ok'])

    def test_unknown_quota_segment_is_invalid_input(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / 'bad.db'
        db = self.enterContext(closing(connect(path)))
        with self.assertRaises(Problem) as caught:
            execute(db, 'init', {'event_id': 'init', 'mode': 'dispatch',
                                 'inventory': '4829/5', 'quotas': ['R9']})
        self.assertEqual(caught.exception.result['code'], 'invalid_input')

    def test_account_without_quota_keeps_legacy_peak_settlement(self):
        ledger = Ledger(self, 'legacy', quota=False, inventory='0')
        ledger.run('dispatch.plan', 'plan-cold', step='cold', start=0, end=10, target=160)
        result = ledger.run('dispatch.settle', 'settle-cold', step='cold',
                            point=ledger.point['id'])
        self.assertTrue(result['ok'], result)
        # The legacy peak gear is the workpoint selected voltage (23 V, 138 W).
        self.assertEqual(ledger.point['selected']['voltage'], 23)
        self.assertEqual(result['total']['ac'], '2147/2')
        self.assertNotIn('selection', result['fragments'][0])
        self.assertEqual(ledger.conduct_seconds('R1'), [])  # no quota ledger writes? gear path unused


class TestDeliveryTradeoffs(unittest.TestCase):
    def test_manual_23_then_36_locks_charge_and_delivers_only_842(self):
        ledger = warm_shift_ledger(self, 'bad-order')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        result = ledger.run('dispatch.settle', 'bad-schedule', step='shift',
                            point=ledger.point['id'],
                            schedule=[{'voltage': 23, 'end': 9}, {'voltage': 36, 'end': 14}])
        self.assertEqual(result['total']['ac'], '842')
        self.assertEqual(result['total']['inventory_end'], '21799/19')
        self.assertEqual(result['step']['direction'], 'charge')
        # The five peak seconds did conduct R1 (t = 4..8).
        self.assertEqual(ledger.conduct_seconds(), [4, 5, 6, 7, 8])
        self.assertTrue(audit(ledger.db)['ok'])

    def test_auto_default_bypass_delivers_1000_and_explains_alternative(self):
        ledger = warm_shift_ledger(self, 'auto-bypass')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        result = ledger.run('dispatch.settle', 'auto-1', step='shift',
                            point=ledger.point['id'], auto=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['total']['ac'], '1000')
        self.assertEqual(result['total']['inventory_end'], '11100/19')
        fragment = result['fragments'][-1]
        self.assertEqual(fragment['mode'], 'auto')
        self.assertEqual(fragment['selection']['priority'], 'bypass')
        self.assertEqual([g['voltage'] for g in fragment['gears']], [36])
        self.assertEqual(fragment['selection']['chosen']['conduct_count'], 0)
        alternative = fragment['selection']['alternative']
        self.assertEqual((alternative['ac'], alternative['inventory_end'],
                          alternative['conduct_count']), ('1000', '15050/19', 5))
        self.assertIn('bypass', fragment['selection']['rationale'])
        self.assertIn('15050/19', fragment['selection']['rationale'])
        self.assertEqual(fragment['conduct_seconds'], {})
        status = ledger.inspect()['quota_status']['R1']
        self.assertEqual(status['cumulative_seconds'], 0)
        self.assertEqual(status['headroom'], 5)
        # Same event id + identical request returns the original receipt.
        retry = ledger.run('dispatch.settle', 'auto-1', step='shift',
                           point=ledger.point['id'], auto=True)
        self.assertEqual(retry, result)
        self.assertTrue(audit(ledger.db)['ok'])

    def test_auto_inventory_priority_prefers_buffer(self):
        ledger = warm_shift_ledger(self, 'auto-stock')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        result = ledger.run('dispatch.settle', 'auto-stock-1', step='shift',
                            point=ledger.point['id'], auto=True, priority='inventory')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['total']['ac'], '1000')
        self.assertEqual(result['total']['inventory_end'], '15050/19')
        fragment = result['fragments'][-1]
        chosen = fragment['selection']['chosen']
        self.assertEqual(chosen['conduct_count'], 5)
        seconds = fragment['conduct_seconds']['R1']
        # The first second [4,5) is a 36 V discharge second; all five bypass
        # seconds happen after that first discharge lock.
        self.assertEqual(len(seconds), 5)
        self.assertGreaterEqual(min(seconds), 5)
        self.assertLessEqual(max(seconds), 13)
        for start in range(0, 6):
            window = [t for t in seconds if start <= t < start + 10]
            self.assertLessEqual(len(window), 5)
        self.assertTrue(audit(ledger.db)['ok'])

    def test_explicit_schedule_redo_the_inventory_tradeoff(self):
        ledger = warm_shift_ledger(self, 'explicit-stock')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        result = ledger.run('dispatch.settle', 'explicit-stock-1', step='shift',
                            point=ledger.point['id'],
                            schedule=[{'voltage': 36, 'end': 9}, {'voltage': 23, 'end': 14}])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['total']['ac'], '1000')
        self.assertEqual(result['total']['inventory_end'], '15050/19')
        fragment = result['fragments'][-1]
        self.assertEqual(fragment['conduct_seconds']['R1'], [9, 10, 11, 12, 13])
        by_voltage = {run['voltage']: run for run in fragment['gears']}
        self.assertEqual(by_voltage[23]['conducting'], ['R1'])
        self.assertEqual(by_voltage[36]['conducting'], [])
        self.assertEqual(fragment['voltage'], None)  # two gears in one fragment

    def test_schedule_rejects_unusable_voltage_and_bad_coverage_atomically(self):
        ledger = warm_shift_ledger(self, 'bad-gear')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        rejected = ledger.run('dispatch.settle', 'bad-voltage', step='shift',
                             point=ledger.point['id'],
                             schedule=[{'voltage': 19, 'end': 14}])
        self.assertEqual(rejected['code'], 'voltage_out_of_range')
        coverage = ledger.run('dispatch.settle', 'bad-coverage', step='shift',
                              point=ledger.point['id'],
                              schedule=[{'voltage': 36, 'end': 13}])
        self.assertEqual(coverage['code'], 'schedule_coverage')
        record = ledger.inspect('shift')['steps'][0]['step']
        self.assertEqual(record['status'], 'planned')
        self.assertEqual(record['cursor'], 4)
        self.assertEqual(len(ledger.inspect('shift')['steps'][0]['fragments']), 0)
        self.assertEqual(ledger.conduct_seconds(), [])
        self.assertEqual(dispatch.inverter(ledger.db)['inventory'], '1000')


class TestRollingQuotaAcrossReopen(unittest.TestCase):
    def test_margin_ledger_can_take_next_23_second_after_reopen(self):
        ledger = warm_shift_ledger(self, 'margin-reopen')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        auto = ledger.run('dispatch.settle', 'auto-shift', step='shift',
                          point=ledger.point['id'], auto=True)
        self.assertEqual(auto['total']['ac'], '1000')
        path = ledger.path
        ledger.close()
        # Close the connection and reopen the persisted ledger.
        db = self.enterContext(closing(connect(path)))
        reopened = Ledger.__new__(Ledger)
        reopened.testcase = self
        reopened.directory = None
        reopened.path = path
        reopened.db = db
        reopened.events = []
        reopened.point = execute(db, 'circuit.solve', {'event_id': 'resolve-after-reopen'})['point']
        self.assertEqual(reopened.point['id'], 'solve-point')
        reopened.run('dispatch.plan', 'plan-next', step='next', start=14, end=15, target=100)
        result = reopened.run('dispatch.settle', 'next-23', step='next',
                              point=reopened.point['id'],
                              schedule=[{'voltage': 23, 'end': 15}])
        self.assertTrue(result['ok'], result)
        fragment = result['fragments'][-1]
        self.assertEqual(fragment['conduct_seconds']['R1'], [14])
        status = dispatch.inspect(db)['quota_status']['R1']
        self.assertEqual(status['cumulative_seconds'], 1)
        self.assertEqual(status['headroom'], 4)
        self.assertTrue(audit(db)['ok'])

    def test_stock_ledger_rejected_on_window_5_15_and_nothing_partial(self):
        ledger = warm_shift_ledger(self, 'stock-reopen')
        ledger.run('dispatch.plan', 'plan-shift', step='shift', start=4, end=14, target=100)
        ledger.run('dispatch.settle', 'stock-shift', step='shift',
                   point=ledger.point['id'],
                   schedule=[{'voltage': 36, 'end': 9}, {'voltage': 23, 'end': 14}])
        self.assertEqual(ledger.conduct_seconds(), [9, 10, 11, 12, 13])
        path = ledger.path
        ledger.close()
        db = self.enterContext(closing(connect(path)))
        reopened = Ledger.__new__(Ledger)
        reopened.testcase = self
        reopened.directory = None
        reopened.path = path
        reopened.db = db
        reopened.events = []
        reopened.point = execute(db, 'circuit.solve', {'event_id': 'resolve-reopen'})['point']
        reopened.run('dispatch.plan', 'plan-next', step='next', start=14, end=15, target=100)
        request = {'step': 'next', 'point': reopened.point['id'],
                   'schedule': [{'voltage': 23, 'end': 15}]}
        rejected = reopened.run('dispatch.settle', 'next-23', **request)
        self.assertEqual(rejected['code'], 'quota_exceeded')
        detail = rejected['detail']
        self.assertEqual((detail['segment'], detail['start'], detail['end'],
                          detail['count'], detail['limit']), ('R1', 5, 15, 6, 5))
        report = dispatch.inspect(db, 'next')['steps'][0]
        self.assertEqual(report['step']['status'], 'planned')
        self.assertEqual(report['step']['cursor'], 14)
        self.assertEqual(report['fragments'], [])
        self.assertEqual([c['second'] for c in dispatch.inspect(db)['conduct']],
                         [9, 10, 11, 12, 13])
        self.assertEqual(dispatch.inverter(db)['inventory'], '15050/19')
        # The rejection is persisted and replayed by the audit entry point.
        self.assertTrue(audit(db)['ok'])
        retry = reopened.run('dispatch.settle', 'next-23', **request)
        self.assertEqual(retry, rejected)


class TestQuotaTimingAcrossOutage(unittest.TestCase):
    def _build(self, name):
        ledger = warm_shift_ledger(self, name)
        ledger.run('dispatch.plan', 'plan-long', step='long', start=4, end=20, target=100)
        return ledger

    def test_early_used_quota_records_outage_and_cold_resume_second(self):
        ledger = self._build('early-timing')
        prefix = ledger.run('dispatch.settle', 'prefix', step='long', point=ledger.point['id'],
                            cut=14, outage='cut-14',
                            schedule=[{'voltage': 36, 'end': 5},
                                      {'voltage': 23, 'end': 10},
                                      {'voltage': 36, 'end': 14}])
        self.assertEqual(prefix['total']['ac'], '1000')
        self.assertEqual(prefix['total']['inventory_end'], '15050/19')
        self.assertEqual(prefix['step']['direction'], 'discharge')
        self.assertEqual(prefix['step']['cursor'], 14)
        self.assertEqual(ledger.conduct_seconds(), [5, 6, 7, 8, 9])
        self.assertEqual(dispatch.inverter(ledger.db)['debt'], '250')

        resumed = ledger.run('dispatch.resume', 'resume', step='long', cursor=14, time=17,
                             point=ledger.point['id'], cut=18, outage='cut-18',
                             schedule=[{'voltage': 23, 'end': 18}])
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual([(f['start'], f['end'], f['kind']) for f in resumed['fragments']],
                         [(4, 14, 'powered'), (14, 17, 'offline'), (17, 18, 'powered')])
        offline = [f for f in resumed['fragments'] if f['kind'] == 'offline'][0]
        powered = [f for f in resumed['fragments']
                   if f['kind'] == 'powered' and f['start'] == 17][0]
        self.assertEqual(offline['shortfall'], '300')
        self.assertEqual((powered['startup'], powered['ac']), ('138', '0'))
        self.assertEqual(powered['conduct_seconds']['R1'], [17])
        self.assertEqual(ledger.conduct_seconds(), [5, 6, 7, 8, 9, 17])
        self.assertEqual(resumed['step']['cursor'], 18)
        self.assertTrue(audit(ledger.db)['ok'])

    def test_late_used_quota_breaches_8_18_and_cursor_stays_14(self):
        ledger = self._build('late-timing')
        prefix = ledger.run('dispatch.settle', 'prefix', step='long', point=ledger.point['id'],
                            cut=14, outage='cut-14',
                            schedule=[{'voltage': 36, 'end': 9}, {'voltage': 23, 'end': 14}])
        self.assertEqual((prefix['total']['ac'], prefix['total']['inventory_end'],
                          prefix['step']['direction']),
                         ('1000', '15050/19', 'discharge'))
        self.assertEqual(ledger.conduct_seconds(), [9, 10, 11, 12, 13])

        rejected = ledger.run('dispatch.resume', 'resume', step='long', cursor=14, time=17,
                               point=ledger.point['id'], cut=18, outage='cut-18',
                               schedule=[{'voltage': 23, 'end': 18}])
        self.assertEqual(rejected['code'], 'quota_exceeded')
        detail = rejected['detail']
        self.assertEqual((detail['start'], detail['end'], detail['count']), (8, 18, 6))
        report = dispatch.inspect(ledger.db, 'long')['steps'][0]
        self.assertEqual(report['step']['cursor'], 14)
        self.assertEqual([(f['start'], f['end']) for f in report['fragments']], [(4, 14)])
        self.assertEqual(ledger.conduct_seconds(), [9, 10, 11, 12, 13])
        self.assertEqual(dispatch.inverter(ledger.db)['debt'], '250')
        self.assertTrue(audit(ledger.db)['ok'])
        retry = ledger.run('dispatch.resume', 'resume', step='long', cursor=14, time=17,
                          point=ledger.point['id'], cut=18, outage='cut-18',
                          schedule=[{'voltage': 23, 'end': 18}])
        self.assertEqual(retry, rejected)


class TestLongHorizonAndOptimality(unittest.TestCase):
    def test_60_second_auto_is_legal_fast_and_dp_not_cartesian(self):
        ledger = warm_shift_ledger(self, 'long60')
        ledger.run('dispatch.plan', 'plan60', step='long60', start=4, end=64, target=100)
        import time
        started = time.time()
        result = ledger.run('dispatch.settle', 'auto60', step='long60',
                            point=ledger.point['id'], auto=True)
        elapsed = time.time() - started
        self.assertTrue(result['ok'], result)
        fragment = result['fragments'][-1]
        self.assertEqual((fragment['start'], fragment['end']), (4, 64))
        covered = sum(run['end'] - run['start'] for run in fragment['gears'])
        self.assertEqual(covered, 60)
        seconds = fragment['conduct_seconds'].get('R1', [])
        self.assertGreater(len(seconds), 0)
        for start in range(min(seconds) - 9, max(seconds) + 1):
            self.assertLessEqual(sum(1 for t in seconds if start <= t < start + 10), 5)
        # The DP explores a merged state space; it must not enumerate 17**60.
        transitions = fragment['selection']['stats']['dp_transitions']
        self.assertLess(transitions, 5_000_000)
        self.assertLess(elapsed, 60)
        self.assertTrue(audit(ledger.db)['ok'])

    def test_auto_matches_exhaustive_enumeration_on_short_horizon(self):
        from itertools import product
        ledger = warm_shift_ledger(self, 'exhaustive')
        quotas = QUOTA
        history = {}
        plan = selection.plan_auto(ledger.point, 4, 8, 100, '1000', '0', None,
                                   quotas, history, 'bypass')
        gears = selection.usable_gears(ledger.point)
        by_voltage = {g['voltage']: g for g in gears}
        voltages = [g['voltage'] for g in gears]
        best_ac = None
        best_combo = None
        for combo in product(voltages, repeat=4):
            assignment = [by_voltage[v] for v in combo]
            try:
                selection.check_candidate(quotas, history, assignment, 4)
            except Problem:
                continue
            inv, debt, direction = F(1000), F(0), None
            ac = F(0)
            for voltage in combo:
                inv, debt, direction, step_ac = selection.fast_step(
                    inv, debt, direction, by_voltage[voltage]['power'], F(100))
                ac += step_ac
            if best_ac is None or ac > best_ac:
                best_ac, best_combo = ac, combo
        self.assertIsNotNone(best_ac)
        self.assertEqual(plan['chosen']['ac'], best_ac,
                         (plan['chosen']['path'], best_combo, best_ac))

    def test_fast_step_matches_authoritative_account(self):
        from pvshade.dispatch import account
        rng = random.Random(20261204)
        for _ in range(500):
            inv = F(rng.randint(0, 18000))
            debt = F(rng.choice([0, 0, 0, 250, 100, 37]))
            direction = rng.choice([None, 'charge', 'discharge'])
            power = F(rng.choice([48, 72, 120, 138]))
            target = rng.choice([0, 50, 100, 160])
            flow = account(1, target, power, inv, debt, direction)
            fast = selection.fast_step(inv, debt, direction, power, target)
            self.assertEqual((flow['inventory_end'], flow['debt_end'],
                             flow['direction'], flow['ac']), fast)


class TestCliEntries(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.directory / 'cli.db'

    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', '-m', 'pvshade', '--db', str(self.db), *args],
                              cwd=ROOT, text=True, capture_output=True, timeout=120)

    def write_request(self, name, payload):
        path = self.directory / name
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def test_cli_auto_narrative_inspect_and_audit(self):
        init = self.write_request('init.json', {'event_id': 'init', 'mode': 'dispatch',
                                               'inventory': '4829/5', 'quotas': ['R1']})
        done = self.cli('init', '--input', str(init))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        solve = self.write_request('solve.json', {'event_id': 'solve-1'})
        done = self.cli('circuit', 'solve', '--input', str(solve))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        point_id = json.loads(done.stdout)['point']['id']

        plan_warm = self.write_request('plan-warm.json',
                                        {'event_id': 'plan-warm', 'step': 'warm',
                                         'start': 0, 'end': 4, 'target': 0})
        self.assertEqual(self.cli('dispatch', 'plan', '--input', str(plan_warm)).returncode, 0)
        warm = self.write_request('warm.json', {'event_id': 'settle-warm', 'step': 'warm',
                                                  'point': point_id,
                                                  'schedule': [{'voltage': 36, 'end': 4}]})
        done = self.cli('dispatch', 'settle', '--input', str(warm))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)['fragments'][0]['inventory_end'], '1000')

        plan = self.write_request('plan-shift.json',
                                   {'event_id': 'plan-shift', 'step': 'shift',
                                    'start': 4, 'end': 14, 'target': 100})
        self.assertEqual(self.cli('dispatch', 'plan', '--input', str(plan)).returncode, 0)
        auto = self.write_request('auto.json', {'event_id': 'auto-1', 'step': 'shift',
                                                 'point': point_id, 'auto': True})
        done = self.cli('dispatch', 'settle', '--input', str(auto))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(receipt['total']['ac'], '1000')
        self.assertEqual(receipt['total']['inventory_end'], '11100/19')

        inspected = self.cli('dispatch', 'inspect', '--step', 'shift')
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        report = json.loads(inspected.stdout)
        fragment = report['steps'][0]['fragments'][0]
        self.assertEqual(fragment['selection']['mode'] if 'mode' in fragment['selection'] else
                         fragment['mode'], 'auto')
        self.assertEqual([g['voltage'] for g in fragment['gears']], [36])
        self.assertEqual(report['quota_status']['R1']['headroom'], 5)

        audited = self.cli('audit')
        self.assertEqual(audited.returncode, 0, audited.stdout + audited.stderr)
        self.assertEqual(json.loads(audited.stdout)['ok'], True)

    def test_cli_quota_rejection_exits_3(self):
        init = self.write_request('init.json', {'event_id': 'init', 'mode': 'dispatch',
                                               'inventory': '4829/5', 'quotas': ['R1']})
        self.assertEqual(self.cli('init', '--input', str(init)).returncode, 0)
        solve = self.write_request('solve.json', {'event_id': 'solve-1'})
        point_id = json.loads(self.cli('circuit', 'solve', '--input', str(solve)).stdout)['point']['id']
        plan = self.write_request('plan.json', {'event_id': 'plan-s', 'step': 's',
                                                 'start': 0, 'end': 1, 'target': 100})
        self.assertEqual(self.cli('dispatch', 'plan', '--input', str(plan)).returncode, 0)
        bad = self.write_request('bad.json', {'event_id': 'bad-1', 'step': 's',
                                               'point': point_id,
                                               'schedule': [{'voltage': 19, 'end': 1}]})
        done = self.cli('dispatch', 'settle', '--input', str(bad))
        self.assertEqual(done.returncode, 3)
        self.assertEqual(json.loads(done.stdout)['code'], 'voltage_out_of_range')


if __name__ == '__main__':
    unittest.main(verbosity=2)
