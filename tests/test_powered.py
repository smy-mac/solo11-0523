"""Unit tests for the optional powered verification (带电核定) in tracker.py.

Every case runs on a temporary SQLite ledger through the same offline entries
the CLI uses (store.execute + fixtures.Exercise). The numerical fixtures are
the handover cases from the task: linked site, zero opening inventory, both
rows wired as healthy three-segment strings, east slot.
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pvshade import dispatch, fixtures, tracker
from pvshade.store import audit, connect, execute

ROOT = Path(__file__).resolve().parents[1]
DUAL = fixtures.DUAL  # {'S1': [R1,R2,R3], 'S2': [F1,F2,F3]}


class PoweredVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'powered.db'
        self.db = connect(self.path)
        self.addCleanup(self._close_db)
        self.ex = fixtures.Exercise(self.db)

    def _close_db(self):
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    def run_action(self, action, event_id, expect=None, **args):
        return self.ex.run(action, event_id, expect=expect, **args)

    def cli(self, *args):
        python = sys.executable or str(Path(sys.base_prefix) / 'bin' / 'python3')
        return subprocess.run([python, '-B', '-m', 'pvshade', '--db', str(self.path), *args],
                              cwd=ROOT, text=True, capture_output=True)

    def write_request(self, name, payload):
        path = self.path.with_name(name)
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    # -- site construction -------------------------------------------------

    def open_linked_site(self, inventory='0'):
        self.ex.run('init', 'opening', mode='linked', strings=DUAL, inventory=inventory)

    def rear_to_25_by_ordinary_move(self):
        """East slot; init has R=0, so walk R to 25 through ordinary entries."""
        self.run_action('tracker.plan', 'r-plan-25', time=0, row='R', move='r-to-25', target=25)
        self.run_action('tracker.begin', 'r-begin-25', time=0, move='r-to-25')
        self.run_action('tracker.receipt', 'r-receipt-25', time=0, move='r-to-25',
                        outcome='arrived', angle=25)

    def reopen_ledger(self):
        """Close the connection and reopen the persisted ledger, as on shift."""
        self.db.close()
        self.db = connect(self.path)
        self.ex = fixtures.Exercise(self.db)
        return self.db

    def posture(self, report, f_angle, r_angle):
        return next(p for p in report['postures']
                    if p['angles'] == {'F': f_angle, 'R': r_angle})

    # -- the easy-to-mis-release case -------------------------------------

    def test_single_start_trap_is_rejected_on_jam_angle(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        light_before = self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0]
        points_before = self.db.execute('SELECT COUNT(*) FROM points').fetchone()[0]

        rejected = self.run_action(
            'tracker.verify', 'verify-one', 'powered_infeasible',
            time=0, plan='pv-one', target_f=0, target_r=25, starts=1, min_power=216)

        detail = rejected['detail']
        self.assertEqual(detail['slot'], 'east')
        self.assertEqual(detail['origin'], {'F': -25, 'R': 25})
        self.assertEqual(detail['goal'], {'F': 0, 'R': 25})

        # The scheduled points alone pass (288 start, exactly 216 arrival),
        # but the reportable front jam at 25 -> both rows 25 -> 144 W fails.
        trap = None
        for route in detail['routes']:
            for step in route['steps']:
                for posture in step['certificate']['postures']:
                    if posture['angles'] == {'F': 25, 'R': 25}:
                        trap = posture
        self.assertIsNotNone(trap)
        self.assertEqual((trap['role'], trap['voltage'], trap['power'], trap['ok']),
                         ('jam', 36, 144, False))
        start = self.posture(detail['routes'][0]['steps'][0]['certificate'], -25, 25)
        arrival = self.posture(detail['routes'][0]['steps'][0]['certificate'], 0, 25)
        self.assertEqual((start['power'], start['ok']), (288, True))
        self.assertEqual((arrival['power'], arrival['ok']), (216, True))

        # A refused application signs no plan and the trial writes neither
        # observed light nor a settle-usable point.
        self.assertEqual(tracker.inspect(self.db)['powered_plans'], [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0],
                         light_before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points').fetchone()[0],
                         points_before)

        # Same request / event id returns the original business rejection.
        payload = {'event_id': 'verify-one', 'time': 0, 'plan': 'pv-one',
                   'target_f': 0, 'target_r': 25, 'starts': 1, 'min_power': 216}
        self.assertEqual(execute(self.db, 'tracker.verify', payload), rejected)
        self.assertTrue(audit(self.db)['ok'])

    def test_alias_action_and_alias_fields_are_accepted(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        payload = {'event_id': 'verify-alias', 'time': 0, 'plan': 'pv-alias',
                   'targets': {'F': 0, 'R': 25}, 'max_starts': 1, 'power_floor': 216}
        rejected = execute(self.db, 'tracker.powered_plan', payload)
        self.assertEqual((rejected['ok'], rejected['code'], rejected['status']),
                         (False, 'powered_infeasible', 3))
        self.assertTrue(audit(self.db)['ok'])

    # -- the two qualified routes and the visible default tradeoff ---------

    def test_three_start_application_lists_both_routes_and_defaults_to_fewer_starts(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        light_before = self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0]
        points_before = self.db.execute('SELECT COUNT(*) FROM points').fetchone()[0]

        result = self.run_action(
            'tracker.verify', 'verify-three', time=0, plan='pv-three',
            target_f=0, target_r=-25, starts=3, min_power=216)
        self.assertTrue(result['ok'])
        routes = {rt['id']: rt for rt in result['routes']}
        certified = [rt for rt in result['routes'] if rt['certified']]

        def sequence(route):
            return [(step['row'], step['from'], step['to'], step['neighbor_angle'])
                    for step in route['steps']]

        # Route A: rear direct 25 -> -25, then front -25 -> 0 (2 starts).
        few = next(rt for rt in certified
                   if rt['starts_used'] == 2 and rt['front_stuck_power'] == 216)
        self.assertEqual(sequence(few),
                         [('R', 25, -25, -25), ('F', -25, 0, -25)])
        # Route B: rear 25 -> 0, front -25 -> 0, rear 0 -> -25 (3 starts);
        # the front starts while R sits at 0, so its 25-degree jam keeps 288 W.
        margin = next(rt for rt in certified
                      if rt['starts_used'] == 3 and rt['front_stuck_power'] == 288)
        self.assertEqual(sequence(margin),
                         [('R', 25, 0, -25), ('F', -25, 0, 0), ('R', 0, -25, 0)])
        # The order that moves the front while R is still at 25 is the trap
        # and is not certified.
        self.assertTrue(any(not rt['certified'] and rt['front_stuck_power'] == 144
                            for rt in result['routes']))

        # Default handling saves one motor start; the receipt exposes the
        # margin alternative instead of forcing a second calculation mode.
        self.assertEqual(result['recommended']['route_id'], few['id'])
        self.assertEqual(result['recommended']['policy'], 'fewer_starts')
        self.assertEqual(result['recommended']['moves'], ['pv-three#0', 'pv-three#1'])
        plan = result['powered_plan']
        self.assertEqual(plan['status'], 'active')
        self.assertEqual([step['move'] for step in plan['steps']],
                         ['pv-three#0', 'pv-three#1'])
        statement = plan['tradeoff']['statement']
        self.assertIn('2 次开工', statement)
        self.assertIn('216 W', statement)
        self.assertIn('3 次开工', statement)
        self.assertIn('288 W', statement)
        self.assertEqual(plan['tradeoff']['margin_route'], margin['id'])

        # The signed default order is materialized as ordinary move records.
        moves = {m['id']: m for m in tracker.inspect(self.db)['moves']}
        self.assertEqual((moves['pv-three#0']['row'], moves['pv-three#0']['target']),
                         ('R', -25))
        self.assertEqual((moves['pv-three#1']['row'], moves['pv-three#1']['target']),
                         ('F', 0))
        self.assertEqual(moves['pv-three#1']['powered'], 'pv-three')

        # The margin preference signs the alternative order as its own moves.
        alternative = self.run_action(
            'tracker.verify', 'verify-margin', time=0, plan='pv-margin',
            target_f=0, target_r=-25, starts=3, min_power=216, prefer='margin')
        self.assertEqual(alternative['recommended']['route_id'], margin['id'])
        self.assertEqual(alternative['recommended']['moves'],
                         ['pv-margin#0', 'pv-margin#1', 'pv-margin#2'])
        self.assertEqual(
            [(m['row'], m['target']) for m in tracker.inspect(self.db)['moves']
             if m['id'].startswith('pv-margin#')],
            [('R', 0), ('F', 0), ('R', -25)])
        # Filing the new application from the same pose supersedes the old open
        # order but keeps its record and moves for audit.
        self.assertEqual(tracker.get_powered_plan(self.db, 'pv-three')['status'],
                         'superseded')

        # Verification itself never publishes light or points.
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0],
                         light_before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM points').fetchone()[0],
                         points_before)
        self.assertTrue(audit(self.db)['ok'])

    # -- real settlement after the front jam, both default routes ----------

    def _jam_and_settle(self, plan_id, prefer, first_rear_target, front_move,
                        expected_power, expected_inventory, event_prefix):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        verify_args = dict(time=0, plan=plan_id, target_f=0, target_r=-25,
                           starts=3, min_power=216)
        if prefer is not None:
            verify_args['prefer'] = prefer
        signed = self.run_action('tracker.verify', f'{event_prefix}-verify',
                                 **verify_args)
        self.assertTrue(signed['ok'])

        # Rear reaches its first planned stop normally.
        self.run_action('tracker.begin', f'{event_prefix}-rear-begin', time=0,
                        move=f'{plan_id}#0')
        self.run_action('tracker.receipt', f'{event_prefix}-rear-receipt', time=0,
                        move=f'{plan_id}#0', outcome='arrived',
                        angle=first_rear_target)

        # The front start is reported with its live gate verdict.
        gate = self.run_action('tracker.begin', f'{event_prefix}-front-begin',
                               time=0, move=front_move)
        self.assertTrue(gate['powered_gate']['ok'], gate)

        # The front then really jams at 25 degrees; the receipt is recorded
        # truthfully, publishes the actual light and releases the motion lock.
        receipt = self.run_action(
            'tracker.receipt', f'{event_prefix}-front-jam', time=0, move=front_move,
            outcome='jammed', angle=25)
        self.assertEqual(receipt['powered']['plan_status'], 'jammed')
        self.assertIsNone(tracker.moving(self.db))
        self.assertEqual(tracker.get_tracker(self.db, 'F')['angle'], 25)
        measured = receipt['powered']['measured_point']
        self.assertEqual((measured['voltage'], measured['power']),
                         (36, expected_power))
        self.assertEqual(receipt['light']['angles'], {'F': 25, 'R': first_rear_target})

        # Resending the same receipt event returns the original result and does
        # not duplicate the light revision or change the tracker version.
        version_before = tracker.get_tracker(self.db, 'F')['version']
        light_count = self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0]
        resent = execute(self.db, 'tracker.receipt', {
            'event_id': f'{event_prefix}-front-jam', 'time': 0, 'move': front_move,
            'outcome': 'jammed', 'angle': 25})
        self.assertEqual(resent, receipt)
        self.assertEqual(tracker.get_tracker(self.db, 'F')['version'], version_before)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM light').fetchone()[0],
                         light_count)

        # Any later signed move of the ended order cannot start on the old
        # receipt; equipment is not occupied in transit.
        for remaining_move in receipt['powered']['remaining_moves']:
            blocked = execute(self.db, 'tracker.begin', {
                'event_id': f'{event_prefix}-block-{remaining_move.split("#")[1]}',
                'time': 0, 'move': remaining_move})
            self.assertEqual(blocked['code'], 'powered_plan_closed', blocked)
            self.assertIsNone(tracker.moving(self.db))

        # Re-solve from the real post-jam pose and settle ten seconds at zero
        # target through the original dispatch entry, cold inverter, zero stock.
        point = self.ex.solve(f'{event_prefix}-point')
        self.assertEqual((point['selected']['voltage'], point['selected']['power']),
                         (36, expected_power))
        self.ex.plan(f'{event_prefix}-step', 0, 10, '0')
        settled = self.ex.settle(f'{event_prefix}-step', point)
        self.assertEqual(settled['total']['inventory_end'], expected_inventory)
        self.assertEqual(dispatch.inverter(self.db)['inventory'], expected_inventory)
        self.assertTrue(audit(self.db)['ok'])
        return receipt

    def test_route_a_fewer_starts_jam_settles_1719_joules(self):
        # Route A: R goes directly 25 -> -25 (2 starts); front jams at 25
        # with R=-25 -> 216 W -> 10 s zero-target cold settle stocks 1719 J.
        self._jam_and_settle(
            plan_id='plan-a', prefer='starts', first_rear_target=-25,
            front_move='plan-a#1', expected_power=216, expected_inventory='1719',
            event_prefix='route-a')

    def test_route_b_margin_route_jam_settles_2367_joules(self):
        # Route B: R first stops at 0; front jams at 25 with R=0 -> 288 W ->
        # 2367 J. The deferred rear move remains signed but is now closed.
        self._jam_and_settle(
            plan_id='plan-b', prefer='margin', first_rear_target=0,
            front_move='plan-b#1', expected_power=288, expected_inventory='2367',
            event_prefix='route-b')

    # -- a jam arriving after start, even below the floor, is still recorded -

    def test_post_start_jam_below_floor_is_recorded_and_closes_order(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        self.run_action('tracker.verify', 'verify-cond', time=0, plan='plan-cond',
                        target_f=0, target_r=-25, starts=2, min_power=216)
        # The rear's direct step is started while east/healthy certifies it.
        gate = self.run_action('tracker.begin', 'cond-r-begin', time=0,
                              move='plan-cond#0')
        self.assertTrue(gate['powered_gate']['ok'])
        # Conditions change while the motor is in transit: west makes the
        # F=-25,R=-25 posture worth only 144 W, below the 216 W floor.
        self.run_action('tracker.sun', 'cond-west', time=0, slot='west')
        # A jam receipt at the target-grid angle is still accepted and recorded
        # truthfully; the measured point is recomputed from the real pose even
        # though it now sits under the floor.
        receipt = self.run_action('tracker.receipt', 'cond-r-jam', time=0,
                                  move='plan-cond#0', outcome='jammed', angle=-25)
        self.assertEqual(receipt['ok'], True)
        self.assertEqual(receipt['powered']['plan_status'], 'jammed')
        measured = receipt['powered']['measured_point']
        self.assertEqual((measured['angles'], measured['power'], measured['ok']),
                         ({'F': -25, 'R': -25}, 144, False))
        self.assertIsNone(tracker.moving(self.db))
        self.assertEqual(tracker.get_tracker(self.db, 'R')['angle'], -25)
        self.assertEqual(receipt['light']['source'], 'tracker_receipt')
        self.assertEqual(receipt['light']['sun']['slot'], 'west')
        # The order's remaining front move can no longer start on the old
        # receipt, and the device is not left in transit.
        blocked = execute(self.db, 'tracker.begin',
                          {'event_id': 'cond-remaining', 'time': 0,
                           'move': 'plan-cond#1'})
        self.assertEqual(blocked['code'], 'powered_plan_closed', blocked)
        self.assertIsNone(tracker.moving(self.db))
        # Resending the jam receipt returns the original result.
        resent = execute(self.db, 'tracker.receipt', {
            'event_id': 'cond-r-jam', 'time': 0, 'move': 'plan-cond#0',
            'outcome': 'jammed', 'angle': -25})
        self.assertEqual(resent, receipt)
        self.assertTrue(audit(self.db)['ok'])

    # -- live conditions after signing: block, persist, reopen, continue ---

    def test_west_gate_blocks_old_plan_reopen_then_new_request_continues(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        self.run_action('tracker.verify', 'verify-two', time=0, plan='plan-two',
                        target_f=0, target_r=-25, starts=2, min_power=216)
        # Rear actually reaches -25 through the signed order's first move.
        self.run_action('tracker.begin', 'two-r-begin', time=0, move='plan-two#0')
        self.run_action('tracker.receipt', 'two-r-receipt', time=0,
                        move='plan-two#0', outcome='arrived', angle=-25)

        # Close and reopen the ledger; the frontier/time axis is preserved.
        db = self.reopen_ledger()

        # New sun observation at the current frontier: west makes F=R=-25 144 W.
        self.ex.run('tracker.sun', 'sun-west', time=0, slot='west')

        # Starting the old plan's front move must be blocked by the live gate.
        blocked = execute(db, 'tracker.begin',
                          {'event_id': 'two-f-blocked', 'time': 0, 'move': 'plan-two#1'})
        self.assertEqual(blocked['ok'], False)
        self.assertEqual(blocked['code'], 'power_gate', blocked)
        report = blocked['detail']
        self.assertFalse(report['ok'])
        start_posture = self.posture(report, -25, -25)
        self.assertEqual((start_posture['power'], start_posture['ok']), (144, False))
        # Equipment is not occupied as in-transit.
        self.assertIsNone(tracker.moving(db))

        # Already-recorded rear arrival and the new sun observation survive.
        inspection = tracker.inspect(db)
        rear_move = next(m for m in inspection['moves'] if m['id'] == 'plan-two#0')
        self.assertEqual((rear_move['status'], rear_move['measured']),
                         ('arrived', -25))
        self.assertTrue(any(o['event_id'] == 'sun-west' for o in inspection['observations']))
        latest_light = inspection['light'][-1]
        self.assertEqual(latest_light['sun']['slot'], 'west')
        self.assertEqual(latest_light['angles'], {'F': -25, 'R': -25})

        # The rejected begin is idempotent on the same event id/request.
        retry = execute(db, 'tracker.begin',
                        {'event_id': 'two-f-blocked', 'time': 0, 'move': 'plan-two#1'})
        self.assertEqual(retry, blocked)
        self.assertIsNone(tracker.moving(db))

        # Restore east and file a fresh application from the real rear-arrived
        # position; only the front row remains to move.
        self.ex.run('tracker.sun', 'sun-east-restored', time=0, slot='east')
        continued = self.run_action(
            'tracker.verify', 'verify-continuation', time=0, plan='plan-cont',
            target_f=0, target_r=-25, starts=1, min_power=216)
        self.assertEqual([step['row'] for step in continued['powered_plan']['steps']], ['F'])
        self.assertEqual(continued['recommended']['moves'], ['plan-cont#0'])
        self.assertEqual(tracker.get_powered_plan(db, 'plan-two')['status'], 'superseded')

        gate = self.run_action('tracker.begin', 'cont-f-begin', time=0,
                               move='plan-cont#0')
        self.assertTrue(gate['powered_gate']['ok'], gate)
        self.run_action('tracker.receipt', 'cont-f-receipt', time=0,
                        move='plan-cont#0', outcome='arrived', angle=0)
        self.assertEqual(tracker.get_tracker(db, 'F')['angle'], 0)
        self.assertEqual(tracker.get_tracker(db, 'R')['angle'], -25)

        # The rear is not walked again just because the light revision moved on.
        rear_moves = sorted(m['id'] for m in tracker.inspect(db)['moves']
                            if m['row'] == 'R')
        self.assertEqual(rear_moves, ['plan-two#0', 'r-to-25'])
        self.assertTrue(audit(db)['ok'])

    def test_plain_begin_cannot_bypass_the_live_powered_gate(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        self.run_action('tracker.verify', 'verify-bypass', time=0, plan='plan-bp',
                        target_f=0, target_r=-25, starts=2, min_power=216)
        self.run_action('tracker.begin', 'bp-r-begin', time=0, move='plan-bp#0')
        self.run_action('tracker.receipt', 'bp-r-receipt', time=0,
                        move='plan-bp#0', outcome='arrived', angle=-25)
        self.run_action('tracker.sun', 'bp-west', time=0, slot='west')

        # A brand-new ordinary plan for the same pending front step goes through
        # the same begin entry and must hit the same live gate.
        self.run_action('tracker.plan', 'bp-plain-plan', time=0, row='F',
                        move='plain-front', target=0)
        blocked = execute(self.db, 'tracker.begin',
                          {'event_id': 'bp-plain-begin', 'time': 0, 'move': 'plain-front'})
        self.assertEqual(blocked['code'], 'power_gate', blocked)
        self.assertIsNone(tracker.moving(self.db))
        plain = tracker.get_move(self.db, 'plain-front')
        self.assertEqual(plain['status'], 'planned')
        self.assertNotIn('powered', plain)
        self.assertTrue(audit(self.db)['ok'])

    # -- compatibility with ordinary rotations and old-style ledgers --------

    def test_plain_rotation_without_verification_still_works_and_audits(self):
        self.open_linked_site()
        # Exactly the original tracker entry chain, with no powered application.
        self.run_action('tracker.plan', 'plain-plan', time=0, row='F',
                        move='plain-f', target=0)
        self.run_action('tracker.begin', 'plain-begin', time=0, move='plain-f')
        receipt = self.run_action('tracker.receipt', 'plain-receipt', time=0,
                                  move='plain-f', outcome='arrived', angle=0)
        self.assertEqual(receipt['move']['status'], 'arrived')
        inspection = tracker.inspect(self.db)
        self.assertEqual(inspection['powered_plans'], [])
        self.assertIsNone(inspection['motion'])
        self.assertEqual(tracker.get_tracker(self.db, 'F')['version'], 2)
        self.assertTrue(audit(self.db)['ok'])

    def test_tracker_only_ledger_rejects_verification_as_not_initialized(self):
        self.ex.run('init', 'opening', mode='tracker')
        result = execute(self.db, 'tracker.verify', {
            'event_id': 'verify-no-circuit', 'time': 0, 'plan': 'p',
            'target_f': 0, 'target_r': 0, 'starts': 1, 'min_power': 0})
        self.assertEqual(result['code'], 'not_initialized')
        self.assertTrue(audit(self.db)['ok'])

    # -- CLI surface --------------------------------------------------------

    def test_cli_verify_rejection_success_and_inspect(self):
        self.open_linked_site()
        self.rear_to_25_by_ordinary_move()
        bad = self.write_request('verify-bad.json', {
            'event_id': 'cli-verify-bad', 'time': 0, 'plan': 'cli-one',
            'target_f': 0, 'target_r': 25, 'starts': 1, 'min_power': 216})
        failed = self.cli('tracker', 'verify', '--input', str(bad))
        self.assertEqual(failed.returncode, 3, failed.stdout + failed.stderr)
        self.assertEqual(json.loads(failed.stdout)['code'], 'powered_infeasible')

        good = self.write_request('verify-good.json', {
            'event_id': 'cli-verify-good', 'time': 0, 'plan': 'cli-two',
            'target_f': 0, 'target_r': -25, 'starts': 3, 'min_power': 216})
        ok = self.cli('tracker', 'verify', '--input', str(good))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        payload = json.loads(ok.stdout)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['recommended']['moves'], ['cli-two#0', 'cli-two#1'])

        inspected = self.cli('tracker', 'inspect')
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        data = json.loads(inspected.stdout)
        self.assertEqual([p['id'] for p in data['powered_plans']], ['cli-two'])
        self.assertTrue(any(e['request']['action'] == 'tracker.verify'
                            and not e['result']['ok'] for e in data['rejections']))

        audited = self.cli('audit')
        self.assertEqual(audited.returncode, 0, audited.stdout + audited.stderr)
        self.assertTrue(json.loads(audited.stdout)['ok'])


if __name__ == '__main__':
    unittest.main()
