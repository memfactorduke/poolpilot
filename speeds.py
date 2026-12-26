"""Per-turn generation speed and token use: tokens per second by model and the speed asked for, plus each turn's
input, cached input and output tokens.

Each completed upstream turn becomes one `turn_speeds` row. WebSocket traces timestamp every event, so a turn gets
its time to first output and its generation time (first output to completion). HTTP traces only record when the
upstream response began and, through the trace file's modification time, when the request finished, so they get
a total time only. `served_speed` is what the provider reported back (OpenAI's `service_tier`, Anthropic's
`usage.speed`), not what the hub sent: it's how to tell a request that asked for Ultrafast from one that got it.
"""

from array import array
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import weakref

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
OPEN_TURN_CACHE_MAX = None  # lossless SQLite-backed store: no LRU eviction cap
_OPEN_READ_BLOCK = 65536
_OPEN_JSON_PARSE_LIMIT = 262144
_TURN_RECORD_WIDTH = 6  # asked_ms, done_us, input, cached, output, reasoning
_DEDUP_BATCH_SIZE = 500
_KEYSET_LIMIT = 1000

_JSON_NON_WS = re.compile(rb"[^\s]")
_JSON_STR_SCAN = re.compile(rb'["\\]')
_JSON_STRUCT_SCAN = re.compile(rb'["{}\[\]]')
_JSON_VAL_END = re.compile(rb"[,}\]\s]")
_OPEN_NESTED_KEYS = {b"response", b"message"}
_OPEN_CAPTURE_D1 = {b"type", b"usage"}
_OPEN_CAPTURE_D2 = {b"id", b"usage", b"model", b"service_tier", b"serviceTier", b"speed"}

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


class _OpenJsonStream:
    """Depth-aware, resumable O(1)-RAM streaming JSON extractor for >256 KiB WebSocket spool lines.

    Captures only top-level `type`/`usage` and depth-2 `response`/`message` `id`/`usage` metadata while
    skipping arbitrarily large nested `tools`/`input`/`output` arrays so nested `"usage"` keys inside
    tool schemas or outputs can never shadow `response.usage`. Fully serializable to a compact SQLite BLOB
    when paused mid-write across polls."""

    _M_START = 0
    _M_EXPECT_KEY = 1
    _M_READ_KEY = 2
    _M_EXPECT_COLON = 3
    _M_MAYBE_NESTED = 4
    _M_CAP_START = 5
    _M_CAP_STR = 6
    _M_CAP_STRUCT = 7
    _M_CAP_PRIM = 8
    _M_SKIP_START = 9
    _M_SKIP_STR = 10
    _M_SKIP_STRUCT = 11
    _M_SKIP_PRIM = 12

    __slots__ = (
        "mode", "depth", "done", "failed", "top", "in_nested_key", "pending_nested",
        "key_buf", "key_overflow", "esc", "cap_key", "cap_in_nested", "cap_target",
        "cap_limit", "cap_buf", "cap_depth", "cap_in_str", "cap_overflow",
        "skip_depth", "skip_in_str",
    )

    def __init__(self):
        self.mode = self._M_START
        self.depth = 0
        self.done = False
        self.failed = False
        self.top = {}
        self.in_nested_key = None
        self.pending_nested = None
        self.key_buf = bytearray()
        self.key_overflow = False
        self.esc = False
        self.cap_key = ""
        self.cap_in_nested = None
        self.cap_target = None
        self.cap_limit = 0
        self.cap_buf = bytearray()
        self.cap_depth = 0
        self.cap_in_str = False
        self.cap_overflow = False
        self.skip_depth = 0
        self.skip_in_str = False

    def to_blob(self):
        payload = {
            "m": self.mode, "d": self.depth, "dn": self.done, "fl": self.failed,
            "t": self.top, "nk": self.in_nested_key, "pn": self.pending_nested,
            "kb": base64.b64encode(bytes(self.key_buf)).decode("ascii"), "ko": self.key_overflow,
            "e": self.esc, "ck": self.cap_key, "cn": self.cap_in_nested, "cl": self.cap_limit,
            "cb": base64.b64encode(bytes(self.cap_buf)).decode("ascii"), "cd": self.cap_depth,
            "cs": self.cap_in_str, "co": self.cap_overflow,
            "sd": self.skip_depth, "ss": self.skip_in_str,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_blob(cls, blob):
        st = cls()
        if not blob:
            st.failed = True
            return st
        try:
            data = json.loads(blob.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            st.failed = True
            return st
        st.mode = int(data["m"])
        st.depth = int(data["d"])
        st.done = bool(data["dn"])
        st.failed = bool(data["fl"])
        st.top = data["t"] if isinstance(data.get("t"), dict) else {}
        st.in_nested_key = data.get("nk")
        st.pending_nested = data.get("pn")
        st.key_buf = bytearray(base64.b64decode(data.get("kb") or ""))
        st.key_overflow = bool(data.get("ko"))
        st.esc = bool(data.get("e"))
        st.cap_key = data.get("ck") or ""
        st.cap_in_nested = data.get("cn")
        if st.cap_in_nested is not None:
            st.cap_target = st.top.setdefault(st.cap_in_nested, {})
        elif st.cap_key:
            st.cap_target = st.top
        st.cap_limit = int(data.get("cl") or 0)
        st.cap_buf = bytearray(base64.b64decode(data.get("cb") or ""))
        st.cap_depth = int(data.get("cd") or 0)
        st.cap_in_str = bool(data.get("cs"))
        st.cap_overflow = bool(data.get("co"))
        st.skip_depth = int(data.get("sd") or 0)
        st.skip_in_str = bool(data.get("ss"))
        return st

    def _finish_capture(self):
        if not self.cap_overflow and self.cap_buf and self.cap_target is not None:
            try:
                val = json.loads(self.cap_buf)
            except (ValueError, UnicodeDecodeError, RecursionError):
                val = None
            if val is not None or self.cap_buf == b"null":
                self.cap_target[self.cap_key] = val
        self.cap_buf.clear()
        self.cap_overflow = False
        self.cap_key = ""
        self.cap_in_nested = None
        self.cap_target = None
        self.mode = self._M_EXPECT_KEY

    def feed(self, chunk):
        if self.done or self.failed or not chunk:
            return
        pos = 0
        n = len(chunk)
        while pos < n and not self.done and not self.failed:
            mode = self.mode
            if mode == self._M_START:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                if chunk[pos] == 123:  # '{'
                    self.depth = 1
                    self.mode = self._M_EXPECT_KEY
                    pos += 1
                else:
                    self.failed = True
                    return

            elif mode == self._M_EXPECT_KEY:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                b = chunk[pos]
                if b == 44:  # ','
                    pos += 1
                elif b == 125:  # '}'
                    pos += 1
                    self.depth -= 1
                    if self.depth == 1:
                        self.in_nested_key = None
                    elif self.depth <= 0:
                        self.done = True
                        return
                elif b == 34:  # '"'
                    pos += 1
                    self.key_buf.clear()
                    self.key_overflow = False
                    self.esc = False
                    self.mode = self._M_READ_KEY
                else:
                    self.failed = True
                    return

            elif mode == self._M_READ_KEY:
                if self.esc:
                    if len(self.key_buf) < 64:
                        self.key_buf.append(chunk[pos])
                    else:
                        self.key_overflow = True
                    self.esc = False
                    pos += 1
                    continue
                m = _JSON_STR_SCAN.search(chunk, pos)
                if m is None:
                    if len(self.key_buf) < 64:
                        rem = 64 - len(self.key_buf)
                        self.key_buf.extend(chunk[pos:pos + rem])
                        if n - pos > rem:
                            self.key_overflow = True
                    else:
                        self.key_overflow = True
                    return
                end = m.start()
                if end > pos:
                    if len(self.key_buf) < 64:
                        rem = 64 - len(self.key_buf)
                        self.key_buf.extend(chunk[pos:min(end, pos + rem)])
                        if end - pos > rem:
                            self.key_overflow = True
                    else:
                        self.key_overflow = True
                if chunk[end] == 92:  # '\\'
                    self.esc = True
                    pos = end + 1
                else:  # '"'
                    pos = end + 1
                    self.mode = self._M_EXPECT_COLON

            elif mode == self._M_EXPECT_COLON:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                if chunk[pos] != 58:  # ':'
                    self.failed = True
                    return
                pos += 1
                key = b"" if self.key_overflow else bytes(self.key_buf)
                if self.depth == 1 and key in _OPEN_NESTED_KEYS:
                    self.pending_nested = key.decode("ascii")
                    self.mode = self._M_MAYBE_NESTED
                elif self.depth == 1 and key in _OPEN_CAPTURE_D1:
                    self.cap_key = key.decode("ascii")
                    self.cap_in_nested = None
                    self.cap_target = self.top
                    self.cap_limit = 16384 if key == b"usage" else 256
                    self.cap_buf.clear()
                    self.cap_overflow = False
                    self.mode = self._M_CAP_START
                elif self.depth == 2 and key in _OPEN_CAPTURE_D2:
                    self.cap_key = key.decode("ascii")
                    self.cap_in_nested = self.in_nested_key
                    self.cap_target = self.top[self.in_nested_key]
                    self.cap_limit = 16384 if key == b"usage" else 256
                    self.cap_buf.clear()
                    self.cap_overflow = False
                    self.mode = self._M_CAP_START
                else:
                    self.mode = self._M_SKIP_START

            elif mode == self._M_MAYBE_NESTED:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                if chunk[pos] == 123:  # '{'
                    pos += 1
                    self.depth = 2
                    self.in_nested_key = self.pending_nested
                    self.top[self.in_nested_key] = {}
                    self.mode = self._M_EXPECT_KEY
                else:
                    self.mode = self._M_SKIP_START

            elif mode == self._M_CAP_START:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                b = chunk[pos]
                if b == 34:  # '"'
                    self.cap_buf.append(34)
                    self.esc = False
                    self.mode = self._M_CAP_STR
                    pos += 1
                elif b in (123, 91):  # '{' or '['
                    self.cap_buf.append(b)
                    self.cap_depth = 1
                    self.cap_in_str = False
                    self.esc = False
                    self.mode = self._M_CAP_STRUCT
                    pos += 1
                else:
                    self.mode = self._M_CAP_PRIM

            elif mode == self._M_CAP_STR:
                if self.esc:
                    if not self.cap_overflow and len(self.cap_buf) < self.cap_limit:
                        self.cap_buf.append(chunk[pos])
                    else:
                        self.cap_overflow = True
                    self.esc = False
                    pos += 1
                    continue
                m = _JSON_STR_SCAN.search(chunk, pos)
                if m is None:
                    if not self.cap_overflow:
                        if len(self.cap_buf) + (n - pos) <= self.cap_limit:
                            self.cap_buf.extend(chunk[pos:])
                        else:
                            self.cap_overflow = True
                    return
                end = m.start()
                if not self.cap_overflow:
                    if len(self.cap_buf) + (end - pos + 1) <= self.cap_limit:
                        self.cap_buf.extend(chunk[pos:end + 1])
                    else:
                        self.cap_overflow = True
                if chunk[end] == 92:
                    self.esc = True
                    pos = end + 1
                else:
                    pos = end + 1
                    self._finish_capture()

            elif mode == self._M_CAP_STRUCT:
                if self.cap_in_str:
                    if self.esc:
                        if not self.cap_overflow and len(self.cap_buf) < self.cap_limit:
                            self.cap_buf.append(chunk[pos])
                        else:
                            self.cap_overflow = True
                        self.esc = False
                        pos += 1
                        continue
                    m = _JSON_STR_SCAN.search(chunk, pos)
                    if m is None:
                        if not self.cap_overflow:
                            if len(self.cap_buf) + (n - pos) <= self.cap_limit:
                                self.cap_buf.extend(chunk[pos:])
                            else:
                                self.cap_overflow = True
                        return
                    end = m.start()
                    if not self.cap_overflow:
                        if len(self.cap_buf) + (end - pos + 1) <= self.cap_limit:
                            self.cap_buf.extend(chunk[pos:end + 1])
                        else:
                            self.cap_overflow = True
                    if chunk[end] == 92:
                        self.esc = True
                    else:
                        self.cap_in_str = False
                    pos = end + 1
                else:
                    m = _JSON_STRUCT_SCAN.search(chunk, pos)
                    if m is None:
                        if not self.cap_overflow:
                            if len(self.cap_buf) + (n - pos) <= self.cap_limit:
                                self.cap_buf.extend(chunk[pos:])
                            else:
                                self.cap_overflow = True
                        return
                    end = m.start()
                    if not self.cap_overflow:
                        if len(self.cap_buf) + (end - pos + 1) <= self.cap_limit:
                            self.cap_buf.extend(chunk[pos:end + 1])
                        else:
                            self.cap_overflow = True
                    b = chunk[end]
                    pos = end + 1
                    if b == 34:
                        self.cap_in_str = True
                        self.esc = False
                    elif b in (123, 91):
                        self.cap_depth += 1
                    else:
                        self.cap_depth -= 1
                        if self.cap_depth == 0:
                            self._finish_capture()

            elif mode == self._M_CAP_PRIM:
                m = _JSON_VAL_END.search(chunk, pos)
                end = n if m is None else m.start()
                if not self.cap_overflow:
                    if len(self.cap_buf) + (end - pos) <= self.cap_limit:
                        self.cap_buf.extend(chunk[pos:end])
                    else:
                        self.cap_overflow = True
                pos = end
                if m is not None:
                    self._finish_capture()

            elif mode == self._M_SKIP_START:
                m = _JSON_NON_WS.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                b = chunk[pos]
                if b == 34:
                    self.esc = False
                    self.mode = self._M_SKIP_STR
                    pos += 1
                elif b in (123, 91):
                    self.skip_depth = 1
                    self.skip_in_str = False
                    self.esc = False
                    self.mode = self._M_SKIP_STRUCT
                    pos += 1
                else:
                    self.mode = self._M_SKIP_PRIM

            elif mode == self._M_SKIP_STR:
                if self.esc:
                    self.esc = False
                    pos += 1
                    continue
                m = _JSON_STR_SCAN.search(chunk, pos)
                if m is None:
                    return
                end = m.start()
                if chunk[end] == 92:
                    self.esc = True
                    pos = end + 1
                else:
                    pos = end + 1
                    self.mode = self._M_EXPECT_KEY

            elif mode == self._M_SKIP_STRUCT:
                if self.skip_in_str:
                    if self.esc:
                        self.esc = False
                        pos += 1
                        continue
                    m = _JSON_STR_SCAN.search(chunk, pos)
                    if m is None:
                        return
                    end = m.start()
                    if chunk[end] == 92:
                        self.esc = True
                    else:
                        self.skip_in_str = False
                    pos = end + 1
                else:
                    m = _JSON_STRUCT_SCAN.search(chunk, pos)
                    if m is None:
                        return
                    end = m.start()
                    b = chunk[end]
                    pos = end + 1
                    if b == 34:
                        self.skip_in_str = True
                        self.esc = False
                    elif b in (123, 91):
                        self.skip_depth += 1
                    else:
                        self.skip_depth -= 1
                        if self.skip_depth == 0:
                            self.mode = self._M_EXPECT_KEY

            else:  # _M_SKIP_PRIM
                m = _JSON_VAL_END.search(chunk, pos)
                if m is None:
                    return
                pos = m.start()
                self.mode = self._M_EXPECT_KEY

    def result(self):
        return self.top if self.done and not self.failed else {}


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


def _may_hold_turns(trace):
    """A failed HTTP request finished no turn. A WebSocket session keeps the ones it finished before a turn failed."""
    return trace["status"] in (101, 200) or trace["downstream_transport"] == "websocket"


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
        if not _may_hold_turns(trace):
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
    """`turn_speeds` rows for a trace's finished turns. `trace` is the row traces.py built for it.

    Accepts either raw trace `bytes` or a pre-extracted streaming trace view (`raw.speeds_collector`).
    A turn without a finish time is skipped unless `untimed`, which saves it with its token counts and every
    duration 0, for token totals only (the speed report ignores turns with no total time)."""
    if not _may_hold_turns(trace):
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


def _cleanup_open_turn_cache(db, tmpdir):
    try:
        db.close()
    except Exception:
        pass
    if tmpdir is not None:
        try:
            tmpdir.cleanup()
        except Exception:
            pass


class _OpenFileState:
    """Compact incremental streaming state for one open WebSocket spool file."""

    __slots__ = (
        "dev", "ino", "offset", "mtime_ns", "stamp_us", "event", "asked_us",
        "prewarm", "in_turn", "turn_seq", "turns", "gen", "long_state",
    )

    def __init__(self, dev, ino, gen):
        self.dev = dev
        self.ino = ino
        self.offset = 0
        self.mtime_ns = 0
        self.stamp_us = None
        self.event = _EV_NONE
        self.asked_us = None
        self.prewarm = False
        self.in_turn = False
        self.turn_seq = 0
        self.turns = None  # used only for plain-dict callers; OpenTurnCache persists turns in SQLite
        self.gen = gen
        self.long_state = None  # bytes BLOB only while mid-write inside an unterminated >256 KiB line

    @classmethod
    def from_row(cls, dev, ino, gen, row):
        st = cls(dev, ino, gen)
        st.offset = int(row[0])
        st.mtime_ns = int(row[1])
        st.stamp_us = row[2]
        st.event = int(row[3])
        st.asked_us = row[4]
        st.prewarm = bool(row[5])
        st.in_turn = bool(row[6])
        st.turn_seq = int(row[7])
        st.long_state = bytes(row[8]) if row[8] is not None else None
        return st

    def add_turn(self, asked_ms, done_us, inp, cached, out, reas):
        self.turn_seq += 1
        if self.turns is None:
            self.turns = array("q")
        self.turns.extend((asked_ms, done_us, inp, cached, out, reas))
        return self.turn_seq

    def reset(self, dev, ino):
        self.dev = dev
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
        self.long_state = None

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


class OpenTurnCache:
    """Lossless SQLite WAL-backed open-session offset and turn cache (`PRAGMA cache_size = -512`).

    Tracks `(dev, ino) -> (offset, mtime_ns, parser_state)` and `open_turns(dev, ino, turn_seq, done_us,
    asked_ms, inp, cached, out, reas)` on disk so 1M concurrent open WebSocket sessions stay <= 512 KiB RAM
    with zero LRU evictions, zero Bloom drops, zero byte-0 re-reads, and exact `DELETE WHERE dev=? AND ino=?`
    on session close."""

    def __init__(self, state_dir=None, *, path=None, max_entries=None, slots=RING_SLOTS):
        self.max_entries = max_entries
        self.ring = LiveBurnRing(slots=slots)
        self.evictions = 0
        self.lock = threading.Lock()
        self._tmpdir = None
        if path is not None:
            db_path = Path(path)
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif state_dir is not None:
            db_path = Path(state_dir) / "open-turns.sqlite3"
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="poolpilot-open-turns-")
            db_path = Path(self._tmpdir.name) / "open-turns.sqlite3"
        self.path = db_path
        fd = os.open(db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(db_path, timeout=30, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA cache_size = -512")
        self.db.execute("PRAGMA temp_store = FILE")
        self.db.execute("PRAGMA journal_size_limit = 4194304")
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS open_files ("
            "dev INTEGER NOT NULL, "
            "ino INTEGER NOT NULL, "
            "offset INTEGER NOT NULL, "
            "mtime_ns INTEGER NOT NULL, "
            "gen INTEGER NOT NULL, "
            "stamp_us INTEGER, "
            "event INTEGER NOT NULL, "
            "asked_us INTEGER, "
            "prewarm INTEGER NOT NULL, "
            "in_turn INTEGER NOT NULL, "
            "turn_seq INTEGER NOT NULL, "
            "long_state BLOB, "
            "PRIMARY KEY (dev, ino)"
            ") WITHOUT ROWID"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS open_files_gen ON open_files(gen)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS open_turns ("
            "dev INTEGER NOT NULL, "
            "ino INTEGER NOT NULL, "
            "turn_seq INTEGER NOT NULL, "
            "done_us INTEGER NOT NULL, "
            "asked_ms INTEGER NOT NULL, "
            "inp INTEGER NOT NULL, "
            "cached INTEGER NOT NULL, "
            "out INTEGER NOT NULL, "
            "reas INTEGER NOT NULL, "
            "PRIMARY KEY (dev, ino, turn_seq)"
            ") WITHOUT ROWID"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS open_turns_done ON open_turns(done_us, inp, cached, out, reas)")
        self.db.execute("CREATE INDEX IF NOT EXISTS open_turns_asked ON open_turns(asked_ms, dev, ino, turn_seq)")
        row = self.db.execute("SELECT COALESCE(MAX(gen), 0) FROM open_files").fetchone()
        self._gen = int(row[0]) if row else 0
        self._finalizer = weakref.finalize(self, _cleanup_open_turn_cache, self.db, self._tmpdir)

    def close(self):
        with self.lock:
            self._finalizer()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _resolve_key(self, key):
        if isinstance(key, tuple) and len(key) == 2:
            return int(key[0]), int(key[1])
        if isinstance(key, (Path, str)):
            try:
                st = os.stat(key)
            except OSError:
                return None
            return st.st_dev, st.st_ino
        return None

    def __len__(self):
        with self.lock:
            row = self.db.execute("SELECT COUNT(*) FROM open_files").fetchone()
            return int(row[0]) if row else 0

    def __contains__(self, key):
        resolved = self._resolve_key(key)
        if resolved is None:
            return False
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM open_files WHERE dev = ? AND ino = ?", resolved
            ).fetchone()
            return row is not None

    def get(self, key, default=None):
        resolved = self._resolve_key(key)
        if resolved is None:
            return default
        with self.lock:
            row = self.db.execute(
                "SELECT offset, mtime_ns, stamp_us, event, asked_us, prewarm, in_turn, turn_seq, long_state, gen "
                "FROM open_files WHERE dev = ? AND ino = ?",
                resolved,
            ).fetchone()
        if row is None:
            return default
        return _OpenFileState.from_row(resolved[0], resolved[1], int(row[9]), row)

    def __getitem__(self, key):
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __iter__(self):
        cursor = None
        while True:
            with self.lock:
                if cursor is None:
                    rows = self.db.execute(
                        "SELECT dev, ino FROM open_files ORDER BY dev, ino LIMIT 500"
                    ).fetchall()
                else:
                    rows = self.db.execute(
                        "SELECT dev, ino FROM open_files WHERE (dev, ino) > (?, ?) ORDER BY dev, ino LIMIT 500",
                        cursor,
                    ).fetchall()
            if not rows:
                break
            for dev, ino in rows:
                yield (dev, ino)
            if len(rows) < 500:
                break
            cursor = rows[-1]

    def keys(self):
        return iter(self)

    def values(self):
        cursor = None
        while True:
            with self.lock:
                if cursor is None:
                    rows = self.db.execute(
                        "SELECT dev, ino, offset, mtime_ns, stamp_us, event, asked_us, prewarm, in_turn, "
                        "turn_seq, long_state, gen FROM open_files ORDER BY dev, ino LIMIT 500"
                    ).fetchall()
                else:
                    rows = self.db.execute(
                        "SELECT dev, ino, offset, mtime_ns, stamp_us, event, asked_us, prewarm, in_turn, "
                        "turn_seq, long_state, gen FROM open_files WHERE (dev, ino) > (?, ?) "
                        "ORDER BY dev, ino LIMIT 500",
                        cursor,
                    ).fetchall()
            if not rows:
                break
            for row in rows:
                yield _OpenFileState.from_row(row[0], row[1], int(row[11]), row[2:11])
            if len(rows) < 500:
                break
            cursor = (rows[-1][0], rows[-1][1])

    def items(self):
        for st in self.values():
            yield (st.dev, st.ino), st

    def scan(self, logs_dir, since):
        """Advance all active spool files in `logs_dir` and delete closed sessions & expired turns."""
        since_us = int(float(since) * 1_000_000)
        with self.lock:
            self._gen += 1
            gen = self._gen
            cur = self.db.cursor()
            cur.execute("BEGIN")
            try:
                for entry in _iter_open_turn_entries(logs_dir):
                    try:
                        meta = entry.stat()
                    except OSError:
                        continue
                    if meta.st_mtime < since:
                        continue
                    dev, ino = meta.st_dev, meta.st_ino
                    row = cur.execute(
                        "SELECT offset, mtime_ns, stamp_us, event, asked_us, prewarm, in_turn, turn_seq, long_state "
                        "FROM open_files WHERE dev = ? AND ino = ?",
                        (dev, ino),
                    ).fetchone()
                    if row is not None and row[0] == meta.st_size and row[1] == meta.st_mtime_ns:
                        cur.execute("UPDATE open_files SET gen = ? WHERE dev = ? AND ino = ?", (gen, dev, ino))
                        continue
                    if row is not None and meta.st_size >= row[0]:
                        state = _OpenFileState.from_row(dev, ino, gen, row)
                    else:
                        if row is not None:
                            cur.execute("DELETE FROM open_turns WHERE dev = ? AND ino = ?", (dev, ino))
                        state = _OpenFileState(dev, ino, gen)
                    pending_turns = []
                    flushed_new = False

                    def record(asked_ms, done_us, inp, cached, out, reas, _st=state, _buf=pending_turns):
                        nonlocal flushed_new
                        _st.turn_seq += 1
                        _buf.append((dev, ino, _st.turn_seq, done_us, asked_ms, inp, cached, out, reas))
                        if len(_buf) >= 256:
                            cur.executemany(
                                "INSERT OR REPLACE INTO open_turns "
                                "(dev, ino, turn_seq, done_us, asked_ms, inp, cached, out, reas) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                _buf,
                            )
                            _buf.clear()
                            flushed_new = True

                    try:
                        _advance_open_file(entry.path, state, meta, since_us, record)
                    except OSError:
                        if row is None and flushed_new:
                            cur.execute("DELETE FROM open_turns WHERE dev = ? AND ino = ?", (dev, ino))
                        continue
                    if pending_turns:
                        cur.executemany(
                            "INSERT OR REPLACE INTO open_turns "
                            "(dev, ino, turn_seq, done_us, asked_ms, inp, cached, out, reas) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            pending_turns,
                        )
                        pending_turns.clear()
                    cur.execute(
                        "INSERT OR REPLACE INTO open_files "
                        "(dev, ino, offset, mtime_ns, gen, stamp_us, event, asked_us, prewarm, in_turn, turn_seq, long_state) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (dev, ino, state.offset, state.mtime_ns, gen, state.stamp_us, state.event,
                         state.asked_us, 1 if state.prewarm else 0, 1 if state.in_turn else 0,
                         state.turn_seq, state.long_state),
                    )

                # Exact subtraction on session close: delete vanished/stale sessions in O(closed) batches.
                while True:
                    stale = cur.execute(
                        "SELECT dev, ino FROM open_files WHERE gen < ? LIMIT 500", (gen,)
                    ).fetchall()
                    if not stale:
                        break
                    cur.executemany("DELETE FROM open_turns WHERE dev = ? AND ino = ?", stale)
                    cur.executemany("DELETE FROM open_files WHERE dev = ? AND ino = ?", stale)

                # Drop turns older than the active window.
                cur.execute("DELETE FROM open_turns WHERE done_us < ?", (since_us,))
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def totals(self, since):
        since_us = int(float(since) * 1_000_000)
        with self.lock:
            row = self.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(inp), 0), COALESCE(SUM(cached), 0), "
                "COALESCE(SUM(out), 0), COALESCE(SUM(reas), 0) "
                "FROM open_turns WHERE done_us >= ?",
                (since_us,),
            ).fetchone()
        return {
            "turns": int(row[0]),
            "input_tokens": int(row[1]),
            "cached_input_tokens": int(row[2]),
            "output_tokens": int(row[3]),
            "reasoning_tokens": int(row[4]),
        }

    def iter_turn_batches(self, since, batch_size=_DEDUP_BATCH_SIZE):
        """Stream all turns with `done >= since` in indexed `(asked_ms, dev, ino, turn_seq)` keyset batches."""
        since_us = int(float(since) * 1_000_000)
        limit = max(1, int(batch_size))
        cursor = None
        while True:
            with self.lock:
                if cursor is None:
                    rows = self.db.execute(
                        "SELECT asked_ms, dev, ino, turn_seq, done_us, inp, cached, out, reas "
                        "FROM open_turns WHERE done_us >= ? "
                        "ORDER BY asked_ms, dev, ino, turn_seq LIMIT ?",
                        (since_us, limit),
                    ).fetchall()
                else:
                    rows = self.db.execute(
                        "SELECT asked_ms, dev, ino, turn_seq, done_us, inp, cached, out, reas "
                        "FROM open_turns WHERE done_us >= ? AND (asked_ms, dev, ino, turn_seq) > (?, ?, ?, ?) "
                        "ORDER BY asked_ms, dev, ino, turn_seq LIMIT ?",
                        (since_us, cursor[0], cursor[1], cursor[2], cursor[3], limit),
                    ).fetchall()
            if not rows:
                break
            yield [
                {
                    "key": turn_key(asked_ms, inp, out),
                    "done": done_us / 1_000_000.0,
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "reasoning_tokens": reas,
                }
                for asked_ms, _dev, _ino, _seq, done_us, inp, cached, out, reas in rows
            ]
            if len(rows) < limit:
                break
            last = rows[-1]
            cursor = (last[0], last[1], last[2], last[3])

    def iter_turns(self, since, batch_size=_DEDUP_BATCH_SIZE):
        for batch in self.iter_turn_batches(since, batch_size=batch_size):
            yield from batch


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


def _apply_open_event(state, kind, body, since_us, on_turn):
    if not kind:
        return
    if state.event == _EV_REQ and kind == "response.create":
        state.asked_us = state.stamp_us
        state.prewarm = False
        state.in_turn = True
    elif not state.in_turn or state.event != _EV_RESP:
        return
    elif kind == "response.created":
        created = (body.get("response") if isinstance(body, dict) else None) or {}
        if isinstance(created, dict):
            state.prewarm = str(created.get("id", "")).startswith("resp_prewarm")
    elif kind in _DONE:
        output, reasoning, _, _, inp, cached = _usage(body if isinstance(body, dict) else {})
        if output and not state.prewarm and state.asked_us is not None and state.stamp_us is not None:
            if state.stamp_us >= since_us:
                on_turn(state.asked_us // 1000, state.stamp_us, inp, cached, output, reasoning)
        state.in_turn = False
    elif kind in _FAILED:
        state.in_turn = False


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
    if match:
        kind = match.group(1).decode()
        if kind == "response.created" or kind in _DONE:
            body = _json(line)
        else:
            body = {}
        _apply_open_event(state, kind, body, since_us, on_turn)
    elif line.startswith(b"{") and b'"type"' in line:
        body = _json(line)
        kind = body.get("type") if isinstance(body.get("type"), str) else ""
        if kind:
            _apply_open_event(state, kind, body, since_us, on_turn)


def _advance_open_file(path_str, state, meta, since_us, on_turn):
    """Stream newly appended bytes from `state.offset` in 64 KiB blocks without re-reading earlier bytes."""
    if meta.st_size == state.offset and meta.st_mtime_ns == state.mtime_ns:
        return
    with open(path_str, "rb") as fh:
        fh.seek(state.offset)
        pos = state.offset
        pending = bytearray()
        # Depth-aware streaming JSON state so a >256 KiB response.create or completion line never blows RAM
        # and nested `"usage"` objects inside `tools`/`input`/`output` never shadow `response.usage`.
        long_mode = state.long_state is not None
        long_stream = None
        if long_mode and state.long_state:
            long_stream = _OpenJsonStream.from_blob(state.long_state)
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
                            lstrip = bytes(pending).lstrip()
                            if lstrip.startswith(b"{"):
                                long_stream = _OpenJsonStream()
                                long_stream.feed(lstrip)
                            else:
                                long_stream = None
                            pos += len(pending)
                            pending.clear()
                            long_mode = True
                else:
                    end = nl + 1 if nl >= 0 else clen
                    seg = chunk[cpos:end]
                    pos += len(seg)
                    cpos = end
                    if long_stream is not None:
                        long_stream.feed(seg)
                    if nl >= 0:
                        if long_stream is not None:
                            ev = long_stream.result()
                            kind = ev.get("type") if isinstance(ev.get("type"), str) else ""
                            _apply_open_event(state, kind, ev, since_us, on_turn)
                        long_stream = None
                        long_mode = False
        # Do not advance `state.offset` past an unterminated short line; for an unterminated >256 KiB
        # line, persist its compact depth-aware JSON parser state so the next poll resumes cleanly at `pos`.
        state.offset = pos
        if long_mode:
            state.long_state = long_stream.to_blob() if long_stream is not None else b""
        else:
            state.long_state = None
    state.mtime_ns = meta.st_mtime_ns


def _scan_dict_cache(logs_dir, since, cache):
    """Advance all active spool files using a plain `dict` keyed by `(dev, ino)`."""
    since_us = int(float(since) * 1_000_000)
    gen = _next_gen()
    for entry in _iter_open_turn_entries(logs_dir):
        try:
            meta = entry.stat()
            if meta.st_mtime < since:
                continue
            key = (meta.st_dev, meta.st_ino)
            existing = cache.get(key)
            if isinstance(existing, _OpenFileState):
                state = existing
                if state.dev != meta.st_dev or state.ino != meta.st_ino or meta.st_size < state.offset:
                    state.reset(meta.st_dev, meta.st_ino)
                state.gen = gen
            else:
                state = _OpenFileState(meta.st_dev, meta.st_ino, gen)
                cache[key] = state

            def record(asked_ms, done_us, inp, cached, out, reas, _state=state):
                _state.add_turn(asked_ms, done_us, inp, cached, out, reas)

            _advance_open_file(entry.path, state, meta, since_us, record)
            state.prune_before(since_us)
        except OSError:  # the session closed and the proxy removed its spool
            continue

    stale = [k for k, st in cache.items() if not isinstance(st, _OpenFileState) or st.gen != gen]
    for k in stale:
        cache.pop(k, None)


def _subtract_stored_batches(totals, batches, check_stored):
    last_ms = None
    deduped_at_ms = set()
    for batch in batches:
        if not batch:
            continue
        known = check_stored(batch)
        if not known:
            continue
        for turn in batch:
            key = turn["key"]
            asked_ms = key[0]
            if asked_ms != last_ms:
                last_ms = asked_ms
                deduped_at_ms.clear()
            if key in known and key not in deduped_at_ms:
                deduped_at_ms.add(key)
                totals["turns"] = max(0, totals["turns"] - 1)
                totals["input_tokens"] = max(0, totals["input_tokens"] - turn["input_tokens"])
                totals["cached_input_tokens"] = max(0, totals["cached_input_tokens"] - turn["cached_input_tokens"])
                totals["output_tokens"] = max(0, totals["output_tokens"] - turn["output_tokens"])
                totals["reasoning_tokens"] = max(0, totals["reasoning_tokens"] - turn["reasoning_tokens"])


def open_turns(logs_dir, since, cache):
    """Turns finished at or after `since` (Unix seconds) in WebSocket sessions that are still open.

    Each is a dict with `key` (see `turn_key`), `done` (Unix seconds) and the token counts. `cache` is either
    a lossless SQLite-backed `OpenTurnCache` or a plain `dict` keyed by `(dev, ino)` so unchanged bytes are
    never re-read and vanished files drop out automatically."""
    if isinstance(cache, OpenTurnCache):
        cache.scan(logs_dir, since)
        return list(cache.iter_turns(since))

    _scan_dict_cache(logs_dir, since, cache)
    since_us = int(float(since) * 1_000_000)
    turns = []
    for state in cache.values():
        arr = state.turns
        if not arr:
            continue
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
    return turns


def open_turns_summary(logs_dir, since, cache=None, overlap_seconds=None, check_stored=None):
    """Lossless O(1)-RAM summary of finished turns in open WebSocket sessions since `since` (Unix seconds).

    Uses a SQLite WAL-backed `OpenTurnCache` (`PRAGMA cache_size = -512`, unified `(dev, ino)` keys) with
    zero LRU evictions, zero Bloom false positives, and exact session-close subtraction. When `check_stored`
    is provided (e.g. `dashboard._stored_turn_keys`), deduplicates all in-window open turns in streaming
    500-row keyset batches (no 15s or 2,048 cap) and returns already-deduplicated totals with
    `recent_turns: []`. Without `check_stored`, returns exact totals plus `recent_turns`."""
    owns_cache = cache is None
    if owns_cache:
        cache = OpenTurnCache()
    try:
        if isinstance(cache, OpenTurnCache):
            cache.scan(logs_dir, since)
            totals = cache.totals(since)
            if check_stored is not None:
                if totals["turns"] > 0:
                    _subtract_stored_batches(totals, cache.iter_turn_batches(since), check_stored)
                totals["recent_turns"] = []
                return totals
            if overlap_seconds is not None:
                cutoff = max(float(since), time.time() - max(0.0, float(overlap_seconds)))
            else:
                cutoff = float(since)
            totals["recent_turns"] = list(cache.iter_turns(cutoff))
            return totals

        # Plain-dict fallback keyed by `(dev, ino)`
        _scan_dict_cache(logs_dir, since, cache)
        since_us = int(float(since) * 1_000_000)
        cutoff_us = (
            int(max(float(since), time.time() - max(0.0, float(overlap_seconds))) * 1_000_000)
            if overlap_seconds is not None else since_us
        )
        totals = {"turns": 0, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
        all_turns = []
        recent = []
        for state in cache.values():
            arr = state.turns
            if not arr:
                continue
            for idx in range(0, len(arr), _TURN_RECORD_WIDTH):
                done_us = arr[idx + 1]
                if done_us < since_us:
                    continue
                asked_ms, inp, cached, out, reas = arr[idx], arr[idx + 2], arr[idx + 3], arr[idx + 4], arr[idx + 5]
                totals["turns"] += 1
                totals["input_tokens"] += inp
                totals["cached_input_tokens"] += cached
                totals["output_tokens"] += out
                totals["reasoning_tokens"] += reas
                if check_stored is not None or done_us >= cutoff_us:
                    item = {
                        "key": turn_key(asked_ms, inp, out),
                        "done": done_us / 1_000_000.0,
                        "input_tokens": inp,
                        "cached_input_tokens": cached,
                        "output_tokens": out,
                        "reasoning_tokens": reas,
                    }
                    if check_stored is not None:
                        all_turns.append(item)
                    else:
                        recent.append(item)
        if check_stored is not None:
            if all_turns:
                all_turns.sort(key=lambda t: t["key"][0])
                batches = (all_turns[i:i + _DEDUP_BATCH_SIZE] for i in range(0, len(all_turns), _DEDUP_BATCH_SIZE))
                _subtract_stored_batches(totals, batches, check_stored)
            totals["recent_turns"] = []
            return totals
        totals["recent_turns"] = recent
        return totals
    finally:
        if owns_cache:
            cache.close()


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
        where = "(status IN (101, 200) OR downstream_transport = 'websocket')"
        if cursor is not None:
            # Qualified, because the query names min(started_at) `started_at` too.
            where += (" AND (traces.started_at, traces.trace_id) > "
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
