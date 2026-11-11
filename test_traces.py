import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import json

from traces import COLUMNS, FIDELITY_COLUMNS, _row, error_reason, fidelity, fidelity_backfill_rows, ingest_logs, init_schema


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

    def rows(self, sql, params=None):
        self.calls.append((sql, params, None))
        return [{"id": "0"}]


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
            self.assertTrue(all("ADD COLUMN IF NOT EXISTS" in call[0] for call in db.calls[3:5]))
            self.assertTrue(any("ADD COLUMN IF NOT EXISTS chunk_ids" in call[0] for call in db.calls))
            inserts = [call for call in db.calls if call[0].startswith("INSERT INTO traces ")]
            self.assertEqual(len(inserts), 1)
            fields = inserts[0][2].rstrip(b"\n").split(b"\t")
            self.assertEqual(len(fields), len(COLUMNS))
            self.assertEqual(fields[COLUMNS.index("trace")], b"", "the body lives in trace_chunk_data")
            self.assertEqual(fields[COLUMNS.index("chunk_ids")], b"[2]", "the failed insert's ID isn't reused")
            chunks = [call for call in db.calls if call[0].startswith("INSERT INTO trace_chunk_data ")]
            self.assertIn(b"\xff\\0\n", chunks[-1][2])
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


def asked(model="gpt-6.1-sol", tier="ultrafast", effort="high"):
    body = {"model": model, "reasoning": {"effort": effort}}
    if tier is not None:
        body["service_tier"] = tier
    return body


class ErrorReasonTest(unittest.TestCase):
    def test_json_error_body(self):
        raw = (b"=== API RESPONSE ===\n{}\n\n=== RESPONSE ===\nStatus: 400\nContent-Type: application/json\n\n"
               b'{"type":"error","error":{"type":"invalid_request_error","message":"Claude Code 2.1.280 does\\n not support"}}\n')
        self.assertEqual(error_reason(raw), "Claude Code 2.1.280 does not support")

    def test_streamed_error_and_plain_string_error(self):
        sse = b'=== RESPONSE ===\nStatus: 429\n\nevent: error\ndata: {"type":"error","error":{"message":"Slow down."}}\n'
        self.assertEqual(error_reason(sse), "Slow down.")
        plain = b'=== RESPONSE ===\nStatus: 502\n\n{"error":"upstream unavailable"}'
        self.assertEqual(error_reason(plain), "upstream unavailable")

    def test_success_or_unreadable_body_has_no_reason(self):
        self.assertEqual(error_reason(b'=== RESPONSE ===\nStatus: 200\n\n{"error":{"message":"x"}}'), "")
        self.assertEqual(error_reason(b"=== RESPONSE ===\nStatus: 500\n\nnot json"), "")
        self.assertEqual(error_reason(b"no sections"), "")


class FidelityTest(unittest.TestCase):
    def test_served_as_asked_counts_turns_without_changes(self):
        self.assertEqual(fidelity([asked()], [asked()]),
                         {**dict.fromkeys(FIDELITY_COLUMNS, 0), "turns": 1, "ultrafast_turns": 1})
        for column in ("turns", "ultrafast_turns"):
            self.assertEqual(_row("a.log", SSE, 0)[column], 1)
            self.assertEqual(_row("b.log", WS, 0)[column], 1)
        self.assertEqual(_row("a.log", SSE, 0)["changed_turns"], 0)

    def test_ultrafast_retried_as_fast_is_one_fallback(self):
        # FD_MF overloaded at Ultrafast, then the fallback served the same turn at Fast on another account.
        counts = fidelity([asked()], [asked(), asked(tier="priority")])
        self.assertEqual((counts["changed_turns"], counts["speed_changed"], counts["ultrafast_fallbacks"]), (1, 1, 1))
        fallback = SSE.replace(b'Body:\n{"model":"gpt-test","service_tier":"ultrafast"}',
                               b'Body:\n{"model":"gpt-test","service_tier":"priority"}')
        self.assertEqual(_row("c.log", fallback, 0)["ultrafast_fallbacks"], 1)

    def test_model_and_effort_changes_are_counted_separately(self):
        counts = fidelity([asked(), asked()], [asked(model="gpt-6-luna"), asked(effort="low")])
        self.assertEqual((counts["turns"], counts["changed_turns"], counts["model_changed"], counts["effort_changed"],
                          counts["speed_changed"]), (2, 2, 1, 1, 0))

    def test_equivalent_or_unrequested_values_are_not_changes(self):
        # Codex sends "default"; the proxy drops it. A client that names no effort accepts whatever is sent.
        self.assertEqual(fidelity([asked(tier="default")], [asked(tier=None)])["changed_turns"], 0)
        self.assertEqual(fidelity([asked(tier="fast")], [asked(tier="priority")])["changed_turns"], 0)
        self.assertEqual(fidelity([{"model": "m"}], [asked(model="m", tier=None)])["changed_turns"], 0)

    def test_counts_are_capped_and_unserved_traces_count_nothing(self):
        counts = fidelity([asked()], [asked(tier="priority")] * 3)
        self.assertEqual((counts["changed_turns"], counts["ultrafast_fallbacks"]), (1, 1))
        self.assertEqual(fidelity([asked()], []), dict.fromkeys(FIDELITY_COLUMNS, 0))

    def test_backfill_keeps_metadata_and_fills_only_traces_with_counts(self):
        import base64
        changed = SSE.replace(b'Body:\n{"model":"gpt-test","service_tier":"ultrafast"}',
                              b'Body:\n{"model":"gpt-test","service_tier":"priority"}')
        trace_id = "ab12" * 16
        meta = {"trace_id": trace_id, "ingested_at": "2026-11-04 05:01:02.123", "size_bytes": "10", "turns": 0}

        class BackfillDB:
            def rows(self, sql, params=None):
                return [{"trace_id": trace_id, "size_bytes": "10"}] if "size_bytes FROM" in sql else [dict(meta)]

            def query(self, sql, params=None):
                if "base64Encode(trace)" not in sql:
                    return b""  # stored whole: no chunk lists
                self.params = params
                return trace_id.encode() + b"\t" + base64.b64encode(changed) + b"\n"

        db = BackfillDB()
        rows = list(fidelity_backfill_rows(db))
        self.assertEqual(db.params, {"ids": f"['{trace_id}']"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ingested_at"], meta["ingested_at"])
        self.assertEqual((rows[0]["turns"], rows[0]["ultrafast_fallbacks"]), (1, 1))
        json.dumps(rows[0])


if __name__ == "__main__":
    unittest.main()
