"""Deferred energy orders spanning a planned outage, exercised via normal reports and queries."""
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from pvshade import dispatch
from pvshade.store import audit, connect, execute, state

ROOT = Path(__file__).resolve().parents[1]


class DeferredOrderTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.db'
        self.db = self.enterContext(closing(connect(self.path)))

    def act(self, action, event_id, **args):
        return execute(self.db, action, {'event_id': event_id, **args})

    def open_linked(self):
        """Default east slot, default single string, 1000 J opening inventory, R1 open."""
        self.act('init', 'opening', inventory='1000')
        self.act('circuit.bypass', 'open-r1', time=0, segment='R1', revision=1, state='open')
        point = self.act('circuit.solve', 'point-open')['point']
        self.assertEqual(point['selected']['power'], 72)
        self.act('dispatch.plan', 'plan-pre', step='pre', start=0, end=5, target='342/5')
        settled = self.act('dispatch.settle', 'settle-pre', step='pre', point='point-open')
        self.assertEqual(settled['total']['ac'], '209/2')
        self.assertEqual(dispatch.inverter(self.db),
                         {'inventory': '1000', 'debt': '0', 'mode': 'running'})

    def order_args(self, **overrides):
        args = {'step': 'deferred', 'start': 5, 'cut': 15, 'resume': 17, 'end': 27,
                'minimum': 400, 'total': 1200, 'first_cap': 100, 'second_cap': 160, 'repair': 'R1'}
        return args | overrides

    def test_front_load_order_execution_and_followup(self):
        self.open_linked()
        receipt = self.act('dispatch.order', 'order-1', **self.order_args())
        self.assertTrue(receipt['ok'])
        self.assertEqual(receipt['order']['policy'], 'front_load')
        self.assertEqual(receipt['order']['setpoints'], {'first': '100', 'second': '2760/113'})
        self.assertEqual(receipt['order']['expected'], {'first': '1000', 'second': '200'})
        self.assertEqual(receipt['order']['power'], {'first': 72, 'second': 138})
        self.assertEqual(receipt, self.act('dispatch.order', 'order-1', **self.order_args()))
        # acceptance alone moves neither frontier nor inventory and publishes no point
        self.assertEqual(state(self.db, 'frontier'), 5)
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '1000')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points').fetchone()[0], 1)
        record = dispatch.step(self.db, 'deferred')
        self.assertEqual((record['target'], record['status']), ('100', 'planned'))
        settled = self.act('dispatch.settle', 'settle-deferred', step='deferred',
                           point='point-open', cut=15, outage='maintenance')
        self.assertEqual([part['ac'] for part in settled['fragments']], ['1000'])
        self.assertEqual((settled['step']['status'], settled['step']['cursor'],
                          settled['step']['direction']), ('paused', 15, 'discharge'))
        self.assertEqual(dispatch.inverter(self.db),
                         {'inventory': '11100/19', 'debt': '250', 'mode': 'cold'})
        self.act('circuit.bypass', 'repair-r1', time=15, segment='R1', revision=2, state='healthy')
        point = self.act('circuit.solve', 'point-fixed')['point']
        self.assertEqual(point['selected']['power'], 138)
        done = self.act('dispatch.resume', 'resume-deferred', step='deferred', cursor=15,
                        time=17, point='point-fixed')
        self.assertEqual([part['ac'] for part in done['fragments']], ['1000', '0', '200'])
        self.assertEqual(done['total']['ac'], '1200')
        self.assertEqual(done['step']['status'], 'settled')
        self.assertEqual(dispatch.inverter(self.db),
                         {'inventory': '11100/19', 'debt': '0', 'mode': 'running'})
        self.assertEqual(done, self.act('dispatch.resume', 'resume-deferred', step='deferred',
                                        cursor=15, time=17, point='point-fixed'))
        # reopen the ledger: still hot, the 138 W point stays current
        with closing(connect(self.path)) as reopened:
            self.assertEqual(dispatch.inverter(reopened)['mode'], 'running')
            current = execute(reopened, 'circuit.solve', {'event_id': 'reverify'})['point']
            self.assertEqual(current['id'], 'point-fixed')
            execute(reopened, 'dispatch.plan', {'event_id': 'plan-follow', 'step': 'follow',
                                                'start': 27, 'end': 47, 'target': 160})
            follow = execute(reopened, 'dispatch.settle', {'event_id': 'settle-follow',
                                                           'step': 'follow', 'point': 'point-fixed'})
            self.assertEqual(follow['total']['ac'], '3066')
            self.assertTrue(audit(reopened)['ok'])

    def test_overcommitted_order_rejected_without_side_effects(self):
        self.open_linked()
        denied = self.act('dispatch.order', 'order-2', **self.order_args(first_cap=55, total=1650))
        self.assertEqual((denied['status'], denied['code']), (3, 'order_infeasible'))
        self.assertEqual(denied['detail'], {'remainder': '1100', 'deliverable': '2147/2'})
        self.assertEqual(denied, self.act('dispatch.order', 'order-2',
                                          **self.order_args(first_cap=55, total=1650)))
        self.assertEqual(state(self.db, 'frontier'), 5)
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '1000')
        self.assertIsNone(self.db.execute("SELECT data FROM steps WHERE id='deferred'").fetchone())
        # the cross-outage direction lock is what sinks this order: the first window charges,
        # so the tail may not discharge; scored as a fresh step it would wrongly suffice
        carried = dispatch.account(10, 160, 138, '21412/19', 250, 'charge')
        self.assertEqual(carried['ac'], F(2147, 2))
        reset = dispatch.account(10, 160, 138, '21412/19', 250, None)
        self.assertGreaterEqual(reset['ac'], F(1100))
        self.assertTrue(audit(self.db)['ok'])

    def test_resume_revalidated_with_current_point_after_reopen(self):
        self.open_linked()
        receipt = self.act('dispatch.order', 'order-3', **self.order_args(first_cap=55))
        self.assertEqual(receipt['order']['setpoints'], {'first': '55', 'second': '8970/113'})
        self.assertEqual(receipt['order']['expected'], {'first': '550', 'second': '650'})
        settled = self.act('dispatch.settle', 'settle-deferred', step='deferred',
                           point='point-open', cut=15, outage='maintenance')
        self.assertEqual([part['ac'] for part in settled['fragments']], ['550'])
        self.assertEqual(settled['step']['direction'], 'charge')
        self.assertEqual(dispatch.inverter(self.db),
                         {'inventory': '21412/19', 'debt': '250', 'mode': 'cold'})
        # close and reopen; report the 17 s restoration while R1 is still open
        with closing(connect(self.path)) as reopened:
            denied = execute(reopened, 'dispatch.resume',
                             {'event_id': 'resume-early', 'step': 'deferred', 'cursor': 15,
                              'time': 17, 'point': 'point-open'})
            self.assertEqual((denied['status'], denied['code']), (3, 'order_infeasible'))
            self.assertEqual(denied['detail'], {'remainder': '650', 'deliverable': '893/2'})
            # delivered energy, inventory, direction and the 15 s cursor survive;
            # the outage fragment is not recorded early
            self.assertEqual(state(reopened, 'frontier'), 15)
            self.assertEqual(dispatch.inverter(reopened)['inventory'], '21412/19')
            record = dispatch.step(reopened, 'deferred')
            self.assertEqual((record['cursor'], record['direction'], record['status']),
                             (15, 'charge', 'paused'))
            fragments = dispatch.inspect(reopened, 'deferred')['steps'][0]['fragments']
            self.assertEqual([(part['start'], part['end']) for part in fragments], [(5, 15)])
            # formal repair at the breakpoint, re-solve, then report 17 s with a new event id
            execute(reopened, 'circuit.bypass',
                    {'event_id': 'repair-r1', 'time': 15, 'segment': 'R1',
                     'revision': 2, 'state': 'healthy'})
            point = execute(reopened, 'circuit.solve', {'event_id': 'point-fixed'})['point']
            self.assertEqual(point['selected']['power'], 138)
            done = execute(reopened, 'dispatch.resume',
                           {'event_id': 'resume-final', 'step': 'deferred', 'cursor': 15,
                            'time': 17, 'point': 'point-fixed'})
            self.assertEqual([part['ac'] for part in done['fragments']], ['550', '0', '650'])
            self.assertEqual(done['fragments'][1]['kind'], 'offline')
            self.assertEqual(done['fragments'][1]['outage'], 'maintenance')
            self.assertEqual(done['total']['ac'], '1200')
            self.assertEqual(done['step']['status'], 'settled')
            self.assertEqual(dispatch.inverter(reopened)['inventory'], '29035/19')
            replay = execute(reopened, 'dispatch.resume',
                             {'event_id': 'resume-final', 'step': 'deferred', 'cursor': 15,
                              'time': 17, 'point': 'point-fixed'})
            self.assertEqual(replay, done)
            self.assertTrue(audit(reopened)['ok'])
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '29035/19')

    def test_order_without_repair_expectation(self):
        self.open_linked()
        args = self.order_args()
        del args['repair']
        receipt = self.act('dispatch.order', 'order-4', **args)
        self.assertTrue(receipt['ok'])
        self.assertEqual(receipt['order']['power'], {'first': 72, 'second': 72})
        self.assertEqual(receipt['order']['setpoints'], {'first': '100', 'second': '1440/47'})
        self.assertEqual(receipt['order']['expected'], {'first': '1000', 'second': '200'})
        self.assertTrue(audit(self.db)['ok'])

    def test_order_request_validation(self):
        self.open_linked()
        base = self.order_args()

        def place(event_id, **overrides):
            return self.act('dispatch.order', event_id, **{**base, **overrides})

        bad = place('bad-minimum', minimum=1300)
        self.assertEqual((bad['status'], bad['code']), (2, 'invalid_input'))
        bad = place('bad-shape', resume=15)
        self.assertEqual((bad['status'], bad['code']), (2, 'invalid_input'))
        bad = place('bad-repair', repair='R2')
        self.assertEqual((bad['status'], bad['code']), (2, 'invalid_input'))
        bad = place('bad-segment', repair='F1')
        self.assertEqual((bad['status'], bad['code']), (2, 'not_found'))
        self.assertTrue(place('order-5')['ok'])
        self.assertEqual(place('order-6')['code'], 'step_exists')
        offline = self.act('dispatch.offline', 'offline-1', step='deferred', outage='maintenance')
        self.assertEqual(offline['code'], 'order_offline')
        no_cut = self.act('dispatch.settle', 'settle-no-cut', step='deferred', point='point-open')
        self.assertEqual(no_cut['code'], 'invalid_cut')
        wrong_cut = self.act('dispatch.settle', 'settle-wrong-cut', step='deferred',
                             point='point-open', cut=14, outage='maintenance')
        self.assertEqual(wrong_cut['code'], 'invalid_cut')
        settled = self.act('dispatch.settle', 'settle-deferred', step='deferred',
                           point='point-open', cut=15, outage='maintenance')
        self.assertTrue(settled['ok'])
        with_target = self.act('dispatch.resume', 'resume-target', step='deferred', cursor=15,
                               time=17, point='point-open', target=100)
        self.assertEqual(with_target['code'], 'target_changed')
        with_cut = self.act('dispatch.resume', 'resume-cut', step='deferred', cursor=15,
                            time=17, point='point-open', cut=20, outage='again')
        self.assertEqual(with_cut['code'], 'invalid_cut')
        wrong_time = self.act('dispatch.resume', 'resume-time', step='deferred', cursor=15,
                              time=18, point='point-open')
        self.assertEqual(wrong_time['code'], 'invalid_resume_time')
        self.assertEqual(state(self.db, 'frontier'), 15)
        self.assertTrue(audit(self.db)['ok'])


class DeferredOrderCliTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.db'

    def cli(self, *args):
        python = sys.executable or str(Path(sys.base_prefix) / 'bin' / 'python3')
        return subprocess.run([python, '-B', '-m', 'pvshade', '--db', str(self.path), *args],
                              cwd=ROOT, text=True, capture_output=True)

    def request(self, system, action, **data):
        path = self.path.with_name('request.json')
        path.write_text(json.dumps(data), encoding='utf-8')
        return self.cli(system, action, '--input', str(path))

    def test_order_acceptance_rejection_and_inspection(self):
        opening = self.path.with_name('opening.json')
        opening.write_text(json.dumps({'event_id': 'opening', 'inventory': '1000'}),
                           encoding='utf-8')
        self.assertEqual(self.cli('init', '--input', str(opening)).returncode, 0)
        self.assertEqual(self.request('circuit', 'bypass', event_id='open-r1', time=0,
                                      segment='R1', revision=1, state='open').returncode, 0)
        self.assertEqual(self.request('circuit', 'solve', event_id='point-open').returncode, 0)
        self.assertEqual(self.request('dispatch', 'plan', event_id='plan-pre', step='pre',
                                      start=0, end=5, target='342/5').returncode, 0)
        self.assertEqual(self.request('dispatch', 'settle', event_id='settle-pre', step='pre',
                                      point='point-open').returncode, 0)
        accepted = self.request('dispatch', 'order', event_id='order-1', step='deferred', start=5,
                                cut=15, resume=17, end=27, minimum=400, total=1200,
                                first_cap=100, second_cap=160, repair='R1')
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        receipt = json.loads(accepted.stdout)
        self.assertEqual(receipt['order']['policy'], 'front_load')
        self.assertEqual(receipt['order']['setpoints']['first'], '100')
        self.assertEqual(receipt['order']['expected'], {'first': '1000', 'second': '200'})
        denied = self.request('dispatch', 'order', event_id='order-2', step='other', start=5,
                              cut=15, resume=17, end=27, minimum=400, total=1650,
                              first_cap=55, second_cap=160, repair='R1')
        self.assertEqual(denied.returncode, 3)
        self.assertEqual(json.loads(denied.stdout)['code'], 'order_infeasible')
        inspected = self.cli('dispatch', 'inspect', '--step', 'deferred')
        self.assertEqual(inspected.returncode, 0, inspected.stdout)
        report = json.loads(inspected.stdout)
        self.assertEqual(report['steps'][0]['step']['order']['policy'], 'front_load')
        self.assertEqual(report['steps'][0]['step']['order']['setpoints']['first'], '100')
        self.assertEqual([event['event_id'] for event in report['rejections']], ['order-2'])
        self.assertEqual(self.cli('audit').returncode, 0)
