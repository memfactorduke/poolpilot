"""Per-turn generation speed and token use: tokens per second by model and the speed asked for, plus each turn's
input, cached input and output tokens.

Each completed upstream turn becomes one `turn_speeds` row. WebSocket traces timestamp every event, so a turn gets
its time to first output and its generation time (first output to completion). HTTP traces only record when the
upstream response began and, through the trace file's modification time, when the request finished, so they get
a total time only. `served_speed` is what the provider reported back (OpenAI's `service_tier`, Anthropic's
`usage.speed`), not what the hub sent: it's how to tell a request that asked for Ultrafast from one that got it.
"""

from array import array
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time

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

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Bounded open-turn spool scanning constants.
RING_SLOTS = 300  # 5 minutes at 1-second granularity (12 KiB of UInt64 counters)
_RING_STRIDE = 5  # turns, input_tokens, cached_input_tokens, output_tokens, reasoning_tokens
OPEN_TURN_CACHE_MAX = 4096  # bounded LRU active spool file offset entries
_OPEN_READ_BLOCK = 65536
_OPEN_JSON_PARSE_LIMIT = 262144
_OPEN_TAIL_WINDOW = 32768
_OPEN_RECENT_CAP = 2048
_TURN_RECORD_WIDTH = 6  # asked_ms, done_us, input, cached, output, reasoning
_BLOOM_BYTES = 16384  # 128 Kbit per generation (allocated lazily only when LRU evicts)
_KEYSET_LIMIT = 1000

_EV_NONE = 0
_EV_REQ = 1
_EV_RESP = 2

_scan_gen_lock = threading.Lock()
_scan_gen = 0


def _next_gen():
    global _scan_gen
    with _scan_gen_lock:
        _scan_gen += 1
        return _scan_gen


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


def _parse_time_us(raw):
    stamp = _parse_time(raw)
    if stamp is None:
        return None
    delta = stamp.astimezone(timezone.utc) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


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


def _extract_usage_obj(buf):
    """Extract the trailing `"usage":{...}` object from a bounded tail slice of a giant JSON completion line."""
    pos = buf.rfind(b'"usage":')
    if pos < 0:
        return {}
    brace = buf.find(b"{", pos + 8)
    if brace < 0:
        return {}
    depth = 0
    in_str = False
    esc = False
    for idx in range(brace, len(buf)):
        ch = buf[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == 92:  # '\\'
                esc = True
            elif ch == 34:  # '"'
                in_str = False
        else:
            if ch == 34:
                in_str = True
            elif ch == 123:  # '{'
                depth += 1
            elif ch == 125:  # '}'
                depth -= 1
                if depth == 0:
                    usage = _json(bytes(buf[brace:idx + 1]))
                    return {"usage": usage} if usage else {}
    return {}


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


class SpeedsCollector:
    """Single-pass streaming extractor for per-turn speed & token rows (zero full-trace retention)."""

    __slots__ = (
        "section", "attempts", "_req_stamp", "_req_auth", "first_api_request_stamp",
        "has_ws_timeline", "_in_first_ws", "_ws_stamp", "_ws_event", "_ws_turn", "ws_turns",
        "_saw_request_body", "http_model", "http_requested",
        "http_output", "http_reasoning", "http_used", "http_cached", "http_served", "http_upstream_model",
    )

    def __init__(self):
        self.section = b""
        self.attempts = []
        self._req_stamp = None
        self._req_auth = None
        self.first_api_request_stamp = None
        self.has_ws_timeline = False
        self._in_first_ws = False
        self._ws_stamp = None
        self._ws_event = b""
        self._ws_turn = None
        self.ws_turns = []
        self._saw_request_body = False
        self.http_model = ""
        self.http_requested = "standard"
        self.http_output = 0
        self.http_reasoning = 0
        self.http_used = 0
        self.http_cached = 0
        self.http_served = ""
        self.http_upstream_model = ""

    def _flush_api_request(self):
        if self.section.startswith(b"API REQUEST") and self._req_auth is not None:
            self.attempts.append((self._req_stamp, self._req_auth[0], self._req_auth[1]))
        self._req_stamp = None
        self._req_auth = None

    def start_section(self, label):
        self._flush_api_request()
        self.section = label
        if label == b"WEBSOCKET TIMELINE" and not self.has_ws_timeline:
            self.has_ws_timeline = True
            self._in_first_ws = True
            self._ws_stamp = None
            self._ws_event = b""
            self._ws_turn = None
        else:
            self._in_first_ws = False

    def feed_header_line(self, normalized):
        """Consume non-JSON section metadata lines (Timestamp:, Auth:, Event:)."""
        if self.section.startswith(b"API REQUEST"):
            if self._req_stamp is None and normalized.startswith(b"Timestamp: "):
                ts = _parse_time(normalized[11:].strip())
                self._req_stamp = ts
                if self.first_api_request_stamp is None and ts is not None:
                    self.first_api_request_stamp = ts
            elif self._req_auth is None and normalized.startswith(b"Auth: "):
                auth = _AUTH_ID.match(normalized)
                if auth:
                    self._req_auth = (auth.group(1).decode(), auth.group(2).decode())
        elif self._in_first_ws:
            if normalized.startswith(b"Timestamp: "):
                self._ws_stamp = _parse_time(normalized[11:].strip())
            elif normalized.startswith(b"Event: "):
                self._ws_event = normalized[7:].strip()

    def feed_request_body_fields(self, body):
        """Consume extracted fields from `REQUEST BODY`."""
        if self._saw_request_body or not isinstance(body, dict):
            return
        self._saw_request_body = True
        self.http_requested = speed_name(body.get("service_tier") or body.get("speed"))
        model = body.get("model")
        self.http_model = model if isinstance(model, str) else ""

    def feed_ws_event_fields(self, kind, body):
        """Consume one parsed/extracted event from the first `WEBSOCKET TIMELINE` section."""
        if not self._in_first_ws or not kind:
            return
        if self._ws_event.endswith(b"request") and kind == "response.create":
            model = body.get("model") if isinstance(body, dict) else ""
            tier = body.get("service_tier") if isinstance(body, dict) else ""
            self._ws_turn = {
                "asked": self._ws_stamp,
                "model": model if isinstance(model, str) else "",
                "requested": speed_name(tier),
                "first": None,
            }
        elif self._ws_turn is None or not self._ws_event.endswith(b"response"):
            return
        elif kind == "response.created":
            created = (body.get("response") if isinstance(body, dict) else None) or {}
            if isinstance(created, dict):
                self._ws_turn["prewarm"] = str(created.get("id", "")).startswith("resp_prewarm")
        elif self._ws_turn["first"] is None and _OUTPUT.match(kind):
            self._ws_turn["first"] = self._ws_stamp
        elif kind in _DONE:
            output, reasoning, served, model, used, cached = _usage(body if isinstance(body, dict) else {})
            if output and not self._ws_turn.get("prewarm"):
                self.ws_turns.append({
                    **self._ws_turn,
                    "done": self._ws_stamp,
                    "output": output,
                    "reasoning": reasoning,
                    "served": served,
                    "model": self._ws_turn["model"] or model,
                    "input": used,
                    "cached": cached,
                })
            self._ws_turn = None
        elif kind in _FAILED:
            self._ws_turn = None

    def feed_response_usage_fields(self, event):
        """Consume extracted usage fields from `RESPONSE` or `API RESPONSE*`."""
        if self.has_ws_timeline or not isinstance(event, dict):
            return
        tokens, thought, speed, model, prompt, hit = _usage(event)
        if tokens:
            self.http_output, self.http_reasoning = tokens, thought
        if prompt:  # Anthropic counts input at message_start; later events may repeat it or report 0
            self.http_used, self.http_cached = prompt, hit
        self.http_served = speed or self.http_served
        self.http_upstream_model = model or self.http_upstream_model

    def finish(self):
        self._flush_api_request()
        self.section = b""

    def to_rows(self, trace, modified_ns, untimed=False):
        if trace["status"] not in (101, 200):
            return []
        self._flush_api_request()
        if self.has_ws_timeline:
            turns = self.ws_turns
        elif self.http_output:
            done = datetime.fromtimestamp(modified_ns / 1e9, timezone.utc) if modified_ns else None
            turns = [{
                "asked": self.first_api_request_stamp,
                "first": None,
                "done": done,
                "model": self.http_model or self.http_upstream_model,
                "requested": self.http_requested,
                "output": self.http_output,
                "reasoning": self.http_reasoning,
                "served": self.http_served,
                "input": self.http_used,
                "cached": self.http_cached,
            }]
        else:
            turns = []
        rows = []
        for index, turn in enumerate(turns):
            if turn["asked"] is None or (turn["done"] is None and not untimed):
                continue
            provider, account = _account_at(self.attempts, turn["done"], (trace["provider"], trace["account"]))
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


def _collect_from_bytes(raw):
    """Single-pass scan of raw trace bytes into a `SpeedsCollector` (avoids double `_sections()` copies)."""
    collector = SpeedsCollector()
    req_body_parts = []
    in_req_body = False
    pos = 0
    total = len(raw)
    while pos < total:
        nl = raw.find(b"\n", pos)
        end = total if nl < 0 else nl + 1
        line = raw[pos:end]
        pos = end
        normalized = line.rstrip(b"\r\n")
        marker = _SECTION.fullmatch(normalized)
        if marker:
            if in_req_body:
                collector.feed_request_body_fields(_json(b"".join(req_body_parts)))
                req_body_parts.clear()
                in_req_body = False
            label = marker.group(1)
            collector.start_section(label)
            if label == b"REQUEST BODY" and not collector._saw_request_body:
                in_req_body = True
            continue
        if in_req_body:
            req_body_parts.append(line)
            continue
        sec = collector.section
        if sec.startswith(b"API REQUEST"):
            collector.feed_header_line(normalized)
        elif collector._in_first_ws:
            if normalized.startswith(b"Timestamp: ") or normalized.startswith(b"Event: "):
                collector.feed_header_line(normalized)
            else:
                kind_match = _TYPE.match(normalized)
                if kind_match:
                    kind = kind_match.group(1).decode()
                    if (kind in ("response.create", "response.created") or kind in _DONE):
                        body = _json(normalized)
                    else:
                        body = {}
                    collector.feed_ws_event_fields(kind, body)
        elif not collector.has_ws_timeline and (sec == b"RESPONSE" or sec.startswith(b"API RESPONSE")):
            stripped = normalized.strip()
            if stripped.startswith(b"data:"):
                stripped = stripped[5:].lstrip()
            if stripped.startswith(b"{") and b'"usage"' in stripped:
                collector.feed_response_usage_fields(_json(stripped))
    if in_req_body and req_body_parts:
        collector.feed_request_body_fields(_json(b"".join(req_body_parts)))
    collector.finish()
    return collector


def turn_rows(trace, raw, modified_ns, untimed=False):
    """`turn_speeds` rows for a successful trace. `trace` is the row traces.py built for it.

    Accepts either raw trace `bytes` or a pre-extracted streaming trace view (`raw.speeds_collector`).
    A turn without a finish time is skipped unless `untimed`, which saves it with its token counts and every
    duration 0, for token totals only (the speed report ignores turns with no total time)."""
    if trace["status"] not in (101, 200):
        return []
    collector = getattr(raw, "speeds_collector", None)
    if collector is not None:
        return collector.to_rows(trace, modified_ns, untimed=untimed)
    return _collect_from_bytes(raw).to_rows(trace, modified_ns, untimed=untimed)


# While a WebSocket session is open, the proxy spools each of its requests to its own file under the logs folder
# and publishes the whole session as one trace only when the socket closes, which can be half an hour later.
OPEN_TURN_FOLDER = "request-log-parts-websocket-timeline-"


class LiveBurnRing:
    """O(1)-memory 300-slot 1-second ring buffer (~14.4 KiB) for recent open-session turn totals."""

    __slots__ = ("slots", "stamps", "counts")

    def __init__(self, slots=RING_SLOTS):
        self.slots = max(1, int(slots))
        self.stamps = array("q", [0]) * self.slots
        self.counts = array("Q", [0]) * (self.slots * _RING_STRIDE)

    def clear(self):
        stamps = self.stamps
        counts = self.counts
        for idx in range(self.slots):
            stamps[idx] = 0
        for idx in range(len(counts)):
            counts[idx] = 0

    def add(self, done_s, input_tokens, cached_input_tokens, output_tokens, reasoning_tokens):
        sec = int(done_s)
        if sec <= 0:
            return
        idx = sec % self.slots
        base = idx * _RING_STRIDE
        if self.stamps[idx] != sec:
            self.stamps[idx] = sec
            self.counts[base] = 0
            self.counts[base + 1] = 0
            self.counts[base + 2] = 0
            self.counts[base + 3] = 0
            self.counts[base + 4] = 0
        self.counts[base] += 1
        self.counts[base + 1] += max(0, int(input_tokens))
        self.counts[base + 2] += max(0, int(cached_input_tokens))
        self.counts[base + 3] += max(0, int(output_tokens))
        self.counts[base + 4] += max(0, int(reasoning_tokens))

    def subtract(self, done_s, input_tokens, cached_input_tokens, output_tokens, reasoning_tokens):
        sec = int(done_s)
        if sec <= 0:
            return
        idx = sec % self.slots
        if self.stamps[idx] != sec:
            return
        base = idx * _RING_STRIDE
        counts = self.counts
        counts[base] = counts[base] - 1 if counts[base] > 0 else 0
        for offset, amount in ((1, input_tokens), (2, cached_input_tokens),
                               (3, output_tokens), (4, reasoning_tokens)):
            amt = max(0, int(amount))
            cur = counts[base + offset]
            counts[base + offset] = cur - amt if cur > amt else 0

    def totals(self, since_s, until_s=None):
        since_sec = int(since_s)
        until_sec = None if until_s is None else int(until_s)
        turns = inp = cached = out = reas = 0
        stamps = self.stamps
        counts = self.counts
        for idx in range(self.slots):
            sec = stamps[idx]
            if sec < since_sec or (until_sec is not None and sec > until_sec):
                continue
            base = idx * _RING_STRIDE
            turns += counts[base]
            inp += counts[base + 1]
            cached += counts[base + 2]
            out += counts[base + 3]
            reas += counts[base + 4]
        return {
            "turns": turns,
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
            "reasoning_tokens": reas,
        }


class _RotatingBloom:
    """Tiny fixed-size (32 KiB) 2-generation Bloom filter preventing double-counts only if LRU evictions occur."""

    __slots__ = ("_cur", "_prev", "_rotated_at", "_window")

    def __init__(self, window=RING_SLOTS):
        self._cur = bytearray(_BLOOM_BYTES)
        self._prev = bytearray(_BLOOM_BYTES)
        self._rotated_at = 0
        self._window = max(1, int(window))

    def _rotate(self, now_s):
        if self._rotated_at == 0:
            self._rotated_at = now_s
        elif now_s - self._rotated_at >= self._window:
            self._prev = self._cur
            self._cur = bytearray(_BLOOM_BYTES)
            self._rotated_at = now_s

    def _bits(self, ino, turn_seq, asked_ms, done_us, inp, out):
        raw = f"{ino}:{turn_seq}:{asked_ms}:{done_us}:{inp}:{out}".encode()
        digest_bytes = hashlib.blake2b(raw, digest_size=8).digest()
        h1 = int.from_bytes(digest_bytes[:4], "little")
        h2 = int.from_bytes(digest_bytes[4:], "little")
        mask = (_BLOOM_BYTES * 8) - 1
        return (h1 & mask, h2 & mask, ((h1 ^ (h2 >> 3)) & mask))

    def test_and_add(self, now_s, ino, turn_seq, asked_ms, done_us, inp, out):
        self._rotate(int(now_s))
        bits = self._bits(ino, turn_seq, asked_ms, done_us, inp, out)
        cur = self._cur
        prev = self._prev
        in_cur = all(cur[b >> 3] & (1 << (b & 7)) for b in bits)
        in_prev = all(prev[b >> 3] & (1 << (b & 7)) for b in bits)
        seen = in_cur or in_prev
        if not in_cur:
            for b in bits:
                cur[b >> 3] |= 1 << (b & 7)
        return seen


class OpenTurnCache(dict):
    """Bounded LRU spool-file offset cache paired with an O(1) 300-slot `LiveBurnRing`.

    Subclasses `dict` so keys remain active spool `Path` objects (`set(cache)` contains only active files)."""

    def __init__(self, max_entries=OPEN_TURN_CACHE_MAX, slots=RING_SLOTS):
        super().__init__()
        self.max_entries = max(1, int(max_entries))
        self.ring = LiveBurnRing(slots=slots)
        self.evictions = 0
        self._bloom = None

    def _mark_seen_on_eviction(self, now_s, ino, turn_seq, asked_ms, done_us, inp, out):
        if self._bloom is None:
            self._bloom = _RotatingBloom(self.ring.slots)
        return self._bloom.test_and_add(now_s, ino, turn_seq, asked_ms, done_us, inp, out)


class _OpenFileState:
    """Compact incremental streaming state for one open WebSocket spool file."""

    __slots__ = (
        "ino", "offset", "mtime_ns", "stamp_us", "event", "asked_us",
        "prewarm", "in_turn", "turn_seq", "turns", "gen", "long_kind", "long_tail", "long_usage",
    )

    def __init__(self, ino, gen):
        self.ino = ino
        self.offset = 0
        self.mtime_ns = 0
        self.stamp_us = None
        self.event = _EV_NONE
        self.asked_us = None
        self.prewarm = False
        self.in_turn = False
        self.turn_seq = 0
        self.turns = None  # lazily allocated array('q'): 6 int64s per turn
        self.gen = gen
        self.long_kind = None  # str while mid-write inside an unterminated >256 KiB line
        self.long_tail = None  # <= 32 KiB bytearray only while mid-write inside a >256 KiB _DONE line
        self.long_usage = None  # tiny parsed usage dict if found before trailing >256 KiB output

    def add_turn(self, asked_ms, done_us, inp, cached, out, reas):
        self.turn_seq += 1
        if self.turns is None:
            self.turns = array("q")
        self.turns.extend((asked_ms, done_us, inp, cached, out, reas))
        return self.turn_seq

    def reset(self, ino):
        self.ino = ino
        self.offset = 0
        self.mtime_ns = 0
        self.stamp_us = None
        self.event = _EV_NONE
        self.asked_us = None
        self.prewarm = False
        self.in_turn = False
        self.turn_seq = 0
        self.turns = None
        self.long_kind = None
        self.long_tail = None
        self.long_usage = None

    def prune_before(self, since_us):
        turns = self.turns
        if not turns:
            return
        keep = None
        for idx in range(0, len(turns), _TURN_RECORD_WIDTH):
            if turns[idx + 1] >= since_us:
                if keep is not None:
                    keep.extend(turns[idx:idx + _TURN_RECORD_WIDTH])
            elif keep is None:
                keep = array("q", turns[:idx])
        if keep is not None:
            self.turns = keep if keep else None

    def subtract_from_ring(self, ring):
        turns = self.turns
        if not turns:
            return
        for idx in range(0, len(turns), _TURN_RECORD_WIDTH):
            ring.subtract(turns[idx + 1] // 1_000_000, turns[idx + 2], turns[idx + 3], turns[idx + 4], turns[idx + 5])


def _iter_open_turn_entries(logs_dir):
    """Lazily yield `os.DirEntry` objects for spool files of open WebSocket sessions (zero list materialization)."""
    try:
        top = os.scandir(logs_dir)
    except OSError:
        return
    with top:
        for folder in top:
            if not folder.name.startswith(OPEN_TURN_FOLDER):
                continue
            try:
                sub = os.scandir(folder.path)
            except OSError:
                continue
            with sub:
                for entry in sub:
                    name = entry.name
                    if name.startswith("request-") and name.endswith(".tmp"):
                        yield entry


def _open_turn_files(logs_dir):
    """Every spool file of an open WebSocket session. Sessions close mid-listing, so a vanished folder is skipped."""
    for entry in _iter_open_turn_entries(logs_dir):
        yield Path(entry.path)


def turn_key(asked_ms, input_tokens, output_tokens):
    """What identifies one turn both in an open session's spool file and, once published, in `turn_speeds`."""
    return int(asked_ms), int(input_tokens), int(output_tokens)


def _handle_open_line(state, line, since_us, on_turn):
    """Process one complete short line (<= _OPEN_JSON_PARSE_LIMIT) from an open WebSocket spool file."""
    line = line.rstrip(b"\r\n")
    if not line:
        return
    if line.startswith(b"Timestamp: "):
        state.stamp_us = _parse_time_us(line[11:].strip())
        return
    if line.startswith(b"Event: "):
        ev = line[7:].strip()
        state.event = _EV_REQ if ev.endswith(b"request") else _EV_RESP if ev.endswith(b"response") else _EV_NONE
        return
    match = _TYPE.match(line)
    if not match:
        return
    kind = match.group(1).decode()
    if state.event == _EV_REQ and kind == "response.create":
        state.asked_us = state.stamp_us
        state.prewarm = False
        state.in_turn = True
    elif not state.in_turn or state.event != _EV_RESP:
        return
    elif kind == "response.created":
        created = _json(line).get("response") or {}
        if isinstance(created, dict):
            state.prewarm = str(created.get("id", "")).startswith("resp_prewarm")
    elif kind in _DONE:
        output, reasoning, _, _, inp, cached = _usage(_json(line))
        if output and not state.prewarm and state.asked_us is not None and state.stamp_us is not None:
            if state.stamp_us >= since_us:
                on_turn(state.asked_us // 1000, state.stamp_us, inp, cached, output, reasoning)
        state.in_turn = False
    elif kind in _FAILED:
        state.in_turn = False


def _advance_open_file(path_str, state, meta, since_us, on_turn):
    """Stream newly appended bytes from `state.offset` in 64 KiB blocks without re-reading earlier bytes."""
    if meta.st_size == state.offset and meta.st_mtime_ns == state.mtime_ns:
        return
    with open(path_str, "rb") as fh:
        fh.seek(state.offset)
        pos = state.offset
        pending = bytearray()
        # Long-line streaming state so a 20 MiB response.create or completion line never blows RAM,
        # persisted compactly on `state` across EOF if a >256 KiB line is still mid-write.
        long_mode = state.long_kind is not None
        long_kind = state.long_kind or ""
        long_tail = state.long_tail if state.long_tail is not None else bytearray()
        long_usage = state.long_usage
        while True:
            chunk = fh.read(_OPEN_READ_BLOCK)
            if not chunk:
                break
            cpos = 0
            clen = len(chunk)
            while cpos < clen:
                nl = chunk.find(b"\n", cpos)
                if not long_mode:
                    if nl >= 0:
                        seg = chunk[cpos:nl + 1]
                        if pending:
                            pending.extend(seg)
                            line = bytes(pending)
                            pending.clear()
                        else:
                            line = seg
                        _handle_open_line(state, line, since_us, on_turn)
                        pos += len(line)
                        cpos = nl + 1
                    else:
                        pending.extend(chunk[cpos:])
                        cpos = clen
                        if len(pending) > _OPEN_JSON_PARSE_LIMIT:
                            # Classify the huge line from its prefix and stream the remainder bounded.
                            match = _TYPE.match(pending)
                            long_kind = match.group(1).decode() if match else ""
                            long_usage = None
                            if long_kind == "response.created" and state.in_turn and state.event == _EV_RESP:
                                state.prewarm = b'"id":"resp_prewarm' in pending[:4096]
                                long_tail.clear()
                            elif long_kind in _DONE and state.in_turn and state.event == _EV_RESP:
                                long_usage = _extract_usage_obj(pending) or None
                                if long_usage is not None:
                                    long_tail.clear()
                                else:
                                    long_tail = bytearray(pending[-_OPEN_TAIL_WINDOW:])
                            else:
                                long_tail.clear()
                            pos += len(pending)
                            pending.clear()
                            long_mode = True
                else:
                    end = nl + 1 if nl >= 0 else clen
                    seg = chunk[cpos:end]
                    pos += len(seg)
                    cpos = end
                    if long_kind in _DONE and state.in_turn and state.event == _EV_RESP and long_usage is None:
                        long_tail.extend(seg)
                        if len(long_tail) > _OPEN_TAIL_WINDOW * 2:
                            long_usage = _extract_usage_obj(long_tail) or None
                            if long_usage is not None:
                                long_tail.clear()
                            else:
                                del long_tail[:-_OPEN_TAIL_WINDOW]
                    if nl >= 0:
                        if state.event == _EV_REQ and long_kind == "response.create":
                            state.asked_us = state.stamp_us
                            state.prewarm = False
                            state.in_turn = True
                        elif state.in_turn and state.event == _EV_RESP:
                            if long_kind in _DONE:
                                usage_obj = long_usage if long_usage is not None else _extract_usage_obj(long_tail)
                                output, reasoning, _, _, inp, cached = _usage(usage_obj)
                                if output and not state.prewarm and state.asked_us is not None and state.stamp_us is not None:
                                    if state.stamp_us >= since_us:
                                        on_turn(state.asked_us // 1000, state.stamp_us, inp, cached, output, reasoning)
                                state.in_turn = False
                            elif long_kind in _FAILED:
                                state.in_turn = False
                        long_tail.clear()
                        long_usage = None
                        long_kind = ""
                        long_mode = False
        # Do not advance `state.offset` past an unterminated short line; for an unterminated >256 KiB
        # line, persist its compact streaming state so the next poll resumes cleanly at `pos`.
        state.offset = pos
        if long_mode:
            state.long_kind = long_kind
            if long_kind in _DONE and state.in_turn and state.event == _EV_RESP:
                state.long_usage = long_usage
                if long_usage is None:
                    if len(long_tail) > _OPEN_TAIL_WINDOW:
                        del long_tail[:-_OPEN_TAIL_WINDOW]
                    state.long_tail = long_tail
                else:
                    state.long_tail = None
            else:
                state.long_tail = None
                state.long_usage = None
        else:
            state.long_kind = None
            state.long_tail = None
            state.long_usage = None
    state.mtime_ns = meta.st_mtime_ns


def _touch_lru(cache, key, state, max_entries):
    if key in cache:
        del cache[key]
    cache[key] = state
    evicted = 0
    while len(cache) > max_entries:
        oldest = next(iter(cache))
        del cache[oldest]
        evicted += 1
    return evicted


def open_turns(logs_dir, since, cache):
    """Turns finished at or after `since` (Unix seconds) in WebSocket sessions that are still open.

    Each is a dict with `key` (see `turn_key`), `done` (Unix seconds) and the token counts. `cache` maps an
    active spool file `Path` to its compact incremental offset state (LRU-bounded to 4,096 entries) so unchanged
    bytes are never re-read and vanished files drop out automatically."""
    since_us = int(float(since) * 1_000_000)
    gen = _next_gen()
    is_ring_cache = isinstance(cache, OpenTurnCache)
    max_entries = cache.max_entries if is_ring_cache else OPEN_TURN_CACHE_MAX
    ring = cache.ring if is_ring_cache else None
    now_s = int(time.time())

    turns = []
    for entry in _iter_open_turn_entries(logs_dir):
        try:
            meta = entry.stat()
            if meta.st_mtime < since:
                continue
            path = Path(entry.path)
            existing = cache.get(path)
            if isinstance(existing, _OpenFileState):
                state = existing
                if state.ino != meta.st_ino or meta.st_size < state.offset:
                    if ring is not None:
                        state.subtract_from_ring(ring)
                    state.reset(meta.st_ino)
                state.gen = gen
            else:
                state = _OpenFileState(meta.st_ino, gen)
            evicted = _touch_lru(cache, path, state, max_entries)
            if is_ring_cache and evicted:
                cache.evictions += evicted

            def record(asked_ms, done_us, inp, cached, out, reas, _state=state):
                seq = _state.add_turn(asked_ms, done_us, inp, cached, out, reas)
                if ring is not None:
                    if not cache.evictions or not cache._mark_seen_on_eviction(now_s, _state.ino, seq, asked_ms, done_us, inp, out):
                        ring.add(done_us // 1_000_000, inp, cached, out, reas)

            _advance_open_file(entry.path, state, meta, since_us, record)
            state.prune_before(since_us)
        except OSError:  # the session closed and the proxy removed its spool
            continue

        arr = state.turns
        if arr:
            for idx in range(0, len(arr), _TURN_RECORD_WIDTH):
                done_us = arr[idx + 1]
                if done_us < since_us:
                    continue
                asked_ms, inp, cached, out, reas = arr[idx], arr[idx + 2], arr[idx + 3], arr[idx + 4], arr[idx + 5]
                turns.append({
                    "key": turn_key(asked_ms, inp, out),
                    "done": done_us / 1_000_000.0,
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "reasoning_tokens": reas,
                })

    stale = [path for path, st in cache.items() if not isinstance(st, _OpenFileState) or st.gen != gen]
    for path in stale:
        dropped = cache.pop(path, None)
        if ring is not None and isinstance(dropped, _OpenFileState):
            dropped.subtract_from_ring(ring)
    return turns


def open_turns_summary(logs_dir, since, cache=None, overlap_seconds=15):
    """O(1)-memory summary of finished turns in open WebSocket sessions since `since` (Unix seconds).

    Uses an `OpenTurnCache` (bounded 4,096-entry LRU offset cache + 300-slot 1-second `LiveBurnRing` = ~14 KiB).
    Top-level totals (`turns`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_tokens`)
    include `recent_turns`; callers combining with SQL-aggregated `turn_speeds` should subtract any turn in
    `recent_turns` (bounded to the last `overlap_seconds`, capped at 2,048 entries) already recorded in
    `turn_speeds`."""
    if cache is None:
        cache = OpenTurnCache()
    since_us = int(float(since) * 1_000_000)
    now_f = time.time()
    overlap_us = int(max(float(since), now_f - max(0.0, float(overlap_seconds))) * 1_000_000)
    gen = _next_gen()
    is_ring_cache = isinstance(cache, OpenTurnCache)
    max_entries = cache.max_entries if is_ring_cache else OPEN_TURN_CACHE_MAX
    ring = cache.ring if is_ring_cache else LiveBurnRing()
    now_s = int(now_f)
    recent = []

    for entry in _iter_open_turn_entries(logs_dir):
        try:
            meta = entry.stat()
            if meta.st_mtime < since:
                continue
            cache_key = (meta.st_dev << 64) | meta.st_ino if is_ring_cache else Path(entry.path)
            existing = cache.get(cache_key)
            if isinstance(existing, _OpenFileState):
                state = existing
                if state.ino != meta.st_ino or meta.st_size < state.offset:
                    if is_ring_cache:
                        state.subtract_from_ring(ring)
                    state.reset(meta.st_ino)
                state.gen = gen
            else:
                state = _OpenFileState(meta.st_ino, gen)
            evicted = _touch_lru(cache, cache_key, state, max_entries)
            if is_ring_cache and evicted:
                cache.evictions += evicted

            def record(asked_ms, done_us, inp, cached, out, reas, _state=state):
                seq = _state.add_turn(asked_ms, done_us, inp, cached, out, reas)
                if is_ring_cache:
                    if not cache.evictions or not cache._mark_seen_on_eviction(now_s, _state.ino, seq, asked_ms, done_us, inp, out):
                        ring.add(done_us // 1_000_000, inp, cached, out, reas)

            _advance_open_file(entry.path, state, meta, since_us, record)
            state.prune_before(since_us)
        except OSError:
            continue

        arr = state.turns
        if arr:
            for idx in range(0, len(arr), _TURN_RECORD_WIDTH):
                done_us = arr[idx + 1]
                if done_us < since_us:
                    continue
                asked_ms, inp, cached, out, reas = arr[idx], arr[idx + 2], arr[idx + 3], arr[idx + 4], arr[idx + 5]
                if not is_ring_cache:
                    ring.add(done_us // 1_000_000, inp, cached, out, reas)
                if done_us >= overlap_us and len(recent) < _OPEN_RECENT_CAP:
                    recent.append({
                        "key": turn_key(asked_ms, inp, out),
                        "done": done_us / 1_000_000.0,
                        "input_tokens": inp,
                        "cached_input_tokens": cached,
                        "output_tokens": out,
                        "reasoning_tokens": reas,
                    })

    stale = [path for path, st in cache.items() if not isinstance(st, _OpenFileState) or st.gen != gen]
    for path in stale:
        dropped = cache.pop(path, None)
        if is_ring_cache and isinstance(dropped, _OpenFileState):
            dropped.subtract_from_ring(ring)

    totals = ring.totals(since)
    totals["recent_turns"] = recent
    return totals


def insert(db, rows):
    if rows:
        db.query(_INSERT, data="".join(json.dumps(row) + "\n" for row in rows).encode())


_BACKFILL_BATCH_BYTES = 8 * 1024 * 1024  # trace bytes per read; ClickHouse is capped at 1 GiB on the hub


def _iter_rows(db, sql, params=None):
    if hasattr(db, "iter_rows"):
        return db.iter_rows(sql, params)
    return iter(db.rows(sql, params))


def _array(values):
    return "[" + ",".join("'" + re.sub(r"[^0-9a-f]", "", v) + "'" for v in values) + "]"


def _iter_backfill_pages(db, limit=None):
    """Keyset-paginate candidate traces for `backfill()` in `<= limit` pages."""
    limit = _KEYSET_LIMIT if limit is None else int(limit)
    cursor = None
    while True:
        params = None
        where = "status IN (101, 200)"
        if cursor is not None:
            where += (" AND (started_at, trace_id) > "
                      "(parseDateTime64BestEffort({after_at:String}, 3, 'UTC'), {after_id:String})")
            params = {"after_at": cursor[0], "after_id": cursor[1]}
        sql = (
            "SELECT trace_id, min(started_at) AS started_at, any(size_bytes) AS size_bytes, "
            "any(downstream_transport) AS transport "
            f"FROM traces WHERE {where} GROUP BY trace_id "
            f"ORDER BY started_at, trace_id LIMIT {int(limit)}"
        )
        page = list(_iter_rows(db, sql, params))
        if not page:
            break
        yield page
        if len(page) < limit:
            break
        last = page[-1]
        if "started_at" not in last:
            break
        next_cursor = (str(last["started_at"]), str(last["trace_id"]))
        if next_cursor == cursor:
            break
        cursor = next_cursor


def backfill(db, trace_row):
    """Save turns for traces stored before turns were recorded, and add input token counts to turns recorded
    before those were. Returns the number of turns saved.

    Keyset-paginated in `LIMIT 1000` pages so `known` and `pending` stay O(1000 rows) even at millions of traces.
    WebSocket traces time every event. An HTTP trace's finish time was its file's, which is gone, so a new HTTP turn
    is saved untimed (token counts only), and a recorded one is rewritten with the finish time it was saved with."""
    saved, batch, size = 0, {}, 0
    for page in _iter_backfill_pages(db):
        page_ids = [row["trace_id"] for row in page]
        known = {
            row["trace_id"]: row
            for row in _iter_rows(
                db,
                f"SELECT trace_id, max(input_tokens) AS input_tokens, "
                f"max(toUnixTimestamp64Milli(started_at) + total_ms) AS done_ms "
                f"FROM {SPEED_TABLE} FINAL WHERE trace_id IN {{ids:Array(String)}} GROUP BY trace_id",
                {"ids": _array(page_ids)},
            )
        }
        for row in page:
            tid = row["trace_id"]
            done = known.get(tid)
            if done is None:
                finished_ns = 0
            elif not int(done["input_tokens"]):
                finished_ns = int(done["done_ms"]) * 1_000_000
            else:
                continue
            batch[tid] = finished_ns
            size += int(row["size_bytes"])
            if size >= _BACKFILL_BATCH_BYTES:
                saved += _backfill_batch(db, trace_row, batch)
                batch, size = {}, 0
    if batch:
        saved += _backfill_batch(db, trace_row, batch)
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
