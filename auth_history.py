"""Persistent, credential-free sign-in events and observed token lifetimes."""
from contextlib import contextmanager
from datetime import datetime
import math
import os
import sqlite3
from threading import Lock
import time
import json


def timestamp(value):
    try:
        result = float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


class AuthHistory:
    def __init__(self, state):
        self.path = state / 'auth-history.sqlite3'
        self.lock = Lock()
        descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        os.chmod(self.path, 0o600)
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                    occurred_at REAL NOT NULL, observed_at REAL NOT NULL,
                    account_id TEXT, provider TEXT NOT NULL, label TEXT NOT NULL,
                    event TEXT NOT NULL, action TEXT NOT NULL, source TEXT NOT NULL,
                    attempt TEXT, expires_at REAL
                );
                CREATE INDEX IF NOT EXISTS events_account ON events(account_id, id);
                CREATE TABLE IF NOT EXISTS observations (account_id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value REAL NOT NULL);
            ''')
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

    @contextmanager
    def connect(self):
        with self.lock:
            try:
                db = sqlite3.connect(self.path, timeout=10)
                db.row_factory = sqlite3.Row
                with db:
                    yield db
            except sqlite3.Error as error:
                raise OSError('Sign-in history is temporarily unavailable.') from error
            finally:
                if 'db' in locals():
                    db.close()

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
                db.execute('INSERT OR REPLACE INTO observations VALUES (?, ?)', (identifier, json.dumps(current)))

    def summary(self):
        with self.connect() as db:
            rows = db.execute('''SELECT account_id,
                sum(event = 'completed' AND action = 'reauth' AND observed_at >= ?) AS reauth_count_30d,
                max(CASE WHEN event = 'completed' THEN occurred_at END) AS last_sign_in_at,
                max(CASE WHEN event = 'completed' AND action = 'reauth' THEN occurred_at END) AS last_reauthenticated_at,
                sum(event = 'sign_in_required' AND observed_at >= ?) AS sign_in_required_count_30d
                FROM events WHERE account_id IS NOT NULL GROUP BY account_id''',
                              (time.time() - 30 * 86400, time.time() - 30 * 86400)).fetchall()
            summary = {row['account_id']: dict(row) for row in rows}
            for row in db.execute('SELECT * FROM observations'):
                summary.setdefault(row['account_id'], {}).update(json.loads(row['data']))
            started = db.execute("SELECT value FROM metadata WHERE key = 'tracking_started_at'").fetchone()[0]
        return summary, started

    def alerts(self, since):
        """Sign-in changes worth telling someone about, recorded after `since`."""
        with self.connect() as db:
            rows = db.execute('''SELECT id, occurred_at, observed_at, provider, label, event FROM events
                WHERE observed_at > ? AND event IN ('sign_in_required', 'sign_in_restored', 'failed')
                ORDER BY id DESC LIMIT 100''', (since,)).fetchall()
            return [dict(row) for row in rows]

    def events(self, account='', before=0):
        with self.connect() as db:
            rows = db.execute('''SELECT id, occurred_at, observed_at, account_id, provider, label,
                event, action, source, expires_at FROM events
                WHERE (? = '' OR account_id = ?) AND (? = 0 OR id < ?)
                ORDER BY id DESC LIMIT 50''', (account, account, before, before)).fetchall()
            return [dict(row) for row in rows]
