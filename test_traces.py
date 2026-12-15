import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from traces import COLUMNS, _row, fidelity_backfill_rows, ingest_logs, init_schema

SSE = (
    b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\n"
    b"URL: /v1/responses?api_key=secret-url&client_version=0.166.0\nTimestamp: 2026-11-04T00:01:02.123456789-05:00\n"
    b"=== HEADERS ===\nAuthorization: Bearer secret-client\nCookie: secret-cookie\n"
    b"X-Request-ID: test-request\nUser-Agent: codex\nX-Forwarded-For: 100.77.42.88, 127.0.0.1\n"
    b'=== REQUEST BODY ===\n{"model":"gpt-test","service_tier":"ultrafast","input":"literal secret-shaped body text"}\n'
    b"=== API REQUEST 1 ===\nUpstream URL: https://x\nAuth: provider=codex, auth_id=seat-id, type=api_key value=secret-account\n"
    b'Headers:\nProxy-Authorization: Basic secret-upstream\n\nBody:\n{"model":"gpt-test","service_tier":"ultrafast"}\n'
    b'=== API RESPONSE 1 ===\nHeaders:\nSet-Cookie: secret-upstream-cookie\n\nBody:\ndata: {"type":"response.completed","response":{"service_tier":"ultrafast"}}\n'
    b"=== RESPONSE ===\nStatus: 200\nSet-Cookie: secret-downstream-cookie\n\n"
    b'data: {"type":"response.completed","response":{"model":"gpt-test","service_tier":"ultrafast"}}\ndata: [DONE]\n\n'
)


class TracesTest(unittest.TestCase):
    def test_sse_complete_and_transport_secrets_redacted(self):
        row = _row("v1-responses-2026-11-04T000102-qwe.log", SSE, 0)
        expected = {
            "started_at": "2026-11-04 05:01:02.123", "request_id": "test-request", "path": "/v1/responses",
            "status": 200, "model": "gpt-test", "provider": "codex", "account": "seat-id",
            "client_ip": "100.77.42.88", "user_agent": "codex",
            "requested_tier": "ultrafast", "effective_tier": "ultrafast", "response_tier": "ultrafast",
        }
        self.assertEqual({k: row[k] for k in expected}, expected)
        for secret in (b"secret-url", b"secret-client", b"secret-cookie", b"secret-upstream",
                       b"secret-upstream-cookie", b"secret-downstream-cookie", b"secret-account"):
            self.assertNotIn(secret, row["trace"])
        self.assertIn(b"client_version=0.166.0", row["trace"])
        self.assertIn(b"literal secret-shaped body text", row["trace"])
        self.assertTrue(row["trace"].endswith(b"data: [DONE]\n\n"))

    def test_legacy_temp_and_symlink_are_excluded_and_insert_retry_is_safe(self):
        calls = []

        def query(sql, params=None, data=None):
            if db.fail:
                raise ConnectionError("offline")
            calls.append((sql, data))

        db = SimpleNamespace(query=query, rows=lambda sql, params=None: [{"id": "0"}], fail=False)
        with tempfile.TemporaryDirectory() as root:
            logs, state = Path(root) / "logs", Path(root) / "state"
            logs.mkdir()
            (logs / "before.log").write_bytes(SSE.replace(b"PoolPilot Trace: atomic-v1\n", b""))
            (logs / "writing.tmp").write_bytes(SSE)
            (logs / "sym.log").symlink_to(logs / "writing.tmp")
            (logs / "pub.log").write_bytes(SSE + b"\xff\x00")
            init_schema(db)
            db.fail = True
            with self.assertRaises(ConnectionError):
                ingest_logs(db, logs, state)
            db.fail = False
            self.assertEqual((ingest_logs(db, logs, state), ingest_logs(db, logs, state)), ((1, 0), (0, 0)))
            self.assertTrue(all("ADD COLUMN IF NOT EXISTS" in c[0] for c in calls[3:5]))
            self.assertTrue(any("ADD COLUMN IF NOT EXISTS chunk_ids" in c[0] for c in calls))
            [insert] = [c[1] for c in calls if c[0].startswith("INSERT INTO traces ")]
            fields = insert.rstrip(b"\n").split(b"\t")
            self.assertEqual((len(fields), fields[COLUMNS.index("trace")], fields[COLUMNS.index("chunk_ids")]),
                             (len(COLUMNS), b"", b"[2]"))
            self.assertIn(b"\xff\\0\n", [c[1] for c in calls if "trace_chunk_data" in c[0]][-1])
            self.assertEqual((state / "trace-ingest.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_backfill_keeps_metadata_and_fills_only_traces_with_counts(self):
        changed = SSE.replace(b'Body:\n{"model":"gpt-test","service_tier":"ultrafast"}',
                              b'Body:\n{"model":"gpt-test","service_tier":"priority"}')
        tid, asked = "ab12" * 16, []
        meta = {"trace_id": tid, "ingested_at": "2026-11-04 05:01:02.123", "size_bytes": "10", "turns": 0}

        def query(sql, params=None):
            if "base64Encode(trace)" not in sql:
                return b""
            asked.append(params)
            return tid.encode() + b"\t" + base64.b64encode(changed) + b"\n"

        db = SimpleNamespace(
            rows=lambda sql, params=None: [{"trace_id": tid, "size_bytes": "10"}] if "size_bytes" in sql else [dict(meta)],
            query=query,
        )
        [row] = list(fidelity_backfill_rows(db))
        self.assertEqual(asked, [{"ids": f"['{tid}']"}])
        self.assertEqual((row["ingested_at"], row["turns"], row["ultrafast_fallbacks"]), (meta["ingested_at"], 1, 1))
        json.dumps(row)

    def test_websocket_prewarm_frames_do_not_count_as_ultrafast_fallbacks(self):
        head = (
            b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\n"
            b"URL: /v1/responses\nMethod: GET\nDownstream Transport: websocket\nUpstream Transport: http\n"
            b"Timestamp: 2026-12-15T10:00:00.000Z\n"
            b"=== HEADERS ===\nUser-Agent: t3-code\n"
        )
        ws_prewarm = (
            b'Event: websocket.request\n'
            b'{"type":"response.create","model":"gpt-6.3-astra","service_tier":"ultrafast","generate":false}\n'
            b'Event: websocket.response\n'
            b'{"type":"response.created","response":{"id":"resp_prewarm_1","model":"gpt-6.3-astra","service_tier":"default"}}\n'
        )
        standard_http = (
            head
            + b"=== API REQUEST 1 ===\nAuth: provider=codex, auth_id=seat-a, type=oauth\n"
            + b'Headers:\n\nBody:\n{"model":"gpt-6.3-astra","input":[]}\n'
            + b"=== WEBSOCKET TIMELINE ===\n"
            + ws_prewarm
            + b'Event: websocket.request\n{"type":"response.create","model":"gpt-6.3-astra","previous_response_id":"resp_prewarm_1"}\n'
            + b'Event: websocket.response\n{"type":"response.completed","response":{"model":"gpt-6.3-astra","service_tier":"default"}}\n'
        )
        row = _row("v1-responses-ws-std.log", standard_http, 0)
        self.assertEqual(
            (row["requested_tier"], row["effective_tier"], row["turns"], row["ultrafast_turns"],
             row["ultrafast_fallbacks"], row["changed_turns"]),
            ("", "", 1, 0, 0, 0),
        )

        standard_ws_upstream = (
            head.replace(b"Upstream Transport: http", b"Upstream Transport: websocket")
            + b"=== API WEBSOCKET TIMELINE ===\nAuth: provider=codex, auth_id=seat-a, type=oauth\n"
            + b'Event: api.websocket.request\n'
            + b'{"type":"response.create","model":"gpt-6.3-astra","service_tier":"ultrafast","generate":false}\n'
            + b'Event: api.websocket.request\n{"type":"response.create","model":"gpt-6.3-astra"}\n'
            + b"=== WEBSOCKET TIMELINE ===\n"
            + ws_prewarm
            + b'Event: websocket.request\n{"type":"response.create","model":"gpt-6.3-astra","previous_response_id":"resp_prewarm_1"}\n'
            + b'Event: websocket.response\n{"type":"response.completed","response":{"model":"gpt-6.3-astra","service_tier":"default"}}\n'
        )
        ws_row = _row("v1-responses-ws-up.log", standard_ws_upstream, 0)
        self.assertEqual(
            (ws_row["requested_tier"], ws_row["effective_tier"], ws_row["turns"],
             ws_row["ultrafast_turns"], ws_row["ultrafast_fallbacks"]),
            ("", "", 1, 0, 0),
        )

        real_ultrafast = (
            head
            + b"=== API REQUEST 1 ===\nAuth: provider=codex, auth_id=seat-u, type=oauth\n"
            + b'Headers:\n\nBody:\n{"model":"gpt-6.3-astra","service_tier":"ultrafast"}\n'
            + b"=== WEBSOCKET TIMELINE ===\n"
            + ws_prewarm
            + b'Event: websocket.request\n'
            + b'{"type":"response.create","model":"gpt-6.3-astra","service_tier":"ultrafast","previous_response_id":"resp_prewarm_1"}\n'
            + b'Event: websocket.response\n{"type":"response.completed","response":{"model":"gpt-6.3-astra","service_tier":"default"}}\n'
        )
        ultra_row = _row("v1-responses-ws-ultra.log", real_ultrafast, 0)
        self.assertEqual(
            (ultra_row["requested_tier"], ultra_row["effective_tier"], ultra_row["turns"],
             ultra_row["ultrafast_turns"], ultra_row["ultrafast_fallbacks"]),
            ("ultrafast", "ultrafast", 1, 1, 0),
        )

        downgraded = real_ultrafast.replace(
            b'Body:\n{"model":"gpt-6.3-astra","service_tier":"ultrafast"}',
            b'Body:\n{"model":"gpt-6.3-astra","service_tier":"priority"}',
        )
        down_row = _row("v1-responses-ws-down.log", downgraded, 0)
        self.assertEqual(
            (down_row["requested_tier"], down_row["effective_tier"], down_row["turns"],
             down_row["ultrafast_turns"], down_row["ultrafast_fallbacks"]),
            ("ultrafast", "priority", 1, 1, 1),
        )
