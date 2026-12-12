import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alerts import Alerts

DAY = 86400


def error_event(recorded, status=429, account="IB-AI"):
    return {"id": f"trace:{recorded}", "kind": "request_error", "severity": "error", "provider": "codex",
            "account": account, "model": "gpt-6.1-sol", "status": status, "recorded_at": recorded,
            "message": f"gpt-6.1-sol failed with HTTP {status} on {account}.", "url": "https://hub/#traces/x"}


def feed(events=(), issues=(), cursor=0):
    return {"events": list(reversed(events)), "open_issues": list(issues), "cursor": cursor}


SIGN_IN = {"kind": "sign_in_required", "severity": "warning", "provider": "codex", "account": "FD_MF",
           "message": "FD_MF (Codex) needs to sign in again."}


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.alerts = Alerts(self.directory.name)

    def reasons(self, now):
        return [(alert["kind"], alert["reason"]) for alert in self.alerts.claim(now)["alerts"]]

    def test_identical_errors_collapse_and_are_told_once_then_daily_until_acknowledged(self):
        self.alerts.record(feed([error_event(100), error_event(110), error_event(120)], cursor=120), now=130)
        first = self.alerts.claim(200)["alerts"]
        self.assertEqual([(alert["reason"], alert["count"]) for alert in first], [("new", 3)])
        self.assertEqual(self.reasons(300), [])
        self.alerts.record(feed([error_event(400)], cursor=400), now=410)
        self.assertEqual(self.reasons(500), [], "more of the same error inside a day stays quiet")
        self.assertEqual(self.reasons(200 + DAY), [("request_error", "reminder")])
        self.assertEqual(self.reasons(300 + DAY), [])
        self.alerts.acknowledge([first[0]["id"]], now=400 + DAY)
        self.assertEqual(self.reasons(200 + 3 * DAY), [], "acknowledged and not seen again")
        self.assertEqual(self.alerts.pending(), [])


class McpHttpTest(unittest.TestCase):
    def test_http_transport_requires_the_secret(self):
        import socket
        import time
        import urllib.error
        import urllib.request
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        token = "t" * 40
        token_file = Path(directory.name) / "token"
        token_file.write_text(token)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        script = Path(__file__).resolve().parent / "poolpilot_mcp.py"
        log_path = Path(directory.name) / "mcp.log"
        log_file = open(log_path, "w")
        self.addCleanup(log_file.close)
        server = subprocess.Popen([sys.executable, "-I", str(script), "--http", str(port)], stderr=log_file,
                                  env={"POOLPILOT_URL": "http://127.0.0.1:9", "POOLPILOT_MCP_TOKEN_FILE": str(token_file)})
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)

        def post(path, body, headers=None):
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                return error.code, error.read()

        initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        for _ in range(50):
            try:
                status, body = post(f"/mcp/{token}", initialize)
                break
            except OSError:
                time.sleep(0.1)
        self.assertEqual((status, json.loads(body)["result"]["serverInfo"]["name"]), (200, "poolpilot"))
        self.assertEqual(post("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                              {"Authorization": f"Bearer {token}"})[0], 200)
        self.assertEqual(post(f"/mcp/{token}", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(post("/mcp/wrong", initialize)[0], 404)
        self.assertEqual(post("/mcp", initialize)[0], 404)
        self.assertEqual(post("/", initialize)[0], 404)
        self.assertEqual(post(f"/mcp/{token}", {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                                "params": {"name": "poolpilot_list_alerts", "arguments": {}}},
                              {"X-Forwarded-For": "203.0.113.7", "Tailscale-Funnel-Request": "?1"})[0], 200)

        lines = [json.loads(line) for line in log_path.read_text().splitlines()]
        self.assertNotIn(token, log_path.read_text())
        requests = [line for line in lines if line["event"] == "request"]
        self.assertEqual([(line["http"], line["rpc"]) for line in requests],
                         [(200, "initialize"), (200, "tools/list"), (202, "notifications/initialized"),
                          (200, "tools/call:poolpilot_list_alerts")])
        self.assertEqual((requests[-1]["client"], requests[-1]["funnel"]), ("203.0.113.7", True))
        hub = next(line for line in lines if line["event"] == "hub")
        self.assertEqual((hub["path"], hub["error"].split(":")[0]), ("/api/alerts", "ConnectionRefusedError"))
        # Three wrong-secret requests inside a minute make one log line.
        self.assertEqual([line["count"] for line in lines if line["event"] == "rejected"], [1])


if __name__ == "__main__":
    unittest.main()
