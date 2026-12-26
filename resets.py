"""Banked usage resets for Codex and Claude accounts.

ChatGPT gives some plans free "reset my usage limit" credits, and Anthropic gives Claude plans free limit resets
("grants"). Redeeming one puts the account's weekly and 5-hour windows back to full. The hub reads each account's
resets on a slow cadence and redeems one when an operator asks. It only ever uses a reset the account already has;
it never buys one.
"""
from collections.abc import Sequence
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import sys
import time
import uuid

from auth_history import iso_datetime
from reauth import ReauthError

CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CONSUME_URL = CREDITS_URL + "/consume"
# Claude Code reads its resets from the usage endpoint and claims one per organization, under the program
# Anthropic calls "cedar_ember".
# Without skip_spend the read also carries extra-usage spend, which routing needs (drain.paid_usage).
CLAUDE_STATUS_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"
CLAUDE_CLAIM_URL = "https://api.anthropic.com/api/organizations/{organization}/reset_rate_limits"
CLAUDE_PROGRAM = "cedar_ember"
CLAUDE_GRANT_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
POLL_SECONDS = 600
RETRY_SECONDS = 120  # a failed read is tried again this much sooner than a regular poll
MAX_CACHED_ACCOUNTS = 2048
OUTCOMES = {
    "already_redeemed": "That reset was already used. Refresh and try again.",
    "already_used": "That reset was already used. Refresh and try again.",
    "nothing_to_reset": "{label}'s usage doesn't need a reset right now, so the reset wasn't used.",
    "not_limited": "{label}'s usage doesn't need a reset right now, so the reset wasn't used.",
    "no_credit": "{label} has no banked resets.",
    "cooldown": "{label} used a reset a short while ago. Claude allows the next one later.",
}


def expiry_key(value):
    """Sort key for a credit's expiry: seconds since the epoch, unknown last."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return iso_datetime(value).timestamp()
        except ValueError:
            pass
    return math.inf


def available_credits(data):
    """The Codex credits the account can redeem now, soonest to expire first."""
    credits = [{"id": credit["id"], "title": credit.get("title") or "Usage reset",
                "expires_at": credit.get("expires_at")}
               for credit in (data.get("credits") or []) if isinstance(credit, dict)
               and credit.get("status") == "available" and credit.get("is_supported_by_plan", True)
               and isinstance(credit.get("id"), str) and credit["id"]]
    credits.sort(key=lambda credit: expiry_key(credit["expires_at"]))
    return credits


class GrantList(Sequence):
    """Lossless O(grants) sequence of reset uses with exact integer counts."""
    __slots__ = ("_entries", "_total")

    def __init__(self, entries=()):
        items = []
        total = 0
        for grant, count in entries:
            if count > 0:
                items.append((grant, count))
                total += count
        self._entries = tuple(items)
        self._total = total

    @property
    def grants(self):
        return self._entries

    def __len__(self):
        return self._total

    def __bool__(self):
        return self._total > 0

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(self._total)
            if step == 1:
                if start >= stop:
                    return GrantList()
                return self._slice_contiguous(start, stop)
            return [self[i] for i in range(start, stop, step)]
        if index < 0:
            index += self._total
        if index < 0 or index >= self._total:
            raise IndexError("GrantList index out of range")
        offset = index
        for grant, count in self._entries:
            if offset < count:
                return dict(grant)
            offset -= count
        raise IndexError("GrantList index out of range")

    def _slice_contiguous(self, start, stop):
        out = []
        pos = 0
        for grant, count in self._entries:
            end = pos + count
            if end > start and pos < stop:
                lo = max(pos, start)
                hi = min(end, stop)
                if hi > lo:
                    out.append((grant, hi - lo))
            pos = end
            if pos >= stop:
                break
        return GrantList(out)

    def __iter__(self):
        for grant, count in self._entries:
            for _ in range(count):
                yield dict(grant)

    def __eq__(self, other):
        if isinstance(other, GrantList):
            return self._entries == other._entries
        if isinstance(other, list):
            if len(other) != self._total:
                return False
            return all(a == b for a, b in zip(self, other))
        return NotImplemented

    def __repr__(self):
        return f"GrantList(total={self._total}, grants={len(self._entries)})"


def claude_grants(data):
    """The Claude resets the account holds that clear its weekly limit, Anthropic's next pick first.

    Full resets clear the 5-hour and weekly limits; weekly resets clear only the weekly one, which is the limit that
    keeps an account out for days. Fable resets (gives_back_weekly) only return what Fable used; fable_grants counts
    them on their own. Session resets only clear the 5-hour window, which refills on its own; the hub leaves them alone.
    """
    status = (data or {}).get("cedar_ember")
    if not isinstance(status, dict) or not status.get("eligible"):
        return GrantList()
    grants = [grant for grant in status.get("grants") or [] if isinstance(grant, dict)
              and isinstance(grant.get("id"), str) and CLAUDE_GRANT_ID.match(grant["id"])
              and not grant.get("paused") and not grant.get("gives_back_weekly")
              and "seven_day" in (grant.get("clears") or [])
              and isinstance(grant.get("resets_left"), int) and not isinstance(grant.get("resets_left"), bool)
              and grant["resets_left"] > 0]
    first = status.get("next_grant_id")
    grants.sort(key=lambda grant: (grant["id"] != first, expiry_key(grant.get("ends_at"))))
    entries = []
    for grant in grants:
        clears = list(grant["clears"])
        template = {"id": grant["id"], "title": grant.get("label") or "Limit reset",
                    "expires_at": grant.get("ends_at"), "clears": clears}
        entries.append((template, grant["resets_left"]))
    return GrantList(entries)


def fable_grants(data):
    """The Claude Fable resets the account holds, Anthropic's next pick first.

    A Fable reset (gives_back_weekly) refills the Fable weekly cap (seven_day_overage_included) and returns what Fable
    used to the weekly limit, without moving the weekly reset day. On Team seats it also clears the 5-hour window;
    on Max it doesn't. Each entry carries Anthropic's live percent_used, so a claim can be refused when there is
    nothing for it to refill.
    """
    status = (data or {}).get("cedar_ember")
    if not isinstance(status, dict) or not status.get("eligible"):
        return GrantList()
    grants = [grant for grant in status.get("grants") or [] if isinstance(grant, dict)
              and isinstance(grant.get("id"), str) and CLAUDE_GRANT_ID.match(grant["id"])
              and not grant.get("paused") and grant.get("gives_back_weekly") is True
              and isinstance(grant.get("resets_left"), int) and not isinstance(grant.get("resets_left"), bool)
              and grant["resets_left"] > 0]
    first = status.get("next_grant_id")
    grants.sort(key=lambda grant: (grant["id"] != first, expiry_key(grant.get("ends_at"))))
    entries = []
    for grant in grants:
        clears = [item for item in grant.get("clears") or [] if isinstance(item, str)]
        percent_used = grant["percent_used"] if isinstance(grant.get("percent_used"), dict) else {}
        template = {"id": grant["id"], "title": grant.get("label") or "Fable reset",
                    "expires_at": grant.get("ends_at"), "clears": clears, "fable": True,
                    "usable_now": grant.get("usable_now") is not False, "percent_used": percent_used}
        entries.append((template, grant["resets_left"]))
    return GrantList(entries)


def fable_refills(credit):
    """What claiming this Fable reset would give back now: "fable" and/or "session", or nothing.

    A limit Anthropic didn't report counts as having use, so a missing figure never blocks a claim."""
    used = credit.get("percent_used") or {}

    def spent(key):
        value = used.get(key)
        return not isinstance(value, (int, float)) or isinstance(value, bool) or value > 0
    refills = ["fable"] if spent("seven_day_overage_included") else []
    if "five_hour" in credit.get("clears", []) and spent("five_hour"):
        refills.append("session")
    return refills


def fable_summary(credits):
    """A Fable reset count for the row: how many, the soonest expiry, and whether they also clear the 5-hour window."""
    if isinstance(credits, GrantList):
        clears = any("five_hour" in grant["clears"] for grant, _ in credits._entries)
    else:
        clears = any("five_hour" in credit["clears"] for credit in credits)
    return {**summary(credits), "clears_session": clears}


def summary(credits):
    """What leaves the hub: a count and the soonest expiry. Credit IDs stay on the hub."""
    if isinstance(credits, GrantList):
        if not credits:
            return {"available": 0, "next_expiry": None}
        soonest = min((grant["expires_at"] for grant, _ in credits._entries), key=expiry_key)
        return {"available": len(credits), "next_expiry": soonest}
    if not credits:
        return {"available": 0, "next_expiry": None}
    available = sum(credit.get("count", 1) for credit in credits)
    soonest = min((credit["expires_at"] for credit in credits), key=expiry_key)
    return {"available": available, "next_expiry": soonest}


class BankedResets:
    def __init__(self, proxy, state_dir, hot_limit=MAX_CACHED_ACCOUNTS):
        self.proxy = proxy
        self.state_dir = Path(state_dir)
        self.log = self.state_dir / "resets.jsonl"
        self._spill_path = self.state_dir / "resets-cache.sqlite3"
        self._hot_limit = max(1, int(hot_limit))
        self.lock = Lock()
        self.redeem_lock = Lock()  # one redemption at a time, so two clicks can't spend two credits
        self.cache = {}  # hot LRU: account handle -> (monotonic time read, summary)
        self.fable = {}  # hot LRU: Claude account handle -> Fable reset summary
        self._db = None

    def _ensure_spill_locked(self):
        if self._db is None:
            os.close(os.open(self._spill_path, os.O_CREAT | os.O_WRONLY, 0o600))
            os.chmod(self._spill_path, 0o600)
            db = sqlite3.connect(self._spill_path, timeout=10, check_same_thread=False)
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA cache_size = -128")
            db.execute("PRAGMA journal_size_limit = 4194304")
            db.execute("PRAGMA busy_timeout = 10000")
            # Monotonic timestamps are process-local, so start fresh on each new BankedResets instance.
            with db:
                db.executescript("""
                    DROP TABLE IF EXISTS reset_cache;
                    DROP TABLE IF EXISTS fable_cache;
                    CREATE TABLE reset_cache (id TEXT PRIMARY KEY, polled_at REAL NOT NULL, data TEXT);
                    CREATE TABLE fable_cache (id TEXT PRIMARY KEY, data TEXT);
                """)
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

    def _get_cache_locked(self, identifier):
        hit = self.cache.get(identifier)
        if hit is not None:
            return hit
        if self._db is not None:
            row = self._db.execute("SELECT polled_at, data FROM reset_cache WHERE id = ?", (identifier,)).fetchone()
            if row is not None:
                return (row[0], json.loads(row[1]) if row[1] is not None else None)
        return None

    def _get_fable_locked(self, identifier):
        if identifier in self.fable:
            return self.fable[identifier]
        if self._db is not None:
            row = self._db.execute("SELECT data FROM fable_cache WHERE id = ?", (identifier,)).fetchone()
            if row is not None:
                return json.loads(row[0]) if row[0] is not None else None
        return None

    def due(self, identifier, now):
        with self.lock:
            entry = self._get_cache_locked(identifier)
            polled_at = entry[0] if entry is not None else -math.inf
            return now - polled_at >= POLL_SECONDS

    def summary_for(self, identifier):
        with self.lock:
            entry = self._get_cache_locked(identifier)
            return entry[1] if entry is not None else None

    def remember(self, identifier, value, now=None):
        ts = time.monotonic() if now is None else now
        with self.lock:
            self.cache.pop(identifier, None)
            self.cache[identifier] = (ts, value)
            if self._db is not None:
                with self._db:
                    self._db.execute("DELETE FROM reset_cache WHERE id = ?", (identifier,))
            if len(self.cache) > self._hot_limit:
                db = self._ensure_spill_locked()
                spilled = []
                while len(self.cache) > self._hot_limit:
                    evicted_id = next(iter(self.cache))
                    evicted_ts, evicted_val = self.cache.pop(evicted_id)
                    spilled.append((evicted_id, evicted_ts, None if evicted_val is None else json.dumps(evicted_val)))
                with db:
                    db.executemany("INSERT OR REPLACE INTO reset_cache (id, polled_at, data) VALUES (?, ?, ?)", spilled)

    def fable_for(self, identifier):
        with self.lock:
            return self._get_fable_locked(identifier)

    def remember_fable(self, identifier, value):
        with self.lock:
            self.fable.pop(identifier, None)
            self.fable[identifier] = value
            if self._db is not None:
                with self._db:
                    self._db.execute("DELETE FROM fable_cache WHERE id = ?", (identifier,))
            if len(self.fable) > self._hot_limit:
                db = self._ensure_spill_locked()
                spilled = []
                while len(self.fable) > self._hot_limit:
                    evicted_id = next(iter(self.fable))
                    evicted_val = self.fable.pop(evicted_id)
                    spilled.append((evicted_id, None if evicted_val is None else json.dumps(evicted_val)))
                with db:
                    db.executemany("INSERT OR REPLACE INTO fable_cache (id, data) VALUES (?, ?)", spilled)

    def prune(self, active_ids):
        """Drop cached entries for credentials no longer present in the pool."""
        keep = set(active_ids)
        if not keep:
            return 0
        with self.lock:
            removed = 0
            for store in (self.cache, self.fable):
                stale = [key for key in store if key not in keep]
                for key in stale:
                    del store[key]
                removed += len(stale)
            if self._db is not None:
                with self._db:
                    for table in ("reset_cache", "fable_cache"):
                        stale = [(row[0],) for row in self._db.execute(f"SELECT id FROM {table}") if row[0] not in keep]
                        if stale:
                            self._db.executemany(f"DELETE FROM {table} WHERE id = ?", stale)
                            removed += len(stale)
            return removed

    def remember_kind(self, identifier, credits, fable):
        if fable:
            self.remember_fable(identifier, fable_summary(credits))
        else:
            self.remember(identifier, summary(credits))

    def credits(self, auth_index, account_id, provider="codex", fable=False):
        if provider == "claude":
            status, data = self.proxy.claude_call(auth_index, "GET", CLAUDE_STATUS_URL)
            if status != 200 or not isinstance(data, dict) or not isinstance(data.get("cedar_ember"), (dict, type(None))):
                raise ValueError(f"Claude resets unavailable (HTTP {status})")
            return fable_grants(data) if fable else claude_grants(data)
        status, data = self.proxy.codex_call(auth_index, account_id, "GET", CREDITS_URL)
        if status != 200 or not isinstance(data, dict):
            raise ValueError(f"Reset credits unavailable (HTTP {status})")
        return available_credits(data)

    def poll(self, identifier, auth_index, account_id, now, provider="codex"):
        try:
            self.remember(identifier, summary(self.credits(auth_index, account_id, provider)), now)
        except Exception as error:  # A failed read keeps the last count and retries soon.
            print(f"Reset read failed: {provider} {auth_index} {type(error).__name__}: {str(error)[:80]}",
                  file=sys.stderr, flush=True)
            self.remember(identifier, self.summary_for(identifier), now - POLL_SECONDS + RETRY_SECONDS)

    def consume(self, provider, auth_index, account_id, credit, request_id):
        """Spend one reset: (HTTP status, outcome code or None, whether it was used)."""
        if provider == "claude":  # account_id is the Claude organization here
            status, data = self.proxy.claude_call(
                auth_index, "POST", CLAUDE_CLAIM_URL.format(organization=account_id),
                {"program": CLAUDE_PROGRAM, "grant_id": credit["id"], "request_id": request_id})
            data = data if isinstance(data, dict) else {}
            result = data.get("result")
            if status == 429:
                result = "rate_limited"
            elif result == "ineligible" and data.get("reason"):
                result = f"ineligible: {data['reason']}"
            return status, result, status == 200 and result == "reset"
        body = {"credit_id": credit["id"], "redeem_request_id": request_id}
        status, data = self.proxy.codex_call(auth_index, account_id, "POST", CONSUME_URL, body)
        outcome = data.get("code") if isinstance(data, dict) else None
        return status, outcome, outcome == "reset" or (status == 200 and outcome is None)

    def redeem(self, identifier, label, auth_index, account_id, provider="codex", fable=False, shown=None):
        """Redeem the account's next reset and clear the proxy's cooldown for the account.

        fable=True spends one of a Claude account's Fable resets instead; the regular kind never picks one. `shown` is
        the summary the click was made on: when the account's resets have changed since, nothing is spent."""
        upstream = "Claude" if provider == "claude" else "ChatGPT"
        if fable and provider != "claude":
            raise ReauthError(400, "Only Claude accounts have Fable resets.")
        noun = "Fable resets" if fable else "banked resets"
        with self.redeem_lock:
            try:
                credits = self.credits(auth_index, account_id, provider, fable)
            except (OSError, ValueError) as error:
                raise ReauthError(502, f"{upstream} didn't return this account's {noun}. Try again.") from error
            self.remember_kind(identifier, credits, fable)
            if not credits:
                raise ReauthError(409, f"{label} has no {noun}.")
            if shown is not None and summary(credits) != {key: shown.get(key) for key in ("available", "next_expiry")}:
                raise ReauthError(409, OUTCOMES["already_redeemed"])
            credit = credits[0]
            if bool(credit.get("fable")) != fable:  # never spend one kind when the other was asked for
                raise ReauthError(409, "That reset isn't the kind you chose. Refresh and try again.")
            refills = fable_refills(credit) if fable else []
            if fable and not credit.get("usable_now", True):
                raise ReauthError(409, f"Claude won't take {label}'s Fable reset right now, so it wasn't used.")
            if fable and not refills:
                session = " and its 5-hour window isn't spent" if "five_hour" in credit["clears"] else ""
                raise ReauthError(409, f"{label} hasn't used any Fable this week{session}, so a Fable reset would "
                                       "give nothing back. It wasn't used.")
            if provider == "claude":
                try:
                    account_id = self.proxy.claude_profile(auth_index).get("uuid")
                except (OSError, ValueError) as error:
                    raise ReauthError(502, "Claude didn't return this account's organization. Try again.") from error
                if not isinstance(account_id, str) or not account_id:
                    raise ReauthError(502, "Claude didn't return this account's organization. Try again.")
            # The same request ID on retry, so a dropped connection can't spend two resets.
            request_id = str(uuid.uuid4())
            for attempt in (1, 2):
                try:
                    status, outcome, used = self.consume(provider, auth_index, account_id, credit, request_id)
                    if attempt == 2 and provider == "codex" and outcome == "already_redeemed":
                        used = True  # the first try went through and only its answer was lost: this is its request ID
                    break
                except (OSError, ValueError) as error:
                    if attempt == 2:
                        raise ReauthError(504, f"{upstream} didn't answer. The reset may still apply; "
                                               "check the account again in a minute.") from error
            self.record(label, credit["id"], status, outcome, "fable" if fable else None)
            try:
                self.remember_kind(identifier, self.credits(auth_index, account_id, provider, fable), fable)
            except (OSError, ValueError):
                self.remember_kind(identifier, credits[1:] if used else credits, fable)
            if not used:
                message = OUTCOMES.get(outcome)
                raise ReauthError(409 if message else 502, message.format(label=label) if message else
                                  f"The reset didn't go through (HTTP {status}{f', {outcome}' if outcome else ''}).")
            try:
                # The proxy may still be resting the account after a usage-limit error.
                self.proxy.manage("/routing/cooldown/reset", "POST", {"auth_index": auth_index})
            except (OSError, ValueError):
                pass
            left = (self.fable_for(identifier) if fable else self.summary_for(identifier)) or {}
            if fable:
                session = " and its 5-hour window is reset" if "session" in refills else ""
                message = (f"{label}'s Fable limit is back to full{session}, and what Fable used this week is back "
                           "in its weekly limit.")
            elif "five_hour" in credit.get("clears", ["five_hour"]):
                message = f"{label} is back to full usage."
            else:
                message = f"{label}'s weekly limit is back to full."
            return {"reset": True, "kind": "fable" if fable else "standard", "available": left.get("available", 0),
                    "next_expiry": left.get("next_expiry"), "message": message}

    def record(self, label, credit_id, status, outcome, kind=None):
        line = {"at": int(time.time()), "account": label, "credit": credit_id[-8:], "http": status, "outcome": outcome}
        if kind:
            line["kind"] = kind
        try:
            with open(self.log, "a") as output:
                output.write(json.dumps(line) + "\n")
        except OSError:
            pass
