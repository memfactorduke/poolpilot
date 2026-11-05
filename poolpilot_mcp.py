#!/usr/bin/env python3
"""PoolPilot alerts as an MCP server. Standard library only.

  poolpilot_mcp.py                 stdio, for local MCP clients
  poolpilot_mcp.py --http PORT     Streamable HTTP on 127.0.0.1:PORT, for remote clients behind Tailscale Funnel

Environment:
  POOLPILOT_URL              dashboard URL, e.g. https://openclaws-mac-mini.tailc90c8f.ts.net:8319
  POOLPILOT_KEY_FILE         optional file holding the hub's events key; without it the Tailscale identity is used
  POOLPILOT_MCP_TOKEN_FILE   HTTP mode only: secret required as /mcp/<token> or "Authorization: Bearer <token>"

The hub decides what is due: each alert is returned once when it starts, then once a day until acknowledged.
"""
import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL = "2025-06-18"
URL = os.environ.get("POOLPILOT_URL", "https://openclaws-mac-mini.tailc90c8f.ts.net:8319").rstrip("/")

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


def call_hub(method, path, body=None):
    headers = {"Accept": "application/json", "Origin": URL}
    key_file = os.environ.get("POOLPILOT_KEY_FILE")
    if key_file:
        headers["Authorization"] = "Bearer " + Path(key_file).expanduser().read_text().strip()
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"PoolPilot hub answered HTTP {error.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError(f"Can't reach the PoolPilot hub at {URL}: {error}") from None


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
                          *(["Token burn (output tokens a day):", *burn] if burn else [])]), result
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
        try:
            text, data = run_tool(params.get("name"), params.get("arguments") or {})
            return reply(message_id, {"content": [{"type": "text", "text": text}], "structuredContent": data, "isError": False})
        except KeyError:
            return reply(message_id, error={"code": -32602, "message": f"Unknown tool: {params.get('name')}"})
        except (RuntimeError, OSError, ValueError) as error:
            return reply(message_id, {"content": [{"type": "text", "text": str(error)}], "isError": True})
    return reply(message_id, error={"code": -32601, "message": f"Method not found: {method}"})


def dispatch(message):
    if isinstance(message, list):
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
    token = ""

    def log_message(self, *_):
        pass  # the path holds the secret

    def authorized(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        supplied = path[len("/mcp/"):] if path.startswith("/mcp/") else ""
        if path == "/mcp":
            header = self.headers.get("Authorization", "")
            supplied = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        return bool(self.token) and hmac.compare_digest(supplied.encode(), self.token.encode())

    def send(self, status, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if not self.authorized():
            return self.send(404, {"error": "Not found."})
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 65536:
            return self.send(413, {"error": "Request too large."})
        try:
            result = dispatch(json.loads(self.rfile.read(length)))
        except ValueError:
            return self.send(400, reply(None, error={"code": -32700, "message": "Parse error"}))
        self.send(202 if result is None else 200, result)

    def do_GET(self):
        self.send(405 if self.authorized() else 404, {"error": "Not found."} if not self.authorized() else None)

    do_DELETE = do_GET


def serve_http(port):
    token_file = os.environ.get("POOLPILOT_MCP_TOKEN_FILE", "")
    HttpHandler.token = Path(token_file).expanduser().read_text().strip() if token_file else ""
    if len(HttpHandler.token) < 32:
        sys.exit("POOLPILOT_MCP_TOKEN_FILE must hold a secret of at least 32 characters.")
    with ThreadingHTTPServer(("127.0.0.1", port), HttpHandler) as server:
        server.serve_forever()


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--http":
        serve_http(int(sys.argv[2]))
    else:
        serve_stdio()


if __name__ == "__main__":
    main()
