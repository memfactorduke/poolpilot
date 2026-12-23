"""Banked usage resets for Codex and Claude accounts.

ChatGPT gives some plans free "reset my usage limit" credits, and Anthropic gives Claude plans free limit resets
("grants"). Redeeming one puts the account's weekly and 5-hour windows back to full. The hub reads each account's
resets on a slow cadence and redeems one when an operator asks. It only ever uses a reset the account already has;
it never buys one.
"""
import datetime as dt
import json
import math
import re
from threading import Lock
import sys
import time
import uuid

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
MAX_RESETS_PER_GRANT = 64
MAX_TOTAL_GRANTS = 256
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
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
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


def claude_grants(data):
    """The Claude resets the account holds that clear its weekly limit, one entry per use, Anthropic's next pick first.

    Full resets clear the 5-hour and weekly limits; weekly resets clear only the weekly one, which is the limit that
    keeps an account out for days. Fable resets (gives_back_weekly) only return what Fable used; fable_grants counts
    them on their own. Session resets only clear the 5-hour window, which refills on its own; the hub leaves them alone.
    """
    status = (data or {}).get("cedar_ember")
    if not isinstance(status, dict) or not status.get("eligible"):
        return []
    grants = [grant for grant in status.get("grants") or [] if isinstance(grant, dict)
              and isinstance(grant.get("id"), str) and CLAUDE_GRANT_ID.match(grant["id"])
              and not grant.get("paused") and not grant.get("gives_back_weekly")
              and "seven_day" in (grant.get("clears") or [])
              and isinstance(grant.get("resets_left"), int) and not isinstance(grant.get("resets_left"), bool)
              and grant["resets_left"] > 0]
    first = status.get("next_grant_id")
    grants.sort(key=lambda grant: (grant["id"] != first, expiry_key(grant.get("ends_at"))))
    result = []
    for grant in grants:
        count = min(grant["resets_left"], MAX_RESETS_PER_GRANT, MAX_TOTAL_GRANTS - len(result))
        if count <= 0:
            break
        clears = list(grant["clears"])
        template = {"id": grant["id"], "title": grant.get("label") or "Limit reset",
                    "expires_at": grant.get("ends_at"), "clears": clears}
        for _ in range(count):
            result.append(dict(template))
    return result


def fable_grants(data):
    """The Claude Fable resets the account holds, one entry per use, Anthropic's next pick first.

    A Fable reset (gives_back_weekly) refills the Fable weekly cap (seven_day_overage_included) and returns what Fable
    used to the weekly limit, without moving the weekly reset day. On Team seats it also clears the 5-hour window;
    on Max it doesn't. Each entry carries Anthropic's live percent_used, so a claim can be refused when there is
    nothing for it to refill.
    """
    status = (data or {}).get("cedar_ember")
    if not isinstance(status, dict) or not status.get("eligible"):
        return []
    grants = [grant for grant in status.get("grants") or [] if isinstance(grant, dict)
              and isinstance(grant.get("id"), str) and CLAUDE_GRANT_ID.match(grant["id"])
              and not grant.get("paused") and grant.get("gives_back_weekly") is True
              and isinstance(grant.get("resets_left"), int) and not isinstance(grant.get("resets_left"), bool)
              and grant["resets_left"] > 0]
    first = status.get("next_grant_id")
    grants.sort(key=lambda grant: (grant["id"] != first, expiry_key(grant.get("ends_at"))))
    result = []
    for grant in grants:
        count = min(grant["resets_left"], MAX_RESETS_PER_GRANT, MAX_TOTAL_GRANTS - len(result))
        if count <= 0:
            break
        clears = [item for item in grant.get("clears") or [] if isinstance(item, str)]
        percent_used = grant["percent_used"] if isinstance(grant.get("percent_used"), dict) else {}
        template = {"id": grant["id"], "title": grant.get("label") or "Fable reset",
                    "expires_at": grant.get("ends_at"), "clears": clears, "fable": True,
                    "usable_now": grant.get("usable_now") is not False, "percent_used": percent_used}
        for _ in range(count):
            result.append(dict(template))
    return result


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
    return {**summary(credits), "clears_session": any("five_hour" in credit["clears"] for credit in credits)}


def summary(credits):
    """What leaves the hub: a count and the soonest expiry. Credit IDs stay on the hub."""
    expiries = sorted((credit["expires_at"] for credit in credits), key=expiry_key)
    return {"available": len(credits), "next_expiry": expiries[0] if expiries else None}


class BankedResets:
    def __init__(self, proxy, state_dir):
        self.proxy = proxy
        self.log = state_dir / "resets.jsonl"
        self.lock = Lock()
        self.redeem_lock = Lock()  # one redemption at a time, so two clicks can't spend two credits
        self.cache = {}  # account handle -> (monotonic time read, summary)
        self.fable = {}  # Claude account handle -> Fable reset summary, kept apart so a count never mixes kinds

    def due(self, identifier, now):
        with self.lock:
            return now - self.cache.get(identifier, (-math.inf, None))[0] >= POLL_SECONDS

    def summary_for(self, identifier):
        with self.lock:
            return self.cache.get(identifier, (0, None))[1]

    def remember(self, identifier, value, now=None):
        with self.lock:
            self.cache.pop(identifier, None)
            self.cache[identifier] = (time.monotonic() if now is None else now, value)
            while len(self.cache) > MAX_CACHED_ACCOUNTS:
                self.cache.pop(next(iter(self.cache)))

    def fable_for(self, identifier):
        with self.lock:
            return self.fable.get(identifier)

    def remember_fable(self, identifier, value):
        with self.lock:
            self.fable.pop(identifier, None)
            self.fable[identifier] = value
            while len(self.fable) > MAX_CACHED_ACCOUNTS:
                self.fable.pop(next(iter(self.fable)))

    def prune(self, active_ids):
        """Drop cached entries for credentials no longer present in the pool."""
        keep = set(active_ids)
        with self.lock:
            removed = 0
            for store in (self.cache, self.fable):
                stale = [key for key in store if key not in keep]
                for key in stale:
                    del store[key]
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

    def redeem(self, identifier, label, auth_index, account_id, provider="codex", fable=False):
        """Redeem the account's next reset and clear the proxy's cooldown for the account.

        fable=True spends one of a Claude account's Fable resets instead; the regular kind never picks one."""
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
