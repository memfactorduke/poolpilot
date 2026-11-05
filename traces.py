"""Ingest atomically published CLIProxyAPI request traces into local ClickHouse.

The accompanying lossless-request-log.patch adds the publication marker. Older
logs are excluded because their completeness cannot be verified. The spool is
left intact so an interrupted insert can be retried. ClickHouse stores the full
trace as a binary-safe String with credential-bearing transport headers redacted.
"""

from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACE_TABLE = "traces"
MARKER = b"PoolPilot Trace: atomic-v1"
MAX_IMPORT_BYTES = 32 * 1024 * 1024
COLUMNS = (
    "trace_id", "started_at", "request_id", "source_file", "method", "path",
    "status", "model", "provider", "account", "requested_tier", "effective_tier",
    "response_tier", "downstream_transport", "upstream_transport", "size_bytes",
    "client_ip", "user_agent", "trace",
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
    trace String CODEC(ZSTD(3))
) ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(started_at)
ORDER BY (started_at, trace_id)
TTL toDateTime(started_at) + INTERVAL 14 DAY
SETTINGS ttl_only_drop_parts = 1, max_parts_to_merge_at_once = 4, merge_max_block_size = 128,
         max_bytes_to_merge_at_max_space_in_pool = 2147483648
"""
_INSERT = f"INSERT INTO {TRACE_TABLE} ({', '.join(COLUMNS)}) FORMAT TabSeparated"
_SECTION = re.compile(rb"^=== ([A-Z][A-Z 0-9]*) ===\r?$", re.M)
_HEADER = re.compile(rb"^([!#$%&'*+.^_`|~0-9A-Za-z-]+):[^\r\n]*(\r?\n?)$")
_WS_REQUEST = re.compile(rb"^Event: (?:api\.)?websocket\.(?:request|response\.create)\r?$", re.M)
_WS_EVENT = re.compile(rb"^Event: ", re.M)
_AUTH = re.compile(rb"^Auth: (.*)$", re.M)
_STATUS = re.compile(rb"^Status: ([1-5][0-9]{2})\r?$", re.M)
_SECRET_WORDS = (b"authorization", b"apikey", b"token", b"secret", b"credential", b"password", b"cookie", b"signature")


def init_schema(db):
    """Create the trace table using the database selected by the HTTP client."""
    db.query(_CREATE)
    # Tables created before client attribution gain the columns in place; old rows read as ''.
    columns = {line.split(b"\t", 1)[0].decode() for line in
               (db.query(f"DESCRIBE TABLE {TRACE_TABLE} FORMAT TabSeparated") or b"").splitlines()}
    for column in ("client_ip", "user_agent"):
        if column in columns:
            continue
        db.query(f"ALTER TABLE {TRACE_TABLE} ADD COLUMN IF NOT EXISTS {column} String DEFAULT '' AFTER size_bytes")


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


def _row(name, raw, modified_ns):
    if not raw.startswith(b"=== REQUEST INFO ===\n"):
        return None
    preamble = raw.partition(b"\n=== HEADERS ===\n")[0]
    if MARKER not in preamble.splitlines():
        return None

    info = _fields(preamble)
    path = _text(info.get(b"url", b"")).split("?", 1)[0]
    method = _text(info.get(b"method", b""))
    downstream = _text(info.get(b"downstream transport", b""))
    upstream = _text(info.get(b"upstream transport", b""))
    request_id = name[:-4].rsplit("-", 1)[-1]
    model = provider = account = requested_tier = effective_tier = response_tier = ""
    client_ip = user_agent = ""
    status = 101 if downstream == "websocket" else 0

    for label, section in _parts(raw):
        if label == b"HEADERS":
            headers = _fields(section)
            request_id = _text(headers.get(b"x-request-id", b"")) or request_id
            client_ip = _client_ip(headers.get(b"x-forwarded-for", b""))
            user_agent = _text(headers.get(b"user-agent", b""))[:256]
        elif label == b"REQUEST BODY":
            model, requested_tier = _model_tier(_json(section))
        elif label.startswith(b"API REQUEST") or label == b"API WEBSOCKET TIMELINE":
            for auth in _AUTH.findall(section):
                fields = dict(part.partition(b"=")[::2] for part in auth.split(b", ") if b"=" in part)
                provider = _text(fields.get(b"provider", b"")) or provider
                account = _text(fields.get(b"auth_id", b"")) or account
            bodies = [section.partition(b"\nBody:\n")[2]] if label.startswith(b"API REQUEST") else [
                section[match.end():_WS_EVENT.search(section, match.end()).start() if _WS_EVENT.search(section, match.end()) else len(section)]
                for match in _WS_REQUEST.finditer(section)
            ]
            for body in bodies:
                for event in _json_events(body):
                    upstream_model, tier = _model_tier(event)
                    model = model or upstream_model
                    effective_tier = tier or effective_tier
        elif label in {b"RESPONSE", b"WEBSOCKET TIMELINE"} or label.startswith(b"API RESPONSE"):
            if label == b"RESPONSE":
                status_match = _STATUS.search(section.partition(b"\n\n")[0])
                if status_match:
                    status = int(status_match.group(1))
            if label == b"WEBSOCKET TIMELINE":
                for match in _WS_REQUEST.finditer(section):
                    end = _WS_EVENT.search(section, match.end())
                    for event in _json_events(section[match.end():end.start() if end else len(section)]):
                        ws_model, ws_tier = _model_tier(event)
                        model = ws_model or model
                        requested_tier = ws_tier or requested_tier
            response = section.partition(b"\n\n")[2] if label == b"RESPONSE" else section
            for event in _json_events(response):
                if event.get("type") == "response.create":
                    continue
                resp_model, resp_tier = _model_tier(event)
                model = model or resp_model
                response_tier = resp_tier or response_tier

    return {
        "trace_id": sha256(os.fsencode(name) + b"\0" + raw).hexdigest(),
        "started_at": _timestamp(info.get(b"timestamp", b""), modified_ns),
        "request_id": request_id,
        "source_file": name,
        "method": method,
        "path": path,
        "status": status,
        "model": model,
        "provider": provider,
        "account": account,
        "requested_tier": requested_tier,
        "effective_tier": effective_tier,
        "response_tier": response_tier,
        "downstream_transport": downstream,
        "upstream_transport": upstream,
        "size_bytes": len(raw),
        "client_ip": client_ip,
        "user_agent": user_agent,
        "trace": _redact(raw),
    }


def _tsv(value):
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
    connection = sqlite3.connect(path, timeout=2)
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
    return connection


def ingest_logs(db, logs_dir, state_dir):
    """Insert complete new trace files, acknowledging each only after a successful insert.

    Use `FROM traces FINAL` in read queries to collapse a duplicate that can follow
    an ambiguous HTTP success or a crash before the SQLite commit.
    """
    source = Path(logs_dir)
    if not source.is_dir():
        return 0, 0
    connection = _state_connection(state_dir)
    imported = 0
    deferred = 0
    try:
        for path in sorted(source.glob("*.log")):
            try:
                meta = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(meta.st_mode):
                continue
            key = str(path.absolute())
            identity = (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns)
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    """SELECT 1 FROM acknowledged
                    WHERE path=? AND device=? AND inode=? AND size=? AND modified_ns=?""",
                    (key, *identity),
                ).fetchone():
                    continue
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                except FileNotFoundError:
                    continue
                with os.fdopen(fd, "rb") as file:
                    opened = os.fstat(file.fileno())
                    if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != identity:
                        continue
                    if opened.st_size > MAX_IMPORT_BYTES:
                        if MARKER in file.read(4096).splitlines():
                            deferred += 1
                        continue
                    raw = file.read()
                if len(raw) != meta.st_size:
                    continue
                row = _row(path.name, raw, meta.st_mtime_ns)
                if row is None:
                    # Other logs in the directory are remembered so they are not reread every pass.
                    connection.execute(
                        "INSERT OR REPLACE INTO acknowledged VALUES (?, ?, ?, ?, ?, ?)", (key, *identity, ""))
                    continue
                payload = b"\t".join(_tsv(row[column]) for column in COLUMNS) + b"\n"
                db.query(_INSERT, data=payload)
                connection.execute(
                    "INSERT OR REPLACE INTO acknowledged VALUES (?, ?, ?, ?, ?, ?)",
                    (key, *identity, row["trace_id"]),
                )
                imported += 1
    finally:
        connection.close()
    return imported, deferred
