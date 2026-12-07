"""SQLite ledger, request validation and deterministic transaction replay."""
from contextlib import closing
from fractions import Fraction
import json
import re
import sqlite3
import tempfile
from pathlib import Path

SCHEMA = '''
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, request TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trackers (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations (id TEXT PRIMARY KEY REFERENCES events(id), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS light (id INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS moves (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS strings (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wiring (
    segment TEXT PRIMARY KEY, string_id TEXT NOT NULL REFERENCES strings(id)
);
CREATE TABLE IF NOT EXISTS bypass (
    segment TEXT REFERENCES wiring(segment), revision INTEGER, data TEXT NOT NULL,
    PRIMARY KEY(segment, revision)
);
CREATE TABLE IF NOT EXISTS points (
    id TEXT PRIMARY KEY, signature TEXT UNIQUE NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fragments (
    step TEXT REFERENCES steps(id), start INTEGER,
    point TEXT REFERENCES points(id), event TEXT NOT NULL REFERENCES events(id), data TEXT NOT NULL,
    PRIMARY KEY(step, start)
);
'''
TABLES = ('state', 'events', 'trackers', 'observations', 'light', 'moves', 'strings',
          'wiring', 'bypass', 'points', 'steps', 'fragments')


class Problem(Exception):
    def __init__(self, code, detail=None, *, status=3):
        self.result = {'ok': False, 'code': code, 'status': status}
        if detail is not None:
            self.result['detail'] = detail
        super().__init__(code)


class WriteFault(Exception):
    """A test-injected write interruption."""


def invalid(detail):
    raise Problem('invalid_input', detail, status=2)


def text(value):
    if not isinstance(value, str) or not value.strip():
        invalid('expected nonempty text')
    return value


def integer(value):
    if type(value) is not int or not -(2**63) <= value < 2**63:
        invalid('expected integer')
    return value


def natural(value):
    if integer(value) < 0:
        invalid('expected nonnegative integer')
    return value


def ratio(value):
    if type(value) is not int and not (isinstance(value, str) and re.fullmatch(r'[+-]?[0-9]+(?:/[+-]?[0-9]+)?', value)):
        invalid('expected integer or rational string')
    try:
        numerator, _, denominator = str(value).partition('/')
        number = Fraction(int(numerator), int(denominator or 1))
    except (ValueError, ZeroDivisionError):
        invalid('invalid fraction')
    if number < 0:
        invalid('expected nonnegative fraction')
    return str(number)


def choice(*values):
    def validate(value):
        if value not in values or isinstance(value, bool):
            invalid({'expected_one_of': values})
        return value
    return validate


def dump(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=_encode)


def _encode(value):
    if isinstance(value, Fraction):
        return str(value)
    raise TypeError(type(value).__name__)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nPRAGMA user_version=1; COMMIT;')
        elif version != 1:
            raise Problem('schema_version', version)
    except BaseException:
        db.close()
        raise
    return db


def one(db, sql, *params):
    row = db.execute(sql, params).fetchone()
    return json.loads(row[0]) if row else None


def many(db, sql, *params):
    return [json.loads(row[0]) for row in db.execute(sql, params)]


def state(db, key):
    return one(db, 'SELECT data FROM state WHERE key=?', key)


def save(db, key, value):
    db.execute('INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data',
               (key, dump(value)))


def locate(value, key):
    if value is None:
        raise Problem('not_found', key, status=2)
    return value


def require(db, feature):
    site = state(db, 'site')
    if site is None or feature not in site['features']:
        raise Problem('not_initialized', feature)
    return site


def event_time(db, time):
    frontier = state(db, 'frontier')
    if frontier is not None:
        if time != frontier:
            raise Problem('not_frontier', frontier)
    else:
        previous = state(db, 'event_time')
        if time < previous:
            raise Problem('time_regression', previous)
        save(db, 'event_time', time)


def normalize(action, payload, required, optional):
    if not isinstance(payload, dict):
        invalid('expected JSON object')
    # An ellipsis marker means the handler validates its own nested payload.
    if optional is ...:
        if 'event_id' not in payload:
            invalid({'missing': ['event_id']})
        return {'action': action, 'args': dict(payload)}
    fields = {'event_id': text, **required, **{k: v[0] for k, v in optional.items()}}
    extra = payload.keys() - fields.keys()
    missing = ({'event_id'} | required.keys()) - payload.keys()
    if extra or missing:
        invalid({'extra': sorted(extra), 'missing': sorted(missing)})
    args = {key: fields[key](value) for key, value in payload.items()}
    for key, (_, default) in optional.items():
        if key not in args and default is not None:
            args[key] = default
    return {'action': action, 'args': args}


def apply_event(db, action, payload, context, *, after_inventory=None):
    """Normalize and apply one action inside an existing transaction.

    Used by the regular request path and by offline backfill posting. The
    caller owns the transaction; a savepoint isolates business rejections so
    sibling actions inside the same transaction keep their prior writes.
    """
    from . import backfill, tracker, circuit, dispatch, fixtures
    actions = fixtures.ACTIONS | tracker.ACTIONS | circuit.ACTIONS | dispatch.ACTIONS | backfill.ACTIONS
    handler, required, optional = actions[action]
    request = normalize(action, payload, required, optional)
    args = request['args']
    event_id = args['event_id']
    encoded = dump(request)
    previous = db.execute('SELECT request,result FROM events WHERE id=?', (event_id,)).fetchone()
    if previous:
        if previous[0] != encoded:
            raise Problem('event_conflict', event_id)
        return json.loads(previous[1]), request, False
    seq = db.execute('INSERT INTO events(id,request,result) VALUES (?,?,?) RETURNING seq',
                     (event_id, encoded, '{}')).fetchone()[0]
    db.execute('SAVEPOINT business')
    try:
        run_context = {'seq': seq, 'after_inventory': after_inventory, **context}
        result = {'ok': True, 'status': 0, 'seq': seq, **handler(db, args, run_context)}
    except Problem as exc:
        db.execute('ROLLBACK TO business')
        if exc.result['status'] == 2:
            raise
        result = {**exc.result, 'seq': seq}
    db.execute('RELEASE business')
    db.execute('UPDATE events SET result=? WHERE seq=?', (dump(result), seq))
    return json.loads(dump(result)), request, True


def execute(db, action, payload, *, after_inventory=None):
    event_id = payload.get('event_id') if isinstance(payload, dict) else None
    db.execute('BEGIN IMMEDIATE')
    try:
        previous = db.execute('SELECT request,result FROM events WHERE id=?', (event_id,)).fetchone()
        if previous:
            handler, required, optional = fixtures_actions()[action]
            encoded = dump(normalize(action, payload, required, optional))
            if previous[0] != encoded:
                raise Problem('event_conflict', event_id)
            result = json.loads(previous[1])
        else:
            result, _, _ = apply_event(db, action, payload, {}, after_inventory=after_inventory)
        db.execute('COMMIT')
        return json.loads(dump(result))
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise


def fixtures_actions():
    from . import backfill, tracker, circuit, dispatch, fixtures
    return (fixtures.ACTIONS | tracker.ACTIONS | circuit.ACTIONS
            | dispatch.ACTIONS | backfill.ACTIONS)


def audit(db):
    with tempfile.TemporaryDirectory() as directory, closing(connect(Path(directory) / 'audit.db')) as replay:
        db.execute('BEGIN')
        try:
            events = db.execute('SELECT seq,request,result FROM events ORDER BY seq').fetchall()
            posted_by_confirm = set()
            for _, raw, _ in events:
                request = json.loads(raw)
                if request['action'] == 'backfill.confirm':
                    expected = json.loads(db.execute(
                        'SELECT result FROM events WHERE id=?', (request['args']['event_id'],)).fetchone()[0])
                    posted_by_confirm.update(item['event_id'] for item in expected.get('posted', ()))
            for seq, raw, expected in events:
                request = json.loads(raw)
                action, args = request['action'], request['args']
                if args['event_id'] in posted_by_confirm:
                    continue
                result = execute(replay, action, args)
                if dump(result) != expected or execute(replay, action, args) != result:
                    raise Problem('audit_mismatch', {'seq': seq})
            for table in TABLES:
                query = f'SELECT * FROM {table} ORDER BY rowid'
                if db.execute(query).fetchall() != replay.execute(query).fetchall():
                    raise Problem('audit_mismatch', {'table': table})
            return {'ok': True, 'events': len(events)}
        except (ValueError, KeyError, TypeError) as exc:
            raise Problem('audit_mismatch', str(exc)) from exc
        finally:
            db.execute('ROLLBACK')
