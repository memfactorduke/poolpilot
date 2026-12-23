"""Measured Ultrafast check: does an account that is entitled to Ultrafast actually get it?

OpenAI serves an Ultrafast request it won't honor at Standard speed, with no error and with the same
`service_tier: default` label a real Ultrafast reply carries, so the rate is the only evidence. From
2026-11-05 to 2026-11-18 every pooled account was served that way while its catalog still listed Ultrafast.

Each morning the hub sends every entitled Codex account one short Ultrafast request through the proxy's
account-call route (the proxy fills in the token) and times the whole reply. The rate counts the wait for the
first token, so it understates the true speed, which keeps the test one-sided: Fast generates about 72 tokens
a second and Standard about 46, so a reply that averages over `ULTRAFAST_FLOOR` can only be Ultrafast. A slow
reply is tried once more before it counts, and a reply that failed or came back short decides nothing.
"""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from threading import Lock
import time

CHECK_HOUR = 7                # local hour of the daily check
RECHECK_SECONDS = 3 * 3600    # an account that isn't getting Ultrafast is tried again this often
RETRY_SECONDS = 30 * 60       # first retry after a check that couldn't be read; doubles up to RETRY_LIMIT
RETRY_LIMIT = 6 * 3600
ATTEMPT_GAP = 20              # seconds between the two requests of one check, and between accounts
CHECK_LINES = 60              # about 680 output tokens: 2 to 4 seconds at Ultrafast, 11 at Fast
MIN_OUTPUT_TOKENS = 300       # a shorter reply is too brief to time
ULTRAFAST_FLOOR = 100.0       # tokens a second over the whole reply; Fast can't reach it
DELIVERING, NOT_DELIVERING = "delivering", "not_delivering"
PROMPT = f"Write exactly {CHECK_LINES} numbered lines of simple arithmetic facts, one per line. No preamble."
MAX_RECORDS = 2048
_COMPLETED_PREFIX = 'data: {"type":"response.completed"'


def _extract_output_tokens(body):
    """Reverse-scan the SSE tail for response.completed without splitting the entire response body."""
    if not isinstance(body, str) or not body:
        return 0
    end = len(body)
    while True:
        pos = body.rfind(_COMPLETED_PREFIX, 0, end)
        if pos == -1:
            return 0
        if pos == 0 or body[pos - 1] in ("\n", "\r"):
            nl = body.find("\n", pos)
            cr = body.find("\r", pos)
            if nl == -1 or (cr != -1 and cr < nl):
                line_end = cr if cr != -1 else len(body)
            else:
                line_end = nl
            try:
                usage = json.loads(body[pos + 6:line_end])["response"].get("usage") or {}
                return int(usage.get("output_tokens") or 0)
            except (ValueError, KeyError, AttributeError, TypeError):
                return 0
        end = pos


def measure(proxy, auth_index, account_id, model, client_version, timeout=150):
    """Send one short Ultrafast request as this account: {"status", "tokens", "seconds"}."""
    body = {"model": model, "stream": True, "instructions": "You are a helpful assistant.",
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": PROMPT}]}],
            "tool_choice": "auto", "parallel_tool_calls": False, "reasoning": {"effort": "low"},
            "store": False, "include": [], "service_tier": "ultrafast"}
    headers = {"Authorization": "Bearer $TOKEN$", "Accept": "text/event-stream", "Content-Type": "application/json",
               "User-Agent": f"codex_cli_rs/{client_version}", "originator": "codex_cli_rs",
               "version": str(client_version), "X-Codex-Routing-Hint": f"model={model};tier=ultrafast"}
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id
    started = time.monotonic()
    try:
        response = proxy.manage("/requests/api-call", "POST", {
            "auth_index": auth_index, "method": "POST", "header": headers, "data": json.dumps(body),
            "url": "https://chatgpt.com/backend-api/codex/responses"}, timeout=timeout)
    except (OSError, ValueError):  # the proxy didn't answer, or the reply ran past the timeout
        return {"status": 0, "tokens": 0, "seconds": round(time.monotonic() - started, 2)}
    seconds = time.monotonic() - started
    body = response.get("body")
    tokens = _extract_output_tokens(body if isinstance(body, str) else str(body or ""))
    return {"status": int(response.get("status_code") or 0), "tokens": tokens, "seconds": round(seconds, 2)}


def rate(sample):
    return sample["tokens"] / sample["seconds"] if sample["seconds"] > 0 else 0.0


def complete(sample):
    return sample["status"] == 200 and sample["tokens"] >= MIN_OUTPUT_TOKENS


def judge(samples):
    """Delivering after one fast reply, not delivering after two full slow ones, otherwise undecided (None)."""
    full = [sample for sample in samples if complete(sample)]
    if any(rate(sample) >= ULTRAFAST_FLOOR for sample in full):
        return DELIVERING
    return NOT_DELIVERING if len(full) >= 2 else None


def run(send, sleep=time.sleep):
    """One check: a single request when it comes back fast, a second one after a pause when it doesn't."""
    samples = [send()]
    if judge(samples) is None:
        sleep(ATTEMPT_GAP)
        samples.append(send())
    return judge(samples), samples


def last_morning(now, hour):
    """The most recent daily check time at or before `now`, in the hub's local time."""
    moment = datetime.fromtimestamp(now)
    boundary = moment.replace(hour=hour, minute=0, second=0, microsecond=0)
    return (boundary if boundary <= moment else boundary - timedelta(days=1)).timestamp()


class UltrafastChecks:
    """Each account's last check, kept in the state directory so a restart doesn't repeat it."""

    def __init__(self, state, hour=CHECK_HOUR):
        self.file = Path(state) / "ultrafast-checks.json"
        self.hour = hour if isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23 else CHECK_HOUR
        self.lock = Lock()
        try:
            records = json.loads(self.file.read_text())
        except (OSError, ValueError):
            records = {}
        self.records = records if isinstance(records, dict) else {}

    def view(self, name):
        with self.lock:
            record = self.records.get(name)
            return dict(record) if record else None

    def blocked(self, name):
        """Whether the last decided check found this account isn't getting Ultrafast."""
        with self.lock:
            return (self.records.get(name) or {}).get("verdict") == NOT_DELIVERING

    def due(self, name, now=None):
        now = time.time() if now is None else now
        with self.lock:
            record = self.records.get(name)
        if not record:
            return True
        attempted = record.get("attempted_at") or 0
        unread = record.get("unread") or 0
        if unread:
            return now - attempted >= min(RETRY_SECONDS * 2 ** (unread - 1), RETRY_LIMIT)
        if record.get("verdict") == NOT_DELIVERING:
            return now - attempted >= RECHECK_SECONDS
        return attempted < last_morning(now, self.hour)

    def _save_locked(self):
        temporary = self.file.with_name(self.file.name + ".tmp")
        with open(temporary, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            json.dump(self.records, output, indent=2)
        temporary.replace(self.file)

    def prune(self, active_names):
        """Remove stored check records for credentials no longer in the pool."""
        keep = set(active_names)
        with self.lock:
            stale = [name for name in self.records if name not in keep]
            if not stale:
                return 0
            for name in stale:
                del self.records[name]
            self._save_locked()
            return len(stale)

    def store(self, name, verdict, samples, model, now=None):
        """Save a check. An undecided one keeps the earlier verdict and only schedules a retry.
        Returns whether the verdict changed."""
        now = time.time() if now is None else now
        with self.lock:
            record = dict(self.records.get(name) or {})
            before = record.get("verdict")
            record["attempted_at"] = int(now)
            if verdict is None:
                record["unread"] = (record.get("unread") or 0) + 1
            else:
                full = [sample for sample in samples if complete(sample)]
                best = max(full, key=rate)
                record.update({"verdict": verdict, "tok_s": round(rate(best), 1), "tokens": best["tokens"],
                               "seconds": best["seconds"], "model": model, "checked_at": int(now), "unread": 0})
            self.records[name] = record
            while len(self.records) > MAX_RECORDS:
                oldest = min(self.records, key=lambda key: (self.records[key] or {}).get("attempted_at", 0))
                del self.records[oldest]
            self._save_locked()
            return record.get("verdict") != before
