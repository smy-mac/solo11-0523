"""Buffer-assisted cold-start accounting on temporary SQLite ledgers.

Covers the reserve line, the minimum-assist house default (the requester supplies
only floors, never a gearbox), the original-step direction lock and replay via the
unchanged audit entry point. Legacy ledgers without a configured reserve line keep
their original accounting.
"""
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


class AssistLedger:
    """Build one linked, single-string ledger with the given opening inventory."""

    def __init__(self, inventory='1000', reserve='880'):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'ledger.db'
        self.db = connect(self.path)
        execute(self.db, 'init', {'event_id': 'init', 'mode': 'linked',
                                  'inventory': inventory, 'buffer_reserve': reserve})

    def open_r1(self, event='open-r1', expected_revision=1, time=0):
        # circuit.bypass takes the currently expected revision; a healthy opening
        # starts at revision 1 and the open receipt creates revision 2.
        execute(self.db, 'circuit.bypass',
                {'event_id': event, 'time': time, 'segment': 'R1',
                 'revision': expected_revision, 'state': 'open'})
        point = execute(self.db, 'circuit.solve', {'event_id': event + '-point'})['point']
        self.assertEqual(point['selected']['power'], 72)
        return point['id']

    def repair_r1(self, event='repair-r1'):
        # The open receipt left R1 at revision 2, so repair expects revision 2.
        execute(self.db, 'circuit.bypass',
                {'event_id': event, 'time': 0, 'segment': 'R1', 'revision': 2, 'state': 'healthy'})
        point = execute(self.db, 'circuit.solve', {'event_id': event + '-point'})['point']
        self.assertEqual(point['selected']['power'], 138)
        return point['id']

    def healthy_point(self, event='healthy-point'):
        point = execute(self.db, 'circuit.solve', {'event_id': event})['point']
        self.assertEqual(point['selected']['power'], 138)
        return point['id']

    def close(self):
        self.db.close()
        self.directory.cleanup()

    # re-exported for assertions inside helpers
    def assertEqual(self, a, b):
        assert a == b, (a, b)


class AssistStartupTests(unittest.TestCase):
    def setUp(self):
        self.ledgers = []

    def tearDown(self):
        for ledger in self.ledgers:
            ledger.close()

    def ledger(self, *args, **kwargs):
        ledger = AssistLedger(*args, **kwargs)
        self.ledgers.append(ledger)
        return ledger

    def assist_kwargs(self, cap, min_ac, min_inventory):
        return {'assist_cap': str(cap), 'min_ac': str(min_ac),
                'min_inventory': str(min_inventory)}

    # --- Scenario 1: two settled ledgers, then close and reopen -----------------

    def test_two_floors_select_different_minimal_assist_and_reopen(self):
        # Floor 480 forces the full cap; floor 450 needs only 28 W. Both answer the
        # same 53 W cap request because the house default is minimum assist.
        ledger_a = self.ledger()
        point_a = ledger_a.open_r1('open-a')
        execute(ledger_a.db, 'dispatch.plan',
                {'event_id': 'plan-a', 'step': 's1', 'start': 0, 'end': 10, 'target': '60'})
        result_a = execute(ledger_a.db, 'dispatch.settle',
                           {'event_id': 'set-a', 'step': 's1', 'point': point_a,
                            **self.assist_kwargs(53, 480, 850)})
        self._assert_assist(result_a, power='53', startup_withdrawal='265/2',
                            ordinary='0', ac='480', inventory='1735/2')
        frag_a = result_a['fragments'][0]
        self.assertEqual(frag_a['assist_startup'], '106')
        self.assertEqual(frag_a['startup'], '250')
        self.assertEqual(frag_a['direction'], 'discharge')

        ledger_b = self.ledger()
        point_b = ledger_b.open_r1('open-b')
        execute(ledger_b.db, 'dispatch.plan',
                {'event_id': 'plan-b', 'step': 's1', 'start': 0, 'end': 10, 'target': '60'})
        result_b = execute(ledger_b.db, 'dispatch.settle',
                           {'event_id': 'set-b', 'step': 's1', 'point': point_b,
                            **self.assist_kwargs(53, 450, 850)})
        self._assert_assist(result_b, power='28', startup_withdrawal='175/2',
                            ordinary='0', ac='450', inventory='1825/2')
        frag_b = result_b['fragments'][0]
        self.assertEqual(frag_b['assist_startup'], '70')

        # Close both ledgers through the original stop entry point (inverter goes cold).
        for ledger, name in ((ledger_a, 'a'), (ledger_b, 'b')):
            stopped = execute(ledger.db, 'dispatch.stop',
                              {'event_id': f'stop-{name}', 'time': 10, 'receipt': f'close-{name}'})
            self.assertEqual(stopped['inverter'], {'inventory': result_a['assist']['inventory_end']
                                                   if name == 'a' else result_b['assist']['inventory_end'],
                                                   'debt': '250', 'mode': 'cold'})

        # Reopen with the same 72 W point on [10, 40), target 160, no assist.
        reopen = (('a', ledger_a, '3629/2', '0', '1735/2'),
                  ('b', ledger_b, '9196/5', '65/2', '880'))
        for name, ledger, ac, ordinary, inventory in reopen:
            execute(ledger.db, 'dispatch.plan',
                    {'event_id': f'plan2-{name}', 'step': 's2', 'start': 10, 'end': 40, 'target': '160'})
            settled = execute(ledger.db, 'dispatch.settle',
                              {'event_id': f'set2-{name}', 'step': 's2',
                               'point': f'open-{name}-point'})
            self.assertEqual(settled['total']['ac'], ac)
            self.assertEqual(settled['fragments'][0]['withdrawal'], ordinary)
            self.assertEqual(settled['total']['inventory_end'], inventory)
            self.assertTrue(audit(ledger.db)['ok'])

    def _assert_assist(self, result, *, power, startup_withdrawal, ordinary, ac, inventory):
        self.assertTrue(result['ok'])
        summary = result['assist']
        self.assertEqual(summary['assist_power'], power)
        self.assertEqual(summary['startup_withdrawal'], startup_withdrawal)
        self.assertEqual(summary['ordinary_withdrawal'], ordinary)
        self.assertEqual(summary['ac'], ac)
        self.assertEqual(summary['inventory_end'], inventory)
        fragment = result['fragments'][0]
        self.assertEqual(fragment['assist_power'], power)
        self.assertEqual(fragment['assist_withdrawal'], startup_withdrawal)
        self.assertEqual(fragment['ordinary_withdrawal'], ordinary)

    # --- Scenario 2: reserve 900, refusal, repair and stale point ----------------

    def test_reserve_900_floor_450_succeeds_without_max_assist(self):
        ledger = self.ledger(reserve='900')
        point = ledger.open_r1()
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        result = execute(ledger.db, 'dispatch.settle',
                         {'event_id': 'settle-450', 'step': 's', 'point': point,
                          **self.assist_kwargs(53, 450, 900)})
        self.assertTrue(result['ok'])
        # Maximum assist would breach the 900 J line; the minimum-assist default
        # selects the smallest power that keeps the closing inventory at/above 900 J.
        self.assertNotEqual(result['assist']['assist_power'], '53')
        self.assertGreaterEqual(F(result['assist']['inventory_end']), 900)
        self.assertEqual(F(result['assist']['ac']), 450)
        self.assertTrue(audit(ledger.db)['ok'])

    def test_floor_470_refused_and_leaves_frontier_untouched(self):
        ledger = self.ledger(reserve='900')
        point = ledger.open_r1()
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        before = dispatch.inspect(ledger.db)
        refused = execute(ledger.db, 'dispatch.settle',
                          {'event_id': 'settle-470', 'step': 's', 'point': point,
                           **self.assist_kwargs(53, 470, 900)})
        self.assertEqual(refused['code'], 'assist_unavailable')
        # Even the full cap cannot hold the 900 J line, and PV-only startup falls
        # short of the AC floor (1175/3 J); the whole submission is rolled back.
        self.assertEqual(dispatch.inspect(ledger.db), before)
        self.assertEqual(state(ledger.db, 'frontier'), 0)
        flow, feasible = dispatch.assist_evaluate(
            10, 60, 72, 1000, 250, None, F(900),
            {'assist_cap': F(53), 'min_ac': F(470), 'min_inventory': F(900)})
        self.assertFalse(feasible)
        self.assertEqual(flow['inventory_end'], F(1735, 2))
        pv_only, _ = dispatch.assist_evaluate(
            10, 60, 72, 1000, 250, None, F(900),
            {'assist_cap': F(0), 'min_ac': F(0), 'min_inventory': F(0)})
        self.assertEqual(pv_only['ac'], F(1175, 3))

    def test_repair_allows_same_floors_and_old_point_is_stale(self):
        ledger = self.ledger(reserve='900')
        old_point = ledger.open_r1('open')
        repaired = ledger.repair_r1('repair')
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        # The repaired 138 W point clears the 470 J floor with zero assist.
        settled = execute(ledger.db, 'dispatch.settle',
                          {'event_id': 'repaired-ok', 'step': 's', 'point': repaired,
                           **self.assist_kwargs(53, 470, 900)})
        self.assertTrue(settled['ok'])
        self.assertEqual(settled['assist']['assist_power'], '0')

        # A separate open step still rejects the stale 72 W point after repair.
        stale_ledger = self.ledger(reserve='900')
        stale_old = stale_ledger.open_r1('open')
        stale_new = stale_ledger.repair_r1('repair')
        execute(stale_ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        rejected = execute(stale_ledger.db, 'dispatch.settle',
                           {'event_id': 'stale-assist', 'step': 's', 'point': stale_old,
                            **self.assist_kwargs(53, 470, 900)})
        self.assertEqual(rejected['code'], 'stale_point')
        plain = execute(stale_ledger.db, 'dispatch.settle',
                        {'event_id': 'stale-plain', 'step': 's', 'point': stale_old})
        self.assertEqual(plain['code'], 'stale_point')
        current = execute(stale_ledger.db, 'dispatch.settle',
                          {'event_id': 'current-ok', 'step': 's', 'point': stale_new,
                           **self.assist_kwargs(53, 470, 900)})
        self.assertTrue(current['ok'])
        self.assertTrue(audit(ledger.db)['ok'])
        self.assertTrue(audit(stale_ledger.db)['ok'])

    # --- Scenario 3: original step already locked to charge ---------------------

    def test_charge_lock_rejects_positive_assist_but_zero_assist_resumes(self):
        ledger = self.ledger()
        healthy = ledger.healthy_point()
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 30, 'target': '60'})
        prefix = execute(ledger.db, 'dispatch.settle',
                         {'event_id': 'prefix', 'step': 's', 'point': healthy,
                          'cut': 10, 'outage': 'first-cut'})
        self.assertEqual(prefix['step']['direction'], 'charge')
        charged = prefix['fragments'][0]['charge']

        opened = ledger.open_r1('open-at-break', expected_revision=1, time=10)
        before = dispatch.inspect(ledger.db)
        # A 450 J floor requires a positive assist discharge; the charge lock refuses
        # the whole resume, including the offline fragment attached to it.
        refused = execute(ledger.db, 'dispatch.resume',
                          {'event_id': 'locked-resume', 'step': 's', 'cursor': 10, 'time': 20,
                           'point': opened, **self.assist_kwargs(53, 450, 0)})
        self.assertEqual(refused['code'], 'direction_locked')
        self.assertEqual(dispatch.inspect(ledger.db), before)
        self.assertEqual(state(ledger.db, 'frontier'), 10)

        # New event, lower floors, zero assist: recovers, books the real outage and
        # preserves the original charged fragment.
        resumed = execute(ledger.db, 'dispatch.resume',
                          {'event_id': 'zero-resume', 'step': 's', 'cursor': 10, 'time': 20,
                           'point': opened, **self.assist_kwargs(0, 390, 0)})
        self.assertTrue(resumed['ok'])
        kinds = [(fragment['kind'], fragment['start'], fragment['end'])
                 for fragment in resumed['fragments']]
        self.assertEqual(kinds, [('powered', 0, 10), ('offline', 10, 20), ('powered', 20, 30)])
        self.assertEqual(resumed['fragments'][0]['charge'], charged)
        tail = resumed['fragments'][2]
        self.assertEqual(F(tail['ac']), F(1175, 3))
        self.assertEqual(F(tail['assist_power']), 0)
        # Re-sending the identical successful submission returns the original receipt.
        resent = execute(ledger.db, 'dispatch.resume',
                         {'event_id': 'zero-resume', 'step': 's', 'cursor': 10, 'time': 20,
                          'point': opened, **self.assist_kwargs(0, 390, 0)})
        self.assertEqual(resent, resumed)
        self.assertTrue(audit(ledger.db)['ok'])

    # --- Edge cases --------------------------------------------------------------

    def test_fractional_cap_partial_fields_and_short_slice(self):
        ledger = self.ledger()
        point = ledger.open_r1()
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        # A fractional cap is admissible; the minimum-assist default still picks 28 W.
        settled = execute(ledger.db, 'dispatch.settle',
                          {'event_id': 'fraction-cap', 'step': 's', 'point': point,
                           'assist_cap': '106/2', 'min_ac': '450', 'min_inventory': '850'})
        self.assertEqual(settled['assist']['assist_power'], '28')

        # Partial assist field groups are invalid input, not business refusals.
        execute(ledger.db, 'dispatch.plan',
                {'event_id': 'plan-2', 'step': 's2', 'start': 10, 'end': 20, 'target': '60'})
        partial = execute(ledger.db, 'dispatch.settle',
                          {'event_id': 'partial', 'step': 's2', 'point': point,
                           'assist_cap': '10', 'min_ac': '5'})
        self.assertEqual((partial['code'], partial['status']), ('invalid_input', 2))

        # A one-second powered slice cannot clear the startup debt, so no AC exists;
        # a positive AC floor is refused while zero floors accept pure PV accounting.
        short_ledger = self.ledger()
        short_point = short_ledger.open_r1('open-short')
        execute(short_ledger.db, 'dispatch.plan',
                {'event_id': 'plan', 'step': 's', 'start': 0, 'end': 10, 'target': '60'})
        refused = execute(short_ledger.db, 'dispatch.settle',
                          {'event_id': 'short-floor', 'step': 's', 'point': short_point,
                           'cut': 1, 'outage': 'o', **self.assist_kwargs(53, 10, 0)})
        self.assertEqual(refused['code'], 'assist_unavailable')
        accepted = execute(short_ledger.db, 'dispatch.settle',
                           {'event_id': 'short-zero', 'step': 's', 'point': short_point,
                            'cut': 1, 'outage': 'o', **self.assist_kwargs(53, 0, 0)})
        fragment = accepted['fragments'][0]
        self.assertEqual((fragment['assist_power'], fragment['ac'],
                          fragment['startup'], fragment['debt_end']), ('0', '0', '72', '178'))
        self.assertTrue(audit(ledger.db)['ok'])
        self.assertTrue(audit(short_ledger.db)['ok'])

    def test_legacy_ledger_without_reserve_keeps_original_accounting(self):
        # No buffer_reserve configured: the reserve line is zero and the legacy
        # demo settlement numbers are reproduced exactly.
        with closing(connect(':memory:')) as db:
            execute(db, 'init', {'event_id': 'init', 'inventory': '1000'})
            self.assertIsNone(state(db, 'buffer_reserve'))
            point = execute(db, 'circuit.solve', {'event_id': 'point'})['point']['id']
            execute(db, 'dispatch.plan',
                    {'event_id': 'plan', 'step': 'first', 'start': 0, 'end': 10, 'target': '160'})
            execute(db, 'dispatch.settle', {'event_id': 'first', 'step': 'first', 'point': point})
            execute(db, 'circuit.bypass',
                    {'event_id': 'open', 'time': 10, 'segment': 'R1', 'revision': 1, 'state': 'open'})
            opened = execute(db, 'circuit.solve', {'event_id': 'opened'})['point']['id']
            execute(db, 'dispatch.plan',
                    {'event_id': 'plan-2', 'step': 'reduced', 'start': 10, 'end': 20, 'target': '100'})
            result = execute(db, 'dispatch.settle',
                             {'event_id': 'reduced', 'step': 'reduced', 'point': opened})
            self.assertEqual((result['total']['ac'], result['total']['withdrawal'],
                              result['total']['discharge_loss']),
                             ('1000', '7900/19', '1580/19'))
            self.assertTrue(audit(db)['ok'])

    def test_cli_replay_entry_point_accepts_assist_request(self):
        ledger = self.ledger()
        point = ledger.open_r1('cli-open')
        request_path = self.ledger_request(ledger, {
            'event_id': 'cli-plan', 'step': 's1', 'start': 0, 'end': 10, 'target': '60'})
        self.cli(ledger, 'dispatch', 'plan', request_path)
        settle_path = self.ledger_request(ledger, {
            'event_id': 'cli-settle', 'step': 's1', 'point': 'cli-open-point',
            'assist_cap': '53', 'min_ac': '450', 'min_inventory': '850'})
        settle = self.cli(ledger, 'dispatch', 'settle', settle_path)
        self.assertEqual(settle.returncode, 0, settle.stdout + settle.stderr)
        self.assertEqual(json.loads(settle.stdout)['assist']['assist_power'], '28')
        replay = subprocess.run(
            [sys.executable or 'python3', '-B', '-m', 'pvshade', '--db', str(ledger.path), 'audit'],
            cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(json.loads(replay.stdout)['ok'], True)

    def ledger_request(self, ledger, payload):
        path = Path(ledger.directory.name) / 'request.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def cli(self, ledger, system, operation, request_path):
        command = [sys.executable or 'python3', '-B', '-m', 'pvshade', '--db', str(ledger.path),
                   system, operation]
        if request_path is not None:
            command += ['--input', str(request_path)]
        return subprocess.run(command, cwd=ROOT, text=True, capture_output=True)


if __name__ == '__main__':
    unittest.main()
