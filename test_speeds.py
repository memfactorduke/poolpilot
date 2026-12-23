import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import speeds
import traces

HEAD = b"=== REQUEST INFO ===\nPoolPilot Trace: atomic-v1\nDownstream Transport: websocket\nTimestamp: 2026-11-04T21:44:22.4-05:00\n"
ts = lambda s: datetime(2026, 11, 5, 2, 44, s, tzinfo=timezone.utc).timestamp()  # noqa: E731
event = lambda at, kind, body: f"Timestamp: 2026-11-04T21:44:{at}-05:00\nEvent: websocket.{kind}\n{json.dumps(body, separators=(',', ':'))}\n\n"  # noqa: E731
completed = lambda out, reas, tier, used=0, cached=0: {"type": "response.completed", "response": {"model": "gpt-6.1-sol", "service_tier": tier, "usage": {"input_tokens": used, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": out, "output_tokens_details": {"reasoning_tokens": reas}}}}  # noqa: E731


class SpeedsTest(unittest.TestCase):
    def test_http_turn_is_timed_to_the_trace_file_and_reads_anthropic_speed(self):
        raw = (HEAD.replace(b"websocket", b"http")
               + b'=== REQUEST BODY ===\n{"model":"claude-opus-5-5","speed":"fast"}\n'
               + b"=== API REQUEST 1 ===\nTimestamp: 2026-11-04T21:44:40.000-05:00\nAuth: provider=claude, auth_id=claude-ai, type=oauth\n"
               + b'=== API RESPONSE 1 ===\ndata: {"type":"message_start","message":{"model":"claude-opus-5-5","usage":{"input_tokens":12,"cache_read_input_tokens":9000,"cache_creation_input_tokens":500,"output_tokens":1,"service_tier":"standard","speed":"fast"}}}\n'
               + b'=== RESPONSE ===\nStatus: 200\n\ndata: {"type":"message_delta","usage":{"output_tokens":900,"output_tokens_details":{"thinking_tokens":100}}}\n')
        finished_ns = int(ts(50) * 1e9)
        row = traces._row("v1-messages-x.log", raw, finished_ns)
        [turn] = speeds.turn_rows(row, raw, finished_ns)
        self.assertEqual((turn["model"], turn["provider"], turn["requested_speed"], turn["served_speed"],
                          turn["output_tokens"], turn["reasoning_tokens"], turn["total_ms"], turn["generation_ms"],
                          turn["input_tokens"], turn["cached_input_tokens"]),
                         ("claude-opus-5-5", "claude", "fast", "fast", 900, 100, 10000, 0, 9512, 9000))
        self.assertEqual(speeds.turn_rows(row, raw, 0), [])
        [untimed] = speeds.turn_rows(row, raw, 0, untimed=True)
        self.assertEqual((untimed["input_tokens"], untimed["output_tokens"], untimed["total_ms"], untimed["started_at"]),
                         (9512, 900, 0, "2026-11-05 02:44:40.000"))

    def test_adds_new_websocket_traces_and_rewrites_recorded_turns_without_input(self):
        aa, bb, cc = "a" * 64, "b" * 64, "c" * 64
        done_ms, asked, seen = 50000, [], {}

        def query(sql, params=None, data=None):
            if data is not None or "base64Encode(trace)" not in sql:
                return b""
            asked.append(params["ids"])
            return b"\n".join(tid.encode() + b"\t" + base64.b64encode(b"x") for tid in (aa, cc))

        db = SimpleNamespace(
            rows=lambda sql, params=None: ([{"trace_id": aa, "input_tokens": "0", "done_ms": str(done_ms)},
                                            {"trace_id": bb, "input_tokens": "7", "done_ms": "1"}]
                                           if "FROM turn_speeds" in sql else [{"trace_id": t, "size_bytes": "10"} for t in (cc, bb, aa)]),
            query=query,
        )

        def fake_turn_rows(trace, raw, modified_ns, untimed=False):
            seen[trace["trace_id"]] = (modified_ns, untimed)
            return [{"trace_id": trace["trace_id"]}]

        with patch.object(speeds, "turn_rows", fake_turn_rows):
            self.assertEqual(speeds.backfill(db, lambda _: {"ok": 1}), 2)
        self.assertEqual(asked, [f"['{cc}','{aa}']"])
        self.assertEqual(seen, {cc: (0, True), aa: (done_ms * 1_000_000, False)})

    def test_reads_finished_turns_of_open_sessions_with_the_key_the_stored_turn_will_have(self):
        create = {"type": "response.create", "model": "gpt-6.1-sol"}
        finished_ev = (event("23.000", "request", create) + event("26.5", "response", {"type": "response.in_progress"})
                       + event("36.000", "response", completed(300, 200, "default", 50000, 48000)))
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "request-log-parts-websocket-timeline-1"
            folder.mkdir()
            r1, running, stale = folder / "request-1.tmp", folder / "request-2.tmp", folder / "request-3.tmp"
            r1.write_text(finished_ev)
            running.write_text(event("37.000", "request", create) + event("38.000", "response", {"type": "response.output_item.added"}))
            stale.write_text(event("10.000", "request", create) + event("12.000", "response", completed(5, 0, "default", 10)))
            os.utime(stale, (0, 0))
            since, cache = ts(30), {}
            [turn] = speeds.open_turns(Path(root), since, cache)
            self.assertEqual((turn["key"], turn["input_tokens"], turn["cached_input_tokens"], turn["output_tokens"], turn["reasoning_tokens"]),
                             (speeds.turn_key(int(ts(23) * 1000), 50000, 300), 50000, 48000, 300, 200))
            key_of = lambda p: (p.stat().st_dev, p.stat().st_ino)  # noqa: E731
            r1_key, running_key = key_of(r1), key_of(running)
            self.assertEqual(set(cache), {r1_key, running_key})

            prewarm = (event("22.5", "request", create)
                       + event("22.5", "response", {"type": "response.created", "response": {"id": "resp_prewarm_1"}})
                       + event("22.5", "response", completed(0, 0, None)))
            raw = HEAD + b"=== WEBSOCKET TIMELINE ===\n" + (prewarm + finished_ev).encode()
            [stored] = speeds.turn_rows(traces._row("v1-responses-x.log", raw, 0), raw, 0)
            stored_ms = int(datetime.fromisoformat(stored["started_at"] + "+00:00").timestamp() * 1000)
            self.assertEqual(speeds.turn_key(stored_ms, stored["input_tokens"], stored["output_tokens"]), turn["key"])

            running.unlink()
            speeds.open_turns(Path(root), since, cache)
            self.assertNotIn(running_key, cache)

    def test_open_turns_incremental_seek_handles_partial_writes_huge_lines_and_no_evictions(self):
        create_big = {"type": "response.create", "model": "gpt-6.1-sol", "input": "A" * 300000}
        t1_part1 = event("23.000", "request", create_big)
        t1_done_line = f'Timestamp: 2026-11-04T21:44:36.000-05:00\nEvent: websocket.response\n{json.dumps(completed(300, 100, "default", 10000, 8000), separators=(",", ":"))}\n'
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "request-log-parts-websocket-timeline-inc"
            folder.mkdir()
            f = folder / "request-1.tmp"
            # Write request + half of the completion line (no newline yet).
            f.write_text(t1_part1 + t1_done_line[:-15])
            since, cache = ts(30), speeds.OpenTurnCache(state_dir=Path(root) / "state", max_entries=2)
            self.addCleanup(cache.close)
            self.assertEqual(speeds.open_turns(Path(root), since, cache), [])
            off1 = cache[f].offset
            self.assertGreater(off1, 250000)
            # Finish the completion line and append a second turn; only new bytes past off1 are read.
            with open(f, "a") as fh:
                fh.write(t1_done_line[-15:] + event("37.000", "request", {"type": "response.create"})
                         + event("40.000", "response", completed(400, 50, "default", 12000, 9000)))
            turns = speeds.open_turns(Path(root), since, cache)
            self.assertEqual([(t["input_tokens"], t["output_tokens"]) for t in turns], [(10000, 300), (12000, 400)])
            self.assertEqual(cache[f].offset, f.stat().st_size)
            # Lossless SQLite store retains ALL active sessions without LRU eviction or byte-0 re-reads.
            for idx in (2, 3, 4):
                (folder / f"request-{idx}.tmp").write_text(event("38.000", "request", {"type": "response.create"}))
            speeds.open_turns(Path(root), since, cache)
            self.assertEqual(len(cache), 4)
            self.assertEqual(cache.evictions, 0)
            # Unified (dev, ino) keys: calling open_turns_summary on the same cache does NOT re-read unchanged files.
            with patch("builtins.open", side_effect=AssertionError("re-read unchanged spool file")):
                s = speeds.open_turns_summary(Path(root), since, cache)
            self.assertEqual((s["turns"], s["input_tokens"], s["output_tokens"]), (2, 22000, 700))

    def test_open_turns_resumes_mid_write_oversize_request_and_completed_lines(self):
        now = int(datetime.now(timezone.utc).timestamp())
        t_ask = datetime.fromtimestamp(now - 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t_done = datetime.fromtimestamp(now - 2, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        req_line = (f'Timestamp: {t_ask}\nEvent: websocket.request\n'
                    + json.dumps({"type": "response.create", "model": "gpt-6.1-sol", "input": "A" * 300000},
                                 separators=(",", ":")) + "\n")
        # Turn 1: 300 KiB "output" WITH a decoy nested "usage" BEFORE the real "response.usage" (split mid-usage!).
        done_tail_usage = (
            f'Timestamp: {t_done}\nEvent: websocket.response\n'
            + json.dumps({
                "tools": [{"name": "inspect", "schema": {"usage": {"input_tokens": 1, "output_tokens": 1}}}],
                "response": {
                    "model": "gpt-6.1-sol",
                    "output": [{"text": "B" * 300000, "usage": {"fake": True, "output_tokens": 0}}],
                    "usage": completed(420, 75, "default", 15000, 12000)["response"]["usage"],
                },
                "type": "response.completed",
            }, separators=(",", ":")) + "\n"
        )
        # Turn 2: "usage" BEFORE 300 KiB "output" containing a decoy nested "usage" (split mid-output before '\n').
        comp_early = completed(180, 25, "default", 5000, 3000)
        comp_early["response"]["output"] = [{"text": "C" * 300000, "usage": {"output_tokens": 999999}}]
        done_early_usage = (f'Timestamp: {t_done}\nEvent: websocket.response\n'
                            + json.dumps(comp_early, separators=(",", ":")) + "\n")
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "request-log-parts-websocket-timeline-split"
            folder.mkdir()
            f = folder / "request-1.tmp"
            oc = speeds.OpenTurnCache()
            self.addCleanup(oc.close)
            # 1. Split >256 KiB response.create line mid-write before its trailing '\n'.
            f.write_text(req_line[:-20])
            self.assertEqual(speeds.open_turns_summary(Path(root), now - 300, oc)["turns"], 0)
            # 2. Finish response.create and write >256 KiB response.completed split mid-"usage" before '\n'.
            with open(f, "a") as fh:
                fh.write(req_line[-20:] + done_tail_usage[:-45])
            self.assertEqual(speeds.open_turns_summary(Path(root), now - 300, oc)["turns"], 0)
            # 3. Flush the remaining 45 bytes + '\n' of Turn 1 and start Turn 2 split mid-output.
            with open(f, "a") as fh:
                fh.write(done_tail_usage[-45:] + req_line + done_early_usage[:-50])
            s3 = speeds.open_turns_summary(Path(root), now - 300, oc)
            self.assertEqual((s3["turns"], s3["input_tokens"], s3["cached_input_tokens"],
                              s3["output_tokens"], s3["reasoning_tokens"]),
                             (1, 15000, 12000, 420, 75))
            # 4. Finish Turn 2 -> both turns counted, decoy nested "usage" ignored, and long_state fully cleared.
            with open(f, "a") as fh:
                fh.write(done_early_usage[-50:])
            s4 = speeds.open_turns_summary(Path(root), now - 300, oc)
            self.assertEqual((s4["turns"], s4["input_tokens"], s4["cached_input_tokens"],
                              s4["output_tokens"], s4["reasoning_tokens"]),
                             (2, 20000, 15000, 600, 100))
            state = next(iter(oc.values()))
            self.assertIsNone(state.long_state)

    def test_open_turns_summary_exact_overlap_dedup_without_15s_or_2048_caps(self):
        now = int(datetime.now(timezone.utc).timestamp())
        # Old turn finished 200s ago (far past the old 15s overlap_seconds cap) + 2,500 turns (> old 2,048 cap).
        t_ask_old = datetime.fromtimestamp(now - 210, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t_done_old = datetime.fromtimestamp(now - 200, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "request-log-parts-websocket-timeline-dedup"
            folder.mkdir()
            lines = [
                f'Timestamp: {t_ask_old}\nEvent: websocket.request\n{{"type":"response.create"}}\n',
                f'Timestamp: {t_done_old}\nEvent: websocket.response\n'
                f'{json.dumps(completed(77, 10, "default", 1000, 500), separators=(",", ":"))}\n',
            ]
            # Add 2,500 more distinct turns in the last 60s.
            for i in range(2500):
                ms = (now - 60) * 1000 + i
                ask_dt = datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                done_dt = datetime.fromtimestamp((ms + 500) / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                lines.append(f'Timestamp: {ask_dt}\nEvent: websocket.request\n{{"type":"response.create"}}\n')
                lines.append(f'Timestamp: {done_dt}\nEvent: websocket.response\n'
                             f'{json.dumps(completed(10, 2, "default", 100, 50), separators=(",", ":"))}\n')
            (folder / "request-1.tmp").write_text("".join(lines))
            oc = speeds.OpenTurnCache(state_dir=Path(root) / "state")
            self.addCleanup(oc.close)
            self.assertEqual(oc.db.execute("PRAGMA cache_size").fetchone()[0], -512)
            self.assertEqual(oc.path.stat().st_mode & 0o777, 0o600)

            batch_sizes = []

            def all_stored(batch):
                batch_sizes.append(len(batch))
                return {t["key"] for t in batch}

            deduped = speeds.open_turns_summary(Path(root), now - 300, oc, check_stored=all_stored)
            self.assertEqual((deduped["turns"], deduped["input_tokens"], deduped["output_tokens"], deduped["recent_turns"]),
                             (0, 0, 0, []))
            self.assertTrue(all(sz <= 500 for sz in batch_sizes))
            self.assertEqual(sum(batch_sizes), 2501)

            # Plain-dict cache also supports check_stored losslessly.
            plain = {}
            deduped_plain = speeds.open_turns_summary(Path(root), now - 300, plain, check_stored=all_stored)
            self.assertEqual((deduped_plain["turns"], deduped_plain["output_tokens"]), (0, 0))

    def test_live_burn_ring_and_open_turns_summary_subtract_closed_sessions(self):
        ring = speeds.LiveBurnRing(slots=300)
        ring.add(1000, 100, 80, 20, 5)
        ring.add(1000, 200, 100, 30, 10)
        ring.add(1300, 50, 0, 10, 0)  # wraps slot 1000 % 300 -> replaces old second 1000
        self.assertEqual(ring.totals(1100), {"turns": 1, "input_tokens": 50, "cached_input_tokens": 0,
                                             "output_tokens": 10, "reasoning_tokens": 0})
        now = int(datetime.now(timezone.utc).timestamp())
        t_ask = datetime.fromtimestamp(now - 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t_done = datetime.fromtimestamp(now - 2, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        ev = (f'Timestamp: {t_ask}\nEvent: websocket.request\n{{"type":"response.create"}}\n'
              f'Timestamp: {t_done}\nEvent: websocket.response\n'
              f'{json.dumps(completed(300, 50, "default", 5000, 4000), separators=(",", ":"))}\n')
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "request-log-parts-websocket-timeline-sum"
            folder.mkdir()
            f = folder / "request-1.tmp"
            f.write_text(ev)
            oc = speeds.OpenTurnCache()
            s1 = speeds.open_turns_summary(Path(root), now - 300, oc, overlap_seconds=15)
            self.assertEqual((s1["turns"], s1["input_tokens"], s1["output_tokens"], len(s1["recent_turns"])),
                             (1, 5000, 300, 1))
            # Unchanged file does not double-count on second poll.
            s2 = speeds.open_turns_summary(Path(root), now - 300, oc, overlap_seconds=15)
            self.assertEqual((s2["turns"], s2["input_tokens"], s2["output_tokens"]), (1, 5000, 300))
            # When the session closes and its spool vanishes, its turns are subtracted from the ring.
            f.unlink()
            s3 = speeds.open_turns_summary(Path(root), now - 300, oc, overlap_seconds=15)
            self.assertEqual((s3["turns"], s3["input_tokens"], s3["output_tokens"], s3["recent_turns"]),
                             (0, 0, 0, []))

    def test_backfill_keyset_pagination_scopes_turn_speeds_per_page(self):
        aa, bb = "a" * 64, "b" * 64
        pages = [
            [{"trace_id": aa, "started_at": "2026-11-04 00:00:01.000", "size_bytes": "10"}],
            [{"trace_id": bb, "started_at": "2026-11-04 00:00:02.000", "size_bytes": "10"}],
        ]
        speed_queries, trace_cursors = [], []

        class IterDB:
            def iter_rows(self, sql, params=None):
                if "FROM turn_speeds" in sql:
                    speed_queries.append(params["ids"])
                    return iter([])
                trace_cursors.append(params)
                idx = len(trace_cursors) - 1
                return iter(pages[idx] if idx < len(pages) else [])

            def query(self, sql, params=None, data=None):
                if data is not None or "base64Encode(trace)" not in sql:
                    return b""
                return b"\n".join(tid.encode() + b"\t" + base64.b64encode(b"x")
                                  for tid in (aa, bb) if tid in params["ids"])

        with patch.object(speeds, "_KEYSET_LIMIT", 1), \
             patch.object(speeds, "turn_rows", lambda tr, raw, m, untimed=False: [{"trace_id": tr["trace_id"]}]):
            self.assertEqual(speeds.backfill(IterDB(), lambda _: {"ok": 1}), 2)
        self.assertEqual(speed_queries, [f"['{aa}']", f"['{bb}']"])
        self.assertEqual(trace_cursors[1], {"after_at": "2026-11-04 00:00:01.000", "after_id": aa})
