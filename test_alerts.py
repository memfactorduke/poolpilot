import http.client
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from alerts import Alerts
import poolpilot_mcp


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

    def test_indexes_limits_and_closed_retention_pruning(self):
        with tempfile.TemporaryDirectory() as d:
            alerts = Alerts(d)
            self.addCleanup(alerts.close)
            with alerts.connect() as db:
                indexes = {row["name"] for row in db.execute("PRAGMA index_list(alerts)")}
                self.assertTrue({"alerts_closed_acked_sev_seen", "alerts_id"}.issubset(indexes))
                self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
                self.assertEqual(db.execute("PRAGMA journal_size_limit").fetchone()[0], 4194304)
            base = 10_000_000.0
            events = [{"id": f"t:{i}", "kind": "request_error", "severity": "error", "provider": "codex",
                       "account": f"A{i}", "model": "gpt-6", "status": 500, "recorded_at": base + i,
                       "message": f"err {i}"} for i in range(15)]
            alerts.record({"events": events, "cursor": base + 15}, now=base + 15)
            self.assertEqual(len(alerts.pending(limit=5)), 5)
            claimed = alerts.claim(now=base + 20, limit=4)
            self.assertEqual((len(claimed["alerts"]), claimed["unacknowledged"]), (4, 4))
            # Close one alert and verify pruning drops only closed alerts older than 30 days.
            with alerts.connect() as db:
                db.execute("UPDATE alerts SET open = 0, closed = 1, resolved_at = ? WHERE fingerprint = ?",
                           (base, "request_error:codex:A0:gpt-6:500"))
                db.execute("UPDATE alerts SET open = 0, closed = 1, resolved_at = ? WHERE fingerprint = ?",
                           (base + 25 * 86400, "request_error:codex:A1:gpt-6:500"))
            self.assertEqual(alerts.prune(now=base + 31 * 86400), 1)
            with alerts.connect() as db:
                remaining = {row["fingerprint"] for row in db.execute("SELECT fingerprint FROM alerts")}
            self.assertNotIn("request_error:codex:A0:gpt-6:500", remaining)
            self.assertIn("request_error:codex:A1:gpt-6:500", remaining)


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

    def test_batch_cap_key_cache_and_bounded_server(self):
        # Batch limit rejects > MAX_BATCH calls in dispatch() and over HTTP without amplification.
        ok_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(poolpilot_mcp.MAX_BATCH)]
        self.assertEqual(len(poolpilot_mcp.dispatch(ok_batch)), poolpilot_mcp.MAX_BATCH)
        oversized = [{"jsonrpc": "2.0", "id": i, "method": "tools/list"} for i in range(poolpilot_mcp.MAX_BATCH + 1)]
        rejected = poolpilot_mcp.dispatch(oversized)
        self.assertEqual(rejected["error"]["code"], -32600)

        # Key-file reads are cached by (mtime_ns, size) and refresh on modification.
        with tempfile.TemporaryDirectory() as d:
            key_path = Path(d) / "key.txt"
            key_path.write_text("secret-v1\n")
            poolpilot_mcp._key_cache = None
            real_read = Path.read_text
            reads = []
            def counting_read(self_path, *args, **kwargs):
                reads.append(str(self_path))
                return real_read(self_path, *args, **kwargs)
            with patch.object(Path, "read_text", counting_read):
                self.assertEqual(poolpilot_mcp.read_key_file(str(key_path)), "secret-v1")
                self.assertEqual(poolpilot_mcp.read_key_file(str(key_path)), "secret-v1")
                self.assertEqual(len(reads), 1)
                key_path.write_text("secret-v2-longer\n")
                self.assertEqual(poolpilot_mcp.read_key_file(str(key_path)), "secret-v2-longer")
                self.assertEqual(len(reads), 2)

        # BoundedHTTPServer rejects oversized batch with HTTP 400 and enforces concurrency cap + timeout.
        token = "k" * 40
        old_token = poolpilot_mcp.HttpHandler.token
        poolpilot_mcp.HttpHandler.token = token
        self.addCleanup(setattr, poolpilot_mcp.HttpHandler, "token", old_token)
        server = poolpilot_mcp.BoundedHTTPServer(("127.0.0.1", 0), poolpilot_mcp.HttpHandler,
                                                 max_workers=2, max_queued=1, socket_timeout=2.0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=3)))

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", f"/mcp/{token}", json.dumps(oversized), {"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = json.loads(resp.read())
        self.assertEqual((resp.status, body["error"]["code"]), (400, -32600))

        # When admission slots are full, new connections receive 503 instead of spawning unbounded threads.
        total_slots = server.max_workers + server.max_queued
        acquired = 0
        try:
            for _ in range(total_slots):
                self.assertTrue(server._slots.acquire(timeout=2.0))
                acquired += 1
            payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
            raw_req = (
                f"POST /mcp/{token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode() + payload
            with socket.create_connection(("127.0.0.1", port), timeout=5) as busy_sock:
                try:
                    busy_sock.sendall(raw_req)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # overloaded server rejects and closes immediately on accept
                chunks = []
                while True:
                    try:
                        chunk = busy_sock.recv(4096)
                    except ConnectionResetError:
                        break
                    if not chunk:
                        break
                    chunks.append(chunk)
            head, _, resp_body = b"".join(chunks).partition(b"\r\n\r\n")
            self.assertTrue(head.startswith(b"HTTP/1.1 503 "), head)
            self.assertEqual(json.loads(resp_body), {"error": "Server busy."})
        finally:
            for _ in range(acquired):
                server._slots.release()
