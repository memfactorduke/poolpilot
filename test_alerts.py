import asyncio
import contextlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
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
            # "Acknowledge everything" covers what was told, not a problem nobody has heard of yet.
            alerts.record({"events": [{**ev(9 * 86400), "message": "HTTP 500", "status": 500}], "cursor": 9 * 86400}, now=9 * 86400)
            alerts.acknowledge(everything=True, now=9 * 86400 + 1)
            self.assertEqual(reasons(9 * 86400 + 3600), [("request_error", "new")])

    def test_partial_indexes_lossless_retention_and_streaming(self):
        with tempfile.TemporaryDirectory() as d:
            alerts = Alerts(d)
            self.addCleanup(alerts.close)
            with alerts.connect() as db:
                indexes = {row["name"] for row in db.execute("PRAGMA index_list(alerts)")}
                self.assertTrue({"alerts_open", "alerts_unacked", "alerts_id"}.issubset(indexes))
                self.assertNotIn("alerts_closed_acked_sev_seen", indexes)
                self.assertEqual(db.execute("PRAGMA cache_size").fetchone()[0], -256)
                self.assertEqual(db.execute("PRAGMA journal_size_limit").fetchone()[0], 4194304)
            base = 10_000_000.0
            events = [{"id": f"t:{i}", "kind": "request_error", "severity": "error", "provider": "codex",
                       "account": f"A{i}", "model": "gpt-6", "status": 500, "recorded_at": base + i,
                       "message": f"err {i}"} for i in range(620)]
            alerts.record({"events": events, "cursor": base + 620}, now=base + 620)
            # Default pending() and iter_pending() never truncate at 500.
            self.assertEqual(len(alerts.pending()), 620)
            self.assertEqual(len(alerts.pending(limit=5)), 5)
            with alerts.iter_pending() as stream:
                self.assertEqual(sum(1 for _ in stream), 620)
            # Early stop on claim_stream() commits only the yielded batch, leaving later batches unclaimed.
            with alerts.claim_stream(now=base + 700, batch_size=10) as partial:
                first_item = next(partial)
                self.assertEqual(first_item["reason"], "new")
            # Remaining 610 alerts are still due and claimed losslessly with default limit=None.
            claimed = alerts.claim(now=base + 710)
            self.assertEqual((len(claimed["alerts"]), claimed["unacknowledged"]), (610, 620))
            # Closed alerts >30 days old are NEVER deleted automatically by record().
            with alerts.connect() as db:
                db.execute("UPDATE alerts SET open = 0, closed = 1, resolved_at = ? WHERE fingerprint = ?",
                           (base, "request_error:codex:A0:gpt-6:500"))
            alerts.record({"events": [], "cursor": base + 40 * 86400}, now=base + 40 * 86400)
            with alerts.connect() as db:
                remaining = {row["fingerprint"] for row in db.execute("SELECT fingerprint FROM alerts")}
            self.assertIn("request_error:codex:A0:gpt-6:500", remaining)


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

    def test_lossless_601_batch_inode_key_cache_and_async_server(self):
        # Zero artificial batch cap: 601-call batch succeeds in dispatch() and serve_stdio().
        batch_601 = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(601)]
        self.assertEqual(len(poolpilot_mcp.dispatch(batch_601)), 601)
        out_io = io.StringIO()
        poolpilot_mcp.serve_stdio(io.StringIO(json.dumps(batch_601) + "\n"), out_io)
        stdio_replies = json.loads(out_io.getvalue())
        self.assertEqual((len(stdio_replies), stdio_replies[0]["id"], stdio_replies[-1]["id"]), (601, 0, 600))
        self.assertGreaterEqual(poolpilot_mcp.IO_TIMEOUT, poolpilot_mcp.HUB_TIMEOUT + 10)

        # Key-file cache includes st_ino so same-size same-mtime atomic os.replace refreshes immediately.
        with tempfile.TemporaryDirectory() as d:
            key_path = Path(d) / "key.txt"
            key_path.write_text("secret-v1\n")
            st1 = key_path.stat()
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
                tmp_key = Path(d) / "key.tmp"
                tmp_key.write_text("secret-v2\n")  # exact same size as secret-v1\n
                os.utime(tmp_key, ns=(st1.st_atime_ns, st1.st_mtime_ns))
                os.replace(tmp_key, key_path)
                self.assertEqual(poolpilot_mcp.read_key_file(str(key_path)), "secret-v2")
                self.assertEqual(len(reads), 2)

        # Fake keep-alive chunked hub to verify AsyncHubClient reuse + chunked decoding.
        hub_state = {"hits": 0, "peers": set()}

        class FakeHub(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_): pass
            def do_GET(self):
                hub_state["hits"] += 1
                hub_state["peers"].add(self.client_address)
                body = json.dumps({"alerts": [], "unacknowledged": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                mid = len(body) // 2
                for part in (body[:mid], body[mid:]):
                    self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")

        hub_srv = HTTPServer(("127.0.0.1", 0), FakeHub)
        hub_thread = threading.Thread(target=hub_srv.serve_forever, daemon=True)
        hub_thread.start()
        self.addCleanup(lambda: (hub_srv.shutdown(), hub_srv.server_close(), hub_thread.join(timeout=3)))
        hub_url = f"http://127.0.0.1:{hub_srv.server_address[1]}"

        token = "k" * 40

        async def scenario():
            srv = poolpilot_mcp.AsyncMCPServer("127.0.0.1", 0, token=token, hub_url=hub_url)
            await srv.start()
            try:
                async def raw_post(payload_bytes):
                    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
                    try:
                        req = (
                            f"POST /mcp/{token} HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{srv.port}\r\n"
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: {len(payload_bytes)}\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii") + payload_bytes
                        writer.write(req)
                        await writer.drain()
                        status_line = await reader.readline()
                        hdrs = {}
                        while True:
                            line = await reader.readline()
                            if line in (b"\r\n", b"\n", b""):
                                break
                            k, v = line.decode("latin-1").split(":", 1)
                            hdrs[k.strip().lower()] = v.strip()
                        if "chunked" in hdrs.get("transfer-encoding", "").lower():
                            parts = []
                            while True:
                                sz = int((await reader.readline()).split(b";", 1)[0].strip(), 16)
                                if sz == 0:
                                    await reader.readline()
                                    break
                                parts.append(await reader.readexactly(sz))
                                await reader.readexactly(2)
                            body = b"".join(parts)
                        else:
                            cl = int(hdrs.get("content-length", "0"))
                            body = await reader.readexactly(cl) if cl else b""
                        return int(status_line.split()[1]), hdrs, body
                    finally:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except Exception:
                            pass

                # 1. 601-call batch streams chunked JSON array losslessly.
                status, hdrs, body = await raw_post(json.dumps(batch_601).encode("utf-8"))
                self.assertEqual(status, 200)
                self.assertEqual(hdrs.get("transfer-encoding"), "chunked")
                parsed = json.loads(body)
                self.assertEqual((len(parsed), parsed[0]["id"], parsed[-1]["id"]), (601, 0, 600))

                # 2. >96 concurrent requests (128 simultaneous) succeed with zero 503 cap.
                ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
                results = await asyncio.gather(*(raw_post(ping_bytes) for _ in range(128)))
                self.assertTrue(all(st == 200 for st, _, _ in results))

                # 3. AsyncHubClient decodes chunked hub responses and reuses keep-alive socket.
                call_bytes = json.dumps(
                    {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "poolpilot_list_alerts"}}
                ).encode("utf-8")
                st1, _, b1 = await raw_post(call_bytes)
                st2, _, b2 = await raw_post(call_bytes)
                self.assertEqual((st1, st2), (200, 200))
                self.assertFalse(json.loads(b1)["result"]["isError"])
                self.assertFalse(json.loads(b2)["result"]["isError"])
                self.assertEqual((hub_state["hits"], len(hub_state["peers"])), (2, 1))
            finally:
                await srv.stop()

        with contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(scenario())
