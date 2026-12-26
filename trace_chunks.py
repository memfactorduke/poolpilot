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

from array import array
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
_NOT_BLOB = re.compile(rb"[^A-Za-z0-9+/=_-]")
_IMAGE = re.compile(rb"(?:iVBORw0KGgo|/9j/)[A-Za-z0-9+/]{2000,}={0,2}")  # a PNG or JPEG blob, matched whole
_IMAGE_PREFIXES = (b"iVBORw0KGgo", b"/9j/")
_NON_STD_B64 = re.compile(rb"[^A-Za-z0-9+/=]")
_MEDIA_TYPE = re.compile(rb"image/(?:png|jpeg|jpg)")
_MEDIA_TYPE_REACH = 80  # how far before an image its media type can be
_HEX = re.compile(r"[0-9a-f]{32}")
_TRACE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,110}")
_RESPONSE_MARKER = re.compile(rb"(?:^|\n)=== RESPONSE ===\r?(?:\n|$)")
_LOOKUP_BATCH = 500
_FETCH_BATCH = 2000
_IMAGE_CACHE_BYTES = 1 << 20  # <= 1 MiB hot RAM LRU; long-term memoization lives in trace-chunks.sqlite3
_LRU_ENTRY_OVERHEAD = 192  # conservative Python 3.9 OrderedDict node + key/value object overhead
_B64_DECODE_BLOCK = 65536  # 64 KiB (divisible by 4)
_B64_ENCODE_BLOCK = 49152  # 48 KiB (divisible by 3 -> exact 64 KiB base64 output)
_FLUSH_BATCH_BYTES = 262144  # flush new trace_chunk_data rows in 256 KiB batches (<2 MiB peak RAM)
_TEXT_HOLDBACK = 1024  # bytes retained at stream tail to avoid splitting a blob start or media-type lookback
_IMAGE_SPOOL_LIMIT = 262144  # spill >256 KiB image blobs to disk while streaming
_KEYSET_LIMIT = 1000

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


_MISSING_DIGEST = digest(MISSING)


def _tsv(value):
    return (value.replace(b"\\", b"\\\\").replace(b"\0", b"\\0")
            .replace(b"\t", b"\\t").replace(b"\n", b"\\n").replace(b"\r", b"\\r"))


def _tsv_extend(dst, value):
    """Append TSV-escaped `value` into bytearray `dst` in 64 KiB slices to avoid a 2x copy on 1 MiB chunks."""
    n = len(value)
    if n <= 65536:
        dst.extend(_tsv(value))
        return
    view = memoryview(value)
    for off in range(0, n, 65536):
        dst.extend(_tsv(view[off:off + 65536].tobytes()))


def _resolve_sips(sips):
    """Return an absolute executable path so Python 3.9 subprocess.run uses posix_spawn (never fork())."""
    candidate = sips or shutil.which("sips") or ("/usr/bin/sips" if os.path.exists("/usr/bin/sips") else None)
    if candidate and not os.path.dirname(candidate):
        candidate = shutil.which(candidate) or candidate
    return candidate


def _decode_b64_bytes_to_file(run, dest):
    """Stream base64-encoded bytes into `dest` in 64 KiB blocks with full validation."""
    view = memoryview(run)
    total = len(view)
    if total == 0 or total % 4 != 0:
        raise binascii.Error("Invalid base64 length")
    for offset in range(0, total, _B64_DECODE_BLOCK):
        end = min(offset + _B64_DECODE_BLOCK, total)
        block = view[offset:end].tobytes()
        if end < total and b"=" in block:
            raise binascii.Error("Excess data after padding")
        dest.write(base64.b64decode(block, validate=True))


def _decode_b64_stream_to_file(stream, total_len, dest):
    """Stream base64-encoded file-like `stream` into `dest` in 64 KiB blocks with full validation."""
    if total_len == 0 or total_len % 4 != 0:
        raise binascii.Error("Invalid base64 length")
    stream.seek(0)
    remaining = total_len
    carry = b""
    while remaining > 0:
        chunk = stream.read(min(_B64_DECODE_BLOCK, remaining))
        if not chunk:
            raise binascii.Error("Unexpected EOF")
        remaining -= len(chunk)
        if carry:
            chunk = carry + chunk
            carry = b""
        if remaining > 0:
            usable = len(chunk) - (len(chunk) % 4)
            if usable < len(chunk):
                carry = chunk[usable:]
                chunk = chunk[:usable]
            if b"=" in chunk:
                raise binascii.Error("Excess data after padding")
        if chunk:
            dest.write(base64.b64decode(chunk, validate=True))
    if carry:
        dest.write(base64.b64decode(carry, validate=True))


class ImageShrinker:
    """Re-encodes base64 PNG and JPEG images as base64 AVIF with macOS `sips`, remembering recent results.

    Long-term memoization (including negative hits and stored chunk hashes) lives in `trace-chunks.sqlite3`;
    the in-process hot LRU is strictly capped to `budget` bytes (default 1 MiB) using accurate per-entry overhead
    accounting so negative hits can never balloon RAM. `sips` is invoked with `close_fds=False` and an absolute
    path so Python 3.9 on macOS uses `posix_spawn` and never `fork()`s COW pages."""

    def __init__(self, quality=IMAGE_QUALITY, budget=_IMAGE_CACHE_BYTES, sips=None, index=None):
        self.quality = int(quality)
        self.budget = max(0, int(budget))
        self.sips = _resolve_sips(sips)
        self.index = index
        self.cache = collections.OrderedDict()
        self.size = 0
        self.lock = threading.Lock()
        self._last_transient = threading.local()

    def _entry_cost(self, value):
        return len(value) + _LRU_ENTRY_OVERHEAD

    def _cache_get(self, key):
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return True, self.cache[key]
        return False, b""

    def _cache_put(self, key, result):
        cost = self._entry_cost(result)
        if cost > self.budget:
            return
        with self.lock:
            existing = self.cache.get(key)
            if existing is not None:
                self.size -= self._entry_cost(existing)
                self.cache.move_to_end(key)
            self.cache[key] = result
            self.size += cost
            while self.size > self.budget and self.cache:
                _, dropped = self.cache.popitem(last=False)
                self.size -= self._entry_cost(dropped)

    def __call__(self, run, index=None):
        if not self.sips:
            return None
        key = digest(run)
        hit, cached = self._cache_get(key)
        if hit:
            return cached or None
        idx = index if index is not None else self.index
        if idx is not None:
            record = idx.get_shrunk(key, quality=self.quality)
            if record is not None and record[0] == 0:
                self._cache_put(key, b"")
                return None
        self._last_transient.value = False
        result = self._encode(run) or b""
        if not result and getattr(self._last_transient, "value", False):
            # Transient OSError/SubprocessError: never poison SQLite or RAM LRU with a permanent negative hit.
            return None
        if not result and idx is not None:
            idx.remember_shrunk(key, False, quality=self.quality)
        self._cache_put(key, result)
        return result or None

    def _run_sips(self, source, target):
        subprocess.run(
            [self.sips, "-s", "format", "avif", "-s", "formatOptions", str(self.quality),
             str(source), "--out", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=False,
            timeout=120,
            check=True,
        )

    def _encode(self, run):
        self._last_transient.value = False
        try:
            with tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "image"
                target = Path(folder) / "image.avif"
                try:
                    with open(source, "wb") as out:
                        _decode_b64_bytes_to_file(run, out)
                except (binascii.Error, ValueError):  # cut short or not really base64: deterministic non-shrinkable
                    return None
                self._run_sips(source, target)
                target_size = target.stat().st_size
                b64_len = ((target_size + 2) // 3) * 4
                if target_size == 0 or b64_len >= len(run):
                    return None
                encoded = bytearray(b64_len)
                pos = 0
                with open(target, "rb") as inp:
                    while True:
                        block = inp.read(_B64_ENCODE_BLOCK)
                        if not block:
                            break
                        b64 = base64.b64encode(block)
                        encoded[pos:pos + len(b64)] = b64
                        pos += len(b64)
        except (OSError, subprocess.SubprocessError):
            self._last_transient.value = True
            return None
        return bytes(encoded[:pos]) if pos < len(run) else None

    def _encode_stream_pieces(self, stream, run_len):
        """Stream base64 decode from `stream`, run `sips` via posix_spawn, and yield <=MAX_CHUNK base64 AVIF pieces."""
        self._last_transient.value = False
        try:
            with tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "image"
                target = Path(folder) / "image.avif"
                try:
                    with open(source, "wb") as out:
                        _decode_b64_stream_to_file(stream, run_len, out)
                except (binascii.Error, ValueError):
                    return None
                self._run_sips(source, target)
                target_size = target.stat().st_size
                b64_len = ((target_size + 2) // 3) * 4
                if target_size == 0 or b64_len >= run_len:
                    return None
                pieces = []
                sha = hashlib.sha256()
                buf = bytearray()
                with open(target, "rb") as inp:
                    while True:
                        block = inp.read(_B64_ENCODE_BLOCK)
                        if not block:
                            break
                        b64 = base64.b64encode(block)
                        sha.update(b64)
                        buf.extend(b64)
                        while len(buf) >= MAX_CHUNK:
                            pieces.append(bytes(buf[:MAX_CHUNK]))
                            del buf[:MAX_CHUNK]
                if buf:
                    pieces.append(bytes(buf))
                    buf.clear()
                return pieces, sha.digest()
        except (OSError, subprocess.SubprocessError):
            self._last_transient.value = True
            return None


_shrinker = None


def default_shrinker():
    global _shrinker
    if _shrinker is None:
        _shrinker = ImageShrinker()
    return _shrinker


class ChunkIndex:
    """Which chunks ClickHouse holds, their IDs, and persistent image shrink memoization.

    Shared by the dashboard and the converter."""

    def __init__(self, state_dir):
        path = Path(state_dir) / "trace-chunks.sqlite3"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, timeout=60, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA cache_size=-512")
        self.db.execute("PRAGMA journal_size_limit=4194304")
        self.db.execute("CREATE TABLE IF NOT EXISTS stored (hash BLOB PRIMARY KEY, id INTEGER NOT NULL) WITHOUT ROWID")
        self.db.execute("CREATE TABLE IF NOT EXISTS next_id (id INTEGER NOT NULL)")
        self._init_shrunk_images_schema()
        self.db.execute("DROP TABLE IF EXISTS chunks")  # the hash-keyed format's index
        self.db.commit()
        self.checked = False

    def _init_shrunk_images_schema(self):
        cols = [row[1] for row in self.db.execute("PRAGMA table_info(shrunk_images)").fetchall()]
        if not cols:
            self.db.execute(
                "CREATE TABLE shrunk_images ("
                "input_hash BLOB NOT NULL, "
                "quality INTEGER NOT NULL, "
                "status INTEGER NOT NULL, "
                "chunk_hashes BLOB NOT NULL DEFAULT X'', "
                "avif_sha256 BLOB NOT NULL DEFAULT X'', "
                "PRIMARY KEY (input_hash, quality)"
                ") WITHOUT ROWID"
            )
        elif "quality" not in cols:
            # Backward-compatible migration: existing rows were encoded at default IMAGE_QUALITY.
            with self.db:
                self.db.execute(
                    "CREATE TABLE shrunk_images_v2 ("
                    "input_hash BLOB NOT NULL, "
                    "quality INTEGER NOT NULL, "
                    "status INTEGER NOT NULL, "
                    "chunk_hashes BLOB NOT NULL DEFAULT X'', "
                    "avif_sha256 BLOB NOT NULL DEFAULT X'', "
                    "PRIMARY KEY (input_hash, quality)"
                    ") WITHOUT ROWID"
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO shrunk_images_v2 "
                    "(input_hash, quality, status, chunk_hashes, avif_sha256) "
                    "SELECT input_hash, ?, status, chunk_hashes, avif_sha256 FROM shrunk_images",
                    (int(IMAGE_QUALITY),),
                )
                self.db.execute("DROP TABLE shrunk_images")
                self.db.execute("ALTER TABLE shrunk_images_v2 RENAME TO shrunk_images")

    def close(self):
        with self.lock:
            self.db.close()

    def known(self, hashes):
        """hash -> ID for the hashes ClickHouse already holds."""
        hashes, found = list(hashes), {}
        if not hashes:
            return found
        with self.lock:
            for index in range(0, len(hashes), _LOOKUP_BATCH):
                batch = hashes[index:index + _LOOKUP_BATCH]
                found.update(self.db.execute(
                    f"SELECT hash, id FROM stored WHERE hash IN ({','.join('?' * len(batch))})", batch).fetchall())
        return found

    def reserve(self, db, count):
        """The first of `count` new IDs. An ID is never handed out twice, even if the insert using it fails."""
        with self.lock:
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
        if not assigned:
            return
        with self.lock:
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO stored VALUES (?, ?)", list(assigned.items()))

    def get_shrunk(self, input_hash, quality=IMAGE_QUALITY):
        """Return (status, [chunk_hash, ...], avif_sha256) or None if unseen for `(input_hash, quality)`."""
        with self.lock:
            row = self.db.execute(
                "SELECT status, chunk_hashes, avif_sha256 FROM shrunk_images "
                "WHERE input_hash = ? AND quality = ?",
                (input_hash, int(quality)),
            ).fetchone()
        if row is None:
            return None
        status, packed, avif_sha = row
        hashes = [packed[i:i + 16] for i in range(0, len(packed), 16)] if packed else []
        return int(status), hashes, bytes(avif_sha or b"")

    def remember_shrunk(self, input_hash, shrunk, chunk_hashes=(), avif_sha256=b"", quality=IMAGE_QUALITY):
        packed = b"".join(chunk_hashes) if shrunk else b""
        with self.lock:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO shrunk_images "
                    "(input_hash, quality, status, chunk_hashes, avif_sha256) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (input_hash, int(quality), 1 if shrunk else 0, packed, avif_sha256 if shrunk else b""),
                )


def _is_image_prefix(data):
    return data.startswith(b"iVBORw0KGgo") or data.startswith(b"/9j/")


def _split_prefix_chunks(buf, safe_end, scan_from=0):
    """Yield finalized CDC chunks from `buf` whose cut points are <= `safe_end`, returning (pieces, consumed, next_scan)."""
    pieces, start = [], 0
    pos = max(0, scan_from)
    for boundary in _BOUNDARY.finditer(buf, pos, safe_end + 1):
        cut_at = boundary.start()
        if cut_at > safe_end:
            break
        while cut_at - start > MAX_CHUNK:
            pieces.append(bytes(buf[start:start + MAX_CHUNK]))
            start += MAX_CHUNK
        if cut_at - start >= MIN_CHUNK and zlib.crc32(buf[cut_at - WINDOW:cut_at]) & CUT_MASK == 0:
            pieces.append(bytes(buf[start:cut_at]))
            start = cut_at
    while safe_end - start > MAX_CHUNK:
        pieces.append(bytes(buf[start:start + MAX_CHUNK]))
        start += MAX_CHUNK
    next_scan = max(0, safe_end - start - 4)
    return pieces, start, next_scan


class ChunkWriter:
    """Bounded-memory streaming CDC chunker that flushes `trace_chunk_data` in 512 KiB-1 MiB batches.

    Produces the same CDC chunk boundaries as `cut()` while keeping working buffers <= ~1 MiB. When
    `return_body=False`, never retains emitted chunk bytes in memory after flushing."""

    _STATE_TEXT = 0
    _STATE_PLAIN_BLOB = 1
    _STATE_IMAGE_BLOB = 2

    def __init__(self, db, index, shrink=None, return_body=False, keep_digests=False,
                 flush_bytes=_FLUSH_BATCH_BYTES):
        self.db = db
        self.index = index
        self.shrink = default_shrinker() if shrink is None else shrink
        self.return_body = bool(return_body)
        self.keep_digests = bool(keep_digests)
        self.flush_bytes = max(65536, int(flush_bytes))

        self.chunk_ids = [] if self.return_body else array("Q")
        self.digests = [] if self.keep_digests else None
        self._body_parts = [] if self.return_body else None

        self._batch_hashes = []
        self._batch_pieces = {}
        self._batch_bytes = 0

        self._state = self._STATE_TEXT
        self._buf = bytearray()
        self._blob_scan_pos = 0
        self._split_scan_pos = 0
        self._blob_buf = bytearray()
        self._pre_image = b""
        self._blob_spool = None
        self._blob_hasher = None
        self._blob_len = 0
        self._blob_prefix = b""
        self._blob_valid_image = False
        self._blob_pad_count = 0

    def _emit_chunk(self, piece):
        if not piece:
            return
        h = digest(piece)
        self._batch_hashes.append(h)
        if h not in self._batch_pieces:
            self._batch_pieces[h] = piece
            self._batch_bytes += len(piece)
        piece = None
        if self._batch_bytes >= self.flush_bytes or len(self._batch_hashes) >= _LOOKUP_BATCH:
            self.flush()

    def _emit_chunks(self, pieces):
        while pieces:
            self._emit_chunk(pieces.pop(0))

    def _emit_known_ids(self, chunk_hashes, chunk_ids):
        self.flush()
        self.chunk_ids.extend(chunk_ids)
        if self.digests is not None:
            self.digests.extend(chunk_hashes)

    def flush(self):
        if not self._batch_hashes:
            return
        ids = self.index.known(self._batch_pieces.keys())
        new_hashes = [h for h in self._batch_pieces if h not in ids]
        if new_hashes:
            first = self.index.reserve(self.db, len(new_hashes))
            assigned = {h: first + offset for offset, h in enumerate(new_hashes)}
            payload = bytearray()
            for h in new_hashes:
                piece = self._batch_pieces[h] if self._body_parts is not None else self._batch_pieces.pop(h)
                payload.extend(str(assigned[h]).encode("ascii"))
                payload.append(9)  # '\t'
                _tsv_extend(payload, piece)
                payload.append(10)  # '\n'
                del piece
            self.db.query(f"INSERT INTO {CHUNK_TABLE} (id, data) FORMAT TabSeparated", data=payload)
            del payload
            self.index.remember(assigned)  # only after ClickHouse has them
            ids.update(assigned)
        for h in self._batch_hashes:
            self.chunk_ids.append(ids[h])
            if self.digests is not None:
                self.digests.append(h)
            if self._body_parts is not None:
                self._body_parts.append(self._batch_pieces[h])
        self._batch_hashes.clear()
        self._batch_pieces.clear()
        self._batch_bytes = 0

    def _start_image_blob(self, pre_image, initial_bytes):
        self._state = self._STATE_IMAGE_BLOB
        self._pre_image = pre_image
        self._blob_spool = tempfile.SpooledTemporaryFile(max_size=_IMAGE_SPOOL_LIMIT)
        self._blob_hasher = hashlib.blake2b(digest_size=16)
        self._blob_len = 0
        self._blob_prefix = b""
        self._blob_valid_image = True
        self._blob_pad_count = 0
        self._append_image_blob(initial_bytes)

    def _append_image_blob(self, part):
        if not part:
            return
        if len(self._blob_prefix) < 16:
            need = 16 - len(self._blob_prefix)
            self._blob_prefix += part[:need]
        if self._blob_valid_image:
            if _NON_STD_B64.search(part):
                self._blob_valid_image = False
            else:
                if self._blob_pad_count > 0:
                    # Only trailing '=' (at most 2 total) allowed once padding begins.
                    if part.strip(b"="):
                        self._blob_valid_image = False
                    else:
                        self._blob_pad_count += len(part)
                        if self._blob_pad_count > 2:
                            self._blob_valid_image = False
                else:
                    eq = part.find(b"=")
                    if eq != -1:
                        tail = part[eq:]
                        if tail.strip(b"=") or len(tail) > 2:
                            self._blob_valid_image = False
                        else:
                            self._blob_pad_count = len(tail)
        self._blob_spool.write(part)
        self._blob_hasher.update(part)
        self._blob_len += len(part)

    def _is_completed_image(self):
        if not self._blob_valid_image:
            return False
        if self._blob_prefix.startswith(b"iVBORw0KGgo"):
            prefix_len = 11
        elif self._blob_prefix.startswith(b"/9j/"):
            prefix_len = 4
        else:
            return False
        body_chars = self._blob_len - prefix_len - self._blob_pad_count
        return body_chars >= 2000

    def _emit_spool_original(self):
        self._blob_spool.seek(0)
        while True:
            piece = self._blob_spool.read(MAX_CHUNK)
            if not piece:
                break
            self._emit_chunk(piece)

    def _finish_image_blob(self):
        spool = self._blob_spool
        pre_image = self._pre_image
        run_len = self._blob_len
        is_image = self._is_completed_image()
        input_hash = self._blob_hasher.digest()

        self._blob_spool = None
        self._blob_hasher = None
        self._pre_image = b""
        self._blob_len = 0
        self._blob_prefix = b""
        self._blob_valid_image = False
        self._blob_pad_count = 0
        self._state = self._STATE_TEXT

        try:
            if not (is_image and self.shrink):
                self._emit_chunks(split(pre_image))
                self._emit_spool_original_from(spool)
                return

            if isinstance(self.shrink, ImageShrinker) and not self.return_body:
                if not self.shrink.sips:
                    self._emit_chunks(split(pre_image))
                    self._emit_spool_original_from(spool)
                    return
                quality = self.shrink.quality
                record = self.index.get_shrunk(input_hash, quality=quality)
                if record is not None:
                    status, chunk_hashes, _ = record
                    if status == 0:
                        self.shrink._cache_put(input_hash, b"")
                        self._emit_chunks(split(pre_image))
                        self._emit_spool_original_from(spool)
                        return
                    if status == 1 and chunk_hashes:
                        known = self.index.known(chunk_hashes)
                        if all(h in known for h in chunk_hashes):
                            self._emit_chunks(split(_retype(pre_image)))
                            self._emit_known_ids(chunk_hashes, [known[h] for h in chunk_hashes])
                            return
                hit, cached = self.shrink._cache_get(input_hash)
                if hit:
                    if not cached:
                        self._emit_chunks(split(pre_image))
                        self._emit_spool_original_from(spool)
                        return
                    self._emit_chunks(split(_retype(pre_image)))
                    pieces = [cached[o:o + MAX_CHUNK] for o in range(0, len(cached), MAX_CHUNK)]
                    piece_hashes = [digest(p) for p in pieces]
                    self._emit_chunks(pieces)
                    self.flush()
                    self.index.remember_shrunk(
                        input_hash, True, piece_hashes, hashlib.sha256(cached).digest(), quality=quality,
                    )
                    return
                self.shrink._last_transient.value = False
                encoded = self.shrink._encode_stream_pieces(spool, run_len)
                if encoded is None:
                    if not getattr(self.shrink._last_transient, "value", False):
                        self.shrink._cache_put(input_hash, b"")
                        self.index.remember_shrunk(input_hash, False, quality=quality)
                    self._emit_chunks(split(pre_image))
                    self._emit_spool_original_from(spool)
                    return
                pieces, avif_sha = encoded
                if len(pieces) == 1:
                    self.shrink._cache_put(input_hash, pieces[0])
                piece_hashes = [digest(p) for p in pieces]
                self._emit_chunks(split(_retype(pre_image)))
                self._emit_chunks(pieces)
                self.flush()
                self.index.remember_shrunk(input_hash, True, piece_hashes, avif_sha, quality=quality)
                return

            # Custom shrink callable or return_body=True path
            spool.seek(0)
            run = spool.read()
            smaller = self.shrink(run)
            if smaller:
                self._emit_chunks(split(_retype(pre_image)))
                pieces = [smaller[o:o + MAX_CHUNK] for o in range(0, len(smaller), MAX_CHUNK)]
                self._emit_chunks(pieces)
                if isinstance(self.shrink, ImageShrinker):
                    self.flush()
                    self.index.remember_shrunk(
                        input_hash, True, [digest(p) for p in pieces], hashlib.sha256(smaller).digest(),
                        quality=self.shrink.quality,
                    )
            else:
                self._emit_chunks(split(pre_image))
                self._emit_chunks([run[o:o + MAX_CHUNK] for o in range(0, len(run), MAX_CHUNK)])
        finally:
            spool.close()

    def _emit_spool_original_from(self, spool):
        spool.seek(0)
        while True:
            piece = spool.read(MAX_CHUNK)
            if not piece:
                break
            self._emit_chunk(piece)

    def _handle_complete_blob(self, before, run):
        if self.shrink and _IMAGE.fullmatch(run):
            if isinstance(self.shrink, ImageShrinker) and not self.return_body:
                if self.shrink.sips:
                    input_hash = digest(run)
                    quality = self.shrink.quality
                    record = self.index.get_shrunk(input_hash, quality=quality)
                    if record is not None:
                        status, chunk_hashes, _ = record
                        if status == 0:
                            self.shrink._cache_put(input_hash, b"")
                            self._emit_chunks(split(before))
                            self._emit_chunks([run[o:o + MAX_CHUNK] for o in range(0, len(run), MAX_CHUNK)])
                            return
                        if status == 1 and chunk_hashes:
                            known = self.index.known(chunk_hashes)
                            if all(h in known for h in chunk_hashes):
                                self._emit_chunks(split(_retype(before)))
                                self._emit_known_ids(chunk_hashes, [known[h] for h in chunk_hashes])
                                return
                    smaller = self.shrink(run, index=self.index)
                    if smaller:
                        self._emit_chunks(split(_retype(before)))
                        pieces = [smaller[o:o + MAX_CHUNK] for o in range(0, len(smaller), MAX_CHUNK)]
                        self._emit_chunks(pieces)
                        self.flush()
                        self.index.remember_shrunk(
                            input_hash, True, [digest(p) for p in pieces], hashlib.sha256(smaller).digest(),
                            quality=quality,
                        )
                        return
                    self._emit_chunks(split(before))
                    self._emit_chunks([run[o:o + MAX_CHUNK] for o in range(0, len(run), MAX_CHUNK)])
                    return
            else:
                smaller = self.shrink(run)
                if smaller:
                    run, before = smaller, _retype(before)
        self._emit_chunks(split(before))
        self._emit_chunks([run[o:o + MAX_CHUNK] for o in range(0, len(run), MAX_CHUNK)])

    def _drain_text(self, eof=False):
        while self._buf:
            match = _BLOB.search(self._buf, self._blob_scan_pos)
            if match is not None:
                bstart, bend = match.start(), match.end()
                if bend == len(self._buf) and not eof:
                    # Blob continues past current buffer end: switch to streaming blob state.
                    run_head = bytes(self._buf[bstart:])
                    if self.shrink and _is_image_prefix(run_head):
                        safe_pre = bstart - _MEDIA_TYPE_REACH - WINDOW - 4
                        if safe_pre >= MIN_CHUNK:
                            pieces, consumed, _ = _split_prefix_chunks(self._buf, safe_pre, self._split_scan_pos)
                            self._emit_chunks(pieces)
                            pre_image = bytes(self._buf[consumed:bstart])
                        else:
                            pre_image = bytes(self._buf[:bstart])
                        self._buf.clear()
                        self._blob_scan_pos = 0
                        self._split_scan_pos = 0
                        self._start_image_blob(pre_image, run_head)
                    else:
                        self._emit_chunks(split(bytes(self._buf[:bstart])))
                        self._buf.clear()
                        self._blob_scan_pos = 0
                        self._split_scan_pos = 0
                        self._state = self._STATE_PLAIN_BLOB
                        self._blob_buf.extend(run_head)
                        while len(self._blob_buf) >= MAX_CHUNK:
                            self._emit_chunk(bytes(self._blob_buf[:MAX_CHUNK]))
                            del self._blob_buf[:MAX_CHUNK]
                    return
                before = bytes(self._buf[:bstart])
                run = bytes(self._buf[bstart:bend])
                del self._buf[:bend]
                self._blob_scan_pos = 0
                self._split_scan_pos = 0
                self._handle_complete_blob(before, run)
                continue

            if eof:
                self._emit_chunks(split(bytes(self._buf)))
                self._buf.clear()
                self._blob_scan_pos = 0
                self._split_scan_pos = 0
                return

            self._blob_scan_pos = max(0, len(self._buf) - 512)
            safe_end = len(self._buf) - _TEXT_HOLDBACK
            if safe_end < MIN_CHUNK:
                return
            pieces, consumed, next_scan = _split_prefix_chunks(self._buf, safe_end, self._split_scan_pos)
            if consumed:
                del self._buf[:consumed]
                if consumed >= 262144 and len(self._buf) <= 65536:
                    self._buf = bytearray(self._buf)
                self._blob_scan_pos = max(0, self._blob_scan_pos - consumed)
            self._split_scan_pos = next_scan
            if pieces:
                self._emit_chunks(pieces)
            return

    def feed(self, data):
        if not data:
            return
        pos = 0
        total = len(data)
        while pos < total:
            if self._state == self._STATE_TEXT:
                self._buf.extend(data[pos:])
                pos = total
                self._drain_text(eof=False)
            elif self._state == self._STATE_PLAIN_BLOB:
                match = _NOT_BLOB.search(data, pos)
                end = total if match is None else match.start()
                if end > pos:
                    self._blob_buf.extend(data[pos:end])
                    while len(self._blob_buf) >= MAX_CHUNK:
                        piece = bytes(self._blob_buf[:MAX_CHUNK])
                        del self._blob_buf[:MAX_CHUNK]
                        self._emit_chunk(piece)
                pos = end
                if match is not None:
                    if self._blob_buf:
                        self._emit_chunk(bytes(self._blob_buf))
                        self._blob_buf.clear()
                    self._state = self._STATE_TEXT
            else:  # _STATE_IMAGE_BLOB
                match = _NOT_BLOB.search(data, pos)
                end = total if match is None else match.start()
                if end > pos:
                    self._append_image_blob(data[pos:end])
                pos = end
                if match is not None:
                    self._finish_image_blob()

    def finish(self):
        if self._state == self._STATE_PLAIN_BLOB:
            if self._blob_buf:
                self._emit_chunk(bytes(self._blob_buf))
                self._blob_buf.clear()
            self._state = self._STATE_TEXT
        elif self._state == self._STATE_IMAGE_BLOB:
            self._finish_image_blob()
        self._drain_text(eof=True)
        self.flush()
        if self.return_body:
            body = b"".join(self._body_parts)
            self._body_parts.clear()
            return self.chunk_ids, body
        return self.chunk_ids, b""

    def close(self):
        if self._blob_spool is not None:
            self._blob_spool.close()
            self._blob_spool = None


def store(db, index, raw, shrink=None, return_body=True):
    """Save the chunks of `raw` that ClickHouse doesn't hold yet.

    Returns the trace's chunk IDs in order, and the bytes they join to (`raw` with its images shrunk) when
    `return_body=True`, or `b""` when `return_body=False`. `shrink` defaults to AVIF through `sips`; pass
    `lambda blob: None` to keep images as they are."""
    writer = ChunkWriter(db, index, shrink=shrink, return_body=return_body)
    try:
        if raw:
            view = memoryview(raw)
            step = 65536
            for offset in range(0, len(view), step):
                writer.feed(view[offset:offset + step].tobytes())
        return writer.finish()
    finally:
        writer.close()


def _array(values):
    return "[" + ",".join("'" + value + "'" for value in values) + "]"


def _iter_rows(ch, sql, params=None):
    """Stream rows from ClickHouse using `ch.iter_rows` when available, else `ch.rows`."""
    if hasattr(ch, "iter_rows"):
        return ch.iter_rows(sql, params)
    return iter(ch.rows(sql, params))


def _parse_int_list(value):
    if isinstance(value, list):
        return [int(v) for v in value]
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    if isinstance(value, str):
        stripped = value.strip().strip("[]")
        if not stripped:
            return []
        return [int(part.strip()) for part in stripped.split(",") if part.strip()]
    return []


def _parse_str_list(value):
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    if isinstance(value, str):
        stripped = value.strip().strip("[]")
        if not stripped:
            return []
        return [part.strip().strip("'\"") for part in stripped.split(",") if part.strip()]
    return []


def _trace_started_where(started_at):
    if not started_at:
        return "", {}
    return " AND started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC')", {"started": started_at}


def _fetch_chunks_by_id_rows(ch, unique_ids):
    """Fetch `id -> bytes` for a bounded batch of chunk IDs using `iter_rows` / `rows`."""
    sql = (f"SELECT id, base64Encode(data) AS data FROM {CHUNK_TABLE} WHERE id IN {{ids:Array(UInt64)}} "
           "SETTINGS max_threads = 1, max_block_size = 64, output_format_parallel_formatting = 0")
    params = {"ids": "[" + ",".join(map(str, unique_ids)) + "]"}
    found = {}
    total_bytes = 0
    for row in _iter_rows(ch, sql, params):
        chunk = base64.b64decode(row["data"])
        found[int(row["id"])] = chunk
        total_bytes += len(chunk)
    return found, total_bytes


def _fetch_chunks_by_hash_rows(ch, unique_hashes):
    """Fetch `hash -> bytes` for a bounded batch of legacy chunk hashes using `iter_rows` / `rows`."""
    valid = [h for h in unique_hashes if _HEX.fullmatch(h)]
    if not valid:
        return {}, 0
    sql = (f"SELECT hash, base64Encode(data) AS data FROM {HASH_TABLE} WHERE hash IN {{h:Array(String)}} "
           "LIMIT 1 BY hash SETTINGS max_threads = 1, max_block_size = 64, output_format_parallel_formatting = 0")
    found = {}
    total_bytes = 0
    for row in _iter_rows(ch, sql, {"h": _array(valid)}):
        chunk = base64.b64decode(row["data"])
        found[str(row["hash"])] = chunk
        total_bytes += len(chunk)
    return found, total_bytes


def iter_body_chunks(trace_id, ch, started_at=None, batch_bytes=MAX_CHUNK):
    """Yield raw UTF-8/byte chunks of one trace's body in order without materializing the full body.

    Fetches chunks in adaptive <= `batch_bytes` (default 1 MiB) ClickHouse batches using `ch.iter_rows(...)`
    when available, falling back to `ch.rows(...)`. Handles `chunk_ids`, legacy `chunks`, and legacy whole
    `trace` rows (sliced via `substring`). Yields nothing if `trace_id` is invalid or missing."""
    if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
        return
    batch_bytes = max(65536, min(int(batch_bytes), MAX_CHUNK))
    where, extra = _trace_started_where(started_at)
    params = {**extra, "id": trace_id}

    # 1. Current chunk_ids format
    new_rows = list(_iter_rows(
        ch,
        f"SELECT chunk_ids FROM traces WHERE trace_id = {{id:String}}{where} AND notEmpty(chunk_ids) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8",
        params,
    ))
    if new_rows:
        chunk_ids = _parse_int_list(new_rows[0].get("chunk_ids"))
        if chunk_ids:
            batch_limit = 2 if batch_bytes >= 512 * 1024 else 1
            pos = 0
            while pos < len(chunk_ids):
                window = chunk_ids[pos:pos + batch_limit]
                pos += len(window)
                found, total = _fetch_chunks_by_id_rows(ch, sorted(set(window)))
                for cid in window:
                    yield found.get(cid, MISSING)
                avg = max(total // max(len(found), 1), 16384)
                target = max(1, min(32, batch_bytes // avg))
                batch_limit = min(target, batch_limit * 4) if target > batch_limit else target
                found.clear()
            return

    # 2. Legacy hash-keyed chunks format
    hashed_rows = list(_iter_rows(
        ch,
        f"SELECT chunks FROM traces WHERE trace_id = {{id:String}}{where} AND notEmpty(chunks) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8",
        params,
    ))
    if hashed_rows:
        hashes = _parse_str_list(hashed_rows[0].get("chunks"))
        if hashes:
            batch_limit = 2 if batch_bytes >= 512 * 1024 else 1
            pos = 0
            while pos < len(hashes):
                window = hashes[pos:pos + batch_limit]
                pos += len(window)
                found, total = _fetch_chunks_by_hash_rows(ch, sorted(set(window)))
                for h in window:
                    yield found.get(h, MISSING)
                avg = max(total // max(len(found), 1), 16384)
                target = max(1, min(32, batch_bytes // avg))
                batch_limit = min(target, batch_limit * 4) if target > batch_limit else target
                found.clear()
            return

    # 3. Legacy whole-body format (sliced in <= batch_bytes queries)
    len_rows = list(_iter_rows(
        ch,
        f"SELECT length(trace) AS n FROM traces WHERE trace_id = {{id:String}}{where} "
        "AND empty(chunk_ids) AND empty(chunks) ORDER BY ingested_at DESC LIMIT 1 "
        "SETTINGS max_threads = 1, max_block_size = 1",
        params,
    ))
    total = int(len_rows[0]["n"]) if len_rows else 0
    for offset in range(0, total, batch_bytes):
        step = min(batch_bytes, total - offset)
        slice_rows = list(_iter_rows(
            ch,
            f"SELECT base64Encode(substring(trace, {offset + 1}, {step})) AS data FROM traces "
            f"WHERE trace_id = {{id:String}}{where} AND empty(chunk_ids) AND empty(chunks) "
            "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 1",
            params,
        ))
        if slice_rows and slice_rows[0].get("data"):
            yield base64.b64decode(slice_rows[0]["data"])


def _read_tail_sequence(ch, seq, fetch_fn, max_chunks, tail_bytes):
    """Fetch the last `max_chunks` first, then scan backward until `=== RESPONSE ===` or `tail_bytes`."""
    cursor = len(seq)
    if cursor <= 0:
        return b""
    parts_rev = []
    total_bytes = 0
    fetched_count = 0
    prev_head = b""
    step = min(cursor, max(1, int(max_chunks)))
    while cursor > 0:
        batch_slice = seq[cursor - step:cursor]
        cursor -= len(batch_slice)
        found, _ = fetch_fn(ch, sorted(set(batch_slice)))
        batch_bytes = b"".join(found.get(item, MISSING) for item in batch_slice)
        parts_rev.append(batch_bytes)
        total_bytes += len(batch_bytes)
        fetched_count += len(batch_slice)
        if _RESPONSE_MARKER.search(batch_bytes + prev_head):
            break
        if total_bytes >= tail_bytes or cursor <= 0:
            break
        prev_head = (batch_bytes + prev_head)[:32]
        avg = max(total_bytes // max(fetched_count, 1), 4096)
        remaining = tail_bytes - total_bytes
        step = max(1, min(4, (remaining + avg - 1) // avg, cursor))
    return b"".join(reversed(parts_rev))


def read_tail_chunks(trace_id, ch, max_chunks=2, started_at=None, tail_bytes=262144):
    """Return raw tail bytes of a trace (for `error_reason()`) without fetching or decoding the full trace.

    Fetches the last `max_chunks` chunks first; if `=== RESPONSE ===` is not yet present, scans backward
    in bounded batches until `=== RESPONSE ===` is found or `tail_bytes` (default 256 KiB) is reached.
    Legacy whole-body rows fetch the last `tail_bytes` via `substring`."""
    if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
        return b""
    max_chunks = max(1, int(max_chunks))
    tail_bytes = max(4096, int(tail_bytes))
    where, extra = _trace_started_where(started_at)
    params = {**extra, "id": trace_id}

    new_rows = list(_iter_rows(
        ch,
        f"SELECT chunk_ids FROM traces WHERE trace_id = {{id:String}}{where} AND notEmpty(chunk_ids) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8",
        params,
    ))
    if new_rows:
        chunk_ids = _parse_int_list(new_rows[0].get("chunk_ids"))
        if chunk_ids:
            return _read_tail_sequence(ch, chunk_ids, _fetch_chunks_by_id_rows, max_chunks, tail_bytes)

    hashed_rows = list(_iter_rows(
        ch,
        f"SELECT chunks FROM traces WHERE trace_id = {{id:String}}{where} AND notEmpty(chunks) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8",
        params,
    ))
    if hashed_rows:
        hashes = _parse_str_list(hashed_rows[0].get("chunks"))
        if hashes:
            return _read_tail_sequence(ch, hashes, _fetch_chunks_by_hash_rows, max_chunks, tail_bytes)

    len_rows = list(_iter_rows(
        ch,
        f"SELECT length(trace) AS n FROM traces WHERE trace_id = {{id:String}}{where} "
        "AND empty(chunk_ids) AND empty(chunks) ORDER BY ingested_at DESC LIMIT 1 "
        "SETTINGS max_threads = 1, max_block_size = 1",
        params,
    ))
    total = int(len_rows[0]["n"]) if len_rows else 0
    if total <= 0:
        return b""
    start = max(1, total - tail_bytes + 1)
    length = min(total, tail_bytes)
    slice_rows = list(_iter_rows(
        ch,
        f"SELECT base64Encode(substring(trace, {start}, {length})) AS data FROM traces "
        f"WHERE trace_id = {{id:String}}{where} AND empty(chunk_ids) AND empty(chunks) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 1",
        params,
    ))
    if slice_rows and slice_rows[0].get("data"):
        return base64.b64decode(slice_rows[0]["data"])
    return b""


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
_SLICE_BYTES = 1024 * 1024  # 1 MiB slices streamed straight into ChunkWriter
_DELETE_BATCH = 1000  # IDs per DELETE, well inside max_query_size
_OLD = "empty(chunk_ids)"


def _iter_pending_convert(db, limit=None):
    """Keyset-paginate traces needing conversion ordered by `(started_at, trace_id)`."""
    limit = _KEYSET_LIMIT if limit is None else int(limit)
    cursor = None
    while True:
        params = None
        where = ""
        if cursor is not None:
            # Qualified, because the query names min(started_at) `started_at` too.
            where = (" WHERE (traces.started_at, traces.trace_id) > "
                     "(parseDateTime64BestEffort({after_at:String}, 3, 'UTC'), {after_id:String})")
            params = {"after_at": cursor[0], "after_id": cursor[1]}
        sql = (
            "SELECT trace_id, min(started_at) AS started_at, max(size_bytes) AS size, "
            "max(notEmpty(chunk_ids)) AS has_new, max(notEmpty(chunks)) AS hashed "
            f"FROM traces{where} GROUP BY trace_id "
            "HAVING min(notEmpty(chunk_ids)) = 0 ORDER BY started_at, trace_id "
            f"LIMIT {int(limit)} "
            # Read only the array sizes: a block of full hash lists can pass the memory cap.
            "SETTINGS optimize_functions_to_subcolumns = 1, max_block_size = 1024"
        )
        page = list(_iter_rows(db, sql, params))
        if not page:
            break
        for row in page:
            yield row
        if len(page) < limit:
            break
        last = page[-1]
        if "started_at" not in last:
            break
        next_cursor = (str(last["started_at"]), str(last["trace_id"]))
        if next_cursor == cursor:
            break
        cursor = next_cursor


def _verify_new_rows(db, expected_digests):
    """Verify each trace's new `chunk_ids` row reads back with matching chunk digests without materializing bodies."""
    if not expected_digests:
        return [], []
    ids = list(expected_digests)
    condition, column = _NEW
    raw = db.query(
        f"SELECT trace_id, {column} FROM traces WHERE trace_id IN {{ids:Array(String)}} "
        f"AND {condition} ORDER BY ingested_at DESC LIMIT 1 BY trace_id SETTINGS max_threads = 1, "
        "max_block_size = 8, output_format_parallel_formatting = 0 FORMAT TSV",
        {"ids": _array(ids)},
    ) or b""
    read_lists = {}
    for line in raw.splitlines():
        if b"\t" not in line:
            continue
        tid, value = line.split(b"\t", 1)
        if value:
            read_lists[tid.decode()] = [int(v) for v in value.split(b",")]

    unique_cids = sorted({cid for cids in read_lists.values() for cid in cids})
    cid_digests = {}
    # Hash chunks in bounded batches (<= 32 IDs at a time) so verification stays <= ~1-2 MiB RAM.
    step = 32
    for offset in range(0, len(unique_cids), step):
        batch_ids = unique_cids[offset:offset + step]
        if hasattr(db, "iter_rows"):
            found, _ = _fetch_chunks_by_id_rows(db, batch_ids)
        else:
            found = fetch(db, batch_ids)
        for cid, data in found.items():
            cid_digests[cid] = digest(data)
        found.clear()

    verified, bad = [], []
    for trace_id, expected in expected_digests.items():
        if trace_id not in read_lists:
            continue
        actual = [cid_digests.get(cid, _MISSING_DIGEST) for cid in read_lists[trace_id]]
        if actual == expected:
            verified.append(trace_id)
        else:
            bad.append(trace_id)
    return verified, bad


def convert(db, index, columns, log=print, shrink=None):
    """Rewrite every trace that still has a row in an older format as chunk IDs, then delete its older rows.

    An older row is deleted only after the trace's new row reads back with the exact chunk digests `store` wrote;
    a new row that doesn't is deleted instead, and the trace is tried again next run. Each new row keeps the trace's
    trace_metadata values and `ingested_at`, so the materialized view writes the row it already has and the event
    feed doesn't deliver the trace again. A trace too big to read under ClickHouse's memory cap keeps its old row.
    Safe to stop and run again. Needs SELECT, INSERT and ALTER DELETE on traces, SELECT on trace_metadata and both
    chunk tables, and INSERT on trace_chunk_data. Returns (converted, left)."""
    meta_columns = [column for column in columns if column not in ("trace", "chunks", "chunk_ids")]
    insert = (f"INSERT INTO traces ({', '.join(['ingested_at', *meta_columns, 'trace', 'chunks', 'chunk_ids'])}) "
              "FORMAT TabSeparated")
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
            log(f"Converted {counts['done']} traces so far.")

    batch, size = [], 0
    for row in _iter_pending_convert(db):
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
    meta = {row["trace_id"]: row for row in _iter_rows(
        db, "SELECT * FROM trace_metadata FINAL WHERE trace_id IN {ids:Array(String)}", params)}
    has_new = {row["trace_id"] for row in rows if int(row["has_new"])}
    expected, inserts = {}, []

    if sliced:
        for trace_id in ids:
            if trace_id not in meta:
                continue
            writer = ChunkWriter(db, index, shrink=shrink, return_body=False, keep_digests=True)
            saw_bytes = False
            try:
                for piece in _iter_sliced(db, trace_id):
                    if piece:
                        saw_bytes = True
                        writer.feed(piece)
                if not saw_bytes:
                    continue
                chunk_ids, _ = writer.finish()
                expected[trace_id] = list(writer.digests)
            finally:
                writer.close()
            if trace_id in has_new:
                continue
            row = meta[trace_id]
            values = [row["ingested_at"], *(row[column] for column in meta_columns), "", "[]",
                      "[" + ",".join(map(str, chunk_ids)) + "]"]
            inserts.append(b"\t".join(_tsv(str(value).encode()) for value in values) + b"\n")
    else:
        old = _read(db, ids, (_HASHED, _WHOLE))
        for trace_id, body in old.items():
            if trace_id not in meta or not body:  # without its metadata row the trace keeps its old row
                continue
            writer = ChunkWriter(db, index, shrink=shrink, return_body=False, keep_digests=True)
            try:
                view = memoryview(body)
                for offset in range(0, len(view), 65536):
                    writer.feed(view[offset:offset + 65536].tobytes())
                chunk_ids, _ = writer.finish()
                expected[trace_id] = list(writer.digests)
            finally:
                writer.close()
            if trace_id in has_new:  # an earlier run wrote the new row: only check it
                continue
            row = meta[trace_id]
            values = [row["ingested_at"], *(row[column] for column in meta_columns), "", "[]",
                      "[" + ",".join(map(str, chunk_ids)) + "]"]
            inserts.append(b"\t".join(_tsv(str(value).encode()) for value in values) + b"\n")
        old.clear()

    if inserts:
        db.query(insert, data=b"".join(inserts))
    if not expected:
        return []
    verified, bad = _verify_new_rows(db, expected)
    if bad:  # a new row that reads back wrong would hide the good old row
        db.query("DELETE FROM traces WHERE notEmpty(chunk_ids) AND trace_id IN {ids:Array(String)}",
                 {"ids": _array(bad)})
    return verified


def _delete_old_rows(db, trace_ids):
    for group in range(0, len(trace_ids), _DELETE_BATCH):
        db.query(f"DELETE FROM traces WHERE {_OLD} AND trace_id IN {{ids:Array(String)}}",
                 {"ids": _array(trace_ids[group:group + _DELETE_BATCH])})


def _iter_sliced(db, trace_id, slice_bytes=_SLICE_BYTES):
    """Yield one whole body in <= `slice_bytes` slices so reading a 100 MiB trace never buffers it whole."""
    params, where = {"id": trace_id}, f"trace_id = {{id:String}} AND {_OLD} AND empty(chunks)"
    rows = list(_iter_rows(
        db,
        f"SELECT length(trace) AS n FROM traces WHERE {where} LIMIT 1 "
        "SETTINGS max_threads = 1, max_block_size = 1",
        params,
    ))
    total = int(rows[0]["n"]) if rows else 0
    for offset in range(0, total, slice_bytes):
        raw = db.query(
            f"SELECT base64Encode(substring(trace, {offset + 1}, {slice_bytes})) FROM traces WHERE {where} LIMIT 1 "
            "SETTINGS max_threads = 1, max_block_size = 1 FORMAT TSVRaw",
            params,
        ) or b""
        yield base64.b64decode(raw.strip())


def _read_sliced(db, trace_id):
    """One whole body, a slice per query: reading a 100 MiB trace at once can pass ClickHouse's memory cap."""
    return b"".join(_iter_sliced(db, trace_id))
