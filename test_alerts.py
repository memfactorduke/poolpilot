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

    def test_recurrence_after_acknowledgement_is_told_again_at_most_daily(self):
        self.alerts.record(feed([error_event(100)], cursor=100), now=100)
        alert = self.alerts.claim(150)["alerts"][0]
        self.alerts.acknowledge([alert["id"]], now=160)
        self.alerts.record(feed([error_event(170)], cursor=170), now=170)
        self.assertEqual(self.reasons(180), [], "already told today")
        self.assertEqual(self.reasons(150 + DAY), [("request_error", "recurred")])

    def test_distinct_errors_are_separate_alerts(self):
        self.alerts.record(feed([error_event(100, 429), error_event(101, 500), error_event(102, 429, "Mark")]), now=110)
        self.assertEqual(len(self.alerts.claim(120)["alerts"]), 3)

    def test_version_refusals_group_by_model_and_client_not_by_trace(self):
        def refusal(recorded, client):
            return {"id": f"trace:{recorded}", "kind": "client_version_rejected", "severity": "error",
                    "provider": "claude", "account": "Main", "model": "claude-fable-5-2", "status": 400,
                    "client": client, "recorded_at": recorded, "message": "Anthropic refused claude-fable-5-2."}
        self.alerts.record(feed([refusal(100, "Claude Code on contabo"), refusal(101, "Claude Code on contabo"),
                                 refusal(102, "Claude Code on Studio")]), now=110)
        alerts = self.alerts.claim(120)["alerts"]
        self.assertEqual(sorted(alert["count"] for alert in alerts), [1, 2])
        self.assertEqual({alert["kind"] for alert in alerts}, {"client_version_rejected"})

    def test_standing_issue_reminds_daily_and_resolution_is_told_once(self):
        self.alerts.record(feed(issues=[SIGN_IN]), now=100)
        self.assertEqual(self.reasons(110), [], "a few minutes' grace for standing issues")
        self.assertEqual(self.reasons(800), [("sign_in_required", "new")])
        for hour in range(1, 30):
            self.alerts.record(feed(issues=[SIGN_IN]), now=110 + hour * 3600)
        self.assertEqual(self.reasons(700 + DAY), [])
        self.assertEqual(self.reasons(820 + DAY), [("sign_in_required", "reminder")])
        self.alerts.record(feed(), now=830 + DAY)
        self.assertEqual(self.reasons(840 + DAY), [("sign_in_required", "resolved")])
        self.assertEqual(self.reasons(150 + 3 * DAY), [])
        self.assertEqual(self.alerts.pending(), [])

    def test_acknowledged_standing_issue_stays_quiet_while_it_lasts(self):
        self.alerts.record(feed(issues=[SIGN_IN]), now=100)
        alert = self.alerts.claim(800)["alerts"][0]
        self.alerts.acknowledge([alert["id"]], now=120)
        for day in range(1, 4):
            self.alerts.record(feed(issues=[SIGN_IN]), now=100 + day * DAY)
            self.assertEqual(self.reasons(110 + day * DAY), [])
        self.alerts.record(feed(), now=100 + 5 * DAY)
        self.assertEqual(self.reasons(110 + 5 * DAY), [], "acknowledged, then cleared: done")
        self.alerts.record(feed(issues=[SIGN_IN]), now=100 + 6 * DAY)
        self.assertEqual(self.reasons(800 + 6 * DAY), [("sign_in_required", "new")], "coming back is news")

    def test_sign_in_events_do_not_duplicate_the_standing_issue(self):
        event = {"id": "auth:1", "kind": "sign_in_required", "severity": "warning", "provider": "codex",
                 "account": "FD_MF", "recorded_at": 100, "message": "FD_MF (Codex) needs to sign in again."}
        self.alerts.record(feed([event], issues=[SIGN_IN]), now=100)
        self.assertEqual(self.reasons(800), [("sign_in_required", "new")])

    def test_issue_that_clears_before_anyone_is_told_is_dropped(self):
        self.alerts.record(feed(issues=[SIGN_IN]), now=100)
        self.alerts.record(feed(), now=160)
        self.assertEqual(self.reasons(200), [])

    def test_issue_that_outlasted_its_grace_while_nobody_claimed_is_told_once_as_resolved(self):
        # Sign-in is a warning (600 s grace). It stood 82 minutes while the bot couldn't reach the hub.
        self.alerts.record(feed(issues=[SIGN_IN]), now=100)
        self.alerts.record(feed(), now=100 + 82 * 60)
        self.assertEqual(self.reasons(100 + 90 * 60), [("sign_in_required", "resolved")])
        self.assertEqual(self.reasons(100 + 91 * 60), [])
        self.assertEqual(self.alerts.pending(), [])

    def test_acknowledge_all_and_cursor(self):
        self.alerts.record(feed([error_event(100), error_event(101, 500)], cursor=101.5), now=110)
        self.alerts.claim(120)
        self.assertEqual(self.alerts.unacknowledged_count(), 2)
        self.assertEqual(self.alerts.acknowledge(everything=True, now=130), {"acknowledged": 2})
        self.assertEqual(self.alerts.unacknowledged_count(), 0)
        self.assertEqual(self.alerts.cursor(), 101.5)


class McpTest(unittest.TestCase):
    def test_stdio_handshake_and_tool_list(self):
        script = Path(__file__).resolve().parent / "poolpilot_mcp.py"
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
        ]
        output = subprocess.run([sys.executable, "-I", str(script)], input="\n".join(map(json.dumps, messages)) + "\n",
                                capture_output=True, text=True, timeout=20, env={"POOLPILOT_URL": "http://127.0.0.1:9"}).stdout
        replies = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "poolpilot")
        self.assertEqual({tool["name"] for tool in replies[1]["result"]["tools"]},
                         {"poolpilot_check_alerts", "poolpilot_acknowledge", "poolpilot_list_alerts", "poolpilot_status"})
        self.assertEqual(replies[2]["error"]["code"], -32602)

    def test_unreachable_hub_is_a_tool_error_that_keeps_the_underlying_error_and_timing(self):
        script = Path(__file__).resolve().parent / "poolpilot_mcp.py"
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "poolpilot_check_alerts", "arguments": {}}}
        run = subprocess.run([sys.executable, "-I", str(script)], input=json.dumps(message) + "\n",
                             capture_output=True, text=True, timeout=30, env={"POOLPILOT_URL": "http://127.0.0.1:9"})
        result = json.loads(run.stdout)["result"]
        self.assertTrue(result["isError"])
        self.assertRegex(result["content"][0]["text"],
                         r"Can't reach the PoolPilot hub at http://127.0.0.1:9 \(gave up after \d+\.\d\ds\): ConnectionRefusedError: ")
        hub, tool = [json.loads(line) for line in run.stderr.splitlines()]
        self.assertEqual((hub["event"], hub["method"], hub["path"]), ("hub", "POST", "/api/alerts/claim"))
        self.assertTrue(hub["error"].startswith("ConnectionRefusedError: ") and isinstance(hub["ms"], int))
        self.assertNotIn("status", hub)
        self.assertEqual((tool["event"], tool["name"], tool["ok"]), ("tool", "poolpilot_check_alerts", False))

    def test_hub_http_errors_keep_status_and_timing(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Down(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(502)
                self.send_header("Content-Length", "11")
                self.end_headers()
                self.wfile.write(b"Bad Gateway")

            def log_message(self, *_):
                pass

        hub = HTTPServer(("127.0.0.1", 0), Down)
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        self.addCleanup(hub.server_close)
        self.addCleanup(hub.shutdown)
        script = Path(__file__).resolve().parent / "poolpilot_mcp.py"
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "poolpilot_check_alerts", "arguments": {}}}
        run = subprocess.run([sys.executable, "-I", str(script)], input=json.dumps(message) + "\n", capture_output=True,
                             text=True, timeout=30, env={"POOLPILOT_URL": f"http://127.0.0.1:{hub.server_port}"})
        self.assertRegex(json.loads(run.stdout)["result"]["content"][0]["text"],
                         r"^PoolPilot hub answered HTTP 502 after \d+\.\d\ds: Bad Gateway$")
        line = json.loads(run.stderr.splitlines()[0])
        self.assertEqual((line["status"], line["error"]), (502, "Bad Gateway"))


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
