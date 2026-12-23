import contextlib
import gzip
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

from dashboard import BoundedHTTPServer, ClickHouse, Dashboard, Handler


def serve(case, app, default_headers, as_json=False, **server_kwargs):
    server = BoundedHTTPServer(("127.0.0.1", 0), type("TestHandler", (Handler,), {"app": app}), **server_kwargs)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    case.addCleanup(lambda: (server.shutdown(), server.server_close(), worker.join()))

    def request(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        case.addCleanup(conn.close)
        conn.request(method, path, body=json.dumps(body) if isinstance(body, dict) else body, headers={**default_headers, **(headers or {})})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, json.loads(data) if as_json else data

    return request


class DashboardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]})
        self.request = serve(self, self.app, {"Host": "hub.test", "Tailscale-User-Login": "owner@test",
                                              "Origin": "https://hub.test", "Content-Type": "application/json"})

    def test_safe_validation_errors_are_preserved_without_leaking_internal_details(self):
        path = "/api/accounts/" + "a" * 24 + "/reserve"
        self.app.reserve = lambda *_: (_ for _ in ()).throw(ValueError("reserve must be boolean"))
        status, data = self.request("POST", path, {"reserve": "yes"})
        self.assertTrue(status == 400 and "reserve" in json.loads(data)["error"].lower())
        self.app.reserve = lambda *_: (_ for _ in ()).throw(OSError("secret /private/config/key"))
        status, data = self.request("POST", path, {"reserve": True})
        self.assertTrue(status == 503 and "secret" not in data.decode())

    def test_alert_calls_are_logged_with_caller_status_timing_and_handoff(self):
        self.app.alerts = SimpleNamespace(claim=lambda: {"alerts": [{"id": "abc123", "reason": "new"}], "unacknowledged": 1},
                                          pending=lambda: (_ for _ in ()).throw(OSError("db locked")))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual([self.request("POST", "/api/alerts/claim", {})[0],
                              self.request("GET", "/api/alerts")[0], self.request("GET", "/app.js")[0]], [200, 503, 200])
        claim, listing = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertEqual((claim["event"], claim["path"], claim["status"], claim["caller"], claim["handed_off"],
                          type(claim["ms"]), listing["path"], listing["status"]),
                         ("alerts_api", "/api/alerts/claim", 200, "owner@test", ["abc123:new"], int, "/api/alerts", 503))

    def test_streaming_trace_handles_split_utf8_emoji_gzip_and_trace_limit(self):
        emoji_bytes = ("hello \"world\"\n" + "🔥🚀" * 1000 + "\nend").encode("utf-8")
        # Split directly inside a 4-byte UTF-8 emoji to verify incremental decoding across chunk boundaries.
        split_at = emoji_bytes.index("🔥".encode("utf-8")) + 2
        chunks = [emoji_bytes[:split_at], emoji_bytes[split_at:]]
        seen_limits = []

        app = object.__new__(Dashboard)
        app.__dict__.update(
            config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]},
            labels={}, lock=threading.Lock(), tailnet_lock=threading.Lock(),
            tailnet_checked=float("inf"), tailnet_names={},
            db=SimpleNamespace(rows=lambda sql, params=None: (seen_limits.append(params.get("limit")), [])[1]),
        )
        app.trace_meta = lambda ident: ({"trace_id": ident, "status": 200}, "2026-12-01 00:00:00.000")
        app._iter_trace_body_chunks = lambda ident, started_at=None: iter(chunks)

        headers = {"Host": "hub.test", "Tailscale-User-Login": "owner@test"}
        server = BoundedHTTPServer(("127.0.0.1", 0), type("StreamHandler", (Handler,), {"app": app}), max_workers=4)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), worker.join()))

        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        self.addCleanup(conn.close)
        # Keep-alive request 1: uncompressed streaming trace
        conn.request("GET", "/api/traces/" + "a" * 64, headers=headers)
        r1 = conn.getresponse()
        body1 = json.loads(r1.read())
        self.assertEqual((r1.status, body1["trace_id"], body1["trace"]), (200, "a" * 64, emoji_bytes.decode("utf-8")))

        # Keep-alive request 2 on SAME connection: gzip-encoded streaming trace
        conn.request("GET", "/api/traces/" + "a" * 64, headers={**headers, "Accept-Encoding": "gzip"})
        r2 = conn.getresponse()
        raw2 = r2.read()
        self.assertEqual(r2.getheader("Content-Encoding"), "gzip")
        self.assertEqual(json.loads(gzip.decompress(raw2))["trace"], emoji_bytes.decode("utf-8"))

        # Keep-alive request 3-5: /api/traces?limit=... respected & clamped, invalid rejected
        for query, expected_status in (("?limit=25", 200), ("?limit=999", 200), ("?limit=0", 200), ("?limit=bad", 400)):
            conn.request("GET", "/api/traces" + query, headers=headers)
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, expected_status)
        self.assertEqual(seen_limits, [25, 200, 1])

    def test_bounded_server_keeps_thread_count_bounded_under_concurrent_keepalive_connections(self):
        app = SimpleNamespace(config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]})
        server = BoundedHTTPServer(("127.0.0.1", 0), type("PoolHandler", (Handler,), {"app": app}), max_workers=4)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), worker.join()))

        before = threading.active_count()
        conns = []
        try:
            for _ in range(60):
                c = http.client.HTTPConnection(*server.server_address, timeout=3)
                conns.append(c)
                c.request("GET", "/health")
                resp = c.getresponse()
                self.assertEqual((resp.status, json.loads(resp.read())), (200, {"ok": True}))
            # All 60 keep-alive connections stay open while worker threads remain bounded by max_workers=4.
            self.assertLessEqual(threading.active_count() - before, 8)
        finally:
            for c in conns:
                c.close()

    def test_clickhouse_iter_rows_streams_chunked_keepalive_and_retries_memory_limit(self):
        state = {"hits": 0, "conns": set()}

        class FakeCH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_): pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                state["hits"] += 1
                state["conns"].add(self.client_address)
                if state["hits"] == 1:
                    err = b"Code: 241. MEMORY_LIMIT_EXCEEDED"
                    self.send_response(500)
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (b'{"n":1}\n{"n":', b'2}\n{"n":3}\n'):
                    self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")

        srv = HTTPServer(("127.0.0.1", 0), FakeCH)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join()))

        with tempfile.TemporaryDirectory() as tmp:
            pw = Path(tmp) / "pw"
            pw.write_text("secret\n")
            ch = ClickHouse({"url": f"http://127.0.0.1:{srv.server_address[1]}", "user": "u", "password_file": str(pw)})
            self.addCleanup(ch.close)
            self.assertEqual(list(ch.iter_rows("SELECT 1")), [{"n": 1}, {"n": 2}, {"n": 3}])
            self.assertEqual(ch.rows("SELECT 2"), [{"n": 1}, {"n": 2}, {"n": 3}])
            # Hit 1 errored (closed), hits 2 & 3 reused the same pooled keep-alive connection.
            self.assertEqual((state["hits"], len(state["conns"])), (3, 2))
