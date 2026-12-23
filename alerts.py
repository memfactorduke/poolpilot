"""Alert state for bots: tell once, remind daily until acknowledged.

Events and open issues from the dashboard collapse into alerts keyed by a fingerprint, so a stream of identical
errors is one alert with a count. `claim()` returns what is due and marks it told:

- new: never told.
- reminder: told 24 h or more ago and still not acknowledged.
- recurred: acknowledged, then it happened again; told at most once a day.
- resolved: an open issue cleared before anyone acknowledged it; told once, then closed.
"""
from contextlib import contextmanager
import hashlib
import math
import os
import sqlite3
import sys
from threading import Lock
import time
from pathlib import Path

REMIND_SECONDS = 86400
DEFAULT_LIMIT = 500
CLOSED_RETENTION_SECONDS = 30 * 86400
PRUNE_INTERVAL_SECONDS = 3600.0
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
        self._db = None
        self._last_prune = -math.inf
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.path.chmod(0o600)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS alerts (
                    fingerprint TEXT PRIMARY KEY, id TEXT NOT NULL, kind TEXT NOT NULL, severity TEXT NOT NULL,
                    message TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', count INTEGER NOT NULL DEFAULT 0,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL, open INTEGER NOT NULL DEFAULT 1,
                    resolved_at REAL, notified_at REAL, acked_at REAL, closed INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS alerts_closed_acked_sev_seen
                    ON alerts(closed, acked_at, severity, last_seen);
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
        """Remove closed alerts older than max_age_seconds (default 30 days)."""
        now = time.time() if now is None else now
        with self.connect() as db:
            deleted = self._prune_db(db, now, max_age_seconds)
            self._last_prune = time.monotonic()
            return deleted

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
            if time.monotonic() - self._last_prune >= PRUNE_INTERVAL_SECONDS:
                self._prune_db(db, now, CLOSED_RETENTION_SECONDS)
                self._last_prune = time.monotonic()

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

    def claim(self, now=None, limit=DEFAULT_LIMIT):
        """Alerts due to be told now. Marks them told, so each is returned once per day at most."""
        now = time.time() if now is None else now
        cap = None if limit is None else max(0, int(limit))
        due = []
        with self.connect() as db:
            if cap != 0:
                db.execute("BEGIN IMMEDIATE")
                to_close = []
                to_resolve = []
                to_notify = []
                cursor = db.execute(
                    """SELECT * FROM alerts
                       WHERE closed = 0 AND (open = 0 OR notified_at IS NULL OR notified_at <= ?)
                       ORDER BY severity = 'error' DESC, last_seen DESC""",
                    (now - REMIND_SECONDS,),
                )
                try:
                    for row in cursor:
                        reason = self._reason(row, now)
                        if reason is None:
                            # Cleared before anyone was told: nothing worth saying.
                            if not row["open"] and row["notified_at"] is None:
                                to_close.append((row["fingerprint"],))
                            continue
                        due.append(self._view(row, reason))
                        if reason == "resolved":
                            to_resolve.append((now, row["fingerprint"]))
                        else:
                            to_notify.append((now, row["fingerprint"]))
                        if cap is not None and len(due) >= cap:
                            break
                finally:
                    cursor.close()
                if to_close:
                    db.executemany("UPDATE alerts SET closed = 1 WHERE fingerprint = ?", to_close)
                if to_resolve:
                    db.executemany("UPDATE alerts SET notified_at = ?, closed = 1 WHERE fingerprint = ?", to_resolve)
                if to_notify:
                    db.executemany("UPDATE alerts SET notified_at = ? WHERE fingerprint = ?", to_notify)
            unacknowledged = db.execute(
                "SELECT count(*) FROM alerts WHERE closed = 0 AND acked_at IS NULL AND notified_at IS NOT NULL"
            ).fetchone()[0]
        return {"generated_at": now, "alerts": due, "unacknowledged": unacknowledged}

    def unacknowledged_count(self):
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM alerts WHERE closed = 0 AND acked_at IS NULL AND notified_at IS NOT NULL").fetchone()[0]

    def pending(self, limit=DEFAULT_LIMIT):
        """Everything told but not yet acknowledged; no side effects."""
        cap = None if limit is None else max(0, int(limit))
        if cap == 0:
            return []
        sql = """SELECT id, kind, severity, message, count, first_seen, last_seen,
                        open, resolved_at, notified_at, acked_at, url
                 FROM alerts WHERE closed = 0 AND acked_at IS NULL
                 ORDER BY severity = 'error' DESC, last_seen DESC"""
        with self.connect() as db:
            cursor = db.cursor()
            cursor.row_factory = None
            try:
                if cap is None:
                    cursor.execute(sql)
                else:
                    cursor.execute(sql + " LIMIT ?", (cap,))
                return [
                    {"id": row[0], "kind": sys.intern(row[1]), "severity": sys.intern(row[2]),
                     "message": row[3], "count": row[4], "first_seen": row[5], "last_seen": row[6],
                     "open": bool(row[7]), "resolved_at": row[8], "notified_at": row[9],
                     "acknowledged": row[10] is not None, "url": row[11]}
                    for row in cursor
                ]
            finally:
                cursor.close()

    def acknowledge(self, ids=None, everything=False, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            if everything:
                changed = db.execute("UPDATE alerts SET acked_at = ? WHERE closed = 0 AND acked_at IS NULL", (now,)).rowcount
            else:
                ids = [str(item) for item in (ids or []) if isinstance(item, str)][:200]
                changed = 0
                for identifier in ids:
                    changed += db.execute("UPDATE alerts SET acked_at = ? WHERE id = ? AND closed = 0", (now, identifier)).rowcount
            # Acknowledged alerts whose problem is already gone are finished.
            db.execute("UPDATE alerts SET closed = 1 WHERE acked_at IS NOT NULL AND open = 0")
        return {"acknowledged": changed}
