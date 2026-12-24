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
        seen_sql = []

        app = object.__new__(Dashboard)
        app.__dict__.update(
            config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]},
            labels={}, lock=threading.Lock(), tailnet_lock=threading.Lock(),
            tailnet_checked=float("inf"), tailnet_names={},
            db=SimpleNamespace(rows=lambda sql, params=None: (
                seen_sql.append(sql), seen_limits.append(params.get("limit")),
                [{"trace_id": "a" * 64, "started_at": "2026-12-01 00:00:00.000", "method": "POST",
                  "path": "/v1/responses", "status": 200, "model": "gpt-6.3-astra", "provider": "codex",
                  "requested_tier": "", "effective_tier": "", "response_tier": "", "account": "",
                  "downstream_transport": "http", "upstream_transport": "http", "size_bytes": 10,
                  "client_ip": "", "user_agent": ""}] if params.get("limit") == 25 else [],
            )[2]),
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

        # Keep-alive requests 3-7: /api/traces streams chunked JSON, empty limit=50, no 200 cap, invalid rejected
        for query, expected_status in (("?limit=25", 200), ("?limit=999", 200), ("?limit=", 200), ("?limit=0", 200), ("?limit=bad", 400)):
            conn.request("GET", "/api/traces" + query, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, expected_status)
            if query == "?limit=25":
                self.assertEqual(resp.getheader("Transfer-Encoding"), "chunked")
                self.assertEqual(len(json.loads(body)), 1)
        self.assertEqual(seen_limits, [25, 999, 50, 1])
        self.assertIn("FROM trace_metadata FINAL", seen_sql[0])
        self.assertIn("optimize_read_in_order = 1", seen_sql[0])
        self.assertNotIn("SELECT DISTINCT", seen_sql[0])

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

    def test_event_loop_fast_path_survives_saturated_stream_pool_and_reflects_post_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "k"
            key.write_text("secret-key\n")
            policy_file = root / "tier-policy.json"
            policy_file.write_text(json.dumps({"ultrafast_auth_ids": ["a.json"], "ultrafast_fallback": True}))

            app = Dashboard({
                "proxy": {"client_key_file": key, "management_key_file": key},
                "clickhouse": {"url": "http://127.0.0.1:18123", "user": "u", "password_file": key},
                "state_dir": root / "state",
                "logs_dir": root / "logs",
                "public_url": "https://hub.test",
                "inference_url": "http://hub.test:8317",
                "allowed_tailscale_users": ["owner@test"],
                "usage_source_key_file": str(key),
                "tier_policy_path": str(policy_file),
            })
            app.proxy.configuration = lambda: ({"oauth": {"excluded-models": {}}}, "rev-1")
            app.proxy.get_models = lambda provider, version="0.177.4": [{"slug": "gpt-6.3-astra", "service_tiers": []}]
            app.db = SimpleNamespace(rows=lambda sql, params=None: [])
            app.request_fidelity = lambda force=False: None
            app.snapshot = {
                "accounts": [{"id": "a" * 24, "label": "Main", "provider": "codex", "enabled": True,
                              "available": True, "models": ["gpt-6.3-astra"]}],
                "models": {"codex": [{"id": "gpt-6.3-astra"}]},
                "proxy_ok": True,
                "updated_at": 1700000000,
            }
            app.auth_history._version = 1
            app.ingest_ok = True
            app.last_ingest_success = float("inf")

            started = threading.Event()
            release = threading.Event()
            blocked_count = [0]
            count_lock = threading.Lock()

            def slow_chunks(ident, started_at=None):
                with count_lock:
                    blocked_count[0] += 1
                    if blocked_count[0] >= 2:
                        started.set()
                release.wait(timeout=5)
                yield b"slow-trace-body"

            app.trace_meta = lambda ident: ({"trace_id": ident, "status": 200}, "2026-12-01 00:00:00.000")
            app._iter_trace_body_chunks = slow_chunks

            server = BoundedHTTPServer(
                ("127.0.0.1", 0),
                type("FastHandler", (Handler,), {"app": app}),
                max_workers=2,
                stream_workers=2,
            )
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(lambda: (release.set(), server.shutdown(), server.server_close(), worker.join()))

            headers = {"Host": "hub.test", "Tailscale-User-Login": "owner@test",
                       "Origin": "https://hub.test", "Content-Type": "application/json"}

            def req(method, path, body=None, extra_headers=None):
                c = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    c.request(method, path, body=json.dumps(body) if isinstance(body, dict) else body,
                              headers={**headers, **(extra_headers or {})})
                    r = c.getresponse()
                    return r.status, json.loads(r.read())
                finally:
                    c.close()

            # Warm caches first (populates status, codex/models, events, routing, static asset).
            self.assertEqual(req("GET", "/api/status")[0], 200)
            self.assertEqual(req("GET", "/codex/models?client_version=0.177.4",
                                 extra_headers={"Authorization": "Bearer secret-key"})[0], 200)
            self.assertEqual(req("GET", "/api/events?since=0")[0], 200)
            self.assertEqual(req("GET", "/api/routing?window=1h")[0], 200)
            c_asset = http.client.HTTPConnection(*server.server_address, timeout=3)
            c_asset.request("GET", "/app.js", headers=headers)
            r_asset = c_asset.getresponse()
            r_asset.read()
            c_asset.close()
            self.assertEqual(r_asset.status, 200)
            # Saturate ALL 2 stream_workers with blocked trace downloads.
            slow_results = []
            def download_slow():
                slow_results.append(req("GET", "/api/traces/" + "b" * 64)[0])
            threads = [threading.Thread(target=download_slow) for _ in range(2)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(timeout=3))

            # While every stream worker is saturated, event-loop fast path serves all cached routes with 0 pool hops.
            pool_before = server._pool_dispatches
            fast_before = server._fast_hits
            self.assertEqual(req("GET", "/health"), (200, {"ok": True}))
            st_code, st_body = req("GET", "/api/status")
            self.assertEqual((st_code, st_body["display"]["show_fable"], st_body["speed_policy"]["ultrafast_fallback"]),
                             (200, True, True))
            self.assertEqual(req("GET", "/codex/models?client_version=0.177.4",
                                 extra_headers={"Authorization": "Bearer secret-key"})[0], 200)
            self.assertEqual(req("GET", "/api/events?since=0")[0], 200)
            self.assertEqual(req("GET", "/api/routing?window=1h")[0], 200)
            self.assertEqual(req("GET", "/t3/v0/management/auth-files",
                                 extra_headers={"Authorization": "Bearer secret-key"})[0], 200)
            c_asset2 = http.client.HTTPConnection(*server.server_address, timeout=3)
            c_asset2.request("GET", "/app.js", headers=headers)
            r_asset2 = c_asset2.getresponse()
            r_asset2.read()
            c_asset2.close()
            self.assertEqual(r_asset2.status, 200)
            self.assertEqual(server._pool_dispatches, pool_before)
            self.assertGreaterEqual(server._fast_hits - fast_before, 7)

            # POST mutations immediately invalidate cached reads with zero staleness.
            self.assertEqual(req("POST", "/api/display", {"show_fable": False}), (200, {"show_fable": False}))
            self.assertEqual(req("GET", "/api/status")[1]["display"]["show_fable"], False)
            self.assertEqual(req("POST", "/api/speed-policy", {"ultrafast_fallback": False})[0], 200)
            self.assertEqual(req("GET", "/api/status")[1]["speed_policy"]["ultrafast_fallback"], False)
            # AuthHistory._version mutation also immediately invalidates cached status and events.
            app.auth_history._version = 2
            pool_pre_auth = server._pool_dispatches
            self.assertEqual(req("GET", "/api/status")[0], 200)
            self.assertEqual(req("GET", "/api/events?since=0")[0], 200)
            self.assertEqual(server._pool_dispatches, pool_pre_auth + 2)

            release.set()
            for t in threads:
                t.join(timeout=3)
            self.assertEqual(slow_results, [200, 200])

    def test_bounded_server_returns_503_with_retry_after_at_connection_limit(self):
        app = SimpleNamespace(config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]})
        server = BoundedHTTPServer(("127.0.0.1", 0), type("CapHandler", (Handler,), {"app": app}),
                                   max_workers=2, max_connections=2)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), worker.join()))

        held = []
        try:
            for _ in range(2):
                c = http.client.HTTPConnection(*server.server_address, timeout=3)
                held.append(c)
                c.request("GET", "/health")
                self.assertEqual(c.getresponse().status, 200)
                c.sock.settimeout(3)
            # Third concurrent connection hits max_connections -> HTTP 503 with Retry-After, not silent drop.
            c3 = http.client.HTTPConnection(*server.server_address, timeout=3)
            self.addCleanup(c3.close)
            c3.request("GET", "/health")
            r3 = c3.getresponse()
            body3 = json.loads(r3.read())
            self.assertEqual((r3.status, r3.getheader("Retry-After")), (503, "2"))
            self.assertIn("busy", body3["error"].lower())
        finally:
            for c in held:
                c.close()

    def test_alerts_and_claim_stream_losslessly_past_500_rows(self):
        total = 605

        class FakeClaimStream:
            def __init__(self):
                self.generated_at = 1700000123.5
                self.unacknowledged = 0
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def __iter__(self):
                for i in range(total):
                    yield {"id": f"id{i:04d}", "reason": "new", "kind": "request_error", "severity": "error", "message": f"m{i}"}
                self.unacknowledged = total

        class FakePendingStream:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def __iter__(self):
                for i in range(total):
                    yield {"id": f"id{i:04d}", "kind": "request_error", "severity": "error", "message": f"m{i}"}

        self.app.alerts = SimpleNamespace(
            iter_pending=lambda: FakePendingStream(),
            unacknowledged_count=lambda: total,
            claim_stream=lambda: FakeClaimStream(),
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status, raw = self.request("GET", "/api/alerts")
            c_status, c_raw = self.request("POST", "/api/alerts/claim", {})
            # Wait for the worker thread's post-response alerts_api audit log line to flush.
            for _ in range(50):
                if len(stderr.getvalue().splitlines()) >= 2:
                    break
                threading.Event().wait(0.01)
        body = json.loads(raw)
        self.assertEqual((status, len(body["alerts"]), body["unacknowledged"]), (200, total, total))
        c_body = json.loads(c_raw)
        self.assertEqual((c_status, c_body["generated_at"], len(c_body["alerts"]), c_body["unacknowledged"]),
                         (200, 1700000123.5, total, total))
        log = json.loads(stderr.getvalue().splitlines()[-1])
        self.assertEqual((log["status"], len(log["handed_off"])), (200, total))

    def test_clickhouse_query_retries_memory_limit_and_discards_closed_idle_socket(self):
        import socket
        from http.server import ThreadingHTTPServer

        attempts = {"count": 0}
        server_sockets = []

        class FakeCH(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args): pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                attempts["count"] += 1
                if attempts["count"] == 1:
                    body = b"ok\n"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    server_sockets.append(self.connection)
                    return
                if attempts["count"] == 2:
                    body = b"Code: 241. DB::Exception: (MEMORY_LIMIT_EXCEEDED)"
                    self.send_response(500)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"inserted\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCH)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pw = Path(tmp) / "pw"
                pw.write_text("secret\n")
                ch = ClickHouse({
                    "url": f"http://127.0.0.1:{srv.server_address[1]}",
                    "user": "poolpilot_traces",
                    "password_file": str(pw),
                })
                try:
                    self.assertEqual(ch.query("SELECT 1"), b"ok\n")
                    self.assertEqual(len(ch._pool), 1)
                    # Close the server side of the idle keep-alive socket; _acquire must discard it.
                    for s in server_sockets:
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        s.close()
                    threading.Event().wait(0.05)
                    # Next query gets transient HTTP 500 MEMORY_LIMIT_EXCEEDED then succeeds on retry.
                    self.assertEqual(ch.query("INSERT INTO trace_chunk_data FORMAT TabSeparated", data=b"1\ta\n"), b"inserted\n")
                    self.assertEqual(attempts["count"], 3)
                finally:
                    ch.close()
        finally:
            srv.shutdown()
            srv.server_close()
