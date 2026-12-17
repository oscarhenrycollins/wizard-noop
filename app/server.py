"""NOOP: receiver for the NOOP phone app's self-hosted push (protocol 1.0), offered to Health as wizard.health-data/1.

NOOP (https://github.com/ryanbr/noop) is a free, offline companion app for WHOOP straps. Its Experimental
"Self-hosted push" (Android) exports the phone's own computed data to an endpoint the owner controls:
an authenticated GET returns this receiver's capabilities, then one gzip NDJSON POST per batch
(docs/PUSH_PROTOCOL.md in NOOP's repository). This app is that endpoint:

- GET/POST {PREFIX}/push: the push endpoint. It is the one route that accepts requests through the private-access
  proxy (Tailscale is the network boundary), authenticated only by the bearer token shown on this app's screen.
- Advertised streams: all twelve of the v1 registry. dailyMetric, sleepSession, workout and journal are authoritative
  rolling-window replacements; hrSample, rrInterval, event, battery, spo2Sample, skinTempSample, respSample and
  gravitySample are append streams (idempotent upserts by sourceId, deviceId, stream and natural key; the cursor is
  validated and echoed, never interpreted). Raw samples roll off after NOOP_RAW_RETENTION_DAYS (default 30); battery,
  events and journal after NOOP_LOG_RETENTION_DAYS (default 365), so storage stays bounded.
- Idempotency per (sourceId, deviceId, batchId); replace_window parts are staged durably and applied atomically when
  the last part arrives; a newer generation supersedes older incomplete ones (late parts get 409).
- Health reads the copy box-only through GET /api/status and GET /api/days (docs/health-data-contract.md).

Stdlib only. The token lives in DATA_DIR (0600) and is shown only to the owner's own browser through the proxy.
"""
import datetime as dt
import gzip
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent if '__file__' in globals() else Path(os.environ.get('APP_ROOT', '.')).resolve()
DATA = Path(os.environ.get('DATA_DIR', ROOT / '.data'))
APP_ID = 'wizard-noop'
VERSION = '0.3.1'
PREFIX = '/' + APP_ID
PORT = os.environ.get('PORT', '8850')
CONTRACT = 'wizard.health-data/1'
PROTOCOL = '1.0'
MAX_BODY = 4 * 1024 * 1024                 # decoded NDJSON bound (protocol 1.0)
MAX_WIRE = MAX_BODY + 64 * 1024            # encoded entity bound
MAX_RECORDS = 5000
STATIC = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml'}
FORWARDED = ('tailscale-user-login', 'x-forwarded-for', 'forwarded', 'x-real-ip', 'cf-connecting-ip')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
CODE_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
LOCK = threading.RLock()

# Protocol 1.0 registry, the replace-window streams this receiver accepts: key columns, selector, data members.
# Types: 'num' finite number, 'int' integer, 'str' string, 'bool' boolean; a trailing '?' allows null.
_N = 'num?'
STREAMS = {
    'dailyMetric': {'key': [('day', 'day')], 'selector': 'day', 'data': {
        'totalSleepMin': _N, 'efficiency': _N, 'deepMin': _N, 'remMin': _N, 'lightMin': _N, 'disturbances': 'int?',
        'restingHr': 'int?', 'avgHrv': _N, 'recovery': _N, 'strain': _N, 'exerciseCount': 'int?', 'spo2Pct': _N,
        'skinTempDevC': _N, 'respRateBpm': _N, 'steps': 'int?', 'activeKcalEst': _N, 'spo2Red': _N, 'spo2Ir': _N}},
    'sleepSession': {'key': [('startTs', 'int')], 'selector': 'startTs', 'data': {
        'endTs': 'int', 'efficiency': _N, 'restingHr': 'int?', 'avgHrv': _N, 'stagesJSON': 'str?', 'userEdited': 'bool',
        'startTsAdjusted': 'int?', 'motionJSON': 'str?', 'sleepStateJSON': 'str?', 'stagingSparse': 'bool?'}},
    'workout': {'key': [('startTs', 'int'), ('sport', 'str')], 'selector': 'startTs', 'data': {
        'endTs': 'int', 'source': 'str', 'durationS': _N, 'energyKcal': _N, 'avgHr': 'int?', 'maxHr': 'int?',
        'strain': _N, 'distanceM': _N, 'zonesJSON': 'str?', 'notes': 'str?', 'routePolyline': 'str?', 'steps': 'int?'}},
}
STREAMS['journal'] = {'key': [('day', 'day'), ('question', 'str')], 'selector': 'day', 'data': {
    'answeredYes': 'bool', 'notes': 'str?', 'numericValue': _N}}

# Append streams (protocol 1.0 registry): key columns (ts first), data members, and the one numeric member kept in a
# column (`v`) so day aggregates and pruning never parse JSON. Stored in `samples`, one compact row per record.
APPEND = {
    'hrSample': {'key': [('ts', 'int')], 'data': {'bpm': 'int'}, 'v': 'bpm', 'code': 1},
    'rrInterval': {'key': [('ts', 'int'), ('rrMs', 'int'), ('seq', 'int')],
                   'data': {'ord': 'int?', 'srcChannel': 'int?', 'tsSuspect': 'int?'}, 'v': 'rrMs', 'code': 2},
    'event': {'key': [('ts', 'int'), ('kind', 'str')], 'data': {'payloadJSON': 'str'}, 'v': None, 'code': 3},
    'battery': {'key': [('ts', 'int')], 'data': {'soc': _N, 'mv': 'int?', 'charging': 'bool?'}, 'v': 'soc', 'code': 4},
    'spo2Sample': {'key': [('ts', 'int')], 'data': {'red': 'int', 'ir': 'int'}, 'v': 'red', 'code': 5},
    'skinTempSample': {'key': [('ts', 'int')], 'data': {'raw': 'int', 'aux1Raw': 'int?', 'aux2Raw': 'int?'}, 'v': 'raw', 'code': 6},
    'respSample': {'key': [('ts', 'int')], 'data': {'raw': 'int'}, 'v': 'raw', 'code': 7},
    'gravitySample': {'key': [('ts', 'int')], 'data': {'x': 'num', 'y': 'num', 'z': 'num', 'dynAccel': _N}, 'v': None, 'code': 8},
}
ALL_V1 = set(STREAMS) | set(APPEND)
ORDER = ['dailyMetric', 'sleepSession', 'workout', 'journal', 'hrSample', 'rrInterval', 'spo2Sample', 'skinTempSample',
         'respSample', 'gravitySample', 'battery', 'event']
assert set(ORDER) == ALL_V1 and len(ALL_V1) == 12


def _days_env(name, default):
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


# Storage stays bounded: high-rate raw samples roll off after NOOP_RAW_RETENTION_DAYS (default 30); battery, events
# and journal answers after NOOP_LOG_RETENTION_DAYS (default 365). Day aggregates (heart rate) outlive the samples.
RAW_RETENTION_DAYS = _days_env('NOOP_RAW_RETENTION_DAYS', 30)
LOG_RETENTION_DAYS = _days_env('NOOP_LOG_RETENTION_DAYS', 365)
LONG_KEPT = {'battery', 'event', 'journal'}


def retention_days(stream):
    return LOG_RETENTION_DAYS if stream in LONG_KEPT else RAW_RETENTION_DAYS


# One batch is up to 4 MiB decoded (~5000 parsed records, ~45 MiB parsed); NOOP sends one at a time, and one at a time
# here keeps the container well inside its memory limit (a second request waits, then gets a retryable 503).
PUSH_SLOTS = threading.BoundedSemaphore(1)
SHA_RE = re.compile(r'^[0-9a-f]{64}$')
# NOOP's own rule (VitalBands.isAbsoluteSkinTemp): dailyMetric.skinTempDevC >= 20 is an ABSOLUTE wrist temperature
# (CSV/Health imports and some pipelines write it there), below that a signed deviation from the personal baseline.
ABS_SKIN_TEMP_MIN = 20.0
MAX_SKIN_DELTA = 5.0

# 0.3.0: the day's load is a standard clinical measure computed here from the strap's raw heart rate, not NOOP's
# Effort (a WHOOP-strain look-alike). Active minutes = moderate-to-vigorous physical activity (MVPA) by heart-rate
# reserve (Karvonen; ACSM Guidelines 11th ed.: moderate 40-59 % HRR, vigorous >= 60 % HRR), counted per minute of
# mean heart rate. The value is WHO moderate-equivalent minutes (WHO 2020: one vigorous minute = two moderate), so
# the WHO adult goal of 150 a week is 22 a day. Resting HR = that night's sleeping resting HR from NOOP; max HR =
# the owner's own (Settings), else Tanaka 208 - 0.7 x age. NOOP's Effort stays in extras.noop.effort.
MOD_HRR, VIG_HRR = 0.40, 0.60
WEEK_GOAL_MIN = 150
DAY_GOAL_MIN = 22                     # 150 / 7, rounded up
LOAD = {'label': 'Active minutes', 'short_label': 'Active min', 'unit': 'min', 'min': 0, 'max': None, 'scale_max': 180,
        'goal': DAY_GOAL_MIN, 'week_goal': WEEK_GOAL_MIN, 'over_margin': 60,
        # per recovery band: at least the WHO daily share; more is fine on a good day, a run-down day keeps it light
        'targets': {'high': [DAY_GOAL_MIN, 150], 'medium': [DAY_GOAL_MIN, 90], 'low': [0, 45]},
        'method': 'mvpa-hrr-who/1',
        'note': 'Moderate-to-vigorous minutes from heart-rate reserve (moderate 40-59 %, vigorous 60 %+, vigorous counts '
                'double, WHO). Goal 150 a week, 22 a day.'}
SCALES = {'readiness': {'label': 'Charge', 'min': 0, 'max': 100}, 'sleep_score': None, 'load': dict(LOAD)}
SOURCE = {'id': APP_ID, 'provider': 'noop', 'name': 'NOOP', 'app_path': PREFIX + '/'}


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class PushError(Exception):
    """A protocol failure: HTTP status plus the bounded machine code NOOP may display."""
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


# ---------------- private storage ----------------

def _private():
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA, 0o700)
    except OSError:
        pass
    return DATA


def _read(name):
    try:
        d = json.loads((DATA / name).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(name, obj):
    p = _private() / name
    tmp = p.with_name('.' + name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps(obj))
    os.replace(tmp, p)


def receiver():
    """Token, receiverStateId and dataset id; created on first use."""
    with LOCK:
        r = _read('receiver.json')
        changed = False
        if not r.get('token'):
            r['token'], changed = secrets.token_urlsafe(32), True
        if not UUID_RE.match(str(r.get('state_id') or '')):
            r['state_id'], changed = str(uuid.uuid4()), True
        if not r.get('dataset'):
            r['dataset'], changed = secrets.token_hex(8), True
        if changed:
            _write('receiver.json', r)
        return r


def db():
    _private()
    c = sqlite3.connect(DATA / 'noop.sqlite3', timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA synchronous=FULL')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS rows (source_id TEXT, device_id TEXT, stream TEXT, key TEXT, sel, day TEXT,
        data TEXT, seq INTEGER, received_at TEXT, PRIMARY KEY (source_id, device_id, stream, key));
    CREATE INDEX IF NOT EXISTS rows_day ON rows(day);
    CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, changed_seq INTEGER);
    CREATE TABLE IF NOT EXISTS batches (source_id TEXT, device_id TEXT, batch_id TEXT, sha TEXT, ack TEXT, at REAL,
        PRIMARY KEY (source_id, device_id, batch_id));
    CREATE TABLE IF NOT EXISTS gens (id INTEGER PRIMARY KEY, source_id TEXT, device_id TEXT, stream TEXT,
        replacement_id TEXT, win TEXT, parts INTEGER, state TEXT, at REAL,
        UNIQUE (source_id, device_id, stream, replacement_id));
    CREATE TABLE IF NOT EXISTS staging (gen_id INTEGER, part INTEGER, batch_id TEXT, records TEXT,
        PRIMARY KEY (gen_id, part));
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, data TEXT);
    CREATE TABLE IF NOT EXISTS scopes (id INTEGER PRIMARY KEY, source_id TEXT, device_id TEXT, UNIQUE (source_id, device_id));
    CREATE TABLE IF NOT EXISTS samples (stream INTEGER, ts INTEGER, scope INTEGER, k2 TEXT, v REAL, d TEXT,
        PRIMARY KEY (stream, ts, scope, k2)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS stream_stats (stream TEXT PRIMARY KEY, n INTEGER, last_ts INTEGER, received_at TEXT);
    CREATE TABLE IF NOT EXISTS hr_days (day TEXT PRIMARY KEY, n INTEGER, avg REAL, max REAL);
    ''')
    if 'mins' not in [x[1] for x in c.execute('PRAGMA table_info(hr_days)')]:
        c.execute('ALTER TABLE hr_days ADD COLUMN mins TEXT')   # 0.3.0: per-minute mean HR histogram {bpm: minutes}
    return c


def _seq_next(c):
    row = c.execute("SELECT data FROM meta WHERE key='seq'").fetchone()
    n = (json.loads(row['data']) if row else 0) + 1
    c.execute("INSERT OR REPLACE INTO meta VALUES ('seq', ?)", (json.dumps(n),))
    return n


def _seq_now(c):
    row = c.execute("SELECT data FROM meta WHERE key='seq'").fetchone()
    return json.loads(row['data']) if row else 0


def _meta_get(c, key, default=None):
    row = c.execute('SELECT data FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row['data']) if row else default


def _meta_set(c, key, value):
    c.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', (key, json.dumps(value)))


def _now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z') if isinstance(ts, (int, float)) else None


def note_push(ok, code=None, status=None):
    with LOCK:
        st = _read('push.json')
        st['last_attempt'] = _now_iso()
        if ok:
            st['last_push'] = st['last_attempt']
            st['last_error'] = None
        elif code:
            st['last_error'] = {'code': code, 'http': status, 'at': st['last_attempt']}
        _write('push.json', st)


# ---------------- push protocol 1.0 ----------------

def _canon(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False, sort_keys=False)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v):
    return (_is_int(v) or isinstance(v, float)) and math.isfinite(v)


def _type_ok(v, t):
    nullable = t.endswith('?')
    t = t.rstrip('?')
    if v is None:
        return nullable
    if t == 'num':
        return _is_num(v)
    if t == 'int':   # integral floats (51.0) are accepted: some JSON encoders write whole doubles that way
        return _is_int(v) or (isinstance(v, float) and math.isfinite(v) and v.is_integer())
    if t == 'str':
        return isinstance(v, str)
    if t == 'bool':
        return isinstance(v, bool)
    if t == 'day':
        return isinstance(v, str) and bool(DATE_RE.match(v)) and _valid_date(v)
    return False


def _valid_date(s):
    try:
        dt.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _offset_from_window(start):
    """Seconds east of UTC, from a startTs window bound that is the phone's local midnight."""
    off = (-int(start)) % 86400
    return off - 86400 if off > 43200 else off


def _local_day(ts, offset):
    return dt.datetime.fromtimestamp(int(ts) + int(offset), dt.timezone.utc).date().isoformat()


def _fallback_offset():
    try:
        from zoneinfo import ZoneInfo
        tz = os.environ.get('NOOP_TZ') or os.environ.get('TZ')
        if tz:
            return int(dt.datetime.now(ZoneInfo(tz)).utcoffset().total_seconds())
    except Exception:
        pass
    return 0


def read_body(handler):
    """The decoded NDJSON entity, bounded before and after content decoding."""
    ctype = (handler.headers.get('Content-Type') or '').split(';')[0].strip().lower()
    if ctype not in ('application/x-ndjson', 'application/ndjson'):
        raise PushError(415, 'unsupported_media_type')
    enc = (handler.headers.get('Content-Encoding') or 'identity').strip().lower()
    if enc not in ('gzip', 'identity', 'x-gzip'):
        raise PushError(415, 'unsupported_content_encoding')
    if (handler.headers.get('Transfer-Encoding') or '').lower() == 'chunked':
        raw = _read_chunked(handler.rfile, MAX_WIRE if enc != 'identity' else MAX_BODY)
    else:
        try:
            size = int(handler.headers.get('Content-Length') or '-1')
        except ValueError:
            raise PushError(400, 'bad_content_length') from None
        if size < 0:
            raise PushError(411, 'length_required')
        if size > (MAX_WIRE if enc != 'identity' else MAX_BODY):
            raise PushError(413, 'body_too_large')
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise PushError(400, 'truncated_body')
    if enc == 'identity':
        return raw
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(raw, MAX_BODY + 1)
    except zlib.error:
        raise PushError(400, 'bad_gzip') from None
    if len(out) > MAX_BODY or d.unconsumed_tail:
        raise PushError(413, 'body_too_large')
    if not d.eof or d.unused_data:
        raise PushError(400, 'bad_gzip')
    return out


def _read_chunked(f, limit):
    out = bytearray()
    while True:
        line = f.readline(66)
        try:
            n = int(line.split(b';')[0].strip(), 16)
        except ValueError:
            raise PushError(400, 'bad_chunking') from None
        if n == 0:
            while f.readline(1026) not in (b'\r\n', b'\n', b''):
                pass
            return bytes(out)
        if len(out) + n > limit:
            raise PushError(413, 'body_too_large')
        out += f.read(n)
        f.readline(3)


def parse_batch(body):
    """Validate one protocol 1.0 NDJSON entity. Returns (header, records)."""
    if not body.endswith(b'\n') or body.startswith(b'\xef\xbb\xbf'):
        raise PushError(400, 'malformed_ndjson')
    lines = body[:-1].split(b'\n')
    try:
        objs = [json.loads(l.decode('utf-8')) for l in lines]
    except (UnicodeDecodeError, ValueError):
        raise PushError(400, 'malformed_ndjson') from None
    if not objs or not all(isinstance(o, dict) for o in objs):
        raise PushError(400, 'malformed_ndjson')
    h, recs = objs[0], objs[1:]
    if h.get('type') != 'batch':
        raise PushError(400, 'missing_batch_header')
    if h.get('protocolVersion') != PROTOCOL:
        raise PushError(422, 'unsupported_protocol_version')
    for k in ('batchId', 'sourceId'):
        if not isinstance(h.get(k), str) or not UUID_RE.match(h[k]):
            raise PushError(422, 'invalid_header')
    if not isinstance(h.get('deviceId'), str) or not h['deviceId'] or len(h['deviceId']) > 200:
        raise PushError(422, 'invalid_header')
    stream = h.get('stream')
    if stream in APPEND:
        return h, _parse_append(h, recs, APPEND[stream])
    if stream not in STREAMS:
        raise PushError(422, 'unknown_stream')
    spec = STREAMS[stream]
    if h.get('delivery') != 'replace_window':
        raise PushError(422, 'registry_mismatch')
    n = h.get('recordCount')
    if not _is_int(n) or not 0 <= n <= MAX_RECORDS:
        raise PushError(422, 'invalid_header')
    if n != len(recs):
        raise PushError(400, 'record_count_mismatch')
    if h.get('startCursor') is not None or h.get('endCursor', 'x') is not None:
        raise PushError(422, 'invalid_header')
    w = h.get('window')
    if not isinstance(w, dict):
        raise PushError(422, 'invalid_window')
    if not isinstance(w.get('replacementId'), str) or not UUID_RE.match(w['replacementId']):
        raise PushError(422, 'invalid_window')
    if w.get('selector') != spec['selector']:
        raise PushError(422, 'registry_mismatch')
    a, b = w.get('startInclusive'), w.get('endExclusive')
    sel_type = 'day' if spec['selector'] == 'day' else 'int'
    if not (_type_ok(a, sel_type) and _type_ok(b, sel_type)) or not a < b:
        raise PushError(422, 'invalid_window')
    part, parts = w.get('part'), w.get('parts')
    if not (_is_int(part) and _is_int(parts) and 1 <= part <= parts <= 10000):
        raise PushError(422, 'invalid_window')
    key_cols = [c for c, _ in spec['key']]
    seen, out = set(), []
    for r in recs:
        if r.get('type') != 'record' or not isinstance(r.get('key'), dict) or not isinstance(r.get('data'), dict):
            raise PushError(422, 'invalid_record')
        key = r['key']
        if set(key) != set(key_cols) or not all(_type_ok(key[c], t) for c, t in spec['key']):
            raise PushError(422, 'invalid_record_key')
        data = r['data']
        for col, t in spec['data'].items():
            if col in data:
                if not _type_ok(data[col], t):
                    raise PushError(422, 'invalid_record')
            elif not t.endswith('?'):
                raise PushError(422, 'invalid_record')
        sel = key[spec['key'][0][0]]
        if not a <= sel < b:
            raise PushError(422, 'record_outside_window')
        kc = _canon({c: key[c] for c in key_cols})
        if kc in seen:
            raise PushError(422, 'duplicate_key')
        seen.add(kc)
        out.append((kc, sel, data))
    return h, out


def _cursor(cur):
    """A protocol 1.0 append cursor: validated and echoed, never interpreted as receiver state."""
    if not isinstance(cur, dict) or not _is_int(cur.get('rowId')) or cur['rowId'] <= 0 \
            or not isinstance(cur.get('keySha256'), str) or not SHA_RE.match(cur['keySha256']):
        raise PushError(422, 'invalid_cursor')
    return {'rowId': cur['rowId'], 'keySha256': cur['keySha256']}


def _parse_append(h, recs, spec):
    """Validate an append batch. Returns [(ts, k2, v, blob)]: k2 = the key members after ts (canonical JSON, '' when
    the key is ts alone), v = the stream's one numeric column, blob = the non-null data members other than v."""
    if h.get('delivery') != 'append':
        raise PushError(422, 'registry_mismatch')
    if h.get('window') is not None:
        raise PushError(422, 'invalid_header')
    n = h.get('recordCount')
    if not _is_int(n) or not 1 <= n <= MAX_RECORDS:
        raise PushError(422, 'invalid_header')
    if n != len(recs):
        raise PushError(400, 'record_count_mismatch')
    end = _cursor(h.get('endCursor'))
    if h.get('startCursor') is not None and _cursor(h['startCursor'])['rowId'] >= end['rowId']:
        raise PushError(422, 'invalid_cursor')
    key_cols = [c for c, _ in spec['key']]
    vname = spec['v']
    seen, out = set(), []
    for r in recs:
        if r.get('type') != 'record' or not isinstance(r.get('key'), dict) or not isinstance(r.get('data'), dict):
            raise PushError(422, 'invalid_record')
        key, data = r['key'], r['data']
        if len(key) != len(key_cols) or set(key) != set(key_cols) or not all(_type_ok(key[c], t) for c, t in spec['key']):
            raise PushError(422, 'invalid_record_key')
        for col, t in spec['data'].items():
            if col in data:
                if not _type_ok(data[col], t):
                    raise PushError(422, 'invalid_record')
            elif not t.endswith('?'):
                raise PushError(422, 'invalid_record')
        ts = int(key['ts'])
        k2 = _canon([key[c] for c in key_cols[1:]]) if len(key_cols) > 1 else ''
        if (ts, k2) in seen:
            raise PushError(422, 'duplicate_key')
        seen.add((ts, k2))
        v = key.get(vname) if vname in key else data.get(vname) if vname else None
        rest = {k: x for k, x in data.items() if x is not None and k != vname}
        out.append((ts, k2, float(v) if _is_num(v) else None, _canon(rest) if rest else None))
    return out


def _ack(h):
    end = h.get('endCursor')
    return {'protocolVersion': PROTOCOL, 'batchId': h['batchId'], 'stream': h['stream'], 'deviceId': h['deviceId'],
            'endCursor': {'rowId': end['rowId'], 'keySha256': end['keySha256']} if isinstance(end, dict) else None,
            'acceptedRows': h['recordCount'], 'status': 'accepted'}


def _row_day(stream, sel, data, offset):
    if isinstance(sel, str):          # day-keyed streams (dailyMetric, journal)
        return sel
    if stream == 'sleepSession':
        return _local_day(data.get('endTs') if _is_int(data.get('endTs')) else sel, offset)
    return _local_day(sel, offset)


def _scope_id(c, src, dev):
    row = c.execute('SELECT id FROM scopes WHERE source_id=? AND device_id=?', (src, dev)).fetchone()
    if row:
        return row['id']
    return c.execute('INSERT INTO scopes (source_id, device_id) VALUES (?, ?)', (src, dev)).lastrowid


def _stat_add(c, stream, dn, last_ts=None, received=None):
    c.execute('INSERT INTO stream_stats VALUES (?, ?, ?, ?) ON CONFLICT(stream) DO UPDATE SET n=MAX(0, n+excluded.n), '
              'last_ts=MAX(COALESCE(last_ts, excluded.last_ts), COALESCE(excluded.last_ts, last_ts)), '
              'received_at=COALESCE(excluded.received_at, received_at)', (stream, dn, last_ts, received))


def _offset(c):
    off = _meta_get(c, 'utc_offset_s')
    return _fallback_offset() if off is None else off


def _day_bounds(day, offset):
    start = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp()) - int(offset)
    return start, start + 86400


def _refresh_hr_days(c, days, offset, seq_box):
    """Day heart rate from hrSample: count, mean and max per local day, kept after the samples roll off. Only days
    still fully inside the sample retention are recomputed, so pruning never shrinks an aggregate."""
    cutoff = time.time() - RAW_RETENTION_DAYS * 86400
    code = APPEND['hrSample']['code']
    for day in sorted(days):
        a, b = _day_bounds(day, offset)
        if a < cutoff:
            continue
        r = c.execute('SELECT COUNT(*) n, AVG(v) a, MAX(v) m FROM samples WHERE stream=? AND ts>=? AND ts<? AND v>0',
                      (code, a, b)).fetchone()
        hist = {}
        for x in c.execute('SELECT CAST(ROUND(AVG(v)) AS INTEGER) bpm FROM samples WHERE stream=? AND ts>=? AND ts<? '
                           'AND v>0 GROUP BY ts/60', (code, a, b)):
            hist[x['bpm']] = hist.get(x['bpm'], 0) + 1
        new = (r['n'], round(r['a'], 1) if r['a'] is not None else None, r['m'],
               json.dumps({str(k): hist[k] for k in sorted(hist)}, separators=(',', ':')) if hist else None)
        old = c.execute('SELECT n, avg, max, mins FROM hr_days WHERE day=?', (day,)).fetchone()
        if old and (old['n'], old['avg'], old['max'], old['mins']) == new:
            continue
        if r['n']:
            c.execute('INSERT OR REPLACE INTO hr_days (day, n, avg, max, mins) VALUES (?,?,?,?,?)', (day,) + new)
        else:
            c.execute('DELETE FROM hr_days WHERE day=?', (day,))
        # Mark the day changed only when it is a day Health already lists (it has day metrics, sleep or workouts).
        if c.execute("SELECT 1 FROM rows WHERE day=? AND stream!='journal' LIMIT 1", (day,)).fetchone():
            seq_box[0] = seq_box[0] or _seq_next(c)
            c.execute('INSERT OR REPLACE INTO days VALUES (?, ?)', (day, seq_box[0]))


def prune(c, stream=None, force=False):
    """Roll raw samples (and journal answers) off after their retention. Runs at most hourly per stream."""
    now = time.time()
    for s in ([stream] if stream else ORDER):
        if s not in APPEND and s != 'journal':
            continue
        last = _meta_get(c, 'pruned:' + s, 0)
        if not force and now - last < 3600:
            continue
        cutoff = now - retention_days(s) * 86400
        if s == 'journal':
            c.execute("DELETE FROM rows WHERE stream='journal' AND day<?",
                      (dt.datetime.fromtimestamp(cutoff, dt.timezone.utc).date().isoformat(),))
        else:
            gone = c.execute('DELETE FROM samples WHERE stream=? AND ts<?', (APPEND[s]['code'], int(cutoff))).rowcount
            if gone:
                _stat_add(c, s, -gone)
        _meta_set(c, 'pruned:' + s, now)


def _accept_append(c, h, recs):
    """Idempotent upsert by (sourceId, deviceId, stream, natural key). Records already past retention are
    acknowledged (the batch is accepted as a whole) but not stored."""
    stream = h['stream']
    spec = APPEND[stream]
    code = spec['code']
    scope = _scope_id(c, h['sourceId'], h['deviceId'])
    cutoff = int(time.time() - retention_days(stream) * 86400)
    rows = [(code, ts, scope, k2, v, d) for ts, k2, v, d in recs if ts >= cutoff]
    if rows:
        before = c.total_changes
        c.executemany('INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?,?)', rows)
        inserted = c.total_changes - before
        if inserted < len(rows):   # a replay or an edited row: bring existing keys to the sent values
            c.executemany('UPDATE samples SET v=?, d=? WHERE stream=? AND ts=? AND scope=? AND k2=? AND (v IS NOT ? OR d IS NOT ?)',
                          [(v, d, s, ts, sc, k2, v, d) for s, ts, sc, k2, v, d in rows])
        _stat_add(c, stream, inserted, max(r[1] for r in rows), _now_iso())
        if stream == 'hrSample':
            offset = _offset(c)
            _refresh_hr_days(c, {_local_day(r[1], offset) for r in rows}, offset, [None])
    prune(c, stream)


def accept_batch(body):
    """Durably accept one batch (idempotent per sourceId, deviceId, batchId). Returns the acknowledgement."""
    h, recs = parse_batch(body)
    sha = hashlib.sha256(body).hexdigest()
    if h['stream'] in APPEND:
        with LOCK:
            c = db()
            try:
                c.execute('BEGIN IMMEDIATE')
                prev = c.execute('SELECT sha, ack FROM batches WHERE source_id=? AND device_id=? AND batch_id=?',
                                 (h['sourceId'], h['deviceId'], h['batchId'])).fetchone()
                if prev:
                    c.execute('ROLLBACK')
                    if prev['sha'] != sha:
                        raise PushError(409, 'batch_id_conflict')
                    return json.loads(prev['ack'])
                _accept_append(c, h, recs)
                ack = _ack(h)
                c.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)',
                          (h['sourceId'], h['deviceId'], h['batchId'], sha, json.dumps(ack), time.time()))
                c.execute('DELETE FROM batches WHERE at<?', (time.time() - 60 * 86400,))
                c.execute('COMMIT')
                return ack
            except BaseException:
                if c.in_transaction:
                    c.execute('ROLLBACK')
                raise
            finally:
                c.close()
    src, dev, stream, w = h['sourceId'], h['deviceId'], h['stream'], h['window']
    win = _canon({'selector': w['selector'], 'startInclusive': w['startInclusive'], 'endExclusive': w['endExclusive']})
    with LOCK:
        c = db()
        try:
            c.execute('BEGIN IMMEDIATE')
            prev = c.execute('SELECT sha, ack FROM batches WHERE source_id=? AND device_id=? AND batch_id=?',
                             (src, dev, h['batchId'])).fetchone()
            if prev:
                c.execute('ROLLBACK')
                if prev['sha'] != sha:
                    raise PushError(409, 'batch_id_conflict')
                return json.loads(prev['ack'])
            if w['selector'] == 'startTs':
                offset = _offset_from_window(w['startInclusive'])
                _meta_set(c, 'utc_offset_s', offset)
            else:
                offset = _meta_get(c, 'utc_offset_s')
                offset = _fallback_offset() if offset is None else offset
            g = c.execute('SELECT * FROM gens WHERE source_id=? AND device_id=? AND stream=? AND replacement_id=?',
                          (src, dev, stream, w['replacementId'])).fetchone()
            if g:
                if g['state'] == 'superseded':
                    raise PushError(409, 'superseded_generation')
                if g['state'] != 'staging' or g['win'] != win or g['parts'] != w['parts']:
                    raise PushError(409, 'replacement_conflict')
                gid = g['id']
            else:
                old = [r['id'] for r in c.execute("SELECT id FROM gens WHERE source_id=? AND device_id=? AND stream=? AND state='staging'",
                                                   (src, dev, stream))]
                for oid in old:
                    c.execute("UPDATE gens SET state='superseded', at=? WHERE id=?", (time.time(), oid))
                    c.execute('DELETE FROM staging WHERE gen_id=?', (oid,))
                gid = c.execute('INSERT INTO gens (source_id, device_id, stream, replacement_id, win, parts, state, at) VALUES (?,?,?,?,?,?,?,?)',
                                (src, dev, stream, w['replacementId'], win, w['parts'], 'staging', time.time())).lastrowid
            if c.execute('SELECT 1 FROM staging WHERE gen_id=? AND part=?', (gid, w['part'])).fetchone():
                raise PushError(409, 'part_conflict')
            keys = {k for k, _, _ in recs}
            for r in c.execute('SELECT records FROM staging WHERE gen_id=?', (gid,)):
                if keys & {k for k, _, _ in json.loads(r['records'])}:
                    raise PushError(422, 'duplicate_key')
            c.execute('INSERT INTO staging VALUES (?,?,?,?)', (gid, w['part'], h['batchId'], json.dumps(recs)))
            staged = c.execute('SELECT records FROM staging WHERE gen_id=?', (gid,)).fetchall()
            if len(staged) == w['parts']:
                allrecs = [tuple(x) for s in staged for x in json.loads(s['records'])]
                _apply(c, src, dev, stream, w, allrecs, offset)
                c.execute("UPDATE gens SET state='applied', at=? WHERE id=?", (time.time(), gid))
                c.execute('DELETE FROM staging WHERE gen_id=?', (gid,))
            ack = _ack(h)
            c.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)', (src, dev, h['batchId'], sha, json.dumps(ack), time.time()))
            # bounded bookkeeping: acknowledgements and finished generations older than 60 days
            cut = time.time() - 60 * 86400
            c.execute('DELETE FROM batches WHERE at<?', (cut,))
            c.execute("DELETE FROM gens WHERE state!='staging' AND at<?", (cut,))
            c.execute('COMMIT')
            return ack
        except BaseException:
            if c.in_transaction:
                c.execute('ROLLBACK')
            raise
        finally:
            c.close()


def _apply(c, src, dev, stream, w, recs, offset):
    """Atomic replace: upsert the complete replacement, delete absent keys inside the declared window."""
    now = _now_iso()
    touched = set()
    seq = None
    keep = set()
    for kc, sel, data in recs:
        keep.add(kc)
        blob = _canon(data)
        day = _row_day(stream, sel, data, offset)
        old = c.execute('SELECT data, day FROM rows WHERE source_id=? AND device_id=? AND stream=? AND key=?',
                        (src, dev, stream, kc)).fetchone()
        if old and old['data'] == blob and old['day'] == day:
            continue
        seq = seq or _seq_next(c)
        c.execute('INSERT OR REPLACE INTO rows VALUES (?,?,?,?,?,?,?,?,?)', (src, dev, stream, kc, sel, day, blob, seq, now))
        touched.add(day)
        if old:
            touched.add(old['day'])
    for r in c.execute('SELECT key, day FROM rows WHERE source_id=? AND device_id=? AND stream=? AND sel>=? AND sel<?',
                       (src, dev, stream, w['startInclusive'], w['endExclusive'])).fetchall():
        if r['key'] not in keep:
            c.execute('DELETE FROM rows WHERE source_id=? AND device_id=? AND stream=? AND key=?', (src, dev, stream, r['key']))
            touched.add(r['day'])
    if touched and stream == 'dailyMetric':
        # an absolute skin temperature's delta uses the 14 nights before it: those later days change too
        lo, hi = min(touched), (dt.date.fromisoformat(max(touched)) + dt.timedelta(days=14)).isoformat()
        touched |= {r['day'] for r in c.execute("SELECT DISTINCT day FROM rows WHERE stream='dailyMetric' AND day>? AND day<=?",
                                                 (lo, hi))}
    if touched and stream != 'journal':   # journal answers are stored, not part of the health-data day records
        seq = seq or _seq_next(c)
        for d in touched:
            c.execute('INSERT OR REPLACE INTO days VALUES (?, ?)', (d, seq))


def capabilities(accept_header):
    offered = [v.strip() for v in (accept_header or PROTOCOL).split(',') if v.strip()]
    if PROTOCOL not in offered:
        raise PushError(406, 'unsupported_protocol_version')
    return {'type': 'capabilities', 'protocolVersion': PROTOCOL, 'receiverStateId': receiver()['state_id'],
            'streams': list(ORDER)}


def token_ok(header):
    h = header or ''
    if not h.startswith('Bearer '):
        return False
    return hmac.compare_digest(h[7:].strip().encode(), receiver()['token'].encode())


def regenerate_token():
    with LOCK:
        r = receiver()
        r['token'] = secrets.token_urlsafe(32)
        _write('receiver.json', r)
    return {'ok': True}


def reset_data():
    """Delete everything received and start a new receiver state: NOOP then sends a fresh 14-day baseline."""
    with LOCK:
        for p in list(DATA.glob('noop.sqlite3*')):
            p.unlink(missing_ok=True)
        r = receiver()
        r['state_id'] = str(uuid.uuid4())
        r['dataset'] = secrets.token_hex(8)
        _write('receiver.json', r)
        _write('push.json', {})
    return status_info()


# ---------------- health-data contract ----------------

def _r(v, nd=1):
    return round(float(v), nd) if _is_num(v) else None


def _band(score):
    if score is None:
        return None
    return 'high' if score >= 67 else 'medium' if score >= 34 else 'low'


def profile():
    """The owner's max heart rate for the activity zones: {'max_hr', 'max_hr_from', 'age'}; max_hr None = not set."""
    s = _read('profile.json')
    age = s.get('age') if _is_int(s.get('age')) and 10 <= s['age'] <= 100 else None
    if _is_int(s.get('max_hr')) and 120 <= s['max_hr'] <= 230:
        return {'max_hr': s['max_hr'], 'max_hr_from': 'owner', 'age': age}
    if age:
        return {'max_hr': round(208 - 0.7 * age), 'max_hr_from': 'tanaka-age', 'age': age}
    return {'max_hr': None, 'max_hr_from': None, 'age': None}


def set_profile(body):
    """POST /api/profile {max_hr?, age?}: null or '' clears a field. Every stored day is re-read by Health."""
    s = _read('profile.json')
    for k, lo, hi in (('max_hr', 120, 230), ('age', 10, 100)):
        if k not in body:
            continue
        v = body[k]
        if v in (None, ''):
            s.pop(k, None)
            continue
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise Problem(400, f'{k} must be a whole number.') from None
        if not lo <= v <= hi:
            raise Problem(400, f'{k} must be between {lo} and {hi}.')
        s[k] = v
    with LOCK:
        _write('profile.json', s)
        c = db()
        try:
            c.execute('BEGIN IMMEDIATE')
            if c.execute('SELECT 1 FROM days LIMIT 1').fetchone():
                c.execute('UPDATE days SET changed_seq=?', (_seq_next(c),))
            c.execute('COMMIT')
        finally:
            c.close()
    return profile()


def active_minutes(mins_json, rest_hr, max_hr):
    """(moderate, vigorous) minutes from a day's per-minute HR histogram, or None when it cannot be judged."""
    if not mins_json or not _is_num(rest_hr) or not _is_num(max_hr) or max_hr - rest_hr < 40:
        return None
    try:
        hist = {int(k): int(v) for k, v in json.loads(mins_json).items()}
    except (ValueError, TypeError, AttributeError):
        return None
    res = max_hr - rest_hr
    mod_lo, vig_lo = rest_hr + MOD_HRR * res, rest_hr + VIG_HRR * res
    mod = sum(n for b, n in hist.items() if mod_lo <= b < vig_lo)
    vig = sum(n for b, n in hist.items() if b >= vig_lo)
    return mod, vig, round(mod_lo), round(vig_lo)


def _vo2(max_hr, rest):
    """Uth et al. 2004 estimate, VO2max ~ 15.3 x HRmax / HRrest (ml/kg/min). A rough screen, not a lab test."""
    if not _is_num(max_hr) or not _is_num(rest) or rest <= 0:
        return None
    return _r(15.3 * max_hr / rest)


def _load(am):
    if not am:
        return None
    mod, vig = am[0], am[1]
    return dict(LOAD, value=mod + 2 * vig)


def _json_small(s):
    if not isinstance(s, str) or len(s) > 4000:
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def _pick(rows):
    """One row out of several devices' rows for the same key: the fullest, then the newest."""
    return max(rows, key=lambda r: (sum(v is not None for v in r['data'].values()), r['received_at']))


def _n_workout(r):
    d, key = r['data'], json.loads(r['key'])
    start, end = key.get('startTs'), d.get('endTs')
    mins = d.get('durationS') / 60 if _is_num(d.get('durationS')) else ((end - start) / 60 if _is_int(end) and _is_int(start) else None)
    kcal = d.get('energyKcal')
    return {'id': hashlib.sha256((r['source_id'] + '|' + r['device_id'] + '|' + r['key']).encode()).hexdigest()[:16],
            'sport': key.get('sport') or 'activity', 'start': _iso(start), 'end': _iso(end),
            'minutes': round(mins) if mins is not None else None, 'load': None,
            'avg_hr_bpm': d.get('avgHr'), 'max_hr_bpm': d.get('maxHr'), 'calories_kcal': _r(kcal, 0),
            'energy_kj': None, 'distance_m': _r(d.get('distanceM'), 0), 'zones_min': None,
            'extras': {'noop': {'source': d.get('source'), 'effort': _r(d.get('strain')), 'steps': d.get('steps'),
                                'zones_pct': _json_small(d.get('zonesJSON'))}}}


def _skin(m, baseline):
    """(skin_temp_c, skin_temp_delta_c, how) from dailyMetric.skinTempDevC, which NOOP fills bimodally: a value of
    20 or more is an absolute wrist temperature (NOOP's VitalBands.isAbsoluteSkinTemp), below that a deviation from
    the personal baseline. An absolute reading gets a delta only against the median of at least 7 of the owner's
    absolute readings from the 14 nights before it."""
    v = m.get('skinTempDevC')
    if not _is_num(v):
        return None, None, None
    if v >= ABS_SKIN_TEMP_MIN:
        if baseline is not None:
            return _r(v, 2), _r(v - baseline, 2), 'vs-14-night-median'
        return _r(v, 2), None, None
    if abs(v) <= MAX_SKIN_DELTA:
        return None, _r(v, 2), 'noop'
    return None, None, None   # neither a plausible wrist temperature nor a plausible deviation


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _skin_baselines(c, dates):
    """Median absolute skin temperature of the 14 nights before each date (None below 7 readings)."""
    if not dates:
        return {}
    lo = (dt.date.fromisoformat(min(dates)) - dt.timedelta(days=14)).isoformat()
    vals = {}
    for x in c.execute("SELECT day, data FROM rows WHERE stream='dailyMetric' AND day>=? AND day<=?", (lo, max(dates))):
        v = json.loads(x['data']).get('skinTempDevC')
        if _is_num(v) and ABS_SKIN_TEMP_MIN <= v <= 45:
            vals.setdefault(x['day'], []).append(v)
    out = {}
    for d in dates:
        start = (dt.date.fromisoformat(d) - dt.timedelta(days=14)).isoformat()
        prior = [_median(v) for k, v in vals.items() if start <= k < d]
        out[d] = _median(prior) if len(prior) >= 7 else None
    return out


def _n_day(day, rows, hr=None, skin_base=None, rest_fallback=None, prof=None):
    dm = [r for r in rows if r['stream'] == 'dailyMetric']
    m = _pick(dm)['data'] if dm else {}
    prof = prof or profile()
    rest = m.get('restingHr') if _is_num(m.get('restingHr')) else rest_fallback
    am = active_minutes(hr['mins'] if hr and 'mins' in hr.keys() else None, rest, prof['max_hr'])
    skin_c, skin_delta, skin_how = _skin(m, skin_base)
    sessions = sorted((r for r in rows if r['stream'] == 'sleepSession'), key=lambda r: json.loads(r['key'])['startTs'])
    dur = lambda r: r['data']['endTs'] - json.loads(r['key'])['startTs']
    main = max(sessions, key=dur) if sessions else None
    sleep = None
    if main or _is_num(m.get('totalSleepMin')):
        mk = json.loads(main['key']) if main else {}
        md = main['data'] if main else {}
        in_bed = dur(main) / 3600 if main else None
        asleep = m.get('totalSleepMin') / 60 if _is_num(m.get('totalSleepMin')) else None
        eff = m.get('efficiency') if _is_num(m.get('efficiency')) else md.get('efficiency')
        eff_pct = (eff * 100 if eff <= 1.0 else eff) if _is_num(eff) else None
        sleep = {'start': _iso(mk.get('startTs')), 'end': _iso(md.get('endTs')),
                 'asleep_h': _r(asleep, 2), 'in_bed_h': _r(in_bed, 2),
                 'awake_h': _r(in_bed - asleep, 2) if in_bed is not None and asleep is not None and in_bed >= asleep else None,
                 'light_h': _r(m['lightMin'] / 60, 2) if _is_num(m.get('lightMin')) else None,
                 'deep_h': _r(m['deepMin'] / 60, 2) if _is_num(m.get('deepMin')) else None,
                 'rem_h': _r(m['remMin'] / 60, 2) if _is_num(m.get('remMin')) else None,
                 'score': None, 'efficiency_pct': _r(eff_pct, 0), 'respiratory_rate': _r(m.get('respRateBpm')),
                 'need_h': None,
                 'naps': [{'start': _iso(json.loads(s['key'])['startTs']), 'end': _iso(s['data']['endTs']), 'asleep_h': None,
                           'in_bed_h': _r(dur(s) / 3600, 2)} for s in sessions if s is not main]}
    rec = m.get('recovery')
    readiness = {'score': round(rec), 'band': _band(rec), 'state': 'scored', 'calibrating': None} if _is_num(rec) else None
    works = sorted((r for r in rows if r['stream'] == 'workout'), key=lambda r: r['key'])
    stamps = [r['received_at'] for r in rows if r['received_at']]
    return {
        'date': day, 'updated_at': max(stamps) if stamps else None, 'readiness': readiness,
        'hrv_ms': _r(m.get('avgHrv')), 'resting_hr_bpm': m.get('restingHr') if _is_num(m.get('restingHr')) else None,
        'spo2_pct': _r(m.get('spo2Pct')), 'skin_temp_c': skin_c, 'skin_temp_delta_c': skin_delta,
        'respiratory_rate': _r(m.get('respRateBpm')), 'sleep': sleep, 'load': _load(am),
        'calories_kcal': None, 'energy_kj': None,
        'avg_hr_bpm': round(hr['avg']) if hr and hr['avg'] is not None else None,
        'max_hr_bpm': int(hr['max']) if hr and hr['max'] is not None else None,
        'steps': m.get('steps') if _is_int(m.get('steps')) else None,
        'workouts': [_n_workout(r) for r in works],
        'extras': {'noop': {'charge': _r(rec), 'effort': _r(m.get('strain')), 'active_kcal_est': _r(m.get('activeKcalEst'), 0),
                            'disturbances': m.get('disturbances'), 'exercise_count': m.get('exerciseCount'),
                            'sleep_session_hrv_ms': _r(main['data'].get('avgHrv')) if main else None,
                            'sleep_session_resting_hr_bpm': main['data'].get('restingHr') if main else None,
                            'skin_temp_delta_method': skin_how,
                            'hr_samples': hr['n'] if hr else None,
                            'active': {'moderate_min': am[0], 'vigorous_min': am[1], 'moderate_from_bpm': am[2],
                                       'vigorous_from_bpm': am[3], 'resting_hr_bpm': rest, 'max_hr_bpm': prof['max_hr'],
                                       'max_hr_from': prof['max_hr_from']} if am else None,
                            'vo2max_est': _vo2(prof['max_hr'], rest),
                            'vo2max_method': 'uth-2004-hrmax-hrrest' if _vo2(prof['max_hr'], rest) else None}},
    }


def _build_days(c, dates):
    if not dates:
        return []
    marks = ','.join('?' * len(dates))
    by = {d: [] for d in dates}
    for x in c.execute(f"SELECT source_id, device_id, stream, key, day, data, received_at FROM rows WHERE day IN ({marks}) "
                       "AND stream!='journal'", list(dates)):
        by[x['day']].append({'source_id': x['source_id'], 'device_id': x['device_id'], 'stream': x['stream'], 'key': x['key'],
                             'data': json.loads(x['data']), 'received_at': x['received_at']})
    hr = {x['day']: x for x in c.execute(f'SELECT day, n, avg, max, mins FROM hr_days WHERE day IN ({marks})', list(dates))}
    base = _skin_baselines(c, dates)
    rests = _rest_fallbacks(c, dates)
    prof = profile()
    return [_n_day(d, by[d], hr.get(d), base.get(d), rests.get(d), prof) for d in dates]


def _rest_fallbacks(c, dates):
    """Median sleeping resting HR of the 14 nights before each date, for a day whose own night is missing."""
    lo = (dt.date.fromisoformat(min(dates)) - dt.timedelta(days=14)).isoformat()
    vals = {}
    for x in c.execute("SELECT day, data FROM rows WHERE stream='dailyMetric' AND day>=? AND day<=?", (lo, max(dates))):
        v = json.loads(x['data']).get('restingHr')
        if _is_num(v) and 30 <= v <= 120:
            vals.setdefault(x['day'], []).append(v)
    out = {}
    for d in dates:
        start = (dt.date.fromisoformat(d) - dt.timedelta(days=14)).isoformat()
        prior = [_median(v) for k, v in vals.items() if start <= k < d]
        out[d] = _median(prior) if len(prior) >= 3 else None
    return out


def _page_token(d):
    import base64
    return base64.urlsafe_b64encode(json.dumps(d, separators=(',', ':')).encode()).decode().rstrip('=')


def _page_untoken(s):
    import base64
    try:
        d = json.loads(base64.urlsafe_b64decode(s + '=' * (-len(s) % 4)))
        if isinstance(d, dict):
            return d
    except (ValueError, TypeError):
        pass
    raise Problem(400, 'page is not a page token from this source.')


def _check_day(v, name):
    if v is None or v == '':
        return None
    if not DATE_RE.match(str(v)):
        raise Problem(400, f'{name} must be YYYY-MM-DD.')
    return str(v)


def contract_days(args):
    frm, to = _check_day(args.get('from'), 'from'), _check_day(args.get('to'), 'to')
    if frm and to and frm > to:
        raise Problem(400, 'from must be on or before to.')
    try:
        limit = max(1, min(500, int(args.get('limit') or 100)))
    except (TypeError, ValueError):
        raise Problem(400, 'limit must be a number.') from None
    page = _page_untoken(str(args['page'])) if args.get('page') else {}
    changed = 'changed_since' in args
    since = 0
    if changed and args.get('changed_since') not in (None, ''):
        m = re.fullmatch(r'n1\.(\d{1,15})', str(args.get('changed_since')))
        if not m:
            raise Problem(400, 'changed_since is not a cursor from this source.')
        since = int(m.group(1))
    after = page.get('after') or ''
    with LOCK:
        c = db()
        try:
            hw = int(page.get('hw') or _seq_now(c))
            q, p = ['SELECT day FROM days WHERE day>?'], [after]
            if frm:
                q.append('AND day>=?'); p.append(frm)
            if to:
                q.append('AND day<=?'); p.append(to)
            if changed:
                q.append('AND changed_seq>? AND changed_seq<=?'); p += [since, hw]
            else:
                q.append("AND EXISTS (SELECT 1 FROM rows r WHERE r.day=days.day AND r.stream!='journal')")
            q.append('ORDER BY day LIMIT ?'); p.append(limit + 1)
            dates = [r['day'] for r in c.execute(' '.join(q), p)]
            more = len(dates) > limit
            dates = dates[:limit]
            days = _build_days(c, dates)
        finally:
            c.close()
    return {'contract': CONTRACT, 'source': APP_ID, 'dataset': receiver()['dataset'], 'days': days,
            'next_page': _page_token({'after': dates[-1], 'hw': hw}) if more else None, 'cursor': f'n1.{hw}'}


def status_info():
    with LOCK:
        c = db()
        try:
            per = {s: 0 for s in ORDER}
            latest = {s: None for s in ORDER}
            for r in c.execute('SELECT stream, COUNT(*) n, MAX(received_at) at FROM rows GROUP BY stream'):
                per[r['stream']], latest[r['stream']] = r['n'], r['at']
            for r in c.execute('SELECT stream, n, last_ts, received_at FROM stream_stats'):
                if r['stream'] in APPEND:
                    per[r['stream']], latest[r['stream']] = max(0, r['n'] or 0), r['received_at']
            span = c.execute("SELECT COUNT(DISTINCT day) n, MIN(day) a, MAX(day) b FROM rows WHERE stream!='journal'").fetchone()
            devices = c.execute('SELECT COUNT(*) n FROM (SELECT source_id, device_id FROM rows UNION '
                                'SELECT s.source_id, s.device_id FROM scopes s)').fetchone()['n']
            b = c.execute('SELECT ts, v, d FROM samples WHERE stream=? ORDER BY ts DESC LIMIT 1',
                          (APPEND['battery']['code'],)).fetchone()
            battery = None
            if b:
                extra = json.loads(b['d']) if b['d'] else {}
                battery = {'soc_pct': _r(b['v']), 'charging': extra.get('charging'), 'mv': extra.get('mv'),
                           'at': _iso(b['ts'])}
        finally:
            c.close()
    push = _read('push.json')
    received = bool(push.get('last_push')) or any(per.values())
    err = push.get('last_error')
    return {
        'contract': CONTRACT, 'source': SOURCE, 'status': 'connected' if received else 'not_configured', 'version': VERSION,
        'account': {'name': None}, 'dataset': receiver()['dataset'],
        'last_sync': push.get('last_push'), 'next_sync': None, 'sync_every_minutes': None,
        'history_from': span['a'], 'latest_date': span['b'],
        'counts': {'days': span['n'], 'sleeps': per['sleepSession'], 'workouts': per['workout']},
        'error': f"Last push failed ({err['code']})." if err else None, 'scales': SCALES, 'profile': profile(),
        # receiver state, for this app's own screen (never the token)
        'push': {'protocol': PROTOCOL, 'streams': list(ORDER), 'rows': per, 'last_received': latest, 'devices': devices,
                 'battery': battery,
                 'retention_days': {s: retention_days(s) for s in ORDER if s in APPEND or s == 'journal'},
                 'last_push': push.get('last_push'), 'last_attempt': push.get('last_attempt'), 'last_error': err,
                 'path': PREFIX + '/push'},
    }


def setup_info(handler):
    """The endpoint URL and token for the owner's own screen. The token goes only to requests that came through the
    private-access proxy (the owner's browser on his tailnet), never to box-local callers such as agents."""
    host = (handler.headers.get('X-Forwarded-Host') or handler.headers.get('Host') or '').split(',')[0].strip()
    proxied = handler.forwarded()
    scheme = 'https' if proxied else 'http'
    return {'endpoint_url': f'{scheme}://{host}{PREFIX}/push' if host else None,
            'token': receiver()['token'] if proxied else None,
            'token_visible': proxied}


# ---------------- MCP ----------------

_NONE = {'type': 'object', 'properties': {}, 'additionalProperties': False}
TOOLS = [
    {'name': 'health_data_status', 'description': "NOOP receiver status (contract wizard.health-data/1): connected once the NOOP phone app has pushed data, else not_configured; last push time, last push error code, rows per stream, history span. Never returns the push token. If not set up, send the owner the app link [NOOP](/wizard-noop/); its screen shows the endpoint and token to paste into NOOP on his phone. For health questions use the Health app's tools.",
     'inputSchema': _NONE, 'annotations': {'readOnlyHint': True}},
    {'name': 'health_data_sync', 'description': 'NOOP data arrives by push from the phone, so there is nothing to pull: this returns the status and a note. Fresh data comes after a strap sync on the phone or Export now in NOOP (Settings > Advanced > Self-hosted push).',
     'inputSchema': _NONE, 'annotations': {'readOnlyHint': True, 'idempotentHint': True}},
    {'name': 'health_data_days', 'description': "Raw contract read: normalized NOOP day records (Charge as readiness, HRV, resting HR, SpO2, skin temperature deviation, respiratory rate, sleep and stages, Effort converted to WHOOP's 0-21 strain scale, steps, workouts), oldest first, paged with next_page; changed_since=<cursor> for changed days only. For owner questions prefer the Health app tools.",
     'inputSchema': {'type': 'object', 'properties': {
         'from': {'type': 'string', 'description': 'YYYY-MM-DD inclusive'}, 'to': {'type': 'string', 'description': 'YYYY-MM-DD inclusive'},
         'limit': {'type': 'integer', 'description': 'days per page, default 100, max 500'},
         'page': {'type': 'string', 'description': 'next_page from the previous reply'},
         'changed_since': {'type': 'string', 'description': 'cursor from an earlier reply; empty string = everything'}},
         'additionalProperties': False}, 'annotations': {'readOnlyHint': True}},
]


def call(name, a):
    if name == 'health_data_status':
        return status_info()
    if name == 'health_data_sync':
        return dict(status_info(), note='NOOP pushes from the phone; nothing to pull. New data arrives after a strap sync, or when the owner taps Export now in NOOP (Settings > Advanced > Self-hosted push).')
    if name == 'health_data_days':
        return contract_days(a)
    raise KeyError(name)


def rpc(msg):
    if not isinstance(msg, dict):
        return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Expected a JSON-RPC object.'}}
    m, i, p = msg.get('method'), msg.get('id'), msg.get('params') or {}
    if 'id' not in msg:
        return None
    try:
        if m == 'initialize':
            r = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}, 'serverInfo': {'name': APP_ID, 'version': VERSION}}
        elif m == 'tools/list':
            r = {'tools': TOOLS}
        elif m == 'tools/call':
            try:
                v = call(p.get('name'), p.get('arguments') or {})
            except KeyError:
                return {'jsonrpc': '2.0', 'id': i, 'error': {'code': -32602, 'message': 'Unknown tool.'}}
            r = {'content': [{'type': 'text', 'text': json.dumps(v, ensure_ascii=False)}], 'structuredContent': v, 'isError': False}
        elif m == 'ping':
            r = {}
        else:
            return {'jsonrpc': '2.0', 'id': i, 'error': {'code': -32601, 'message': 'Unknown method.'}}
    except Problem as e:
        r = {'content': [{'type': 'text', 'text': e.message}], 'isError': True}
    except (ValueError, TypeError, AttributeError):
        r = {'content': [{'type': 'text', 'text': 'Invalid arguments.'}], 'isError': True}
    return {'jsonrpc': '2.0', 'id': i, 'result': r}


# ---------------- HTTP ----------------

def _csv(name):
    return {x.strip().lower() for x in os.environ.get(name, '').split(',') if x.strip()}


_LOOPBACK = {f'127.0.0.1:{PORT}', f'localhost:{PORT}', f'{APP_ID}:{PORT}'}
TRUSTED_HOSTS = _csv('WIZARD_TRUSTED_HOSTS') | _LOOPBACK
TRUSTED_ORIGINS = _csv('WIZARD_TRUSTED_ORIGINS') | {'http://' + h for h in _LOOPBACK}
TRUSTED_NAMES = {h.split(':')[0] for h in TRUSTED_HOSTS}
CSP = ("default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")


def _host_ok(host):
    host = (host or '').lower()
    return host in TRUSTED_HOSTS or host.split(':')[0] in TRUSTED_NAMES


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def refused(self, write=False):
        host = (self.headers.get('Host') or '').lower()
        if not _host_ok(host):
            self.send(403, {'error': 'Unknown host.'}); return True
        origin = (self.headers.get('Origin') or '').lower()
        if origin and origin not in TRUSTED_ORIGINS and urlsplit(origin).netloc != host:
            self.send(403, {'error': 'Cross-origin request refused.'}); return True
        if write and not origin and (self.headers.get('Sec-Fetch-Site') or '') == 'cross-site':
            self.send(403, {'error': 'Cross-origin request refused.'}); return True
        return False

    def forwarded(self):
        return any(self.headers.get(h) for h in FORWARDED)

    def send(self, code, body=None, kind='application/json', extra=None):
        b = body if isinstance(body, bytes) else b'' if body is None else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(b)

    def push_error(self, status, code):
        assert CODE_RE.match(code)
        extra = {'WWW-Authenticate': 'Bearer'} if status == 401 else None
        self.send(status, {'type': 'error', 'protocolVersion': PROTOCOL, 'code': code}, extra=extra)

    def route(self):
        p = urlsplit(self.path).path
        return '/' if p == PREFIX else p[len(PREFIX):] if p.startswith(PREFIX + '/') else p

    def body(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise Problem(415, 'Use application/json.')
        size = int(self.headers.get('Content-Length', '0') or 0)
        if not 0 <= size <= 65536:
            raise Problem(413, 'Request too large.')
        try:
            d = json.loads(self.rfile.read(size) or b'{}')
        except ValueError:
            raise Problem(400, 'Invalid JSON.') from None
        if not isinstance(d, dict):
            raise Problem(400, 'Expected a JSON object.')
        return d

    # The push endpoint: any Host (the bearer token is the credential), proxied requests welcome, no browser origins.
    def push(self):
        origin = (self.headers.get('Origin') or '').lower()
        if origin and origin not in TRUSTED_ORIGINS:
            return self.push_error(403, 'origin_refused')
        if not token_ok(self.headers.get('Authorization')):
            if self.command == 'POST':
                self._drain()
            note_push(False, 'unauthorized', 401)
            return self.push_error(401, 'unauthorized')
        if self.command in ('GET', 'HEAD'):
            try:
                return self.send(200, capabilities(self.headers.get('NOOP-Push-Accept-Version')))
            except PushError as e:
                return self.push_error(e.status, e.code)
        if not PUSH_SLOTS.acquire(timeout=60):   # bounds decoded bodies held in memory; 503 is retried by NOOP
            self._drain()
            self.close_connection = True
            return self.push_error(503, 'receiver_busy')
        try:
            ack = accept_batch(read_body(self))
        except PushError as e:
            note_push(False, e.code, e.status)
            self.close_connection = True
            return self.push_error(e.status, e.code)
        except Exception:
            note_push(False, 'receiver_failure', 500)
            self.close_connection = True
            return self.push_error(500, 'receiver_failure')
        finally:
            PUSH_SLOTS.release()
        note_push(True)
        return self.send(200, ack)

    def _drain(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if 0 < n <= MAX_WIRE:
                self.rfile.read(n)
            else:
                self.close_connection = True
        except (ValueError, OSError):
            self.close_connection = True

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.route()
        if path in ('/push', '/push/'):
            return self.push()
        if self.refused():
            return
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query, keep_blank_values=True).items()}
        try:
            if path in ('/healthz', '/api/health'):
                s = status_info()
                return self.send(200, {'ok': True, 'app': APP_ID, 'version': VERSION, 'status': s['status'], 'last_sync': s['last_sync']})
            if path == '/api/status':
                return self.send(200, status_info())
            if path == '/api/setup':
                return self.send(200, setup_info(self))
            if path == '/api/profile':
                return self.send(200, profile())
            if path == '/api/days':
                if self.forwarded():
                    return self.send(403, {'error': 'Health data reads are box-only.'})
                return self.send(200, contract_days(query))
            if path == '/openapi.json':
                return self.send(200, (ROOT / 'openapi.json').read_bytes())
            name = 'index.html' if path == '/' else path[1:]
            kind = STATIC.get(Path(name).suffix)
            if kind and '/' not in name and not name.startswith('.') and (ROOT / 'web' / name).is_file():
                return self.send(200, (ROOT / 'web' / name).read_bytes(), kind)
            self.send(405 if path == '/mcp' else 404, {'error': 'Use POST /mcp.' if path == '/mcp' else 'Not found.'})
        except Problem as e:
            self.send(e.code, {'error': e.message})
        except (ValueError, TypeError):
            self.send(400, {'error': 'Invalid query.'})

    def do_POST(self):
        path = self.route()
        if path in ('/push', '/push/'):
            return self.push()
        if self.refused(write=True):
            self.close_connection = True
            return
        try:
            if path == '/mcp':
                if self.forwarded():
                    return self.send(403, {'error': 'MCP is box-only.'})
                out = rpc(self.body())
                return self.send(202 if out is None else 200, out)
            self.body_cache = self.body()
            if path == '/api/token/regenerate':
                return self.send(200, regenerate_token())
            if path == '/api/reset':
                return self.send(200, reset_data())
            if path == '/api/profile':
                return self.send(200, set_profile(self.body_cache))
            self.send(404, {'error': 'Not found.'})
        except Problem as e:
            self.close_connection = True
            self.send(e.code, {'error': e.message})
        except (ValueError, TypeError):
            self.close_connection = True
            self.send(400, {'error': 'Invalid request.'})

    def log_message(self, *a):
        pass


# ---- wizard.app-switches/1 ------------------------------------------------------------------------------------------
# Owner feature switches for the Tracker's Try it (wizard-os docs/APP_SWITCHES.md). Shared block: the same text ships in
# every Wizard app; `wam new` starts every app with it (wizard-os AGENTS.md: a new app repo ships it in its first PR). Every new feature ships behind a switch, off by
# default: append it to SWITCHES with the issue it delivers, e.g.
#   {'id': 'compact-header', 'name': 'Compact top bar', 'description': '...', 'default': False,
#    'issues': ['humanitylabs-org/<repo>#20']}
# and gate the feature on switch_on('compact-header'). State lives on the box (DATA_DIR/switches.json), so the app's
# page, the Tracker (through the App Manager) and the agent see one state. Each switch also lists `tried` (true once it
# was turned on, never reset) and `vote` ('up', 'down' or None) for the Try new features section (POST {id, vote}). GET/POST /api/switches, owner only, with
# X-Wizard-Switch: 1 and never a bearer or agent grant. An app with a platform owner-proof key (owner_proof in wizard.md,
# wizard-os spec/OWNER_PROOF.md) accepts only a valid signed proof: any process on the box can set the other headers.
# An app without one accepts the box's Tailscale Serve owner login, never a box-local host.
import hashlib as _sw_hashlib
import hmac as _sw_hmac
import json as _sw_json
import os as _sw_os
import re as _sw_re
import threading as _sw_threading
import time as _sw_time
from pathlib import Path as _SwPath
from urllib.parse import urlsplit as _sw_urlsplit

SWITCHES = []
_SW_CONTRACT = 'wizard.app-switches/1'
_SW_ROUTE = _sw_re.compile(r'(?:/[a-z0-9][a-z0-9-]{0,62})?/api/switches/?')
_SW_LOCAL = {'localhost', '127.0.0.1', '::1', '[::1]', '0.0.0.0'}
_sw_lock = _sw_threading.Lock()
_sw_nonces = {}
_SW_PROOF = _sw_re.compile(r'(\d{1,12})\.([0-9a-f]{48})\.([0-9a-f]{64})')


def _sw_file():
    return _SwPath(_sw_os.environ.get('WIZARD_SWITCHES_DIR') or DATA) / 'switches.json'


def _sw_saved():
    try:
        saved = _sw_json.loads(_sw_file().read_text())
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _sw_map(saved, key):
    m = saved.get(key)
    return m if isinstance(m, dict) else {}


def switches_doc():
    saved = _sw_saved()
    tried, votes = _sw_map(saved, '_tried'), _sw_map(saved, '_votes')

    def row(s):
        on = saved[s['id']] if isinstance(saved.get(s['id']), bool) else bool(s.get('default'))
        vote = votes.get(s['id'])
        return dict(s, on=on, tried=tried.get(s['id']) is True or (on and not s.get('default')),
                    vote=vote if vote in ('up', 'down') else None)
    return {'contract': _SW_CONTRACT, 'switches': [row(s) for s in SWITCHES]}


def switch_on(switch_id):
    return next((s['on'] for s in switches_doc()['switches'] if s['id'] == switch_id), False)


def _sw_set(switch_id, on=None, vote=False):
    """Save a flip (`on`) or a vote (`vote`: 'up', 'down' or None; False leaves it alone)."""
    with _sw_lock:
        ids = {s['id'] for s in SWITCHES}
        old = _sw_saved()
        saved = {k: v for k, v in old.items() if k in ids and isinstance(v, bool)}
        tried = {k: True for k, v in _sw_map(old, '_tried').items() if k in ids and v is True}
        votes = {k: v for k, v in _sw_map(old, '_votes').items() if k in ids and v in ('up', 'down')}
        if isinstance(on, bool):
            saved[switch_id] = on
            if on:
                tried[switch_id] = True
        if vote is None:
            votes.pop(switch_id, None)
        elif vote in ('up', 'down'):
            votes[switch_id] = vote
        if tried:
            saved['_tried'] = tried
        if votes:
            saved['_votes'] = votes
        f = _sw_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(_sw_json.dumps(saved))
        _sw_os.replace(tmp, f)
    return switches_doc()


def _sw_proof(h):
    """None when this app has no platform owner-proof key, else whether the request carries a valid, unused proof."""
    key_file = _sw_os.environ.get('WIZARD_OWNER_PROOF_KEY_FILE')
    if not key_file:
        return None
    try:
        with open(key_file, 'rb') as f:
            key = f.read(33)
    except OSError:
        return False                    # a key is named but unreadable: refuse, never fall back to headers
    app = _sw_os.environ.get('WIZARD_OWNER_PROOF_APP') or ''
    values = h.headers.get_all('X-Wizard-App-Owner-Proof') or []
    m = _SW_PROOF.fullmatch(values[0].strip()) if len(values) == 1 else None
    if len(key) != 32 or not app or not m or abs(_sw_time.time() - int(m.group(1))) > 30:
        return False
    msg = '\n'.join(('wizard-app-owner-v1', app, m.group(1), m.group(2), h.command, h.path)).encode()
    if not _sw_hmac.compare_digest(_sw_hmac.new(key, msg, _sw_hashlib.sha256).hexdigest(), m.group(3)):
        return False
    now = _sw_time.monotonic()
    with _sw_lock:
        for n in [n for n, until in _sw_nonces.items() if until < now]:
            del _sw_nonces[n]
        if m.group(2) in _sw_nonces:
            return False
        _sw_nonces[m.group(2)] = now + 60
    return True


def _sw_owner(h, write):
    hd = h.headers
    # A read from the app's own page (the shared Try new features section) may leave out X-Wizard-Switch: the browser's
    # Sec-Fetch-Site proves it is same-origin. Every write needs the header.
    page_read = not write and (hd.get('Sec-Fetch-Site') or '').lower() == 'same-origin'
    if hd.get('Authorization') or (hd.get('X-Wizard-Switch') != '1' and not page_read):
        return False
    proof = _sw_proof(h)
    if proof is not None:
        return proof
    if (hd.get('Sec-Fetch-Site') or 'same-origin').lower() not in ('same-origin', 'none'):
        return False
    host = (hd.get('Host') or '').strip().lower()
    name = host.split(']')[0] + ']' if host.startswith('[') else host.rsplit(':', 1)[0]
    if not name or name in _SW_LOCAL or '.' not in name:      # box-local and container hosts never prove the owner
        return False
    origin = hd.get('Origin')
    trusted = {o.strip() for o in (_sw_os.environ.get('WIZARD_TRUSTED_ORIGINS') or '').split(',') if o.strip()}
    if origin and _sw_urlsplit(origin).netloc.lower() != host and origin not in trusted:
        return False
    if write and not origin:
        return False
    logins = [x.strip() for x in (hd.get_all('Tailscale-User-Login') or [])]
    owners = {x.strip().lower() for x in (_sw_os.environ.get('WIZARD_OWNER_LOGINS') or '').split(',') if x.strip()}
    return len(logins) == 1 and '@' in logins[0] and (not owners or logins[0].lower() in owners)


def _sw_send(h, code, doc):
    body = _sw_json.dumps(doc).encode()
    h.send_response(code)
    h.send_header('Content-Type', 'application/json')
    h.send_header('Cache-Control', 'no-store')
    h.send_header('Content-Length', str(len(body)))
    h.end_headers()
    if h.command != 'HEAD':
        h.wfile.write(body)


def _sw_handle(h):
    """Serve /api/switches (or /<app>/api/switches) and return True; False for every other request."""
    if not _SW_ROUTE.fullmatch(_sw_urlsplit(h.path).path):
        return False
    if h.command in ('GET', 'HEAD'):
        if not _sw_owner(h, False):
            _sw_send(h, 403, {'error': "Only this Wizard's owner can see these switches.", 'code': 'owner_only'})
        else:
            _sw_send(h, 200, switches_doc())
        return True
    if not _sw_owner(h, True):
        _sw_send(h, 403, {'error': "Only this Wizard's owner can change these switches.", 'code': 'owner_only'})
        return True
    try:
        if (h.headers.get('Content-Type') or '').split(';')[0].strip() != 'application/json':
            raise ValueError
        size = int(h.headers.get('Content-Length') or '0')
        if size <= 0 or size > 4096:
            raise ValueError
        body = _sw_json.loads(h.rfile.read(size))
        if not isinstance(body, dict) or not isinstance(body.get('id'), str) or set(body) not in ({'id', 'on'}, {'id', 'vote'}) \
                or ('on' in body and not isinstance(body['on'], bool)) or ('vote' in body and body['vote'] not in ('up', 'down', None)):
            raise ValueError
    except (ValueError, TypeError):
        _sw_send(h, 400, {'error': 'Send JSON {"id": "...", "on": true|false} or {"id": "...", "vote": "up"|"down"|null}',
                          'code': 'invalid_input'})
        return True
    if body['id'] not in {s['id'] for s in SWITCHES}:
        _sw_send(h, 404, {'error': 'No such switch', 'code': 'unknown_switch'})
        return True
    try:
        _sw_send(h, 200, _sw_set(body['id'], on=body.get('on'), vote=body['vote'] if 'vote' in body else False))
    except OSError:
        _sw_send(h, 500, {'error': 'storage_failure'})
    return True


def wizard_switches_install(handler_cls):
    """Route the switch endpoint ahead of the app's own GET/HEAD/POST handlers."""
    for method in ('do_GET', 'do_HEAD', 'do_POST'):
        orig = getattr(handler_cls, method, None)
        if getattr(orig, '_wizard_switches', False):
            continue

        def wrapped(self, _orig=orig):
            if _sw_handle(self):
                return None
            if _orig is None:
                return self.send_error(501)
            return _orig(self)
        wrapped._wizard_switches = True
        setattr(handler_cls, method, wrapped)
    return handler_cls
# ---- end wizard.app-switches/1 ---------------------------------------------------------------------------------------


wizard_switches_install(Handler)


def main():
    receiver()
    c = db()
    try:
        with LOCK:
            c.execute('BEGIN IMMEDIATE')
            if _meta_get(c, 'schema', 1) < 2:
                # 0.2.0 remaps skin temperature: every stored day reads differently, so readers refetch them all
                if c.execute('SELECT 1 FROM days LIMIT 1').fetchone():
                    c.execute('UPDATE days SET changed_seq=?', (_seq_next(c),))
                _meta_set(c, 'schema', 2)
            if _meta_get(c, 'schema', 1) < 3:
                # 0.3.0: day load becomes active minutes from a per-minute HR histogram; build it for every day still
                # inside the raw-sample retention, then have readers refetch every day
                off = _offset(c)
                lo = int(time.time() - RAW_RETENTION_DAYS * 86400)
                days = {_local_day(r['ts'], off) for r in c.execute(
                    'SELECT DISTINCT (ts/3600)*3600 ts FROM samples WHERE stream=? AND ts>=?', (APPEND['hrSample']['code'], lo))}
                _refresh_hr_days(c, days, off, [None])
                if c.execute('SELECT 1 FROM days LIMIT 1').fetchone():
                    c.execute('UPDATE days SET changed_seq=?', (_seq_next(c),))
                _meta_set(c, 'schema', 3)
            prune(c, force=True)
            c.execute('COMMIT')
    finally:
        c.close()
    ThreadingHTTPServer((os.environ.get('BIND', '0.0.0.0'), int(PORT)), Handler).serve_forever()


if __name__ == '__main__':
    main()
