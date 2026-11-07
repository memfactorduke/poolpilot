"""Store trace bodies as deduplicated, compressed chunks.

Most of a trace repeats earlier traces. Coding agents resend the whole conversation on every turn, and the proxy
logs a request once as the client sent it and again for each upstream attempt. So each body is cut into chunks,
each distinct chunk is stored once in `trace_chunk_data`, and a trace row keeps the IDs of its chunks in order.

- Text is cut at line and JSON boundaries chosen by the bytes just before them, which cuts the same content the
  same way wherever it appears.
- Long base64 runs (images, encrypted reasoning) are cut on their own, from the start of the run, so a repeated
  image makes the same chunks whatever text comes before it.
- PNG and JPEG images are re-encoded as AVIF where macOS `sips` is available, and the media type written just
  before them is changed to match. They look the same but aren't pixel-exact. Everything else is kept byte for
  byte.
- Chunk IDs count up in the order chunks are first stored, and the table is sorted by ID, so chunks from the same
  session sit together and compress well.

A local SQLite index remembers which chunks ClickHouse holds and hands out IDs, so ingestion never has to ask
ClickHouse. A chunk reaches ClickHouse before the index learns about it, so the index never points at nothing.

Traces stored in an older format (whole bodies, or hash-keyed chunks in `trace_chunks`) are still read, and
`convert()` rewrites them.
"""

import base64
import binascii
import collections
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import zlib

CHUNK_TABLE = "trace_chunk_data"
HASH_TABLE = "trace_chunks"  # the previous format: chunks keyed by hash, read until converted
MIN_CHUNK = 2048
MAX_CHUNK = 1 << 20
CUT_MASK = 7  # cut at about one in eight boundaries past MIN_CHUNK
WINDOW = 48  # bytes before a boundary that decide whether to cut there
IMAGE_QUALITY = 80
MISSING = b"\n[Part of this trace is no longer stored.]\n"
# Boundaries: a line start, an object in a JSON array, and a JSON key (plain or inside an escaped JSON string).
_BOUNDARY = re.compile(rb'(?<=\n)|(?<=[\[,])(?=\{")|(?=,")|(?=,\\")')
_BLOB = re.compile(rb"[A-Za-z0-9+/=_-]{512,}")
_IMAGE = re.compile(rb"(?:iVBORw0KGgo|/9j/)[A-Za-z0-9+/]{2000,}={0,2}")  # a PNG or JPEG blob, matched whole
_MEDIA_TYPE = re.compile(rb"image/(?:png|jpeg|jpg)")
_MEDIA_TYPE_REACH = 80  # how far before an image its media type can be
_HEX = re.compile(r"[0-9a-f]{32}")
_LOOKUP_BATCH = 500
_FETCH_BATCH = 2000
_IMAGE_CACHE_BYTES = 256 << 20

# Granules and compressed blocks of about 1 MiB: bigger blocks compress better, and capping granules by bytes keeps
# a read of one chunk, or a merge, from loading many 1 MiB image chunks at once.
CREATE = f"""
CREATE TABLE IF NOT EXISTS {CHUNK_TABLE} (
    id UInt64,
    data String CODEC(ZSTD(9))
) ENGINE = MergeTree
ORDER BY id
SETTINGS index_granularity_bytes = 1048576, min_compress_block_size = 1048576, merge_max_block_size = 64
"""


def split(raw):
    """Cut text into chunks whose concatenation is `raw`. The same run of bytes is cut the same way anywhere."""
    pieces, start = [], 0
    for boundary in _BOUNDARY.finditer(raw):
        cut_at = boundary.start()
        while cut_at - start > MAX_CHUNK:
            pieces.append(raw[start:start + MAX_CHUNK])
            start += MAX_CHUNK
        if cut_at - start >= MIN_CHUNK and zlib.crc32(raw[cut_at - WINDOW:cut_at]) & CUT_MASK == 0:
            pieces.append(raw[start:cut_at])
            start = cut_at
    while len(raw) - start > MAX_CHUNK:
        pieces.append(raw[start:start + MAX_CHUNK])
        start += MAX_CHUNK
    if start < len(raw):
        pieces.append(raw[start:])
    return pieces


def cut(raw, shrink=None):
    """The chunks of a trace body. Blobs get chunks of their own, and an image is swapped for `shrink(blob)` when
    that returns something."""
    pieces, start = [], 0
    for blob in _BLOB.finditer(raw):
        run, before = blob.group(), raw[start:blob.start()]
        if shrink and _IMAGE.fullmatch(run):
            smaller = shrink(run)
            if smaller:
                run, before = smaller, _retype(before)
        pieces += split(before)
        pieces += [run[offset:offset + MAX_CHUNK] for offset in range(0, len(run), MAX_CHUNK)]
        start = blob.end()
    return pieces + split(raw[start:])


def _retype(text):
    """`text` with the media type just before an image changed to AVIF."""
    found = list(_MEDIA_TYPE.finditer(text, max(0, len(text) - _MEDIA_TYPE_REACH)))
    if not found:
        return text
    return text[:found[-1].start()] + b"image/avif" + text[found[-1].end():]


def digest(piece):
    return hashlib.blake2b(piece, digest_size=16).digest()


def _tsv(value):
    return (value.replace(b"\\", b"\\\\").replace(b"\0", b"\\0")
            .replace(b"\t", b"\\t").replace(b"\n", b"\\n").replace(b"\r", b"\\r"))


class ImageShrinker:
    """Re-encodes base64 PNG and JPEG images as base64 AVIF with macOS `sips`, remembering recent results.

    Returns None when the image can't be decoded, `sips` is missing or fails, or AVIF wouldn't be smaller. `sips`
    encodes the same image to the same bytes, so a repeated image still deduplicates after a restart."""

    def __init__(self, quality=IMAGE_QUALITY, budget=_IMAGE_CACHE_BYTES, sips=None):
        self.quality, self.budget = quality, budget
        self.sips = sips or shutil.which("sips") or ("/usr/bin/sips" if os.path.exists("/usr/bin/sips") else None)
        self.cache, self.size, self.lock = collections.OrderedDict(), 0, threading.Lock()

    def __call__(self, run):
        if not self.sips:
            return None
        key = digest(run)
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key] or None
        result = self._encode(run) or b""
        with self.lock:
            if key not in self.cache:
                self.cache[key] = result
                self.size += len(result) + 64
                while self.size > self.budget and self.cache:
                    _, dropped = self.cache.popitem(last=False)
                    self.size -= len(dropped) + 64
        return result or None

    def _encode(self, run):
        try:
            image = base64.b64decode(run, validate=True)
        except (binascii.Error, ValueError):  # cut short or not really base64: keep it as it is
            return None
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "image", Path(folder) / "image.avif"
            source.write_bytes(image)
            try:
                subprocess.run([self.sips, "-s", "format", "avif", "-s", "formatOptions", str(self.quality),
                                str(source), "--out", str(target)], capture_output=True, timeout=120, check=True)
                encoded = base64.b64encode(target.read_bytes())
            except (OSError, subprocess.SubprocessError):
                return None
        return encoded if len(encoded) < len(run) else None


_shrinker = None


def default_shrinker():
    global _shrinker
    if _shrinker is None:
        _shrinker = ImageShrinker()
    return _shrinker


class ChunkIndex:
    """Which chunks ClickHouse holds, and their IDs. Shared by the dashboard and the converter."""

    def __init__(self, state_dir):
        path = Path(state_dir) / "trace-chunks.sqlite3"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=60, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS stored (hash BLOB PRIMARY KEY, id INTEGER NOT NULL) WITHOUT ROWID")
        self.db.execute("CREATE TABLE IF NOT EXISTS next_id (id INTEGER NOT NULL)")
        self.db.execute("DROP TABLE IF EXISTS chunks")  # the hash-keyed format's index
        self.db.commit()
        self.checked = False

    def known(self, hashes):
        """hash -> ID for the hashes ClickHouse already holds."""
        hashes, found = list(hashes), {}
        for index in range(0, len(hashes), _LOOKUP_BATCH):
            batch = hashes[index:index + _LOOKUP_BATCH]
            found.update(self.db.execute(
                f"SELECT hash, id FROM stored WHERE hash IN ({','.join('?' * len(batch))})", batch).fetchall())
        return found

    def reserve(self, db, count):
        """The first of `count` new IDs. An ID is never handed out twice, even if the insert using it fails."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT id FROM next_id").fetchone()
            first = row[0] if row else 1
            if not self.checked:  # a lost or restored index must not hand out IDs ClickHouse already holds
                rows = db.rows(f"SELECT max(id) AS id FROM {CHUNK_TABLE}")
                first = max(first, int(rows[0]["id"]) + 1 if rows else 1)
                self.checked = True
            self.db.execute("DELETE FROM next_id")
            self.db.execute("INSERT INTO next_id VALUES (?)", (first + count,))
        return first

    def remember(self, assigned):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO stored VALUES (?, ?)", list(assigned.items()))


def store(db, index, raw, shrink=None):
    """Save the chunks of `raw` that ClickHouse doesn't hold yet.

    Returns the trace's chunk IDs in order, and the bytes they join to: `raw` with its images shrunk. `shrink`
    defaults to AVIF through `sips`; pass `lambda blob: None` to keep images as they are."""
    pieces = cut(raw, default_shrinker() if shrink is None else shrink)
    hashes = [digest(piece) for piece in pieces]
    ids = index.known(set(hashes))
    new = {}
    for value, piece in zip(hashes, pieces):
        if value not in ids:
            new.setdefault(value, piece)
    if new:
        first = index.reserve(db, len(new))
        assigned = {value: first + offset for offset, value in enumerate(new)}
        db.query(f"INSERT INTO {CHUNK_TABLE} (id, data) FORMAT TabSeparated",
                 data=b"".join(b"%d\t%s\n" % (assigned[value], _tsv(piece)) for value, piece in new.items()))
        index.remember(assigned)  # only after ClickHouse has them
        ids.update(assigned)
    return [ids[value] for value in hashes], b"".join(pieces)


def _array(values):
    return "[" + ",".join("'" + value + "'" for value in values) + "]"


def fetch(db, ids):
    """ID -> bytes for the chunks ClickHouse holds."""
    ids, found = sorted({int(value) for value in ids}), {}
    for index in range(0, len(ids), _FETCH_BATCH):
        raw = db.query(f"SELECT id, base64Encode(data) FROM {CHUNK_TABLE} WHERE id IN {{ids:Array(UInt64)}} "
                       "SETTINGS max_threads = 1, max_block_size = 64, output_format_parallel_formatting = 0 FORMAT TSV",
                       {"ids": "[" + ",".join(map(str, ids[index:index + _FETCH_BATCH])) + "]"}) or b""
        for line in raw.splitlines():
            value, _, encoded = line.partition(b"\t")
            found[int(value)] = base64.b64decode(encoded)
    return found


def _fetch_hashed(db, hashes):
    """hash -> bytes from the hash-keyed chunk table of the previous format."""
    hashes, found = sorted({value for value in hashes if _HEX.fullmatch(value)}), {}
    for index in range(0, len(hashes), _LOOKUP_BATCH):
        raw = db.query(f"SELECT hash, base64Encode(data) FROM {HASH_TABLE} WHERE hash IN {{h:Array(String)}} "
                       "LIMIT 1 BY hash SETTINGS max_threads = 1, max_block_size = 64, "
                       "output_format_parallel_formatting = 0 FORMAT TSV",
                       {"h": _array(hashes[index:index + _LOOKUP_BATCH])}) or b""
        for line in raw.splitlines():
            value, _, encoded = line.partition(b"\t")
            found[value.decode()] = base64.b64decode(encoded)
    return found


# Newest first. Each format is read only for traces with no row in a newer one, so a whole body, whose granule can
# pass ClickHouse's memory cap, is loaded only when nothing else holds the trace.
_NEW = ("notEmpty(chunk_ids)", "arrayStringConcat(arrayMap(x -> toString(x), chunk_ids), ',')")
_HASHED = ("notEmpty(chunks)", "arrayStringConcat(chunks, ',')")
_WHOLE = ("empty(chunk_ids) AND empty(chunks)", "base64Encode(trace)")


def _read(db, ids, formats=(_NEW, _HASHED, _WHOLE), where="", params=None):
    """trace_id -> body from the newest row of each trace in the first of `formats` that holds it."""
    out, left = {}, list(ids)
    for condition, column in formats:
        if not left:
            break
        raw = db.query(f"SELECT trace_id, {column} FROM traces WHERE trace_id IN {{ids:Array(String)}}{where} "
                       f"AND {condition} ORDER BY ingested_at DESC LIMIT 1 BY trace_id SETTINGS max_threads = 1, "
                       "max_block_size = 8, output_format_parallel_formatting = 0 FORMAT TSV",
                       {**(params or {}), "ids": _array(left)}) or b""
        found = dict(line.split(b"\t", 1) for line in raw.splitlines() if b"\t" in line)
        found = {trace_id.decode(): value for trace_id, value in found.items() if value}
        if (condition, column) == _NEW:
            lists = {trace_id: [int(value) for value in ids.split(b",")] for trace_id, ids in found.items()}
            chunks = fetch(db, [value for ids in lists.values() for value in ids])
            out.update({trace_id: b"".join(chunks.get(value, MISSING) for value in ids) for trace_id, ids in lists.items()})
        elif (condition, column) == _HASHED:
            lists = {trace_id: hashes.decode().split(",") for trace_id, hashes in found.items()}
            chunks = _fetch_hashed(db, [value for hashes in lists.values() for value in hashes])
            out.update({trace_id: b"".join(chunks.get(value, MISSING) for value in hashes)
                        for trace_id, hashes in lists.items()})
        else:
            out.update({trace_id: base64.b64decode(encoded) for trace_id, encoded in found.items()})
        left = [trace_id for trace_id in left if trace_id not in out]
    return out


def bodies(db, ids, started_at=None):
    """trace_id -> the trace's bytes, in whichever format it's stored.

    `started_at` narrows the read to one primary-key range when reading a single trace."""
    ids = [value for value in ids if re.fullmatch(r"[0-9a-f]{64}", value)]
    if not ids:
        return {}
    if not started_at:
        return _read(db, ids)
    return _read(db, ids, where=" AND started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC')",
                 params={"started": started_at})


# --- Converting traces stored in an older format ------------------------------------------------------------------

_CONVERT_BATCH_BYTES = 8 * 1024 * 1024  # raw trace bytes per read, inside ClickHouse's memory cap on the hub
_SLICE_FROM = 16 * 1024 * 1024  # whole bodies bigger than this are read in slices
_SLICE_BYTES = 8 * 1024 * 1024
_DELETE_BATCH = 1000  # IDs per DELETE, well inside max_query_size
_OLD = "empty(chunk_ids)"


def convert(db, index, columns, log=print, shrink=None):
    """Rewrite every trace that still has a row in an older format as chunk IDs, then delete its older rows.

    An older row is deleted only after the trace's new row reads back as exactly the bytes `store` returned; a new
    row that doesn't is deleted instead, and the trace is tried again next run. Each new row keeps the trace's
    trace_metadata values and `ingested_at`, so the materialized view writes the row it already has and the event
    feed doesn't deliver the trace again. A trace too big to read under ClickHouse's memory cap keeps its old row.
    Safe to stop and run again. Needs SELECT, INSERT and ALTER DELETE on traces, SELECT on trace_metadata and both
    chunk tables, and INSERT on trace_chunk_data. Returns (converted, left)."""
    meta_columns = [column for column in columns if column not in ("trace", "chunks", "chunk_ids")]
    insert = (f"INSERT INTO traces ({', '.join(['ingested_at', *meta_columns, 'trace', 'chunks', 'chunk_ids'])}) "
              "FORMAT TabSeparated")
    pending = db.rows("SELECT trace_id, max(size_bytes) AS size, max(notEmpty(chunk_ids)) AS has_new, "
                      "max(notEmpty(chunks)) AS hashed FROM traces GROUP BY trace_id "
                      "HAVING min(notEmpty(chunk_ids)) = 0 ORDER BY min(started_at) "
                      # Read only the array sizes: a block of full hash lists can pass the memory cap.
                      "SETTINGS optimize_functions_to_subcolumns = 1, max_block_size = 1024")
    log(f"{len(pending)} traces to convert.")
    counts, deletable = {"done": 0, "left": 0}, []

    def run(rows, sliced=False):
        try:
            verified = _convert_batch(db, index, rows, meta_columns, insert, shrink, sliced)
        except OSError as error:
            if len(rows) > 1:  # find the trace that can't be read, and convert the rest
                for row in rows:
                    run([row], sliced)
                return
            log(f"Trace {rows[0]['trace_id']} left as it is ({type(error).__name__}).")
            counts["left"] += 1
            return
        counts["left"] += len(rows) - len(verified)
        counts["done"] += len(verified)
        deletable.extend(verified)
        if len(deletable) >= _DELETE_BATCH:
            _delete_old_rows(db, deletable)
            deletable.clear()
            log(f"Converted {counts['done']} of {len(pending)} traces.")

    batch, size = [], 0
    for row in pending:
        if not int(row["hashed"]) and int(row["size"]) > _SLICE_FROM:  # only a whole body holds it
            run([row], sliced=True)
            continue
        batch.append(row)
        size += int(row["size"])
        if size >= _CONVERT_BATCH_BYTES:
            run(batch)
            batch, size = [], 0
    if batch:
        run(batch)
    if deletable:
        _delete_old_rows(db, deletable)
    log(f"Converted {counts['done']} traces; {counts['left']} left in an older format.")
    return counts["done"], counts["left"]


def _convert_batch(db, index, rows, meta_columns, insert, shrink, sliced):
    """Convert `rows` from convert's pending query. Returns the trace IDs whose new row verified."""
    ids = [row["trace_id"] for row in rows]
    params = {"ids": _array(ids)}
    meta = {row["trace_id"]: row for row in db.rows(
        "SELECT * FROM trace_metadata FINAL WHERE trace_id IN {ids:Array(String)}", params)}
    if sliced:
        old = {trace_id: _read_sliced(db, trace_id) for trace_id in ids}
    else:
        old = _read(db, ids, (_HASHED, _WHOLE))
    has_new = {row["trace_id"] for row in rows if int(row["has_new"])}
    expected, inserts = {}, []
    for trace_id, body in old.items():
        if trace_id not in meta or not body:  # without its metadata row the trace keeps its old row
            continue
        chunk_ids, stored = store(db, index, body, shrink)
        expected[trace_id] = hashlib.sha256(stored).digest()
        if trace_id in has_new:  # an earlier run wrote the new row: only check it
            continue
        row = meta[trace_id]
        values = [row["ingested_at"], *(row[column] for column in meta_columns), "", "[]",
                  "[" + ",".join(map(str, chunk_ids)) + "]"]
        inserts.append(b"\t".join(_tsv(str(value).encode()) for value in values) + b"\n")
    if inserts:
        db.query(insert, data=b"".join(inserts))
    if not expected:
        return []
    read_back = _read(db, list(expected), (_NEW,))
    verified = [trace_id for trace_id, value in expected.items()
                if hashlib.sha256(read_back.get(trace_id, b"")).digest() == value]
    bad = [trace_id for trace_id in expected if trace_id not in verified and trace_id in read_back]
    if bad:  # a new row that reads back wrong would hide the good old row
        db.query("DELETE FROM traces WHERE notEmpty(chunk_ids) AND trace_id IN {ids:Array(String)}",
                 {"ids": _array(bad)})
    return verified


def _delete_old_rows(db, trace_ids):
    for group in range(0, len(trace_ids), _DELETE_BATCH):
        db.query(f"DELETE FROM traces WHERE {_OLD} AND trace_id IN {{ids:Array(String)}}",
                 {"ids": _array(trace_ids[group:group + _DELETE_BATCH])})


def _read_sliced(db, trace_id):
    """One whole body, a slice per query: reading a 100 MiB trace at once can pass ClickHouse's memory cap."""
    params, where = {"id": trace_id}, f"trace_id = {{id:String}} AND {_OLD} AND empty(chunks)"
    rows = db.rows(f"SELECT length(trace) AS n FROM traces WHERE {where} LIMIT 1 "
                   "SETTINGS max_threads = 1, max_block_size = 1", params)
    pieces = []
    for offset in range(0, int(rows[0]["n"]) if rows else 0, _SLICE_BYTES):
        pieces.append(base64.b64decode(db.query(
            f"SELECT base64Encode(substring(trace, {offset + 1}, {_SLICE_BYTES})) FROM traces WHERE {where} LIMIT 1 "
            "SETTINGS max_threads = 1, max_block_size = 1 FORMAT TSVRaw", params).strip()))
    return b"".join(pieces)
