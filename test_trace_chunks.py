import base64
import hashlib
import json
from pathlib import Path
import re
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

import trace_chunks
from trace_chunks import ChunkIndex, ImageShrinker, bodies, convert, cut, split, store
from traces import COLUMNS, _row, ingest_logs
from test_traces import SSE

KEEP = lambda blob: None  # noqa: E731 - store's shrink that leaves images alone


def conversation(turns, prefix=b""):
    """A request body the way coding agents send it: every earlier message again, then the new one."""
    messages = [{"role": "user" if n % 2 else "assistant",
                 "content": [{"type": "text", "text": " ".join(
                     hashlib.sha256(f"{n}.{word}".encode()).hexdigest()[:2 + word % 9] for word in range(150 + n % 40))}]}
                for n in range(turns)]
    return prefix + json.dumps({"model": "m", "input": messages}, separators=(",", ":")).encode()


def blob(seed, size, head=b""):
    """Base64 that looks like an encoded file starting with `head`."""
    noise = b"".join(hashlib.sha256(f"{seed}.{n}".encode()).digest() for n in range(size // 32 + 1))
    return base64.b64encode(head + noise)[:size]


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"  # every PNG starts with its IHDR chunk


def png(width=192, height=128):
    """A real PNG of a smooth gradient, which AVIF encodes far smaller."""
    rows = b"".join(b"\x00" + bytes(value for x in range(width)
                                    for value in (x * 255 // width, y * 255 // height, (x + y) % 256))
                    for y in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return PNG[:8] + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 0)) + chunk(b"IEND", b"")


def unescape(field):
    return re.sub(rb"\\(.)", lambda m: {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"0": b"\0"}.get(m[1], m[1]), field)


def listed(value):
    return re.findall(r"'([^']*)'", value)


class FakeClickHouse:
    """Just enough of ClickHouse for the chunk store, its readers and the converter."""

    def __init__(self):
        self.traces = []  # dicts with every column; trace is bytes, chunks a list of hashes, chunk_ids a list of ints
        self.metadata = {}
        self.data = {}  # trace_chunk_data
        self.hashed = {}  # trace_chunks, the previous format
        self.chunk_inserts = 0
        self.reads = []  # the trace-row queries, to check which formats were read

    def rows(self, sql, params=None):
        params = params or {}
        if "max(id)" in sql:
            return [{"id": str(max(self.data, default=0))}]
        if "GROUP BY trace_id" in sql:
            groups = {}
            for row in sorted(self.traces, key=lambda row: row["started_at"]):
                group = groups.setdefault(row["trace_id"], {"trace_id": row["trace_id"], "size": 0, "new": [],
                                                            "hashed": False})
                group["size"] = max(group["size"], int(row["size_bytes"]))
                group["new"].append(bool(row["chunk_ids"]))
                group["hashed"] |= bool(row["chunks"])
            return [{"trace_id": group["trace_id"], "size": str(group["size"]), "has_new": str(int(any(group["new"]))),
                     "hashed": str(int(group["hashed"]))} for group in groups.values() if not all(group["new"])]
        if "SELECT length(trace) AS n" in sql:
            return [{"n": str(len(row["trace"]))} for row in self.traces
                    if row["trace_id"] == params["id"] and not row["chunk_ids"] and not row["chunks"]][:1]
        if "FROM trace_metadata FINAL" in sql:
            return [dict(self.metadata[trace_id]) for trace_id in listed(params["ids"]) if trace_id in self.metadata]
        raise AssertionError(sql)

    def query(self, sql, params=None, data=None):
        params = params or {}
        if sql.startswith("INSERT INTO trace_chunk_data"):
            self.chunk_inserts += 1
            for line in data.splitlines():
                value, piece = line.split(b"\t")
                self.data[int(value)] = unescape(piece)
            return b""
        if sql.startswith("INSERT INTO traces"):
            columns = re.search(r"\(([^)]*)\)", sql)[1].split(", ")
            for line in data.splitlines():
                row = dict(zip(columns, (unescape(field) for field in line.split(b"\t"))))
                row = {key: value if key == "trace" else value.decode() for key, value in row.items()}
                row["chunks"] = listed(row["chunks"])
                row["chunk_ids"] = json.loads(row["chunk_ids"])
                self.traces.append(row)
            return b""
        if sql.startswith("DELETE FROM traces WHERE"):
            ids, new = set(listed(params["ids"])), "notEmpty(chunk_ids)" in sql
            self.traces = [row for row in self.traces if row["trace_id"] not in ids or bool(row["chunk_ids"]) != new]
            return b""
        if "FROM trace_chunk_data WHERE id IN" in sql:
            return b"\n".join(b"%d\t%s" % (value, base64.b64encode(self.data[value]))
                              for value in json.loads(params["ids"]) if value in self.data)
        if "FROM trace_chunks WHERE hash IN" in sql:
            return b"\n".join(value.encode() + b"\t" + base64.b64encode(self.hashed[value])
                              for value in listed(params["h"]) if value in self.hashed)
        if "base64Encode(substring(trace" in sql:
            offset, length = map(int, re.search(r"substring\(trace, (\d+), (\d+)\)", sql).groups())
            row = next(row for row in self.traces if row["trace_id"] == params["id"] and not row["chunk_ids"])
            return base64.b64encode(row["trace"][offset - 1:offset - 1 + length]) + b"\n"
        if sql.startswith("SELECT trace_id, ") and "FROM traces WHERE trace_id IN" in sql:
            self.reads.append(sql)
            ids, picked = listed(params["ids"]), {}
            if "AND notEmpty(chunk_ids)" in sql:
                keep, value = (lambda row: row["chunk_ids"]), (lambda row: ",".join(map(str, row["chunk_ids"])).encode())
            elif "AND notEmpty(chunks)" in sql:
                keep, value = (lambda row: row["chunks"]), (lambda row: ",".join(row["chunks"]).encode())
            else:
                assert "AND empty(chunk_ids) AND empty(chunks)" in sql, sql
                keep, value = (lambda row: not row["chunk_ids"] and not row["chunks"]), \
                    (lambda row: base64.b64encode(row["trace"]))
            for row in self.traces:
                if row["trace_id"] in ids and keep(row) and (
                        row["trace_id"] not in picked or row["ingested_at"] > picked[row["trace_id"]]["ingested_at"]):
                    picked[row["trace_id"]] = row
            return b"\n".join(row["trace_id"].encode() + b"\t" + value(row) for row in picked.values())
        raise AssertionError(sql)


class SplitTest(unittest.TestCase):
    def test_chunks_join_back_exactly(self):
        for raw in (b"", b"x", conversation(30), SSE + b"\xff\x00" * 5000, b"A" * (3 * trace_chunks.MAX_CHUNK + 5)):
            for pieces in (split(raw), cut(raw)):
                self.assertEqual(b"".join(pieces), raw)
                self.assertTrue(all(len(piece) <= trace_chunks.MAX_CHUNK for piece in pieces))

    def test_a_longer_conversation_reuses_the_earlier_turns_chunks(self):
        earlier = {trace_chunks.digest(piece) for piece in cut(conversation(40))}
        later = cut(conversation(41, prefix=b"=== API REQUEST 1 ===\nBody:\n"))
        shared = sum(len(piece) for piece in later if trace_chunks.digest(piece) in earlier)
        self.assertGreater(shared / sum(map(len, later)), 0.8)  # all but the edges and the new message


class CutTest(unittest.TestCase):
    def test_an_image_makes_the_same_chunks_whatever_comes_before_it(self):
        image = blob("screenshot", 3 * trace_chunks.MAX_CHUNK // 2, PNG)
        first = conversation(12) + b'{"type":"input_image","image_url":"data:image/png;base64,' + image + b'"}'
        second = conversation(13)[:-7] + b'","image_url":"data:image/png;base64,' + image + b'"}]}'
        pieces = [set(map(trace_chunks.digest, cut(raw, KEEP))) for raw in (first, second)]
        image_chunks = {trace_chunks.digest(image[:trace_chunks.MAX_CHUNK]),
                        trace_chunks.digest(image[trace_chunks.MAX_CHUNK:])}
        self.assertLessEqual(image_chunks, pieces[0] & pieces[1])
        self.assertEqual(b"".join(cut(second, KEEP)), second)

    def test_images_are_swapped_for_the_smaller_encoding_and_retyped(self):
        image, sealed = blob("photo", 6000, b"\xff\xd8\xff\xe0"), blob("reasoning", 4000, b"gAAAA")
        raw = (b'{"source":{"type":"base64","media_type":"image/jpeg","data":"' + image + b'"}},'
               b'{"encrypted_content":"' + sealed + b'"}')
        seen = []

        def shrink(run):
            seen.append(run)
            return b"AAAAHGZ0eXBhdmlm"
        self.assertEqual(b"".join(cut(raw, shrink)),
                         raw.replace(b"image/jpeg", b"image/avif").replace(image, b"AAAAHGZ0eXBhdmlm"))
        self.assertEqual(seen, [image], "only images are offered to shrink")
        self.assertEqual(b"".join(cut(raw, KEEP)), raw, "an image shrink declines stays as it was")


@unittest.skipUnless(ImageShrinker().sips, "needs macOS sips")
class ImageShrinkerTest(unittest.TestCase):
    def test_a_png_becomes_a_smaller_avif_and_is_remembered(self):
        shrinker = ImageShrinker()
        original = base64.b64encode(png())
        smaller = shrinker(original)
        self.assertIn(b"ftypavif", base64.b64decode(smaller)[:32])
        self.assertLess(len(smaller), len(original) / 4)
        with patch.object(shrinker, "_encode", side_effect=AssertionError("encoded again")):
            self.assertEqual(shrinker(original), smaller)
        self.assertEqual(ImageShrinker()(original), smaller, "the same image encodes the same way")

    def test_broken_images_are_left_alone(self):
        self.assertIsNone(ImageShrinker()(base64.b64encode(png())[:-5]))
        self.assertIsNone(ImageShrinker()(base64.b64encode(PNG + b"not really a png" * 200)))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.index = ChunkIndex(self.root.name)
        self.db = FakeClickHouse()

    def tearDown(self):
        self.index.db.close()
        self.root.cleanup()

    def save(self, trace_id, raw, shrink=KEEP):
        ids, stored = store(self.db, self.index, raw, shrink)
        self.db.traces.append({"trace_id": trace_id, "trace": b"", "chunks": [], "chunk_ids": ids,
                               "ingested_at": "2026-11-06 01:00:00.000", "started_at": "2026-11-06 01:00:00.000"})
        return ids, stored

    def test_only_new_chunks_are_stored_in_arrival_order_and_both_traces_read_back(self):
        first, second = conversation(40), conversation(41)
        first_ids, _ = self.save("1" * 64, first)
        stored = sum(map(len, self.db.data.values()))
        second_ids, _ = self.save("2" * 64, second)
        self.assertLess(sum(map(len, self.db.data.values())) - stored, len(second) * 0.15)
        self.assertGreater(min(set(second_ids) - set(first_ids)), max(first_ids))
        self.assertEqual(bodies(self.db, ["1" * 64, "2" * 64, "not-an-id"]), {"1" * 64: first, "2" * 64: second})
        inserts = self.db.chunk_inserts
        self.save("3" * 64, second)
        self.assertEqual(self.db.chunk_inserts, inserts, "nothing new")

    def test_a_lost_index_never_hands_out_an_id_clickhouse_holds(self):
        first = conversation(10)
        self.save("1" * 64, first)
        before = max(self.db.data)
        with tempfile.TemporaryDirectory() as other:
            fresh = ChunkIndex(other)
            store(self.db, fresh, conversation(11), KEEP)
            fresh.db.close()
        self.assertGreater(len(self.db.data), before)
        self.assertEqual(sorted(self.db.data), list(range(1, len(self.db.data) + 1)))
        self.assertEqual(bodies(self.db, ["1" * 64])["1" * 64], first, "the first trace's chunks were not overwritten")

    def test_shrunk_images_are_what_reads_back(self):
        image = blob("diagram", 5000, PNG)
        raw = b'{"image_url":"data:image/png;base64,' + image + b'"}'
        _, stored = self.save("1" * 64, raw, shrink=lambda run: b"AAAAHGZ0eXBhdmlm")
        self.assertEqual(stored, b'{"image_url":"data:image/avif;base64,AAAAHGZ0eXBhdmlm"}')
        self.assertEqual(bodies(self.db, ["1" * 64])["1" * 64], stored)

    def test_a_dropped_chunk_reads_as_a_gap_instead_of_failing(self):
        self.save("1" * 64, conversation(40))
        self.db.data.pop(next(iter(self.db.data)))
        self.assertIn(trace_chunks.MISSING, bodies(self.db, ["1" * 64])["1" * 64])

    def test_ingested_trace_reads_back_as_its_redacted_body(self):
        logs = Path(self.root.name) / "logs"
        logs.mkdir()
        body = SSE.replace(b'"input":"literal secret-shaped body text"', b'"input":' + conversation(20)[30:-1])
        (logs / "v1-responses-2026-11-04T000102-qwe.log").write_bytes(body)
        self.assertEqual(ingest_logs(self.db, logs, Path(self.root.name) / "state", index=self.index), (1, 0))
        [row] = self.db.traces
        self.assertEqual((row["trace"], row["chunks"]), (b"", []))
        self.assertGreater(len(row["chunk_ids"]), 1)
        self.assertEqual(bodies(self.db, [row["trace_id"]])[row["trace_id"]],
                         _row("v1-responses-2026-11-04T000102-qwe.log", body, 0)["trace"])


def legacy_db(count=6):
    """Traces in both older formats: 0-2 stored whole, 3-5 as hash-keyed chunks. Trace 5 has no metadata row."""
    db, originals = FakeClickHouse(), {}
    columns = [column for column in COLUMNS if column not in ("trace", "chunks", "chunk_ids")]
    for n in range(count):
        trace_id = f"{n:064x}"
        raw = conversation(30 + n) + b'{"image_url":"data:image/png;base64,' + blob(n % 2, 5000, PNG) + b'"}'
        originals[trace_id] = raw
        base = {column: "0" for column in columns}
        base.update(trace_id=trace_id, started_at=f"2026-11-04 0{n}:00:00.000", size_bytes=str(len(raw)),
                    model="gpt", user_agent="codex\ttab", ingested_at="2026-11-04 09:00:00.000")
        if n < 3:
            row = {**base, "trace": raw, "chunks": [], "chunk_ids": []}
        else:
            hashes = []
            for piece in split(raw):
                hashes.append(hashlib.blake2b(piece, digest_size=16).hexdigest())
                db.hashed[hashes[-1]] = piece
            row = {**base, "trace": b"", "chunks": hashes, "chunk_ids": []}
        db.traces.append(row)
        if n != 5:  # the converter must leave this trace alone
            db.metadata[trace_id] = {**base, "turns": "3"}  # the turn-count backfill only rewrote trace_metadata
    return db, originals


def avif(run):
    return b"AAAAHGZ0eXBhdmlm" + run[-8:]


def converted(raw):
    return re.sub(rb"data:image/png;base64,([A-Za-z0-9+/]+)", lambda m: b"data:image/avif;base64," + avif(m[1]), raw)


class ConvertTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.index = ChunkIndex(self.root.name)

    def tearDown(self):
        self.index.db.close()
        self.root.cleanup()

    def convert(self, db):
        return convert(db, self.index, COLUMNS, log=lambda line: None, shrink=avif)

    def test_older_traces_get_new_rows_with_their_metadata_and_lose_their_old_rows(self):
        db, originals = legacy_db()
        with patch.multiple(trace_chunks, _SLICE_FROM=len(originals[f"{2:064x}"]) - 1, _SLICE_BYTES=4096):
            self.assertEqual(self.convert(db), (5, 1))  # trace 2 is read in 4 KiB slices
        new = {row["trace_id"]: row for row in db.traces if row["chunk_ids"]}
        self.assertEqual(sorted(new), sorted(originals)[:5])
        self.assertEqual([row["trace_id"] for row in db.traces if not row["chunk_ids"]], [f"{5:064x}"])
        self.assertEqual({row["turns"] for row in new.values()}, {"3"})
        self.assertEqual({row["ingested_at"] for row in new.values()}, {"2026-11-04 09:00:00.000"})
        self.assertEqual(new[f"{1:064x}"]["user_agent"], "codex\ttab")
        self.assertEqual(bodies(db, list(originals)),
                         {trace_id: converted(raw) if trace_id in new else raw for trace_id, raw in originals.items()})
        self.assertEqual(self.convert(db), (0, 1), "a second run has nothing to do")

    def test_a_new_row_that_reads_back_wrong_is_deleted_and_the_trace_tried_again(self):
        db, originals = legacy_db(2)
        real_query = db.query
        lost = []

        def lossy_query(sql, params=None, data=None):
            if sql.startswith("INSERT INTO trace_chunk_data") and not lost:
                lost.append(True)  # this insert "succeeds" but trace 0's image never lands
                data = b"\n".join(line for line in data.splitlines() if b"AAAAHGZ0eXBhdmlm" not in line)
            return real_query(sql, params, data)
        db.query = lossy_query
        self.assertEqual(self.convert(db), (1, 1))
        self.assertEqual(sorted((row["trace_id"][-1], bool(row["chunk_ids"])) for row in db.traces),
                         [("0", False), ("1", True)])
        self.assertEqual(bodies(db, [f"{0:064x}"])[f"{0:064x}"], originals[f"{0:064x}"], "the old row still reads")
        self.index.db.execute("DELETE FROM stored")  # forget the lost chunk, so the rerun stores it again
        self.index.db.commit()
        self.assertEqual(self.convert(db), (1, 0))
        self.assertEqual(bodies(db, list(originals)), {key: converted(raw) for key, raw in originals.items()})

    def test_a_trace_too_big_to_read_keeps_its_old_row_and_the_rest_convert(self):
        db, originals = legacy_db(3)
        real_query = db.query

        def capped_query(sql, params=None, data=None):
            if "substring(trace" in sql:
                raise OSError("MEMORY_LIMIT_EXCEEDED")
            return real_query(sql, params, data)
        db.query = capped_query
        with patch.object(trace_chunks, "_SLICE_FROM", len(originals[f"{2:064x}"]) - 1):  # only trace 2
            self.assertEqual(self.convert(db), (2, 1))
        self.assertEqual(sorted((row["trace_id"][-1], bool(row["chunk_ids"])) for row in db.traces),
                         [("0", True), ("1", True), ("2", False)])

    def test_an_unreadable_whole_copy_is_never_read_when_hashed_chunks_hold_the_trace(self):
        db, originals = legacy_db(4)
        whole, hashed = db.traces[0], db.traces[3]
        db.traces.append({**hashed, "trace_id": whole["trace_id"], "size_bytes": str(64 << 20),
                          "chunks": [hashlib.blake2b(piece, digest_size=16).hexdigest()
                                     for piece in split(originals[whole["trace_id"]])]})
        for piece in split(originals[whole["trace_id"]]):
            db.hashed[hashlib.blake2b(piece, digest_size=16).hexdigest()] = piece
        whole["size_bytes"] = str(64 << 20)  # too big to read whole at once: it would be read in slices
        real_query = db.query

        def capped_query(sql, params=None, data=None):
            if ("base64Encode(trace)" in sql or "substring(trace" in sql) and whole["trace_id"] in str(params):
                raise OSError("MEMORY_LIMIT_EXCEEDED")  # its granule holds a huge trace
            return real_query(sql, params, data)
        db.query = capped_query
        self.assertEqual(bodies(db, [whole["trace_id"]]), {whole["trace_id"]: originals[whole["trace_id"]]})
        self.assertEqual(self.convert(db), (4, 0))
        self.assertEqual(bodies(db, [whole["trace_id"]]), {whole["trace_id"]: converted(originals[whole["trace_id"]])})

    def test_a_row_written_before_a_crash_is_checked_not_written_again(self):
        db, originals = legacy_db(1)
        trace_id = f"{0:064x}"
        ids, _ = store(db, self.index, originals[trace_id], avif)
        db.traces.append({**db.traces[0], "trace": b"", "chunk_ids": ids})
        self.assertEqual(self.convert(db), (1, 0))
        self.assertEqual([bool(row["chunk_ids"]) for row in db.traces], [True])


if __name__ == "__main__":
    unittest.main()
