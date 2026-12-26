"""Persistent, credential-free sign-in events and observed token lifetimes."""
from contextlib import contextmanager
from datetime import datetime
import math
import os
import re
import sqlite3
from threading import Lock
import time
import json


def iso_datetime(value):
    """Read an ISO time from the proxy or a provider. Go drops the trailing zeros of a fraction and can write nine
    digits, while Python 3.9 reads only three or six. Raises ValueError for anything else."""
    return datetime.fromisoformat(re.sub(r'\.(\d+)', lambda digits: '.' + digits[1][:6].ljust(6, '0'),
                                         value.replace('Z', '+00:00'), count=1))


def timestamp(value):
    try:
        result = float(value) if isinstance(value, (int, float)) else iso_datetime(value).timestamp()
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def refresh_cause(error):
    """The provider's own code and message from the proxy's last failed token refresh."""
    if not isinstance(error, dict):
        return None
    message = str(error.get('message') or '')
    inner = {}
    if '{' in message:
        try:
            inner = json.loads(message[message.index('{'):]).get('error') or {}
        except (ValueError, AttributeError):
            inner = {}
    inner_code = inner.get('code') if isinstance(inner, dict) else None
    code = error.get('code') or (inner_code if inner_code and not str(inner_code).startswith('[') else None)
    text = inner.get('message') if isinstance(inner, dict) and inner.get('message') else message
    return {'code': str(code)[:80] if code else None, 'http_status': error.get('http_status'), 'message': str(text)[:300]}


ROUTINE_RETENTION_SECONDS = 90 * 86400
ROUTINE_EVENTS = ('token_refreshed', 'token_expiry_updated', 'access_token_expired')
SUMMARY_CACHE_TTL = 300.0
PRUNE_BATCH_LIMIT = 5000


class AuthHistory:
    def __init__(self, state):
        self.path = state / 'auth-history.sqlite3'
        self.lock = Lock()
        self._db = None
        self._version = 0
        self._summary_cache = None
        self._summary_cached_at = 0.0
        descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        os.chmod(self.path, 0o600)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                    occurred_at REAL NOT NULL, observed_at REAL NOT NULL,
                    account_id TEXT, provider TEXT NOT NULL, label TEXT NOT NULL,
                    event TEXT NOT NULL, action TEXT NOT NULL, source TEXT NOT NULL,
                    attempt TEXT, expires_at REAL
                );
                CREATE INDEX IF NOT EXISTS events_account ON events(account_id, id);
                CREATE INDEX IF NOT EXISTS events_attempt ON events(attempt);
                CREATE INDEX IF NOT EXISTS events_observed_at ON events(observed_at);
                CREATE INDEX IF NOT EXISTS events_lifecycle
                    ON events(account_id, event, action, observed_at, occurred_at)
                    WHERE account_id IS NOT NULL AND event IN ('completed', 'sign_in_required');
                CREATE INDEX IF NOT EXISTS events_alerts
                    ON events(observed_at, id)
                    WHERE event IN ('sign_in_required', 'sign_in_restored', 'failed');
                CREATE TABLE IF NOT EXISTS observations (account_id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value REAL NOT NULL);
            ''')
            if 'detail' not in {row['name'] for row in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN detail TEXT')
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('tracking_started_at', ?)", (time.time(),))
            # An old process cannot confirm the outcome of its in-memory OAuth sessions.
            pending = db.execute("""
                SELECT * FROM events started WHERE event = 'started' AND NOT EXISTS (
                    SELECT 1 FROM events ended WHERE ended.attempt = started.attempt
                    AND ended.event IN ('completed', 'failed', 'cancelled', 'expired', 'interrupted'))
            """).fetchall()
            for row in pending:
                self.insert(db, 'attempt:' + row['attempt'] + ':interrupted', time.time(), row['account_id'],
                            row['provider'], row['label'], 'interrupted', row['action'], row['source'], row['attempt'])

    def _open(self):
        if self._db is None:
            db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('PRAGMA cache_size = -256')
            db.execute('PRAGMA journal_size_limit = 4194304')
            db.execute('PRAGMA busy_timeout = 10000')
            self._db = db
        return self._db

    def close(self):
        with self.lock:
            if self._db is not None:
                try:
                    self._db.close()
                except sqlite3.Error:
                    pass
                self._db = None
            self._summary_cache = None

    def __del__(self):
        db = getattr(self, '_db', None)
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
            self._db = None

    @contextmanager
    def connect(self):
        with self.lock:
            db = None
            try:
                db = self._open()
                before = db.total_changes
                with db:
                    yield db
                if db.total_changes != before:
                    self._version += 1
                    self._summary_cache = None
            except sqlite3.Error as error:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                    if self._db is db:
                        self._db = None
                self._summary_cache = None
                raise OSError('Sign-in history is temporarily unavailable.') from error

    @staticmethod
    def _prune_db(db, now, max_age_seconds, batch_limit=None):
        cutoff = now - max_age_seconds
        placeholders = ','.join('?' * len(ROUTINE_EVENTS))
        if batch_limit is not None:
            return db.execute(
                f'''DELETE FROM events WHERE id IN (
                    SELECT id FROM events WHERE observed_at < ? AND event IN ({placeholders}) LIMIT ?
                )''',
                (cutoff, *ROUTINE_EVENTS, batch_limit),
            ).rowcount
        deleted = 0
        while True:
            removed = db.execute(
                f'''DELETE FROM events WHERE id IN (
                    SELECT id FROM events WHERE observed_at < ? AND event IN ({placeholders}) LIMIT ?
                )''',
                (cutoff, *ROUTINE_EVENTS, PRUNE_BATCH_LIMIT),
            ).rowcount
            deleted += removed
            if removed < PRUNE_BATCH_LIMIT:
                return deleted

    def prune(self, now=None, max_age_seconds=ROUTINE_RETENTION_SECONDS, batch_limit=None):
        """Explicitly delete old routine token-refresh events while keeping sign-in lifecycle history."""
        now = time.time() if now is None else now
        with self.connect() as db:
            return self._prune_db(db, now, max_age_seconds, batch_limit=batch_limit)

    @staticmethod
    def insert(db, key, occurred, account, provider, label, event, action='observation', source='proxy', attempt=None, expires=None):
        db.execute('''INSERT OR IGNORE INTO events
            (event_key, occurred_at, observed_at, account_id, provider, label, event, action, source, attempt, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                   (key, occurred, time.time(), account, provider, label, event, action, source, attempt, expires))

    def record(self, attempt, event, account, provider, label, action, source, expires=None):
        with self.connect() as db:
            if account and event == 'completed' and action == 'add' and db.execute(
                '''SELECT 1 FROM events seen JOIN events started ON started.event_key = ?
                   WHERE seen.account_id = ? AND seen.event = 'observed' AND seen.id < started.id
                   LIMIT 1''', (f'attempt:{attempt}:started', account)
            ).fetchone():
                action = 'reauth'
            self.insert(db, f'attempt:{attempt}:{event}', time.time(), account, provider, label,
                        event, action, source, attempt, expires)
            if account and event == 'completed':
                db.execute('UPDATE events SET account_id = ?, action = ? WHERE attempt = ?', (account, action, attempt))

    def observe(self, accounts, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            for account in accounts:
                if account['provider'] not in {'codex', 'claude'}:
                    continue
                identifier = account['id']
                previous = db.execute('SELECT data FROM observations WHERE account_id = ?', (identifier,)).fetchone()
                old = json.loads(previous['data']) if previous else {}
                expiry = timestamp(account.get('access_token_expires_at'))
                refreshed = timestamp(account.get('last_refresh'))
                required = bool(account.get('requires_sign_in'))
                since = old.get('sign_in_required_since') if old.get('requires_sign_in') else None
                if required and not since:
                    since = timestamp(account.get('sign_in_required_at')) or now
                cause = refresh_cause(account.get('refresh_error')) if required else None
                current = {'access_token_expires_at': expiry, 'last_refresh': refreshed,
                           'requires_sign_in': required, 'sign_in_required_since': since if required else None}
                events = []
                if previous is None:
                    events.append(('observed', now, 'initial', expiry))
                if expiry and expiry != old.get('access_token_expires_at'):
                    events.append(('token_expiry_updated', now, str(expiry), expiry))
                if expiry and expiry <= now:
                    events.append(('access_token_expired', expiry, str(expiry), expiry))
                if refreshed and refreshed != old.get('last_refresh'):
                    events.append(('token_refreshed', refreshed, str(refreshed), expiry))
                if required and (not old.get('requires_sign_in') or since != old.get('sign_in_required_since')):
                    events.append(('sign_in_required', since, str(since), expiry))
                if previous and old.get('requires_sign_in') and not required:
                    events.append(('sign_in_restored', now, str(old.get('sign_in_required_since')), expiry))
                for event, occurred, version, expires in events:
                    self.insert(db, f'observation:{identifier}:{event}:{version}', occurred, identifier,
                                account['provider'], account['label'], event, expires=expires)
                if cause:
                    # The flag can arrive a pass before the reason, so fill the reason in once it shows up.
                    signed_in = db.execute('''SELECT max(occurred_at) FROM events WHERE account_id = ?
                        AND event = 'completed' AND occurred_at <= ?''', (identifier, since)).fetchone()[0]
                    previous_out = db.execute('''SELECT max(occurred_at) FROM events WHERE account_id = ?
                        AND event = 'sign_in_required' AND occurred_at < ?''', (identifier, since)).fetchone()[0]
                    detail = {**cause, 'last_good_request_at': timestamp(account.get('last_good_request_at')),
                              'last_refresh_at': refreshed, 'signed_in_at': signed_in,
                              'previous_sign_out_at': previous_out}
                    db.execute('UPDATE events SET detail = ? WHERE event_key = ? AND detail IS NULL',
                               (json.dumps(detail), f'observation:{identifier}:sign_in_required:{since}'))
                if previous is None or current != old:
                    db.execute('INSERT OR REPLACE INTO observations VALUES (?, ?)', (identifier, json.dumps(current)))

    def summary(self):
        with self.lock:
            cached = self._summary_cache
            if cached is not None and (time.monotonic() - self._summary_cached_at) < SUMMARY_CACHE_TTL:
                summary_map, started = cached
                return {account_id: dict(data) for account_id, data in summary_map.items()}, started
        with self.connect() as db:
            cutoff = time.time() - 30 * 86400
            rows = db.execute('''SELECT account_id,
                sum(event = 'completed' AND action = 'reauth' AND observed_at >= ?) AS reauth_count_30d,
                max(CASE WHEN event = 'completed' THEN occurred_at END) AS last_sign_in_at,
                max(CASE WHEN event = 'completed' AND action = 'reauth' THEN occurred_at END) AS last_reauthenticated_at,
                sum(event = 'sign_in_required' AND observed_at >= ?) AS sign_in_required_count_30d
                FROM events
                WHERE account_id IS NOT NULL AND event IN ('completed', 'sign_in_required')
                GROUP BY account_id''',
                              (cutoff, cutoff)).fetchall()
            summary = {row['account_id']: dict(row) for row in rows}
            for row in db.execute('SELECT * FROM observations'):
                account_id = row['account_id']
                entry = summary.setdefault(account_id, {
                    'account_id': account_id,
                    'reauth_count_30d': 0,
                    'last_sign_in_at': None,
                    'last_reauthenticated_at': None,
                    'sign_in_required_count_30d': 0,
                })
                entry.update(json.loads(row['data']))
            started = db.execute("SELECT value FROM metadata WHERE key = 'tracking_started_at'").fetchone()[0]
            self._summary_cache = (summary, started)
            self._summary_cached_at = time.monotonic()
            return {account_id: dict(data) for account_id, data in summary.items()}, started

    def alerts(self, since):
        """Sign-in changes worth telling someone about, recorded after `since`."""
        with self.connect() as db:
            rows = db.execute('''SELECT id, occurred_at, observed_at, provider, label, event, detail FROM events
                WHERE observed_at > ? AND event IN ('sign_in_required', 'sign_in_restored', 'failed')
                ORDER BY +id DESC LIMIT 100''', (since,)).fetchall()
            return [self.row(row) for row in rows]

    def events(self, account='', before=0):
        with self.connect() as db:
            rows = db.execute('''SELECT id, occurred_at, observed_at, account_id, provider, label,
                event, action, source, expires_at, detail FROM events
                WHERE (? = '' OR account_id = ?) AND (? = 0 OR id < ?)
                ORDER BY id DESC LIMIT 50''', (account, account, before, before)).fetchall()
            return [self.row(row) for row in rows]

    @staticmethod
    def row(row):
        result = dict(row)
        result['detail'] = json.loads(result['detail']) if result.get('detail') else None
        return result
