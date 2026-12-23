#!/usr/bin/env python3
"""Outage-notice bookkeeping for the Grok Bot's PoolPilot alerts routine. Standard library only.

When PoolPilot has been unreachable for over an hour, the routine tells Mem once a day. A notice is pending from the
moment a send starts until SendToUser answers; it counts as sent (confirmed) only after SendToUser succeeds. This file
is the only record of delivery: handoff summaries and memory notes are never evidence either way.

  poolpilot_notice.py check-ok
  poolpilot_notice.py check-failed --error TEXT [--http CODE]
  poolpilot_notice.py delivered --message-id ID
  poolpilot_notice.py delivery-failed --error TEXT
  poolpilot_notice.py status

check-failed prints one line that decides the run:
  SILENT: <why>   say nothing
  NOTIFY          send one notice, then run `delivered` or `delivery-failed` straight away
  VERIFY: <what>  an earlier send was never confirmed; look it up instead of sending again

Every check is appended verbatim to checks.jsonl beside the state, so a later investigation has the real error text.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import gzip
import json
import os
from pathlib import Path
import re
import sys

try:
    from zoneinfo import ZoneInfo
    LOCAL = ZoneInfo("America/New_York")
except ImportError:  # Python < 3.9: fall back to the box's own zone
    LOCAL = None

UNREACHABLE_BEFORE_NOTICE = 3600  # seconds of failed checks before Mem is told
UNCONFIRMED_AFTER = 1800  # a send still pending this long is looked up, never resent blind
ATTEMPTS_PER_DAY = 3
ROTATE_LOG_BYTES = 4 * 1024 * 1024  # lossless stream-rotation threshold (4 MiB)
ROTATE_CHUNK_BYTES = 65536
_YEAR_MONTH = re.compile(r"^\d{4}-\d{2}")


def state_dir():
    return Path(os.environ.get("POOLPILOT_NOTICE_DIR") or Path(__file__).resolve().parent)


def iso(moment):
    return moment.astimezone(LOCAL).isoformat(timespec="seconds") if LOCAL else moment.astimezone().isoformat(timespec="seconds")


def local_day(moment):
    return (moment.astimezone(LOCAL) if LOCAL else moment.astimezone()).date().isoformat()


def clock(moment_text):
    return datetime.fromisoformat(moment_text).strftime("%-I:%M %p")


class Book:
    """The state file, locked for the whole command so overlapping runs can't interleave."""

    def __init__(self, directory, rotate_bytes=ROTATE_LOG_BYTES):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "notice-state.json"
        self.log_path = directory / "checks.jsonl"
        self.rotate_bytes = rotate_bytes
        self.lock = open(directory / "notice-state.lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.state.setdefault("unreachable_since", None)
        self.state.setdefault("last_ok", None)
        self.state.setdefault("notice", None)

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, indent=2) + "\n")
        os.replace(temporary, self.path)

    def _archive_month(self, record):
        at = record.get("at") if isinstance(record, dict) else None
        if isinstance(at, str):
            match = _YEAR_MONTH.match(at)
            if match:
                return match.group(0)
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _rotate_log(self, record):
        """Losslessly stream-rotate checks.jsonl into checks.YYYY-MM.jsonl.gz in 64 KiB blocks."""
        archive_path = self.log_path.with_name(f"checks.{self._archive_month(record)}.jsonl.gz")
        prev_size = archive_path.stat().st_size if archive_path.exists() else None
        try:
            with open(self.log_path, "rb") as source, gzip.open(archive_path, "ab") as archive:
                while True:
                    chunk = source.read(ROTATE_CHUNK_BYTES)
                    if not chunk:
                        break
                    archive.write(chunk)
        except BaseException:
            if prev_size is None:
                try:
                    archive_path.unlink()
                except OSError:
                    pass
            else:
                try:
                    os.truncate(archive_path, prev_size)
                except OSError:
                    pass
            raise
        with open(self.log_path, "wb"):
            pass

    def log(self, record):
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with open(self.log_path, "ab") as output:
            output.write(line)
            size = output.tell()
        if self.rotate_bytes and size > self.rotate_bytes:
            self._rotate_log(record)

    def today(self, now):
        notice = self.state["notice"]
        return notice if notice and notice.get("day") == local_day(now) else None

    def check_ok(self, now):
        self.log({"at": iso(now), "ok": True})
        self.state["unreachable_since"] = None
        self.state["last_ok"] = iso(now)
        self.save()
        return "OK"

    def check_failed(self, now, error, http=None):
        self.log({"at": iso(now), "ok": False, "http": http, "error": error})
        if self.state["unreachable_since"] is None:
            self.state["unreachable_since"] = iso(now)
        self.save()
        if http == 404:
            return "SILENT: HTTP 404 always stays silent."
        down = (now - datetime.fromisoformat(self.state["unreachable_since"])).total_seconds()
        if down < UNREACHABLE_BEFORE_NOTICE:
            return f"SILENT: unreachable for {int(down // 60)} min, under an hour."
        notice = self.today(now)
        if notice and notice["status"] == "confirmed":
            return (f"SILENT: today's notice was delivered at {clock(notice['confirmed_at'])} "
                    f"(message {notice.get('message_id') or 'id not recorded'}).")
        if notice and notice["status"] == "pending":
            waited = (now - datetime.fromisoformat(notice["attempted_at"])).total_seconds()
            if waited < UNCONFIRMED_AFTER:
                return f"SILENT: a send started at {clock(notice['attempted_at'])} is still awaiting its result."
            return (f"VERIFY: the send started at {clock(notice['attempted_at'])} was never confirmed. Look for a "
                    f"SendToUser result after that time today. If one succeeded, run `delivered --message-id <id>`; "
                    f"if there is none, run `delivery-failed --error \"no send record\"`. Send nothing this run.")
        if notice and notice["attempts"] >= ATTEMPTS_PER_DAY:
            return f"SILENT: {notice['attempts']} sends failed today; no more tries until tomorrow."
        attempts = (notice or {}).get("attempts", 0) + 1
        self.state["notice"] = {"day": local_day(now), "status": "pending", "attempts": attempts,
                                "attempted_at": iso(now), "confirmed_at": None, "message_id": None, "error": None,
                                "unreachable_since": self.state["unreachable_since"]}
        self.save()
        return "NOTIFY"

    def delivered(self, now, message_id):
        notice = self.today(now) or {"day": local_day(now), "attempts": 1, "attempted_at": iso(now), "error": None,
                                     "unreachable_since": self.state["unreachable_since"]}
        notice.update(status="confirmed", confirmed_at=iso(now), message_id=message_id)
        self.state["notice"] = notice
        self.save()
        return f"CONFIRMED: today's notice is delivered (message {message_id}). No more notices today."

    def delivery_failed(self, now, error):
        notice = self.today(now)
        if notice is None or notice["status"] == "confirmed":
            return "UNCHANGED: no unconfirmed send today."
        notice.update(status="failed", error=error)
        self.save()
        return f"FAILED: recorded; the next failed check may send again ({notice['attempts']} of {ATTEMPTS_PER_DAY} used today)."


def main(argv=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-ok")
    failed = commands.add_parser("check-failed")
    failed.add_argument("--error", required=True, help="the error text exactly as the tool or connector returned it")
    failed.add_argument("--http", type=int, help="HTTP status, if the error carried one")
    sent = commands.add_parser("delivered")
    sent.add_argument("--message-id", required=True)
    lost = commands.add_parser("delivery-failed")
    lost.add_argument("--error", required=True)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    book = Book(state_dir())
    try:
        if args.command == "check-ok":
            return book.check_ok(now)
        if args.command == "check-failed":
            return book.check_failed(now, args.error, args.http)
        if args.command == "delivered":
            return book.delivered(now, args.message_id)
        if args.command == "delivery-failed":
            return book.delivery_failed(now, args.error)
        return json.dumps(book.state, indent=2)
    finally:
        book.lock.close()


if __name__ == "__main__":
    print(main())
    sys.exit(0)
