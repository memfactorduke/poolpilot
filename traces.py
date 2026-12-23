"""Ingest atomically published CLIProxyAPI request traces into local ClickHouse.

The accompanying lossless-request-log.patch adds the publication marker. Older
logs are excluded because their completeness cannot be verified. The spool is
left intact so an interrupted insert can be retried. Credential-bearing transport headers are
redacted, and the body is stored as deduplicated chunks listed in `chunk_ids` (see trace_chunks.py). Rows in
an older format hold hash-keyed chunks in `chunks`, or the whole body in `trace`.
"""

import collections
from datetime import datetime, timezone
from hashlib import blake2b, sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import drain
import speeds
import trace_chunks

TRACE_TABLE = "traces"
MARKER = b"PoolPilot Trace: atomic-v1"
MAX_IMPORT_BYTES = 32 * 1024 * 1024
# Per-trace turn counts for "served as requested": how many turns reached upstream, and how many of them went at a
# different speed, model or reasoning effort than the client asked for.
FIDELITY_COLUMNS = (
    "turns", "ultrafast_turns", "changed_turns", "speed_changed", "model_changed", "effort_changed",
    "ultrafast_fallbacks",
)
_STANDARD_TIERS = {"", "default", "auto", "standard"}
_BACKFILL_BATCH_BYTES = 8 * 1024 * 1024  # trace bytes per read; ClickHouse is capped at 1 GiB on the hub
_READ_BLOCK = 65536  # 64 KiB streaming read chunk
_LINE_JSON_FAST_LIMIT = 65536
_INGEST_LOOKUP_BATCH = 128
MAX_FILES_PER_PASS = 500
_ACKED_CACHE_MAX = 512
_OVERSIZE_CACHE_MAX = 512
_STATE_POOL_MAX = 4
_KEYSET_LIMIT = 1000

COLUMNS = (
    "trace_id", "started_at", "request_id", "source_file", "method", "path",
    "status", "model", "provider", "account", "requested_tier", "effective_tier",
    "response_tier", "downstream_transport", "upstream_transport", "size_bytes",
    "client_ip", "user_agent", *FIDELITY_COLUMNS, "trace", "chunks", "chunk_ids",
)

_CREATE = f"""
CREATE TABLE IF NOT EXISTS {TRACE_TABLE} (
    trace_id String,
    started_at DateTime64(3, 'UTC'),
    ingested_at DateTime64(3, 'UTC') DEFAULT now64(3),
    request_id String,
    source_file String,
    method LowCardinality(String),
    path String,
    status UInt16,
    model String,
    provider LowCardinality(String),
    account String,
    requested_tier LowCardinality(String),
    effective_tier LowCardinality(String),
    response_tier LowCardinality(String),
    downstream_transport LowCardinality(String),
    upstream_transport LowCardinality(String),
    size_bytes UInt64,
    client_ip String DEFAULT '',
    user_agent String DEFAULT '',
    turns UInt32 DEFAULT 0,
    ultrafast_turns UInt32 DEFAULT 0,
    changed_turns UInt32 DEFAULT 0,
    speed_changed UInt32 DEFAULT 0,
    model_changed UInt32 DEFAULT 0,
    effort_changed UInt32 DEFAULT 0,
    ultrafast_fallbacks UInt32 DEFAULT 0,
    trace String CODEC(ZSTD(3)),
    chunks Array(String) CODEC(ZSTD(3)),
    chunk_ids Array(UInt64) CODEC(Delta, ZSTD(3))
) ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(started_at)
ORDER BY (started_at, trace_id)
SETTINGS max_parts_to_merge_at_once = 4, merge_max_block_size = 128,
         max_bytes_to_merge_at_max_space_in_pool = 2147483648
"""
_INSERT = f"INSERT INTO {TRACE_TABLE} ({', '.join(COLUMNS)}) FORMAT TabSeparated"
_SECTION = re.compile(rb"^=== ([A-Z][A-Z 0-9]*) ===\r?$", re.M)
_HEADER = re.compile(rb"^([!#$%&'*+.^_`|~0-9A-Za-z-]+):[^\r\n]*(\r?\n?)$")
_HEADER_NAME = re.compile(rb"^([!#$%&'*+.^_`|~0-9A-Za-z-]+):")
_WS_REQUEST = re.compile(rb"^Event: (?:api\.)?websocket\.(?:request|response\.create)\r?$", re.M)
_WS_EVENT = re.compile(rb"^Event: ", re.M)
_AUTH = re.compile(rb"^Auth: (.*)$", re.M)
_STATUS = re.compile(rb"^Status: ([1-5][0-9]{2})\r?$", re.M)
_TYPE = re.compile(rb'^\{"type":"([A-Za-z_.]+)"')
_SECRET_WORDS = (b"authorization", b"apikey", b"token", b"secret", b"credential", b"password", b"cookie", b"signature")

# C-accelerated regexes for bounded-memory streaming JSON field extraction on >64 KiB JSON lines.
_JSON_NON_WS = re.compile(rb"[^\s]")
_JSON_STR_SCAN = re.compile(rb'["\\]')
_JSON_STRUCT_SCAN = re.compile(rb'["{}\[\]]')
_JSON_VAL_END = re.compile(rb"[,}\]\s]")
_JSON_NESTED_KEYS = {b"response", b"message"}
_JSON_SUBOBJ_KEYS = {b"reasoning", b"output_config", b"usage", b"error"}
_JSON_CAPTURE_D1 = {
    b"model", b"service_tier", b"serviceTier", b"speed", b"generate", b"type",
    b"reasoning", b"output_config", b"usage", b"error",
}
_JSON_CAPTURE_D2 = {b"id", b"model", b"service_tier", b"serviceTier", b"usage"}


def init_schema(db):
    """Create the trace table using the database selected by the HTTP client."""
    db.query(_CREATE)
    db.query(trace_chunks.CREATE)
    # Tables created before client attribution gain the columns in place; old rows read as ''.
    columns = {line.split(b"\t", 1)[0].decode() for line in
               (db.query(f"DESCRIBE TABLE {TRACE_TABLE} FORMAT TabSeparated") or b"").splitlines()}
    for column in ("client_ip", "user_agent"):
        if column in columns:
            continue
        db.query(f"ALTER TABLE {TRACE_TABLE} ADD COLUMN IF NOT EXISTS {column} String DEFAULT '' AFTER size_bytes")
    previous = "user_agent"
    for column in FIDELITY_COLUMNS:
        if column not in columns:
            db.query(f"ALTER TABLE {TRACE_TABLE} ADD COLUMN IF NOT EXISTS {column} UInt32 DEFAULT 0 AFTER {previous}")
        previous = column
    if "chunks" not in columns:
        db.query(f"ALTER TABLE {TRACE_TABLE} ADD COLUMN IF NOT EXISTS chunks Array(String) CODEC(ZSTD(3)) AFTER trace")
    if "chunk_ids" not in columns:
        db.query(f"ALTER TABLE {TRACE_TABLE} ADD COLUMN IF NOT EXISTS chunk_ids Array(UInt64) CODEC(Delta, ZSTD(3)) "
                 "AFTER chunks")


def _text(value):
    return value.decode("utf-8", "replace")


def _fields(section):
    out = {}
    for line in section.strip(b"\r\n").splitlines():
        key, separator, value = line.partition(b":")
        if separator:
            out[key.lower()] = value.strip()
    return out


def _client_ip(value):
    """The first forwarded address: Tailscale Serve records the tailnet device that sent the request."""
    candidate = _text(value).split(",", 1)[0].strip()
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


def _parts(raw):
    markers = list(_SECTION.finditer(raw))
    return [
        (marker.group(1), raw[marker.end():markers[index + 1].start() if index + 1 < len(markers) else len(raw)])
        for index, marker in enumerate(markers)
    ]


def _secret_name(name):
    compact = re.sub(rb"[^a-z0-9]", b"", name.lower())
    return any(word in compact for word in _SECRET_WORDS) or compact in {
        b"key", b"code", b"state", b"codeverifier", b"clientassertion",
        b"xauthkey", b"openaiaccountid", b"chatgptaccountid",
    }


def _redact_url(value):
    try:
        url = urlsplit(_text(value))
        params = parse_qsl(url.query, keep_blank_values=True)
        sensitive_query = any(_secret_name(k.encode()) for k, _ in params)
        userinfo = "@" in url.netloc
        if not (sensitive_query or userinfo):
            return value
        query = urlencode([(k, "[redacted]" if _secret_name(k.encode()) else v) for k, v in params])
        netloc = url.netloc.rsplit("@", 1)[-1] if userinfo else url.netloc
        return urlunsplit((url.scheme, netloc, url.path, query, "")).encode()
    except ValueError:
        return value.split(b"?", 1)[0].split(b"#", 1)[0]


def _redact(raw):
    """Redact recorded HTTP headers and URL metadata, keeping payload bytes intact."""
    out = []
    section = b""
    in_headers = False
    metadata = False
    for line in raw.splitlines(keepends=True):
        normalized = line.rstrip(b"\r\n")
        marker = _SECTION.fullmatch(normalized)
        if marker:
            section = marker.group(1)
            in_headers = section in {b"HEADERS", b"RESPONSE"}
            metadata = section.startswith(b"API ") or section == b"REQUEST INFO"
            out.append(line)
            continue
        if section.startswith(b"API "):
            if normalized == b"Headers:":
                in_headers = True
                metadata = True
            elif normalized == b"Body:":
                in_headers = False
                metadata = False
            elif normalized.startswith(b"Event: "):
                metadata = True
        if not normalized and in_headers:
            in_headers = False
        header = _HEADER.match(line)
        if in_headers and header and _secret_name(header.group(1)):
            line = header.group(1) + b": [redacted]" + header.group(2)
        elif metadata and (normalized.startswith(b"URL: ") or normalized.startswith(b"Upstream URL: ")):
            prefix, value = normalized.split(b": ", 1)
            line = prefix + b": " + _redact_url(value) + line[len(normalized):]
        elif metadata and normalized.startswith(b"Auth: ") and b" value=" in normalized:
            line = normalized.split(b" value=", 1)[0] + b" value=[redacted]" + line[len(normalized):]
        out.append(line)
    return b"".join(out)


def _json(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}


class _StreamingJsonFields:
    """Bounded-memory (< 24 KiB) streaming JSON field extractor for arbitrarily large JSON lines.

    Extracts only the small top-level and `response`/`message` metadata keys needed for traces & speeds while
    skipping multi-megabyte `messages`/`input`/`content`/`output` arrays at C regex speed with 0 retained bytes."""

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
        "key_buf", "esc", "cap_key", "cap_target", "cap_limit", "cap_buf", "cap_depth",
        "cap_in_str", "cap_overflow", "skip_depth", "skip_in_str",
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
        self.esc = False
        self.cap_key = ""
        self.cap_target = None
        self.cap_limit = 0
        self.cap_buf = bytearray()
        self.cap_depth = 0
        self.cap_in_str = False
        self.cap_overflow = False
        self.skip_depth = 0
        self.skip_in_str = False

    def _finish_capture(self):
        if not self.cap_overflow and self.cap_buf:
            try:
                val = json.loads(self.cap_buf)
            except (ValueError, UnicodeDecodeError, RecursionError):
                val = None
            if val is not None or self.cap_buf == b"null":
                self.cap_target[self.cap_key] = val
        self.cap_buf.clear()
        self.cap_overflow = False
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
                    self.esc = False
                    self.mode = self._M_READ_KEY
                else:
                    self.failed = True
                    return

            elif mode == self._M_READ_KEY:
                if self.esc:
                    if len(self.key_buf) < 64:
                        self.key_buf.append(chunk[pos])
                    self.esc = False
                    pos += 1
                    continue
                m = _JSON_STR_SCAN.search(chunk, pos)
                if m is None:
                    if len(self.key_buf) < 64:
                        self.key_buf.extend(chunk[pos:pos + (64 - len(self.key_buf))])
                    return
                end = m.start()
                if end > pos and len(self.key_buf) < 64:
                    self.key_buf.extend(chunk[pos:min(end, pos + (64 - len(self.key_buf)))])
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
                key = bytes(self.key_buf)
                if self.depth == 1 and key in _JSON_NESTED_KEYS:
                    self.pending_nested = key.decode("ascii")
                    self.mode = self._M_MAYBE_NESTED
                elif self.depth == 1 and key in _JSON_CAPTURE_D1:
                    self.cap_key = key.decode("ascii")
                    self.cap_target = self.top
                    self.cap_limit = 16384 if key in _JSON_SUBOBJ_KEYS else 512
                    self.cap_buf.clear()
                    self.cap_overflow = False
                    self.mode = self._M_CAP_START
                elif self.depth == 2 and key in _JSON_CAPTURE_D2:
                    self.cap_key = key.decode("ascii")
                    self.cap_target = self.top[self.in_nested_key]
                    self.cap_limit = 16384 if key in _JSON_SUBOBJ_KEYS else 512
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
                    if not self.cap_overflow:
                        if len(self.cap_buf) < self.cap_limit:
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
                if chunk[end] == 92:  # '\\'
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
                    else:  # '}' or ']'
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


def _json_events(section):
    """Extract metadata from JSON or SSE/WS frame lines without rewriting the trace."""
    if section.lstrip().startswith(b"{"):
        whole = _json(section)
        if whole:
            yield whole
            return
    for line in section.splitlines():
        line = line.strip()
        if line.startswith(b"data:"):
            line = line[5:].lstrip()
        if not line.startswith(b"{") or b'"model"' not in line and b'"service_tier"' not in line:
            continue
        value = _json(line)
        if value:
            yield value


def _model_tier(value):
    nested = value.get("response") or value.get("message") or value
    if not isinstance(nested, dict):
        return "", ""
    model = nested.get("model")
    tier = nested.get("service_tier") or nested.get("serviceTier")
    return model if isinstance(model, str) else "", tier if isinstance(tier, str) else ""


def _speed(body):
    tier = body.get("service_tier") or body.get("serviceTier")
    tier = tier.lower() if isinstance(tier, str) else ""
    return "" if tier in _STANDARD_TIERS else "priority" if tier == "fast" else tier


def _effort(body):
    for key in ("reasoning", "output_config"):
        value = body.get(key)
        if isinstance(value, dict) and isinstance(value.get("effort"), str):
            return value["effort"].lower()
    return ""


def _fidelity_tuple(body):
    if isinstance(body, tuple) and len(body) == 3:
        return body
    model = body["model"] if isinstance(body.get("model"), str) else None
    return model, _speed(body), _effort(body)


def fidelity(asked, sent):
    """Count turns the hub sent upstream at a different speed, model or effort than the client asked for.

    `asked` holds the client's request bodies or minimal `(model, speed, effort)` 3-tuples (one per turn),
    `sent` every upstream attempt, retries included. A trace with no upstream attempt served nothing and counts
    no turns. Standard, `default` and `auto` are the same speed. A field the client left out isn't compared.
    Each count is capped at the number of turns."""
    counts = dict.fromkeys(FIDELITY_COLUMNS, 0)
    if not asked or not sent:
        return counts
    asked_t = [_fidelity_tuple(body) for body in asked]
    sent_t = [_fidelity_tuple(body) for body in sent]
    speeds_set = {s for _, s, _ in asked_t}
    models = {m for m, _, _ in asked_t if m}
    efforts = {e for _, _, e in asked_t} - {""}
    for m, s, e in sent_t:
        speed = s not in speeds_set
        model = bool(models) and m is not None and m not in models
        effort = bool(efforts) and e not in efforts
        counts["speed_changed"] += speed
        counts["model_changed"] += model
        counts["effort_changed"] += effort
        counts["changed_turns"] += speed or model or effort
        counts["ultrafast_fallbacks"] += speed and "ultrafast" in speeds_set and s != "ultrafast"
    counts["turns"] = len(asked_t)
    counts["ultrafast_turns"] = sum(s == "ultrafast" for _, s, _ in asked_t)
    for key in ("changed_turns", "speed_changed", "model_changed", "effort_changed"):
        counts[key] = min(counts[key], counts["turns"])
    counts["ultrafast_fallbacks"] = min(counts["ultrafast_fallbacks"], counts["ultrafast_turns"])
    return counts


def _ws_requests(section):
    for match in _WS_REQUEST.finditer(section):
        end = _WS_EVENT.search(section, match.end())
        yield from _json_events(section[match.end():end.start() if end else len(section)])


def _timestamp(raw, fallback_ns):
    value = _text(raw)
    value = re.sub(r"\.(\d+)(?=Z|[+-])", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
    except ValueError:
        stamp = datetime.fromtimestamp(fallback_ns / 1e9, timezone.utc)
    utc = stamp.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%d %H:%M:%S.") + f"{utc.microsecond // 1000:03d}"


def _extract_error_message(value):
    if not isinstance(value, dict):
        return ""
    error = value.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    if isinstance(message, str) and message.strip():
        return " ".join(message.split())[:300]
    return ""


class StreamedTrace:
    """Tiny pre-extracted view passed to `on_trace(row, derived, modified_ns)` so callbacks never hold the raw body."""

    __slots__ = ("speeds_collector", "error_reason", "reply_headers")

    def __init__(self, speeds_collector, error_reason_text, reply_headers_bytes):
        self.speeds_collector = speeds_collector
        self.error_reason = error_reason_text
        self.reply_headers = reply_headers_bytes


class _TraceStreamParser:
    """Single-pass streaming trace parser, redactor, metadata extractor, and chunk feeder.

    Processes arbitrarily large trace files in 64 KiB blocks while holding only minimal `(model, speed, effort)`
    3-tuples, compact speed summaries, <= 16 KiB reply headers, and <= 300-char error reason."""

    def __init__(self, name, modified_ns, chunk_writer=None, keep_redacted=False):
        self.name = name
        self.modified_ns = modified_ns
        self.chunk_writer = chunk_writer
        self.redacted_parts = [] if keep_redacted else None

        self.hasher = sha256()
        self.hasher.update(os.fsencode(name))
        self.hasher.update(b"\0")
        self.size_bytes = 0

        self.valid_start = None
        self.in_preamble = True
        self.saw_marker = False
        self.info = {}
        self.headers = {}

        self.section = b""
        self.in_headers = False
        self.metadata = False

        self.request_id = name[:-4].rsplit("-", 1)[-1]
        self.model = ""
        self.provider = ""
        self.account = ""
        self.requested_tier = ""
        self.effective_tier = ""
        self.response_tier = ""
        self.client_ip = ""
        self.user_agent = ""
        self.status = 0
        self.asked = []
        self.sent = []

        self.speeds = speeds.SpeedsCollector()
        self.drain_headers = drain.ReplyHeadersCollector()
        self.last_resp_status = 0
        self.last_resp_error = ""
        self._resp_in_body = False
        self._api_in_body = False
        self._ws_in_req = False
        self._saw_req_body = False

        # Multi-line / whole-section JSON state (bounded to <= 64 KiB before switching to _StreamingJsonFields).
        self._sec_json_buf = bytearray()
        self._sec_json_stream = None
        self._sec_json_mode = 0  # 0=none, 1=request_body, 2=api_req_body, 3=response_body

        # Incremental line state (<= 64 KiB pending before entering long-line streaming mode).
        self._pending = bytearray()
        self._long_mode = False
        self._long_skip_redact = False
        self._long_prev_cr = False
        self._long_json = None
        self._long_ws_kind = ""
        self._long_ws_in_req = False

    def _emit_redacted(self, data):
        if not data:
            return
        if self.chunk_writer is not None:
            self.chunk_writer.feed(data)
        if self.redacted_parts is not None:
            self.redacted_parts.append(data)

    def _apply_event_for_section(self, ev, ws_kind=""):
        if not ev:
            return
        sec = self.section
        if sec == b"REQUEST BODY":
            self.model, self.requested_tier = _model_tier(ev)
            self.asked.append(_fidelity_tuple(ev))
            self.speeds.feed_request_body_fields(ev)
        elif sec.startswith(b"API REQUEST"):
            self.sent.append(_fidelity_tuple(ev))
            upstream_model, tier = _model_tier(ev)
            self.model = self.model or upstream_model
            self.effective_tier = tier or self.effective_tier
        elif sec == b"API WEBSOCKET TIMELINE":
            if ev.get("generate") is False:
                return
            self.sent.append(_fidelity_tuple(ev))
            upstream_model, tier = _model_tier(ev)
            self.model = self.model or upstream_model
            self.effective_tier = tier or self.effective_tier
        elif sec == b"WEBSOCKET TIMELINE":
            if self._ws_in_req:
                if ev.get("generate") is not False:
                    self.asked.append(_fidelity_tuple(ev))
                    ws_model, ws_tier = _model_tier(ev)
                    self.model = ws_model or self.model
                    self.requested_tier = ws_tier or self.requested_tier
            if ev.get("type") != "response.create":
                resp_model, resp_tier = _model_tier(ev)
                self.model = self.model or resp_model
                self.response_tier = resp_tier or self.response_tier
            kind = ws_kind or (ev.get("type") if isinstance(ev.get("type"), str) else "")
            if kind:
                self.speeds.feed_ws_event_fields(kind, ev)
        elif sec == b"RESPONSE" or sec.startswith(b"API RESPONSE"):
            if ev.get("type") != "response.create":
                resp_model, resp_tier = _model_tier(ev)
                self.model = self.model or resp_model
                self.response_tier = resp_tier or self.response_tier
            self.speeds.feed_response_usage_fields(ev)
            if sec == b"RESPONSE" and self.last_resp_status >= 400 and not self.last_resp_error:
                msg = _extract_error_message(ev)
                if msg:
                    self.last_resp_error = msg

    def _flush_section_json(self):
        mode = self._sec_json_mode
        if mode == 0:
            return
        self._sec_json_mode = 0
        if self._sec_json_stream is not None:
            ev = self._sec_json_stream.result()
            self._sec_json_stream = None
            if ev:
                self._apply_event_for_section(ev)
            return
        if not self._sec_json_buf:
            return
        raw_sec = bytes(self._sec_json_buf)
        self._sec_json_buf.clear()
        ev = _json(raw_sec)
        if ev:
            self._apply_event_for_section(ev)
            return
        # Multi-line non-whole JSON fallback (e.g. SSE/NDJSON lines buffered while checking whole JSON)
        if mode in (2, 3):
            for subline in raw_sec.splitlines():
                self._handle_json_line(subline)

    def _feed_section_json_chunk(self, data):
        if self._sec_json_stream is not None:
            self._sec_json_stream.feed(data)
            return
        self._sec_json_buf.extend(data)
        if len(self._sec_json_buf) > _LINE_JSON_FAST_LIMIT:
            extractor = _StreamingJsonFields()
            extractor.feed(bytes(self._sec_json_buf))
            self._sec_json_buf.clear()
            self._sec_json_stream = extractor

    def _handle_json_line(self, stripped):
        if stripped.startswith(b"data:"):
            stripped = stripped[5:].lstrip()
        if not stripped.startswith(b"{"):
            return
        sec = self.section
        if sec == b"WEBSOCKET TIMELINE":
            match = _TYPE.match(stripped)
            kind = match.group(1).decode() if match else ""
            need_parse = (
                self._ws_in_req
                or kind in ("response.create", "response.created")
                or kind in speeds._DONE
                or b'"model"' in stripped
                or b'"service_tier"' in stripped
            )
            if need_parse:
                ev = _json(stripped)
                if ev:
                    self._apply_event_for_section(ev, ws_kind=kind)
                elif kind:
                    self.speeds.feed_ws_event_fields(kind, {})
            elif kind:
                self.speeds.feed_ws_event_fields(kind, {})
            return
        if sec == b"API WEBSOCKET TIMELINE":
            if self._ws_in_req and (b'"model"' in stripped or b'"service_tier"' in stripped):
                ev = _json(stripped)
                if ev:
                    self._apply_event_for_section(ev)
            return
        if sec.startswith(b"API REQUEST"):
            if b'"model"' in stripped or b'"service_tier"' in stripped:
                ev = _json(stripped)
                if ev:
                    self._apply_event_for_section(ev)
            return
        if sec == b"RESPONSE" or sec.startswith(b"API RESPONSE"):
            want_err = sec == b"RESPONSE" and self.last_resp_status >= 400 and not self.last_resp_error and b'"error"' in stripped
            if want_err or b'"model"' in stripped or b'"service_tier"' in stripped or b'"usage"' in stripped:
                ev = _json(stripped)
                if ev:
                    self._apply_event_for_section(ev)

    def _process_short_line(self, line):
        normalized = line.rstrip(b"\r\n")
        self.drain_headers.feed_line(line, normalized)

        marker = _SECTION.fullmatch(normalized)
        if marker:
            self._flush_section_json()
            label = marker.group(1)
            if label == b"HEADERS" and self.in_preamble:
                self.in_preamble = False
            self.section = label
            self.in_headers = label in {b"HEADERS", b"RESPONSE"}
            self.metadata = label.startswith(b"API ") or label == b"REQUEST INFO"
            self._resp_in_body = False
            self._api_in_body = False
            self._ws_in_req = False
            self.speeds.start_section(label)
            if label == b"RESPONSE":
                self.last_resp_status = 0
                self.last_resp_error = ""
            elif label == b"REQUEST BODY":
                self._sec_json_mode = 1
                self._sec_json_buf.clear()
                self._sec_json_stream = None
            self._emit_redacted(line)
            return

        # Preamble check and metadata extraction
        if self.in_preamble:
            if normalized == MARKER:
                self.saw_marker = True
            key, sep, val = normalized.partition(b":")
            if sep:
                self.info[key.lower()] = val.strip()
        elif self.section == b"HEADERS":
            key, sep, val = normalized.partition(b":")
            if sep:
                self.headers[key.lower()] = val.strip()

        # Redaction state machine (matches _redact() verbatim)
        sec = self.section
        if sec.startswith(b"API "):
            if normalized == b"Headers:":
                self.in_headers = True
                self.metadata = True
            elif normalized == b"Body:":
                self.in_headers = False
                self.metadata = False
                self._api_in_body = True
            elif normalized.startswith(b"Event: "):
                self.metadata = True
        if not normalized and self.in_headers:
            self.in_headers = False
            if sec == b"RESPONSE":
                self._resp_in_body = True

        # Section-specific metadata parsing (before redacting the line copy)
        if sec == b"REQUEST BODY":
            self._feed_section_json_chunk(line)
        elif sec.startswith(b"API REQUEST"):
            if not self._api_in_body:
                self.speeds.feed_header_line(normalized)
                auth_m = _AUTH.match(normalized)
                if auth_m:
                    for part in auth_m.group(1).split(b", "):
                        k, sep, v = part.partition(b"=")
                        if sep:
                            if k == b"provider" and v:
                                self.provider = _text(v)
                            elif k == b"auth_id" and v:
                                self.account = _text(v)
            elif normalized != b"Body:":
                if self._sec_json_mode == 2:
                    self._feed_section_json_chunk(line)
                else:
                    stripped = normalized.strip()
                    if stripped.startswith(b"{"):
                        ev = _json(stripped)
                        if ev:
                            self._apply_event_for_section(ev)
                        else:
                            # Multi-line JSON body
                            self._sec_json_mode = 2
                            self._sec_json_buf.clear()
                            self._sec_json_stream = None
                            self._feed_section_json_chunk(line)
                    elif stripped:
                        self._handle_json_line(stripped)
        elif sec == b"API WEBSOCKET TIMELINE":
            auth_m = _AUTH.match(normalized)
            if auth_m:
                for part in auth_m.group(1).split(b", "):
                    k, sep, v = part.partition(b"=")
                    if sep:
                        if k == b"provider" and v:
                            self.provider = _text(v)
                        elif k == b"auth_id" and v:
                            self.account = _text(v)
            elif _WS_REQUEST.fullmatch(normalized):
                self._ws_in_req = True
            elif normalized.startswith(b"Event: "):
                self._ws_in_req = False
            else:
                stripped = normalized.strip()
                if stripped:
                    self._handle_json_line(stripped)
        elif sec == b"WEBSOCKET TIMELINE":
            if normalized.startswith(b"Timestamp: "):
                self.speeds.feed_header_line(normalized)
            elif normalized.startswith(b"Event: "):
                self.speeds.feed_header_line(normalized)
                self._ws_in_req = bool(_WS_REQUEST.fullmatch(normalized))
            else:
                stripped = normalized.strip()
                if stripped:
                    self._handle_json_line(stripped)
        elif sec == b"RESPONSE":
            if not self._resp_in_body:
                if self.last_resp_status == 0:
                    st_m = _STATUS.fullmatch(normalized)
                    if st_m:
                        self.status = self.last_resp_status = int(st_m.group(1))
            else:
                if self._sec_json_mode == 3:
                    self._feed_section_json_chunk(line)
                else:
                    stripped = normalized.strip()
                    if stripped.startswith(b"{"):
                        ev = _json(stripped)
                        if ev:
                            self._apply_event_for_section(ev)
                        else:
                            self._sec_json_mode = 3
                            self._sec_json_buf.clear()
                            self._sec_json_stream = None
                            self._feed_section_json_chunk(line)
                    elif stripped:
                        self._handle_json_line(stripped)
        elif sec.startswith(b"API RESPONSE"):
            if normalized != b"Body:":
                if self._sec_json_mode == 3:
                    self._feed_section_json_chunk(line)
                else:
                    stripped = normalized.strip()
                    if stripped.startswith(b"{"):
                        ev = _json(stripped)
                        if ev:
                            self._apply_event_for_section(ev)
                        else:
                            self._sec_json_mode = 3
                            self._sec_json_buf.clear()
                            self._sec_json_stream = None
                            self._feed_section_json_chunk(line)
                    elif stripped:
                        self._handle_json_line(stripped)

        # Redact line & forward to ChunkWriter
        out_line = line
        header = _HEADER.match(line)
        if self.in_headers and header and _secret_name(header.group(1)):
            out_line = header.group(1) + b": [redacted]" + header.group(2)
        elif self.metadata and (normalized.startswith(b"URL: ") or normalized.startswith(b"Upstream URL: ")):
            prefix, value = normalized.split(b": ", 1)
            out_line = prefix + b": " + _redact_url(value) + line[len(normalized):]
        elif self.metadata and normalized.startswith(b"Auth: ") and b" value=" in normalized:
            out_line = normalized.split(b" value=", 1)[0] + b" value=[redacted]" + line[len(normalized):]
        self._emit_redacted(out_line)

    def _begin_long_line(self, prefix):
        """Enter bounded-memory streaming mode for a single line exceeding 64 KiB."""
        self._long_mode = True
        self._long_skip_redact = False
        self._long_prev_cr = prefix.endswith(b"\r")
        self._long_json = None
        self._long_ws_kind = ""
        self._long_ws_in_req = self._ws_in_req

        # Check if this huge line is a secret header (rare, but preserve exact redaction)
        if self.in_headers:
            hm = _HEADER_NAME.match(prefix[:256])
            if hm and _secret_name(hm.group(1)):
                self._emit_redacted(hm.group(1) + b": [redacted]")
                self._long_skip_redact = True
                return

        self._emit_redacted(prefix)

        sec = self.section
        if sec == b"REQUEST BODY":
            self._feed_section_json_chunk(prefix)
            return
        if self._sec_json_mode in (2, 3):
            self._feed_section_json_chunk(prefix)
            return

        # Decide whether this huge body line needs streaming JSON extraction
        lstrip = prefix.lstrip()
        if lstrip.startswith(b"data:"):
            lstrip = lstrip[5:].lstrip()
        if not lstrip.startswith(b"{"):
            return

        if sec == b"WEBSOCKET TIMELINE":
            km = _TYPE.match(lstrip[:128])
            self._long_ws_kind = km.group(1).decode() if km else ""
            # Only parse if request frame, created/done, or carries response metadata
            if (self._ws_in_req or self._long_ws_kind in ("response.create", "response.created")
                    or self._long_ws_kind in speeds._DONE):
                ext = _StreamingJsonFields()
                ext.feed(lstrip)
                self._long_json = ext
        elif (sec.startswith(b"API REQUEST") and self._api_in_body) or (
            sec == b"API WEBSOCKET TIMELINE" and self._ws_in_req
        ) or (sec == b"RESPONSE" and self._resp_in_body) or sec.startswith(b"API RESPONSE"):
            ext = _StreamingJsonFields()
            ext.feed(lstrip)
            self._long_json = ext

    def _feed_long_line_part(self, seg, ends_line):
        if self._long_skip_redact:
            if ends_line:
                # Preserve \r\n vs \n ending
                has_cr = seg.endswith(b"\r\n") or (seg == b"\n" and self._long_prev_cr)
                self._emit_redacted(b"\r\n" if has_cr else b"\n")
            else:
                self._long_prev_cr = seg.endswith(b"\r")
        else:
            self._emit_redacted(seg)
            if self.section == b"REQUEST BODY" or self._sec_json_mode in (2, 3):
                self._feed_section_json_chunk(seg)
            elif self._long_json is not None:
                self._long_json.feed(seg)

        if ends_line:
            if self._long_json is not None:
                ev = self._long_json.result()
                self._long_json = None
                if ev:
                    self._apply_event_for_section(ev, ws_kind=self._long_ws_kind)
                elif self.section == b"WEBSOCKET TIMELINE" and self._long_ws_kind:
                    self.speeds.feed_ws_event_fields(self._long_ws_kind, {})
            elif self.section == b"WEBSOCKET TIMELINE" and self._long_ws_kind:
                self.speeds.feed_ws_event_fields(self._long_ws_kind, {})
            self._long_mode = False
            self._long_skip_redact = False
            self._long_prev_cr = False
            self._long_ws_kind = ""

    def feed(self, chunk):
        if not chunk:
            return
        if self.valid_start is None:
            if len(self._pending) + len(chunk) >= 21:
                probe = bytes(self._pending) + chunk[:21]
                self.valid_start = probe.startswith(b"=== REQUEST INFO ===\n")
        self.hasher.update(chunk)
        self.size_bytes += len(chunk)

        pos = 0
        total = len(chunk)
        while pos < total:
            nl = chunk.find(b"\n", pos)
            if not self._long_mode:
                if nl >= 0:
                    seg = chunk[pos:nl + 1]
                    if self._pending:
                        self._pending.extend(seg)
                        line = bytes(self._pending)
                        self._pending.clear()
                    else:
                        line = seg
                    self._process_short_line(line)
                    pos = nl + 1
                else:
                    self._pending.extend(chunk[pos:])
                    pos = total
                    if len(self._pending) > _LINE_JSON_FAST_LIMIT:
                        prefix = bytes(self._pending)
                        self._pending.clear()
                        self._begin_long_line(prefix)
            else:
                if nl >= 0:
                    self._feed_long_line_part(chunk[pos:nl + 1], ends_line=True)
                    pos = nl + 1
                else:
                    self._feed_long_line_part(chunk[pos:], ends_line=False)
                    pos = total

    def finish(self):
        if self._long_mode:
            self._feed_long_line_part(b"", ends_line=True)
        elif self._pending:
            line = bytes(self._pending)
            self._pending.clear()
            if self.valid_start is None:
                self.valid_start = line.startswith(b"=== REQUEST INFO ===\n")
            self._process_short_line(line)
        self._flush_section_json()
        self.speeds.finish()

        if not self.valid_start or not self.saw_marker:
            return None, None

        path = _text(self.info.get(b"url", b"")).split("?", 1)[0]
        method = _text(self.info.get(b"method", b""))
        downstream = _text(self.info.get(b"downstream transport", b""))
        upstream = _text(self.info.get(b"upstream transport", b""))
        request_id = _text(self.headers.get(b"x-request-id", b"")) or self.request_id
        client_ip = _client_ip(self.headers.get(b"x-forwarded-for", b""))
        user_agent = _text(self.headers.get(b"user-agent", b""))[:256]
        status = self.status if self.status else (101 if downstream == "websocket" else 0)

        row = {
            "trace_id": self.hasher.hexdigest(),
            "started_at": _timestamp(self.info.get(b"timestamp", b""), self.modified_ns),
            "request_id": request_id,
            "source_file": self.name,
            "method": method,
            "path": path,
            "status": status,
            "model": self.model,
            "provider": self.provider,
            "account": self.account,
            "requested_tier": self.requested_tier,
            "effective_tier": self.effective_tier,
            "response_tier": self.response_tier,
            "downstream_transport": downstream,
            "upstream_transport": upstream,
            "size_bytes": self.size_bytes,
            "client_ip": client_ip,
            "user_agent": user_agent,
            **fidelity(self.asked, self.sent),
            "trace": b"".join(self.redacted_parts) if self.redacted_parts is not None else b"",
        }
        derived = StreamedTrace(
            self.speeds,
            self.last_resp_error if self.last_resp_status >= 400 else "",
            self.drain_headers.result,
        )
        return row, derived


def _row(name, raw, modified_ns):
    if not raw.startswith(b"=== REQUEST INFO ===\n"):
        return None
    preamble = raw.partition(b"\n=== HEADERS ===\n")[0]
    if MARKER not in preamble.splitlines():
        return None
    parser = _TraceStreamParser(name, modified_ns, chunk_writer=None, keep_redacted=True)
    view = memoryview(raw)
    for offset in range(0, len(view), _READ_BLOCK):
        parser.feed(view[offset:offset + _READ_BLOCK].tobytes())
    row, _ = parser.finish()
    return row


def _tsv(value):
    if isinstance(value, list):
        value = "[" + ",".join(str(item) if isinstance(item, int) else "'" + item + "'" for item in value) + "]"
    if not isinstance(value, bytes):
        value = str(value).encode("utf-8")
    return (
        value.replace(b"\\", b"\\\\").replace(b"\0", b"\\0")
        .replace(b"\t", b"\\t").replace(b"\n", b"\\n").replace(b"\r", b"\\r")
    )


def _state_connection(state_dir):
    path = Path(state_dir) / "trace-ingest.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    os.close(fd)
    connection = sqlite3.connect(path, timeout=2, check_same_thread=False)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA cache_size=-512")
    connection.execute("PRAGMA journal_size_limit=4194304")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS acknowledged (
            path TEXT PRIMARY KEY,
            device INTEGER NOT NULL,
            inode INTEGER NOT NULL,
            size INTEGER NOT NULL,
            modified_ns INTEGER NOT NULL,
            trace_id TEXT NOT NULL
        )
    """)
    connection.commit()
    return connection


def _inode_key(dev, ino):
    return (dev << 64) | ino


def _entry_sig(size, mtime_ns, key):
    return blake2b(f"{size}:{mtime_ns}:".encode() + os.fsencode(key), digest_size=8).digest()


class _IngestState:
    """Persistent SQLite state connection + bounded acked-inode & oversize caches for `ingest_logs`."""

    __slots__ = ("path", "dev", "ino", "conn", "acked_cache", "oversize_cache", "lock")

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "trace-ingest.sqlite3"
        self.conn = _state_connection(state_dir)
        st = self.path.stat()
        self.dev = st.st_dev
        self.ino = st.st_ino
        self.acked_cache = {}  # (dev << 64 | ino) -> 8B blake2b(size, mtime_ns, path)
        self.oversize_cache = {}  # (dev << 64 | ino) -> (size, mtime_ns, is_atomic)
        self.lock = threading.Lock()

    def alive(self):
        try:
            st = self.path.stat()
        except OSError:
            return False
        return st.st_dev == self.dev and st.st_ino == self.ino

    def close(self):
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def is_cached_acked(self, dev, ino, sig):
        k = _inode_key(dev, ino)
        entry = self.acked_cache.get(k)
        if entry == sig:
            del self.acked_cache[k]
            self.acked_cache[k] = entry
            return True
        return False

    def remember_acked(self, dev, ino, sig, force=True):
        k = _inode_key(dev, ino)
        if not force and len(self.acked_cache) >= _ACKED_CACHE_MAX and k not in self.acked_cache:
            return
        if k in self.acked_cache:
            del self.acked_cache[k]
        self.acked_cache[k] = sig
        while len(self.acked_cache) > _ACKED_CACHE_MAX:
            del self.acked_cache[next(iter(self.acked_cache))]

    def get_oversize(self, dev, ino, size, mtime_ns):
        k = _inode_key(dev, ino)
        entry = self.oversize_cache.get(k)
        if entry is not None and entry[0] == size and entry[1] == mtime_ns:
            del self.oversize_cache[k]
            self.oversize_cache[k] = entry
            return entry[2]
        return None

    def remember_oversize(self, dev, ino, size, mtime_ns, is_atomic):
        k = _inode_key(dev, ino)
        if k in self.oversize_cache:
            del self.oversize_cache[k]
        self.oversize_cache[k] = (size, mtime_ns, bool(is_atomic))
        while len(self.oversize_cache) > _OVERSIZE_CACHE_MAX:
            del self.oversize_cache[next(iter(self.oversize_cache))]


_state_pool_lock = threading.Lock()
_state_pool = collections.OrderedDict()


def _get_ingest_state(state_dir):
    key = os.path.abspath(str(state_dir))
    with _state_pool_lock:
        state = _state_pool.get(key)
        if state is not None:
            if state.alive():
                _state_pool.move_to_end(key)
                return state
            _state_pool.pop(key, None)
            state.close()
        state = _IngestState(state_dir)
        _state_pool[key] = state
        while len(_state_pool) > _STATE_POOL_MAX:
            _, dropped = _state_pool.popitem(last=False)
            dropped.close()
        return state


def _preamble_valid(head):
    if not head.startswith(b"=== REQUEST INFO ===\n"):
        return False
    preamble = head.partition(b"\n=== HEADERS ===\n")[0]
    return MARKER in preamble.splitlines()


def _check_batch_acked(state, batch, unacked, max_files):
    """Run one read-only batched SELECT for `<= 128` files; append only unacknowledged ones to `unacked`."""
    if not batch:
        return
    placeholders = ",".join("?" * len(batch))
    keys = [item[0] for item in batch]
    rows = state.conn.execute(
        f"SELECT path, device, inode, size, modified_ns FROM acknowledged WHERE path IN ({placeholders})",
        keys,
    ).fetchall()
    acked_map = {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}
    for key, full_path, name, identity, sig in batch:
        if acked_map.get(key) == identity:
            state.remember_acked(identity[0], identity[1], sig, force=False)
        elif len(unacked) < max_files:
            unacked.append((key, full_path, name, identity, sig))


def ingest_logs(db, logs_dir, state_dir, on_trace=None, index=None, max_files=MAX_FILES_PER_PASS):
    """Insert complete new trace files, acknowledging each only after a successful insert.

    Uses `os.scandir()` with zero `Path` allocations, a persistent SQLite connection (`PRAGMA cache_size = -512`),
    a bounded acked-inode cache, batched read-only `SELECT` checks, and single-pass 64 KiB streaming ingestion
    into `trace_chunks.ChunkWriter` (`return_body=False`), processing at most `max_files` (default 500)
    unacknowledged files per pass.

    `on_trace(row, raw, modified_ns)` runs before each insert, for data derived from the trace; it must not raise.

    Use `FROM traces FINAL` in read queries to collapse a duplicate that can follow
    an ambiguous HTTP success or a crash before the SQLite commit.
    """
    logs_path = os.fspath(logs_dir)
    if not os.path.isdir(logs_path):
        return 0, 0
    base_abs = os.path.abspath(logs_path)
    state = _get_ingest_state(state_dir)
    owns_index = index is None
    index = index or trace_chunks.ChunkIndex(state_dir)
    imported = 0
    deferred = 0
    max_files = max(1, int(max_files))

    try:
        with state.lock:
            unacked = []
            lookup_batch = []
            try:
                entries = os.scandir(logs_path)
            except OSError:
                return 0, 0
            with entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(".log"):
                        continue
                    try:
                        meta = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(meta.st_mode):
                        continue
                    dev, ino, size, mtime_ns = meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns
                    if size > MAX_IMPORT_BYTES:
                        cached_ov = state.get_oversize(dev, ino, size, mtime_ns)
                        if cached_ov is None:
                            is_atomic = False
                            try:
                                fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
                            except OSError:
                                continue
                            with os.fdopen(fd, "rb") as file:
                                opened = os.fstat(file.fileno())
                                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (dev, ino, size, mtime_ns):
                                    continue
                                is_atomic = MARKER in file.read(4096).splitlines()
                            state.remember_oversize(dev, ino, size, mtime_ns, is_atomic)
                            cached_ov = is_atomic
                        if cached_ov:
                            deferred += 1
                        continue
                    if len(unacked) >= max_files:
                        continue
                    key = os.path.join(base_abs, name)
                    sig = _entry_sig(size, mtime_ns, key)
                    if state.is_cached_acked(dev, ino, sig):
                        continue
                    lookup_batch.append((key, entry.path, name, (dev, ino, size, mtime_ns), sig))
                    if len(lookup_batch) >= _INGEST_LOOKUP_BATCH:
                        _check_batch_acked(state, lookup_batch, unacked, max_files)
                        lookup_batch.clear()
            if lookup_batch and len(unacked) < max_files:
                _check_batch_acked(state, lookup_batch, unacked, max_files)
            lookup_batch.clear()

            # Process only the unacknowledged delta in deterministic filename order.
            unacked.sort(key=lambda item: item[2])
            for key, full_path, name, identity, sig in unacked:
                dev, ino, size, mtime_ns = identity
                try:
                    fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError:
                    continue
                with os.fdopen(fd, "rb") as file:
                    opened = os.fstat(file.fileno())
                    if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != identity:
                        continue
                    if opened.st_size > MAX_IMPORT_BYTES:
                        if MARKER in file.read(4096).splitlines():
                            deferred += 1
                        continue
                    first_block = file.read(_READ_BLOCK)
                    if not _preamble_valid(first_block):
                        # Other logs in the directory are remembered so they are not reread every pass.
                        with state.conn:
                            state.conn.execute("BEGIN IMMEDIATE")
                            state.conn.execute(
                                "INSERT OR REPLACE INTO acknowledged VALUES (?, ?, ?, ?, ?, ?)",
                                (key, dev, ino, size, mtime_ns, ""),
                            )
                        state.remember_acked(dev, ino, sig, force=True)
                        continue

                    writer = trace_chunks.ChunkWriter(db, index, return_body=False)
                    parser = _TraceStreamParser(name, mtime_ns, chunk_writer=writer, keep_redacted=False)
                    try:
                        total_read = len(first_block)
                        parser.feed(first_block)
                        del first_block
                        while True:
                            block = file.read(_READ_BLOCK)
                            if not block:
                                break
                            total_read += len(block)
                            parser.feed(block)
                        if total_read != size:
                            continue
                        row, derived = parser.finish()
                        if row is None:
                            with state.conn:
                                state.conn.execute("BEGIN IMMEDIATE")
                                state.conn.execute(
                                    "INSERT OR REPLACE INTO acknowledged VALUES (?, ?, ?, ?, ?, ?)",
                                    (key, dev, ino, size, mtime_ns, ""),
                                )
                            state.remember_acked(dev, ino, sig, force=True)
                            continue
                        chunk_ids, _ = writer.finish()
                    finally:
                        writer.close()

                row["chunk_ids"] = chunk_ids
                row["trace"], row["chunks"] = b"", []
                if on_trace is not None:
                    on_trace(row, derived, mtime_ns)
                payload = b"\t".join(_tsv(row[column]) for column in COLUMNS) + b"\n"
                db.query(_INSERT, data=payload)
                with state.conn:
                    state.conn.execute("BEGIN IMMEDIATE")
                    state.conn.execute(
                        "INSERT OR REPLACE INTO acknowledged VALUES (?, ?, ?, ?, ?, ?)",
                        (key, dev, ino, size, mtime_ns, row["trace_id"]),
                    )
                state.remember_acked(dev, ino, sig, force=True)
                imported += 1
    finally:
        if owns_index:
            index.close()
    return imported, deferred


def trace_row(raw):
    """Metadata for a trace read back from ClickHouse. Its `trace_id` is not the stored one: the body was redacted."""
    return _row("backfill.log", raw, 0)


_RESPONSE_SECTION = re.compile(rb"^=== RESPONSE ===\r?$", re.M)


def error_reason(raw):
    """The provider's own message from a failed request's response, on one line, or "" when there is none."""
    if raw is None:
        return ""
    if hasattr(raw, "error_reason"):
        return raw.error_reason
    # Scan only the last `=== RESPONSE ===` section without splitting the full trace into copies.
    last_start = -1
    last_end = -1
    pos = raw.rfind(b"\n=== RESPONSE ===")
    if pos >= 0:
        m = _RESPONSE_SECTION.search(raw, pos + 1)
        if m:
            last_start, last_end = m.start(), m.end()
    if last_start < 0:
        m = _RESPONSE_SECTION.match(raw)
        if m:
            last_start, last_end = m.start(), m.end()
    if last_start < 0:
        return ""
    next_sec = _SECTION.search(raw, last_end)
    section = raw[last_end:next_sec.start() if next_sec else len(raw)]
    head, _, body = section.partition(b"\n\n")
    status = _STATUS.search(head)
    if not status or int(status.group(1)) < 400:
        return ""
    candidates = [body] + [line.strip()[5:] if line.strip().startswith(b"data:") else line
                           for line in body.splitlines() if b'"error"' in line]
    for candidate in candidates:
        msg = _extract_error_message(_json(candidate.strip()))
        if msg:
            return msg
    return ""


def _iter_rows(db, sql, params=None):
    if hasattr(db, "iter_rows"):
        return db.iter_rows(sql, params)
    return iter(db.rows(sql, params))


def _iter_fidelity_pending(db, limit=None):
    """Keyset-paginate `trace_metadata` rows needing fidelity backfill in `<= limit` pages."""
    limit = _KEYSET_LIMIT if limit is None else int(limit)
    cursor = None
    while True:
        params = None
        extra = ""
        if cursor is not None:
            extra = (" AND (started_at, trace_id) > "
                     "(parseDateTime64BestEffort({after_at:String}, 3, 'UTC'), {after_id:String})")
            params = {"after_at": cursor[0], "after_id": cursor[1]}
        sql = (
            "SELECT started_at, trace_id, size_bytes FROM trace_metadata FINAL "
            f"WHERE turns = 0 AND provider != ''{extra} "
            f"ORDER BY started_at, trace_id LIMIT {int(limit)}"
        )
        page = list(_iter_rows(db, sql, params))
        if not page:
            break
        for row in page:
            yield row
        if len(page) < limit:
            break
        last = page[-1]
        if "started_at" not in last:
            break
        next_cursor = (str(last["started_at"]), str(last["trace_id"]))
        if next_cursor == cursor:
            break
        cursor = next_cursor


def fidelity_backfill_rows(db):
    """Yield trace_metadata rows with turn counts for traces ingested before the counts existed.

    Keyset-paginated in `LIMIT 1000` pages using `db.iter_rows(...)` when available.
    Reads with the dashboard's ClickHouse user. Pipe the rows, one JSON object per line, into
    `INSERT INTO poolpilot.trace_metadata FORMAT JSONEachRow` as a ClickHouse admin. Each row keeps its
    `ingested_at`, so it replaces the old row on merge without the event feed delivering old events again."""
    batch, size = [], 0
    for row in _iter_fidelity_pending(db):
        batch.append((row["trace_id"], row.get("started_at")))
        size += int(row["size_bytes"])
        if size >= _BACKFILL_BATCH_BYTES:
            yield from _backfill_batch(db, batch)
            batch, size = [], 0
    if batch:
        yield from _backfill_batch(db, batch)


def _backfill_batch(db, items):
    ids = [tid for tid, _ in items]
    params = {"ids": "[" + ",".join("'" + re.sub(r"[^0-9a-f]", "", trace_id) + "'" for trace_id in ids) + "]"}
    counts = {}
    if hasattr(db, "iter_rows"):
        for trace_id, started_at in items:
            parser = _TraceStreamParser("backfill.log", 0, chunk_writer=None, keep_redacted=False)
            saw = False
            for piece in trace_chunks.iter_body_chunks(trace_id, db, started_at=started_at):
                if piece:
                    saw = True
                    parser.feed(piece)
            if not saw:
                continue
            row, _ = parser.finish()
            if row:
                counts[trace_id] = {key: row[key] for key in FIDELITY_COLUMNS}
    else:
        for trace_id, body in trace_chunks.bodies(db, ids).items():
            row = _row("backfill.log", body, 0)
            if row:
                counts[trace_id] = {key: row[key] for key in FIDELITY_COLUMNS}
    for meta in _iter_rows(db, "SELECT * FROM trace_metadata FINAL WHERE trace_id IN {ids:Array(String)}", params):
        found = counts.get(meta["trace_id"])
        if found and any(found.values()):
            yield {**meta, **found}
