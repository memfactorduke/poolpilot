#!/usr/bin/env python3
"""PoolPilot alerts as an MCP server. Standard library only.

  poolpilot_mcp.py                 stdio, for local MCP clients
  poolpilot_mcp.py --http PORT     Streamable HTTP on 127.0.0.1:PORT, for remote clients behind Tailscale Funnel

Environment:
  POOLPILOT_URL              dashboard URL, e.g. https://openclaws-mac-mini.tailc90c8f.ts.net:8319
  POOLPILOT_KEY_FILE         optional file holding the hub's events key; without it the Tailscale identity is used
  POOLPILOT_MCP_TOKEN_FILE   HTTP mode only: secret required as /mcp/<token> or "Authorization: Bearer <token>"

The hub decides what is due: each alert is returned once when it starts, then once a day until acknowledged.

Every request and every hub call is logged to stderr as one JSON line, with its HTTP status, duration and, on
failure, the underlying error. A bot that only sees "fetch failed" can be matched against this log: no line means
its request never arrived; a "hub" line with an error means the hub leg failed.
"""
import asyncio
import codecs
from collections import deque
from datetime import datetime, timezone
import hmac
import http.client
import json
import os
from pathlib import Path
import signal
import ssl
import sys
from threading import Lock
import time
from urllib.parse import urlsplit

PROTOCOL = "2025-06-18"
URL = os.environ.get("POOLPILOT_URL", "https://openclaws-mac-mini.tailc90c8f.ts.net:8319").rstrip("/")
HUB_TIMEOUT = 20
IO_TIMEOUT = float(HUB_TIMEOUT + 10)  # >= HUB_TIMEOUT + 10 so slow hub calls never trigger client timeouts
MAX_ITEM_BYTES = 65536
STREAM_CHUNK_BYTES = 16384
MAX_HEADER_LINES = 100
MAX_HEADER_BYTES = 16384
HUB_IDLE_PER_HOST = 16
HUB_IDLE_TTL = 30.0
_RPC_LOG_LIMIT = 16

_key_cache_lock = Lock()
_key_cache = None  # (expanded_path, st_ino, st_mtime_ns, st_size, text)

TOOLS = [
    {
        "name": "poolpilot_check_alerts",
        "description": (
            "Check the PoolPilot AI-account hub for problems that need telling the user about: request errors, "
            "Ultrafast requests that fell back to Fast, accounts that need sign-in, outages. Call this every few minutes. "
            "Each returned alert is new or a daily reminder; tell the user every one, using its message, its alert id, "
            "and whether it's new, a reminder, recurred or resolved. An empty list means there's nothing to say, so stay "
            "quiet. Never repeat an alert this tool didn't return."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "poolpilot_acknowledge",
        "description": (
            "Acknowledge PoolPilot alerts after the user says they've seen them, so the daily reminders stop. "
            "Pass the alert ids, or all=true when the user acknowledges everything."),
        "inputSchema": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "string"}, "description": "Alert ids to acknowledge"},
            "all": {"type": "boolean", "description": "Acknowledge every outstanding alert"}},
            "additionalProperties": False},
    },
    {
        "name": "poolpilot_list_alerts",
        "description": "List PoolPilot alerts that haven't been acknowledged yet, without marking anything as told.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "poolpilot_status",
        "description": ("What's wrong with the PoolPilot hub right now (open issues), recent errors and fallbacks, and the share of "
                        "requests in the last 7 and 30 days that ran at a different speed, model or effort than asked, and "
                        "measured tokens per second by model and requested speed."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

_INIT_INSTRUCTIONS = (
    "Call poolpilot_check_alerts every few minutes and relay what it returns. "
    "Use poolpilot_acknowledge when the user says they've seen an alert."
)
_INIT_DEFAULT_RESULT_BYTES = json.dumps({
    "protocolVersion": PROTOCOL,
    "capabilities": {"tools": {}},
    "serverInfo": {"name": "poolpilot", "version": "1.0.0"},
    "instructions": _INIT_INSTRUCTIONS,
}, ensure_ascii=False).encode("utf-8")
_TOOLS_LIST_RESULT_BYTES = json.dumps({"tools": TOOLS}, ensure_ascii=False).encode("utf-8")
_PING_RESULT_BYTES = b"{}"
_INVALID_REQUEST_BYTES = json.dumps(
    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}},
    ensure_ascii=False,
).encode("utf-8")
_PARSE_ERROR_BYTES = json.dumps(
    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
    ensure_ascii=False,
).encode("utf-8")
_NOT_FOUND_BODY = b'{"error": "Not found."}'
_TOO_LARGE_BODY = b'{"error": "Request too large."}'

_HTTP_REASONS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
}


class _ParseError(Exception):
    pass


class _TooLargeError(Exception):
    pass


def log(event, **fields):
    """One JSON line on stderr. Never pass the request path: on the HTTP transport it can hold the secret."""
    record = {"at": datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds"), "event": event}
    record.update((key, value) for key, value in fields.items() if value is not None)
    try:
        sys.stderr.write(json.dumps(record, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def explain(error):
    """Readable error summary, e.g. "ConnectionRefusedError: [Errno 61] Connection refused"."""
    if isinstance(error, asyncio.TimeoutError):
        return "TimeoutError"
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


def read_key_file(key_file):
    """Read key_file with (st_ino, st_mtime_ns, st_size) caching so repeated hub calls avoid disk reads."""
    global _key_cache
    path = Path(key_file).expanduser()
    key_path = str(path)
    st = path.stat()
    sig = (key_path, st.st_ino, st.st_mtime_ns, st.st_size)
    with _key_cache_lock:
        if _key_cache is not None and _key_cache[:4] == sig:
            return _key_cache[4]
    value = path.read_text().strip()
    with _key_cache_lock:
        _key_cache = (key_path, st.st_ino, st.st_mtime_ns, st.st_size, value)
    return value


async def _close_writer(writer):
    if writer is None:
        return
    try:
        writer.close()
    except Exception:
        return
    try:
        await writer.wait_closed()
    except Exception:
        pass


class AsyncHubClient:
    """Async HTTP/1.1 keep-alive client for the PoolPilot hub (standard library only)."""

    def __init__(self, timeout=HUB_TIMEOUT, max_idle_per_host=HUB_IDLE_PER_HOST, idle_ttl=HUB_IDLE_TTL):
        self.timeout = float(timeout)
        self.max_idle_per_host = max(1, int(max_idle_per_host))
        self.idle_ttl = float(idle_ttl)
        self._idle = {}  # (scheme, host, port) -> deque[(reader, writer, last_used)]
        self._ssl_ctx = None

    def _get_ssl_context(self):
        if self._ssl_ctx is None:
            self._ssl_ctx = ssl.create_default_context()
        return self._ssl_ctx

    async def _acquire(self, key, timeout):
        pool = self._idle.get(key)
        now = time.monotonic()
        while pool:
            reader, writer, ts = pool.pop()
            if now - ts > self.idle_ttl or writer.is_closing() or reader.at_eof():
                await _close_writer(writer)
                continue
            return reader, writer, True
        scheme, host, port = key
        ssl_ctx = self._get_ssl_context() if scheme == "https" else None
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ssl_ctx), timeout=timeout)
        return reader, writer, False

    async def _release(self, key, reader, writer):
        if writer.is_closing() or reader.at_eof():
            await _close_writer(writer)
            return
        pool = self._idle.setdefault(key, deque())
        pool.append((reader, writer, time.monotonic()))
        while len(pool) > self.max_idle_per_host:
            _, old_writer, _ = pool.popleft()
            await _close_writer(old_writer)

    async def close(self):
        pools = list(self._idle.values())
        self._idle.clear()
        for pool in pools:
            while pool:
                _, writer, _ = pool.popleft()
                await _close_writer(writer)

    async def _read_chunked(self, reader, deadline):
        parts = []
        while True:
            rem = max(0.01, deadline - time.monotonic())
            size_line = await asyncio.wait_for(reader.readline(), timeout=rem)
            if not size_line:
                raise ConnectionResetError("Unexpected EOF reading chunked hub response")
            size_str = size_line.split(b";", 1)[0].strip()
            try:
                chunk_len = int(size_str, 16)
            except ValueError as error:
                raise http.client.HTTPException(f"Invalid chunk size: {size_str!r}") from error
            if chunk_len == 0:
                while True:
                    rem = max(0.01, deadline - time.monotonic())
                    trailer = await asyncio.wait_for(reader.readline(), timeout=rem)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                return b"".join(parts)
            rem = max(0.01, deadline - time.monotonic())
            data = await asyncio.wait_for(reader.readexactly(chunk_len), timeout=rem)
            parts.append(data)
            rem = max(0.01, deadline - time.monotonic())
            crlf = await asyncio.wait_for(reader.readexactly(2), timeout=rem)
            if crlf != b"\r\n":
                raise http.client.HTTPException("Malformed chunk terminator")

    async def call(self, method, path, body=None, base_url=None):
        base = (URL if base_url is None else base_url).rstrip("/")
        parsed = urlsplit(base)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if not host or scheme not in ("http", "https"):
            raise RuntimeError(f"Invalid PoolPilot hub URL: {base}")
        port = parsed.port or (443 if scheme == "https" else 80)
        default_port = 443 if scheme == "https" else 80
        host_fmt = f"[{host}]" if ":" in host else host
        host_header = host_fmt if port == default_port else f"{host_fmt}:{port}"
        target = parsed.path.rstrip("/") + path

        headers = [
            f"{method} {target} HTTP/1.1",
            f"Host: {host_header}",
            "Accept: application/json",
            f"Origin: {base}",
            "Connection: keep-alive",
        ]
        key_file = os.environ.get("POOLPILOT_KEY_FILE")
        if key_file:
            headers.append("Authorization: Bearer " + read_key_file(key_file))
        data = b""
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(data)}")
        wire = ("\r\n".join(headers) + "\r\n\r\n").encode("latin-1") + data

        key = (scheme, host, port)
        started = time.monotonic()
        deadline = started + self.timeout
        status = failure = None
        try:
            for attempt in (1, 2):
                rem = max(0.01, deadline - time.monotonic())
                reader, writer, reused = await self._acquire(key, rem)
                keep_alive = False
                try:
                    writer.write(wire)
                    rem = max(0.01, deadline - time.monotonic())
                    await asyncio.wait_for(writer.drain(), timeout=rem)
                    rem = max(0.01, deadline - time.monotonic())
                    status_line = await asyncio.wait_for(reader.readline(), timeout=rem)
                    if not status_line:
                        await _close_writer(writer)
                        if reused and attempt == 1:
                            continue
                        raise ConnectionResetError("Connection closed before response status line")
                    parts = status_line.decode("latin-1", "replace").strip().split(" ", 2)
                    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
                        raise http.client.HTTPException(f"Invalid status line: {status_line!r}")
                    version = parts[0]
                    status = int(parts[1])

                    resp_headers = {}
                    while True:
                        rem = max(0.01, deadline - time.monotonic())
                        line = await asyncio.wait_for(reader.readline(), timeout=rem)
                        if not line:
                            raise ConnectionResetError("Connection closed in response headers")
                        if line in (b"\r\n", b"\n"):
                            break
                        if b":" in line:
                            name, val = line.decode("latin-1", "replace").split(":", 1)
                            name_l = name.strip().lower()
                            val_s = val.strip()
                            if name_l in resp_headers:
                                resp_headers[name_l] += ", " + val_s
                            else:
                                resp_headers[name_l] = val_s

                    te = resp_headers.get("transfer-encoding", "").lower()
                    conn_hdr = {tok.strip() for tok in resp_headers.get("connection", "").lower().split(",") if tok.strip()}
                    if version == "HTTP/1.1":
                        keep_alive = "close" not in conn_hdr
                    else:
                        keep_alive = "keep-alive" in conn_hdr

                    if "chunked" in te:
                        payload = await self._read_chunked(reader, deadline)
                    elif "content-length" in resp_headers:
                        cl = int(resp_headers["content-length"])
                        rem = max(0.01, deadline - time.monotonic())
                        payload = await asyncio.wait_for(reader.readexactly(cl), timeout=rem) if cl > 0 else b""
                    elif status in (204, 304) or method == "HEAD":
                        payload = b""
                    else:
                        keep_alive = False
                        chunks = []
                        while True:
                            rem = max(0.01, deadline - time.monotonic())
                            chunk = await asyncio.wait_for(reader.read(STREAM_CHUNK_BYTES), timeout=rem)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        payload = b"".join(chunks)

                    if keep_alive:
                        await self._release(key, reader, writer)
                    else:
                        await _close_writer(writer)
                    break
                except (OSError, asyncio.IncompleteReadError) as error:
                    await _close_writer(writer)
                    if reused and attempt == 1 and status is None:
                        continue
                    raise
                except BaseException:
                    await _close_writer(writer)
                    raise

            if status >= 400:
                failure = payload.decode("utf-8", "replace")[:300]
                raise RuntimeError(
                    f"PoolPilot hub answered HTTP {status} after {time.monotonic() - started:.2f}s: {failure}"
                ) from None
            try:
                return json.loads(payload)
            except ValueError:
                failure = f"reply isn't JSON ({len(payload)} bytes)"
                raise RuntimeError(
                    f"PoolPilot hub answered HTTP {status} after {time.monotonic() - started:.2f}s, "
                    f"but its {failure}."
                ) from None
        except RuntimeError:
            raise
        except (asyncio.TimeoutError, OSError, http.client.HTTPException, ValueError) as error:
            failure = explain(error)
            raise RuntimeError(
                f"Can't reach the PoolPilot hub at {base} (gave up after {time.monotonic() - started:.2f}s): "
                f"{failure}"
            ) from None
        finally:
            log("hub", method=method, path=path.split("?", 1)[0], status=status,
                ms=round((time.monotonic() - started) * 1000), error=failure)


def call_hub(method, path, body=None):
    """Synchronous wrapper around AsyncHubClient for stdio and direct callers."""
    async def _once():
        client = AsyncHubClient()
        try:
            return await client.call(method, path, body)
        finally:
            await client.close()

    return asyncio.run(_once())


def describe(alerts):
    lines = []
    for alert in alerts:
        reason = alert.get("reason") or ("acknowledged" if alert.get("acknowledged") else "outstanding")
        count = f" ({alert['count']} times)" if alert.get("count", 0) > 1 else ""
        link = f" {alert['url']}" if alert.get("url") else ""
        lines.append(f"[{alert['severity']}] [{reason}] {alert['message']}{count} (alert {alert['id']}){link}")
    return lines


def _tool_request(name, arguments):
    if name == "poolpilot_check_alerts":
        return "POST", "/api/alerts/claim", {}
    if name == "poolpilot_acknowledge":
        body = {"all": True} if arguments.get("all") is True else {"ids": list(arguments.get("ids") or [])}
        return "POST", "/api/alerts/ack", body
    if name == "poolpilot_list_alerts":
        return "GET", "/api/alerts", None
    if name == "poolpilot_status":
        return "GET", "/api/events?since=0&limit=50", None
    raise KeyError(name)


def _format_tool_result(name, result):
    if name == "poolpilot_check_alerts":
        if not result["alerts"]:
            return "Nothing new from PoolPilot. Don't message the user.", result
        text = "\n".join(["Tell the user about these PoolPilot alerts:", *describe(result["alerts"]),
                          "Ask them to acknowledge when they've seen them; until then each one is repeated once a day."])
        return text, result
    if name == "poolpilot_acknowledge":
        return f"Acknowledged {result['acknowledged']} PoolPilot alert(s). Their daily reminders stop.", result
    if name == "poolpilot_list_alerts":
        if not result["alerts"]:
            return "No unacknowledged PoolPilot alerts.", result
        return "\n".join(["Unacknowledged PoolPilot alerts:", *describe(result["alerts"])]), result
    if name == "poolpilot_status":
        issues = [f"[{issue['severity']}] {issue['message']}" for issue in result["open_issues"]] or ["Nothing is wrong right now."]
        recent = [f"- {event['message']}" for event in result["events"][:20]]
        windows = (result.get("request_fidelity") or {}).get("windows") or {}
        served = [f"- {window['message']}" for window in windows.values()]
        speeds = [f"- {group['message']}" for group in ((result.get("speeds") or {}).get("groups") or [])]
        burn = [f"- {window['message']}" for window in ((result.get("token_burn") or {}).get("windows") or {}).values()]
        return "\n".join(["Open issues:", *issues, *(["Recent events:", *recent] if recent else []),
                          *(["Served as requested:", *served] if served else []),
                          *(["Measured speed by model and requested speed:", *speeds] if speeds else []),
                          *(["Token burn (tokens a day):", *burn] if burn else [])]), result
    raise KeyError(name)


def run_tool(name, arguments):
    method, path, body = _tool_request(name, arguments)
    result = call_hub(method, path, body)
    return _format_tool_result(name, result)


async def async_run_tool(name, arguments, hub_client):
    method, path, body = _tool_request(name, arguments)
    result = await hub_client.call(method, path, body)
    return _format_tool_result(name, result)


def reply(message_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    return message


def _reply_result_bytes(message_id, result_bytes):
    id_bytes = json.dumps(message_id, ensure_ascii=False).encode("utf-8")
    return b'{"jsonrpc": "2.0", "id": ' + id_bytes + b', "result": ' + result_bytes + b"}"


def _fast_handle_bytes(message):
    """Serve non-hub JSON-RPC methods from immutable bytes with zero thread hops.

    Returns (handled: bool, payload: bytes or None).
    """
    if not isinstance(message, dict):
        return True, _INVALID_REQUEST_BYTES
    method = message.get("method")
    message_id = message.get("id")
    if message_id is None:
        return True, None
    if method == "ping":
        return True, _reply_result_bytes(message_id, _PING_RESULT_BYTES)
    if method == "tools/list":
        return True, _reply_result_bytes(message_id, _TOOLS_LIST_RESULT_BYTES)
    if method == "initialize":
        requested = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        if requested == PROTOCOL:
            return True, _reply_result_bytes(message_id, _INIT_DEFAULT_RESULT_BYTES)
        result = {
            "protocolVersion": requested,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "poolpilot", "version": "1.0.0"},
            "instructions": _INIT_INSTRUCTIONS,
        }
        return True, json.dumps(reply(message_id, result), ensure_ascii=False).encode("utf-8")
    if method == "tools/call":
        return False, None
    return True, json.dumps(
        reply(message_id, error={"code": -32601, "message": f"Method not found: {method}"}),
        ensure_ascii=False,
    ).encode("utf-8")


def handle(message):
    """One JSON-RPC message in, its reply out (None for notifications)."""
    if not isinstance(message, dict):
        return reply(None, error={"code": -32600, "message": "Invalid request"})
    method = message.get("method")
    message_id = message.get("id")
    if message_id is None:
        return None
    if method == "initialize":
        requested = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        return reply(message_id, {"protocolVersion": requested, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "poolpilot", "version": "1.0.0"},
                           "instructions": _INIT_INSTRUCTIONS})
    if method == "ping":
        return reply(message_id, {})
    if method == "tools/list":
        return reply(message_id, {"tools": TOOLS})
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        started = time.monotonic()
        try:
            text, data = run_tool(name, params.get("arguments") or {})
            claimed = data.get("alerts") if name == "poolpilot_check_alerts" and isinstance(data, dict) else None
            log("tool", name=name, ok=True, ms=round((time.monotonic() - started) * 1000),
                claimed=[f"{alert.get('id')}:{alert.get('reason')}" for alert in claimed] if claimed is not None else None)
            return reply(message_id, {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": False})
        except KeyError:
            return reply(message_id, error={"code": -32602, "message": f"Unknown tool: {name}"})
        except (RuntimeError, OSError, ValueError) as error:
            log("tool", name=name, ok=False, ms=round((time.monotonic() - started) * 1000), error=str(error))
            return reply(message_id, {"content": [{"type": "text", "text": str(error)}], "isError": True})
    return reply(message_id, error={"code": -32601, "message": f"Method not found: {method}"})


async def async_handle_bytes(message, hub_client):
    """Handle one JSON-RPC message directly on the event loop; returns JSON bytes or None."""
    handled, payload = _fast_handle_bytes(message)
    if handled:
        return payload
    message_id = message.get("id")
    params = message.get("params") or {}
    name = params.get("name")
    started = time.monotonic()
    try:
        text, data = await async_run_tool(name, params.get("arguments") or {}, hub_client)
        claimed = data.get("alerts") if name == "poolpilot_check_alerts" and isinstance(data, dict) else None
        log("tool", name=name, ok=True, ms=round((time.monotonic() - started) * 1000),
            claimed=[f"{alert.get('id')}:{alert.get('reason')}" for alert in claimed] if claimed is not None else None)
        return json.dumps(
            reply(message_id, {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": False}),
            ensure_ascii=False,
        ).encode("utf-8")
    except KeyError:
        return json.dumps(
            reply(message_id, error={"code": -32602, "message": f"Unknown tool: {name}"}),
            ensure_ascii=False,
        ).encode("utf-8")
    except (RuntimeError, OSError, ValueError) as error:
        log("tool", name=name, ok=False, ms=round((time.monotonic() - started) * 1000), error=str(error))
        return json.dumps(
            reply(message_id, {"content": [{"type": "text", "text": str(error)}], "isError": True}),
            ensure_ascii=False,
        ).encode("utf-8")


def iter_dispatch(items):
    """Stream-process an iterable of JSON-RPC messages one item at a time in O(1) RAM."""
    for item in items:
        result = handle(item)
        if result is not None:
            yield result


def dispatch(message):
    """Process a single JSON-RPC message or arbitrary-length batch without any artificial batch cap."""
    if isinstance(message, list):
        if not message:
            return reply(None, error={"code": -32600, "message": "Invalid request"})
        replies = list(iter_dispatch(message))
        return replies or None
    return handle(message)


def _rpc_label(item):
    if not isinstance(item, dict):
        return None
    method = item.get("method")
    if method == "tools/call":
        return f"tools/call:{(item.get('params') or {}).get('name')}"
    return str(method)


def _format_rpc_log(labels, overflow):
    if not labels:
        return None
    base = ",".join(labels)
    return f"{base},...(+{overflow})" if overflow else base


def _iter_stdio_line_chunks(stdin):
    """Yield one line from stdin in <=STREAM_CHUNK_BYTES pieces without blocking interactive lines."""
    while True:
        piece = stdin.readline(STREAM_CHUNK_BYTES)
        if not piece:
            return
        yield piece
        if piece.endswith("\n"):
            return


def _stream_stdio_line(chunks, stdout, hub_loop=None, hub_client=None):
    """Parse and reply to one stdio JSON-RPC line (single or arbitrary batch) in O(1) RAM."""
    decoder = json.JSONDecoder()
    it = iter(chunks)
    buf = ""
    idx = 0
    eof = False

    def refill():
        nonlocal buf, idx, eof
        if eof:
            return False
        if idx > 0:
            buf = buf[idx:]
            idx = 0
        try:
            piece = next(it)
        except StopIteration:
            eof = True
            return False
        buf += piece
        return True

    def skip_ws():
        nonlocal idx
        while True:
            n = len(buf)
            while idx < n and buf[idx] in " \t\r\n":
                idx += 1
            if idx < n:
                return True
            if not refill():
                return False

    if not skip_ws():
        return  # blank line

    def emit_bytes(data):
        stdout.write(data.decode("utf-8"))

    def handle_one_bytes(item):
        handled, payload = _fast_handle_bytes(item)
        if handled:
            return payload
        if hub_loop is not None and hub_client is not None:
            return hub_loop.run_until_complete(async_handle_bytes(item, hub_client))
        res = handle(item)
        return None if res is None else json.dumps(res, ensure_ascii=False).encode("utf-8")

    if buf[idx] != "[":
        # Single JSON-RPC message.
        while not eof:
            if len(buf) - idx > MAX_ITEM_BYTES:
                emit_bytes(_PARSE_ERROR_BYTES)
                stdout.write("\n")
                stdout.flush()
                return
            refill()
        try:
            msg = json.loads(buf[idx:])
        except ValueError:
            emit_bytes(_PARSE_ERROR_BYTES)
            stdout.write("\n")
            stdout.flush()
            return
        out = handle_one_bytes(msg)
        if out is not None:
            emit_bytes(out)
            stdout.write("\n")
            stdout.flush()
        return

    # JSON-RPC batch array: stream-decode each element and stream-write replies in O(1) RAM.
    idx += 1
    if not skip_ws():
        emit_bytes(_PARSE_ERROR_BYTES)
        stdout.write("\n")
        stdout.flush()
        return
    if buf[idx] == "]":
        idx += 1
        if skip_ws():
            emit_bytes(_PARSE_ERROR_BYTES)
        else:
            emit_bytes(_INVALID_REQUEST_BYTES)
        stdout.write("\n")
        stdout.flush()
        return

    wrote_any = False
    try:
        while True:
            if not skip_ws():
                raise _ParseError("unexpected EOF in batch")
            while True:
                try:
                    item, end = decoder.raw_decode(buf, idx)
                    if end == len(buf) and not eof and buf[idx] not in '{["':
                        refill()
                        continue
                    break
                except json.JSONDecodeError as error:
                    if eof:
                        raise _ParseError(str(error)) from None
                    if len(buf) - idx > MAX_ITEM_BYTES:
                        raise _ParseError("batch element too large") from None
                    refill()
            idx = end
            if idx >= 4096:
                buf = buf[idx:]
                idx = 0
            out = handle_one_bytes(item)
            if out is not None:
                if not wrote_any:
                    stdout.write("[")
                    wrote_any = True
                else:
                    stdout.write(",")
                emit_bytes(out)
            if not skip_ws():
                raise _ParseError("unexpected EOF after batch element")
            ch = buf[idx]
            if ch == ",":
                idx += 1
                if idx >= 4096:
                    buf = buf[idx:]
                    idx = 0
                continue
            if ch == "]":
                idx += 1
                if skip_ws():
                    raise _ParseError("trailing data after batch")
                break
            raise _ParseError(f"expected ',' or ']' in batch, got {ch!r}")
    except _ParseError:
        if wrote_any:
            stdout.write(",")
            emit_bytes(_PARSE_ERROR_BYTES)
            stdout.write("]\n")
        else:
            emit_bytes(_PARSE_ERROR_BYTES)
            stdout.write("\n")
        stdout.flush()
        return

    if wrote_any:
        stdout.write("]\n")
        stdout.flush()


def serve_stdio(stdin=None, stdout=None):
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    loop = asyncio.new_event_loop()
    hub = AsyncHubClient()
    try:
        while True:
            first = in_stream.readline(STREAM_CHUNK_BYTES)
            if not first:
                break
            if first.endswith("\n"):
                _stream_stdio_line((first,), out_stream, hub_loop=loop, hub_client=hub)
            else:
                rest_iter = _iter_stdio_line_chunks(in_stream)
                def _rest(head=first, tail=rest_iter):
                    yield head
                    yield from tail
                try:
                    _stream_stdio_line(_rest(), out_stream, hub_loop=loop, hub_client=hub)
                finally:
                    for _ in rest_iter:
                        pass
    finally:
        try:
            loop.run_until_complete(hub.close())
        finally:
            loop.close()


class AsyncMCPServer:
    """Asyncio Streamable HTTP MCP server with O(1)-RAM batch streaming and keep-alive hub client."""

    def __init__(self, host="127.0.0.1", port=0, token="", hub_url=None, io_timeout=IO_TIMEOUT):
        self.host = host
        self.port = int(port)
        self.token = token
        self.hub_url = hub_url
        self.io_timeout = float(io_timeout)
        self.server = None
        self.hub = AsyncHubClient(timeout=HUB_TIMEOUT)
        self._clients = set()
        # Funnel URLs are public, so scanners hit them. Rejections are logged at most once a minute, with a count.
        self._rejections = {"count": 0, "logged_at": float("-inf")}

    @property
    def server_address(self):
        return (self.host, self.port)

    async def start(self):
        self.server = await asyncio.start_server(
            self._accept_client, self.host, self.port, backlog=256, reuse_address=True
        )
        sockets = self.server.sockets
        if sockets:
            self.port = sockets[0].getsockname()[1]
        return self

    async def stop(self):
        if self.server is not None:
            self.server.close()
            try:
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None
        tasks = list(self._clients)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.hub.close()

    async def serve_forever(self):
        if self.server is None:
            await self.start()
        async with self.server:
            await self.server.serve_forever()

    async def _accept_client(self, reader, writer):
        task = asyncio.current_task()
        if task is not None:
            self._clients.add(task)
            task.add_done_callback(self._clients.discard)
        await self._handle_client(reader, writer)

    def _authorized(self, raw_path, headers):
        path = raw_path.split("?", 1)[0].rstrip("/")
        supplied = path[len("/mcp/"):] if path.startswith("/mcp/") else ""
        if path == "/mcp":
            header = headers.get("authorization", "")
            supplied = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        return bool(self.token) and hmac.compare_digest(supplied.encode("utf-8"), self.token.encode("utf-8"))

    def _log_rejection(self, method, headers, peer_ip):
        self._rejections["count"] += 1
        now = time.monotonic()
        if now - self._rejections["logged_at"] < 60:
            return
        count = self._rejections["count"]
        self._rejections["count"] = 0
        self._rejections["logged_at"] = now
        log("rejected", count=count, method=method,
            client=headers.get("x-forwarded-for") or peer_ip)

    def _log_request(self, status, started, headers, peer_ip, rpc=None, error=None):
        log("request", http=status, ms=round((time.monotonic() - started) * 1000), rpc=rpc, error=error,
            client=headers.get("x-forwarded-for") or peer_ip,
            funnel=headers.get("tailscale-funnel-request") == "?1" or None,
            agent=(headers.get("user-agent") or "")[:120] or None)

    async def _drain(self, writer):
        transport = getattr(writer, "transport", None)
        if transport is not None and transport.get_write_buffer_size() == 0 and not writer.is_closing():
            return
        await asyncio.wait_for(writer.drain(), timeout=self.io_timeout)

    async def _send_simple(self, writer, status, body=None, keep_alive=True):
        reason = _HTTP_REASONS.get(status, "OK")
        data = b"" if body is None else body
        lines = [f"HTTP/1.1 {status} {reason}", "Server: PoolPilotMCP"]
        if body is not None:
            lines.append("Content-Type: application/json")
        lines.append(f"Content-Length: {len(data)}")
        lines.append("Cache-Control: no-store")
        lines.append("Connection: keep-alive" if keep_alive else "Connection: close")
        frame = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + data
        try:
            writer.write(frame)
            await self._drain(writer)
            return None
        except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, OSError) as error:
            return f"client hung up before the reply: {explain(error)}"

    async def _iter_body_chunks(self, reader, headers):
        te = headers.get("transfer-encoding", "").lower()
        if "chunked" in te:
            while True:
                size_line = await asyncio.wait_for(reader.readline(), timeout=self.io_timeout)
                if not size_line:
                    raise OSError("Unexpected EOF reading chunked request body")
                size_str = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_len = int(size_str, 16)
                except ValueError as error:
                    raise _ParseError(f"invalid chunk size: {size_str!r}") from error
                if chunk_len == 0:
                    while True:
                        trailer = await asyncio.wait_for(reader.readline(), timeout=self.io_timeout)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    return
                remaining = chunk_len
                while remaining > 0:
                    want = min(remaining, STREAM_CHUNK_BYTES)
                    data = await asyncio.wait_for(reader.read(want), timeout=self.io_timeout)
                    if not data:
                        raise OSError("Unexpected EOF inside chunked request body")
                    remaining -= len(data)
                    yield data
                crlf = await asyncio.wait_for(reader.readexactly(2), timeout=self.io_timeout)
                if crlf != b"\r\n":
                    raise _ParseError("malformed chunk terminator")
            return

        raw_cl = headers.get("content-length")
        try:
            remaining = int(raw_cl or 0)
        except ValueError:
            remaining = -1
        if remaining <= 0:
            raise _TooLargeError(f"Content-Length {raw_cl!r}")
        while remaining > 0:
            want = min(remaining, STREAM_CHUNK_BYTES)
            data = await asyncio.wait_for(reader.read(want), timeout=self.io_timeout)
            if not data:
                raise OSError("Unexpected EOF reading request body")
            remaining -= len(data)
            yield data

    async def _handle_post(self, reader, writer, version, headers, peer_ip, keep_alive):
        started = time.monotonic()
        decoder = json.JSONDecoder()
        utf8 = codecs.getincrementaldecoder("utf-8")(errors="strict")
        body_iter = self._iter_body_chunks(reader, headers)
        buf = ""
        idx = 0
        eof = False

        async def refill():
            nonlocal buf, idx, eof
            if eof:
                return False
            if idx > 0:
                buf = buf[idx:]
                idx = 0
            try:
                raw = await body_iter.__anext__()
            except StopAsyncIteration:
                try:
                    tail = utf8.decode(b"", final=True)
                except UnicodeDecodeError as error:
                    raise _ParseError(str(error)) from None
                if tail:
                    buf += tail
                eof = True
                return bool(tail)
            try:
                text = utf8.decode(raw, final=False)
            except UnicodeDecodeError as error:
                raise _ParseError(str(error)) from None
            buf += text
            return True

        async def skip_ws():
            nonlocal idx
            skipped = 0
            while True:
                n = len(buf)
                start_idx = idx
                while idx < n and buf[idx] in " \t\r\n":
                    idx += 1
                skipped += idx - start_idx
                if skipped > MAX_ITEM_BYTES:
                    raise _TooLargeError("excessive whitespace")
                if idx < n:
                    return True
                if not await refill():
                    return False

        try:
            has_data = await skip_ws()
        except _TooLargeError as error:
            self._log_request(413, started, headers, peer_ip, error=str(error))
            await self._send_simple(writer, 413, _TOO_LARGE_BODY, keep_alive=False)
            return False
        except _ParseError as error:
            self._log_request(400, started, headers, peer_ip, error=f"unparseable body: {error}")
            await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=False)
            return False
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as error:
            self._log_request(None, started, headers, peer_ip, error=f"reading the body failed: {explain(error)}")
            return False

        if not has_data:
            self._log_request(400, started, headers, peer_ip, error="unparseable body: empty")
            await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=keep_alive)
            return keep_alive

        # Single JSON-RPC message path.
        if buf[idx] != "[":
            try:
                while not eof:
                    if len(buf) - idx > MAX_ITEM_BYTES:
                        raise _TooLargeError(f"Content-Length {headers.get('content-length')!r}")
                    await refill()
                if len(buf) - idx > MAX_ITEM_BYTES:
                    raise _TooLargeError(f"Content-Length {headers.get('content-length')!r}")
                message = json.loads(buf[idx:])
            except _TooLargeError as error:
                self._log_request(413, started, headers, peer_ip, error=str(error))
                await self._send_simple(writer, 413, _TOO_LARGE_BODY, keep_alive=False)
                return False
            except (ValueError, _ParseError) as error:
                self._log_request(400, started, headers, peer_ip, error=f"unparseable body: {error}")
                await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=False)
                return False
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as error:
                self._log_request(None, started, headers, peer_ip, error=f"reading the body failed: {explain(error)}")
                return False

            result_bytes = await self._dispatch_one(message)
            status = 202 if result_bytes is None else 200
            rpc = _rpc_label(message)
            if writer.is_closing():
                self._log_request(status, started, headers, peer_ip, rpc=rpc,
                                  error="client hung up before the reply: ConnectionResetError")
                return False
            self._log_request(status, started, headers, peer_ip, rpc=rpc)
            hung_up = await self._send_simple(writer, status, result_bytes, keep_alive=keep_alive)
            if hung_up is not None:
                self._log_request(status, started, headers, peer_ip, rpc=rpc, error=hung_up)
            return keep_alive and hung_up is None

        # Streaming JSON-RPC batch array path (O(1) RAM regardless of batch length!).
        idx += 1
        try:
            if not await skip_ws():
                raise _ParseError("unexpected EOF in batch")
        except _ParseError as error:
            self._log_request(400, started, headers, peer_ip, error=f"unparseable body: {error}")
            await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=False)
            return False
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as error:
            self._log_request(None, started, headers, peer_ip, error=f"reading the body failed: {explain(error)}")
            return False

        # Empty batch `[]` -> JSON-RPC Invalid Request (-32600).
        if buf[idx] == "]":
            idx += 1
            try:
                if await skip_ws():
                    raise _ParseError("trailing data after empty batch")
            except _ParseError as error:
                self._log_request(400, started, headers, peer_ip, error=f"unparseable body: {error}")
                await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=False)
                return False
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as error:
                self._log_request(None, started, headers, peer_ip, error=f"reading the body failed: {explain(error)}")
                return False
            self._log_request(200, started, headers, peer_ip)
            hung_up = await self._send_simple(writer, 200, _INVALID_REQUEST_BYTES, keep_alive=keep_alive)
            if hung_up is not None:
                self._log_request(200, started, headers, peer_ip, error=hung_up)
            return keep_alive and hung_up is None

        use_chunked = version == "HTTP/1.1"
        headers_sent = False
        hung_up = None
        rpc_labels = []
        rpc_overflow = 0

        async def write_stream_chunk(data):
            nonlocal hung_up
            if not data or hung_up is not None:
                return
            try:
                if use_chunked:
                    writer.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                else:
                    writer.write(data)
                await self._drain(writer)
            except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, OSError) as error:
                hung_up = f"client hung up before the reply: {explain(error)}"

        async def ensure_headers():
            nonlocal headers_sent, hung_up
            if headers_sent:
                return
            lines = ["HTTP/1.1 200 OK", "Server: PoolPilotMCP", "Content-Type: application/json", "Cache-Control: no-store"]
            if use_chunked:
                lines.append("Transfer-Encoding: chunked")
                lines.append("Connection: keep-alive" if keep_alive else "Connection: close")
            else:
                lines.append("Connection: close")
            headers_sent = True
            try:
                writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            except (BrokenPipeError, ConnectionResetError, OSError) as error:
                hung_up = f"client hung up before the reply: {explain(error)}"

        try:
            while True:
                if not await skip_ws():
                    raise _ParseError("unexpected EOF in batch")
                while True:
                    try:
                        item, end = decoder.raw_decode(buf, idx)
                        if end == len(buf) and not eof and buf[idx] not in '{["':
                            await refill()
                            continue
                        break
                    except json.JSONDecodeError as error:
                        if eof:
                            raise _ParseError(str(error)) from None
                        if len(buf) - idx > MAX_ITEM_BYTES:
                            raise _TooLargeError("batch item too large") from None
                        await refill()
                idx = end
                if idx >= 4096:
                    buf = buf[idx:]
                    idx = 0

                label = _rpc_label(item)
                if label is not None:
                    if len(rpc_labels) < _RPC_LOG_LIMIT:
                        rpc_labels.append(label)
                    else:
                        rpc_overflow += 1

                reply_bytes = await self._dispatch_one(item)
                if reply_bytes is not None:
                    if not headers_sent:
                        await ensure_headers()
                        await write_stream_chunk(b"[" + reply_bytes)
                    else:
                        await write_stream_chunk(b"," + reply_bytes)

                if not await skip_ws():
                    raise _ParseError("unexpected EOF after batch element")
                ch = buf[idx]
                if ch == ",":
                    idx += 1
                    if idx >= 4096:
                        buf = buf[idx:]
                        idx = 0
                    continue
                if ch == "]":
                    idx += 1
                    if await skip_ws():
                        raise _ParseError("trailing data after batch")
                    break
                raise _ParseError(f"expected ',' or ']' in batch, got {ch!r}")
        except _TooLargeError as error:
            if not headers_sent:
                self._log_request(413, started, headers, peer_ip, error=str(error))
                await self._send_simple(writer, 413, _TOO_LARGE_BODY, keep_alive=False)
            else:
                self._log_request(200, started, headers, peer_ip, rpc=_format_rpc_log(rpc_labels, rpc_overflow), error=str(error))
            return False
        except _ParseError as error:
            if not headers_sent:
                self._log_request(400, started, headers, peer_ip, error=f"unparseable body: {error}")
                await self._send_simple(writer, 400, _PARSE_ERROR_BYTES, keep_alive=False)
            else:
                await write_stream_chunk(b"," + _PARSE_ERROR_BYTES + b"]")
                if use_chunked and hung_up is None:
                    try:
                        writer.write(b"0\r\n\r\n")
                        await asyncio.wait_for(writer.drain(), timeout=self.io_timeout)
                    except OSError:
                        pass
                self._log_request(200, started, headers, peer_ip, rpc=_format_rpc_log(rpc_labels, rpc_overflow),
                                  error=f"unparseable body: {error}")
            return False
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as error:
            self._log_request(200 if headers_sent else None, started, headers, peer_ip,
                              rpc=_format_rpc_log(rpc_labels, rpc_overflow),
                              error=f"reading the body failed: {explain(error)}")
            return False

        rpc = _format_rpc_log(rpc_labels, rpc_overflow)
        if not headers_sent:
            self._log_request(202, started, headers, peer_ip, rpc=rpc)
            hung_up = await self._send_simple(writer, 202, None, keep_alive=keep_alive)
            if hung_up is not None:
                self._log_request(202, started, headers, peer_ip, rpc=rpc, error=hung_up)
            return keep_alive and hung_up is None

        await write_stream_chunk(b"]")
        self._log_request(200, started, headers, peer_ip, rpc=rpc, error=hung_up)
        if use_chunked and hung_up is None:
            try:
                writer.write(b"0\r\n\r\n")
                await self._drain(writer)
            except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, OSError) as error:
                hung_up = f"client hung up before the reply: {explain(error)}"
                self._log_request(200, started, headers, peer_ip, rpc=rpc, error=hung_up)
        return use_chunked and keep_alive and hung_up is None

    async def _dispatch_one(self, message):
        if self.hub_url is None:
            return await async_handle_bytes(message, self.hub)
        handled, payload = _fast_handle_bytes(message)
        if handled:
            return payload
        message_id = message.get("id")
        params = message.get("params") or {}
        name = params.get("name")
        started = time.monotonic()
        try:
            method, path, body = _tool_request(name, params.get("arguments") or {})
            result = await self.hub.call(method, path, body, base_url=self.hub_url)
            text, data = _format_tool_result(name, result)
            claimed = data.get("alerts") if name == "poolpilot_check_alerts" and isinstance(data, dict) else None
            log("tool", name=name, ok=True, ms=round((time.monotonic() - started) * 1000),
                claimed=[f"{alert.get('id')}:{alert.get('reason')}" for alert in claimed] if claimed is not None else None)
            return json.dumps(
                reply(message_id, {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": False}),
                ensure_ascii=False,
            ).encode("utf-8")
        except KeyError:
            return json.dumps(
                reply(message_id, error={"code": -32602, "message": f"Unknown tool: {name}"}),
                ensure_ascii=False,
            ).encode("utf-8")
        except (RuntimeError, OSError, ValueError) as error:
            log("tool", name=name, ok=False, ms=round((time.monotonic() - started) * 1000), error=str(error))
            return json.dumps(
                reply(message_id, {"content": [{"type": "text", "text": str(error)}], "isError": True}),
                ensure_ascii=False,
            ).encode("utf-8")

    async def _handle_client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if isinstance(peer, tuple) and peer else "127.0.0.1"
        try:
            while True:
                try:
                    req_line = await asyncio.wait_for(reader.readline(), timeout=self.io_timeout)
                except (asyncio.TimeoutError, OSError):
                    break
                if not req_line:
                    break
                if len(req_line) > 8192:
                    await self._send_simple(writer, 400, b'{"error": "Malformed request."}', keep_alive=False)
                    break
                parts = req_line.decode("latin-1", "replace").strip().split(" ")
                if len(parts) != 3 or not parts[2].startswith("HTTP/"):
                    await self._send_simple(writer, 400, b'{"error": "Malformed request."}', keep_alive=False)
                    break
                method, raw_path, version = parts

                headers = {}
                header_bytes = 0
                header_count = 0
                malformed = False
                while True:
                    try:
                        line = await asyncio.wait_for(reader.readline(), timeout=self.io_timeout)
                    except (asyncio.TimeoutError, OSError):
                        malformed = True
                        break
                    if not line:
                        malformed = True
                        break
                    if line in (b"\r\n", b"\n"):
                        break
                    header_count += 1
                    header_bytes += len(line)
                    if header_count > MAX_HEADER_LINES or header_bytes > MAX_HEADER_BYTES:
                        await self._send_simple(writer, 431, b'{"error": "Headers too large."}', keep_alive=False)
                        malformed = True
                        break
                    if b":" in line:
                        name, value = line.decode("latin-1", "replace").split(":", 1)
                        name_l = name.strip().lower()
                        val_s = value.strip()
                        if name_l in headers:
                            headers[name_l] += ", " + val_s
                        else:
                            headers[name_l] = val_s
                if malformed:
                    break

                conn_tokens = {tok.strip() for tok in headers.get("connection", "").lower().split(",") if tok.strip()}
                if version == "HTTP/1.1":
                    keep_alive = "close" not in conn_tokens
                else:
                    keep_alive = "keep-alive" in conn_tokens

                if not self._authorized(raw_path, headers):
                    self._log_rejection(method, headers, peer_ip)
                    await self._send_simple(writer, 404, _NOT_FOUND_BODY, keep_alive=False)
                    break

                if method == "POST":
                    keep_alive = await self._handle_post(reader, writer, version, headers, peer_ip, keep_alive)
                    if not keep_alive:
                        break
                elif method in ("GET", "DELETE"):
                    err = await self._send_simple(writer, 405, None, keep_alive=keep_alive)
                    if err is not None or not keep_alive:
                        break
                else:
                    await self._send_simple(writer, 405, None, keep_alive=False)
                    break
        except asyncio.CancelledError:
            pass
        finally:
            await _close_writer(writer)


async def _run_http_server(host, port, token):
    server = AsyncMCPServer(host=host, port=port, token=token)
    await server.start()
    log("listening", port=server.port, hub=URL)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    try:
        await stop_event.wait()
    finally:
        await server.stop()


def serve_http(port):
    token_file = os.environ.get("POOLPILOT_MCP_TOKEN_FILE", "")
    token = Path(token_file).expanduser().read_text().strip() if token_file else ""
    if len(token) < 32:
        sys.exit("POOLPILOT_MCP_TOKEN_FILE must hold a secret of at least 32 characters.")
    asyncio.run(_run_http_server("127.0.0.1", port, token))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--http":
        serve_http(int(sys.argv[2]))
    else:
        serve_stdio()


if __name__ == "__main__":
    main()
