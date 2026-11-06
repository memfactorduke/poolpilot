import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import trace_chunks
from trace_chunks import ChunkIndex, bodies, compact, split, store
from traces import COLUMNS, _row, ingest_logs
from test_traces import SSE


def conversation(turns, prefix=b""):
    """A request body the way coding agents send it: every earlier message again, then the new one."""
    messages = [{"role": "user" if n % 2 else "assistant",
                 "content": [{"type": "text", "text": " ".join(
                     hashlib.sha256(f"{n}.{word}".encode()).hexdigest()[:2 + word % 9] for word in range(150 + n % 40))}]}
                for n in range(turns)]
    return prefix + json.dumps({"model": "m", "input": messages}, separators=(",", ":")).encode()


def unescape(field):
    return re.sub(rb"\\(.)", lambda m: {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"0": b"\0"}.get(m[1], m[1]), field)


def listed(value):
    return re.findall(r"'([^']*)'", value)


class FakeClickHouse:
    """Just enough of ClickHouse for the chunk store, its readers and the compactor."""

    def __init__(self):
        self.traces = []  # dicts with every column, plus "part"
        self.metadata = {}
        self.chunks = {}
        self.chunk_inserts = 0
        self.free = 1 << 40
        self.dropped, self.deleted = [], 0

    def rows(self, sql, params=None):
        params = params or {}
        legacy = [row for row in self.traces if not row["chunks"]]
        if "FROM system.disks" in sql:
            return [{"free_space": str(self.free)}]
        if "GROUP BY _part" in sql:
            parts, chunked = {}, {row["trace_id"] for row in self.traces if row["chunks"]}
            for row in legacy:
                part = parts.setdefault(row["part"], {"part": row["part"], "rows": 0, "bytes": 0, "total": 0})
                part["rows"] += 1
                part["total"] += int(row["size_bytes"])
                part["bytes"] += 0 if row["trace_id"] in chunked else int(row["size_bytes"])
            return sorted(parts.values(), key=lambda part: part["bytes"])
        if "SELECT length(trace) AS n" in sql:
            return [{"n": str(len(row["trace"]))} for row in legacy if row["trace_id"] == params["id"]][:1]
        if "SELECT count() AS n FROM traces WHERE _part" in sql:
            return [{"n": str(sum(row["part"] == params["p"] for row in self.traces))}]
        if "WHERE _part = {p:String}" in sql:
            return [{"trace_id": row["trace_id"], "size_bytes": row["size_bytes"]}
                    for row in legacy if row["part"] == params["p"]]
        if "FROM trace_metadata FINAL" in sql:
            return [dict(self.metadata[trace_id]) for trace_id in listed(params["ids"]) if trace_id in self.metadata]
        if "SELECT count() AS n" in sql:
            ids = set(listed(params["ids"]))
            return [{"n": str(sum(row["trace_id"] in ids for row in legacy))}]
        raise AssertionError(sql)

    def query(self, sql, params=None, data=None):
        params = params or {}
        if sql.startswith("INSERT INTO trace_chunks"):
            self.chunk_inserts += 1
            for line in data.splitlines():
                value, day, piece = line.split(b"\t")
                self.chunks[value.decode()] = unescape(piece)
            return b""
        if sql.startswith("INSERT INTO traces"):
            columns = re.search(r"\(([^)]*)\)", sql)[1].split(", ")
            for line in data.splitlines():
                row = dict(zip(columns, (unescape(field) for field in line.split(b"\t"))))
                row = {key: value if key == "trace" else value.decode() for key, value in row.items()}
                row["chunks"] = listed(row["chunks"])
                self.traces.append({**row, "part": "new"})
            return b""
        if sql.startswith("ALTER TABLE traces DROP PART"):
            part = re.search(r"'([^']+)'", sql)[1]
            self.dropped.append(part)
            self.traces = [row for row in self.traces if row["part"] != part]
            return b""
        if sql.startswith("ALTER TABLE traces DELETE"):
            self.deleted += 1
            ids = set(listed(sql))
            self.traces = [row for row in self.traces if row["chunks"] or row["trace_id"] not in ids]
            return b""
        if "FROM trace_chunks" in sql:
            return b"\n".join(value.encode() + b"\t" + base64.b64encode(self.chunks[value])
                              for value in listed(params["h"]) if value in self.chunks)
        if "AND notEmpty(chunks) LIMIT 1 BY" in sql:
            ids = listed(params["ids"])
            return b"\n".join(row["trace_id"].encode() + b"\t" + ",".join(row["chunks"]).encode()
                              for row in self.traces if row["trace_id"] in ids and row["chunks"])
        if "base64Encode(substring(trace" in sql:
            offset, length = map(int, re.search(r"substring\(trace, (\d+), (\d+)\)", sql).groups())
            row = next(row for row in self.traces if row["trace_id"] == params["id"] and not row["chunks"])
            return base64.b64encode(row["trace"][offset - 1:offset - 1 + length]) + b"\n"
        if "arrayStringConcat(chunks" in sql:
            ids = listed(params["ids"])
            picked = {}
            for row in self.traces:  # chunked rows win, as in the real query
                if row["trace_id"] in ids and (row["trace_id"] not in picked or row["chunks"]):
                    picked[row["trace_id"]] = row
            return b"\n".join(row["trace_id"].encode() + b"\t" + ",".join(row["chunks"]).encode() + b"\t" +
                              (base64.b64encode(row["trace"]) if not row["chunks"] else b"")
                              for row in picked.values())
        if "base64Encode(trace)" in sql:
            ids = listed(params["ids"])
            return b"\n".join(row["trace_id"].encode() + b"\t" + base64.b64encode(row["trace"])
                              for row in self.traces if row["trace_id"] in ids and not row["chunks"])
        raise AssertionError(sql)


class SplitTest(unittest.TestCase):
    def test_chunks_join_back_exactly(self):
        for raw in (b"", b"x", conversation(30), SSE + b"\xff\x00" * 5000, b"A" * (3 * trace_chunks.MAX_CHUNK + 5)):
            pieces = split(raw)
            self.assertEqual(b"".join(pieces), raw)
            self.assertTrue(all(len(piece) <= trace_chunks.MAX_CHUNK for piece in pieces))

    def test_a_longer_conversation_reuses_the_earlier_turns_chunks(self):
        earlier = {trace_chunks.digest(piece): len(piece) for piece in split(conversation(40))}
        later = split(conversation(41, prefix=b"=== API REQUEST 1 ===\nBody:\n"))
        shared = sum(len(piece) for piece in later if trace_chunks.digest(piece) in earlier)
        self.assertGreater(shared / sum(map(len, later)), 0.8)  # all but the edges and the new message


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.index = ChunkIndex(self.root.name)
        self.db = FakeClickHouse()

    def tearDown(self):
        self.index.db.close()
        self.root.cleanup()

    def save(self, trace_id, raw, started_at):
        hashes = store(self.db, self.index, raw, started_at)
        self.db.traces.append({"trace_id": trace_id, "trace": b"", "chunks": hashes, "part": "new"})

    def test_only_new_chunks_are_stored_and_both_traces_read_back(self):
        first, second = conversation(40), conversation(41)
        self.save("1" * 64, first, "2026-11-06 01:00:00.000")
        stored = sum(map(len, self.db.chunks.values()))
        self.save("2" * 64, second, "2026-11-06 01:01:00.000")
        self.assertLess(sum(map(len, self.db.chunks.values())) - stored, len(second) * 0.15)
        self.assertEqual(bodies(self.db, ["1" * 64, "2" * 64, "not-an-id"]), {"1" * 64: first, "2" * 64: second})

    def test_chunks_older_than_the_reuse_window_are_stored_again(self):
        raw = conversation(10)
        self.save("1" * 64, raw, "2026-11-01 23:59:59.000")
        inserts = self.db.chunk_inserts
        self.save("2" * 64, raw, f"2026-11-0{1 + trace_chunks.REUSE_DAYS} 08:00:00.000")
        self.assertEqual(self.db.chunk_inserts, inserts, "inside the window: nothing new")
        self.save("3" * 64, raw, f"2026-11-0{2 + trace_chunks.REUSE_DAYS} 08:00:00.000")
        self.assertEqual(self.db.chunk_inserts, inserts + 1, "past the window: stored again")
        self.index.prune(dt.date(2026, 11, 4) + dt.timedelta(days=trace_chunks.CHUNK_DAYS))
        self.assertEqual(self.index.reusable(set(self.db.chunks), dt.date(2026, 11, 4)), set(),
                         "ClickHouse has dropped them, so the index forgets them")

    def test_a_dropped_chunk_reads_as_a_gap_instead_of_failing(self):
        raw = conversation(40)
        self.save("1" * 64, raw, "2026-11-06")
        self.db.chunks.pop(next(iter(self.db.chunks)))
        self.assertIn(trace_chunks.MISSING, bodies(self.db, ["1" * 64])["1" * 64])

    def test_ingested_trace_reads_back_as_its_redacted_body(self):
        logs = Path(self.root.name) / "logs"
        logs.mkdir()
        body = SSE.replace(b'"input":"literal secret-shaped body text"', b'"input":' + conversation(20)[30:-1])
        (logs / "v1-responses-2026-11-04T000102-qwe.log").write_bytes(body)
        self.assertEqual(ingest_logs(self.db, logs, Path(self.root.name) / "state", index=self.index), (1, 0))
        [row] = self.db.traces
        self.assertEqual(row["trace"], b"")
        self.assertGreater(len(row["chunks"]), 1)
        self.assertEqual(bodies(self.db, [row["trace_id"]])[row["trace_id"]],
                         _row("v1-responses-2026-11-04T000102-qwe.log", body, 0)["trace"])


class CompactTest(unittest.TestCase):
    def test_whole_traces_become_chunks_keep_their_metadata_and_lose_the_whole_copy(self):
        db = FakeClickHouse()
        columns = [column for column in COLUMNS if column not in ("trace", "chunks")]
        originals = {}
        for n in range(6):
            trace_id = f"{n:064x}"
            raw = conversation(30 + n)
            originals[trace_id] = raw
            base = {column: "0" for column in columns}
            base.update(trace_id=trace_id, started_at=f"2026-11-04 0{n}:00:00.000", size_bytes=str(len(raw)),
                        model="gpt", user_agent="codex\ttab")
            # The legacy row predates the turn-count backfill, which only rewrote trace_metadata.
            db.traces.append({**base, "ingested_at": "2026-11-04 09:00:00.000", "trace": raw, "chunks": [],
                              "part": "p_small" if n < 2 else "p_big"})
            if n != 5:  # no metadata row: the compactor must leave this trace alone
                db.metadata[trace_id] = {**base, "ingested_at": "2026-11-04 09:00:00.000", "turns": "3"}
        db.free = 0
        waits = []
        slicing = patch.multiple(trace_chunks, _SLICE_FROM=len(originals[f"{3:064x}"]) - 1, _SLICE_BYTES=4096)
        slicing.start()
        self.addCleanup(slicing.stop)  # traces 3 and up are read in 4 KiB slices
        with tempfile.TemporaryDirectory() as root:
            index = ChunkIndex(root)

            def wait(seconds):
                waits.append(seconds)
                db.free = 1 << 40

            real_query = db.query

            def lossy_query(sql, params=None, data=None):
                if sql.startswith("INSERT INTO trace_chunks") and b"\t2026-11-04\t" in (data or b"") and not lost:
                    lost.append(True)  # this insert "succeeds" but one chunk never lands
                    data = b"\n".join(data.splitlines()[:-1])  # the first trace's own tail
                return real_query(sql, params, data)
            lost = []
            full = [True]

            def full_disk_query(sql, params=None, data=None):
                if sql.startswith("INSERT INTO traces") and full:
                    full.pop()
                    raise OSError("NOT_ENOUGH_SPACE")  # the first write fails; the part is tried again
                return lossy_query(sql, params, data)
            db.query = full_disk_query
            compact(db, index, COLUMNS, log=lambda line: None, wait=wait)
            self.assertEqual(len([row for row in db.traces if not row["chunks"]]), 2,
                             "the trace that didn't read back, and the one without metadata, keep their whole copy")
            index.db.execute("DELETE FROM chunks")  # forget, so the rerun stores the chunk again
            chunked = sum(bool(row["chunks"]) for row in db.traces)
            compact(db, index, COLUMNS, log=lambda line: None, wait=wait)
            self.assertEqual(sum(bool(row["chunks"]) for row in db.traces), chunked + 1,
                             "the rerun rewrites only the trace that didn't read back")
            index.db.close()
        self.assertEqual(waits[:1], [15], "waits for room before writing")
        self.assertEqual(db.dropped, ["p_small"], "a part converted whole is dropped")
        self.assertGreater(db.deleted, 0, "rows of a part that isn't fully converted are deleted one by one")
        legacy = [row["trace_id"] for row in db.traces if not row["chunks"]]
        self.assertEqual(legacy, [f"{5:064x}"])
        chunked = {row["trace_id"]: row for row in db.traces if row["chunks"]}
        self.assertEqual(len(chunked), 5)
        self.assertEqual({row["turns"] for row in chunked.values()}, {"3"})
        self.assertEqual({row["ingested_at"] for row in chunked.values()}, {"2026-11-04 09:00:00.000"})
        self.assertEqual(chunked[f"{1:064x}"]["user_agent"], "codex\ttab")
        self.assertEqual(bodies(db, list(originals)), originals)
        self.assertLess(sum(map(len, db.chunks.values())), sum(map(len, list(originals.values())[:5])) * 0.35)


if __name__ == "__main__":
    unittest.main()


class CompactGiveUpTest(unittest.TestCase):
    def test_a_part_that_keeps_failing_is_left_whole_and_the_rest_still_compact(self):
        db = FakeClickHouse()
        columns = [column for column in COLUMNS if column not in ("trace", "chunks")]
        for n, part in enumerate(("p_bad", "p_good")):
            trace_id, raw = f"{n:064x}", conversation(20 + n)
            base = {**{column: "0" for column in columns}, "trace_id": trace_id, "size_bytes": str(len(raw)),
                    "started_at": "2026-11-04 01:00:00.000", "ingested_at": "2026-11-04 09:00:00.000"}
            db.traces.append({**base, "trace": raw, "chunks": [], "part": part})
            db.metadata[trace_id] = dict(base)
        real_query = db.query

        def failing_query(sql, params=None, data=None):
            if "base64Encode(trace)" in sql and f"{0:064x}" in params.get("ids", ""):
                raise OSError("MEMORY_LIMIT_EXCEEDED")
            return real_query(sql, params, data)
        db.query = failing_query
        with tempfile.TemporaryDirectory() as root:
            index = ChunkIndex(root)
            compact(db, index, COLUMNS, log=lambda line: None, wait=lambda seconds: None)
            index.db.close()
        self.assertEqual([(row["part"], bool(row["chunks"])) for row in db.traces], [("p_bad", False), ("new", True)])

    def test_a_trace_too_big_to_read_stays_whole_and_its_neighbours_compact(self):
        db = FakeClickHouse()
        columns = [column for column in COLUMNS if column not in ("trace", "chunks")]
        for n in range(3):
            trace_id, raw = f"{n:064x}", conversation(20 + n) * (4 if n == 0 else 1)
            base = {**{column: "0" for column in columns}, "trace_id": trace_id, "size_bytes": str(len(raw)),
                    "started_at": "2026-11-04 01:00:00.000", "ingested_at": "2026-11-04 09:00:00.000"}
            db.traces.append({**base, "trace": raw, "chunks": [], "part": "p_mixed"})
            db.metadata[trace_id] = dict(base)
        real_query = db.query

        def capped_query(sql, params=None, data=None):
            if "substring(trace" in sql:
                raise OSError("MEMORY_LIMIT_EXCEEDED")
            return real_query(sql, params, data)
        db.query = capped_query
        with tempfile.TemporaryDirectory() as root, patch.object(trace_chunks, "_SLICE_FROM", len(conversation(22)) + 1):
            index = ChunkIndex(root)
            compact(db, index, COLUMNS, log=lambda line: None, wait=lambda seconds: None)
            index.db.close()
        self.assertEqual(sorted((row["trace_id"][-1], bool(row["chunks"])) for row in db.traces),
                         [("0", False), ("1", True), ("2", True)])
