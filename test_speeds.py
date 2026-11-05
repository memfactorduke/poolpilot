import json
import unittest
from datetime import datetime, timezone

import speeds
import traces

HEAD = (b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\nURL: /v1/responses\nMethod: GET\n"
        b"Downstream Transport: websocket\nUpstream Transport: http\nTimestamp: 2026-11-04T21:44:22.4-05:00\n"
        b"=== HEADERS ===\nUser-Agent: codex\n")


def event(at, kind, body):
    return f"Timestamp: 2026-11-04T21:44:{at}-05:00\nEvent: websocket.{kind}\n{json.dumps(body, separators=(',', ':'))}\n\n"


def completed(tokens, reasoning, tier):
    return {"type": "response.completed", "response": {"model": "gpt-6.1-sol", "service_tier": tier, "usage": {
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
        event("36.000", "response", completed(300, 200, "default")),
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
        self.assertEqual((first["ttft_ms"], first["generation_ms"], first["total_ms"]), (3000, 10000, 13000))
        self.assertEqual(first["started_at"], "2026-11-05 02:44:23.000")

    def test_http_turn_is_timed_to_the_trace_file_and_reads_anthropic_speed(self):
        stream = "\n".join("data: " + json.dumps(value) for value in [
            {"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {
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
        self.assertEqual(speeds.turn_rows(row, raw, 0), [], "no finish time, no speed")

    def test_failed_traces_have_no_turns(self):
        raw = websocket_trace()
        row = {**traces._row("v1-responses-x.log", raw, 0), "status": 409}
        self.assertEqual(speeds.turn_rows(row, raw, 0), [])

    def test_speed_names(self):
        self.assertEqual([speeds.speed_name(v) for v in ("", "auto", "default", "priority", "fast", "ultrafast")],
                         ["standard", "standard", "standard", "fast", "fast", "ultrafast"])
        self.assertEqual(speeds.speed_name("auto", served=True), "")


if __name__ == "__main__":
    unittest.main()
