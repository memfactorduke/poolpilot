"""Per-turn generation speed and token use: tokens per second by model and the speed asked for, plus each turn's
input, cached input and output tokens.

Each completed upstream turn becomes one `turn_speeds` row. WebSocket traces timestamp every event, so a turn gets
its time to first output and its generation time (first output to completion). HTTP traces only record when the
upstream response began and, through the trace file's modification time, when the request finished, so they get
a total time only. `served_speed` is what the provider reported back (OpenAI's `service_tier`, Anthropic's
`usage.speed`), not what the hub sent: it's how to tell a request that asked for Ultrafast from one that got it.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

import trace_chunks

SPEED_TABLE = "turn_speeds"
SPEED_COLUMNS = (
    "trace_id", "turn", "started_at", "provider", "account", "model", "transport", "requested_speed",
    "served_speed", "output_tokens", "reasoning_tokens", "ttft_ms", "generation_ms", "total_ms", "input_tokens",
    "cached_input_tokens",
)
_CREATE = f"""
CREATE TABLE IF NOT EXISTS {SPEED_TABLE} (
    trace_id String,
    turn UInt16,
    started_at DateTime64(3, 'UTC'),
    ingested_at DateTime64(3, 'UTC') DEFAULT now64(3),
    provider LowCardinality(String),
    account String,
    model LowCardinality(String),
    transport LowCardinality(String),
    requested_speed LowCardinality(String),
    served_speed LowCardinality(String),
    output_tokens UInt32,
    reasoning_tokens UInt32,
    ttft_ms UInt32,
    generation_ms UInt32,
    total_ms UInt32,
    input_tokens UInt32 DEFAULT 0,
    cached_input_tokens UInt32 DEFAULT 0
) ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(started_at)
ORDER BY (started_at, trace_id, turn)
"""
_INSERT = f"INSERT INTO {SPEED_TABLE} ({', '.join(SPEED_COLUMNS)}) FORMAT JSONEachRow"

_SECTION = re.compile(rb"^=== ([A-Z][A-Z 0-9]*) ===\r?$", re.M)
_TIMESTAMP = re.compile(rb"^Timestamp: (\S+)\r?$", re.M)
_AUTH_ID = re.compile(rb"^Auth: .*?\bprovider=([^,\s]*).*?\bauth_id=([^,\s]*)", re.M)
_TYPE = re.compile(rb'^\{"type":"([A-Za-z_.]+)"')
_DONE = {"response.completed", "response.incomplete", "response.done"}
_FAILED = {"response.failed", "error"}
# Events that carry generated output. The first one marks the end of queueing and prompt processing.
_OUTPUT = re.compile(r"^response\.(output_item\.added|[a-z_.]*delta)$|^content_block_(start|delta)$")

_SPEEDS = {"": "standard", "default": "standard", "standard": "standard", "auto": "standard",
           "flex": "flex", "fast": "fast", "priority": "fast", "ultrafast": "ultrafast"}


# Columns added after the table first shipped. Rows recorded before then read 0 until `backfill` rewrites them.
_ADDED = (("input_tokens", "UInt32 DEFAULT 0"), ("cached_input_tokens", "UInt32 DEFAULT 0"))


def init_schema(db):
    db.query(_CREATE)
    present = {row["name"] for row in db.rows(
        "SELECT name FROM system.columns WHERE database = currentDatabase() AND table = {table:String}",
        {"table": SPEED_TABLE})}
    for name, kind in _ADDED:
        if name not in present:
            db.query(f"ALTER TABLE {SPEED_TABLE} ADD COLUMN IF NOT EXISTS {name} {kind}")


def speed_name(value, served=False):
    """Standard, fast, ultrafast or flex; "" for a served speed the provider didn't report."""
    value = value.lower() if isinstance(value, str) else ""
    if served and value in ("", "auto"):
        return ""
    return _SPEEDS.get(value, value)


def _parse_time(raw):
    value = raw.decode("ascii", "replace")
    value = re.sub(r"\.(\d+)(?=Z|[+-])", lambda m: "." + m[1][:6].ljust(6, "0"), value).replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _clock(stamp):
    utc = stamp.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%d %H:%M:%S.") + f"{utc.microsecond // 1000:03d}"


def _ms(start, end):
    return max(0, round((end - start).total_seconds() * 1000)) if start and end else 0


def _json(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _sections(raw):
    markers = list(_SECTION.finditer(raw))
    return [(m.group(1), raw[m.end():markers[i + 1].start() if i + 1 < len(markers) else len(raw)])
            for i, m in enumerate(markers)]


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _input(usage):
    """(input tokens, cached input tokens) from a usage object of either API. Anthropic reports cache reads and
    writes apart from `input_tokens`; OpenAI includes cached tokens in `input_tokens`."""
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
        cached = _int(usage.get("cache_read_input_tokens"))
        return _int(usage.get("input_tokens")) + cached + _int(usage.get("cache_creation_input_tokens")), cached
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached = _int(details.get("cached_tokens")) if isinstance(details, dict) else 0
    return _int(usage.get("input_tokens", usage.get("prompt_tokens"))), cached


def _usage(event):
    """(output tokens, reasoning tokens, served speed, model, input tokens, cached input tokens) from a completion
    event of either API."""
    nested = event.get("response") or event.get("message")
    response = nested if isinstance(nested, dict) else event
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else event.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    output = usage.get("output_tokens", usage.get("completion_tokens", 0))
    details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    reasoning = details.get("reasoning_tokens", details.get("thinking_tokens", 0)) if isinstance(details, dict) else 0
    served = response.get("service_tier") or usage.get("speed") or usage.get("service_tier")
    model = response.get("model")
    return (_int(output), _int(reasoning), speed_name(served, served=True), model if isinstance(model, str) else "",
            *_input(usage))


def _attempts(raw):
    """Upstream attempts in order: (start time, provider, auth id)."""
    attempts = []
    for label, section in _sections(raw):
        if not label.startswith(b"API REQUEST"):
            continue
        stamp = _TIMESTAMP.search(section)
        auth = _AUTH_ID.search(section)
        if auth:
            attempts.append((_parse_time(stamp.group(1)) if stamp else None,
                             auth.group(1).decode(), auth.group(2).decode()))
    return attempts


def _account_at(attempts, moment, default):
    """The credential of the last upstream attempt that started before `moment` (a retry replaces a failure)."""
    chosen = default
    for started, provider, account in attempts:
        if started is None or moment is None or started <= moment:
            chosen = (provider, account)
    return chosen


def _websocket_turns(timeline):
    """One dict per completed turn from a downstream WebSocket timeline."""
    turns, turn, stamp, event = [], None, None, b""
    for line in timeline.splitlines():
        if line.startswith(b"Timestamp: "):
            stamp = _parse_time(line[11:].strip())
            continue
        if line.startswith(b"Event: "):
            event = line[7:].strip()
            continue
        kind = _TYPE.match(line)
        if not kind:
            continue
        kind = kind.group(1).decode()
        if event.endswith(b"request") and kind == "response.create":
            body = _json(line)
            turn = {"asked": stamp, "model": body.get("model") if isinstance(body.get("model"), str) else "",
                    "requested": speed_name(body.get("service_tier")), "first": None}
        elif turn is None or not event.endswith(b"response"):
            continue
        elif kind == "response.created":
            created = _json(line).get("response") or {}
            turn["prewarm"] = str(created.get("id", "")).startswith("resp_prewarm")
        elif turn["first"] is None and _OUTPUT.match(kind):
            turn["first"] = stamp
        elif kind in _DONE:
            output, reasoning, served, model, used, cached = _usage(_json(line))
            if output and not turn.get("prewarm"):
                turns.append({**turn, "done": stamp, "output": output, "reasoning": reasoning, "served": served,
                              "model": turn["model"] or model, "input": used, "cached": cached})
            turn = None
        elif kind in _FAILED:
            turn = None
    return turns


def _http_turn(raw, sections, modified_ns):
    """The single turn of an HTTP trace, timed from the upstream request to the trace file's last write."""
    body = next((_json(section) for label, section in sections if label == b"REQUEST BODY"), {})
    requested = speed_name(body.get("service_tier") or body.get("speed"))
    output = reasoning = used = cached = 0
    served = upstream_model = ""
    for label, section in sections:
        if label != b"RESPONSE" and not label.startswith(b"API RESPONSE"):
            continue
        for line in section.splitlines():
            line = line.strip()
            if line.startswith(b"data:"):
                line = line[5:].lstrip()
            if line.startswith(b"{") and b'"usage"' in line:
                # Anthropic reports the speed when the message starts and the final token counts when it ends.
                tokens, thought, speed, model, prompt, hit = _usage(_json(line))
                if tokens:
                    output, reasoning = tokens, thought
                if prompt:  # Anthropic counts input at message_start; later events may repeat it or report 0
                    used, cached = prompt, hit
                served, upstream_model = speed or served, model or upstream_model
    if not output:
        return []
    first_request = next((_TIMESTAMP.search(section) for label, section in sections
                          if label.startswith(b"API REQUEST") and _TIMESTAMP.search(section)), None)
    asked = _parse_time(first_request.group(1)) if first_request else None
    done = datetime.fromtimestamp(modified_ns / 1e9, timezone.utc) if modified_ns else None
    model = body.get("model") if isinstance(body.get("model"), str) else ""
    return [{"asked": asked, "first": None, "done": done, "model": model or upstream_model, "requested": requested,
             "output": output, "reasoning": reasoning, "served": served, "input": used, "cached": cached}]


def turn_rows(trace, raw, modified_ns, untimed=False):
    """`turn_speeds` rows for a successful trace. `trace` is the row traces.py built for it.

    A turn without a finish time is skipped unless `untimed`, which saves it with its token counts and every
    duration 0, for token totals only (the speed report ignores turns with no total time)."""
    if trace["status"] not in (101, 200):
        return []
    sections = _sections(raw)
    timeline = next((section for label, section in sections if label == b"WEBSOCKET TIMELINE"), None)
    turns = _websocket_turns(timeline) if timeline is not None else _http_turn(raw, sections, modified_ns)
    attempts = _attempts(raw)
    rows = []
    for index, turn in enumerate(turns):
        if turn["asked"] is None or (turn["done"] is None and not untimed):
            continue
        provider, account = _account_at(attempts, turn["done"], (trace["provider"], trace["account"]))
        rows.append({
            "trace_id": trace["trace_id"], "turn": index, "started_at": _clock(turn["asked"]),
            "provider": provider, "account": account, "model": turn["model"] or trace["model"],
            "transport": trace["downstream_transport"], "requested_speed": turn["requested"],
            "served_speed": turn["served"], "output_tokens": turn["output"], "reasoning_tokens": turn["reasoning"],
            "ttft_ms": _ms(turn["asked"], turn["first"]), "generation_ms": _ms(turn["first"], turn["done"]),
            "total_ms": _ms(turn["asked"], turn["done"]), "input_tokens": turn["input"],
            "cached_input_tokens": turn["cached"],
        })
    return rows


# While a WebSocket session is open, the proxy spools each of its requests to its own file under the logs folder
# and publishes the whole session as one trace only when the socket closes, which can be half an hour later.
OPEN_TURN_FOLDER = "request-log-parts-websocket-timeline-"


def _open_turn_files(logs_dir):
    """Every spool file of an open WebSocket session. Sessions close mid-listing, so a vanished folder is skipped
    (pathlib's glob raises on one)."""
    try:
        folders = [entry.path for entry in os.scandir(logs_dir) if entry.name.startswith(OPEN_TURN_FOLDER)]
    except OSError:
        return
    for folder in folders:
        try:
            names = [entry.name for entry in os.scandir(folder)]
        except OSError:
            continue
        yield from (Path(folder, name) for name in names if name.startswith("request-") and name.endswith(".tmp"))


def turn_key(asked_ms, input_tokens, output_tokens):
    """What identifies one turn both in an open session's spool file and, once published, in `turn_speeds`."""
    return int(asked_ms), int(input_tokens), int(output_tokens)


def open_turns(logs_dir, since, cache):
    """Turns finished at or after `since` (Unix seconds) in WebSocket sessions that are still open.

    Each is a dict with `key` (see `turn_key`), `done` (Unix seconds) and the token counts. `cache` maps a spool
    file to its last parse so unchanged files aren't read again; files no longer listed drop out of it."""
    seen, turns = set(), []
    for path in _open_turn_files(logs_dir):
        try:
            meta = path.stat()
            if meta.st_mtime < since:
                continue
            identity = (meta.st_size, meta.st_mtime_ns)
            seen.add(path)
            if path not in cache or cache[path][0] != identity:
                cache[path] = (identity, _websocket_turns(path.read_bytes()))
        except OSError:  # the session closed and the proxy removed its spool
            continue
        for turn in cache[path][1]:
            if turn["asked"] is None or turn["done"] is None or turn["done"].timestamp() < since:
                continue
            asked_ms = int(turn["asked"].timestamp()) * 1000 + turn["asked"].microsecond // 1000
            turns.append({"key": turn_key(asked_ms, turn["input"], turn["output"]), "done": turn["done"].timestamp(),
                          "input_tokens": turn["input"], "cached_input_tokens": turn["cached"],
                          "output_tokens": turn["output"], "reasoning_tokens": turn["reasoning"]})
    for path in set(cache) - seen:
        del cache[path]
    return turns


def insert(db, rows):
    if rows:
        db.query(_INSERT, data="".join(json.dumps(row) + "\n" for row in rows).encode())


_BACKFILL_BATCH_BYTES = 8 * 1024 * 1024  # trace bytes per read; ClickHouse is capped at 1 GiB on the hub


def backfill(db, trace_row):
    """Save turns for traces stored before turns were recorded, and add input token counts to turns recorded
    before those were. Returns the number of turns saved.

    WebSocket traces time every event. An HTTP trace's finish time was its file's, which is gone, so a new HTTP turn
    is saved untimed (token counts only), and a recorded one is rewritten with the finish time it was saved with."""
    known = {row["trace_id"]: row for row in db.rows(
        f"SELECT trace_id, max(input_tokens) AS input_tokens, "
        f"max(toUnixTimestamp64Milli(started_at) + total_ms) AS done_ms FROM {SPEED_TABLE} FINAL GROUP BY trace_id")}
    pending = []
    for row in db.rows("SELECT trace_id, any(size_bytes) AS size_bytes, any(downstream_transport) AS transport "
                       "FROM traces WHERE status IN (101, 200) GROUP BY trace_id"):
        done = known.get(row["trace_id"])
        if done is None:
            pending.append((row["trace_id"], int(row["size_bytes"]), 0))
        elif not int(done["input_tokens"]):
            pending.append((row["trace_id"], int(row["size_bytes"]), int(done["done_ms"]) * 1_000_000))
    saved, batch, size = 0, {}, 0
    for index, (trace_id, bytes_, finished_ns) in enumerate(pending):
        batch[trace_id] = finished_ns
        size += bytes_
        if size >= _BACKFILL_BATCH_BYTES or index == len(pending) - 1:
            saved += _backfill_batch(db, trace_row, batch)
            batch, size = {}, 0
    return saved


def _backfill_batch(db, trace_row, finished):
    """`finished` maps trace IDs to the finish time (Unix ns) to time an HTTP turn with, or 0."""
    rows = []
    for trace_id, body in trace_chunks.bodies(db, list(finished)).items():
        trace = trace_row(body) if body else None
        if trace:
            finished_ns = finished.get(trace_id, 0)
            rows += turn_rows({**trace, "trace_id": trace_id}, body, finished_ns, untimed=not finished_ns)
    insert(db, rows)
    return len(rows)
