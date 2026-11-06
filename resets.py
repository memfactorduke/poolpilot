"""Banked usage resets for Codex accounts.

ChatGPT gives some plans free "reset my usage limit" credits. Redeeming one puts the account's weekly and
5-hour windows back to full. The hub reads each Codex account's credits on a slow cadence and redeems one
when an operator asks. It only ever consumes a credit the account already has; it never buys one.
"""
import datetime as dt
import json
import math
from threading import Lock
import time
import uuid

from reauth import ReauthError

CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CONSUME_URL = CREDITS_URL + "/consume"
POLL_SECONDS = 600
RETRY_SECONDS = 120  # a failed read is tried again this much sooner than a regular poll
OUTCOMES = {
    "already_redeemed": "That reset was already used. Refresh and try again.",
    "nothing_to_reset": "{label}'s usage doesn't need a reset right now, so the reset wasn't used.",
    "no_credit": "{label} has no banked resets.",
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
    """The credits the account can redeem now, soonest to expire first."""
    credits = [{"id": credit["id"], "title": credit.get("title") or "Usage reset",
                "expires_at": credit.get("expires_at")}
               for credit in (data.get("credits") or []) if isinstance(credit, dict)
               and credit.get("status") == "available" and credit.get("is_supported_by_plan", True)
               and isinstance(credit.get("id"), str) and credit["id"]]
    credits.sort(key=lambda credit: expiry_key(credit["expires_at"]))
    return credits


def summary(credits):
    """What leaves the hub: a count and the soonest expiry. Credit IDs stay on the hub."""
    return {"available": len(credits), "next_expiry": credits[0]["expires_at"] if credits else None}


class BankedResets:
    def __init__(self, proxy, state_dir):
        self.proxy = proxy
        self.log = state_dir / "resets.jsonl"
        self.lock = Lock()
        self.redeem_lock = Lock()  # one redemption at a time, so two clicks can't spend two credits
        self.cache = {}  # account handle -> (monotonic time read, summary)

    def due(self, identifier, now):
        with self.lock:
            return now - self.cache.get(identifier, (-math.inf, None))[0] >= POLL_SECONDS

    def summary_for(self, identifier):
        with self.lock:
            return self.cache.get(identifier, (0, None))[1]

    def remember(self, identifier, value, now=None):
        with self.lock:
            self.cache[identifier] = (time.monotonic() if now is None else now, value)

    def credits(self, auth_index, account_id):
        status, data = self.proxy.codex_call(auth_index, account_id, "GET", CREDITS_URL)
        if status != 200 or not isinstance(data, dict):
            raise ValueError(f"Reset credits unavailable (HTTP {status})")
        return available_credits(data)

    def poll(self, identifier, auth_index, account_id, now):
        try:
            self.remember(identifier, summary(self.credits(auth_index, account_id)), now)
        except Exception:  # A failed read keeps the last count and retries soon.
            self.remember(identifier, self.summary_for(identifier), now - POLL_SECONDS + RETRY_SECONDS)

    def redeem(self, identifier, label, auth_index, account_id):
        """Redeem the soonest-expiring credit and clear the proxy's cooldown for the account."""
        with self.redeem_lock:
            try:
                credits = self.credits(auth_index, account_id)
            except (OSError, ValueError) as error:
                raise ReauthError(502, "ChatGPT didn't return this account's banked resets. Try again.") from error
            self.remember(identifier, summary(credits))
            if not credits:
                raise ReauthError(409, f"{label} has no banked resets.")
            credit = credits[0]
            # The same redeem_request_id on retry, so a dropped connection can't spend two credits.
            body = {"credit_id": credit["id"], "redeem_request_id": str(uuid.uuid4())}
            for attempt in (1, 2):
                try:
                    status, data = self.proxy.codex_call(auth_index, account_id, "POST", CONSUME_URL, body)
                    break
                except OSError as error:
                    if attempt == 2:
                        raise ReauthError(504, "ChatGPT didn't answer. The reset may still apply; "
                                               "check the account again in a minute.") from error
            outcome = data.get("code") if isinstance(data, dict) else None
            used = outcome == "reset" or (status == 200 and outcome is None)
            self.record(label, credit["id"], status, outcome)
            try:
                self.remember(identifier, summary(self.credits(auth_index, account_id)))
            except (OSError, ValueError):
                self.remember(identifier, summary(credits[1:] if used else credits))
            if not used:
                message = OUTCOMES.get(outcome)
                raise ReauthError(409 if message else 502, message.format(label=label) if message else
                                  f"The reset didn't go through (HTTP {status}{f', {outcome}' if outcome else ''}).")
            try:
                # The proxy may still be resting the account after a usage-limit error.
                self.proxy.manage("/routing/cooldown/reset", "POST", {"auth_index": auth_index})
            except (OSError, ValueError):
                pass
            left = self.summary_for(identifier) or {}
            return {"reset": True, "available": left.get("available", 0), "next_expiry": left.get("next_expiry"),
                    "message": f"{label} is back to full usage."}

    def record(self, label, credit_id, status, outcome):
        line = {"at": int(time.time()), "account": label, "credit": credit_id[-8:], "http": status, "outcome": outcome}
        try:
            with open(self.log, "a") as output:
                output.write(json.dumps(line) + "\n")
        except OSError:
            pass
