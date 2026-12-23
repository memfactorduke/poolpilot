import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sqlite3

import drain
import speeds
import trace_chunks
import traces
from traces import COLUMNS, _row, error_reason, fidelity_backfill_rows, ingest_logs, init_schema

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

    def test_streaming_ingest_large_json_lines_and_derived_callbacks(self):
        # Exceed 64 KiB on single JSON lines to exercise _StreamingJsonFields + long_line_mode.
        filler = "x" * 90000
        req_json = json.dumps({"messages": [{"role": "user", "content": filler}], "model": "claude-opus-5-5",
                               "service_tier": "ultrafast", "reasoning": {"effort": "high"}}, separators=(",", ":")).encode()
        up_json = json.dumps({"messages": [{"role": "user", "content": filler}], "model": "claude-opus-5-5",
                              "service_tier": "priority", "reasoning": {"effort": "high"}}, separators=(",", ":")).encode()
        raw = (
            b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\n"
            b"URL: /v1/messages?api_key=secret-qs&v=1\nMethod: POST\n"
            b"Downstream Transport: http\nUpstream Transport: http\n"
            b"Timestamp: 2026-12-23T10:00:00.000Z\n"
            b"=== HEADERS ===\nAuthorization: Bearer secret-hdr\nUser-Agent: claude-cli/2.1.322\n"
            b"=== REQUEST BODY ===\n" + req_json + b"\n"
            b"=== API REQUEST 1 ===\nTimestamp: 2026-12-23T10:00:01.000Z\n"
            b"Auth: provider=claude, auth_id=main.json, type=oauth value=secret-auth\n"
            b"Headers:\nAuthorization: Bearer secret-up\n\nBody:\n" + up_json + b"\n"
            b"=== API RESPONSE 1 ===\nHeaders:\n"
            b"Anthropic-Ratelimit-Unified-7d-Utilization: 0.35\n"
            b"Anthropic-Ratelimit-Unified-7d-Reset: 1798500000\n"
            b"Anthropic-Ratelimit-Unified-Overage-In-Use: true\n"
            b"Anthropic-Ratelimit-Unified-Overage-Utilization: 0.25\n\nBody:\n"
            b'data: {"type":"message_start","message":{"model":"claude-opus-5-5","usage":{"input_tokens":100,"cache_read_input_tokens":500,"output_tokens":1,"speed":"fast"}}}\n'
            b"=== RESPONSE ===\nStatus: 200\n\n"
            b'data: {"type":"message_delta","usage":{"output_tokens":250,"output_tokens_details":{"thinking_tokens":50}}}\n'
        )
        chunks_written = []
        db = SimpleNamespace(
            query=lambda sql, params=None, data=None: (chunks_written.append((sql, data)) if data else None) or b"",
            rows=lambda sql, params=None: [{"id": "0"}],
        )
        captured = {}

        def on_trace(row, derived, modified_ns):
            captured["row"] = dict(row)
            captured["speeds"] = speeds.turn_rows(row, derived, modified_ns)
            captured["billed"] = drain.billed(derived)
            captured["weekly"] = drain.weekly_seen(derived)
            captured["err"] = error_reason(derived)

        with tempfile.TemporaryDirectory() as root:
            logs, state = Path(root) / "logs", Path(root) / "state"
            logs.mkdir()
            p = logs / "v1-messages-big.log"
            p.write_bytes(raw)
            self.assertEqual(ingest_logs(db, logs, state, on_trace=on_trace), (1, 0))
            row = captured["row"]
            self.assertEqual((row["model"], row["requested_tier"], row["effective_tier"],
                              row["turns"], row["ultrafast_turns"], row["ultrafast_fallbacks"]),
                             ("claude-opus-5-5", "ultrafast", "priority", 1, 1, 1))
            self.assertEqual(captured["speeds"][0]["output_tokens"], 250)
            self.assertEqual(captured["speeds"][0]["input_tokens"], 600)
            self.assertEqual(captured["billed"], (True, 0.25))
            self.assertAlmostEqual(captured["weekly"][0], 35.0)
            self.assertEqual(captured["err"], "")
            chunk_payload = b"".join(d for s, d in chunks_written if "trace_chunk_data" in s)
            for secret in (b"secret-qs", b"secret-hdr", b"secret-auth", b"secret-up"):
                self.assertNotIn(secret, chunk_payload)
            self.assertIn(b"x" * 1000, chunk_payload)

    def test_ingest_logs_batches_max_files_per_pass_and_configures_sqlite_cache(self):
        db = SimpleNamespace(query=lambda sql, params=None, data=None: b"", rows=lambda sql, params=None: [{"id": "0"}])
        with tempfile.TemporaryDirectory() as root:
            logs, state = Path(root) / "logs", Path(root) / "state"
            logs.mkdir()
            for i in range(5):
                (logs / f"trace-{i:02d}.log").write_bytes(SSE + f"extra-{i}\n".encode())
            self.assertEqual(ingest_logs(db, logs, state, max_files=2), (2, 0))
            self.assertEqual(ingest_logs(db, logs, state, max_files=2), (2, 0))
            self.assertEqual(ingest_logs(db, logs, state, max_files=2), (1, 0))
            self.assertEqual(ingest_logs(db, logs, state, max_files=2), (0, 0))
            st = traces._get_ingest_state(state)
            self.assertEqual(st.conn.execute("PRAGMA cache_size").fetchone()[0], -512)

    def test_fidelity_backfill_keyset_pagination_with_iter_rows(self):
        changed = SSE.replace(b'Body:\n{"model":"gpt-test","service_tier":"ultrafast"}',
                              b'Body:\n{"model":"gpt-test","service_tier":"priority"}')
        t1, t2 = "1" * 64, "2" * 64
        pages = [
            [{"started_at": "2026-12-23 00:00:01.000", "trace_id": t1, "size_bytes": "10"}],
            [{"started_at": "2026-12-23 00:00:02.000", "trace_id": t2, "size_bytes": "10"}],
        ]
        metas = {
            t1: {"trace_id": t1, "ingested_at": "1", "turns": 0},
            t2: {"trace_id": t2, "ingested_at": "2", "turns": 0},
        }
        seen_cursors = []

        class IterDB:
            def iter_rows(self, sql, params=None):
                if "WHERE turns = 0" in sql:
                    seen_cursors.append(params)
                    idx = len(seen_cursors) - 1
                    if idx < len(pages):
                        yield from pages[idx]
                elif "SELECT chunk_ids" in sql:
                    yield {"chunk_ids": ["1"]}
                elif "FROM trace_chunk_data" in sql:
                    yield {"id": "1", "data": base64.b64encode(changed).decode()}
                elif "WHERE trace_id IN" in sql:
                    for tid in (t1, t2):
                        if tid in params["ids"]:
                            yield dict(metas[tid])

        with patch.object(traces, "_KEYSET_LIMIT", 1):
            out = list(fidelity_backfill_rows(IterDB()))
        self.assertEqual([r["trace_id"] for r in out], [t1, t2])
        self.assertEqual(seen_cursors[1], {"after_at": "2026-12-23 00:00:01.000", "after_id": t1})
