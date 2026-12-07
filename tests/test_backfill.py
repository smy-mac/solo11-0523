"""Offline backfill reconciliation tests on temporary SQLite ledgers.

These rebuild both handover situations from the report/query entry points:
the interleaved open/solve/settle/repair package and the pair of conflicting
1000 J receipts. Every ledger lives in a temporary file and is audited.
"""
import copy
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from pvshade import backfill, circuit, dispatch
from pvshade.store import (Problem, apply_event, audit, connect, dump, execute,
                           state)

POWER_FIRST = 'power_first'
TRACE_FIRST = 'trace_first'
HEALTHY_RECEIPT = {'ac': '1000', 'charge': '6220/19', 'withdrawal': '0',
                   'inventory_end': '24598/19', 'direction': 'charge'}
OPEN_RECEIPT = {'ac': '1000', 'charge': '0', 'withdrawal': '7900/19',
                'inventory_end': '11100/19', 'direction': 'discharge'}


class BackfillTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.db'
        self.db = connect(self.path)
        # Default east slot, single string, 1000 J opening inventory.
        execute(self.db, 'init', {'event_id': 'init', 'mode': 'dispatch', 'inventory': '1000'})
        execute(self.db, 'circuit.solve', {'event_id': 'healthy'})
        # [0,5) settled at the 1311/10 W point keeps inventory at 1000 and warms
        # the inverter, matching the shared handoff position in the brief.
        execute(self.db, 'dispatch.plan',
                {'event_id': 'plan-1', 'step': 's1', 'start': 0, 'end': 5, 'target': '1311/10'})
        execute(self.db, 'dispatch.settle', {'event_id': 'set-1', 'step': 's1', 'point': 'healthy'})
        # Pending business step [5,15) at 100 W, built through the original entry.
        execute(self.db, 'dispatch.plan',
                {'event_id': 'plan-2', 'step': 's2', 'start': 5, 'end': 15, 'target': '100'})
        self.anchor = self.db.execute('SELECT MAX(seq) FROM events').fetchone()[0]
        self.healthy_sig = circuit.point(self.db, 'healthy')['signature']
        self.open_sig = copy.deepcopy(self.healthy_sig)
        self.open_sig['bypass']['R1'] = 2
        self.assertEqual(dispatch.inverter(self.db),
                         {'inventory': '1000', 'debt': '0', 'mode': 'running'})

    def healthy_settle(self, recorder='A', order=1, point='local-healthy',
                       signature=None, event_id='rcpt-healthy'):
        return {'recorder': recorder, 'order': order, 'type': 'settle', 'event_id': event_id,
                'step': 's2', 'point': point, 'signature': signature or self.healthy_sig,
                'start': 5, 'end': 15, 'receipt': dict(HEALTHY_RECEIPT)}

    def open_chain(self, recorder='B'):
        return [
            {'recorder': recorder, 'order': 1, 'type': 'bypass', 'event_id': f'{recorder}-open',
             'time': 5, 'segment': 'R1', 'revision': 1, 'state': 'open'},
            {'recorder': recorder, 'order': 2, 'type': 'solve', 'event_id': f'{recorder}-solve',
             'point': 'local-open', 'signature': self.open_sig, 'power': 72, 'voltage': 36},
            {'recorder': recorder, 'order': 3, 'type': 'settle', 'event_id': f'{recorder}-set',
             'step': 's2', 'point': 'local-open', 'signature': self.open_sig,
             'start': 5, 'end': 15, 'receipt': dict(OPEN_RECEIPT)}]

    def conflicting_package(self):
        return {'anchor': self.anchor, 'recorders': ['A', 'B'],
                'entries': [self.healthy_settle(), *self.open_chain()]}

    # ------------------------------------------------------------ scenario 1

    def test_interleaved_recorders_keep_all_four_actions(self):
        # R1 registers equipment (open then repair); R2 solves and delivers.
        # Replaying R1 to the end fails because at second 15 the step is not
        # settled; accepting only the immediately feasible actions would drop
        # the repair. Reconciliation must reorder across recorders.
        entries = [
            {'recorder': 'R1', 'order': 1, 'type': 'bypass', 'event_id': 'r1-open',
             'time': 5, 'segment': 'R1', 'revision': 1, 'state': 'open'},
            {'recorder': 'R1', 'order': 2, 'type': 'bypass', 'event_id': 'r1-fix',
             'time': 15, 'segment': 'R1', 'revision': 2, 'state': 'healthy'},
            {'recorder': 'R2', 'order': 1, 'type': 'solve', 'event_id': 'r2-solve',
             'point': 'openpt', 'signature': self.open_sig, 'power': 72, 'voltage': 36},
            {'recorder': 'R2', 'order': 2, 'type': 'settle', 'event_id': 'r2-set',
             'step': 's2', 'point': 'openpt', 'signature': self.open_sig,
             'start': 5, 'end': 15, 'receipt': dict(OPEN_RECEIPT)}]
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['R1', 'R2'], 'entries': entries})
        self.assertEqual(
            [(item['recorder'], item['type']) for item in plan['accepted']],
            [('R1', 'bypass'), ('R2', 'solve'), ('R2', 'settle'), ('R1', 'bypass')])
        self.assertEqual(plan['shelved'], [])

        result = execute(self.db, 'backfill.confirm', {'event_id': 'cfm-1', 'plan': plan})
        self.assertTrue(result['ok'])
        # R1 ends repaired and the open point actually settles s2.
        latest = circuit.bypass_revision(self.db, 'R1')
        self.assertEqual((latest['state'], latest['revision']), ('healthy', 3))
        step = dispatch.step(self.db, 's2')
        self.assertEqual((step['status'], step['cursor']), ('settled', 15))
        solve_event = next(item['event_id'] for item in result['posted'] if item['type'] == 'solve')
        fragment = dispatch.inspect(self.db, 's2')['steps'][0]['fragments'][-1]
        self.assertEqual(fragment['point'], solve_event)
        self.assertEqual(fragment['power'], 72)
        self.assertEqual(state(self.db, 'frontier'), 15)
        self.assertTrue(audit(self.db)['ok'])

    # ------------------------------------------------------------ scenario 2

    def test_power_first_default_keeps_healthy_delivery(self):
        plan = backfill.review(self.db, dict(self.conflicting_package(), policy=POWER_FIRST))
        self.assertEqual([(i['recorder'], i['type']) for i in plan['accepted']],
                         [('A', 'settle')])
        self.assertEqual(len(plan['shelved']), 3)
        result = execute(self.db, 'backfill.confirm', {'event_id': 'cfm-a', 'plan': plan})
        self.assertTrue(result['ok'])
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '24598/19')
        # The fragment uses the actual posted main-ledger point, not the local name.
        fragment = dispatch.inspect(self.db, 's2')['steps'][0]['fragments'][-1]
        self.assertEqual(fragment['point'], 'healthy')
        self.assertEqual(circuit.bypass_revision(self.db, 'R1')['state'], 'healthy')
        self._reopen_and_settle_next('4800', repair=False)

    def test_trace_first_keeps_named_bypass_chain(self):
        plan = backfill.review(self.db, dict(self.conflicting_package(), policy=TRACE_FIRST))
        self.assertEqual([(i['recorder'], i['type']) for i in plan['accepted']],
                         [('B', 'bypass'), ('B', 'solve'), ('B', 'settle')])
        self.assertEqual([(i['recorder'], i['type']) for i in plan['shelved']],
                         [('A', 'settle')])
        result = execute(self.db, 'backfill.confirm', {'event_id': 'cfm-b', 'plan': plan})
        self.assertTrue(result['ok'])
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '11100/19')
        self.assertEqual(circuit.bypass_revision(self.db, 'R1')['state'], 'open')
        open_point = next(p for p in circuit.inspect(self.db)['points']
                          if p['signature'] == self.open_sig)
        self.assertEqual(open_point['selected']['power'], 72)
        self._reopen_and_settle_next('4377', repair=True)

    def _reopen_and_settle_next(self, expected_ac, repair):
        self.db.close()
        with closing(connect(self.path)) as reopened:
            self.assertTrue(audit(reopened)['ok'])
            if repair:
                fixed = execute(reopened, 'circuit.bypass',
                                {'event_id': 'repair-15', 'time': 15, 'segment': 'R1',
                                 'revision': 2, 'state': 'healthy'})
                self.assertEqual(fixed['bypass']['state'], 'healthy')
            current = execute(reopened, 'circuit.solve', {'event_id': 'current-point'})['point']
            self.assertEqual(current['selected']['power'], 138)
            execute(reopened, 'dispatch.plan',
                    {'event_id': 'plan-3', 'step': 's3', 'start': 15, 'end': 45, 'target': '160'})
            settled = execute(reopened, 'dispatch.settle',
                              {'event_id': 'set-3', 'step': 's3', 'point': current['id']})
            self.assertEqual(settled['total']['ac'], expected_ac)
            # Already-settled pre-handoff fragment stays queryable at its value.
            first = dispatch.inspect(reopened, 's1')['steps'][0]['fragments'][0]
            self.assertEqual(first['ac'], '418')
        self.db = connect(self.path)

    # ------------------------------------------------------------- semantics

    def test_review_never_writes_and_recomputes_values(self):
        before = self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        for policy in (POWER_FIRST, TRACE_FIRST):
            backfill.review(self.db, dict(self.conflicting_package(), policy=policy))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], before)

    def test_stale_confirmation_after_new_business_write(self):
        plan = backfill.review(self.db, dict(self.conflicting_package(), policy=POWER_FIRST))
        # Settle the pending step through the original entry before confirming.
        execute(self.db, 'dispatch.settle',
                {'event_id': 'other-write', 'step': 's2', 'point': 'healthy'})
        rejected = execute(self.db, 'backfill.confirm', {'event_id': 'late', 'plan': plan})
        self.assertEqual(rejected['code'], 'stale_backfill')

    def test_confirmation_is_idempotent_and_tamper_resistant(self):
        plan = backfill.review(self.db, dict(self.conflicting_package(), policy=POWER_FIRST))
        first = execute(self.db, 'backfill.confirm', {'event_id': 'same', 'plan': plan})
        self.assertTrue(first['ok'])
        tip = self.db.execute('SELECT MAX(seq) FROM events').fetchone()[0]
        again = execute(self.db, 'backfill.confirm', {'event_id': 'same', 'plan': plan})
        self.assertEqual(again['confirm_event'], 'same')
        self.assertEqual(self.db.execute('SELECT MAX(seq) FROM events').fetchone()[0], tip)
        with self.assertRaisesRegex(Problem, 'event_conflict'):
            execute(self.db, 'backfill.confirm',
                    {'event_id': 'same', 'plan': {**plan, 'anchor': 0}})
        self.assertTrue(audit(self.db)['ok'])

    def test_equal_power_with_different_signature_cannot_merge(self):
        forged = copy.deepcopy(self.healthy_sig)
        forged['light'] = 999  # same 138 W shape would be claimed, different signature
        entry = self.healthy_settle(recorder='X', point='ghost', signature=forged,
                                    event_id='forged')
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['X'], 'entries': [entry]})
        self.assertEqual(plan['accepted'], [])
        self.assertEqual(plan['shelved'][0]['reason'], 'backfill_receipt')

    def test_same_signature_different_local_name_merges_to_real_point(self):
        entry = self.healthy_settle(recorder='X', point='different-local-name',
                                    event_id='aliased')
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['X'], 'entries': [entry]})
        self.assertEqual(len(plan['accepted']), 1)
        result = execute(self.db, 'backfill.confirm', {'event_id': 'cfm-alias', 'plan': plan})
        self.assertTrue(result['ok'])
        fragment = dispatch.inspect(self.db, 's2')['steps'][0]['fragments'][-1]
        self.assertEqual(fragment['point'], 'healthy')

    def test_recorder_internal_order_is_preserved(self):
        # The settle has a smaller order than the solve it depends on, so it is
        # encountered first with no established point. A single recorder cannot
        # skip ahead to the solve and come back: the failed settle ends that
        # recorder's feasible prefix, and the later solve is only a conflicting
        # choice rather than part of the postable chain.
        chain = self.open_chain()
        chain[1]['order'] = 3  # solve moved after the settle in this recorder
        chain[2]['order'] = 2
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['B'], 'entries': chain})
        self.assertEqual([(i['order'], i['type']) for i in plan['accepted']],
                         [(1, 'bypass')])
        shelved = {i['order']: i['reason'] for i in plan['shelved']}
        self.assertEqual(shelved[2], 'backfill_receipt')
        self.assertEqual(shelved[3], 'conflicting_choice')

    def test_invalid_package_is_rejected(self):
        for bad in ({'anchor': self.anchor, 'recorders': ['A'], 'entries': []},
                    {'anchor': self.anchor,
                     'recorders': ['A'],
                     'entries': [{'type': 'settle', 'recorder': 'A', 'order': 1,
                                  'event_id': 'x', 'step': 's2', 'point': 'p',
                                  'signature': self.healthy_sig, 'start': 5, 'end': 15,
                                  'receipt': dict(HEALTHY_RECEIPT, direction='sideways')}]},
                    {'anchor': self.anchor, 'recorders': ['A'],
                     'entries': [self.healthy_settle(event_id='dup'),
                                 self.healthy_settle(order=2, event_id='dup')]}):
            with self.assertRaisesRegex(Problem, 'invalid_input'):
                backfill.review(self.db, bad)

    def test_sandbox_settlement_reproduces_dispatch_accounting(self):
        # The receipt values must be recomputed from the point, inventory and
        # startup debt, not trusted. Tamper one field and expect rejection.
        entry = self.healthy_settle()
        entry['receipt']['ac'] = '999'
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['A'], 'entries': [entry]})
        self.assertEqual(plan['accepted'], [])
        self.assertEqual(plan['shelved'][0]['detail']['field'], 'ac')

    def test_all_conflicting_package_posts_nothing(self):
        forged = copy.deepcopy(self.healthy_sig)
        forged['light'] = 999
        entry = self.healthy_settle(recorder='X', point='ghost', signature=forged,
                                    event_id='forged')
        plan = backfill.review(
            self.db, {'anchor': self.anchor, 'recorders': ['X'], 'entries': [entry]})
        self.assertEqual(plan['accepted'], [])
        # Confirming an empty plan is a valid no-op transaction that records
        # the decision and leaves every business entity untouched.
        tip_before = self.db.execute('SELECT MAX(seq) FROM events').fetchone()[0]
        result = execute(self.db, 'backfill.confirm', {'event_id': 'empty-cfm', 'plan': plan})
        self.assertTrue(result['ok'])
        self.assertEqual(result['posted'], [])
        self.assertEqual(dispatch.inverter(self.db)['inventory'], '1000')
        self.assertTrue(audit(self.db)['ok'])


if __name__ == '__main__':
    unittest.main()
