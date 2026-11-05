import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from traces import COLUMNS, _row, ingest_logs, init_schema


SSE = b"""=== REQUEST INFO ===
PoolPilot Trace: atomic-v1
Version: 8.0.53
URL: /v1/responses?api_key=secret-url&client_version=0.166.0
Method: POST
Downstream Transport: http
Upstream Transport: http
Timestamp: 2026-11-04T00:01:02.123456789-05:00


=== HEADERS ===
Authorization: Bearer secret-client
Cookie: secret-cookie
X-Request-ID: test-request
User-Agent: codex-tui/0.154.0 (Mac OS 26.5.2; arm64)
X-Forwarded-For: 100.77.42.88, 127.0.0.1

=== REQUEST BODY ===
{"model":"gpt-test","service_tier":"ultrafast","input":"literal secret-shaped body text"}


=== API REQUEST 1 ===
Timestamp: 2026-11-04T00:01:03-05:00
Upstream URL: https://example.invalid/private
Auth: provider=codex, auth_id=seat-id, type=api_key value=secret-account

Headers:
Proxy-Authorization: Basic secret-upstream

Body:
{"model":"gpt-test","service_tier":"ultrafast"}

=== API RESPONSE 1 ===
Status: 200
Headers:
Set-Cookie: secret-upstream-cookie

Body:
data: {"type":"response.completed","response":{"service_tier":"ultrafast"}}


=== RESPONSE ===
Status: 200
Set-Cookie: secret-downstream-cookie
Content-Type: text/event-stream

data: {"type":"response.completed","response":{"model":"gpt-test","service_tier":"ultrafast"}}

data: [DONE]

"""

WS = b"""=== REQUEST INFO ===
PoolPilot Trace: atomic-v1
Version: 8.0.53
URL: /v1/responses
Method: GET
Downstream Transport: websocket
Upstream Transport: websocket
Timestamp: 2026-11-04T05:01:02Z


=== HEADERS ===
Upgrade: websocket


=== WEBSOCKET TIMELINE ===
Event: websocket.request
{"type":"response.create","model":"gpt-test","service_tier":"ultrafast"}
Event: websocket.response
{"type":"response.completed","response":{"service_tier":"ultrafast"}}


=== API WEBSOCKET TIMELINE ===
Event: api.websocket.request
Auth: provider=codex, auth_id=seat-id, type=oauth
Headers:
Cookie: secret-websocket-cookie

Body:
{"type":"response.create","model":"gpt-test","service_tier":"ultrafast"}

"""


class RecordingDB:
    def __init__(self):
        self.calls = []
        self.fail = False

    def query(self, sql, params=None, data=None):
        if self.fail:
            raise ConnectionError("ClickHouse offline")
        self.calls.append((sql, params, data))


class TracesTest(unittest.TestCase):
    def test_sse_complete_and_transport_secrets_redacted(self):
        row = _row("v1-responses-2026-11-04T000102-qwe.log", SSE, 0)
        self.assertEqual(row["started_at"], "2026-11-04 05:01:02.123")
        self.assertEqual(row["request_id"], "test-request")
        self.assertEqual(row["path"], "/v1/responses")
        self.assertEqual(row["status"], 200)
        self.assertEqual(row["model"], "gpt-test")
        self.assertEqual(row["provider"], "codex")
        self.assertEqual(row["account"], "seat-id")
        self.assertEqual(row["client_ip"], "100.77.42.88")
        self.assertEqual(row["user_agent"], "codex-tui/0.154.0 (Mac OS 26.5.2; arm64)")
        for field in ("requested_tier", "effective_tier", "response_tier"):
            self.assertEqual(row[field], "ultrafast")
        for value in (
            b"secret-url", b"secret-client", b"secret-cookie", b"secret-upstream",
            b"secret-upstream-cookie", b"secret-downstream-cookie", b"secret-account",
        ):
            self.assertNotIn(value, row["trace"])
        self.assertIn(b"client_version=0.166.0", row["trace"])
        self.assertIn(b"literal secret-shaped body text", row["trace"])
        self.assertTrue(row["trace"].endswith(b"data: [DONE]\n\n"))

    def test_websocket_direction_and_tiers(self):
        row = _row("v1-responses-2026-11-04T000102-ws.log", WS, 0)
        self.assertEqual(row["status"], 101)
        self.assertEqual(row["requested_tier"], "ultrafast")
        self.assertEqual(row["effective_tier"], "ultrafast")
        self.assertEqual(row["response_tier"], "ultrafast")
        self.assertEqual(row["downstream_transport"], "websocket")
        self.assertEqual((row["client_ip"], row["user_agent"]), ("", ""))
        self.assertIn(b"Event: websocket.response", row["trace"])
        self.assertNotIn(b"secret-websocket-cookie", row["trace"])

    def test_legacy_temp_and_symlink_are_excluded_and_insert_retry_is_safe(self):
        with tempfile.TemporaryDirectory() as root:
            logs = Path(root) / "logs"
            state = Path(root) / "state"
            logs.mkdir()
            (logs / "before-patch.log").write_bytes(SSE.replace(b"PoolPilot Trace: atomic-v1\n", b""))
            (logs / "being-written.tmp").write_bytes(SSE)
            (logs / "symlink.log").symlink_to(logs / "being-written.tmp")
            # Native ClickHouse String can retain non-UTF8 bytes.
            (logs / "published.log").write_bytes(SSE + b"\xff\x00")
            db = RecordingDB()
            init_schema(db)
            db.fail = True
            with self.assertRaises(ConnectionError):
                ingest_logs(db, logs, state)
            db.fail = False
            self.assertEqual(ingest_logs(db, logs, state), (1, 0))
            self.assertEqual(ingest_logs(db, logs, state), (0, 0))
            self.assertTrue(all("ADD COLUMN IF NOT EXISTS" in call[0] for call in db.calls[2:4]))
            inserts = [call for call in db.calls if call[0].startswith("INSERT INTO ")]
            self.assertEqual(len(inserts), 1)
            self.assertEqual(len(inserts[0][2].split(b"\t")), len(COLUMNS))
            self.assertIn(b"\xff\\0\n", inserts[0][2])
            self.assertEqual((state / "trace-ingest.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_non_trace_logs_are_read_once_until_they_change(self):
        with tempfile.TemporaryDirectory() as root:
            logs = Path(root) / "logs"
            logs.mkdir()
            legacy = logs / "main.log"
            legacy.write_bytes(b"proxy started\n")
            db = RecordingDB()
            opened = []
            real_open = os.open

            def counting_open(path, *args, **kwargs):
                if str(path).endswith(".log"):
                    opened.append(Path(path).name)
                return real_open(path, *args, **kwargs)

            with patch("traces.os.open", counting_open):
                for _ in range(3):
                    self.assertEqual(ingest_logs(db, logs, Path(root) / "state"), (0, 0))
                self.assertEqual(opened, ["main.log"])
                legacy.write_bytes(SSE)
                self.assertEqual(ingest_logs(db, logs, Path(root) / "state"), (1, 0))


if __name__ == "__main__":
    unittest.main()
