import base64
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

from trace_chunks import (
    ChunkIndex, ChunkWriter, IMAGE_QUALITY, ImageShrinker, bodies, convert, cut,
    digest, iter_body_chunks, read_tail_chunks, store,
)
from traces import COLUMNS, error_reason

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
listed = lambda v: re.findall(r"'([^']*)'", v)  # noqa: E731
unescape = lambda f: re.sub(rb"\\(.)", lambda m: {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"0": b"\0"}.get(m[1], m[1]), f)  # noqa: E731
conversation = lambda turns: json.dumps([{"i": n, "t": hashlib.sha256(str(n).encode()).hexdigest() * 20} for n in range(turns)], separators=(",", ":")).encode()  # noqa: E731


class FakeClickHouse:
    def __init__(self):
        self.traces, self.metadata, self.data = [], {}, {}

    def rows(self, sql, params=None):
        if "max(id)" in sql:
            return [{"id": str(max(self.data, default=0))}]
        if "GROUP BY" in sql:
            return [{"trace_id": r["trace_id"], "size": r["size_bytes"], "has_new": "0", "hashed": "0"}
                    for r in sorted(self.traces, key=lambda r: r["started_at"]) if not r["chunk_ids"]]
        return [dict(self.metadata[t]) for t in listed(params["ids"]) if t in self.metadata]

    def query(self, sql, params=None, data=None):
        if "INTO trace_chunk_data" in sql:
            self.data.update((int(k), unescape(v)) for k, v in (l.split(b"\t") for l in data.splitlines()))
            return b""
        if "INTO traces" in sql:
            cols = re.search(r"\(([^)]*)\)", sql)[1].split(", ")
            for line in data.splitlines():
                r = dict(zip(cols, (unescape(f).decode() for f in line.split(b"\t"))))
                r["chunk_ids"] = json.loads(r["chunk_ids"])
                self.traces.append(r)
            return b""
        if sql.startswith("DELETE FROM traces"):
            ids, new = set(listed(params["ids"])), "notEmpty(chunk_ids)" in sql
            self.traces = [r for r in self.traces if r["trace_id"] not in ids or bool(r["chunk_ids"]) != new]
            return b""
        if "FROM trace_chunk_data" in sql:
            return b"\n".join(b"%d\t%s" % (k, base64.b64encode(self.data[k]))
                              for k in json.loads(params["ids"]) if k in self.data)
        if "notEmpty(chunks)" in sql:
            return b""
        ids, want_new = set(listed(params["ids"])), "notEmpty(chunk_ids)" in sql
        return b"\n".join(
            r["trace_id"].encode() + b"\t" + (",".join(map(str, r["chunk_ids"])).encode() if want_new else base64.b64encode(r["trace"]))
            for r in self.traces if r["trace_id"] in ids and bool(r["chunk_ids"]) == want_new
        )


@unittest.skipUnless(ImageShrinker().sips, "needs macOS sips")
class ImageShrinkerTest(unittest.TestCase):
    def test_a_png_becomes_a_smaller_avif_and_is_remembered(self):
        w, h = 192, 128
        rows = b"".join(b"\x00" + bytes(v for x in range(w) for v in (x * 255 // w, y * 255 // h, (x + y) % 256)) for y in range(h))
        ck = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))  # noqa: E731
        img = PNG[:8] + ck(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ck(b"IDAT", zlib.compress(rows, 0)) + ck(b"IEND", b"")
        shrinker, original = ImageShrinker(), base64.b64encode(img)
        smaller = shrinker(original)
        self.assertIn(b"ftypavif", base64.b64decode(smaller)[:32])
        self.assertLess(len(smaller), len(original) / 4)
        with patch.object(shrinker, "_encode", side_effect=AssertionError("encoded again")):
            self.assertEqual(shrinker(original), smaller)
        self.assertEqual(ImageShrinker()(original), smaller)

    def test_sips_uses_posix_spawn_and_sqlite_shrunk_images_replays_zero_ram(self):
        w, h = 192, 128
        rows = b"".join(b"\x00" + bytes(v for x in range(w) for v in (x * 255 // w, y * 255 // h, (x + y) % 256)) for y in range(h))
        ck = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))  # noqa: E731
        img = PNG[:8] + ck(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ck(b"IDAT", zlib.compress(rows, 0)) + ck(b"IEND", b"")
        original = base64.b64encode(img)
        payload = b"prefix data:image/png;base64," + original + b" suffix\n"
        with tempfile.TemporaryDirectory() as td:
            idx = ChunkIndex(td)
            self.addCleanup(idx.close)
            self.assertEqual(idx.db.execute("PRAGMA cache_size").fetchone()[0], -512)
            db = FakeClickHouse()
            sh1 = ImageShrinker(index=idx)
            with patch("_posixsubprocess.fork_exec", side_effect=AssertionError("subprocess fell back to fork()")):
                ids1, body1 = store(db, idx, payload, shrink=sh1, return_body=False)
            self.assertEqual(body1, b"")
            self.assertEqual(idx.get_shrunk(hashlib.blake2b(original, digest_size=16).digest())[0], 1)
            # A brand-new shrinker (empty RAM LRU, simulating restart) replays directly from SQLite without sips.
            sh2 = ImageShrinker(index=idx)
            with patch.object(sh2, "_encode", side_effect=AssertionError("should replay from SQLite")), \
                 patch.object(sh2, "_encode_stream_pieces", side_effect=AssertionError("should replay from SQLite")):
                ids2, _ = store(db, idx, payload, shrink=sh2, return_body=False)
            self.assertEqual(ids1, ids2)
            db.traces.append({"trace_id": "2" * 64, "chunk_ids": ids2})
            rebuilt = bodies(db, ["2" * 64])["2" * 64]
            self.assertIn(b"image/avif;base64,", rebuilt)
            self.assertNotIn(original, rebuilt)


class ChunkStoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.index = ChunkIndex(self.root.name)
        self.db = FakeClickHouse()
        self.addCleanup(self.root.cleanup)
        self.addCleanup(self.index.db.close)

    def test_a_lost_index_never_hands_out_an_id_clickhouse_holds(self):
        first = conversation(10)
        ids, _ = store(self.db, self.index, first, lambda _: None)
        self.db.traces.append({"trace_id": "1" * 64, "chunk_ids": ids})
        before = max(self.db.data)
        with tempfile.TemporaryDirectory() as other:
            fresh = ChunkIndex(other)
            store(self.db, fresh, conversation(11), lambda _: None)
            fresh.db.close()
        self.assertGreater(len(self.db.data), before)
        self.assertEqual(sorted(self.db.data), list(range(1, len(self.db.data) + 1)))
        self.assertEqual(bodies(self.db, ["1" * 64])["1" * 64], first)

    def test_a_new_row_that_reads_back_wrong_is_deleted_and_the_trace_tried_again(self):
        avif = lambda run: b"AAAAHGZ0eXBhdmlm" + run[-8:]  # noqa: E731
        cols = [c for c in COLUMNS if c not in ("trace", "chunks", "chunk_ids")]
        originals, expected = {}, {}
        for n in range(2):
            tid, img = f"{n:064x}", base64.b64encode(PNG + bytes([n]) * 2000)
            raw = conversation(10 + n) + b"data:image/png;base64," + img
            originals[tid], expected[tid] = raw, raw.replace(b"image/png;base64," + img, b"image/avif;base64," + avif(img))
            base = {**{c: "0" for c in cols}, "trace_id": tid, "started_at": str(n),
                    "size_bytes": str(len(raw)), "user_agent": "codex\ttab", "ingested_at": "1"}
            self.db.traces.append({**base, "trace": raw, "chunk_ids": []})
            self.db.metadata[tid] = base
        real_query, lost = self.db.query, []

        def lossy_query(sql, params=None, data=None):
            if "INTO trace_chunk_data" in sql and not lost:
                lost.append(True)
                data = b"\n".join(l for l in data.splitlines() if b"AAAAHGZ0eXBhdmlm" not in l)
            return real_query(sql, params, data)

        self.db.query = lossy_query
        run = lambda: convert(self.db, self.index, COLUMNS, log=lambda _: None, shrink=avif)  # noqa: E731
        self.assertEqual(run(), (1, 1))
        self.assertEqual(sorted((r["trace_id"][-1], bool(r["chunk_ids"])) for r in self.db.traces), [("0", False), ("1", True)])
        self.assertEqual(bodies(self.db, [f"{0:064x}"])[f"{0:064x}"], originals[f"{0:064x}"])
        self.index.db.execute("DELETE FROM stored")
        self.index.db.commit()
        self.assertEqual(run(), (1, 0))
        self.assertEqual(bodies(self.db, list(originals)), expected)

    def test_image_shrinker_budget_bounds_positive_and_negative_entries(self):
        sh = ImageShrinker(budget=4096, sips="/usr/bin/sips", index=self.index)
        sh._encode = lambda _: None
        for i in range(200):
            self.assertIsNone(sh(f"neg-{i}".encode()))
        self.assertLessEqual(sh.size, 4096)
        self.assertLessEqual(len(sh.cache), 4096 // 192)
        # Negative hit persisted in SQLite avoids re-encoding even after hot LRU eviction.
        with patch.object(sh, "_encode", side_effect=AssertionError("re-encoded negative hit")):
            self.assertIsNone(sh(b"neg-0"))
        # Oversized positive result (> budget) is not stuffed into the hot RAM LRU.
        sh2 = ImageShrinker(budget=1024, sips="/usr/bin/sips")
        sh2._encode = lambda _: b"x" * 2048
        self.assertEqual(sh2(b"big-img"), b"x" * 2048)
        self.assertEqual(len(sh2.cache), 0)

    def test_streaming_chunk_writer_iter_body_chunks_and_read_tail_chunks(self):
        raw = conversation(18) + b"\n=== RESPONSE ===\nStatus: 429\n\n" + json.dumps({"error": {"message": "slow down"}}).encode()
        expected = cut(raw, lambda _: None)
        writer = ChunkWriter(self.db, self.index, shrink=lambda _: None, return_body=False, flush_bytes=65536)
        for off in range(0, len(raw), 509):
            writer.feed(raw[off:off + 509])
        cids, body = writer.finish()
        writer.close()
        self.assertEqual(body, b"")
        self.assertEqual(len(cids), len(expected))

        tid = "a" * 64
        self.db.traces.append({"trace_id": tid, "chunk_ids": cids, "started_at": "2026-12-23 00:00:00.000"})
        fetched_batches = []

        class StreamingMockCH:
            def __init__(self, inner):
                self.inner = inner

            def rows(self, sql, params=None):
                if "SELECT chunk_ids FROM traces" in sql:
                    return [{"chunk_ids": [str(c) for c in cids]}] if params["id"] == tid else []
                if "SELECT chunks FROM traces" in sql or "length(trace)" in sql:
                    return []
                if "FROM trace_chunk_data" in sql:
                    want = json.loads(params["ids"])
                    fetched_batches.append(want)
                    return [{"id": str(k), "data": base64.b64encode(self.inner.data[k]).decode()}
                            for k in want if k in self.inner.data]
                return []

            def iter_rows(self, sql, params=None):
                yield from self.rows(sql, params)

        # Streaming via iter_rows and fallback via rows() both reconstruct exact bytes.
        for mock in (StreamingMockCH(self.db), type("RowsOnlyCH", (), {"rows": StreamingMockCH(self.db).rows})()):
            streamed = b"".join(iter_body_chunks(tid, mock, started_at="2026-12-23 00:00:00.000", batch_bytes=65536))
            self.assertEqual(streamed, raw)

        # read_tail_chunks fetches only the last 2 chunks.
        fetched_batches.clear()
        tail = read_tail_chunks(tid, StreamingMockCH(self.db), max_chunks=2)
        self.assertEqual(fetched_batches, [sorted(set(cids[-2:]))])
        self.assertIn(b"slow down", tail)

        # Legacy whole-body sliced streaming & tail read.
        whole_tid = "b" * 64
        whole_body = b"X" * 150000 + b"\n=== RESPONSE ===\nStatus: 500\n\n{\"error\":\"boom\"}"

        class WholeMockCH:
            def rows(self, sql, params=None):
                if "length(trace)" in sql:
                    return [{"n": str(len(whole_body))}]
                if "substring(trace," in sql:
                    m = re.search(r"substring\(trace,\s*(\d+),\s*(\d+)\)", sql)
                    start, length = int(m.group(1)) - 1, int(m.group(2))
                    return [{"data": base64.b64encode(whole_body[start:start + length]).decode()}]
                return []

        self.assertEqual(b"".join(iter_body_chunks(whole_tid, WholeMockCH(), batch_bytes=65536)), whole_body)
        self.assertIn(b"boom", read_tail_chunks(whole_tid, WholeMockCH(), tail_bytes=4096))

    def test_convert_keyset_pagination_and_sliced_streaming(self):
        import trace_chunks
        cols = [c for c in COLUMNS if c not in ("trace", "chunks", "chunk_ids")]
        tid = "c" * 64
        big_raw = conversation(25)
        base = {**{c: "0" for c in cols}, "trace_id": tid, "started_at": "2026-12-23 00:00:00.000",
                "size_bytes": str(len(big_raw)), "ingested_at": "1"}
        self.db.traces.append({**base, "trace": big_raw, "chunk_ids": []})
        self.db.metadata[tid] = base

        real_rows, real_query = self.db.rows, self.db.query

        def slice_rows(sql, params=None):
            if "length(trace)" in sql:
                return [{"n": str(len(big_raw))}]
            return real_rows(sql, params)

        def slice_query(sql, params=None, data=None):
            if "substring(trace," in sql:
                m = re.search(r"substring\(trace,\s*(\d+),\s*(\d+)\)", sql)
                start, length = int(m.group(1)) - 1, int(m.group(2))
                return base64.b64encode(big_raw[start:start + length]) + b"\n"
            return real_query(sql, params, data)

        self.db.rows, self.db.query = slice_rows, slice_query
        with patch.object(trace_chunks, "_SLICE_FROM", 1024), patch.object(trace_chunks, "_SLICE_BYTES", 4096):
            done, left = convert(self.db, self.index, COLUMNS, log=lambda _: None, shrink=lambda _: None)
        self.assertEqual((done, left), (1, 0))
        self.assertEqual(bodies(self.db, [tid])[tid], big_raw)

    def test_transient_sips_failure_does_not_poison_cache_and_shrunk_images_keys_by_quality_with_migration(self):
        # 1. Backward-compatible schema migration from legacy 4-column shrunk_images table.
        legacy_hash = digest(b"legacy-img")
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "trace-chunks.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE shrunk_images ("
                "input_hash BLOB PRIMARY KEY, status INTEGER NOT NULL, "
                "chunk_hashes BLOB NOT NULL DEFAULT X'', avif_sha256 BLOB NOT NULL DEFAULT X''"
                ") WITHOUT ROWID"
            )
            conn.execute("INSERT INTO shrunk_images VALUES (?, 1, ?, ?)", (legacy_hash, b"\x01" * 16, b"\x02" * 32))
            conn.commit()
            conn.close()

            migrated = ChunkIndex(td)
            self.addCleanup(migrated.close)
            self.assertEqual(migrated.get_shrunk(legacy_hash), (1, [b"\x01" * 16], b"\x02" * 32))
            self.assertIsNone(migrated.get_shrunk(legacy_hash, quality=60))
            migrated.remember_shrunk(legacy_hash, False, quality=60)
            self.assertEqual(migrated.get_shrunk(legacy_hash, quality=60)[0], 0)
            self.assertEqual(migrated.get_shrunk(legacy_hash, quality=IMAGE_QUALITY)[0], 1)

        # 2. Transient OSError/TimeoutExpired must NOT write status=0 to SQLite or RAM LRU; deterministic non-shrinkable DOES.
        valid_b64 = base64.b64encode(PNG + b"\x00" * 2400)
        bad_b64 = b"iVBORw0KGgo" + b"A" * 2002  # len=2013 (not divisible by 4) -> deterministic bad base64
        bigger_b64 = base64.b64encode(PNG + b"\x01" * 2400)
        sh = ImageShrinker(quality=75, sips="/usr/bin/sips", index=self.index)
        with patch.object(sh, "_run_sips", side_effect=subprocess.TimeoutExpired(cmd=["sips"], timeout=120)):
            self.assertIsNone(sh(valid_b64))
        self.assertIsNone(self.index.get_shrunk(digest(valid_b64), quality=75))
        self.assertEqual(len(sh.cache), 0)

        # Same transient guarantee in streaming ChunkWriter path.
        payload = b"prefix data:image/png;base64," + valid_b64 + b" suffix\n"
        with patch.object(sh, "_run_sips", side_effect=OSError("transient ENOMEM")):
            store(self.db, self.index, payload, shrink=sh, return_body=False)
        self.assertIsNone(self.index.get_shrunk(digest(valid_b64), quality=75))

        # Recovery succeeds once sips works again.
        def fake_sips(_src, target):
            Path(target).write_bytes(b"\x00\x00\x00\x1cftypavif" + b"x" * 100)

        with patch.object(sh, "_run_sips", side_effect=fake_sips):
            shrunk = sh(valid_b64)
        self.assertIsNotNone(shrunk)
        self.assertLess(len(shrunk), len(valid_b64))

        # Deterministic bad base64 caches status=0 for quality=75, leaving quality=90 unaffected.
        self.assertIsNone(sh(bad_b64))
        self.assertEqual(self.index.get_shrunk(digest(bad_b64), quality=75)[0], 0)
        self.assertIsNone(self.index.get_shrunk(digest(bad_b64), quality=90))

        # Deterministic AVIF >= original also caches status=0 for quality=75.
        def fake_bigger_sips(_src, target):
            Path(target).write_bytes(b"Z" * len(bigger_b64))

        with patch.object(sh, "_run_sips", side_effect=fake_bigger_sips):
            self.assertIsNone(sh(bigger_b64))
        self.assertEqual(self.index.get_shrunk(digest(bigger_b64), quality=75)[0], 0)
        self.assertIsNone(self.index.get_shrunk(digest(bigger_b64), quality=90))

    def test_read_tail_chunks_scans_backward_until_response_marker(self):
        # Build 12 distinct 3 KiB chunks: 6 request chunks, then === RESPONSE === across 6 trailing chunks.
        req_chunks = [f"REQ-{i}-".encode() + (b"r" * 3000) + b"\n" for i in range(6)]
        resp_chunks = [
            b"=== RESPONSE ===\nStatus: 429\n\n{\"error\":{\"message\":\"upstream rate limited\"}}\n" + b"a" * 2800 + b"\n",
            *[f"data: {{\"chunk\":{i},\"pad\":\"{'z' * 2900}\"}}\n".encode() for i in range(5)],
        ]
        all_chunks = req_chunks + resp_chunks
        cids = list(range(1, len(all_chunks) + 1))
        chunk_map = dict(zip(cids, all_chunks))
        tid = "d" * 64
        fetched = []

        class MultiChunkCH:
            def iter_rows(self, sql, params=None):
                if "SELECT chunk_ids FROM traces" in sql:
                    yield {"chunk_ids": cids}
                elif "FROM trace_chunk_data" in sql:
                    want = json.loads(params["ids"])
                    fetched.append(want)
                    for k in want:
                        yield {"id": str(k), "data": base64.b64encode(chunk_map[k]).decode()}

        # With max_chunks=2, last 2 chunks miss === RESPONSE ===; backward scan fetches until chunk 7 and stops!
        tail = read_tail_chunks(tid, MultiChunkCH(), max_chunks=2, tail_bytes=262144)
        self.assertEqual(error_reason(tail), "upstream rate limited")
        # Never fetched earlier request chunks (1..6)!
        all_fetched_ids = {cid for batch in fetched for cid in batch}
        self.assertTrue(all_fetched_ids.isdisjoint(set(range(1, 7))))
        self.assertIn(7, all_fetched_ids)

        # Legacy hash-keyed chunks also scan backward until === RESPONSE ===.
        hashes = [f"{i:032x}" for i in cids]
        hash_map = dict(zip(hashes, all_chunks))
        fetched_hashes = []

        class HashedCH:
            def iter_rows(self, sql, params=None):
                if "SELECT chunk_ids FROM traces" in sql:
                    return
                if "SELECT chunks FROM traces" in sql:
                    yield {"chunks": hashes}
                elif "FROM trace_chunks" in sql:
                    want = listed(params["h"])
                    fetched_hashes.append(want)
                    for h in want:
                        yield {"hash": h, "data": base64.b64encode(hash_map[h]).decode()}

        tail_h = read_tail_chunks(tid, HashedCH(), max_chunks=2, tail_bytes=262144)
        self.assertEqual(error_reason(tail_h), "upstream rate limited")
        all_fetched_h = {h for batch in fetched_hashes for h in batch}
        self.assertTrue(all_fetched_h.isdisjoint(set(hashes[:6])))
