"""Claude drain order: use the account whose weekly quota resets soonest first.

Quota an account still has when its week resets is lost, so new conversations go to the account closest to its
reset. The proxy picks the highest-priority ready credential and keeps a running conversation on the account it
started on, so publishing this order as credential priorities changes where new conversations land and never
moves a conversation, or its prompt cache, to another account.

An account whose five-hour session is nearly spent drops behind the others until that session resets, so the
switch happens before a request fails at the limit. A reserve account joins the queue only in the last
RESERVE_WINDOW_HOURS before its weekly reset, and only while more than RESERVE_FLOOR percent of its week is
left; the rest of the time it takes traffic only when every other account is out.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from threading import Lock

SESSION_CEILING = 90.0  # percent of the five-hour session at which an account steps back
RESERVE_FLOOR = 30.0  # percent of a reserve account's week kept for when everything else is out
RESERVE_WINDOW_HOURS = 48
RESERVE_PRIORITY = -100
QUEUE_PRIORITY = 100  # first in line; each later account gets one less
HELD_PRIORITY = 50  # accounts stepped back for a spent session or week


def parse_time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return None


def window(quota, name, now):
    """A quota window as (percent used, reset time). A window whose reset has passed reads as fresh."""
    data = (quota or {}).get(name)
    if not isinstance(data, dict):
        return None, None
    used = data.get("used")
    used = float(used) if isinstance(used, (int, float)) and not isinstance(used, bool) else None
    reset = parse_time(data.get("reset"))
    if reset is not None and reset <= now:
        return 0.0, None
    return used, reset


def hours(delta):
    total = max(0, int(delta.total_seconds() // 3600))
    days, rest = divmod(total, 24)
    return f"{days}d {rest}h" if days else f"{rest}h"


def plan(accounts, now=None):
    """Return {account id: {"priority", "position", "note"}} for signed-in, enabled Claude accounts.

    `position` counts from 1 for the queue and is None for accounts outside it.
    """
    now = now or datetime.now(timezone.utc)
    far = now + timedelta(days=3650)
    queue, held, standby = [], [], []
    for account in accounts:
        if account.get("provider") != "claude" or not account.get("enabled") or account.get("requires_sign_in"):
            continue
        quota = account.get("quota")
        weekly_used, weekly_reset = window(quota, "Weekly", now)
        session_used, session_reset = window(quota, "Session", now)
        due = weekly_reset or far
        if account.get("reserve"):
            if weekly_used is None:
                standby.append((account, "Reserve · quota unknown"))
            elif 100 - weekly_used <= RESERVE_FLOOR:
                standby.append((account, f"Reserve · keeping the last {RESERVE_FLOOR:.0f}% of its week"))
            elif weekly_reset is None or weekly_reset - now > timedelta(hours=RESERVE_WINDOW_HOURS):
                when = weekly_reset - timedelta(hours=RESERVE_WINDOW_HOURS) if weekly_reset else None
                standby.append((account, "Reserve · joins the queue in " + hours(when - now) if when
                                else "Reserve · weekly reset unknown"))
            elif session_used is not None and session_used >= SESSION_CEILING:
                standby.append((account, f"Reserve · session {session_used:.0f}% used"))
            else:
                queue.append((due, account, f"weekly resets in {hours(due - now)}"))
            continue
        if weekly_used is not None and weekly_used >= 100:
            held.append((due, account, f"Week used up · resets in {hours(due - now)}"))
        elif session_used is not None and session_used >= SESSION_CEILING:
            back = f" · back in {hours(session_reset - now)}" if session_reset else ""
            held.append((session_reset or far, account, f"Session {session_used:.0f}% used{back}"))
        else:
            queue.append((due, account, f"weekly resets in {hours(due - now)}" if weekly_reset
                          else "weekly reset unknown"))
    result = {}
    queue.sort(key=lambda item: (item[0], item[1]["id"]))
    for position, (_, account, note) in enumerate(queue, 1):
        result[account["id"]] = {"priority": QUEUE_PRIORITY - position + 1, "position": position,
                                 "note": f"{ordinal(position)} in line · {note}"}
    held.sort(key=lambda item: (item[0], item[1]["id"]))
    for rank, (_, account, note) in enumerate(held):
        result[account["id"]] = {"priority": max(1, HELD_PRIORITY - rank), "position": None, "note": note}
    for account, note in standby:
        result[account["id"]] = {"priority": RESERVE_PRIORITY, "position": None, "note": note}
    return result


def ordinal(number):
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


class ReserveFlags:
    """The operator's reserve choice per credential name, kept apart from the priority the drain order rewrites.

    An account seen for the first time takes its choice from its current priority, which is how the choice was
    stored before the drain order existed.
    """

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "reserve-accounts.json"
        self.lock = Lock()
        try:
            loaded = json.loads(self.path.read_text())
        except (OSError, ValueError):
            loaded = {}
        self.flags = {name: value for name, value in (loaded if isinstance(loaded, dict) else {}).items()
                      if isinstance(value, bool)}

    def get(self, name, priority):
        with self.lock:
            if name not in self.flags:
                self.flags[name] = priority < 0
                self._save()
            return self.flags[name]

    def set(self, name, reserve):
        with self.lock:
            self.flags[name] = reserve
            self._save()

    def _save(self):
        temporary = self.path.with_name(self.path.name + ".tmp")
        with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            json.dump(self.flags, output, indent=2, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(self.path)
