import http.client
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from alerts import Alerts


class AlertsTest(unittest.TestCase):
    def test_identical_errors_collapse_and_are_told_once_then_daily_until_acknowledged(self):
        ev = lambda t: {"id": f"trace:{t}", "kind": "request_error", "severity": "error", "provider": "codex",
                        "account": "IB-AI", "model": "gpt-6.1-sol", "status": 429, "recorded_at": t, "message": "HTTP 429"}
        with tempfile.TemporaryDirectory() as d:
            alerts = Alerts(d)
            reasons = lambda now: [(a["kind"], a["reason"]) for a in alerts.claim(now)["alerts"]]
            alerts.record({"events": [ev(120), ev(110), ev(100)], "cursor": 120}, now=130)
            first = alerts.claim(200)["alerts"]
            self.assertEqual(([(a["reason"], a["count"]) for a in first], reasons(300)), ([("new", 3)], []))
            alerts.record({"events": [ev(400)], "cursor": 400}, now=410)
            self.assertEqual((reasons(500), reasons(200 + 86400), reasons(300 + 86400)), ([], [("request_error", "reminder")], []))
            alerts.acknowledge([first[0]["id"]], now=400 + 86400)
            self.assertEqual((reasons(200 + 3 * 86400), alerts.pending()), ([], []))


class McpHttpTest(unittest.TestCase):
    def test_http_transport_requires_the_secret(self):
        token = "t" * 40
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token_file, log_path = Path(tmp.name) / "token", Path(tmp.name) / "mcp.log"
        token_file.write_text(token)
        log_file = open(log_path, "w")
        self.addCleanup(log_file.close)
        server = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve().parent / "poolpilot_mcp.py"), "--http", str(port)],
                                  stderr=log_file, env={"POOLPILOT_URL": "http://127.0.0.1:9", "POOLPILOT_MCP_TOKEN_FILE": str(token_file)})
        self.addCleanup(lambda: (server.terminate(), server.wait()))

        def post(path, body, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json", **(headers or {})})
            resp = conn.getresponse()
            return resp.status, resp.read()

        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        for _ in range(50):
            try:
                status, body = post(f"/mcp/{token}", init)
                break
            except OSError:
                time.sleep(0.1)
        self.assertEqual((status, json.loads(body)["result"]["serverInfo"]["name"]), (200, "poolpilot"))
        self.assertEqual([
            post("/mcp", {"id": 2, "method": "tools/list"}, {"Authorization": f"Bearer {token}"})[0],
            post(f"/mcp/{token}", {"method": "notifications/initialized"})[0],
            *[post(p, init)[0] for p in ("/mcp/wrong", "/mcp", "/")],
            post(f"/mcp/{token}", {"id": 3, "method": "tools/call", "params": {"name": "poolpilot_list_alerts"}},
                 {"X-Forwarded-For": "203.0.113.7", "Tailscale-Funnel-Request": "?1"})[0],
        ], [200, 202, 404, 404, 404, 200])
        raw = log_path.read_text()
        self.assertNotIn(token, raw)
        lines = [json.loads(line) for line in raw.splitlines()]
        reqs = [(l["http"], l["rpc"], l.get("client"), l.get("funnel")) for l in lines if l["event"] == "request"]
        hub = next(line for line in lines if line["event"] == "hub")
        self.assertEqual(([r[:2] for r in reqs], reqs[-1][2:], hub["path"], hub["error"].split(":")[0],
                          [l["count"] for l in lines if l["event"] == "rejected"]),
                         ([(200, "initialize"), (200, "tools/list"), (202, "notifications/initialized"),
                           (200, "tools/call:poolpilot_list_alerts")], ("203.0.113.7", True),
                          "/api/alerts", "ConnectionRefusedError", [1]))
