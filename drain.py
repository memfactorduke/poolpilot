"""Claude drain order: use the account whose weekly quota resets soonest first.

Quota an account still has when its week resets is lost, so new conversations go to the account closest to its
reset. The proxy picks the highest-priority ready credential and keeps a running conversation on the account it
started on, so publishing this order as credential priorities changes where new conversations land and never
moves a conversation, or its prompt cache, to another account.

An account whose five-hour session is nearly spent drops behind the others until that session resets, so the
switch happens before a request fails at the limit. A reserve account joins the queue only in the last
RESERVE_WINDOW_HOURS before its weekly reset; the rest of the time it takes traffic only when every other account
is out. Its last RESERVE_FLOOR percent of the week is never used: once its usage reaches the limit (or can't be
read) the hub holds it out of rotation until its week resets, even when that leaves Claude with nobody to answer.
The hub learns its usage from every reply as well as from usage reads, and stops RESERVE_MARGIN points early,
because usage comes in whole percents and replies already under way still finish.

An account past one of its limits whose plan has extra usage switched on doesn't stop: Anthropic keeps answering and
bills each request. Such an account is the very last resort. It takes traffic only while no other account can, and
only until its extra usage this month reaches the cap set for it in `claude_paid_caps` (none means $0). The rest of
the time the hub holds it out of rotation (`pause`), because a priority alone would still let the proxy keep a
running conversation on it.

The operator can name accounts to draw down first until a set time (`draw-first.json`, see draw_first), for example
because a banked reset that refills them is about to expire. While one of them can serve, they share the top priority
and every other account drops below zero. The proxy moves a running conversation off a negative-priority account as
soon as a non-negative one is ready, so running conversations move to them too, and it still falls back to the others
at once when they can't answer.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
from threading import Lock

from auth_history import iso_datetime

SESSION_CEILING = 90.0  # percent of the five-hour session at which an account steps back
RESERVE_FLOOR = 75.0  # percent of a reserve account's week that is never used
RESERVE_MARGIN = 3.0  # a reserve stops this many points short of its floor (Main climbed ~3% in its busiest 2 minutes)
RESERVE_LIMIT = 100 - RESERVE_FLOOR - RESERVE_MARGIN  # percent of its week a reserve may reach
RESERVE_WINDOW_HOURS = 48
RESERVE_PRIORITY = -100
QUEUE_PRIORITY = 100  # first in line; each later account gets one less
HELD_PRIORITY = 50  # accounts stepped back for a spent session or week
PAID_PRIORITY = -200  # an account that would bill extra usage: after the reserve, once nothing free is left
PASSING_COOLDOWN = timedelta(minutes=2)  # a proxy cooldown this short is a passing error, not an account that's out


def parse_time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str) and value:
        try:
            moment = iso_datetime(value)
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


def paid_usage(body):
    """The extra-usage block of a Claude usage read in dollars: {"enabled", "used", "limit"}, or None.

    `enabled` means a request over the plan's limits is billed rather than refused. Anthropic counts cents (more
    precisely, `decimal_places` digits), month to date; a null limit is no limit.
    """
    block = (body or {}).get("extra_usage") if isinstance(body, dict) else None
    if not isinstance(block, dict):
        return None
    places = block.get("decimal_places")
    scale = 10 ** (places if isinstance(places, int) and 0 <= places <= 6 else 2)

    def dollars(value):
        return value / scale if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    used, limit = dollars(block.get("used_credits")) or 0.0, dollars(block.get("monthly_limit"))
    enabled = (block.get("is_enabled") is True and not block.get("disabled_reason")
               and not block.get("spend_limit_reached") and (limit is None or used < limit))
    return {"enabled": enabled, "used": used, "limit": limit}


_RESPONSE = b"\n=== API RESPONSE "
_RESPONSE_STR = "\n=== API RESPONSE "
_NEXT_SECTION = b"\n=== "
_NEXT_SECTION_STR = "\n=== "
_RATE_PREFIX = b"anthropic-ratelimit-unified-"
_OVERAGE_IN_USE = re.compile(rb"^Anthropic-Ratelimit-Unified-Overage-In-Use:\s*true\s*$", re.I | re.M)
_OVERAGE_SHARE = re.compile(rb"^Anthropic-Ratelimit-Unified-Overage-Utilization:\s*([0-9.]+)\s*$", re.I | re.M)


_WEEK_SHARE = re.compile(rb"^Anthropic-Ratelimit-Unified-7d-Utilization:\s*([0-9.]+)\s*$", re.I | re.M)
_WEEK_RESET = re.compile(rb"^Anthropic-Ratelimit-Unified-7d-Reset:\s*([0-9]+)\s*$", re.I | re.M)


class ReplyHeadersCollector:
    """Single-pass O(1)-RAM collector for rate-limit headers in the last `=== API RESPONSE ...` block.

    Matches only the four `Anthropic-Ratelimit-Unified-*` header lines per-line until `Body:` (or the next
    section marker) with no header-block byte cap (~200 B RAM regardless of header block size)."""
    __slots__ = ("_capturing", "_saw", "_overage_in_use", "_overage_share", "_week_share", "_week_reset")

    def __init__(self):
        self._capturing = False
        self._saw = False
        self._overage_in_use = None
        self._overage_share = None
        self._week_share = None
        self._week_reset = None

    def feed_line(self, line, normalized=None):
        """Consume one trace line during streaming ingestion."""
        if normalized is None:
            normalized = line.rstrip(b"\r\n")
        if normalized.startswith(b"=== "):
            if normalized.startswith(b"=== API RESPONSE "):
                self._overage_in_use = None
                self._overage_share = None
                self._week_share = None
                self._week_reset = None
                self._capturing = True
                self._saw = True
            else:
                self._capturing = False
            return
        if not self._capturing:
            return
        if normalized == b"Body:":
            self._capturing = False
            return
        if len(normalized) < 35 or normalized[:28].lower() != _RATE_PREFIX:
            return
        if self._overage_in_use is None and _OVERAGE_IN_USE.fullmatch(normalized):
            self._overage_in_use = normalized
        elif self._overage_share is None and _OVERAGE_SHARE.fullmatch(normalized):
            self._overage_share = normalized
        elif self._week_share is None and _WEEK_SHARE.fullmatch(normalized):
            self._week_share = normalized
        elif self._week_reset is None and _WEEK_RESET.fullmatch(normalized):
            self._week_reset = normalized

    @property
    def result(self):
        if not self._saw:
            return None
        lines = [
            line for line in (self._overage_in_use, self._overage_share, self._week_share, self._week_reset)
            if line is not None
        ]
        return b"\n".join(lines) + (b"\n" if lines else b"")


def _header_block_end(raw, start, body_marker, section_marker):
    body_end = raw.find(body_marker, start)
    next_sec = raw.find(section_marker, start + len(_RESPONSE_STR) - 1)
    if body_end >= 0 and (next_sec < 0 or body_end < next_sec):
        return body_end
    if next_sec >= 0:
        return next_sec
    return len(raw)


def reply_headers(raw):
    """The headers of a Claude trace's last upstream reply, never a body that might quote them; None without one."""
    if raw is None:
        return None
    if hasattr(raw, "reply_headers"):
        return raw.reply_headers
    if isinstance(raw, str):
        start = raw.rfind(_RESPONSE_STR)
        if start < 0 and not raw.startswith(_RESPONSE_STR[1:]):
            return None
        start = max(start, 0)
        end = _header_block_end(raw, start, "\nBody:", _NEXT_SECTION_STR)
        return raw[start:end].encode("utf-8", "replace")
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    start = raw.rfind(_RESPONSE)
    if start < 0 and not raw.startswith(_RESPONSE[1:]):
        return None
    start = max(start, 0)
    end = _header_block_end(raw, start, b"\nBody:", _NEXT_SECTION)
    return bytes(raw[start:end])


def _weekly_from_headers(headers):
    share = _WEEK_SHARE.search(headers) if headers else None
    reset = _WEEK_RESET.search(headers) if share else None
    if not reset:
        return None
    try:
        return float(share.group(1)) * 100, datetime.fromtimestamp(int(reset.group(1)), timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _billed_from_headers(headers):
    if headers is None or not _OVERAGE_IN_USE.search(headers):
        return False, None
    share = _OVERAGE_SHARE.search(headers)
    try:
        return True, float(share.group(1)) if share else None
    except ValueError:
        return True, None


def reply_signals(raw):
    """Extract both `(was_billed, share)` and `weekly_seen` in a single pass over the reply headers."""
    headers = reply_headers(raw)
    return _billed_from_headers(headers), _weekly_from_headers(headers)


def weekly_seen(raw):
    """The weekly usage a Claude trace's reply reported, as (percent used, reset time), or None."""
    return _weekly_from_headers(reply_headers(raw))


def billed(raw):
    """Whether a Claude trace's upstream reply was billed as extra usage, and Anthropic's share of the monthly limit
    used (0-1, None when not given)."""
    return _billed_from_headers(reply_headers(raw))


def cooling(account, now):
    """True while the proxy rests the account for longer than a passing error."""
    if account.get("available", True):
        return False
    until = parse_time(account.get("cooldown_until"))
    return until is None or until - now > PASSING_COOLDOWN


def clock(moment):
    return moment.astimezone().strftime("%-I:%M %p").lower()


def hours(delta):
    total = max(0, int(delta.total_seconds() // 3600))
    days, rest = divmod(total, 24)
    return f"{days}d {rest}h" if days else f"{rest}h"


def plan(accounts, now=None, first=()):
    """Return {account id: {"priority", "position", "note", "pause", "out_until", "watch"}} for signed-in, enabled
    Claude accounts.

    `position` counts from 1 for the queue and is None for accounts outside it. `pause` asks the hub to hold the
    account out of rotation altogether. `out_until` is when a limit that stops the account clears (ISO time; None
    when it isn't stopped or the time is unknown). `watch` asks for frequent usage reads: the head of the queue and
    any reserve that can still take work.

    An account's `paid` entry, when present, is {"enabled", "used", "cap", "billing"}: whether Anthropic would bill
    it past its limits, dollars of extra usage this month, the hub's cap, and whether a response was just billed.
    `weekly_seen`, when present, is the weekly percent used that its latest reply reported; a reserve goes by
    whichever of that and its usage read is higher. `unread`, when true, marks an account the hub held out before it
    restarted and whose usage it hasn't been able to read since: it stays out until a read says otherwise.

    `first` holds the ids of accounts to draw down before all others. It changes nothing while none of them can serve.
    """
    now = now or datetime.now(timezone.utc)
    far = now + timedelta(days=3650)
    queue, held, standby, gated, paid = [], [], [], [], []
    watch = set()
    free = False  # some account other than a paid one can still answer
    out = {}  # account id -> when the limit that stops it clears, for accounts past a limit
    for account in accounts:
        if account.get("provider") != "claude" or not account.get("enabled") or account.get("requires_sign_in"):
            continue
        if account.get("unread"):
            gated.append((account, "Held out · its usage hasn't been read since the hub started"))
            continue
        quota = account.get("quota")
        weekly_used, weekly_reset = window(quota, "Weekly", now)
        session_used, session_reset = window(quota, "Session", now)
        due = weekly_reset or far
        week_out = weekly_used is not None and weekly_used >= 100
        session_out = session_used is not None and session_used >= 100
        bill = account.get("paid") or {}
        if week_out or session_out:
            clears = [moment for moment, spent in ((weekly_reset, week_out), (session_reset, session_out)) if spent]
            out[account["id"]] = None if None in clears else max(clears)
        if account.get("reserve"):  # before paid extra usage: a reserve past its limit never serves, billed or not
            seen = account.get("weekly_seen")
            if isinstance(seen, (int, float)) and not isinstance(seen, bool) and seen > (weekly_used or 0):
                weekly_used = float(seen)
            if weekly_used is None or weekly_used >= RESERVE_LIMIT:
                if account["id"] not in out:
                    out[account["id"]] = weekly_reset
                back = f" · back in {hours(weekly_reset - now)}" if weekly_reset else ""
                gated.append((account, f"Held out · reserve keeps {RESERVE_FLOOR:.0f}% of its week, "
                                       f"{100 - weekly_used:.0f}% left{back}" if weekly_used is not None
                              else f"Held out · reserve usage unknown, so it can't be kept above {RESERVE_FLOOR:.0f}%"))
                continue
        if bill.get("enabled") and (week_out or session_out or bill.get("billing")):
            paid.append((account, bill))
            continue
        if not (week_out or session_out) and not cooling(account, now):
            free = True
        if account.get("reserve"):
            watch.add(account["id"])
            if weekly_reset is None or weekly_reset - now > timedelta(hours=RESERVE_WINDOW_HOURS):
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
    ahead = {account["id"] for _, account, _ in queue if account["id"] in first and not cooling(account, now)}
    watch |= ahead
    queue.sort(key=lambda item: (item[1]["id"] not in ahead, item[0], item[1]["id"]))
    for position, (_, account, note) in enumerate(queue, 1):
        if account["id"] in ahead:  # equal priorities, so the proxy spreads conversations over them
            result[account["id"]] = {"priority": QUEUE_PRIORITY, "position": position,
                                     "note": f"Drawn down first · {note}"}
        else:
            result[account["id"]] = {"priority": QUEUE_PRIORITY - position + 1, "position": position,
                                     "note": f"{ordinal(position)} in line · {note}"}
    held.sort(key=lambda item: (item[0], item[1]["id"]))
    for rank, (_, account, note) in enumerate(held):
        result[account["id"]] = {"priority": max(1, HELD_PRIORITY - rank), "position": None, "note": note}
    for account, note in standby:
        result[account["id"]] = {"priority": RESERVE_PRIORITY, "position": None, "note": note}
    for account, note in gated:
        result[account["id"]] = {"priority": RESERVE_PRIORITY, "position": None, "note": note, "pause": True}
    for account, bill in paid:
        cap = float(bill.get("cap") or 0)
        used = float(bill.get("used") or 0)
        back = out.get(account["id"])
        until = f" · back at {clock(back)}" if back else ""
        if used >= cap:
            note = (f"Held out · extra usage at its ${cap:.0f} cap (${used:.2f} this month){until}" if cap
                    else f"Held out · past its limit, and its paid-usage cap is $0{until}")
            result[account["id"]] = {"priority": PAID_PRIORITY, "position": None, "note": note, "pause": True}
        elif free:
            result[account["id"]] = {"priority": PAID_PRIORITY, "position": None, "pause": True,
                                     "note": f"Held out · paid extra usage waits until every account is out{until}"}
        else:
            result[account["id"]] = {"priority": PAID_PRIORITY, "position": None, "pause": False,
                                     "note": f"Paid last resort · ${used:.2f} of ${cap:.0f} this month"}
    if ahead:
        # A chosen account that stepped back near its session limit keeps its priority: its conversations finish the
        # session there. Reserves and paid accounts are already below zero.
        for identifier, step in result.items():
            if identifier not in first and step["priority"] >= 0:
                step["priority"] -= QUEUE_PRIORITY + 1
    for identifier, step in result.items():
        step.setdefault("pause", False)
        serving = step["priority"] == PAID_PRIORITY and not step["pause"]
        back = None if serving else out.get(identifier)
        step["out_until"] = back.isoformat() if back else None
        step["watch"] = step["position"] == 1 or identifier in watch
    return result


def draw_first(state_dir, now=None):
    """Labels of the Claude accounts to draw down before all others, from `draw-first.json` in the state directory:
    {"accounts": [label, ...], "until": ISO time}. Empty without the file, past its time, or when it can't be read."""
    try:
        order = json.loads((Path(state_dir) / "draw-first.json").read_text())
        until, labels = parse_time(order["until"]), order["accounts"]
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    if until is None or until <= (now or datetime.now(timezone.utc)) or not isinstance(labels, list):
        return set()
    return {label for label in labels if isinstance(label, str)}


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

    def peek(self, name):
        """The choice for a credential already seen, without recording one for a new credential."""
        with self.lock:
            return self.flags.get(name, False)

    def set(self, name, reserve):
        with self.lock:
            self.flags[name] = reserve
            self._save()

    def prune(self, active_names):
        """Drop saved reserve choices for credentials that no longer exist.

        Safe no-op when `active_names` is empty so transient empty inventory never wipes operator choices."""
        if not active_names:
            return 0
        keep = set(active_names)
        if not keep:
            return 0
        with self.lock:
            stale = [name for name in self.flags if name not in keep]
            if not stale:
                return 0
            for name in stale:
                del self.flags[name]
            self._save()
            return len(stale)

    def _save(self):
        temporary = self.path.with_name(self.path.name + ".tmp")
        with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            json.dump(self.flags, output, indent=2, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(self.path)


class HeldOut:
    """Credentials the hub switched off in the proxy so they can't bill extra usage, kept across restarts.

    Only these are switched back on by the hub; a credential someone else switched off stays off. A name is recorded
    before its credential is switched off and dropped only after it's back on, so a lost answer or a restart in
    between never leaves an account off that looks as if someone had paused it.
    """

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "held-out-accounts.json"
        self.lock = Lock()
        try:
            loaded = json.loads(self.path.read_text())
        except (OSError, ValueError):
            loaded = []
        self.names = {name for name in loaded if isinstance(name, str)} if isinstance(loaded, list) else set()

    def __contains__(self, name):
        with self.lock:
            return name in self.names

    def set(self, name, held):
        with self.lock:
            if held == (name in self.names):
                return
            (self.names.add if held else self.names.discard)(name)
            temporary = self.path.with_name(self.path.name + ".tmp")
            with open(temporary, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                json.dump(sorted(self.names), output, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)

    def prune(self, active_names):
        """Drop held-out markers for credentials that no longer exist.

        Safe no-op when `active_names` is empty so transient empty inventory never wipes held-out state."""
        if not active_names:
            return 0
        keep = set(active_names)
        if not keep:
            return 0
        with self.lock:
            stale = self.names - keep
            if not stale:
                return 0
            self.names -= stale
            temporary = self.path.with_name(self.path.name + ".tmp")
            with open(temporary, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                json.dump(sorted(self.names), output, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
            return len(stale)
