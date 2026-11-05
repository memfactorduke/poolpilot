"""Per-turn generation speed: tokens per second by model, the speed asked for, and the speed the provider served.

Each completed upstream turn becomes one `turn_speeds` row. WebSocket traces timestamp every event, so a turn gets
its time to first output and its generation time (first output to completion). HTTP traces only record when the
upstream response began and, through the trace file's modification time, when the request finished, so they get
a total time only. `served_speed` is what the provider reported back (OpenAI's `service_tier`, Anthropic's
`usage.speed`), not what the hub sent: it's how to tell a request that asked for Ultrafast from one that got it.
"""

import base64
from datetime import datetime, timezone
import json
import re

SPEED_TABLE = "turn_speeds"
SPEED_COLUMNS = (
    "trace_id", "turn", "started_at", "provider", "account", "model", "transport", "requested_speed",
    "served_speed", "output_tokens", "reasoning_tokens", "ttft_ms", "generation_ms", "total_ms",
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
    total_ms UInt32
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


def init_schema(db):
    db.query(_CREATE)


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


def _usage(event):
    """(output tokens, reasoning tokens, served speed, model) from a completion event of either API."""
    nested = event.get("response") or event.get("message")
    response = nested if isinstance(nested, dict) else event
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else event.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    output = usage.get("output_tokens", usage.get("completion_tokens", 0))
    details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    reasoning = details.get("reasoning_tokens", details.get("thinking_tokens", 0)) if isinstance(details, dict) else 0
    served = response.get("service_tier") or usage.get("speed") or usage.get("service_tier")
    model = response.get("model")
    return (output if isinstance(output, int) else 0, reasoning if isinstance(reasoning, int) else 0,
            speed_name(served, served=True), model if isinstance(model, str) else "")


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
            output, reasoning, served, model = _usage(_json(line))
            if output and not turn.get("prewarm"):
                turns.append({**turn, "done": stamp, "output": output, "reasoning": reasoning, "served": served,
                              "model": turn["model"] or model})
            turn = None
        elif kind in _FAILED:
            turn = None
    return turns


def _http_turn(raw, sections, modified_ns):
    """The single turn of an HTTP trace, timed from the upstream request to the trace file's last write."""
    body = next((_json(section) for label, section in sections if label == b"REQUEST BODY"), {})
    requested = speed_name(body.get("service_tier") or body.get("speed"))
    output = reasoning = 0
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
                tokens, thought, speed, model = _usage(_json(line))
                if tokens:
                    output, reasoning = tokens, thought
                served, upstream_model = speed or served, model or upstream_model
    if not output or not modified_ns:
        return []
    first_request = next((_TIMESTAMP.search(section) for label, section in sections
                          if label.startswith(b"API REQUEST") and _TIMESTAMP.search(section)), None)
    asked = _parse_time(first_request.group(1)) if first_request else None
    done = datetime.fromtimestamp(modified_ns / 1e9, timezone.utc)
    model = body.get("model") if isinstance(body.get("model"), str) else ""
    return [{"asked": asked, "first": None, "done": done, "model": model or upstream_model, "requested": requested,
             "output": output, "reasoning": reasoning, "served": served}]


def turn_rows(trace, raw, modified_ns):
    """`turn_speeds` rows for a successful trace. `trace` is the row traces.py built for it."""
    if trace["status"] not in (101, 200):
        return []
    sections = _sections(raw)
    timeline = next((section for label, section in sections if label == b"WEBSOCKET TIMELINE"), None)
    turns = _websocket_turns(timeline) if timeline is not None else _http_turn(raw, sections, modified_ns)
    attempts = _attempts(raw)
    rows = []
    for index, turn in enumerate(turns):
        if turn["asked"] is None or turn["done"] is None:
            continue
        provider, account = _account_at(attempts, turn["done"], (trace["provider"], trace["account"]))
        rows.append({
            "trace_id": trace["trace_id"], "turn": index, "started_at": _clock(turn["asked"]),
            "provider": provider, "account": account, "model": turn["model"] or trace["model"],
            "transport": trace["downstream_transport"], "requested_speed": turn["requested"],
            "served_speed": turn["served"], "output_tokens": turn["output"], "reasoning_tokens": turn["reasoning"],
            "ttft_ms": _ms(turn["asked"], turn["first"]), "generation_ms": _ms(turn["first"], turn["done"]),
            "total_ms": _ms(turn["asked"], turn["done"]),
        })
    return rows


def insert(db, rows):
    if rows:
        db.query(_INSERT, data="".join(json.dumps(row) + "\n" for row in rows).encode())


_BACKFILL_BATCH_BYTES = 8 * 1024 * 1024  # trace bytes per read; ClickHouse is capped at 1 GiB on the hub


def backfill(db, trace_row):
    """Save turn speeds for WebSocket traces stored before they were measured. Returns the number of turns saved.

    Only WebSocket traces have per-event times; an HTTP trace's finish time was its file's, which is gone."""
    done = {row["trace_id"] for row in db.rows(f"SELECT DISTINCT trace_id FROM {SPEED_TABLE}")}
    pending = [row for row in db.rows(
        "SELECT trace_id, any(size_bytes) AS size_bytes FROM traces "
        "WHERE downstream_transport = 'websocket' AND status = 101 GROUP BY trace_id")
        if row["trace_id"] not in done]
    saved, batch, size = 0, [], 0
    for index, row in enumerate(pending):
        batch.append(row["trace_id"])
        size += int(row["size_bytes"])
        if size >= _BACKFILL_BATCH_BYTES or index == len(pending) - 1:
            saved += _backfill_batch(db, trace_row, batch)
            batch, size = [], 0
    return saved


def _backfill_batch(db, trace_row, ids):
    params = {"ids": "[" + ",".join("'" + re.sub(r"[^0-9a-f]", "", trace_id) + "'" for trace_id in ids) + "]"}
    raw = db.query("SELECT trace_id, base64Encode(trace) FROM traces WHERE trace_id IN {ids:Array(String)} "
                   "LIMIT 1 BY trace_id SETTINGS max_threads = 1, max_block_size = 8, "
                   "output_format_parallel_formatting = 0 FORMAT TSV", params) or b""
    rows = []
    for line in raw.splitlines():
        trace_id, _, encoded = line.partition(b"\t")
        body = base64.b64decode(encoded) if encoded else b""
        trace = trace_row(body) if body else None
        if trace:
            rows += turn_rows({**trace, "trace_id": trace_id.decode()}, body, 0)
    insert(db, rows)
    return len(rows)
