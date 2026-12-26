"""Alert state for bots: tell once, remind daily until acknowledged.

Events and open issues from the dashboard collapse into alerts keyed by a fingerprint, so a stream of identical
errors is one alert with a count. `claim()` returns what is due and marks it told:

- new: never told.
- reminder: told 24 h or more ago and still not acknowledged.
- recurred: acknowledged, then it happened again; told at most once a day.
- resolved: an open issue cleared before anyone acknowledged it; told once, then closed.
"""
from collections import deque
from contextlib import contextmanager
import hashlib
import os
import sqlite3
import sys
from threading import Lock
import time
from pathlib import Path

REMIND_SECONDS = 86400
DEFAULT_LIMIT = None
CLOSED_RETENTION_SECONDS = 30 * 86400
CLAIM_BATCH_SIZE = 256
# Standing issues must last this long before anyone is told, so routine cooldowns and restarts stay quiet.
ISSUE_GRACE = {"error": 120, "warning": 600}
# Sign-in state is tracked as a standing issue; the matching events would only duplicate it.
COVERED_BY_ISSUES = {"sign_in_required", "sign_in_restored"}
ISSUE_PREFIX = "issue:"


def alert_id(fingerprint):
    return hashlib.sha256(fingerprint.encode()).hexdigest()[:12]


def fingerprint(event):
    kind = event["kind"]
    if kind == "request_error":
        parts = (event.get("provider", ""), event.get("account", ""), event.get("model", ""), str(event.get("status", "")))
        return "request_error:" + ":".join(parts)
    if kind == "client_version_rejected":
        return f"client_version_rejected:{event.get('provider', '')}:{event.get('model', '')}:{event.get('client', '')}"
    if kind == "speed_fallback":
        return "speed_fallback"
    if kind in ("sign_in_required", "sign_in_restored"):
        return f"sign_in_required:{event.get('provider', '')}:{event.get('account', '')}"
    if kind == "failed":
        return f"sign_in_failed:{event.get('provider', '')}:{event.get('account', '')}"
    return f"{kind}:{event.get('id', '')}"


def issue_fingerprint(issue):
    return f"{ISSUE_PREFIX}{issue['kind']}:{issue.get('provider', '')}:{issue.get('account', '')}"


class Alerts:
    # Clearing an acknowledged problem finishes it; an unacknowledged one gets a single "resolved" notice.
    RESOLVE = "UPDATE alerts SET open = 0, resolved_at = ?, closed = CASE WHEN acked_at IS NOT NULL THEN 1 ELSE closed END WHERE fingerprint = ?"

    def __init__(self, state):
        self.path = Path(state) / "alerts.sqlite3"
        self.lock = Lock()
        self._claim_lock = Lock()
        self._db = None
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.path.chmod(0o600)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS alerts (
                    fingerprint TEXT PRIMARY KEY, id TEXT NOT NULL, kind TEXT NOT NULL, severity TEXT NOT NULL,
                    message TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', count INTEGER NOT NULL DEFAULT 0,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL, open INTEGER NOT NULL DEFAULT 1,
                    resolved_at REAL, notified_at REAL, acked_at REAL, closed INTEGER NOT NULL DEFAULT 0);
                DROP INDEX IF EXISTS alerts_closed_acked_sev_seen;
                CREATE INDEX IF NOT EXISTS alerts_open
                    ON alerts(severity, last_seen) WHERE closed = 0;
                CREATE INDEX IF NOT EXISTS alerts_unacked
                    ON alerts(severity, last_seen) WHERE closed = 0 AND acked_at IS NULL;
                CREATE INDEX IF NOT EXISTS alerts_id ON alerts(id);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)

    def _open(self):
        if self._db is None:
            db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA cache_size = -256")
            db.execute("PRAGMA journal_size_limit = 4194304")
            db.execute("PRAGMA busy_timeout = 10000")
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

    def __del__(self):
        db = getattr(self, "_db", None)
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
                with db:
                    yield db
            except sqlite3.Error as error:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                    if self._db is db:
                        self._db = None
                raise OSError("Alert storage is temporarily unavailable.") from error

    @staticmethod
    def _prune_db(db, now, max_age_seconds):
        cutoff = now - max_age_seconds
        return db.execute(
            """DELETE FROM alerts WHERE closed = 1
               AND MAX(COALESCE(resolved_at, 0), COALESCE(acked_at, 0), COALESCE(notified_at, 0), last_seen) < ?""",
            (cutoff,),
        ).rowcount

    def prune(self, now=None, max_age_seconds=CLOSED_RETENTION_SECONDS):
        """Explicitly remove closed alerts older than max_age_seconds (default 30 days)."""
        now = time.time() if now is None else now
        with self.connect() as db:
            return self._prune_db(db, now, max_age_seconds)

    def cursor(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM metadata WHERE key = 'cursor'").fetchone()
            return float(row["value"]) if row else time.time() - 3600

    def _upsert(self, db, key, kind, severity, message, url, seen, count):
        row = db.execute("SELECT * FROM alerts WHERE fingerprint = ?", (key,)).fetchone()
        if row is None:
            db.execute("""INSERT INTO alerts (fingerprint, id, kind, severity, message, url, count, first_seen, last_seen)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (key, alert_id(key), kind, severity, message, url, count, seen, seen))
            return
        reopened = row["closed"] or not row["open"]
        if count == 0 and not reopened:
            # A standing issue that is still standing: refresh the wording, but it hasn't happened "again".
            db.execute("UPDATE alerts SET severity = ?, message = ? WHERE fingerprint = ?", (severity, message, key))
            return
        db.execute("""UPDATE alerts SET kind = ?, severity = ?, message = ?, url = CASE WHEN ? != '' THEN ? ELSE url END,
                          count = count + ?, last_seen = MAX(last_seen, ?), open = 1, resolved_at = NULL,
                          closed = 0, first_seen = CASE WHEN ? THEN ? ELSE first_seen END,
                          acked_at = CASE WHEN ? THEN NULL ELSE acked_at END,
                          notified_at = CASE WHEN ? THEN NULL ELSE notified_at END
                      WHERE fingerprint = ?""",
                   (kind, severity, message, url, url, count, seen, reopened, seen, bool(row["closed"]), bool(row["closed"]), key))

    def record(self, feed, now=None):
        """Fold one /api/events result into alert state and advance the cursor."""
        now = time.time() if now is None else now
        with self.connect() as db:
            for event in reversed(feed.get("events", [])):
                if event["kind"] in COVERED_BY_ISSUES:
                    continue
                key = fingerprint(event)
                self._upsert(db, key, event["kind"], event["severity"], event["message"], event.get("url", ""),
                             event.get("recorded_at", now), 1)
            current = set()
            for issue in feed.get("open_issues", []):
                key = issue_fingerprint(issue)
                current.add(key)
                self._upsert(db, key, issue["kind"], issue["severity"], issue["message"], "", now, 0)
            for row in db.execute("SELECT fingerprint FROM alerts WHERE fingerprint LIKE ? AND open = 1 AND closed = 0",
                                  (ISSUE_PREFIX + "%",)).fetchall():
                if row["fingerprint"] not in current:
                    db.execute(self.RESOLVE, (now, row["fingerprint"]))
            db.execute("INSERT OR REPLACE INTO metadata VALUES ('cursor', ?)", (str(feed.get("cursor", now)),))

    @staticmethod
    def _view(row, reason=None):
        item = {"id": row["id"], "kind": sys.intern(row["kind"]), "severity": sys.intern(row["severity"]),
                "message": row["message"], "count": row["count"], "first_seen": row["first_seen"],
                "last_seen": row["last_seen"], "open": bool(row["open"]), "resolved_at": row["resolved_at"],
                "notified_at": row["notified_at"], "acknowledged": row["acked_at"] is not None, "url": row["url"]}
        if reason:
            item["reason"] = reason
        return item

    def _reason(self, row, now):
        if row["closed"]:
            return None
        told_long_ago = row["notified_at"] is None or now - row["notified_at"] >= REMIND_SECONDS
        grace = ISSUE_GRACE.get(row["severity"], 600)
        if not row["open"] and row["acked_at"] is None:
            if row["notified_at"] is not None:
                return "resolved"
            # Never told. Inside its grace that's a routine blip; past it, it was due but nobody claimed (the bot
            # couldn't reach the hub), so it's told once rather than lost.
            lasted = (row["resolved_at"] or now) - row["first_seen"]
            return "resolved" if row["fingerprint"].startswith(ISSUE_PREFIX) and lasted >= grace else None
        if row["acked_at"] is not None:
            return "recurred" if row["last_seen"] > row["acked_at"] and told_long_ago else None
        if row["notified_at"] is None:
            standing = row["fingerprint"].startswith(ISSUE_PREFIX)
            if standing and now - row["first_seen"] < grace:
                return None
            return "new"
        return "reminder" if told_long_ago else None

    def _open_reader(self):
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = None
            db.execute("PRAGMA cache_size = -256")
            db.execute("PRAGMA temp_store = FILE")
            db.execute("PRAGMA busy_timeout = 10000")
            return db
        except sqlite3.Error as error:
            raise OSError("Alert storage is temporarily unavailable.") from error

    def iter_pending(self, limit=None):
        """Stream all unacknowledged alerts from SQLite in O(1) RAM; no side effects."""
        return _PendingStream(self, limit=limit)

    def claim_stream(self, now=None, limit=None, batch_size=CLAIM_BATCH_SIZE):
        """Stream due alerts in O(1) RAM with batched atomic commits."""
        return ClaimStream(self, now=now, limit=limit, batch_size=batch_size)

    def claim(self, now=None, limit=None):
        """Alerts due to be told now. Marks them told, so each is returned once per day at most."""
        with self.claim_stream(now=now, limit=limit) as stream:
            due = list(stream)
            return {"generated_at": stream.generated_at, "alerts": due, "unacknowledged": stream.unacknowledged}

    def unacknowledged_count(self):
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM alerts WHERE closed = 0 AND acked_at IS NULL AND notified_at IS NOT NULL").fetchone()[0]

    def pending(self, limit=None):
        """Everything told but not yet acknowledged; no side effects."""
        with self.iter_pending(limit=limit) as stream:
            return list(stream)

    def acknowledge(self, ids=None, everything=False, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            if everything:
                changed = db.execute("UPDATE alerts SET acked_at = ? WHERE closed = 0 AND acked_at IS NULL "
                                     "AND notified_at IS NOT NULL", (now,)).rowcount
            else:
                ids = [str(item) for item in (ids or []) if isinstance(item, str)][:200]
                changed = 0
                for identifier in ids:
                    changed += db.execute("UPDATE alerts SET acked_at = ? WHERE id = ? AND closed = 0", (now, identifier)).rowcount
            # Acknowledged alerts whose problem is already gone are finished.
            db.execute("UPDATE alerts SET closed = 1 WHERE acked_at IS NOT NULL AND open = 0")
        return {"acknowledged": changed}


class _PendingStream:
    """O(1)-RAM SQLite cursor iterator for Alerts.iter_pending()."""
    __slots__ = ("_db", "_cursor")

    def __init__(self, alerts, limit=None):
        self._db = None
        self._cursor = None
        cap = None if limit is None else max(0, int(limit))
        if cap == 0:
            return
        db = alerts._open_reader()
        cursor = None
        try:
            cursor = db.cursor()
            sql = (
                "SELECT id, kind, severity, message, count, first_seen, last_seen, "
                "open, resolved_at, notified_at, acked_at, url "
                "FROM alerts WHERE closed = 0 AND acked_at IS NULL "
                "ORDER BY severity = 'error' DESC, last_seen DESC"
            )
            if cap is None:
                cursor.execute(sql)
            else:
                cursor.execute(sql + " LIMIT ?", (cap,))
            self._db = db
            self._cursor = cursor
        except sqlite3.Error as error:
            if cursor is not None:
                try:
                    cursor.close()
                except sqlite3.Error:
                    pass
            try:
                db.close()
            except sqlite3.Error:
                pass
            raise OSError("Alert storage is temporarily unavailable.") from error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        cursor, db = self._cursor, self._db
        self._cursor = None
        self._db = None
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if db is not None:
            try:
                db.close()
            except Exception:
                pass

    def __del__(self):
        self.close()

    def __iter__(self):
        return self

    def __next__(self):
        cursor = self._cursor
        if cursor is None:
            raise StopIteration
        try:
            row = cursor.fetchone()
        except sqlite3.Error as error:
            self.close()
            raise OSError("Alert storage is temporarily unavailable.") from error
        if row is None:
            self.close()
            raise StopIteration
        return {
            "id": row[0], "kind": sys.intern(row[1]), "severity": sys.intern(row[2]),
            "message": row[3], "count": row[4], "first_seen": row[5], "last_seen": row[6],
            "open": bool(row[7]), "resolved_at": row[8], "notified_at": row[9],
            "acknowledged": row[10] is not None, "url": row[11],
        }


class ClaimStream:
    """O(1)-RAM batched-commit streaming claim iterator for Alerts.claim_stream()."""
    __slots__ = (
        "_alerts", "generated_at", "_cap", "_batch_size", "_emitted",
        "_db", "_cursor", "_locked", "_exhausted", "_buffer", "_unacknowledged",
    )

    def __init__(self, alerts, now=None, limit=None, batch_size=CLAIM_BATCH_SIZE):
        self._alerts = alerts
        self.generated_at = time.time() if now is None else now
        self._cap = None if limit is None else max(0, int(limit))
        self._batch_size = max(1, int(batch_size))
        self._emitted = 0
        self._db = None
        self._cursor = None
        self._locked = False
        self._exhausted = False
        self._buffer = deque()
        self._unacknowledged = None

        if self._cap == 0:
            self._unacknowledged = alerts.unacknowledged_count()
            self._exhausted = True
            return

        alerts._claim_lock.acquire()
        self._locked = True
        try:
            db = alerts._open_reader()
            try:
                db.row_factory = sqlite3.Row
                cursor = db.execute(
                    """SELECT * FROM alerts
                       WHERE closed = 0 AND (open = 0 OR notified_at IS NULL OR notified_at <= ?)
                       ORDER BY severity = 'error' DESC, last_seen DESC""",
                    (self.generated_at - REMIND_SECONDS,),
                )
                self._db = db
                self._cursor = cursor
            except sqlite3.Error as error:
                try:
                    db.close()
                except sqlite3.Error:
                    pass
                raise OSError("Alert storage is temporarily unavailable.") from error
        except BaseException:
            self.close()
            raise

    @property
    def unacknowledged(self):
        if self._unacknowledged is None:
            return self._alerts.unacknowledged_count()
        return self._unacknowledged

    def _release_resources(self):
        cursor, db = self._cursor, self._db
        self._cursor = None
        self._db = None
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        if self._locked:
            self._locked = False
            try:
                self._alerts._claim_lock.release()
            except RuntimeError:
                pass

    def close(self):
        self._buffer.clear()
        self._exhausted = True
        self._release_resources()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        self._release_resources()

    def _commit_batch(self, to_close, to_resolve, to_notify, compute_unacked=False):
        with self._alerts.connect() as db:
            if to_close:
                db.executemany(
                    "UPDATE alerts SET closed = 1 WHERE fingerprint = ? AND open = 0 AND notified_at IS NULL",
                    to_close,
                )
            if to_resolve:
                db.executemany(
                    "UPDATE alerts SET notified_at = ?, closed = CASE WHEN open = 0 THEN 1 ELSE closed END WHERE fingerprint = ?",
                    to_resolve,
                )
            if to_notify:
                db.executemany("UPDATE alerts SET notified_at = ? WHERE fingerprint = ?", to_notify)
            if compute_unacked:
                self._unacknowledged = db.execute(
                    "SELECT count(*) FROM alerts WHERE closed = 0 AND acked_at IS NULL AND notified_at IS NOT NULL"
                ).fetchone()[0]

    def _fill_batch(self):
        if self._exhausted or self._cursor is None:
            return
        due_batch = []
        to_close = []
        to_resolve = []
        to_notify = []
        try:
            while len(due_batch) < self._batch_size:
                if self._cap is not None and self._emitted + len(due_batch) >= self._cap:
                    self._exhausted = True
                    break
                row = self._cursor.fetchone()
                if row is None:
                    self._exhausted = True
                    break
                reason = self._alerts._reason(row, self.generated_at)
                if reason is None:
                    # Cleared before anyone was told: nothing worth saying.
                    if not row["open"] and row["notified_at"] is None:
                        to_close.append((row["fingerprint"],))
                        if len(to_close) >= self._batch_size:
                            self._commit_batch(to_close, to_resolve, to_notify)
                            to_close.clear()
                    continue
                due_batch.append(self._alerts._view(row, reason))
                if reason == "resolved":
                    to_resolve.append((self.generated_at, row["fingerprint"]))
                else:
                    to_notify.append((self.generated_at, row["fingerprint"]))
            if to_close or to_resolve or to_notify or self._exhausted:
                self._commit_batch(to_close, to_resolve, to_notify, compute_unacked=self._exhausted)
        except sqlite3.Error as error:
            self.close()
            raise OSError("Alert storage is temporarily unavailable.") from error
        except BaseException:
            self.close()
            raise
        if self._exhausted:
            self._release_resources()
        self._buffer.extend(due_batch)

    def __iter__(self):
        return self

    def __next__(self):
        while not self._buffer:
            if self._exhausted:
                raise StopIteration
            self._fill_batch()
        self._emitted += 1
        return self._buffer.popleft()
