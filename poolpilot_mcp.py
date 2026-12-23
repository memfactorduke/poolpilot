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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hmac
import http.client
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import BoundedSemaphore, Lock
import time
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL = "2025-06-18"
URL = os.environ.get("POOLPILOT_URL", "https://openclaws-mac-mini.tailc90c8f.ts.net:8319").rstrip("/")
HUB_TIMEOUT = 20
MAX_BATCH = 16
MAX_WORKERS = 32
MAX_QUEUED = 64
SOCKET_TIMEOUT = 15.0

_key_cache_lock = Lock()
_key_cache = None  # (expanded_path, mtime_ns, size, text)
_BUSY_BODY = b'{"error": "Server busy."}'
_BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: " + str(len(_BUSY_BODY)).encode("ascii") + b"\r\n"
    b"Connection: close\r\n\r\n" + _BUSY_BODY
)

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
    """The error underneath a urllib failure, e.g. "ConnectionRefusedError: [Errno 61] Connection refused"."""
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException):
        error = error.reason
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


def read_key_file(key_file):
    """Read key_file with (mtime_ns, size) caching so repeated hub calls avoid disk reads."""
    global _key_cache
    path = Path(key_file).expanduser()
    key_path = str(path)
    st = path.stat()
    sig = (key_path, st.st_mtime_ns, st.st_size)
    with _key_cache_lock:
        if _key_cache is not None and _key_cache[:3] == sig:
            return _key_cache[3]
    value = path.read_text().strip()
    with _key_cache_lock:
        _key_cache = (key_path, st.st_mtime_ns, st.st_size, value)
    return value


def call_hub(method, path, body=None):
    headers = {"Accept": "application/json", "Origin": URL}
    key_file = os.environ.get("POOLPILOT_KEY_FILE")
    if key_file:
        headers["Authorization"] = "Bearer " + read_key_file(key_file)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(URL + path, data=data, headers=headers, method=method)
    started = time.monotonic()
    status = failure = None
    try:
        with urllib.request.urlopen(request, timeout=HUB_TIMEOUT) as response:
            status = response.status
            payload = response.read()
        try:
            return json.loads(payload)
        except ValueError:
            failure = f"reply isn't JSON ({len(payload)} bytes)"
            raise RuntimeError(f"PoolPilot hub answered HTTP {status} after {time.monotonic() - started:.2f}s, "
                               f"but its {failure}.") from None
    except urllib.error.HTTPError as error:
        status = error.code
        failure = error.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"PoolPilot hub answered HTTP {status} after {time.monotonic() - started:.2f}s: {failure}") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        failure = explain(error)
        raise RuntimeError(f"Can't reach the PoolPilot hub at {URL} (gave up after {time.monotonic() - started:.2f}s): "
                           f"{failure}") from None
    finally:
        log("hub", method=method, path=path.split("?", 1)[0], status=status,
            ms=round((time.monotonic() - started) * 1000), error=failure)


def describe(alerts):
    lines = []
    for alert in alerts:
        reason = alert.get("reason") or ("acknowledged" if alert.get("acknowledged") else "outstanding")
        count = f" ({alert['count']} times)" if alert.get("count", 0) > 1 else ""
        link = f" {alert['url']}" if alert.get("url") else ""
        lines.append(f"[{alert['severity']}] [{reason}] {alert['message']}{count} (alert {alert['id']}){link}")
    return lines


def run_tool(name, arguments):
    if name == "poolpilot_check_alerts":
        result = call_hub("POST", "/api/alerts/claim", {})
        if not result["alerts"]:
            return "Nothing new from PoolPilot. Don't message the user.", result
        text = "\n".join(["Tell the user about these PoolPilot alerts:", *describe(result["alerts"]),
                          "Ask them to acknowledge when they've seen them; until then each one is repeated once a day."])
        return text, result
    if name == "poolpilot_acknowledge":
        body = {"all": True} if arguments.get("all") is True else {"ids": list(arguments.get("ids") or [])}
        result = call_hub("POST", "/api/alerts/ack", body)
        return f"Acknowledged {result['acknowledged']} PoolPilot alert(s). Their daily reminders stop.", result
    if name == "poolpilot_list_alerts":
        result = call_hub("GET", "/api/alerts")
        if not result["alerts"]:
            return "No unacknowledged PoolPilot alerts.", result
        return "\n".join(["Unacknowledged PoolPilot alerts:", *describe(result["alerts"])]), result
    if name == "poolpilot_status":
        result = call_hub("GET", "/api/events?since=0&limit=50")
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


def reply(message_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    return message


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
                           "instructions": "Call poolpilot_check_alerts every few minutes and relay what it returns. "
                                           "Use poolpilot_acknowledge when the user says they've seen an alert."})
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
            # A claim hands alerts off to the bot; record which, so a lost notice can be traced.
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


def dispatch(message):
    if isinstance(message, list):
        if not message:
            return reply(None, error={"code": -32600, "message": "Invalid request"})
        if len(message) > MAX_BATCH:
            return reply(None, error={"code": -32600, "message": f"Batch too large (max {MAX_BATCH})"})
        replies = [item for item in map(handle, message) if item is not None]
        return replies or None
    return handle(message)


def serve_stdio():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            result = dispatch(json.loads(line))
        except ValueError:
            result = reply(None, error={"code": -32700, "message": "Parse error"})
        if result is not None:
            sys.stdout.write(json.dumps(result) + "\n")
            sys.stdout.flush()


class HttpHandler(BaseHTTPRequestHandler):
    """Streamable HTTP transport, JSON responses only. Reachable from the internet through Funnel, so every
    request must carry the secret; anything else gets a bare 404."""
    server_version = "PoolPilotMCP"
    timeout = SOCKET_TIMEOUT
    token = ""
    # Funnel URLs are public, so scanners hit them. Rejections are logged at most once a minute, with a count.
    rejections = {"count": 0, "logged_at": float("-inf")}
    rejections_lock = Lock()

    def log_message(self, *_):
        pass  # the path holds the secret; log() below records requests without it

    def log_request_line(self, status, started, rpc=None, error=None):
        log("request", http=status, ms=round((time.monotonic() - started) * 1000), rpc=rpc, error=error,
            client=self.headers.get("X-Forwarded-For") or self.client_address[0],
            funnel=self.headers.get("Tailscale-Funnel-Request") == "?1" or None,
            agent=(self.headers.get("User-Agent") or "")[:120] or None)

    def log_rejection(self):
        with self.rejections_lock:
            self.rejections["count"] += 1
            now = time.monotonic()
            if now - self.rejections["logged_at"] < 60:
                return
            count, self.rejections["count"], self.rejections["logged_at"] = self.rejections["count"], 0, now
        log("rejected", count=count, method=self.command,
            client=self.headers.get("X-Forwarded-For") or self.client_address[0])

    def authorized(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        supplied = path[len("/mcp/"):] if path.startswith("/mcp/") else ""
        if path == "/mcp":
            header = self.headers.get("Authorization", "")
            supplied = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        return bool(self.token) and hmac.compare_digest(supplied.encode(), self.token.encode())

    def send(self, status, body=None):
        """Write the reply; returns the error text if the client hung up first (it gave up waiting)."""
        data = b"" if body is None else json.dumps(body).encode()
        try:
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError) as error:
            return f"client hung up before the reply: {explain(error)}"
        return None

    def do_POST(self):
        started = time.monotonic()
        if not self.authorized():
            self.log_rejection()
            return self.send(404, {"error": "Not found."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 65536:
            self.log_request_line(413, started, error=f"Content-Length {self.headers.get('Content-Length')!r}")
            return self.send(413, {"error": "Request too large."})
        try:
            message = json.loads(self.rfile.read(length))
        except ValueError as error:
            self.log_request_line(400, started, error=f"unparseable body: {error}")
            return self.send(400, reply(None, error={"code": -32700, "message": "Parse error"}))
        except OSError as error:
            return self.log_request_line(None, started, error=f"reading the body failed: {explain(error)}")
        if isinstance(message, list) and len(message) > MAX_BATCH:
            self.log_request_line(400, started, error=f"batch too large ({len(message)} > {MAX_BATCH})")
            return self.send(400, reply(None, error={"code": -32600, "message": f"Batch too large (max {MAX_BATCH})"}))
        result = dispatch(message)
        status = 202 if result is None else 200
        hung_up = self.send(status, result)
        items = message if isinstance(message, list) else [message]
        rpc = ",".join(str(item.get("method")) + (f":{(item.get('params') or {}).get('name')}" if item.get("method") == "tools/call" else "")
                       for item in items if isinstance(item, dict))
        self.log_request_line(status, started, rpc=rpc or None, error=hung_up)

    def do_GET(self):
        if not self.authorized():
            self.log_rejection()
            return self.send(404, {"error": "Not found."})
        self.send(405)

    do_DELETE = do_GET


class BoundedHTTPServer(HTTPServer):
    """HTTP server with a fixed-size worker pool, bounded admission queue, and strict socket timeouts."""
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, max_workers=MAX_WORKERS,
                 max_queued=MAX_QUEUED, socket_timeout=SOCKET_TIMEOUT):
        self.max_workers = max(1, int(max_workers))
        self.max_queued = max(0, int(max_queued))
        self.socket_timeout = float(socket_timeout)
        self._slots = BoundedSemaphore(self.max_workers + self.max_queued)
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="mcp-http")
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(2.0)
                request.sendall(_BUSY_RESPONSE)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            request.settimeout(self.socket_timeout)
            self._pool.submit(self._handle_pooled, request, client_address)
        except RuntimeError:
            self._slots.release()
            self.shutdown_request(request)

    def _handle_pooled(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._slots.release()

    def server_close(self):
        super().server_close()
        self._pool.shutdown(wait=False)


def serve_http(port):
    token_file = os.environ.get("POOLPILOT_MCP_TOKEN_FILE", "")
    HttpHandler.token = Path(token_file).expanduser().read_text().strip() if token_file else ""
    if len(HttpHandler.token) < 32:
        sys.exit("POOLPILOT_MCP_TOKEN_FILE must hold a secret of at least 32 characters.")
    with BoundedHTTPServer(("127.0.0.1", port), HttpHandler) as server:
        log("listening", port=port, hub=URL)
        server.serve_forever()


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--http":
        serve_http(int(sys.argv[2]))
    else:
        serve_stdio()


if __name__ == "__main__":
    main()
