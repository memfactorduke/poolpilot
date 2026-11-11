import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import speeds
import traces

HEAD = (b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\nURL: /v1/responses\nMethod: GET\n"
        b"Downstream Transport: websocket\nUpstream Transport: http\nTimestamp: 2026-11-04T21:44:22.4-05:00\n"
        b"=== HEADERS ===\nUser-Agent: codex\n")


def event(at, kind, body):
    return f"Timestamp: 2026-11-04T21:44:{at}-05:00\nEvent: websocket.{kind}\n{json.dumps(body, separators=(',', ':'))}\n\n"


def completed(tokens, reasoning, tier, used=0, cached=0):
    return {"type": "response.completed", "response": {"model": "gpt-6.1-sol", "service_tier": tier, "usage": {
        "input_tokens": used, "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": tokens, "output_tokens_details": {"reasoning_tokens": reasoning}}}}


def api_request(index, at, account):
    return (f"=== API REQUEST {index} ===\nTimestamp: 2026-11-04T21:44:{at}-05:00\nUpstream URL: https://x\n"
            f"Auth: provider=codex, auth_id={account}, label=x, type=oauth\n\nBody:\n\n").encode()


def websocket_trace():
    create = {"type": "response.create", "model": "gpt-6.1-sol", "service_tier": "ultrafast"}
    timeline = "".join([
        # Codex's prewarm turn never reaches upstream and produces nothing.
        event("22.5", "request", create),
        event("22.5", "response", {"type": "response.created", "response": {"id": "resp_prewarm_1"}}),
        event("22.5", "response", completed(0, 0, None)),
        event("23.000", "request", create),
        event("24.0", "response", {"type": "response.created", "response": {"id": "resp_1"}}),
        event("26.000", "response", {"type": "response.output_item.added"}),
        event("26.5", "response", {"type": "response.output_text.delta", "delta": "Hi"}),
        event("36.000", "response", completed(300, 200, "default", 50000, 48000)),
        event("37.000", "request", create),
        event("38.000", "response", {"type": "response.output_item.added"}),
        event("40.000", "response", completed(100, 0, "ultrafast")),
        event("41.000", "request", create),
        event("42.000", "response", {"type": "error", "status": 409}),
    ])
    return (HEAD + b"=== WEBSOCKET TIMELINE ===\n" + timeline.encode() + api_request(1, "23.1", "codex-fd")
            + api_request(2, "37.1", "codex-mark"))


class SpeedTest(unittest.TestCase):
    def test_websocket_turns_are_timed_per_event_and_keep_the_served_speed(self):
        raw = websocket_trace()
        rows = speeds.turn_rows(traces._row("v1-responses-x.log", raw, 0), raw, 0)
        self.assertEqual([(r["turn"], r["account"], r["requested_speed"], r["served_speed"]) for r in rows],
                         [(0, "codex-fd", "ultrafast", "standard"), (1, "codex-mark", "ultrafast", "ultrafast")])
        first = rows[0]
        self.assertEqual((first["output_tokens"], first["reasoning_tokens"]), (300, 200))
        self.assertEqual((first["input_tokens"], first["cached_input_tokens"]), (50000, 48000))
        self.assertEqual((rows[1]["input_tokens"], rows[1]["cached_input_tokens"]), (0, 0))
        self.assertEqual((first["ttft_ms"], first["generation_ms"], first["total_ms"]), (3000, 10000, 13000))
        self.assertEqual(first["started_at"], "2026-11-05 02:44:23.000")

    def test_http_turn_is_timed_to_the_trace_file_and_reads_anthropic_speed(self):
        stream = "\n".join("data: " + json.dumps(value) for value in [
            {"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {
                "input_tokens": 12, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500,
                "output_tokens": 1, "service_tier": "standard", "speed": "fast"}}},
            {"type": "content_block_delta", "delta": {"text": "x"}},
            {"type": "message_delta", "usage": {"output_tokens": 900, "output_tokens_details": {"thinking_tokens": 100}}},
        ])
        raw = (HEAD.replace(b"/v1/responses", b"/v1/messages").replace(b"websocket", b"http")
               + b"=== REQUEST BODY ===\n" + json.dumps({"model": "claude-opus-5-5", "speed": "fast"}).encode() + b"\n"
               + api_request(1, "40.000", "claude-ai").replace(b"codex", b"claude")
               + b"=== API RESPONSE 1 ===\nTimestamp: 2026-11-04T21:44:41-05:00\n\n" + stream.encode() + b"\n"
               + b"=== RESPONSE ===\nStatus: 200\n\n" + stream.encode() + b"\n")
        finished = datetime(2026, 11, 5, 2, 44, 50, tzinfo=timezone.utc).timestamp()
        row = traces._row("v1-messages-x.log", raw, int(finished * 1e9))
        [turn] = speeds.turn_rows(row, raw, int(finished * 1e9))
        self.assertEqual((turn["model"], turn["provider"], turn["requested_speed"], turn["served_speed"]),
                         ("claude-opus-5-5", "claude", "fast", "fast"))
        self.assertEqual((turn["output_tokens"], turn["reasoning_tokens"], turn["total_ms"], turn["generation_ms"]),
                         (900, 100, 10000, 0))
        self.assertEqual((turn["input_tokens"], turn["cached_input_tokens"]), (9512, 9000))
        self.assertEqual(speeds.turn_rows(row, raw, 0), [], "no finish time, no speed")
        [untimed] = speeds.turn_rows(row, raw, 0, untimed=True)
        self.assertEqual((untimed["input_tokens"], untimed["output_tokens"], untimed["total_ms"], untimed["started_at"]),
                         (9512, 900, 0, "2026-11-05 02:44:40.000"))

    def test_failed_traces_have_no_turns(self):
        raw = websocket_trace()
        row = {**traces._row("v1-responses-x.log", raw, 0), "status": 409}
        self.assertEqual(speeds.turn_rows(row, raw, 0), [])

    def test_speed_names(self):
        self.assertEqual([speeds.speed_name(v) for v in ("", "auto", "default", "priority", "fast", "ultrafast")],
                         ["standard", "standard", "standard", "fast", "fast", "ultrafast"])
        self.assertEqual(speeds.speed_name("auto", served=True), "")


class BackfillTest(unittest.TestCase):
    def test_adds_new_websocket_traces_and_rewrites_recorded_turns_without_input(self):
        import base64
        ws, http_raw = websocket_trace(), (b"=== API REQUEST 1 ===\nTimestamp: 2026-11-04T21:44:40-05:00\n"
                                           b"Auth: provider=codex, auth_id=codex-fd, label=x, type=oauth\n\n")
        started_ms = int(datetime(2026, 11, 5, 2, 44, 40, tzinfo=timezone.utc).timestamp() * 1000)

        aa, bb, cc = "a" * 64, "b" * 64, "c" * 64

        class DB:
            def __init__(self):
                self.inserted, self.asked = [], []

            def rows(self, sql, params=None):
                if "FROM turn_speeds" in sql:
                    return [{"trace_id": aa, "input_tokens": "0", "done_ms": str(started_ms + 10000)},
                            {"trace_id": bb, "input_tokens": "7", "done_ms": "1"}]
                return [{"trace_id": cc, "size_bytes": "10"}, {"trace_id": bb, "size_bytes": "10"},
                        {"trace_id": aa, "size_bytes": "10"}]

            def query(self, sql, params=None, data=None):
                if data is not None:
                    self.inserted += [json.loads(line) for line in data.decode().splitlines()]
                    return b""
                if "base64Encode(trace)" not in sql:
                    return b""  # stored whole: no chunk lists
                self.asked.append(params["ids"])
                return b"\n".join(trace_id.encode() + b"\t" + base64.b64encode(body) for trace_id, body in
                                  ((aa, b"http"), (cc, b"ws")))

        def trace_row(body):
            return {"status": 200 if body == b"http" else 101, "provider": "codex", "account": "codex-fd",
                    "model": "gpt-6.1-sol", "downstream_transport": "http" if body == b"http" else "websocket"}

        original = speeds.turn_rows
        seen = {}

        def fake_turn_rows(trace, raw, modified_ns, untimed=False):
            seen[trace["trace_id"]] = (modified_ns, untimed)
            return [{"trace_id": trace["trace_id"]}]
        speeds.turn_rows = fake_turn_rows
        try:
            db = DB()
            self.assertEqual(speeds.backfill(db, trace_row), 2)
        finally:
            speeds.turn_rows = original
        self.assertEqual(db.asked, [f"['{cc}','{aa}']"], "bb already has input; one batch for the rest")
        self.assertEqual(seen, {cc: (0, True), aa: ((started_ms + 10000) * 1_000_000, False)},
                         "a new trace is saved untimed; a recorded HTTP turn keeps the finish time it was saved with")


class OpenTurnsTest(unittest.TestCase):
    def setUp(self):
        self.logs = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.logs)

    def spool(self, name, *events):
        path = self.logs / "request-log-parts-websocket-timeline-1" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(events))
        return path

    def test_reads_finished_turns_of_open_sessions_with_the_key_the_stored_turn_will_have(self):
        create = {"type": "response.create", "model": "gpt-6.1-sol"}
        self.spool("request-1.tmp", event("23.000", "request", create),
                   event("36.000", "response", completed(300, 200, "default", 50000, 48000)))
        running = self.spool("request-2.tmp", event("37.000", "request", create),
                             event("38.000", "response", {"type": "response.output_item.added"}))
        stale = self.spool("request-3.tmp", event("10.000", "request", create),
                           event("12.000", "response", completed(5, 0, "default", 10)))
        os.utime(stale, (0, 0))
        since = datetime(2026, 11, 5, 2, 44, 30, tzinfo=timezone.utc).timestamp()
        cache = {}
        turns = speeds.open_turns(self.logs, since, cache)
        self.assertEqual(len(turns), 1)
        asked_ms = int(datetime(2026, 11, 5, 2, 44, 23, tzinfo=timezone.utc).timestamp() * 1000)
        self.assertEqual(turns[0]["key"], speeds.turn_key(asked_ms, 50000, 300))
        self.assertEqual((turns[0]["input_tokens"], turns[0]["cached_input_tokens"], turns[0]["output_tokens"],
                          turns[0]["reasoning_tokens"]), (50000, 48000, 300, 200))
        self.assertEqual(set(cache), {self.logs / "request-log-parts-websocket-timeline-1" / "request-1.tmp", running},
                         "an old spool isn't parsed")

        raw = websocket_trace()
        stored = speeds.turn_rows(traces._row("v1-responses-x.log", raw, 0), raw, 0)[0]
        stored_ms = int(datetime.strptime(stored["started_at"] + "000+0000", "%Y-%m-%d %H:%M:%S.%f%z").timestamp() * 1000)
        self.assertEqual(speeds.turn_key(stored_ms, stored["input_tokens"], stored["output_tokens"]), turns[0]["key"],
                         "the same turn, once published, matches")

        running.unlink()
        speeds.open_turns(self.logs, since, cache)
        self.assertNotIn(running, cache, "a closed session's spool drops out of the cache")


if __name__ == "__main__":
    unittest.main()
