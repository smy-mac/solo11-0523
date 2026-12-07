"""Command line for the offline training ledger."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from . import backfill, circuit, dispatch, fixtures, tracker
from .store import Problem, WriteFault, audit, connect, dump, execute, invalid, many

SYSTEMS = {'tracker': tracker, 'circuit': circuit, 'dispatch': dispatch}


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument('--db', type=Path, help='local SQLite ledger path')
    commands = root.add_subparsers(dest='command', required=True)
    opening = commands.add_parser('init', help='open a new ledger')
    opening.add_argument('--input', type=Path, help='local JSON opening request')
    commands.add_parser('demo', help='run linked handover exercises in an empty ledger')
    commands.add_parser('audit', help='replay and compare the accepted and rejected actions')
    backfill_parser = commands.add_parser('backfill', help=backfill.__doc__)
    backfill_ops = backfill_parser.add_subparsers(dest='operation', required=True)
    review_parser = backfill_ops.add_parser('review', help='reconcile a backfill package without ledger writes')
    review_parser.add_argument('--input', type=Path, required=True, help='local JSON backfill package')
    confirm_parser = backfill_ops.add_parser('confirm', help='post a reviewed plan as one transaction')
    confirm_parser.add_argument('--input', type=Path, required=True, help='local JSON confirmation request')
    for name, module in SYSTEMS.items():
        subsystem = commands.add_parser(name, help=module.__doc__)
        operations = subsystem.add_subparsers(dest='operation', required=True)
        fixture = operations.add_parser('fixture', help='run an independent empty-ledger exercise')
        fixture.add_argument('--case', required=True, choices=['normal', 'failure'])
        inspect = operations.add_parser('inspect', help='query persisted operations and results')
        if name == 'circuit':
            inspect.add_argument('--point', help='historical point ID')
            inspect.add_argument('--voltage', type=int, help='integer common bus voltage')
        if name == 'dispatch':
            inspect.add_argument('--step', help='business step ID')
        for action, _, _ in module.ACTIONS.values():
            write = operations.add_parser(action.__name__, help=f'record {action.__name__}')
            write.add_argument('--input', type=Path, required=True, help='local JSON action request')
    return root


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            invalid(f'duplicate JSON field {key}')
        result[key] = value
    return result


def read_request(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                          parse_constant=lambda token: invalid(f'invalid JSON constant {token}'))
    except (OSError, ValueError) as exc:
        invalid(str(exc))


def handle(db, args):
    if args.command == 'init':
        return execute(db, 'init', read_request(args.input) if args.input else {'event_id': 'init'})
    if args.command == 'demo':
        return fixtures.demo(db)
    if args.command == 'audit':
        return audit(db)
    if args.command == 'backfill':
        request = read_request(args.input)
        if args.operation == 'review':
            db.execute('BEGIN')
            try:
                return backfill.review(db, request)
            finally:
                db.execute('ROLLBACK')
        return execute(db, 'backfill.confirm', request)
    if args.operation == 'fixture':
        return fixtures.independent(db, args.command, args.case)
    if args.operation == 'inspect':
        db.execute('BEGIN')
        try:
            if args.command == 'circuit':
                result = circuit.inspect(db, args.point, args.voltage)
            elif args.command == 'dispatch':
                result = dispatch.inspect(db, args.step)
            else:
                result = tracker.inspect(db)
            events = many(db, "SELECT json_object('seq',seq,'event_id',id,'request',json(request),"
                              "'result',json(result)) FROM events ORDER BY seq")
            rejected = [event for event in events if not event['result']['ok'] and
                        event['request']['action'].startswith(args.command + '.')]
            return {'ok': True, **result, 'rejections': rejected}
        finally:
            db.execute('ROLLBACK')
    return execute(db, f'{args.command}.{args.operation}', read_request(args.input))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.db is None:
            invalid('--db is required')
        with closing(connect(args.db)) as db:
            result = handle(db, args)
    except Problem as exc:
        result = exc.result
    except (sqlite3.Error, WriteFault) as exc:
        result = {'ok': False, 'status': 4, 'code': 'write_failure', 'detail': str(exc)}
    print(dump(result))
    return result.get('status', 0)


if __name__ == '__main__':
    raise SystemExit(main())
