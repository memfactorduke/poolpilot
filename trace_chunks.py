"""Store trace bodies as deduplicated chunks.

Most of a trace repeats earlier traces byte for byte. Coding agents resend the whole conversation on every turn,
and the proxy logs a request once as the client sent it and again for each upstream attempt. So each body is cut
into chunks at line and JSON boundaries chosen by the bytes just before them, which cuts the same content the same
way wherever it appears. Each distinct chunk is stored once in `trace_chunks`, and a trace row keeps the ordered
hashes of its chunks. Joining the chunks gives back the exact bytes. On the hub this stores about a tenth of what
compressing whole traces did.

A local SQLite index remembers which chunks ClickHouse holds, so ingestion never has to ask it. A trace only reuses
chunks stored at most REUSE_DAYS before it, and chunks are kept CHUNK_DAYS, so every chunk outlives the traces
that point to it. A chunk still in use after REUSE_DAYS is stored again.
"""

import base64
import datetime as dt
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import time
import zlib

CHUNK_TABLE = "trace_chunks"
TRACE_DAYS = 14  # the traces table's TTL
REUSE_DAYS = 2
CHUNK_DAYS = TRACE_DAYS + REUSE_DAYS + 2  # two days' slack for TTL merges that run late
MIN_CHUNK = 2048
MAX_CHUNK = 1 << 20
CUT_MASK = 7  # cut at about one in eight boundaries past MIN_CHUNK
WINDOW = 48  # bytes before a boundary that decide whether to cut there
MISSING = b"\n[Part of this trace is no longer stored.]\n"
# Boundaries: a line start, an object in a JSON array, and a JSON key (plain or inside an escaped JSON string).
_BOUNDARY = re.compile(rb'(?<=\n)|(?<=[\[,])(?=\{")|(?=,")|(?=,\\")')
_HEX = re.compile(r"[0-9a-f]{32}")
_LOOKUP_BATCH = 500

CREATE = f"""
CREATE TABLE IF NOT EXISTS {CHUNK_TABLE} (
    hash String,
    stored_on Date,
    data String CODEC(ZSTD(3))
) ENGINE = ReplacingMergeTree
PARTITION BY stored_on
ORDER BY hash
TTL stored_on + INTERVAL {CHUNK_DAYS} DAY
SETTINGS ttl_only_drop_parts = 1, index_granularity = 64
"""


def split(raw):
    """Cut `raw` into chunks whose concatenation is `raw`. The same run of bytes is cut the same way anywhere."""
    pieces, start = [], 0
    for boundary in _BOUNDARY.finditer(raw):
        cut = boundary.start()
        while cut - start > MAX_CHUNK:
            pieces.append(raw[start:start + MAX_CHUNK])
            start += MAX_CHUNK
        if cut - start >= MIN_CHUNK and zlib.crc32(raw[cut - WINDOW:cut]) & CUT_MASK == 0:
            pieces.append(raw[start:cut])
            start = cut
    while len(raw) - start > MAX_CHUNK:
        pieces.append(raw[start:start + MAX_CHUNK])
        start += MAX_CHUNK
    if start < len(raw):
        pieces.append(raw[start:])
    return pieces


def digest(piece):
    return hashlib.blake2b(piece, digest_size=16).hexdigest()


def _day(value):
    """A date from a `YYYY-MM-DD…` timestamp string or a date."""
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value)[:10])


def _tsv(value):
    return (value.replace(b"\\", b"\\\\").replace(b"\0", b"\\0")
            .replace(b"\t", b"\\t").replace(b"\n", b"\\n").replace(b"\r", b"\\r"))


class ChunkIndex:
    """Which chunks ClickHouse holds, and the day each was stored. Shared by the dashboard and the compactor."""

    def __init__(self, state_dir):
        path = Path(state_dir) / "trace-chunks.sqlite3"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=60, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS chunks (hash TEXT PRIMARY KEY, stored_on TEXT NOT NULL) "
                        "WITHOUT ROWID")
        self.pruned = None

    def reusable(self, hashes, day):
        """The hashes stored recently enough for a trace from `day` to point at."""
        oldest = (day - dt.timedelta(days=REUSE_DAYS)).isoformat()
        hashes, found = list(hashes), set()
        for index in range(0, len(hashes), _LOOKUP_BATCH):
            batch = hashes[index:index + _LOOKUP_BATCH]
            found.update(row[0] for row in self.db.execute(
                f"SELECT hash FROM chunks WHERE stored_on >= ? AND hash IN ({','.join('?' * len(batch))})",
                (oldest, *batch)))
        return found

    def remember(self, hashes, day):
        with self.db:
            self.db.executemany(
                "INSERT INTO chunks VALUES (?, ?) ON CONFLICT(hash) DO UPDATE SET stored_on = "
                "max(stored_on, excluded.stored_on)", [(value, day.isoformat()) for value in hashes])

    def prune(self, today=None):
        """Forget chunks ClickHouse has dropped. Runs at most once a day."""
        today = today or dt.date.today()
        if self.pruned == today:
            return
        with self.db:
            self.db.execute("DELETE FROM chunks WHERE stored_on < ?",
                            ((today - dt.timedelta(days=CHUNK_DAYS - 1)).isoformat(),))
        self.pruned = today


def store(db, index, raw, started_at):
    """Save the chunks of `raw` that ClickHouse doesn't hold yet. Returns the trace's chunk hashes in order."""
    day = _day(started_at)
    pieces = split(raw)
    hashes = [digest(piece) for piece in pieces]
    have = index.reusable(set(hashes), day)
    new = {}
    for value, piece in zip(hashes, pieces):
        if value not in have:
            new.setdefault(value, piece)
    if new:
        stamp = day.isoformat().encode()
        db.query(f"INSERT INTO {CHUNK_TABLE} (hash, stored_on, data) FORMAT TabSeparated",
                 data=b"".join(value.encode() + b"\t" + stamp + b"\t" + _tsv(piece) + b"\n"
                               for value, piece in new.items()))
        index.remember(new, day)  # only after ClickHouse has them
    return hashes


def _array(values):
    return "[" + ",".join("'" + value + "'" for value in values) + "]"


def fetch_chunks(db, hashes):
    """hash -> bytes for the chunks ClickHouse still holds."""
    hashes = sorted({value for value in hashes if _HEX.fullmatch(value)})
    found = {}
    for index in range(0, len(hashes), _LOOKUP_BATCH):
        raw = db.query(f"SELECT hash, base64Encode(data) FROM {CHUNK_TABLE} WHERE hash IN {{h:Array(String)}} "
                       "LIMIT 1 BY hash SETTINGS max_threads = 1, max_block_size = 64, "
                       "output_format_parallel_formatting = 0 FORMAT TSV",
                       {"h": _array(hashes[index:index + _LOOKUP_BATCH])}) or b""
        for line in raw.splitlines():
            value, _, encoded = line.partition(b"\t")
            found[value.decode()] = base64.b64decode(encoded)
    return found


def bodies(db, ids, started_at=None):
    """trace_id -> the trace's bytes, whether it's stored whole (older rows) or as chunks.

    `started_at` narrows the read to one primary-key range when reading a single trace."""
    ids = [value for value in ids if re.fullmatch(r"[0-9a-f]{64}", value)]
    if not ids:
        return {}
    params = {"ids": _array(ids)}
    where = "trace_id IN {ids:Array(String)}"
    if started_at:
        where += " AND started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC')"
        params["started"] = started_at
    raw = db.query("SELECT trace_id, arrayStringConcat(chunks, ','), base64Encode(trace) FROM traces "
                   f"WHERE {where} ORDER BY notEmpty(chunks) DESC, ingested_at DESC LIMIT 1 BY trace_id "
                   "SETTINGS max_threads = 1, max_block_size = 8, output_format_parallel_formatting = 0 FORMAT TSV",
                   params) or b""
    stored = {}
    for line in raw.splitlines():
        trace_id, hashes, encoded = (line.split(b"\t") + [b"", b""])[:3]
        stored[trace_id.decode()] = (hashes.decode().split(",") if hashes else [], encoded)
    chunks = fetch_chunks(db, [value for hashes, _ in stored.values() for value in hashes])
    out = {}
    for trace_id, (hashes, encoded) in stored.items():
        if hashes:
            out[trace_id] = b"".join(chunks.get(value, MISSING) for value in hashes)
        elif encoded:
            out[trace_id] = base64.b64decode(encoded)
    return out


# --- Compacting traces stored whole -------------------------------------------------------------------------------

_COMPACT_BATCH_BYTES = 8 * 1024 * 1024  # raw trace bytes per read, inside ClickHouse's memory cap on the hub
_FREE_MARGIN = 16 * 1024 * 1024  # smallest parts go first, so a nearly full disk only has to fit a small part's chunks
_MAX_FAILURES = 40
_PART_TRIES = 5
_SLICE_FROM = 16 * 1024 * 1024  # traces bigger than this are read in slices
_SLICE_BYTES = 8 * 1024 * 1024
_DELETE_BATCH = 1000  # IDs per ALTER, well inside max_query_size


def _free_space(db):
    rows = db.rows("SELECT free_space FROM system.disks WHERE name = 'default'")
    return int(rows[0]["free_space"]) if rows else 0


def _room_needed(part):
    """Room for a part's chunks: they take well under a tenth of its raw bytes."""
    return int(part["bytes"]) // 10 + _FREE_MARGIN


def compact(db, index, columns, log=print, wait=time.sleep):
    """Rewrite traces stored whole as chunked rows, one data part at a time, and delete the whole copies.

    A whole copy is deleted only after its chunked row reads back as the same bytes. The biggest part that fits goes first, and
    with no room for any it waits for the smallest, so this can start on a full disk; a write that fails anyway is
    retried. Each rewritten row keeps its trace_metadata values and `ingested_at`, so the materialized view writes
    the row it already has and the event feed doesn't deliver the trace again. Safe to stop and run again.
    Needs SELECT, INSERT and ALTER DELETE on traces, SELECT and INSERT on trace_chunks, SELECT on trace_metadata
    and system.disks."""
    meta_columns = [column for column in columns if column not in ("trace", "chunks")]
    insert = f"INSERT INTO traces ({', '.join(['ingested_at', *meta_columns, 'trace', 'chunks'])}) FORMAT TabSeparated"
    done_parts, failures, part_failures = set(), 0, {}
    while True:
        # `bytes` counts only traces not converted yet: an earlier try may have converted most of a part.
        parts = [part for part in db.rows(
            "SELECT _part AS part, count() AS rows, sum(size_bytes) AS total, sumIf(size_bytes, trace_id NOT IN "
            "(SELECT trace_id FROM traces WHERE notEmpty(chunks))) AS bytes FROM traces WHERE empty(chunks) "
            "GROUP BY _part ORDER BY bytes") if part["part"] not in done_parts]
        if not parts:
            return
        free = _free_space(db)
        # Of the parts whose chunks fit, the biggest frees the most space; with room for none, wait for the smallest.
        fits = [part for part in parts if _room_needed(part) <= free]
        part = max(fits, key=lambda part: int(part["total"])) if fits else parts[0]
        for _ in range(120):
            if free >= _room_needed(part):
                break
            log(f"Waiting for {_room_needed(part) >> 20} MiB free before part {part['part']}.")
            wait(15)
            free = _free_space(db)
        try:
            converted, listed = _compact_part(db, index, part["part"], meta_columns, insert, wait)
        except OSError as error:  # usually a full disk: wait for merges to release space, then try the part again
            failures += 1
            if failures > _MAX_FAILURES:
                raise
            part_failures[part["part"]] = part_failures.get(part["part"], 0) + 1
            if part_failures[part["part"]] >= _PART_TRIES:  # e.g. a trace too big to read: keep it whole
                done_parts.add(part["part"])
                log(f"Part {part['part']} failed {_PART_TRIES} times ({type(error).__name__}); left whole.")
                continue
            log(f"Part {part['part']} failed ({type(error).__name__}); retrying.")
            wait(15)
            continue
        failures = 0
        done_parts.add(part["part"])
        log(f"Compacted {converted} of {listed} traces in part {part['part']} ({int(part['total']) / 1e9:.2f} GB raw).")


def _compact_part(db, index, part, meta_columns, insert, wait):
    listed = db.rows("SELECT trace_id, size_bytes FROM traces WHERE _part = {p:String} AND empty(chunks) "
                     "ORDER BY started_at", {"p": part})
    batch, size, converted = [], 0, []
    for row in listed:
        if int(row["size_bytes"]) > _SLICE_FROM:  # read on its own, in slices
            converted += _compact_batch(db, index, [row["trace_id"]], meta_columns, insert, sliced=True)
            continue
        batch.append(row["trace_id"])
        size += int(row["size_bytes"])
        if size >= _COMPACT_BATCH_BYTES:
            converted += _compact_batch(db, index, batch, meta_columns, insert)
            batch, size = [], 0
    converted += _compact_batch(db, index, batch, meta_columns, insert)
    if converted and len(converted) == len(listed) and _only_rows(db, part, len(listed)):
        # Dropping the part frees it at once. A DELETE mutation would first reserve the part's size on disk.
        try:
            if not re.fullmatch(r"[0-9A-Za-z_]+", part):
                raise OSError("unexpected part name")
            db.query(f"ALTER TABLE traces DROP PART '{part}'")
            return len(converted), len(listed)
        except OSError:
            pass  # merged into another part since: delete the rows instead
    for group in range(0, len(converted), _DELETE_BATCH):
        _delete_whole_copies(db, converted[group:group + _DELETE_BATCH], wait)
    return len(converted), len(listed)


def _only_rows(db, part, count):
    """Whether `part` holds nothing but the `count` whole-body rows just converted."""
    return int(db.rows("SELECT count() AS n FROM traces WHERE _part = {p:String}", {"p": part})[0]["n"]) == count


def _delete_whole_copies(db, ids, wait):
    """Delete the whole-body rows of traces that have a verified chunked row, and wait for the mutation."""
    ids = [value for value in ids if re.fullmatch(r"[0-9a-f]{64}", value)]
    if not ids:
        return
    db.query("ALTER TABLE traces DELETE WHERE empty(chunks) AND trace_id IN (" +
             ",".join("'" + value + "'" for value in ids) + ")")
    for _ in range(600):
        left = db.rows("SELECT count() AS n FROM traces WHERE empty(chunks) AND trace_id IN {ids:Array(String)}",
                       {"ids": _array(ids)})
        if not int(left[0]["n"]):
            return
        wait(2)


def _read_sliced(db, trace_id):
    """One whole body, a slice per query: reading a 100 MiB trace at once can pass ClickHouse's memory cap."""
    params, where = {"id": trace_id}, "trace_id = {id:String} AND empty(chunks)"
    rows = db.rows(f"SELECT length(trace) AS n FROM traces WHERE {where} LIMIT 1 "
                   "SETTINGS max_threads = 1, max_block_size = 1", params)
    pieces = []
    for offset in range(0, int(rows[0]["n"]) if rows else 0, _SLICE_BYTES):
        pieces.append(base64.b64decode(db.query(
            f"SELECT base64Encode(substring(trace, {offset + 1}, {_SLICE_BYTES})) FROM traces WHERE {where} LIMIT 1 "
            "SETTINGS max_threads = 1, max_block_size = 1 FORMAT TSVRaw", params).strip()))
    return b"".join(pieces)


def _compact_batch(db, index, ids, meta_columns, insert, sliced=False):
    if not ids:
        return []
    params = {"ids": _array(ids)}
    meta = {row["trace_id"]: row for row in db.rows(
        "SELECT * FROM trace_metadata FINAL WHERE trace_id IN {ids:Array(String)}", params)}
    if sliced:
        bodies_read = []
        for trace_id in ids:
            try:
                bodies_read.append((trace_id, _read_sliced(db, trace_id)))
            except OSError:  # too big for ClickHouse's memory cap even in slices: it stays whole until its TTL
                pass
    else:
        raw = db.query("SELECT trace_id, base64Encode(trace) FROM traces WHERE trace_id IN {ids:Array(String)} AND "
                       "empty(chunks) LIMIT 1 BY trace_id SETTINGS max_threads = 1, max_block_size = 1, "
                       "output_format_parallel_formatting = 0 FORMAT TSV", params) or b""
        bodies_read = [(trace_id.decode(), base64.b64decode(encoded)) for trace_id, _, encoded in
                       (line.partition(b"\t") for line in raw.splitlines())]
    found = {}
    for trace_id, body in bodies_read:
        if trace_id in meta and body:  # without its metadata row the trace keeps its whole copy
            found[trace_id] = body
    expected = {trace_id: hashlib.sha256(body).digest() for trace_id, body in found.items()}
    # A retried part skips traces an earlier try converted, so it needs no new space for them.
    done = set(_verified(db, expected)) if expected else set()
    rows = []
    for trace_id, body in found.items():
        if trace_id in done:
            continue
        row = meta[trace_id]
        hashes = store(db, index, body, row["started_at"])
        values = [row["ingested_at"], *(row[column] for column in meta_columns), "", _array(hashes)]
        rows.append(b"\t".join(_tsv(str(value).encode()) for value in values) + b"\n")
    if rows:
        db.query(insert, data=b"".join(rows))
        done.update(_verified(db, {trace_id: digest for trace_id, digest in expected.items() if trace_id not in done}))
    return [trace_id for trace_id in found if trace_id in done]


def _verified(db, expected):
    """The traces whose chunked row reads back from ClickHouse as exactly the original bytes."""
    raw = db.query("SELECT trace_id, arrayStringConcat(chunks, ',') FROM traces WHERE trace_id IN {ids:Array(String)} "
                   "AND notEmpty(chunks) LIMIT 1 BY trace_id FORMAT TSV", {"ids": _array(list(expected))}) or b""
    lists = {}
    for line in raw.splitlines():
        trace_id, _, hashes = line.partition(b"\t")
        lists[trace_id.decode()] = hashes.decode().split(",")
    chunks = fetch_chunks(db, [value for hashes in lists.values() for value in hashes])
    return [trace_id for trace_id, hashes in lists.items()
            if all(value in chunks for value in hashes)
            and hashlib.sha256(b"".join(chunks[value] for value in hashes)).digest() == expected.get(trace_id)]
