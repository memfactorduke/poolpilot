#!/usr/bin/env python3
"""Private account, model, and trace dashboard for a local CLIProxyAPI instance."""
import argparse
import asyncio
import base64
import codecs
from collections import deque
from concurrent.futures import CancelledError as FutureCancelledError, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from email.utils import formatdate
import gzip
import hashlib
from http import HTTPStatus, client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import inspect
import io
import json
import math
import os
from pathlib import Path
import re
import resource
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import weakref
import zlib

import speeds
import trace_chunks
import traces
import usage_source
from reauth import Reauth, ReauthError
from model_policy import ModelPolicy, excluded
from auth_history import AuthHistory, timestamp
from alerts import Alerts
from resets import CLAUDE_STATUS_URL, BankedResets, claude_grants, fable_grants, fable_summary, summary as reset_summary
import drain
import speed_check

WEB = Path(__file__).resolve().parent / "web"
MANAGEMENT = "/v8/management"
RESERVE_PRIORITY = drain.RESERVE_PRIORITY
# Claude quota is read this often for the account at the front of the drain queue, so it steps back before
# its session runs out, and every five minutes for the rest.
DRAIN_HEAD_QUOTA_SECONDS = 120
QUOTA_SECONDS = 300
USAGE_READ_LAG = 120  # seconds a usage read may trail behind what a reply already reported
QUOTA_RETRY_SECONDS = 60  # a failed usage read is tried again after this, doubling while it keeps failing
# An Ultrafast request that an account served at another speed: the plugin's graceful fallback.
FALLBACK_SQL = "requested_tier = 'ultrafast' AND effective_tier != 'ultrafast' AND account != ''"
# Errors that aren't worth an alert: the client hung up (499), or something probed a path that isn't an API
# (404 with no model or provider, such as a local app polling /api/hello). They still show in Traces.
# Trace storage health: the ingester runs every few seconds, so judge it over recent passes. A single good pass
# must not hide storage that fails most of the time.
INGEST_WINDOW = 100
INGEST_STALE_SECONDS = 120
INGEST_FLAKY_SHARE = 0.2
DISK_CHECK_SECONDS = 300
DISK_WARN_FREE = 0.15
DISK_CRITICAL_FREE = 0.05
NOISE_SQL = "status = 499 OR (status = 404 AND model = '' AND provider = '')"
ERROR_REASONS_KEPT = 256
MAX_TAILNET_DEVICES = 512
ROUTING_CACHE_SECONDS = 10.0
ROUTING_BURST_COALESCE_SECONDS = 1.5
ROUTING_MAX_CLIENTS = 4096
CODEX_CATALOG_CACHE_SECONDS = 15.0
EVENTS_CACHE_SECONDS = 2.0
TRACE_STREAM_SLICE_BYTES = 32768
TRACE_LIST_DEFAULT_LIMIT = 50
TRACE_LIST_UINT32_MAX = 0xFFFFFFFF
HTTP_MAX_WORKERS = 32
HTTP_MAX_STREAM_WORKERS = 16
HTTP_MAX_CONNECTIONS = 4096
HTTP_IDLE_TIMEOUT = 15.0
HTTP_REQUEST_TIMEOUT = 30.0
HTTP_MAX_HEADER_BYTES = 32768
HTTP_MAX_HEADERS = 100
_SECURITY_HEADERS_BYTES = (
    b"Cache-Control: no-store\r\n"
    b"X-Content-Type-Options: nosniff\r\n"
    b"Referrer-Policy: no-referrer\r\n"
    b"Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; "
    b"frame-ancestors 'none'; object-src 'none'; base-uri 'none'\r\n"
)
_OVERLOADED_BODY = b'{"error":"Server is busy. Try again shortly."}'
_OVERLOADED_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json; charset=utf-8\r\n"
    b"Retry-After: 2\r\n"
    b"Connection: close\r\n"
    + f"Content-Length: {len(_OVERLOADED_BODY)}\r\n".encode("ascii")
    + _SECURITY_HEADERS_BYTES
    + b"\r\n"
    + _OVERLOADED_BODY
)
# Failed traces whose message isn't in memory (a restart came between ingestion and the feed) are read back from
# storage, at most this many per feed pass.
STORED_REASON_READS = 10
# Anthropic refuses a model to Claude Code builds older than the model's minimum version.
VERSION_FLOOR = re.compile(r"Claude Code (\d+\.\d+\.\d+) does not support this model; "
                           r"version (\d+\.\d+\.\d+) or newer is required")
HEADLINE_NOISE_SQL = "status = 404 AND model = '' AND provider = ''"
# When a trace counts as traffic. A WebSocket session is traced only once it closes, hours after it opened if its
# client kept working, so it counts then. The table is named because the traffic query calls this `started_at`.
TRAFFIC_AT_SQL = ("if(trace_metadata.downstream_transport = 'websocket', trace_metadata.ingested_at, "
                  "trace_metadata.started_at)")
TIER_NAMES = {"priority": "Fast", "fast": "Fast", "ultrafast": "Ultrafast", "flex": "Flex"}
EVENT_WINDOW = 7 * 86400
# "Served as requested" windows, in days, and how long one ClickHouse read of them is reused.
FIDELITY_WINDOWS = {"7d": 7, "30d": 30}
FIDELITY_CACHE_SECONDS = 300
SPEED_WINDOWS = {"24h": 1, "7d": 7}
SPEED_CACHE_SECONDS = 120
# Turns shorter than this are mostly fixed overhead, so they say little about generation speed.
SPEED_MIN_TOKENS = 50
SPEED_LABELS = {"standard": "Standard", "fast": "Fast", "ultrafast": "Ultrafast", "flex": "Flex", "": "Not reported"}
# Token burn windows, in seconds, and how long one ClickHouse read of them is reused.
BURN_WINDOWS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
BURN_WINDOW_NAMES = {"1h": "hour", "24h": "24 hours", "7d": "7 days", "30d": "30 days"}
BURN_CACHE_SECONDS = 120
# A daily rate needs at least an hour of history, so a pool minutes old doesn't turn one turn into a huge figure.
BURN_MIN_SECONDS = 3600
# Live burn: tokens a second over the turns that finished in the last five minutes, reread at most this often.
LIVE_BURN_SECONDS = 300
LIVE_BURN_CACHE_SECONDS = 5
# Turns still running this long are counted when they finish, so the live read looks back this far for their start.
LIVE_BURN_LONGEST_TURN = 6 * 3600


def percent_of(part, whole):
    return round(100 * part / whole, 1) if whole else None


def fidelity_message(window):
    """One relayable sentence for a "served as requested" window."""
    days, turns = window["days"], window["requests"]
    if not turns:
        return f"No requests reached a provider in the last {days} days."
    if not window["fell_back"]:
        return f"All {turns:,} requests in the last {days} days ran at the speed, model and effort they asked for."
    parts = [f"{count:,} at another {name}" for name, count in
             (("speed", window["speed"]), ("model", window["model"]), ("effort", window["effort"])) if count]
    text = (f"{window['percent']}% of requests in the last {days} days ({window['fell_back']:,} of {turns:,}) "
            f"didn't run as asked: {', '.join(parts)}.")
    if window["ultrafast_fell_back"]:
        text += (f" {window['ultrafast_percent']}% of Ultrafast requests ({window['ultrafast_fell_back']:,} of "
                 f"{window['ultrafast']:,}) ran as Fast.")
    return text


def speed_message(group):
    """One relayable sentence for a speed group's last 7 days."""
    window = group["windows"]["7d"]
    how = SPEED_LABELS.get(group["requested"], group["requested"])
    rate = window["tps"] if window["tps"] is not None else window["end_to_end_tps"]
    kind = "tokens/s" if window["tps"] is not None else "tokens/s end to end"
    return f"{group['model']} ({how}): {rate} {kind} over {window['turns']:,} turns in the last 7 days."


def duration_words(seconds):
    """"5 hours" under two days, then "3 days" or "2.5 days"."""
    if seconds < 2 * 86400:
        hours = max(1, round(seconds / 3600))
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{round(seconds / 86400, 1):g} days"


BURN_KINDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")


def burn_window(seconds, sums, turns, first_at, now):
    """Average tokens a day over one window. `sums` has the window's totals for each of BURN_KINDS.

    `tokens` and `per_day` are input plus output; cached input is part of input and reasoning part of output.
    The window only counts time since the pool's first recorded turn (`first_at`, Unix seconds), so a pool set up
    3 days ago reports its 7- and 30-day figures over 3 days instead of diluting them with days before it existed.
    The hour window extrapolates to a day. With nothing recorded yet there is no rate."""
    sums = {kind: int(sums.get(kind) or 0) for kind in BURN_KINDS}
    tokens = sums["input_tokens"] + sums["output_tokens"]
    if first_at is None:
        return {"seconds": seconds, "covered_seconds": None, "since_setup": False, "turns": 0, "tokens": 0,
                "per_day": None, **{kind: 0 for kind in BURN_KINDS}, **{f"{kind}_per_day": None for kind in BURN_KINDS}}
    covered = min(seconds, max(now - first_at, BURN_MIN_SECONDS))
    return {"seconds": seconds, "covered_seconds": covered, "since_setup": covered < seconds, "turns": turns,
            "tokens": tokens, "per_day": round(tokens * 86400 / covered), **sums,
            **{f"{kind}_per_day": round(sums[kind] * 86400 / covered) for kind in BURN_KINDS}}


def live_window(stored, unpublished, seconds=LIVE_BURN_SECONDS):
    """Tokens a second over the turns that finished in the last `seconds`.

    `stored` may be a single SQL-aggregated totals dict (`{"turns", ...BURN_KINDS}`) or an iterable of turns
    already in `turn_speeds`; `unpublished` are finished turns of WebSocket sessions still open (either a list
    of turn dicts or a pre-aggregated totals dict). When both are iterables of turn dicts, a turn in both is
    counted once, by its `key`."""
    if isinstance(stored, dict):
        stored_turns = int(stored.get("turns") or 0)
        stored_sums = {kind: int(stored.get(kind) or 0) for kind in BURN_KINDS}
        if isinstance(unpublished, dict):
            extra_count = int(unpublished.get("turns") or 0)
            sums = {kind: stored_sums[kind] + int(unpublished.get(kind) or 0) for kind in BURN_KINDS}
        else:
            extra_count = len(unpublished)
            sums = {kind: stored_sums[kind] + sum(int(turn[kind]) for turn in unpublished) for kind in BURN_KINDS}
        total_turns = stored_turns + extra_count
    else:
        known = {turn["key"] for turn in stored}
        extra = [turn for turn in unpublished if turn["key"] not in known]
        extra_count = len(extra)
        turns = [*stored, *extra]
        total_turns = len(turns)
        sums = {kind: sum(int(turn[kind]) for turn in turns) for kind in BURN_KINDS}
    tokens = sums["input_tokens"] + sums["output_tokens"]
    window = {"seconds": seconds, "turns": total_turns, "open_session_turns": extra_count, "tokens": tokens,
              "per_second": round(tokens / seconds, 1), **sums,
              **{f"{kind}_per_second": round(sums[kind] / seconds, 1) for kind in BURN_KINDS}}
    window["message"] = (
        f"{window['per_second']:,.1f} tokens a second over the last {seconds // 60} minutes: "
        f"{window['input_tokens_per_second']:,.1f} input ({window['cached_input_tokens_per_second']:,.1f} cached) and "
        f"{window['output_tokens_per_second']:,.1f} output, from {total_turns:,} turns"
        + (f", {extra_count:,} of them in sessions still open." if extra_count else "."))
    return window


def burn_message(key, window):
    """One relayable sentence for a token burn window."""
    if window["per_day"] is None:
        return "No tokens recorded yet. Daily averages start with the first completed request."
    span = (f"the last {BURN_WINDOW_NAMES[key]}" if not window["since_setup"]
            else f"the {duration_words(window['covered_seconds'])} since recording started")
    return (f"{window['per_day']:,} tokens a day over {span}: {window['input_tokens']:,} input "
            f"({window['cached_input_tokens']:,} cached) and {window['output_tokens']:,} output "
            f"({window['reasoning_tokens']:,} reasoning) in {window['turns']:,} turns.")


def tier_name(tier):
    return TIER_NAMES.get(tier, "Standard")


def policy_has_ultrafast(policy):
    """Whether a scheduler policy names any Ultrafast credential, in either the list or the legacy key."""
    ids = policy.get("ultrafast_auth_ids")
    listed = isinstance(ids, list) and any(isinstance(item, str) and item.strip() for item in ids)
    return listed or bool(str(policy.get("ultrafast_auth_id") or "").strip())


def is_fallback(row):
    return row.get("requested_tier") == "ultrafast" and row.get("effective_tier") != "ultrafast" and bool(row.get("account"))


CODEX_CLIENT_VERSION = "0.177.4"
# Anthropic only offers Claude limit resets to Claude Code, which it recognizes by this User-Agent.
CLAUDE_CLIENT_VERSION = "2.1.322"
# ChatGPT plans whose subscription includes Ultrafast, matching the Codex app's own plan picker.
ULTRAFAST_PLANS = {"promax"}
ULTRAFAST_TIER = {"id": "ultrafast", "name": "Ultrafast",
                  "description": "The fastest available responses for latency-sensitive work"}
NATIVE_CATALOG_SECONDS = 1800
CLAUDE_PLAN_SECONDS = 6 * 3600
# Weekly allowance relative to the smallest plan, which the menu's weekly pool percentage weighs.
# Codex (OpenAI publishes no multiples): Plus and standard Business 1x. On 2026-10-29 OpenAI doubled
# Pro $100 (5x to 10x), Pro $500 (25x to 50x) and premium Business (5x to 10x), and cancelled the
# planned Pro $200 cut from 20x to 10x, so Pro $200 stays 20x.
PLAN_WEIGHTS = {'plus': 1, 'team': 1, 'business': 1, 'prolite': 10, 'self_serve_business_prolite': 10,
                'pro': 20, 'promax': 50}
# Claude (claude.com/pricing since 2026-10-30): Pro 1x, Max 5x, Ultra 10x a week. Ultra's old
# "Max 20x" name described its five-hour window, which verified Ultra accounts no longer have.
# Team seats (support.claude.com "What is the Team plan?"): Standard 1.25x and Premium 6.25x Pro
# per session. Anthropic gives no weekly multiple for Team, so the session one stands in.
CLAUDE_WEIGHTS = {'pro': 1, 'max': 5, 'ultra': 10, 'team': 1.25, 'team_premium': 6.25}
# Newest generation first, then Astra before Sol within a generation.
CAPABILITY_ORDER = ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-6-luna']


def codex_picker_model(model, version):
    """Restore the Persistent option filtered out by CLIProxyAPI 8.0.67."""
    if model.get("slug") != "gpt-6.3-astra" or tuple(map(int, version.split("."))) < (0, 177, 0):
        return model
    messages = model.get("model_messages")
    levels = model.get("supported_reasoning_levels")
    if not isinstance(messages, dict) or not isinstance(levels, list) or not levels:
        return model
    instructions = messages.get("persistent_instructions")
    budget = messages.get("persistent_turn_budget")
    seconds = budget.get("budget_seconds") if isinstance(budget, dict) else None
    if not isinstance(instructions, str) or not instructions.strip() or type(seconds) is not int or seconds <= 0:
        return model
    if any(not isinstance(level, dict) or level.get("effort") == "persistent" for level in levels):
        return model
    # This is a Codex client mode. Codex itself sends the corresponding wire effort.
    option = {"effort": "persistent", "description": "Keep working on long-running tasks"}
    return {**model, "supported_reasoning_levels": [*levels, option]}


def account_plan(provider, seat, file, detected):
    """An account's plan and weight, freshest evidence first, so a plan that changes upstream changes here too.

    `detected` is what the provider said most recently: a Codex usage reply's `plan_type`, or the Claude profile
    the hub reads every CLAUDE_PLAN_SECONDS. Then comes the plan in the Codex sign-in token, then the plan set by
    hand in the account metadata, which only stands in when the provider says nothing the hub can weigh. A `weight`
    in the account metadata overrides the plan's.
    """
    weights = CLAUDE_WEIGHTS if provider == 'claude' else PLAN_WEIGHTS
    claims = file.get('id_token') if isinstance(file.get('id_token'), dict) else {}
    token = claims.get('plan_type') or claims.get('chatgpt_plan_type') or file.get('plan_type') or ''
    for plan in (detected, token):
        if plan in weights:
            break
    else:
        plan = seat.get('plan') or detected or token or ''
    weight = seat.get('weight')
    return plan, weights.get(plan) if weight is None else weight


def ultrafast_entitlement(seat, plan, native_tiers, account_models, configured_models):
    """Return the models an account may serve at Ultrafast and the evidence used.

    Evidence, strongest first: an explicit `ultrafast: false` operator setting, then the
    account's own upstream Codex catalog once fetched (`native_tiers` non-empty, which
    prevents stale `"ultrafast": true` or plan metadata from fabricating Ultrafast models
    when the live catalog lists none). Only while `native_tiers` is empty (not yet fetched)
    do `"ultrafast": true` or a plan that includes Ultrafast fall back to the hub's
    configured Ultrafast models.
    """
    native = sorted(slug for slug, tiers in native_tiers.items()
                    if any(tier.get('id') == 'ultrafast' for tier in tiers))
    planned = sorted(set(configured_models) & set(account_models))
    override = seat.get('ultrafast')
    if override is False:
        return [], 'operator'
    if native:
        return native, 'operator' if override is True else 'catalog'
    if native_tiers:
        return [], None
    if override is True:
        return planned, 'operator'
    if plan in ULTRAFAST_PLANS and planned:
        return planned, 'plan'
    return [], None


class CachedResponse:
    """Immutable pre-serialized JSON response bytes + lazily compressed gzip bytes."""
    __slots__ = ("raw", "_gz")

    def __init__(self, payload):
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._gz = None

    def bytes_for(self, gzip_ok):
        if not gzip_ok:
            return self.raw, False
        gz = self._gz
        if gz is None:
            gz = gzip.compress(self.raw, compresslevel=5)
            self._gz = gz
        return gz, True


def _iter_rows(db, sql, params=None):
    """Stream ClickHouse rows when `db.iter_rows` is available, else fall back to `db.rows`."""
    if hasattr(db, "iter_rows"):
        return db.iter_rows(sql, params)
    return iter(db.rows(sql, params))


def _stream_response_lines(resp, chunk_size=65536):
    """Yield lines from an HTTPResponse in fixed-size reads without byte-at-a-time chunked readline()."""
    buf = bytearray()
    while True:
        chunk = resp.read(chunk_size)
        if not chunk:
            if buf:
                yield bytes(buf).rstrip(b"\r\n")
            return
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl < 0:
                buf.extend(chunk[start:])
                break
            if buf:
                buf.extend(chunk[start:nl])
                yield bytes(buf).rstrip(b"\r")
                buf.clear()
            else:
                yield chunk[start:nl].rstrip(b"\r")
            start = nl + 1


def _pack_catalog(catalog):
    """Store one Codex catalog dict zlib-compressed in RAM."""
    if isinstance(catalog, (bytes, bytearray)):
        return bytes(catalog)
    return zlib.compress(json.dumps(catalog, separators=(",", ":")).encode("utf-8"), level=6)


def _unpack_catalog(value):
    if isinstance(value, (bytes, bytearray)):
        return json.loads(zlib.decompress(value))
    return value


def _fallback_iter_body_chunks(db, trace_id, started_at=None, batch_ids=16, slice_bytes=262144):
    """Streaming body chunk iterator fallback when `trace_chunks.iter_body_chunks` is not present."""
    if not re.fullmatch(r"[0-9a-f]{64}", trace_id):
        return
    where = " AND started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC')" if started_at else ""
    params = {"id": trace_id, **({"started": started_at} if started_at else {})}
    # Prefer chunk_ids, then legacy hash chunks, then legacy whole trace.
    rows = db.rows(
        f"SELECT arrayStringConcat(arrayMap(x -> toString(x), chunk_ids), ',') AS chunk_ids, "
        f"arrayStringConcat(chunks, ',') AS chunks, length(trace) AS n "
        f"FROM traces WHERE trace_id = {{id:String}}{where} ORDER BY ingested_at DESC LIMIT 1 "
        f"SETTINGS max_threads = 1, max_block_size = 8",
        params,
    )
    if not rows:
        return
    meta = rows[0]
    raw_ids = meta.get("chunk_ids") or ""
    if raw_ids:
        id_list = [int(value) for value in raw_ids.split(",") if value]
        for offset in range(0, len(id_list), batch_ids):
            batch = id_list[offset:offset + batch_ids]
            unique = sorted(set(batch))
            found = {}
            sql = (f"SELECT id, base64Encode(data) AS data FROM {trace_chunks.CHUNK_TABLE} "
                   "WHERE id IN {ids:Array(UInt64)} SETTINGS max_threads = 1, max_block_size = 64, "
                   "output_format_parallel_formatting = 0")
            qparams = {"ids": "[" + ",".join(map(str, unique)) + "]"}
            for row in _iter_rows(db, sql, qparams):
                found[int(row["id"])] = base64.b64decode(row["data"])
            for cid in batch:
                yield found.get(cid, trace_chunks.MISSING)
        return
    raw_hashes = meta.get("chunks") or ""
    if raw_hashes:
        hash_list = [value for value in raw_hashes.split(",") if re.fullmatch(r"[0-9a-f]{32}", value)]
        for offset in range(0, len(hash_list), batch_ids):
            batch = hash_list[offset:offset + batch_ids]
            unique = sorted(set(batch))
            found = {}
            sql = (f"SELECT hash, base64Encode(data) AS data FROM {trace_chunks.HASH_TABLE} "
                   "WHERE hash IN {h:Array(String)} LIMIT 1 BY hash SETTINGS max_threads = 1, "
                   "max_block_size = 64, output_format_parallel_formatting = 0")
            qparams = {"h": "[" + ",".join("'" + h + "'" for h in unique) + "]"}
            for row in _iter_rows(db, sql, qparams):
                found[row["hash"]] = base64.b64decode(row["data"])
            for hval in batch:
                yield found.get(hval, trace_chunks.MISSING)
        return
    length = int(meta.get("n") or 0)
    for offset in range(0, length, slice_bytes):
        slice_rows = db.rows(
            f"SELECT base64Encode(substring(trace, {offset + 1}, {slice_bytes})) AS data FROM traces "
            f"WHERE trace_id = {{id:String}}{where} AND empty(chunk_ids) AND empty(chunks) "
            "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 1",
            params,
        )
        if slice_rows and slice_rows[0].get("data"):
            yield base64.b64decode(slice_rows[0]["data"])


def _fallback_read_tail_chunks(db, trace_id, started_at=None, max_chunks=2, tail_bytes=262144):
    """Fetch trailing chunks scanning backward until `=== RESPONSE ===` or `tail_bytes` is reached."""
    if not re.fullmatch(r"[0-9a-f]{64}", trace_id):
        return b""
    where = " AND started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC')" if started_at else ""
    params = {"id": trace_id, **({"started": started_at} if started_at else {})}
    max_bytes = max(4096, int(tail_bytes))
    initial = max(1, int(max_chunks))
    rows = db.rows(
        f"SELECT arrayStringConcat(arrayMap(x -> toString(x), chunk_ids), ',') AS chunk_ids, "
        f"arrayStringConcat(chunks, ',') AS chunks, length(trace) AS n "
        f"FROM traces WHERE trace_id = {{id:String}}{where} ORDER BY ingested_at DESC LIMIT 1 "
        f"SETTINGS max_threads = 1, max_block_size = 8",
        params,
    )
    if not rows:
        return b""
    meta = rows[0]
    raw_ids = meta.get("chunk_ids") or ""
    if raw_ids:
        id_list = [int(value) for value in raw_ids.split(",") if value]
        if not id_list:
            return b""
        parts = []
        total = 0
        end = len(id_list)
        step = initial
        while end > 0 and total < max_bytes:
            start = max(0, end - step)
            window = id_list[start:end]
            found = {}
            sql = (f"SELECT id, base64Encode(data) AS data FROM {trace_chunks.CHUNK_TABLE} "
                   "WHERE id IN {ids:Array(UInt64)} SETTINGS max_threads = 1, max_block_size = 64")
            for row in _iter_rows(db, sql, {"ids": "[" + ",".join(map(str, sorted(set(window)))) + "]"}):
                found[int(row["id"])] = base64.b64decode(row["data"])
            chunk_blob = b"".join(found.get(cid, b"") for cid in window)
            parts.append(chunk_blob)
            total += len(chunk_blob)
            if b"=== RESPONSE ===" in chunk_blob:
                break
            end = start
            step = 4
        return b"".join(reversed(parts))
    raw_hashes = meta.get("chunks") or ""
    if raw_hashes:
        hash_list = [value for value in raw_hashes.split(",") if re.fullmatch(r"[0-9a-f]{32}", value)]
        if not hash_list:
            return b""
        parts = []
        total = 0
        end = len(hash_list)
        step = initial
        while end > 0 and total < max_bytes:
            start = max(0, end - step)
            window = hash_list[start:end]
            found = {}
            sql = (f"SELECT hash, base64Encode(data) AS data FROM {trace_chunks.HASH_TABLE} "
                   "WHERE hash IN {h:Array(String)} LIMIT 1 BY hash SETTINGS max_threads = 1, max_block_size = 64")
            for row in _iter_rows(db, sql, {"h": "[" + ",".join("'" + h + "'" for h in sorted(set(window))) + "]"}):
                found[row["hash"]] = base64.b64decode(row["data"])
            chunk_blob = b"".join(found.get(hval, b"") for hval in window)
            parts.append(chunk_blob)
            total += len(chunk_blob)
            if b"=== RESPONSE ===" in chunk_blob:
                break
            end = start
            step = 4
        return b"".join(reversed(parts))
    length = int(meta.get("n") or 0)
    if length <= 0:
        return b""
    start = max(1, length - max_bytes + 1)
    slice_rows = db.rows(
        f"SELECT base64Encode(substring(trace, {start}, {max_bytes})) AS data FROM traces "
        f"WHERE trace_id = {{id:String}}{where} AND empty(chunk_ids) AND empty(chunks) "
        "ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1, max_block_size = 1",
        params,
    )
    return base64.b64decode(slice_rows[0]["data"]) if slice_rows and slice_rows[0].get("data") else b""


def http(url, headers=None, method="GET", data=None, timeout=12):
    request = Request(url, headers=headers or {}, method=method, data=data)
    with urlopen(request, timeout=timeout) as response:
        return response.read()


class ClickHouse:
    _POOL_MAX = 8
    _POOL_IDLE_TTL = 20.0

    def __init__(self, config):
        self.url = config["url"].rstrip("/") + "/"
        self.database = config.get("database", "poolpilot")
        self.lock = Lock()
        parsed = urlsplit(self.url)
        self._scheme = parsed.scheme or "http"
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path or "/"
        self._pool = []  # [(conn, returned_monotonic), ...]
        self._pool_lock = Lock()

        self.headers = {
            "X-ClickHouse-User": config["user"],
            "X-ClickHouse-Key": Path(config["password_file"]).read_text().strip(),
            "Content-Type": "application/octet-stream",
            "Connection": "keep-alive",
        }

    def _new_conn(self, timeout=35):
        if self._scheme == "https":
            return http_client.HTTPSConnection(self._host, self._port, timeout=timeout)
        return http_client.HTTPConnection(self._host, self._port, timeout=timeout)

    @staticmethod
    def _is_idle_socket_usable(sock):
        if sock is None:
            return False
        try:
            fd = sock.fileno()
            if fd < 0:
                return False
            pending = getattr(sock, "pending", None)
            if callable(pending) and pending() > 0:
                return False
            if hasattr(select, "poll"):
                poller = select.poll()
                poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR | select.POLLNVAL)
                if poller.poll(0):
                    return False
            else:
                readable, _, errored = select.select([fd], [], [fd], 0)
                if readable or errored:
                    return False
            return True
        except (OSError, ValueError):
            return False

    def _acquire(self, timeout=35):
        now = time.monotonic()
        with self._pool_lock:
            while self._pool:
                conn, returned_at = self._pool.pop()
                if now - returned_at < self._POOL_IDLE_TTL and self._is_idle_socket_usable(conn.sock):
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        self._close_conn(conn)
                        continue
                    return conn, True
                self._close_conn(conn)
        return self._new_conn(timeout), False

    def _release(self, conn, reusable):
        if not reusable:
            self._close_conn(conn)
            return
        with self._pool_lock:
            if len(self._pool) < self._POOL_MAX:
                self._pool.append((conn, time.monotonic()))
                return
        self._close_conn(conn)

    @staticmethod
    def _close_conn(conn):
        try:
            conn.close()
        except Exception:
            pass

    def close(self):
        with self._pool_lock:
            conns, self._pool = self._pool, []
        for conn, _ in conns:
            self._close_conn(conn)

    def _request_target(self, sql, params=None):
        query = {"database": self.database, "query": sql}
        query.update({f"param_{key}": value for key, value in (params or {}).items()})
        return self._base_path + "?" + urlencode(query)

    def _open_response(self, sql, params=None, data=None, timeout=35):
        target = self._request_target(sql, params)
        body = data or b""
        for attempt in (0, 1):
            conn, reused = self._acquire(timeout)
            try:
                conn.request("POST", target, body=body, headers=self.headers)
                resp = conn.getresponse()
            except (http_client.HTTPException, OSError):
                self._close_conn(conn)
                if reused and attempt == 0:
                    continue
                raise
            if resp.status >= 400:
                err_body = b""
                try:
                    err_body = resp.read(8192)
                finally:
                    self._close_conn(conn)
                raise HTTPError(self.url + target.lstrip("/"), resp.status, resp.reason, resp.headers,
                                io.BytesIO(err_body))
            return conn, resp
        raise OSError("ClickHouse connection failed")

    def _open_with_memory_retry(self, sql, params=None, data=None, timeout=35):
        # ClickHouse can briefly cancel a query or insert at its server-wide cap while a
        # background merge releases memory. Retry only MEMORY_LIMIT_EXCEEDED before reading.
        for delay in (0.2, 0.5, 1, 2, None):
            try:
                return self._open_response(sql, params, data, timeout=timeout)
            except HTTPError as error:
                if delay is None or error.code != 500:
                    raise
                with error:
                    if b"MEMORY_LIMIT_EXCEEDED" not in error.read(8192):
                        raise
                time.sleep(delay)
        raise OSError("ClickHouse request failed")

    def query(self, sql, params=None, data=None):
        conn, resp = self._open_with_memory_retry(sql, params, data, timeout=35)
        reusable = False
        try:
            payload = resp.read()
            reusable = not resp.will_close
            return payload
        finally:
            self._release(conn, reusable)

    def iter_lines(self, sql, params=None, data=None):
        """Stream response lines from ClickHouse over a pooled keep-alive connection."""
        conn, resp = self._open_with_memory_retry(sql, params, data, timeout=35)
        reusable = False
        try:
            for line in _stream_response_lines(resp):
                yield line
            reusable = not resp.will_close
        finally:
            self._release(conn, reusable)

    def iter_rows(self, sql, params=None):
        """Stream parsed JSONEachRow dicts line-by-line without buffering the full response."""
        for line in self.iter_lines(sql + " FORMAT JSONEachRow", params):
            if line:
                yield json.loads(line)

    def rows(self, sql, params=None):
        return list(self.iter_rows(sql, params))


def paid_cap(config, label, name):
    """Dollars of extra usage a Claude account may bill each month as the last resort; 0 unless configured.

    `claude_paid_caps` in the config maps an account's label or email to its cap, e.g. {"ai": 100}.
    """
    caps = {str(key).casefold(): value for key, value in (config.get("claude_paid_caps") or {}).items()}
    email = re.sub(r"^claude-[0-9a-f]+-|\.json$", "", name)
    for key in (label, email, name):
        value = caps.get(str(key).casefold())
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    return 0.0


def claude_out_message(accounts):
    """Why Claude has nobody to answer, and when the first account is back."""
    now = datetime.now(timezone.utc)
    back = []
    for account in accounts:
        times = [drain.parse_time((account.get("drain") or {}).get("out_until"))]
        if not account.get("available") and account.get("status") != "Held out":
            times.append(drain.parse_time(account.get("cooldown_until")))
        known = [moment for moment in times if moment]
        if known and max(known) > now:
            back.append((max(known), account["label"]))
    if not back:
        return "Claude has no working account. Requests wait up to 5 hours for one to come back, then fail."
    moment, label = min(back)
    return (f"Claude has no working account until {drain.clock(moment)}, when {label} is back. Requests wait for it "
            "instead of failing; a banked reset brings an account back sooner.")


class Proxy:
    def __init__(self, config):
        self.url = config.get("url", "http://127.0.0.1:8317")
        self.client_key = Path(config["client_key_file"]).read_text().strip()
        self.admin_key = Path(config["management_key_file"]).read_text().strip()

    def get_models(self, provider, client_version=CODEX_CLIENT_VERSION):
        headers = {"Authorization": f"Bearer {self.client_key}"}
        path = "/v1/models"
        if provider == "codex":
            path += "?" + urlencode({"client_version": client_version})
        if provider == "claude":
            headers["Anthropic-Version"] = "2023-06-01"
            headers["X-PoolPilot-Catalog"] = "claude"
        data = json.loads(http(self.url + path, headers))
        return data.get("models", data.get("data", []))

    def inventory(self, provider):
        catalog = {model.get('slug') or model.get('id'): model for model in self.get_models(provider)}
        models = []
        for definition in self.manage('/routing/model-definitions/' + provider).get('models', []):
            model = {**definition, **catalog.get(definition['id'], {})}
            models.append({key: model[key] for key in ('id', 'slug', 'display_name', 'service_tiers') if key in model})
        return models

    def manage(self, path, method="GET", body=None, timeout=12):
        headers = {"Authorization": f"Bearer {self.admin_key}", "Content-Type": "application/json"}
        raw = http(self.url + MANAGEMENT + path, headers, method,
                   json.dumps(body).encode() if body is not None else None, timeout)
        return json.loads(raw) if raw else {}

    def configuration(self):
        headers = {"Authorization": f"Bearer {self.admin_key}"}
        with urlopen(Request(self.url + MANAGEMENT + '/config', headers=headers), timeout=12) as response:
            return json.load(response), response.headers['ETag']

    def configure_exclusions(self, rules, revision):
        headers = {"Authorization": f"Bearer {self.admin_key}", "Content-Type": "application/json", "If-Match": revision}
        request = Request(self.url + MANAGEMENT + '/config/oauth/excluded-models',
                          headers=headers, method='PATCH', data=json.dumps(rules).encode())
        try:
            with urlopen(request, timeout=12) as response:
                response.read()
        except HTTPError as error:
            if error.code == 412:
                raise ReauthError(409, 'Proxy configuration changed. Refresh and try again.') from error
            raise

    def native_catalog(self, auth_index, account_id, client_version=CODEX_CLIENT_VERSION):
        """Read one Codex account's own upstream catalog: {slug: [service tier, ...]}."""
        headers = {"Authorization": "Bearer $TOKEN$", "Accept": "application/json",
                   "User-Agent": f"codex_cli_rs/{client_version}", "originator": "codex_cli_rs"}
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id
        response = self.manage("/requests/api-call", "POST", {
            "auth_index": auth_index, "method": "GET", "header": headers,
            "url": "https://chatgpt.com/backend-api/codex/models?" + urlencode({"client_version": client_version}),
        }, timeout=16)
        if response.get("status_code") != 200:
            raise ValueError("Native catalog unavailable")
        return {model["slug"]: [tier for tier in model.get("service_tiers") or [] if isinstance(tier, dict)]
                for model in json.loads(response["body"]).get("models", [])
                if isinstance(model, dict) and isinstance(model.get("slug"), str)}

    def codex_call(self, auth_index, account_id, method, url, body=None):
        """Call chatgpt.com as one Codex account; the proxy substitutes the account's token."""
        headers = {"Authorization": "Bearer $TOKEN$", "Accept": "application/json",
                   "User-Agent": f"codex_cli_rs/{CODEX_CLIENT_VERSION}", "originator": "codex_cli_rs"}
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id
        call = {"auth_index": auth_index, "method": method, "url": url, "header": headers}
        if body is not None:
            headers["Content-Type"] = "application/json"
            call["data"] = json.dumps(body)
        response = self.manage("/requests/api-call", "POST", call, timeout=30)
        try:
            data = json.loads(response.get("body") or "{}")
        except ValueError:
            data = None
        return response.get("status_code"), data

    def claude_call(self, auth_index, method, url, body=None):
        """Call api.anthropic.com as one Claude account, the way Claude Code does; the proxy substitutes the token."""
        headers = {"Authorization": "Bearer $TOKEN$", "Accept": "application/json", "Content-Type": "application/json",
                   "Anthropic-Beta": "oauth-2025-04-20",
                   "User-Agent": f"claude-cli/{CLAUDE_CLIENT_VERSION} (external, cli)"}
        call = {"auth_index": auth_index, "method": method, "url": url, "header": headers}
        if body is not None:
            call["data"] = json.dumps(body)
        response = self.manage("/requests/api-call", "POST", call, timeout=30)
        try:
            data = json.loads(response.get("body") or "{}")
        except ValueError:
            data = None
        return response.get("status_code"), data

    def claude_profile(self, auth_index):
        """Read one Claude account's organization from the profile Claude Code itself uses."""
        response = self.manage("/requests/api-call", "POST", {
            "auth_index": auth_index, "method": "GET", "url": "https://api.anthropic.com/api/oauth/profile",
            "header": {"Authorization": "Bearer $TOKEN$", "Accept": "application/json",
                       "Content-Type": "application/json"},
        }, timeout=16)
        if response.get("status_code") != 200:
            raise ValueError("Claude profile unavailable")
        organization = json.loads(response["body"]).get("organization")
        if not isinstance(organization, dict):
            raise ValueError("Claude profile has no organization")
        return organization

    def quota(self, provider, auth_index, account_id):
        """One account's usage windows and the provider's whole reply. Raises UsageReadError when it refuses.

        For Claude this is the same read the banked-reset status comes from (cedar_ember), so one request
        per account covers both: Anthropic answers 429 to an account whose usage is read too often.
        """
        headers = {"Authorization": "Bearer $TOKEN$", "Accept": "application/json"}
        if provider == "codex":
            url = "https://chatgpt.com/backend-api/wham/usage"
            if account_id:
                headers["ChatGPT-Account-ID"] = account_id
            headers["User-Agent"] = f"codex_cli_rs/{CODEX_CLIENT_VERSION}"
        elif provider == "claude":
            url = CLAUDE_STATUS_URL
            headers.update({"Anthropic-Beta": "oauth-2025-04-20", "Content-Type": "application/json",
                            "User-Agent": f"claude-cli/{CLAUDE_CLIENT_VERSION} (external, cli)"})
        else:
            return {}, {}
        response = self.manage("/requests/api-call", "POST", {
            "auth_index": auth_index, "method": "GET", "url": url, "header": headers,
        }, timeout=16)
        if response.get("status_code") != 200:
            raise UsageReadError(usage_failure(response))
        body = json.loads(response["body"])
        if provider == "codex":
            limit = body.get("rate_limit") or {}
            fields = []
            for key, fallback in (("primary_window", "Primary"), ("secondary_window", "Secondary")):
                window = limit.get(key)
                if isinstance(window, dict):
                    seconds = window.get("limit_window_seconds")
                    name = {18000: "Session", 604800: "Weekly"}.get(seconds, fallback)
                    fields.append((name, window))
        else:
            fields = claude_windows(body).items()
        return {name: {"used": window.get("used_percent", window.get("utilization")),
                       "reset": window.get("reset_at", window.get("resets_at"))}
                for name, window in fields if isinstance(window, dict)}, body


class UsageReadError(Exception):
    pass


def claude_windows(body):
    """A Claude usage reply's windows by name: Session, Weekly, and each per-model weekly cap under its model's
    name (the Fable weekly limit reads as "Fable"). Anthropic lists those caps in `limits` as weekly_scoped rows,
    as Claude Code reads them; the fixed Opus and Sonnet keys are from older replies."""
    windows = {name: body.get(key) for name, key in (("Session", "five_hour"), ("Weekly", "seven_day"),
                                                     ("Opus", "seven_day_opus"), ("Sonnet", "seven_day_sonnet"))}
    limits = body.get("limits")
    for row in limits if isinstance(limits, list) else []:
        if not isinstance(row, dict) or row.get("kind") != "weekly_scoped":
            continue
        scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
        model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
        name = model.get("display_name")
        name = name.strip()[:40] if isinstance(name, str) else ""
        if name and name not in ("Session", "Weekly"):
            windows[name] = {"utilization": row.get("percent"), "resets_at": row.get("resets_at")}
    return windows


def usage_failure(response):
    """A refused usage read in a few words: HTTP status, the provider's error type, any Retry-After."""
    try:
        error = json.loads(response.get("body") or "{}").get("error")
    except (ValueError, AttributeError):
        error = None
    kind = error.get("type") if isinstance(error, dict) else error if isinstance(error, str) else None
    headers = {key.lower(): value for key, value in (response.get("header") or {}).items()}
    retry = headers.get("retry-after")
    retry = retry[0] if isinstance(retry, list) and retry else retry
    return " ".join(part for part in (f"HTTP {response.get('status_code')}", kind and f"({str(kind)[:60]})",
                                      retry and f"retry-after {retry}") if part)


ROUTING_WINDOWS = {"1h": (3600, 60), "24h": (86400, 1800)}
TAILSCALE_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def client_app(agent):
    """Name the client app from its User-Agent; device identity comes from the forwarded tailnet address."""
    lowered = agent.lower()
    if lowered.startswith("claude-cli/"):
        return "Claude Code"
    if lowered.startswith("codex desktop"):
        return "Codex desktop"
    if lowered.startswith(("codex-tui", "codex_cli_rs", "codex_exec", "codex-cli")):
        return "Codex CLI"
    if not agent:
        return ""
    return re.split(r"[/ (;]", agent, maxsplit=1)[0][:40] or "Other client"


def version_floor_message(subject, client, user_agent, presented, required):
    """Say who has to act when Anthropic refuses a model for the Claude Code version it was shown.

    The proxy passes a recognized Claude Code app's own version through. Any other app is presented as the proxy's
    built-in Claude Code baseline, so the refusal can name a version the client never ran."""
    def parts(version):
        return tuple(int(part) for part in version.split("."))
    who = client or "a client"
    lead = f"Anthropic refused {subject} for {who}: it needs Claude Code {required} or newer and was shown {presented}."
    actual = re.match(r"claude-cli/(\d+\.\d+\.\d+)", user_agent or "")
    if actual and parts(actual.group(1)) < parts(required):
        return f"{lead} The client runs {actual.group(1)}: update Claude Code there."
    if actual:
        entry = re.search(r"\(external,\s*([^,)]+)", user_agent)
        name = entry.group(1).strip() if entry else "unknown"
        return (f"{lead} The client runs {actual.group(1)}, so the hub's proxy replaced its version because it doesn't "
                f"recognize the app (entrypoint \"{name}\"). Fix on the hub: add \"{name}\" to "
                f"claude-header-defaults.native-entrypoints, or upgrade CLIProxyAPI to a newer Claude baseline.")
    return (f"{lead} The hub's proxy presents non-Claude Code clients as Claude Code {presented}. Fix on the hub: "
            f"upgrade CLIProxyAPI to a newer Claude baseline.")


def load_devices(path, limit=None):
    """Saved tailnet devices (address -> name and OS); none if the file is missing or unreadable."""
    try:
        saved = json.loads(path.read_text())
        entries = [(address, {"name": entry["name"], "os": entry.get("os", ""), "self": False})
                   for address, entry in saved.items() if isinstance(entry, dict) and entry.get("name")]
        return dict(entries[-limit:] if limit and len(entries) > limit else entries)
    except (OSError, ValueError, AttributeError):
        return {}


class _SQLiteStore:
    """Small WAL-backed SQLite store with a 128 KiB page cache cap and safe reconnect."""

    def __init__(self, path, schema_sql):
        self.path = Path(path)
        self.lock = Lock()
        self._db = None
        self._schema_sql = schema_sql
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.path.chmod(0o600)
        self._run(lambda db: db.executescript(self._schema_sql))

    def _open(self):
        if self._db is None:
            db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA cache_size = -128")
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute("PRAGMA journal_size_limit = 2097152")
            db.execute("PRAGMA busy_timeout = 10000")
            self._db = db
        return self._db

    def _run(self, fn):
        with self.lock:
            db = None
            try:
                db = self._open()
                with db:
                    return fn(db)
            except sqlite3.Error as error:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                    if self._db is db:
                        self._db = None
                raise OSError(f"SQLite store {self.path.name} unavailable") from error

    def close(self):
        with self.lock:
            if self._db is not None:
                try:
                    self._db.close()
                except sqlite3.Error:
                    pass
                self._db = None

    def __del__(self):
        db = getattr(self, "_db", None)
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
            self._db = None


class DeviceStore(_SQLiteStore):
    """Lossless tailnet device history backed by SQLite (<=128 KiB cache) and migrated from devices.json."""

    def __init__(self, state_dir, legacy_json_path=None):
        super().__init__(
            Path(state_dir) / "devices.sqlite3",
            """
            CREATE TABLE IF NOT EXISTS devices (
                ip TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                os TEXT NOT NULL DEFAULT '',
                last_seen REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS devices_last_seen ON devices(last_seen DESC);
            """,
        )
        if legacy_json_path is not None:
            self.migrate_json(legacy_json_path)

    def migrate_json(self, json_path):
        path = Path(json_path)
        if not path.exists():
            return 0
        entries = load_devices(path, limit=None)
        if not entries:
            return 0
        try:
            seen = float(path.stat().st_mtime)
        except OSError:
            seen = 0.0
        rows = [(ip, item["name"], item.get("os", ""), seen) for ip, item in entries.items()]
        return self._run(lambda db: db.executemany(
            "INSERT OR IGNORE INTO devices (ip, name, os, last_seen) VALUES (?, ?, ?, ?)", rows
        ).rowcount)

    def upsert_many(self, entries, now=None):
        if not entries:
            return
        seen = time.time() if now is None else float(now)
        rows = [(ip, item["name"], item.get("os", ""), seen)
                for ip, item in entries.items() if isinstance(item, dict) and item.get("name")]
        if not rows:
            return
        self._run(lambda db: db.executemany(
            "INSERT OR REPLACE INTO devices (ip, name, os, last_seen) VALUES (?, ?, ?, ?)", rows
        ))

    def get(self, ip):
        row = self._run(lambda db: db.execute(
            "SELECT name, os FROM devices WHERE ip = ?", (ip,)
        ).fetchone())
        if row is None:
            return None
        return {"name": row[0], "os": row[1], "self": False}

    def recent(self, limit=MAX_TAILNET_DEVICES):
        rows = self._run(lambda db: db.execute(
            "SELECT ip, name, os FROM devices ORDER BY last_seen DESC LIMIT ?", (int(limit),)
        ).fetchall())
        # Oldest first so the newest sit at the MRU end of the insertion-ordered dict.
        return {ip: {"name": name, "os": os_name, "self": False} for ip, name, os_name in reversed(rows)}


class ErrorReasonStore(_SQLiteStore):
    """Lossless side-table of provider error reasons (<=300 chars) indexed by trace_id."""

    def __init__(self, state_dir):
        super().__init__(
            Path(state_dir) / "error-reasons.sqlite3",
            """
            CREATE TABLE IF NOT EXISTS error_reasons (
                trace_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                recorded_at REAL NOT NULL
            );
            """,
        )

    def put(self, trace_id, reason, now=None):
        recorded = time.time() if now is None else float(now)
        text = (reason or "")[:300]
        self._run(lambda db: db.execute(
            "INSERT OR REPLACE INTO error_reasons (trace_id, reason, recorded_at) VALUES (?, ?, ?)",
            (trace_id, text, recorded),
        ))

    def get(self, trace_id):
        row = self._run(lambda db: db.execute(
            "SELECT reason FROM error_reasons WHERE trace_id = ?", (trace_id,)
        ).fetchone())
        return row[0] if row is not None else None


def claude_plan(organization):
    """Name a Claude plan from its organization type and usage tier, as Claude Code reads them.

    Claude Code still reports the tiers by their old names: "max_5x" is Max and "max_20x" is Ultra.
    A Team seat on the "max_5x" tier is a Premium seat.
    """
    kind = {"claude_pro": "pro", "claude_max": "max", "claude_team": "team",
            "claude_enterprise": "enterprise"}.get(organization.get("organization_type"), "")
    if kind == "team" and organization.get("rate_limit_tier") == "default_claude_max_5x":
        kind = "team_premium"
    if kind == "max":
        kind = {"default_claude_max_5x": "max", "default_claude_max_20x": "ultra"}.get(
            organization.get("rate_limit_tier"), "")
    return kind


def account_id(row):
    # Names and account identities stay on the Mini. Only an opaque UI handle leaves it.
    return hashlib.sha256(row["name"].encode()).hexdigest()[:24]


def codex_refilled(file, account, quota, body):
    """A new weekly window can start before the retry time on a previous Codex 429."""
    if not (file.get("unavailable") and file.get("quota_blocked") and not file.get("disabled")
            and not needs_sign_in(file) and account and body and body.get("account_id") == account):
        return False
    holds = file.get("cooldowns") or []
    if not any(h.get("scope") == "credential" and h.get("reason") == "credential_quota" for h in holds):
        return False
    if any(h.get("reason") not in ("credential_quota", "quota") for h in holds):
        return False
    limit = body.get("rate_limit") or {}
    if limit.get("allowed") is not True or limit.get("limit_reached") is not False or body.get("rate_limit_reached_type"):
        return False
    retry = timestamp(file.get("next_retry_after"))
    week = quota.get("Weekly") or {}
    if not retry or retry <= time.time() or (timestamp(week.get("reset")) or 0) <= retry + 60:
        return False
    # A five-hour hold also ends before the weekly reset. Match the old weekly
    # header to the deadline (the two clocks can differ by a second).
    signals = (file.get("quota") or {}).get("signals") or {}
    for prefix in ("X-Codex-Primary-", "X-Codex-Secondary-"):
        if signals.get(prefix + "Window-Minutes") == "10080":
            reset = str(signals.get(prefix + "Reset-At", ""))
            return (reset.isdecimal() and abs(int(reset) - retry) < 60
                    and all(w.get("used") == 0 for w in quota.values()))
    return False


def needs_sign_in(file, now=None):
    """Whether a proxy credential can only come back with a new sign-in.

    The proxy flags a revoked Codex sign-in itself, but it keeps retrying a Claude refresh the provider refused
    with invalid_grant ("Refresh token expired") and calls the account "error (retrying)". Once its access token
    has run out too, nothing can serve it until someone signs in again.
    """
    if file.get("requires_sign_in"):
        return True
    error = file.get("refresh_error")
    if not isinstance(error, dict) or error.get("code") != "invalid_grant":
        return False
    expiry = timestamp(file.get("access_token_expires_at"))
    return expiry is not None and expiry <= (time.time() if now is None else now)


class Dashboard:
    def __init__(self, config):
        self.config = config
        self.proxy = Proxy(config["proxy"])
        self.db = ClickHouse(config["clickhouse"])
        self.labels = config.get("accounts", {})
        self.state = Path(config["state_dir"])
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.logs = Path(config["logs_dir"])
        self.chunk_index = trace_chunks.ChunkIndex(self.state)
        self.refresh = Event()
        self.lock = Lock()
        self.snapshot = {"accounts": [], "models": {}, "proxy_ok": False, "updated_at": None}
        self.last_catalog_refresh = None
        self.last_import = None
        self.ingest_ok = False
        self.deferred_oversize_traces = 0
        self.ingest_passes = deque(maxlen=INGEST_WINDOW)
        self.last_ingest_success = None
        self.storage_space = None
        self.disk_checked = 0.0
        self.db_ready = False
        self.label_lock = Lock()
        self.labels_file = self.state / 'account-labels.json'
        if self.labels_file.exists():
            self.labels = {**json.loads(self.labels_file.read_text()), **self.labels}
        self.speed_lock = Lock()
        self.display_file = self.state / "display.json"  # how the web UI and the menu show quota, for every viewer
        self.fidelity_cache = (0.0, None)
        self.speeds_ready = False
        self.speed_report_cache = (0.0, None)
        self.token_burn_cache = (0.0, None)
        self.live_burn_cache = (0.0, None)
        self.live_burn_lock = Lock()
        if hasattr(speeds, "OpenTurnCache"):
            try:
                if "state_dir" in inspect.signature(speeds.OpenTurnCache).parameters:
                    self.open_turn_files = speeds.OpenTurnCache(state_dir=self.state)
                else:
                    self.open_turn_files = speeds.OpenTurnCache()
            except (TypeError, ValueError):
                self.open_turn_files = speeds.OpenTurnCache()
        else:
            self.open_turn_files = {}
        self.speed_failures = 0
        self._error_reason_lock = Lock()
        self.error_reasons = {}
        self.error_reason_store = ErrorReasonStore(self.state)
        self.tailnet_lock = Lock()
        self.devices_file = self.state / 'devices.json'
        self.device_store = DeviceStore(self.state, legacy_json_path=self.devices_file)
        self.tailnet_names = self.device_store.recent(MAX_TAILNET_DEVICES)
        self._hub_device = {}
        self.tailnet_checked = float("-inf")
        self.policy = ModelPolicy(self.proxy, self.state, config_path=config.get("proxy", {}).get("config_file"))
        self.catalog_lock = Lock()
        self.catalog_file = self.state / 'codex-catalog.json'
        self.catalogs = {}
        if self.catalog_file.exists():
            try:
                loaded_catalogs = json.loads(self.catalog_file.read_text())
                if isinstance(loaded_catalogs, dict):
                    self.catalogs = {
                        key: _pack_catalog(value)
                        for key, value in list(loaded_catalogs.items())[:4]
                        if isinstance(value, dict)
                    }
            except ValueError:
                self.catalogs = {}
        self._snapshot_version = 0
        self._collect_pool = None
        self._status_cache_lock = Lock()
        self._status_cache = None
        self._display_cache = None
        self._speed_policy_cache = None
        self._codex_cache_lock = Lock()
        self._codex_cache = {}
        self._codex_inflight = {}
        self._events_cache_lock = Lock()
        self._events_cache = {}
        self._routing_lock = Lock()
        self._routing_cache = {}
        self._routing_inflight = {}
        # None forces the first inventory pass to reconcile a policy file left by an earlier run.
        self.ultrafast_auth_ids = None
        self.ultrafast_model_map = None
        # Measured each morning: whether an entitled account is really served at Ultrafast (see speed_check).
        self.speed_checks = speed_check.UltrafastChecks(self.state, config.get("ultrafast_check_hour"))
        self.ultrafast_targets = []  # entitled Codex accounts the last inventory pass found ready to be checked
        self.ultrafast_check_now = Event()
        self.auth_history = AuthHistory(self.state)
        self.alerts = Alerts(self.state)
        self.resets = BankedResets(self.proxy, self.state)
        self.reserve_flags = drain.ReserveFlags(self.state)
        self.drain_head = set()  # Claude accounts whose usage is read often: the head of the queue and live reserves
        self.held_out = drain.HeldOut(self.state)  # credentials switched off so they can't bill extra usage
        self.status_lock = Lock()  # one switch of a credential's disabled flag at a time: Pause or the drain
        self.paid_reads = {}  # Claude account id -> (time read, its extra-usage figures; see drain.paid_usage)
        self.billing_seen = {}  # credential name -> (time a reply was billed as extra usage, share of the limit used)
        self.weekly_seen = {}  # credential name -> (weekly percent its latest reply reported, that week's reset, time seen)
        self.usage_read_at = {}  # account id -> time its usage was last read
        self.paid_serving = set()  # credentials allowed to bill right now, as the very last resort
        self.quota_stale = set()  # accounts whose quota and resets are read again on the next pass
        self.inventory_changed = Event()
        # Inventory passes begun and finished. A change made before pass N begins shows in /api/status once
        # passes_done reaches N, so the web UI can wait for exactly that instead of guessing a delay.
        self.passes_started = 0
        self.passes_done = 0
        self.pending_fields = {}  # account id -> (first pass that reads the change, fields to show until then)
        self.reauth = Reauth(self.proxy, self.resolve_account, self.signed_in, self.adopt_account,
                             self.auth_history.record, self.known_accounts)

    def signed_in(self):
        # Refresh the model catalog and the account roster right away after a sign-in.
        self.refresh.set()
        return self.recollect()

    def recollect(self):
        """Start an inventory pass now. Returns the first pass that sees every change made before this call."""
        with self.lock:
            target = self.passes_started + 1
        self.inventory_changed.set()
        return target

    def known_accounts(self, provider):
        with self.lock:
            return frozenset(account['id'] for account in self.snapshot['accounts']
                             if account['provider'] == provider)

    def adopt_account(self, auth_id, provider, label, known=frozenset()):
        records = self.proxy.manage('/credentials')['files']
        target = next((row for row in records if row.get('id', row.get('name')) == auth_id
                       and (row.get('provider') or row.get('type')) == provider), None)
        if target is None or target.get('requires_sign_in'):
            raise ReauthError(502, 'The new credential is not active on the proxy host.')
        with self.label_lock:
            if target['name'] not in self.labels and account_id(target) not in known:
                labels = {**self.labels, target['name']: {'label': label}}
                temporary = self.labels_file.with_suffix('.tmp')
                with open(temporary, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                    json.dump(labels, output)
                    output.flush()
                    os.fsync(output.fileno())
                temporary.replace(self.labels_file)
                self.labels = labels
        return account_id(target)

    def resolve_account(self, identifier):
        for record in self.proxy.manage('/credentials')['files']:
            if record.get('name') and account_id(record) == identifier:
                return {**record, 'label': self.labels.get(record['name'], {}).get('label', 'Account')}
        raise ReauthError(404, 'Account not found.')

    def start(self):
        Thread(target=self.collect, daemon=True, name="proxy-inventory").start()
        Thread(target=self.ingest, daemon=True, name="trace-ingest").start()
        Thread(target=self.refresh_catalog, daemon=True, name="catalog-refresh").start()
        Thread(target=self.reauth.watch, daemon=True, name="sign-in-observer").start()
        Thread(target=self.tailnet, daemon=True, name="tailnet-names").start()
        Thread(target=self.watch_alerts, daemon=True, name="alert-watch").start()
        if self.config.get("ultrafast_check", True):
            Thread(target=self.watch_ultrafast, daemon=True, name="ultrafast-check").start()

    def watch_ultrafast(self):
        """Time one short Ultrafast request on each entitled Codex account every morning, and again every few
        hours on an account that isn't getting it, so the scheduler only routes Ultrafast where it is delivered."""
        time.sleep(90)  # let the first inventory passes list the accounts
        while True:
            forced = self.ultrafast_check_now.is_set()
            self.ultrafast_check_now.clear()
            try:
                self.check_ultrafast(forced)
            except Exception as error:  # The thread must survive a bad check and try again.
                print(f"Ultrafast check failed: {type(error).__name__}", file=sys.stderr, flush=True)
            self.ultrafast_check_now.wait(60)

    def check_ultrafast(self, forced=False, sleep=time.sleep):
        """Check every account that is due, one at a time. Returns the names checked."""
        with self.lock:
            targets = list(self.ultrafast_targets)
        # Test the model most accounts share, so every account is measured on the same request.
        counts = {}
        for target in targets:
            for model in target["models"]:
                counts[model] = counts.get(model, 0) + 1
        rank = {slug: i for i, slug in enumerate(CAPABILITY_ORDER)}
        checked = []
        for target in targets:
            name = target["name"]
            if not (forced or self.speed_checks.due(name)):
                continue
            with self.lock:  # paused, signed out or cooling since the list was read: leave it alone
                current = next((item for item in self.ultrafast_targets if item["name"] == name), None)
            if not current:
                continue
            if checked:
                sleep(speed_check.ATTEMPT_GAP)
            model = min(current["models"], key=lambda slug: (-counts.get(slug, 0), rank.get(slug, len(rank)), slug))
            verdict, samples = speed_check.run(
                lambda: speed_check.measure(self.proxy, current["auth_index"], current["account_id"], model,
                                            CODEX_CLIENT_VERSION), sleep)
            changed = self.speed_checks.store(name, verdict, samples, model)
            checked.append(name)
            rates = ", ".join(f"{speed_check.rate(sample):.0f} tok/s ({sample['status']}, {sample['tokens']} tokens)"
                              for sample in samples)
            print(f"Ultrafast check {current['label']} on {model}: {verdict or 'undecided'}; {rates}",
                  file=sys.stderr, flush=True)
            if changed:
                self.inventory_changed.set()
        return checked

    def watch_alerts(self):
        """Fold the event feed into alert state every minute, so bots see grouped, deduplicated alerts."""
        time.sleep(30)  # let the first inventory land so startup isn't reported as an outage
        while True:
            try:
                self.alerts.record(self.events(self.alerts.cursor(), 500))
            except Exception as error:  # The thread must survive any bad pass and retry.
                print(f"Alert update failed: {type(error).__name__}", file=sys.stderr, flush=True)
            time.sleep(60)

    def _bump_snapshot(self):
        self._snapshot_version = getattr(self, "_snapshot_version", 0) + 1

    def _get_collect_pool(self):
        pool = getattr(self, "_collect_pool", None)
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="hub-collect")
            self._collect_pool = pool
            weakref.finalize(self, pool.shutdown, wait=False)
        return pool

    def _prune_removed_accounts(self, active_ids, active_names):
        # Never wipe persisted operator/safety state (ReserveFlags, HeldOut, UltrafastChecks) on transient
        # credential disappearance, and never prune in-memory caches when the proxy returned an empty list.
        if not active_ids:
            return
        with self.lock:
            for by_id in (self.paid_reads, self.usage_read_at):
                for stale_id in [k for k in by_id if k not in active_ids]:
                    del by_id[stale_id]
            for stale_name in [k for k in self.billing_seen if k not in active_names]:
                del self.billing_seen[stale_name]
            for stale_name in [k for k in self.weekly_seen if k not in active_names]:
                del self.weekly_seen[stale_name]
            self.quota_stale.intersection_update(active_ids)

    def probe_native_catalogs(self, files, cache, now):
        """Refresh each signed-in Codex account's own upstream catalog at a slow cadence."""
        jobs = []
        for file in files:
            if not file.get("name") or (file.get("provider") or file.get("type")) != "codex":
                continue
            identifier = account_id(file)
            # A paused account's catalog is read too: the scheduler's list must keep it (see collect).
            if (not file.get("auth_index") or needs_sign_in(file)
                    or now - cache.get(identifier, (float("-inf"), {}))[0] < NATIVE_CATALOG_SECONDS):
                continue
            seat = self.labels.get(file["name"], {})
            jobs.append((identifier, file["auth_index"],
                         (file.get("id_token") or {}).get("chatgpt_account_id") or seat.get("account_id")))

        def fetch(job):
            identifier, auth_index, upstream_id = job
            try:
                return identifier, self.proxy.native_catalog(auth_index, upstream_id)
            except Exception:  # One malformed upstream reply must not stop the inventory thread.
                return identifier, None

        if jobs:
            pool = self._get_collect_pool()
            for identifier, tiers in pool.map(fetch, jobs):
                previous = cache.get(identifier, (float("-inf"), {}))[1]
                # A failed probe keeps earlier evidence and retries after a short delay.
                cache[identifier] = (now if tiers is not None else now - NATIVE_CATALOG_SECONDS + 120,
                                     previous if tiers is None else tiers)

    def probe_claude_plans(self, files, cache, now):
        """Refresh each signed-in Claude account's plan, which sets its share of the pool."""
        jobs = []
        for file in files:
            if not file.get("name") or (file.get("provider") or file.get("type")) != "claude":
                continue
            identifier = account_id(file)
            # An account the hub holds out keeps its plan: the reserve is held out most of every week.
            switched_on = not file.get("disabled") or file["name"] in self.held_out
            if (file.get("auth_index") and switched_on and not needs_sign_in(file)
                    and now - cache.get(identifier, (float("-inf"), ""))[0] >= CLAUDE_PLAN_SECONDS):
                jobs.append((identifier, file["auth_index"]))

        def fetch(job):
            identifier, auth_index = job
            try:
                return identifier, claude_plan(self.proxy.claude_profile(auth_index))
            except Exception:  # A failed probe keeps the earlier plan.
                return identifier, None

        if jobs:
            pool = self._get_collect_pool()
            for identifier, plan in pool.map(fetch, jobs):
                previous = cache.get(identifier, (float("-inf"), ""))[1]
                cache[identifier] = (now if plan is not None else now - CLAUDE_PLAN_SECONDS + 600,
                                     previous if plan is None else plan)

    def policy_path(self):
        """The scheduler plugin's policy file. `tier_policy_file` is the older name for the same setting."""
        path = self.config.get("tier_policy_path") or self.config.get("tier_policy_file")
        return Path(path) if path else None

    def publish_tier_policy(self, auth_ids, models=None):
        """Write the scheduler's Ultrafast credentials, and the models each may serve at Ultrafast,
        when the hub config names the policy file."""
        with self.speed_lock:
            self._publish_tier_policy(auth_ids, models or {})

    def _publish_tier_policy(self, auth_ids, models):
        path = self.policy_path()
        if not path or (auth_ids, models) == (self.ultrafast_auth_ids, self.ultrafast_model_map):
            return
        try:
            current = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            current = {}
        policy = {key: value for key, value in (current if isinstance(current, dict) else {}).items()
                  if key not in ("ultrafast_auth_id", "ultrafast_auth_ids", "ultrafast_models")}
        if auth_ids:
            # The single-ID key keeps an older scheduler build routing to the preferred credential.
            policy.update({"ultrafast_auth_ids": auth_ids, "ultrafast_auth_id": auth_ids[0]})
        if models:
            policy["ultrafast_models"] = models
        temporary = path.with_name(path.name + ".tmp")
        with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            json.dump(policy, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        self.ultrafast_auth_ids = auth_ids
        self.ultrafast_model_map = models
        self._speed_policy_cache = None

    def collect(self):
        quota_cache = {}
        quota_retry = {}  # account -> (consecutive failed usage reads, monotonic time to try again)
        native_cache = {}
        plan_cache = {}
        while True:
            # Clear before the pass, not after the wait, so a wake-up that arrives mid-pass isn't lost.
            self.inventory_changed.clear()
            with self.lock:
                self.passes_started += 1
                current = self.passes_started
            try:
                self.policy.initialize()
                files = self.proxy.manage("/credentials")["files"]
                models = {
                    provider: self.proxy.inventory(provider)
                    for provider in ("codex", "claude")
                }
                rows = []
                names = {}
                plan_sources = {}  # account -> (its metadata, its credential), to re-weigh it after a usage read
                quota_jobs = []
                reset_jobs = []
                ultrafast_ids = []
                ultrafast_map = {}
                ultrafast_targets = []
                now = time.monotonic()
                with self.lock:
                    stale, self.quota_stale = self.quota_stale, set()
                self.probe_native_catalogs(files, native_cache, now)
                self.probe_claude_plans(files, plan_cache, now)
                for index, file in enumerate(files, 1):
                    if not file.get("name"):
                        continue
                    seat = self.labels.get(file["name"], {})
                    provider = file.get("provider") or file.get("type") or "unknown"
                    held_out = file["name"] in self.held_out
                    enabled = not bool(file.get("disabled")) or held_out
                    requires_sign_in = needs_sign_in(file)
                    available = enabled and not held_out and not bool(file.get("unavailable")) and not requires_sign_in
                    # The proxy marks a rate-limited or backing-off credential unavailable with status
                    # "error"; only requires_sign_in means the account needs a new sign-in.
                    cooling = enabled and not requires_sign_in and bool(file.get("unavailable"))
                    record_models = self.proxy.manage("/credentials/models?" + urlencode({"name": file["name"]})).get("models", [])
                    identifier = account_id(file)
                    old = quota_cache.get(identifier, (float("-inf"), {}))
                    # Cooling and paused accounts keep refreshing usage so their reset time stays accurate.
                    signed_in = provider in ("codex", "claude") and file.get("auth_index") and not requires_sign_in
                    upstream_id = (file.get("id_token") or {}).get("chatgpt_account_id") or seat.get("account_id")
                    interval = DRAIN_HEAD_QUOTA_SECONDS if identifier in self.drain_head else QUOTA_SECONDS
                    failed, retry_at = quota_retry.get(identifier, (0, float("-inf")))
                    due = now >= retry_at if failed else now - old[0] >= interval
                    if signed_in and (due or identifier in stale):
                        quota_jobs.append((identifier, provider, file["auth_index"], upstream_id))
                    # A Claude account's resets come with its usage read; only Codex keeps a separate poll.
                    if signed_in and provider == "codex" and (self.resets.due(identifier, now) or identifier in stale):
                        reset_jobs.append((identifier, file["auth_index"], upstream_id, provider))
                    priority = int(file.get("priority") or 0)
                    names[identifier] = file["name"]
                    plan_sources[identifier] = (seat, file)
                    plan, weight = account_plan(provider, seat, file, plan_cache.get(identifier, (0, ''))[1])
                    model_ids = [item["id"] for item in record_models]
                    ultra_models, ultra_source = ([], None)
                    if provider == "codex":
                        ultra_models, ultra_source = ultrafast_entitlement(
                            seat, plan, native_cache.get(identifier, (0, {}))[1], model_ids,
                            self.config.get("ultrafast_models", []))
                        # A paused Ultrafast account stays listed: the scheduler skips it, and the listing
                        # keeps Ultrafast requests falling back to Fast instead of being rejected.
                        if ultra_models:
                            # An account the morning check found isn't served at Ultrafast stays listed too, with
                            # no models: the scheduler then skips it for every model, and the non-empty list
                            # keeps the others' requests falling back to Fast instead of being rejected.
                            delivering = not self.speed_checks.blocked(file["name"])
                            ultrafast_ids.append((not delivering, -priority, file.get("id") or file["name"]))
                            ultrafast_map[file.get("id") or file["name"]] = ultra_models if delivering else []
                            if available and file.get("auth_index"):
                                ultrafast_targets.append({"name": file["name"], "label": seat.get("label", file["name"]),
                                                          "auth_index": file["auth_index"], "account_id": upstream_id,
                                                          "models": ultra_models})
                    rows.append({"id": identifier, "label": seat.get("label", f"{provider.title()} {index}"),
                                 'plan': plan, 'weight': weight, 'capacity_known': weight is not None,
                                 "provider": provider, "enabled": enabled, "paused": not enabled, "available": available,
                                 "reserve": self.reserve_flags.get(file["name"], priority), "priority": priority,
                                 "status": ("Sign-in required" if requires_sign_in else "Held out" if held_out
                                            else "Cooling down" if cooling else file.get("status", "unknown")),
                                 "cooldown_until": file.get("next_retry_after") if cooling else None,
                                 "ultrafast": bool(ultra_models), "ultrafast_models": ultra_models,
                                 "ultrafast_source": ultra_source,
                                 # OpenAI answers this account's Astra and Sol requests with a weaker model.
                                 "stand_in": file.get("stand_in"),
                                 "ultrafast_check": self.speed_checks.view(file["name"]) if ultra_models else None,
                                 "ultrafast_tiers": {slug: tier for slug, tiers in native_cache.get(identifier, (0, {}))[1].items()
                                                     for tier in tiers if tier.get('id') == 'ultrafast'},
                                 "models": model_ids,
                                 # Unknown until it signs in again, so its last reading can't pass for quota left.
                                 "quota": {} if requires_sign_in else old[1],
                                 "resets": self.resets.summary_for(identifier) if provider in ("codex", "claude") else None,
                                 "fable_resets": self.resets.fable_for(identifier) if provider == "claude" else None,
                                 'requires_sign_in': requires_sign_in,
                                 'access_token_expires_at': file.get('access_token_expires_at'),
                                 'last_refresh': file.get('last_refresh'),
                                 'sign_in_required_at': (file.get('renewal_event') or {}).get('occurred_at'),
                                 # Why the provider refused the last token refresh, kept with the sign-out event.
                                 'refresh_error': file.get('refresh_error') if requires_sign_in else None,
                                 'last_good_request_at': file.get('last_inference_verified_at')})
                self.auth_history.observe(rows)
                with self.lock:
                    # A pass that read the proxy before a change was made must not undo it on screen.
                    for row in rows:
                        target, fields = self.pending_fields.get(row["id"], (0, {}))
                        if current < target:
                            row.update(fields)
                    self.pending_fields = {key: value for key, value in self.pending_fields.items() if current < value[0]}
                    self.snapshot = {"accounts": rows, "models": models, "proxy_ok": True, "updated_at": int(time.time())}
                    self.ultrafast_targets = ultrafast_targets
                    self._bump_snapshot()
                try:
                    self.publish_tier_policy([auth for _, _, auth in sorted(ultrafast_ids)], ultrafast_map)
                except OSError as error:
                    print(f"Tier policy update failed: {type(error).__name__}", file=sys.stderr, flush=True)
                if quota_jobs:
                    def fetch(job):
                        identifier, provider, auth_index, upstream_id = job
                        try:
                            return job, self.proxy.quota(provider, auth_index, upstream_id), None
                        except Exception as error:
                            return job, ({}, None), error
                    pool = self._get_collect_pool()
                    for job, (quota, body), error in pool.map(fetch, quota_jobs):
                        identifier, provider, auth_index, upstream_id = job
                        old = quota_cache.get(identifier, (float("-inf"), {}))
                        # A Codex usage reply names the account's current plan, so a plan change shows within
                        # one usage read. A failed read keeps the last plan.
                        live = body.get("plan_type") if provider == "codex" and isinstance(body, dict) else None
                        if isinstance(live, str) and live:
                            previous = plan_cache.get(identifier, (0, ""))[1]
                            if live != previous:
                                known = "" if live in PLAN_WEIGHTS else " (unknown plan, its weight isn't set)"
                                label = plan_sources[identifier][0].get("label", names[identifier])
                                print(f"Codex plan: {label} reads {live}"
                                      f"{f', was {previous}' if previous else ''}{known}", file=sys.stderr, flush=True)
                            plan_cache[identifier] = (now, live)
                        if quota:
                            quota_cache[identifier] = (now, quota)
                            self.usage_read_at[identifier] = time.time()
                            quota_retry.pop(identifier, None)
                            if provider == "codex":
                                self.release_quota_hold(identifier, plan_sources[identifier][1], upstream_id, quota, body)
                        else:
                            # Keep the last numbers and try again soon, backing off while it keeps failing,
                            # so one refusal doesn't blank the account (or its drain place) for a whole interval.
                            failed = quota_retry.get(identifier, (0, 0))[0] + 1
                            wait = min(QUOTA_SECONDS, QUOTA_RETRY_SECONDS * 2 ** (failed - 1))
                            quota_retry[identifier] = (failed, now + wait)
                            quota_cache[identifier] = (old[0], old[1])
                            reason = str(error) if isinstance(error, UsageReadError) else type(error).__name__ if error else "no usage windows"
                            print(f"Usage read failed: {provider} {auth_index} {reason}; retry in {wait}s",
                                  file=sys.stderr, flush=True)
                        figures = drain.paid_usage(body) if provider == "claude" else None
                        if figures is not None:
                            self.paid_reads[identifier] = (time.time(), figures)
                        if (provider == "claude" and isinstance(body, dict) and "cedar_ember" in body
                                and isinstance(body["cedar_ember"], (dict, type(None)))):
                            self.resets.remember(identifier, reset_summary(claude_grants(body)), now)
                            self.resets.remember_fable(identifier, fable_summary(fable_grants(body)))
                    with self.lock:
                        updated_rows = []
                        for row in self.snapshot["accounts"]:
                            updates = {"quota": {} if row["requires_sign_in"] else quota_cache.get(row["id"], (0, {}))[1]}
                            if row["provider"] == "codex" and row["id"] in plan_sources:
                                plan_val, weight_val = account_plan(
                                    "codex", *plan_sources[row["id"]], plan_cache.get(row["id"], (0, ""))[1])
                                updates["plan"] = plan_val
                                updates["weight"] = weight_val
                                updates["capacity_known"] = weight_val is not None
                            if row["provider"] == "claude":
                                updates["resets"] = self.resets.summary_for(row["id"])
                                updates["fable_resets"] = self.resets.fable_for(row["id"])
                            updated_rows.append({**row, **updates})
                        rows = updated_rows
                        self.snapshot = {**self.snapshot, "accounts": rows}
                        self._bump_snapshot()
                if reset_jobs:
                    pool = self._get_collect_pool()
                    list(pool.map(lambda job: self.resets.poll(*job[:3], now, job[3]), reset_jobs))
                    with self.lock:
                        updated_rows = [
                            ({**row, "resets": self.resets.summary_for(row["id"])}
                             if row["provider"] in ("codex", "claude") else row)
                            for row in self.snapshot["accounts"]
                        ]
                        rows = updated_rows
                        self.snapshot = {**self.snapshot, "accounts": rows}
                        self._bump_snapshot()
                self.apply_drain_order(rows, names, {file["name"] for file in files if file.get("name") and file.get("disabled")})
                active_names = {file["name"] for file in files if file.get("name")}
                active_ids = set(names)
                if active_ids:
                    for cache_dict in (quota_cache, quota_retry, native_cache, plan_cache):
                        for stale_id in [k for k in cache_dict if k not in active_ids]:
                            del cache_dict[stale_id]
                    self._prune_removed_accounts(active_ids, active_names)
            except Exception as error:  # The thread must survive any bad pass and retry.
                with self.lock:
                    self.snapshot = {**self.snapshot, "proxy_ok": False}
                    self._bump_snapshot()
                print(f"Inventory unavailable: {type(error).__name__}", file=sys.stderr, flush=True)
            with self.lock:
                self.passes_done = current
                self._bump_snapshot()
            self.inventory_changed.wait(15)

    def release_quota_hold(self, identifier, previous, upstream_id, quota, body):
        if not codex_refilled(previous, upstream_id, quota, body):
            return
        # A pause or a new error may have arrived while the usage request was in flight.
        try:
            current = self.resolve_account(identifier)
            if any(current.get(k) != previous.get(k) for k in ("auth_index", "updated_at", "next_retry_after")):
                return
            if not codex_refilled(current, upstream_id, quota, body):
                return
            self.proxy.manage("/routing/cooldown/reset", "POST", {"auth_index": current["auth_index"]})
            print(f"Cleared stale Codex quota cooldown for {identifier}", file=sys.stderr, flush=True)
            self.inventory_changed.set()
        except (OSError, ValueError, ReauthError) as error:
            print(f"Cooldown refresh failed for {identifier}: {type(error).__name__}", file=sys.stderr, flush=True)

    def paid_state(self, identifier, name, label):
        """An account's extra usage for drain.plan: Anthropic's figures, the cap set for it, and whether a reply was
        billed since they were read (then the live share of Anthropic's limit stands in for the read's total)."""
        read = self.paid_reads.get(identifier)
        if read is None:
            return None
        read_at, figures = read
        seen_at, share = self.billing_seen.get(name, (0, None))
        billing = seen_at > read_at
        used = figures["used"]
        if billing and share is not None and figures["limit"]:
            used = max(used, share * figures["limit"])
        return {**figures, "used": round(used, 2), "cap": paid_cap(self.config, label, name), "billing": billing}

    def apply_drain_order(self, rows, names, disabled):
        """Publish the Claude drain order as credential priorities and switch out accounts that would bill extra
        usage when they shouldn't; see drain.py. `disabled` names the credentials the proxy has switched off."""
        now_utc = datetime.now(timezone.utc)
        with self.lock:
            snap_accounts = self.snapshot.get("accounts") or ()
            use_snapshot = bool(snap_accounts) and all(row["id"] in names for row in snap_accounts)
            source_rows = snap_accounts if use_snapshot else rows
            prepared = []
            for row in source_rows:
                if row["provider"] == "claude":
                    name = names[row["id"]]
                    percent, reset, seen_at = self.weekly_seen.get(name, (None, None, 0))
                    # A usage read made well after the last reply knows more than that reply did, for example that
                    # a reset has given the week back. Right after a reply it can still trail behind.
                    current = reset and reset > now_utc and self.usage_read_at.get(row["id"], 0) < seen_at + USAGE_READ_LAG
                    prepared.append({
                        **row,
                        "paid": self.paid_state(row["id"], name, row["label"]),
                        "weekly_seen": percent if current else None,
                        "unread": name in self.held_out and row["id"] not in self.usage_read_at,
                    })
                else:
                    prepared.append(dict(row))
            if use_snapshot:
                self.snapshot = {**self.snapshot, "accounts": prepared}
            accounts = [dict(row) for row in prepared]
        labels = drain.draw_first(self.state)
        order = drain.plan(accounts, first={row["id"] for row in accounts if row["label"] in labels})
        for row in accounts:
            if row["provider"] != "claude":
                continue
            name, step = names[row["id"]], order.get(row["id"])
            hold = bool(step and step["pause"])
            with self.status_lock:
                # This plan was read before any Pause still on its way to the next pass; that Pause wins.
                with self.lock:
                    paused = "paused" in self.pending_fields.get(row["id"], (0, {}))[1]
                # The proxy's own switch counts too: an earlier change may have failed, or gone through unanswered.
                recorded = name in self.held_out
                if paused or (recorded and name in disabled if hold else not recorded):
                    continue
                if hold:
                    self.held_out.set(name, True)
                try:
                    self.proxy.manage("/credentials/status", "PATCH", {"name": name, "disabled": hold})
                except (OSError, ValueError) as error:
                    print(f"Hold-out update failed for {row['label']}: {type(error).__name__}", file=sys.stderr, flush=True)
                    continue
                if not hold:
                    self.held_out.set(name, False)
            print(f"{'Held out' if hold else 'Back in rotation'}: {row['label']}"
                  f"{' · ' + step['note'] if step else ''}", file=sys.stderr, flush=True)
        for row in accounts:
            step = order.get(row["id"])
            if step is None or step["priority"] == row["priority"]:
                continue
            try:
                self.proxy.manage("/credentials/fields", "PATCH", {"name": names[row["id"]], "priority": step["priority"]})
            except (OSError, ValueError) as error:
                print(f"Drain order update failed: {type(error).__name__}", file=sys.stderr, flush=True)
                order.pop(row["id"])
        with self.lock:
            current_rows = self.snapshot["accounts"] if use_snapshot else prepared
            final_rows = []
            for row in current_rows:
                step = order.get(row["id"])
                if step is not None:
                    updates = {
                        "priority": step["priority"],
                        "drain": {"position": step["position"], "note": step["note"], "out_until": step["out_until"]},
                    }
                    if step["pause"] and "paused" not in self.pending_fields.get(row["id"], (0, {}))[1]:
                        updates.update(available=False, status="Held out")
                    final_rows.append({**row, **updates})
                else:
                    final_rows.append(row)
            if use_snapshot:
                self.snapshot = {**self.snapshot, "accounts": final_rows}
            self.drain_head = {identifier for identifier, step in order.items() if step["watch"]}
            self.paid_serving = {names[identifier] for identifier, step in order.items()
                                 if step["priority"] == drain.PAID_PRIORITY and not step["pause"]}
            self._bump_snapshot()

    def refresh_catalog(self):
        while True:
            self.refresh.clear()
            try:
                self.proxy.manage("/routing/model-definitions/refresh", "POST", {}, timeout=40)
                self.last_catalog_refresh = int(time.time())
            except (OSError, ValueError) as error:
                print(f"Catalog refresh failed: {type(error).__name__}", file=sys.stderr, flush=True)
            self.refresh.wait(max(60, int(self.config.get("catalog_refresh_seconds", 120))))

    def ingest(self):
        while True:
            imported = 0
            try:
                if not self.db_ready:
                    traces.init_schema(self.db)
                    self.db_ready = True
                if not self.speeds_ready:
                    try:
                        speeds.init_schema(self.db)
                        self.speeds_ready = True
                    except OSError as error:
                        print(f"Turn speed table unavailable: {type(error).__name__}", file=sys.stderr, flush=True)
                imported, self.deferred_oversize_traces = traces.ingest_logs(
                    self.db, self.logs, self.state, self.on_trace, self.chunk_index)
                if imported:
                    self.last_import = int(time.time())
                self.record_ingest(True)
            except Exception as error:
                self.record_ingest(False)
                print(f"Trace ingestion failed: {type(error).__name__}", file=sys.stderr, flush=True)
            self.check_storage_space()
            batch_limit = getattr(traces, "MAX_FILES_PER_PASS", 500) or 500
            if imported < batch_limit:
                time.sleep(3)

    def on_trace(self, trace, raw, modified_ns):
        """Data derived from each trace as it's saved: per-turn speeds, the provider's message for a failure, and extra-usage billing."""
        if self.speeds_ready:
            self.record_speeds(trace, raw, modified_ns)
        if trace["status"] >= 400:
            try:
                reason = traces.error_reason(raw)
            except Exception:
                reason = ""
            if reason:
                self.remember_reason(trace["trace_id"], reason)
        self.note_billing(trace, raw)
        self.note_weekly(trace, raw)

    def remember_reason(self, trace_id, reason, persist=True):
        text = (reason or "")[:300]
        lock = getattr(self, "_error_reason_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            self.error_reasons.pop(trace_id, None)
            while len(self.error_reasons) >= ERROR_REASONS_KEPT:
                self.error_reasons.pop(next(iter(self.error_reasons)))
            self.error_reasons[trace_id] = text
        finally:
            if lock is not None:
                lock.release()
        if persist:
            store = getattr(self, "error_reason_store", None)
            if store is not None:
                try:
                    store.put(trace_id, text)
                except OSError:
                    pass

    def error_reason(self, trace_id, budget, started_at=None, persisted_reason=None):
        """A failed trace's provider message. Served from the 256-entry RAM LRU, persistent SQLite side-table,
        or read back from ClickHouse storage for legacy traces within `budget`."""
        lock = getattr(self, "_error_reason_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            if trace_id in self.error_reasons:
                known = self.error_reasons.pop(trace_id)
                self.error_reasons[trace_id] = known
                return known
        finally:
            if lock is not None:
                lock.release()
        if isinstance(persisted_reason, str) and persisted_reason:
            text = persisted_reason[:300]
            self.remember_reason(trace_id, text, persist=True)
            return text
        store = getattr(self, "error_reason_store", None)
        if store is not None:
            try:
                stored_reason = store.get(trace_id)
            except OSError:
                stored_reason = None
            if stored_reason is not None:
                self.remember_reason(trace_id, stored_reason, persist=False)
                return stored_reason
        if budget[0] <= 0:
            return ""
        budget[0] -= 1
        fetched_ok = True
        try:
            if "trace" in self.__dict__:
                stored = self.trace(trace_id)
                reason = traces.error_reason(stored["trace"].encode()) if stored else ""
            else:
                tail = self._read_trace_tail(trace_id, started_at=started_at, tail_bytes=262144)
                reason = traces.error_reason(tail) if tail else ""
        except Exception:
            reason = ""
            fetched_ok = False
        text = (reason or "")[:300]
        self.remember_reason(trace_id, text, persist=fetched_ok)
        return text

    def note_billing(self, trace, raw):
        """A Claude reply billed as extra usage counts at once, not at the account's next usage read: unless the
        account is the allowed last resort, the next pass starts now and switches it out."""
        try:
            if trace.get("provider") != "claude" or not trace.get("account"):
                return
            was_billed, share = drain.billed(raw)
            if not was_billed:
                return
            self.billing_seen[trace["account"]] = (time.time(), share)
            if trace["account"] not in self.paid_serving:
                self.inventory_changed.set()
        except Exception as error:  # never hold up the trace
            print(f"Billing check failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def note_weekly(self, trace, raw):
        """Each Claude reply reports the account's weekly usage. A reserve that reaches its limit starts the next pass
        now, so it's held out before its usage read catches up; see drain.py."""
        try:
            name = trace.get("account")
            if trace.get("provider") != "claude" or not name:
                return
            seen = drain.weekly_seen(raw)
            if seen is None:
                return
            self.weekly_seen[name] = (*seen, time.time())
            if seen[0] >= drain.RESERVE_LIMIT and self.reserve_flags.peek(name) and name not in self.held_out:
                self.inventory_changed.set()
        except Exception as error:  # never hold up the trace
            print(f"Weekly usage check failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def record_speeds(self, trace, raw, modified_ns):
        """Save a trace's per-turn speeds. A failure here never holds up the trace itself."""
        try:
            speeds.insert(self.db, speeds.turn_rows(trace, raw, modified_ns))
        except Exception as error:
            self.speed_failures += 1
            if self.speed_failures in (1, 10) or self.speed_failures % 1000 == 0:
                print(f"Turn speed not saved ({self.speed_failures}): {type(error).__name__}", file=sys.stderr, flush=True)

    def record_ingest(self, ok, now=None):
        now = time.time() if now is None else now
        self.ingest_passes.append(ok)
        if ok:
            self.last_ingest_success = now
        self.ingest_ok = self.trace_health(now) == "ok"

    def trace_health(self, now=None):
        """"ok", "failing" (nothing saved for two minutes) or "flaky" (a fifth or more of recent passes failed)."""
        now = time.time() if now is None else now
        if self.last_ingest_success is None or now - self.last_ingest_success > INGEST_STALE_SECONDS:
            return "failing" if self.ingest_passes else "ok"
        passes = list(self.ingest_passes)
        if len(passes) >= 10 and passes.count(False) / len(passes) >= INGEST_FLAKY_SHARE:
            return "flaky"
        return "ok"

    def check_storage_space(self, now=None):
        """Free space on ClickHouse's data disk, every few minutes. Needs SELECT on system.disks."""
        now = time.time() if now is None else now
        if now - self.disk_checked < DISK_CHECK_SECONDS:
            return
        self.disk_checked = now
        try:
            rows = self.db.rows("SELECT free_space, total_space FROM system.disks WHERE name = 'default'")
            self.storage_space = (int(rows[0]["free_space"]), int(rows[0]["total_space"])) if rows else None
        except (OSError, ValueError, KeyError, IndexError):
            self.storage_space = None

    def _auth_history_sig(self):
        auth = getattr(self, "auth_history", None)
        if auth is None:
            return None
        version = getattr(auth, "_version", None)
        if version is not None:
            return ("v", version)
        path = getattr(auth, "path", None)
        if path is not None:
            try:
                st = os.stat(path)
                wal_sig = None
                try:
                    wst = os.stat(str(path) + "-wal")
                    wal_sig = (wst.st_ino, wst.st_mtime_ns, wst.st_size)
                except OSError:
                    pass
                return ("stat", st.st_ino, st.st_mtime_ns, st.st_size, wal_sig)
            except OSError:
                return ("missing",)
        return None

    def status(self, _policy=None, _display=None, _speed_policy=None):
        with self.lock:
            base = self.snapshot
            snapshot = {
                **base,
                "accounts": [dict(account) for account in base["accounts"]],
                "models": {provider: [dict(model) for model in catalog] for provider, catalog in base["models"].items()},
            }
            passes = {"passes_started": self.passes_started, "passes_done": self.passes_done}
        rules, revision = self.policy.read() if _policy is None else _policy
        summaries, started = self.auth_history.summary()
        for account in snapshot['accounts']:
            account['auth'] = summaries.get(account['id'], {})
        for provider, catalog in snapshot['models'].items():
            provider_rules = rules.get(provider, ())
            for model in catalog:
                model['enabled'] = not excluded(model.get('slug') or model.get('id'), provider_rules)
        return {**snapshot, **passes, 'auth_tracking_started_at': started, 'model_revision': revision,
                "trace_storage_ok": self.ingest_ok, "last_trace_import": self.last_import,
                'hub_name': self.config.get('name', 'PoolPilot'),
                "deferred_oversize_traces": self.deferred_oversize_traces,
                "last_catalog_refresh": self.last_catalog_refresh,
                "ultrafast_models": self.config.get("ultrafast_models", []),
                "speed_policy": self.speed_policy() if _speed_policy is None else _speed_policy,
                "display": self.display() if _display is None else _display,
                "inference_url": self.config["inference_url"]}

    def _status_cache_key(self, revision, auth_sig, display, speed_policy):
        with self.lock:
            return (
                getattr(self, "_snapshot_version", 0), id(self.snapshot),
                self.passes_started, self.passes_done, self.ingest_ok,
                self.last_import, self.deferred_oversize_traces, self.last_catalog_refresh,
                revision, auth_sig, display["show_fable"],
                speed_policy["configured"], speed_policy["ultrafast_fallback"],
            )

    def peek_status_cached(self):
        """Non-blocking cache lookup for `/api/status` safe to call directly on the asyncio event loop."""
        if "status" in self.__dict__:
            return None
        cache_lock = getattr(self, "_status_cache_lock", None)
        if cache_lock is None:
            return None
        policy_peek = getattr(self.policy, "peek", None)
        if policy_peek is None:
            return None
        pol = policy_peek()
        if pol is None:
            return None
        display = self._peek_display()
        speed_policy = self._peek_speed_policy()
        auth_sig = self._auth_history_sig()
        if display is None or speed_policy is None or auth_sig is None:
            return None
        key = self._status_cache_key(pol[1], auth_sig, display, speed_policy)
        with cache_lock:
            cached = getattr(self, "_status_cache", None)
            if cached is not None and cached[0] == key:
                return cached[1]
        return None

    def status_cached(self):
        """Pre-serialized immutable `/api/status` response bytes; 0 B/req on cache hits."""
        rules, revision = self.policy.read()
        display = self.display()
        speed_policy = self.speed_policy()
        auth_sig = self._auth_history_sig()
        key = self._status_cache_key(revision, auth_sig, display, speed_policy)
        cache_lock = getattr(self, "_status_cache_lock", None)
        if cache_lock is not None and auth_sig is not None:
            with cache_lock:
                cached = getattr(self, "_status_cache", None)
                if cached is not None and cached[0] == key:
                    return cached[1]
        entry = CachedResponse(self.status(_policy=(rules, revision), _display=display, _speed_policy=speed_policy))
        if cache_lock is not None and auth_sig is not None:
            with cache_lock:
                self._status_cache = (key, entry)
        return entry

    def _peek_display(self):
        display_file = getattr(self, "display_file", None)
        if display_file is None:
            return None
        try:
            st = os.stat(display_file)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        cached = getattr(self, "_display_cache", None)
        if cached is not None and cached[0] == sig:
            return cached[1]
        return None

    def display(self):
        """Shared display settings. show_fable: whether the web UI and the menu show each Claude account's Fable
        weekly limit; on unless it was turned off."""
        try:
            st = os.stat(self.display_file)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        cached = getattr(self, "_display_cache", None)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
        if sig is None:
            result = {"show_fable": True}
        else:
            try:
                data = json.loads(self.display_file.read_text())
            except (OSError, ValueError):
                data = {}
            result = {"show_fable": not (isinstance(data, dict) and data.get("show_fable") is False)}
        self._display_cache = (sig, result)
        return dict(result)

    def set_display(self, show_fable):
        if not isinstance(show_fable, bool):
            raise ValueError("show_fable must be boolean")
        with self.speed_lock:
            settings = {**self.display(), "show_fable": show_fable}
            temporary = self.display_file.with_name(f".{self.display_file.name}.{os.getpid()}.tmp")
            temporary.write_text(json.dumps(settings))
            temporary.replace(self.display_file)
            self._display_cache = None
        return self.display()

    def _peek_speed_policy(self):
        path = self.policy_path()
        if not path:
            return {"configured": False, "editable": False, "ultrafast_fallback": True}
        try:
            st = os.stat(path)
            sig = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (str(path), None)
        cached = getattr(self, "_speed_policy_cache", None)
        if cached is not None and cached[0] == sig:
            return cached[1]
        return None

    def speed_policy(self):
        """The scheduler plugin's live policy file. Fallback is on unless the file says false."""
        path = self.policy_path()
        if not path:
            return {"configured": False, "editable": False, "ultrafast_fallback": True}
        try:
            st = os.stat(path)
            sig = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (str(path), None)
        cached = getattr(self, "_speed_policy_cache", None)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
        if sig[1] is None:
            result = {"configured": False, "editable": False, "ultrafast_fallback": True}
        else:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                result = {"configured": False, "editable": False, "ultrafast_fallback": True}
            else:
                configured = isinstance(data, dict) and policy_has_ultrafast(data)
                result = {"configured": configured, "editable": configured,
                          "ultrafast_fallback": configured and data.get("ultrafast_fallback") is not False}
        self._speed_policy_cache = (sig, result)
        return dict(result)

    def set_ultrafast_fallback(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError("invalid fallback setting")
        path = self.policy_path()
        if path is None:
            raise ValueError("no policy file configured")
        with self.speed_lock:
            data = json.loads(path.read_text())
            if not isinstance(data, dict) or not policy_has_ultrafast(data):
                raise ValueError("no Ultrafast credential in the policy")
            data["ultrafast_fallback"] = enabled
            # The plugin reads the file on every request, so an atomic replace takes effect immediately.
            temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            with open(temporary, "w", opener=lambda name, flags: os.open(name, flags | os.O_EXCL, 0o600)) as output:
                json.dump(data, output, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(path)
            self._speed_policy_cache = None
        return self.speed_policy()

    def codex_catalog(self, version):
        """Serve the shared Codex picker catalog.

        Codex clients with `model_catalog_url` have no bundled fallback, so a failed or empty
        response leaves the picker empty. A transient hub or proxy failure therefore serves the
        last catalog built from a loaded inventory instead of an error.
        """
        if not re.fullmatch(r"\d{1,3}\.\d{1,4}\.\d{1,4}", version):
            raise ValueError("invalid client version")
        try:
            catalog = self.build_codex_catalog(version)
        except (OSError, ValueError, KeyError, TypeError, ReauthError):
            with self.catalog_lock:
                packed = self.catalogs.get(version) or next(iter(self.catalogs.values()), None)
            if packed is None:
                raise OSError("Codex catalog is not available yet")
            catalog = _unpack_catalog(packed)
        else:
            self.remember_catalog(version, catalog)
        # Apply after cache lookup, since startup can reuse another client's catalog.
        return {**catalog, "models": [codex_picker_model(m, version) for m in catalog["models"]]}

    def peek_codex_catalog_cached(self, version):
        """Non-blocking cache lookup for `/codex/models` safe to call directly on the asyncio event loop."""
        if "codex_catalog" in self.__dict__:
            return None
        if not re.fullmatch(r"\d{1,3}\.\d{1,4}\.\d{1,4}", version):
            raise ValueError("invalid client version")
        policy_peek = getattr(self.policy, "peek", None)
        if policy_peek is None:
            return None
        pol = policy_peek()
        if pol is None:
            return None
        policy_rev = pol[1]
        with self.lock:
            cache_key = (
                version, getattr(self, "_snapshot_version", 0), id(self.snapshot),
                self.snapshot.get("updated_at"), getattr(self, "last_catalog_refresh", None), policy_rev,
            )
        lock = getattr(self, "_codex_cache_lock", None)
        cache = getattr(self, "_codex_cache", None)
        if lock is None or cache is None:
            return None
        now = time.monotonic()
        with lock:
            cached = cache.get(version)
            if cached is not None and cached[0] == cache_key and now < cached[1]:
                return cached[2]
        return None

    def codex_catalog_cached(self, version):
        """Singleflight pre-serialized immutable `/codex/models` response bytes; 0 B/req on cache hits."""
        if not re.fullmatch(r"\d{1,3}\.\d{1,4}\.\d{1,4}", version):
            raise ValueError("invalid client version")
        try:
            _, policy_rev = self.policy.read()
        except Exception:
            policy_rev = None
        with self.lock:
            cache_key = (
                version, getattr(self, "_snapshot_version", 0), id(self.snapshot),
                self.snapshot.get("updated_at"), getattr(self, "last_catalog_refresh", None), policy_rev,
            )
        lock = self.__dict__.setdefault("_codex_cache_lock", Lock())
        cache = self.__dict__.setdefault("_codex_cache", {})
        inflight = self.__dict__.setdefault("_codex_inflight", {})
        waited = False
        while True:
            now = time.monotonic()
            with lock:
                cached = cache.get(version)
                if cached is not None and cached[0] == cache_key and now < cached[1]:
                    return cached[2]
                waiter = inflight.get(version)
                if waiter is None or waited:
                    waiter = Event()
                    inflight[version] = waiter
                    leader = True
                else:
                    leader = False
            if not leader:
                waiter.wait(timeout=20)
                waited = True
                continue
            try:
                entry = CachedResponse(self.codex_catalog(version))
                ttl = CODEX_CATALOG_CACHE_SECONDS if cache_key[3] is not None else 5.0
                with lock:
                    cache.pop(version, None)
                    while len(cache) >= 8:
                        cache.pop(next(iter(cache)))
                    cache[version] = (cache_key, time.monotonic() + ttl, entry)
                return entry
            finally:
                with lock:
                    if inflight.get(version) is waiter:
                        inflight.pop(version, None)
                    waiter.set()

    def remember_catalog(self, version, catalog):
        packed = _pack_catalog(catalog)
        with self.catalog_lock:
            existing = self.catalogs.get(version)
            if existing is not None and (_pack_catalog(existing) if not isinstance(existing, bytes) else existing) == packed:
                return
            # Keep the newest client version first; older clients rarely coexist for long.
            self.catalogs = {version: packed, **{key: value for key, value in self.catalogs.items()
                                                 if key != version}}
            self.catalogs = dict(list(self.catalogs.items())[:4])
            temporary = self.catalog_file.with_suffix('.tmp')
            try:
                with open(temporary, 'wb', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                    output.write(b"{")
                    for index, (key, value) in enumerate(self.catalogs.items()):
                        if index:
                            output.write(b",")
                        output.write(json.dumps(key).encode("utf-8"))
                        output.write(b":")
                        raw_json = zlib.decompress(value) if isinstance(value, (bytes, bytearray)) else json.dumps(value).encode("utf-8")
                        output.write(raw_json)
                    output.write(b"}")
                temporary.replace(self.catalog_file)
            except OSError as error:
                print(f"Catalog cache write failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def build_codex_catalog(self, version):
        with self.lock:
            if self.snapshot["updated_at"] is None:
                raise OSError("Account inventory is still loading")
            seats = [account for account in self.snapshot["accounts"]
                     if account["provider"] == "codex" and account["enabled"]]
        eligible = {model for account in seats for model in account["models"]}
        # Ultrafast follows each account's detected entitlement, so it appears only when an
        # enabled account in the pool can actually serve it. Cooldowns keep it listed so the picker stays
        # stable; a lost sign-in withdraws it until someone signs in again.
        ultra_tiers = {}
        for account in seats:
            if account.get("requires_sign_in"):
                continue
            for slug in account.get("ultrafast_models", []):
                native = (account.get("ultrafast_tiers") or {}).get(slug)
                if native or slug not in ultra_tiers:
                    ultra_tiers[slug] = {**ULTRAFAST_TIER, **(native or {}), "id": "ultrafast"}
        rules, _ = self.policy.read()
        models = []
        for model in self.proxy.get_models("codex", version):
            slug = model.get("slug")
            if slug not in eligible or excluded(slug, rules.get('codex', [])):
                continue
            tiers = [tier for tier in model.get("service_tiers") or [] if tier.get("id") != "ultrafast"]
            if slug in ultra_tiers:
                tiers.append(ultra_tiers[slug])
            models.append({**model, "service_tiers": tiers})
        rank = {slug: i for i, slug in enumerate(CAPABILITY_ORDER)}
        models.sort(key=lambda model: (rank.get(model.get('slug'), len(rank)), model.get('priority', 100)))
        models = [{**model, 'priority': i} for i, model in enumerate(models)]
        allowed = [slug for slug in eligible if not excluded(slug, rules.get('codex', []))]
        if not models and (allowed or not eligible):
            # Only an operator turning every model off makes an empty picker intentional. No usable
            # seat, or seat models missing from the proxy catalog, is an outage: the caller then
            # serves the last good catalog instead of caching an empty one.
            raise OSError("No Codex models are available right now")
        return {"models": models}

    def reserve(self, identifier, reserve):
        if not isinstance(reserve, bool):
            raise ValueError("reserve must be boolean")
        files = self.proxy.manage("/credentials")["files"]
        for file in files:
            if file.get("name") and account_id(file) == identifier:
                fields = {"reserve": reserve}
                if (file.get("provider") or file.get("type")) != "claude":
                    # Claude priorities follow the drain order, which the pass this wakes recomputes.
                    priority = RESERVE_PRIORITY if reserve else 0
                    self.proxy.manage("/credentials/fields", "PATCH", {"name": file["name"], "priority": priority})
                    fields["priority"] = priority
                self.reserve_flags.set(file["name"], reserve)  # after the proxy took it, so a refusal changes nothing
                # Show the move in /api/status now rather than after the next inventory pass.
                with self.lock:
                    target = self.passes_started + 1
                    self.pending_fields[identifier] = (target, {**self.pending_fields.get(identifier, (0, {}))[1], **fields})
                    new_accounts = [
                        ({**row, **fields} if row["id"] == identifier else row)
                        for row in self.snapshot["accounts"]
                    ]
                    self.snapshot = {**self.snapshot, "accounts": new_accounts}
                    self._bump_snapshot()
                self.inventory_changed.set()
                return {"id": identifier, **fields, "settle": target}
        raise KeyError(identifier)

    def pause(self, identifier, paused):
        """Take an account out of routing entirely, or put it back. The proxy never selects a disabled credential."""
        if not isinstance(paused, bool):
            raise ValueError("paused must be boolean")
        for file in self.proxy.manage("/credentials")["files"]:
            if file.get("name") and account_id(file) == identifier:
                fields = {"paused": paused, "enabled": not paused,
                          "available": not paused and not needs_sign_in(file) and not file.get("unavailable")}
                with self.status_lock:
                    self.proxy.manage("/credentials/status", "PATCH", {"name": file["name"], "disabled": paused})
                    # The operator owns the switch from here: the drain no longer holds the account out, so it never
                    # switches a paused account back on, and a resumed one joins the drain plan afresh.
                    self.held_out.set(file["name"], False)
                    with self.lock:
                        target = self.passes_started + 1
                        self.pending_fields[identifier] = (target, {**self.pending_fields.get(identifier, (0, {}))[1], **fields})
                        new_accounts = [
                            ({**row, **fields} if row["id"] == identifier else row)
                            for row in self.snapshot["accounts"]
                        ]
                        self.snapshot = {**self.snapshot, "accounts": new_accounts}
                        self._bump_snapshot()
                self.inventory_changed.set()
                return {"id": identifier, "paused": paused, "settle": target}
        raise KeyError(identifier)

    def use_reset(self, identifier, kind=None, shown=None):
        """Redeem one of a Codex or Claude account's banked usage resets, then read its quota again.

        kind "fable" spends one of a Claude account's Fable resets; anything else must be absent or "standard".
        `shown`: the resets the click was made on, when the caller can say (see BankedResets.redeem)."""
        if kind not in (None, "standard", "fable"):
            raise ValueError("kind must be standard or fable")
        record = self.resolve_account(identifier)
        label = record["label"]
        provider = record.get("provider") or record.get("type")
        if provider not in ("codex", "claude"):
            raise ReauthError(400, "Only Codex and Claude accounts have banked resets.")
        if kind == "fable" and provider != "claude":
            raise ReauthError(400, "Only Claude accounts have Fable resets.")
        if needs_sign_in(record) or not record.get("auth_index"):
            raise ReauthError(409, f"Sign in to {label} again before using a reset.")
        upstream_id = ((record.get("id_token") or {}).get("chatgpt_account_id")
                       or self.labels.get(record["name"], {}).get("account_id"))
        result = self.resets.redeem(identifier, label, record["auth_index"], upstream_id, provider, kind == "fable", shown)
        with self.lock:
            self.quota_stale.add(identifier)
            resets_summary = self.resets.summary_for(identifier)
            fable_summary_val = self.resets.fable_for(identifier) if provider == "claude" else None
            new_accounts = []
            for row in self.snapshot["accounts"]:
                if row["id"] == identifier:
                    updated = {**row, "resets": resets_summary}
                    if provider == "claude":
                        updated["fable_resets"] = fable_summary_val
                    new_accounts.append(updated)
                else:
                    new_accounts.append(row)
            self.snapshot = {**self.snapshot, "accounts": new_accounts}
            self._bump_snapshot()
        return {"id": identifier, **result, "settle": self.recollect()}

    def _parse_trace_list_query(self, query):
        model = (query.get("model") or [""])[0][:120]
        provider = (query.get("provider") or [""])[0][:25]
        tier = (query.get("tier") or [""])[0][:25]
        before = (query.get("before") or [""])[0]
        if before and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,110}", before):
            raise ValueError("invalid cursor")
        raw_limit = (query.get("limit") or [""])[0].strip()
        if not raw_limit:
            limit = TRACE_LIST_DEFAULT_LIMIT
        else:
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ValueError("invalid limit")
            limit = max(1, min(limit, TRACE_LIST_UINT32_MAX))
        cursor = """
              AND (started_at, trace_id) < (
                  SELECT tuple(started_at, trace_id) FROM trace_metadata
                  WHERE trace_id = {before:String} LIMIT 1)
        """ if before else ""
        sql = """
            SELECT trace_id, started_at, method, path, status, model, provider,
                   requested_tier, effective_tier, response_tier, account,
                   downstream_transport, upstream_transport, size_bytes, client_ip, user_agent
            FROM trace_metadata FINAL
            WHERE ({model:String} = '' OR model = {model:String})
              AND ({provider:String} = '' OR provider = {provider:String})
              AND ({tier:String} = '' OR requested_tier = {tier:String})
            """ + cursor + """
            ORDER BY started_at DESC, trace_id DESC LIMIT {limit:UInt32}
            SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096,
                     optimize_read_in_order = 1"""
        params = {"model": model, "provider": provider, "tier": tier, "before": before, "limit": limit}
        return sql, params

    def iter_trace_list(self, query):
        """Stream `/api/traces` rows one at a time directly from ClickHouse in O(1) RAM."""
        sql, params = self._parse_trace_list_query(query)
        def _gen():
            for row in _iter_rows(self.db, sql, params):
                self.describe_trace(row)
                yield row
        return _gen()

    def trace_list(self, query):
        return list(self.iter_trace_list(query))

    def describe_trace(self, row):
        row['fallback'] = tier_name(row.get('effective_tier', '')) if is_fallback(row) else ''
        row['account_label'] = self.labels.get(row['account'], {}).get('label', row['account'])
        row['account_id'] = account_id({'name': row['account']}) if row['account'] else ''
        device = self.device(row.pop('client_ip', ''), row.get('user_agent', ''))
        row['client'] = {'device': device['name'], 'app': client_app(row.pop('user_agent', '')), 'self': device['self']}
        return row

    def _iter_trace_body_chunks(self, identifier, started_at=None):
        if hasattr(trace_chunks, "iter_body_chunks"):
            yield from trace_chunks.iter_body_chunks(identifier, self.db, started_at=started_at)
            return
        yield from _fallback_iter_body_chunks(self.db, identifier, started_at=started_at)

    def _read_trace_tail(self, identifier, started_at=None, max_chunks=2, tail_bytes=262144):
        if hasattr(trace_chunks, "read_tail_chunks"):
            try:
                return trace_chunks.read_tail_chunks(
                    identifier, self.db, max_chunks=max_chunks, started_at=started_at, tail_bytes=tail_bytes
                )
            except TypeError:
                return trace_chunks.read_tail_chunks(
                    identifier, self.db, max_chunks=max_chunks, started_at=started_at
                )
        return _fallback_read_tail_chunks(
            self.db, identifier, started_at=started_at, max_chunks=max_chunks, tail_bytes=tail_bytes
        )

    def trace_meta(self, identifier):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,110}", identifier):
            raise ValueError("invalid trace")
        metadata = self.db.rows("SELECT started_at FROM trace_metadata WHERE trace_id = {id:String} LIMIT 1",
                                {"id": identifier})
        if not metadata:
            return None, None
        started_at = metadata[0]["started_at"]
        # The time and ID together match the raw table's primary key.
        rows = self.db.rows("""
            SELECT * EXCEPT (trace, chunks, chunk_ids) FROM traces
            WHERE started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC') AND trace_id = {id:String}
            ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1
            """, {"id": identifier, "started": started_at})
        if not rows:
            return None, None
        return self.describe_trace(rows[0]), started_at

    def trace(self, identifier):
        meta, started_at = self.trace_meta(identifier)
        if meta is None:
            return None
        body = b"".join(self._iter_trace_body_chunks(identifier, started_at))
        return {**meta, "trace": body.decode("utf-8", "replace")}

    def tailnet(self):
        """Tailnet address -> device, refreshed at most every five minutes and never on the request path twice.

        Every tailnet device ever seen is persisted losslessly in SQLite (`devices.sqlite3`), fronted by a
        512-entry hot RAM LRU so historical traces never lose machine names even at huge device counts."""
        with self.tailnet_lock:
            if time.monotonic() - self.tailnet_checked < 300:
                return self.tailnet_names
            self.tailnet_checked = time.monotonic()
            configured = self.config.get("tailscale_cli")
            binary = (shutil.which(configured) or configured) if configured else (shutil.which("tailscale") or TAILSCALE_APP)
            try:
                # Pass close_fds=False with an absolute executable path so Python 3.9 uses posix_spawn on macOS
                # instead of fork(), avoiding COW page-table duplication across the hub process.
                status = json.loads(subprocess.run([binary, "status", "--json"], capture_output=True,
                                                   close_fds=False, timeout=4, check=True,
                                                   env={**os.environ, "TAILSCALE_BE_CLI": "1"}).stdout)
                live = {}
                peers = [(status.get("Self") or {}, True)] + [(peer, False) for peer in (status.get("Peer") or {}).values()]
                for peer, is_self in peers:
                    name = peer.get("HostName") or (peer.get("DNSName") or "").split(".")[0]
                    for address in peer.get("TailscaleIPs") or []:
                        if name:
                            live[address] = {"name": name, "os": peer.get("OS", ""), "self": is_self}
            except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
                return self.tailnet_names
            store = getattr(self, "device_store", None)
            if store is not None and live:
                try:
                    store.upsert_many(live)
                except OSError as error:
                    print(f"Could not save device names: {error}", file=sys.stderr, flush=True)
            for entry in live.values():
                if entry.get("self"):
                    self._hub_device = dict(entry)
                    break
            # Keep offline devices in recency order, then live devices at the MRU end, bounded to MAX_TAILNET_DEVICES.
            known = {}
            for address, entry in self.tailnet_names.items():
                if address not in live:
                    known[address] = {**entry, "self": False}
            for address, entry in live.items():
                known[address] = entry
            while len(known) > MAX_TAILNET_DEVICES:
                evict = next((addr for addr, ent in known.items() if not ent.get("self")), next(iter(known)))
                known.pop(evict, None)
            changed = known != self.tailnet_names
            self.tailnet_names = known
            if store is None and changed and hasattr(self, "devices_file"):
                self.save_devices()
            return self.tailnet_names

    def save_devices(self):
        store = getattr(self, "device_store", None)
        if store is not None:
            try:
                store.upsert_many(self.tailnet_names)
            except OSError as error:
                print(f"Could not save device names: {error}", file=sys.stderr, flush=True)
            return
        saved = {address: {"name": entry["name"], "os": entry["os"]} for address, entry in sorted(self.tailnet_names.items())}
        temporary = self.devices_file.with_name(f".{self.devices_file.name}.{os.getpid()}.tmp")
        try:
            with open(temporary, "w", opener=lambda name, flags: os.open(name, flags | os.O_TRUNC, 0o600)) as output:
                json.dump(saved, output, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.devices_file)
        except OSError as error:
            print(f"Could not save device names: {error}", file=sys.stderr, flush=True)

    def _lookup_tailnet_device(self, address):
        self.tailnet()
        with self.tailnet_lock:
            found = self.tailnet_names.get(address)
            if found is not None:
                if len(self.tailnet_names) > 1:
                    self.tailnet_names.pop(address, None)
                    self.tailnet_names[address] = found
                return found
        store = getattr(self, "device_store", None)
        if store is None:
            return {}
        try:
            found = store.get(address)
        except OSError:
            return {}
        if found is None:
            return {}
        with self.tailnet_lock:
            self.tailnet_names.pop(address, None)
            while len(self.tailnet_names) >= MAX_TAILNET_DEVICES:
                evict = next((addr for addr, ent in self.tailnet_names.items() if not ent.get("self")),
                             next(iter(self.tailnet_names)))
                self.tailnet_names.pop(evict, None)
            self.tailnet_names[address] = found
        return found

    def device(self, address, agent):
        if not address and not agent:
            return {"key": "untracked", "name": "Before client tracking", "os": "", "self": False}
        named = self.config.get("device_names", {})
        if not address:
            return {"key": "local", "name": named.get("local", "This hub"), "os": "macOS", "self": True}
        found = self._lookup_tailnet_device(address)
        return {"key": address, "name": named.get(address) or found.get("name") or address,
                "os": found.get("os", ""), "self": bool(found.get("self"))}

    def _routing_is_fresh(self, cached, last_import, now):
        computed_at, cached_import, burst_until, _, _ = cached
        if cached_import == last_import:
            return now - computed_at < ROUTING_CACHE_SECONDS
        return now < burst_until

    def peek_routing_cached(self, window):
        """Non-blocking cache lookup for `/api/routing` safe to call directly on the asyncio event loop."""
        if "routing" in self.__dict__:
            return None
        win = window if window in ROUTING_WINDOWS else "1h"
        lock = getattr(self, "_routing_lock", None)
        cache = getattr(self, "_routing_cache", None)
        if lock is None or cache is None:
            return None
        last_import = getattr(self, "last_import", None)
        now = time.monotonic()
        with lock:
            cached = cache.get(win)
            if cached is not None and self._routing_is_fresh(cached, last_import, now):
                return cached[4]
        return None

    def _routing_entry(self, window):
        win = window if window in ROUTING_WINDOWS else "1h"
        lock = self.__dict__.setdefault("_routing_lock", Lock())
        cache = self.__dict__.setdefault("_routing_cache", {})
        inflight = self.__dict__.setdefault("_routing_inflight", {})
        waited = False
        while True:
            now = time.monotonic()
            last_import = getattr(self, "last_import", None)
            with lock:
                cached = cache.get(win)
                if cached is not None and self._routing_is_fresh(cached, last_import, now):
                    return cached[3], cached[4]
                waiter = inflight.get(win)
                if waiter is None or waited:
                    waiter = Event()
                    inflight[win] = waiter
                    leader = True
                else:
                    leader = False
            if not leader:
                waiter.wait(timeout=35)
                waited = True
                continue
            try:
                compute_import = getattr(self, "last_import", None)
                result = self._compute_routing(win)
                entry = CachedResponse(result)
                finished = time.monotonic()
                with lock:
                    prev = cache.get(win)
                    # Immediate recompute on a single new ingest; coalesce 1.5s during continuous bursts.
                    if prev is not None and prev[1] != compute_import and (finished - prev[0]) < ROUTING_BURST_COALESCE_SECONDS:
                        burst_until = finished + ROUTING_BURST_COALESCE_SECONDS
                    else:
                        burst_until = 0.0
                    cache[win] = (finished, compute_import, burst_until, result, entry)
                return result, entry
            finally:
                with lock:
                    if inflight.get(win) is waiter:
                        inflight.pop(win, None)
                    waiter.set()

    def routing(self, window):
        return self._routing_entry(window)[0]

    def routing_cached(self, window):
        return self._routing_entry(window)[1]

    def _compute_routing(self, win):
        seconds, bucket = ROUTING_WINDOWS.get(win, ROUTING_WINDOWS["1h"])
        # Both values come from the fixed window table, so they are safe to place in the SQL text.
        since = f"{TRAFFIC_AT_SQL} >= now() - INTERVAL {int(seconds)} SECOND"
        # Trace metadata is immutable for a given trace ID; deduplicate the narrow projection
        # without opening all trace parts together under FINAL.
        metadata = f"""(SELECT trace_id, min({TRAFFIC_AT_SQL}) AS started_at, account, provider, client_ip, user_agent, status, model
                         FROM trace_metadata WHERE {since} GROUP BY ALL)"""
        settings = "SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096, optimize_read_in_order = 0, read_in_order_use_buffering = 0, optimize_distinct_in_order = 0, optimize_aggregation_in_order = 0"
        headline_errors = f"countIf(status >= 400 AND NOT ({HEADLINE_NOISE_SQL})) AS errors"
        app_sql = (
            "multiIf("
            "startsWith(lowerUTF8(user_agent), 'claude-cli/'), 'Claude Code', "
            "startsWith(lowerUTF8(user_agent), 'codex desktop'), 'Codex desktop', "
            "startsWith(lowerUTF8(user_agent), 'codex-tui') OR startsWith(lowerUTF8(user_agent), 'codex_cli_rs') "
            "OR startsWith(lowerUTF8(user_agent), 'codex_exec') OR startsWith(lowerUTF8(user_agent), 'codex-cli'), 'Codex CLI', "
            "user_agent = '', '', "
            "if(empty(extract(user_agent, '^[^/ (;]+')), 'Other client', substring(extract(user_agent, '^[^/ (;]+'), 1, 40))"
            ") AS app"
        )
        grouped_sql = f"""
            SELECT account, provider, client_ip, {app_sql},
                   count() AS requests, {headline_errors},
                   toUInt32(toUnixTimestamp(max(started_at))) AS last_at,
                   argMax(model, started_at) AS last_model
            FROM {metadata}
            GROUP BY account, provider, client_ip, app
            ORDER BY requests DESC {settings}"""
        accounts_sql = f"""
            SELECT account,
                   count() AS requests, {headline_errors},
                   toUInt32(toUnixTimestamp(max(started_at))) AS last_at,
                   argMax(model, started_at) AS last_model
            FROM {metadata}
            GROUP BY account {settings}"""
        buckets_sql = f"""
            SELECT intDiv(toUInt32(toUnixTimestamp(started_at)), {int(bucket)}) * {int(bucket)} AS t,
                   count() AS requests, {headline_errors}
            FROM {metadata}
            GROUP BY t ORDER BY t {settings}"""
        current_sql = f"""
            SELECT provider, argMax(account, started_at) AS current_account
            FROM {metadata} WHERE status < 400 AND account != ''
            GROUP BY provider {settings}"""

        accounts, clients, edges = {}, {}, {}
        total = 0
        other_key = "other|Other"
        other_client = None
        other_edges = {}

        def ensure_other_client():
            nonlocal other_client
            if other_client is None:
                other_client = {
                    "key": other_key,
                    "device": {"key": "other", "name": "Other", "os": "", "self": False},
                    "app": "Other", "requests": 0, "errors": 0, "last_at": 0, "providers": [],
                }
            return other_client

        def fold_into_other(evicted_keys):
            if not evicted_keys:
                return
            bucket_client = ensure_other_client()
            for ckey in evicted_keys:
                evicted = clients.pop(ckey)
                bucket_client["requests"] += evicted["requests"]
                bucket_client["errors"] += evicted["errors"]
                if evicted["last_at"] > bucket_client["last_at"]:
                    bucket_client["last_at"] = evicted["last_at"]
                for prov in evicted["providers"]:
                    if prov not in bucket_client["providers"]:
                        bucket_client["providers"].append(prov)
            evicted_set = set(evicted_keys)
            for edge_key in [ek for ek in edges if ek[1] in evicted_set]:
                edge = edges.pop(edge_key)
                handle = edge_key[0]
                oe = other_edges.setdefault(handle, {"account": handle, "client": other_key, "requests": 0})
                oe["requests"] += edge["requests"]

        self.tailnet()
        named_devices = self.config.get("device_names", {})
        device_cache = {}
        account_handles = {}

        def get_handle(acct_name):
            handle = account_handles.get(acct_name)
            if handle is None:
                handle = account_id({"name": acct_name})
                if len(account_handles) < 256:
                    account_handles[acct_name] = handle
            return handle

        def resolve_device(address, has_agent):
            if not address and not has_agent:
                return {"key": "untracked", "name": "Before client tracking", "os": "", "self": False}
            if not address:
                found = device_cache.get("")
                if found is None:
                    found = {"key": "local", "name": named_devices.get("local", "This hub"), "os": "macOS", "self": True}
                    device_cache[""] = found
                return found
            cached_dev = device_cache.get(address)
            if cached_dev is not None:
                return cached_dev
            entry = self._lookup_tailnet_device(address)
            named = named_devices.get(address)
            if entry or named is not None:
                found = {"key": address, "name": named or entry.get("name") or address,
                         "os": entry.get("os", "") if entry else "", "self": bool(entry.get("self")) if entry else False}
                if len(device_cache) < 512:
                    device_cache[address] = found
                return found
            return {"key": address, "name": address, "os": "", "self": False}

        for row in _iter_rows(self.db, grouped_sql):
            requests, errors, last = int(row["requests"]), int(row["errors"]), int(row["last_at"])
            if "app" in row:
                normalized_app = row["app"] or ""
                has_agent = bool(normalized_app)
            else:
                raw_ua = row.get("user_agent", "")
                normalized_app = client_app(raw_ua)
                has_agent = bool(raw_ua)
            device = resolve_device(row["client_ip"], has_agent)
            app_name = normalized_app or ("Unknown client" if device["key"] != "untracked" else "Earlier requests")
            client_key = f'{device["key"]}|{app_name}'
            client = clients.get(client_key)
            if client is None:
                client = {"key": client_key, "device": device, "app": app_name,
                          "requests": 0, "errors": 0, "last_at": 0, "providers": []}
                clients[client_key] = client
            client["requests"] += requests
            client["errors"] += errors
            if last > client["last_at"]:
                client["last_at"] = last
            provider = row["provider"]
            if provider and provider not in client["providers"]:
                client["providers"].append(provider)
            acct_name = row["account"]
            if acct_name:
                handle = get_handle(acct_name)
                edge_key = (handle, client_key)
                edge = edges.get(edge_key)
                if edge is None:
                    edge = {"account": handle, "client": client_key, "requests": 0}
                    edges[edge_key] = edge
                edge["requests"] += requests
            if len(clients) > ROUTING_MAX_CLIENTS * 2:
                ranked = sorted(clients, key=lambda k: clients[k]["requests"], reverse=True)
                fold_into_other(ranked[ROUTING_MAX_CLIENTS:])

        for row in _iter_rows(self.db, accounts_sql):
            requests, errors, last = int(row["requests"]), int(row["errors"]), int(row["last_at"])
            total += requests
            acct_name = row.get("account") or ""
            if acct_name:
                handle = get_handle(acct_name)
                account = accounts.get(handle)
                if account is None:
                    account = {"id": handle, "requests": 0, "errors": 0, "last_at": 0, "last_model": ""}
                    accounts[handle] = account
                account["requests"] += requests
                account["errors"] += errors
                if last >= account["last_at"]:
                    account["last_at"], account["last_model"] = last, row.get("last_model", "")

        device_cache.clear()
        account_handles.clear()
        if len(clients) > ROUTING_MAX_CLIENTS:
            ranked = sorted(clients, key=lambda k: clients[k]["requests"], reverse=True)
            fold_into_other(ranked[ROUTING_MAX_CLIENTS:])

        client_list = sorted(clients.values(), key=lambda c: -c["requests"])
        edge_list = list(edges.values())
        if other_client is not None and other_client["requests"] > 0:
            client_list.append(other_client)
            edge_list.extend(other_edges.values())

        buckets = [{key: int(value) for key, value in row.items()} for row in _iter_rows(self.db, buckets_sql)]
        current = {row["provider"]: account_id({"name": row["current_account"]})
                   for row in _iter_rows(self.db, current_sql) if row["provider"]}
        with self.tailnet_lock:
            hub = next((entry for entry in self.tailnet_names.values() if entry.get("self")), None)
        if not hub:
            hub = getattr(self, "_hub_device", None) or {}
        return {"window": win, "seconds": seconds, "bucket_seconds": bucket,
                "generated_at": int(time.time()), "hub_device": hub.get("name", ""),
                "total": total, "accounts": list(accounts.values()), "clients": client_list,
                "edges": edge_list, "buckets": buckets, "current": current}

    def stats(self):
        return self.db.rows("""
            SELECT count() AS requests, countIf(status >= 400) AS errors,
                   countIf(requested_tier = 'ultrafast') AS ultrafast,
                   countIf(""" + FALLBACK_SQL + """) AS fallbacks,
                   sum(size_bytes) AS bytes
            FROM (
                SELECT DISTINCT trace_id, started_at, status, requested_tier, effective_tier, account, size_bytes
                FROM trace_metadata WHERE """ + TRAFFIC_AT_SQL + """ >= now() - INTERVAL 24 HOUR
            )
            SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096,
                     optimize_read_in_order = 0, optimize_distinct_in_order = 0""")[0]

    def request_fidelity(self, force=False):
        """Share of requests the hub sent upstream at a different speed, model or effort than asked, per window.

        Counts turns (each WebSocket turn is a request) from traces' turn columns. `since` is the oldest trace in
        the longest window, so a hub with less history can say what the 30-day figure actually covers."""
        cached_at, cached = self.fidelity_cache
        if cached is not None and not force and time.time() - cached_at < FIDELITY_CACHE_SECONDS:
            return cached
        sums = ", ".join(
            f"sumIf({column}, started_at >= now() - INTERVAL {days} DAY) AS {column}_{key}"
            for key, days in FIDELITY_WINDOWS.items()
            for column in ("turns", "changed_turns", "speed_changed", "model_changed", "effort_changed",
                           "ultrafast_turns", "ultrafast_fallbacks"))
        row = self.db.rows(f"""
            SELECT toUnixTimestamp(min(started_at)) AS since, {sums}
            FROM trace_metadata FINAL
            WHERE started_at >= now() - INTERVAL {max(FIDELITY_WINDOWS.values())} DAY
            SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096""")[0]
        windows = {}
        for key, days in FIDELITY_WINDOWS.items():
            value = lambda column: int(row[f"{column}_{key}"])
            window = {"days": days, "requests": value("turns"), "fell_back": value("changed_turns"),
                      "speed": value("speed_changed"), "model": value("model_changed"), "effort": value("effort_changed"),
                      "ultrafast": value("ultrafast_turns"), "ultrafast_fell_back": value("ultrafast_fallbacks")}
            window["percent"] = percent_of(window["fell_back"], window["requests"])
            window["ultrafast_percent"] = percent_of(window["ultrafast_fell_back"], window["ultrafast"])
            window["message"] = fidelity_message(window)
            windows[key] = window
        result = {"since": int(row["since"]) if windows["30d"]["requests"] else None, "windows": windows}
        self.fidelity_cache = (time.time(), result)
        return result

    def optional_speed_report(self):
        try:
            return self.speed_report() if self.speeds_ready else None
        except (OSError, ValueError, KeyError):
            return None

    def speed_report(self, force=False):
        """Output tokens per second by provider, model and the speed asked for.

        The measured rate is the only reliable sign of the speed actually delivered: OpenAI reports
        `service_tier: "default"` even for Ultrafast responses that streamed at 300+ tokens/s.

        `tps` is generation speed: output tokens over the time from first output to completion, which only
        WebSocket traces can measure. `end_to_end_tps` divides by the whole turn, queueing and prompt included,
        and covers HTTP traces too. Both are token-weighted, over turns with at least SPEED_MIN_TOKENS tokens."""
        cached_at, cached = self.speed_report_cache
        if cached is not None and not force and time.time() - cached_at < SPEED_CACHE_SECONDS:
            return cached
        columns = []
        for key, days in SPEED_WINDOWS.items():
            window = f"started_at >= now() - INTERVAL {days} DAY"
            columns += [f"countIf({window}) AS turns_{key}",
                        f"sumIf(output_tokens, {window} AND generation_ms > 0) AS gen_tokens_{key}",
                        f"sumIf(generation_ms, {window} AND generation_ms > 0) AS gen_ms_{key}",
                        f"sumIf(output_tokens, {window}) AS tokens_{key}",
                        f"sumIf(total_ms, {window}) AS total_ms_{key}",
                        f"quantileIf(0.5)(ttft_ms, {window} AND ttft_ms > 0) AS ttft_{key}"]
        rows = self.db.rows(f"""
            SELECT provider, model, requested_speed, {', '.join(columns)}
            FROM {speeds.SPEED_TABLE} FINAL
            WHERE started_at >= now() - INTERVAL {max(SPEED_WINDOWS.values())} DAY
              AND output_tokens >= {SPEED_MIN_TOKENS} AND model != ''
              AND total_ms > 0
            GROUP BY provider, model, requested_speed
            ORDER BY provider, model, requested_speed
            SETTINGS max_threads = 1, max_block_size = 4096""")
        groups = []
        for row in rows:
            group = {"provider": row["provider"], "model": row["model"], "requested": row["requested_speed"],
                     "windows": {}}
            for key in SPEED_WINDOWS:
                turns = int(row[f"turns_{key}"])
                gen_ms, total_ms = int(row[f"gen_ms_{key}"]), int(row[f"total_ms_{key}"])
                ttft = float(row[f"ttft_{key}"] or 0)
                group["windows"][key] = {
                    "turns": turns,
                    "tps": round(int(row[f"gen_tokens_{key}"]) * 1000 / gen_ms, 1) if gen_ms else None,
                    "end_to_end_tps": round(int(row[f"tokens_{key}"]) * 1000 / total_ms, 1) if total_ms else None,
                    "ttft_ms": round(ttft) if turns and math.isfinite(ttft) and ttft > 0 else None,
                }
            if group["windows"]["7d"]["turns"]:
                group["message"] = speed_message(group)
                groups.append(group)
        result = {"min_tokens": SPEED_MIN_TOKENS, "groups": groups}
        self.speed_report_cache = (time.time(), result)
        return result

    def optional_token_burn(self):
        try:
            return self.token_burn() if self.speeds_ready else None
        except (OSError, ValueError, KeyError, IndexError):
            return None

    def token_burn(self, force=False):
        """Average tokens a day over the last hour, 24 hours, 7 days and 30 days.

        Reads `turn_speeds`, which records every completed turn of both providers with its input, cached input,
        output and reasoning tokens. `first_at` is the pool's first recorded turn; windows reaching past it are
        averaged over the time since then (see `burn_window`)."""
        cached_at, cached = self.token_burn_cache
        if cached is not None and not force and time.time() - cached_at < BURN_CACHE_SECONDS:
            return cached
        columns = []
        for key, seconds in BURN_WINDOWS.items():
            window = f"started_at >= now() - INTERVAL {seconds} SECOND"
            columns += [f"countIf({window}) AS turns_{key}",
                        *(f"sumIf({kind}, {window}) AS {kind}_{key}" for kind in BURN_KINDS)]
        row = self.db.rows(f"""
            SELECT toUnixTimestamp(now()) AS now,
                   (SELECT toUnixTimestamp(min(started_at)) FROM {speeds.SPEED_TABLE}) AS first_at,
                   {', '.join(columns)}
            FROM {speeds.SPEED_TABLE} FINAL
            WHERE started_at >= now() - INTERVAL {max(BURN_WINDOWS.values())} SECOND
            SETTINGS max_threads = 1, max_block_size = 4096""")[0]
        now = int(row["now"])
        # min() over an empty table is the Unix epoch.
        first_at = int(row["first_at"] or 0) or None
        windows = {}
        for key, seconds in BURN_WINDOWS.items():
            window = burn_window(seconds, {kind: row.get(f"{kind}_{key}") for kind in BURN_KINDS},
                                 int(row[f"turns_{key}"]), first_at, now)
            window["message"] = burn_message(key, window)
            windows[key] = window
        result = {"first_at": first_at, "windows": windows}
        self.token_burn_cache = (time.time(), result)
        return result

    def optional_live_burn(self):
        try:
            return self.live_burn() if self.speeds_ready else None
        except (OSError, ValueError, KeyError, IndexError):
            return None

    def _stored_turn_keys(self, turns):
        if not turns:
            return set()
        candidates = {turn["key"] for turn in turns if "key" in turn}
        if not candidates:
            return set()
        asked_list = sorted({int(key[0]) for key in candidates})
        known = set()
        for offset in range(0, len(asked_list), 500):
            batch = asked_list[offset:offset + 500]
            sql = (f"SELECT toUnixTimestamp64Milli(started_at) AS asked_ms, input_tokens, output_tokens "
                   f"FROM {speeds.SPEED_TABLE} FINAL "
                   f"WHERE started_at >= fromUnixTimestamp64Milli({{lo:Int64}}) "
                   f"AND started_at <= fromUnixTimestamp64Milli({{hi:Int64}}) "
                   f"AND toUnixTimestamp64Milli(started_at) IN {{ms:Array(Int64)}} "
                   f"SETTINGS max_threads = 1")
            params = {"lo": batch[0], "hi": batch[-1], "ms": "[" + ",".join(map(str, batch)) + "]"}
            for row in _iter_rows(self.db, sql, params):
                key = speeds.turn_key(row["asked_ms"], row["input_tokens"], row["output_tokens"])
                if key in candidates:
                    known.add(key)
        return known

    def _dedup_open_turns(self, unpublished):
        if not unpublished:
            return []
        known = self._stored_turn_keys(unpublished)
        if not known:
            return unpublished
        return [turn for turn in unpublished if turn["key"] not in known]

    def _dedup_open_summary(self, summary):
        recent = summary.get("recent_turns") or ()
        if not recent:
            return summary
        known = self._stored_turn_keys(recent)
        if not known:
            return summary
        adjusted = {"turns": int(summary.get("turns") or 0),
                    **{kind: int(summary.get(kind) or 0) for kind in BURN_KINDS}}
        deduped = set()
        for turn in recent:
            key = turn.get("key")
            if key in known and key not in deduped:
                deduped.add(key)
                adjusted["turns"] = max(0, adjusted["turns"] - 1)
                for kind in BURN_KINDS:
                    adjusted[kind] = max(0, adjusted[kind] - int(turn.get(kind) or 0))
        return adjusted

    def live_burn(self):
        """Tokens a second over the last five minutes, from every turn that finished in them (see `live_window`).

        Aggregates `turn_speeds` in ClickHouse SQL (1 row, O(1) memory even at 1M turns/5m) and adds finished turns
        of open WebSocket sessions not yet published to ClickHouse."""
        with self.live_burn_lock:
            cached_at, cached = self.live_burn_cache
            if cached is not None and time.time() - cached_at < LIVE_BURN_CACHE_SECONDS:
                return cached
            seconds = LIVE_BURN_SECONDS
            sums_sql = ", ".join(f"sum({kind}) AS {kind}" for kind in BURN_KINDS)
            agg_rows = self.db.rows(f"""
                SELECT count() AS turns, {sums_sql}
                FROM {speeds.SPEED_TABLE} FINAL
                WHERE started_at >= now() - INTERVAL {seconds + LIVE_BURN_LONGEST_TURN} SECOND
                  AND started_at + toIntervalMillisecond(total_ms) >= now64(3) - INTERVAL {seconds} SECOND
                SETTINGS max_threads = 1""")
            stored_totals = agg_rows[0] if agg_rows else {"turns": 0, **{kind: 0 for kind in BURN_KINDS}}
            since = time.time() - seconds
            if hasattr(speeds, "open_turns_summary"):
                try:
                    summary = speeds.open_turns_summary(
                        self.logs, since, self.open_turn_files, check_stored=self._stored_turn_keys
                    )
                except TypeError:
                    summary = speeds.open_turns_summary(self.logs, since, self.open_turn_files)
                unpublished = self._dedup_open_summary(summary)
            else:
                raw_open = speeds.open_turns(self.logs, since, self.open_turn_files)
                unpublished = self._dedup_open_turns(raw_open)
            result = live_window(stored_totals, unpublished, seconds)
            self.live_burn_cache = (time.time(), result)
            return result

    def open_issues(self, snapshot):
        """What is wrong right now, worst first, in sentences a person or a bot can relay as is."""
        issues = []
        if not snapshot.get("proxy_ok"):
            issues.append({"kind": "proxy_down", "severity": "error",
                           "message": "The proxy on the hub isn't responding, so every request is failing."})
        health = self.trace_health()
        if health == "failing":
            issues.append({"kind": "traces_unavailable", "severity": "error",
                           "message": "Trace storage isn't saving traces, so request errors and fallbacks can't be reported."})
        elif health == "flaky":
            issues.append({"kind": "traces_unavailable", "severity": "warning",
                           "message": "Trace storage is failing often, so some request errors and fallbacks may go unreported."})
        if self.storage_space and self.storage_space[1] > 0:
            free, total = self.storage_space
            share = free / total
            if share < DISK_WARN_FREE:
                issues.append({"kind": "trace_storage_low", "severity": "error" if share < DISK_CRITICAL_FREE else "warning",
                               "message": f"Trace storage is {round((1 - share) * 100)}% full ({free / 2**30:.1f} GiB free). "
                                          "Traces are kept forever, so grow the disk or delete old traces before it fills."})
        everyone = snapshot.get("accounts", [])
        accounts = [account for account in everyone if account.get("enabled")]
        # Pausing every Codex or Claude account still leaves that pool unable to serve; other providers can rest.
        providers = {account["provider"] for account in accounts}
        providers |= {account["provider"] for account in everyone if account["provider"] in ("codex", "claude")}
        for provider in sorted(providers):
            members = [account for account in accounts if account["provider"] == provider]
            if not any(account.get("available") and not (account.get("drain") or {}).get("out_until")
                       for account in members):
                name = provider.title()
                message = (claude_out_message(members) if provider == "claude" and members
                           else f"{name} has every account paused, so {name} requests are failing." if not members
                           else f"{name} has no working account, so {name} requests are failing.")
                issues.append({"kind": "provider_down", "severity": "error", "provider": provider, "message": message})
        for account in accounts:
            who = f"{account['label']} ({account['provider'].title()})"
            details = {"provider": account["provider"], "account": account["label"], "account_id": account["id"]}
            if account.get("requires_sign_in"):
                issues.append({"kind": "sign_in_required", "severity": "warning", **details,
                               "message": f"{who} needs to sign in again."})
            elif not account.get("available") and account.get("status") != "Held out":  # held out on purpose
                issues.append({"kind": "account_unavailable", "severity": "warning", **details,
                               "message": f"{who} is unavailable ({account.get('status') or 'unknown'})."})
        seats = [account for account in accounts if account["provider"] == "codex" and account.get("ultrafast")]
        if seats and not any(account.get("available") for account in seats):
            names = ", ".join(account["label"] for account in seats)
            fallback = self.speed_policy()["ultrafast_fallback"]
            issues.append({"kind": "ultrafast_degraded", "severity": "warning", "provider": "codex", "account": names,
                           "fallback": fallback,
                           "message": f"Ultrafast requests are running as Fast because {names} is unavailable." if fallback
                           else f"Ultrafast requests are being rejected because {names} is unavailable."})
        slow = [account for account in seats if (account.get("ultrafast_check") or {}).get("verdict") == speed_check.NOT_DELIVERING]
        serving = [account["label"] for account in seats if account not in slow and account.get("available")]
        for account in slow:
            check = account["ultrafast_check"]
            outcome = (f"go to {' and '.join(serving)}" if serving
                       else "run as Fast" if self.speed_policy()["ultrafast_fallback"] else "are rejected")
            issues.append({"kind": "ultrafast_not_delivered", "severity": "warning", "provider": "codex",
                           "account": account["label"], "account_id": account["id"], "tok_s": check.get("tok_s"),
                           "message": f"{account['label']} isn't getting Ultrafast from OpenAI: its last check ran at "
                                      f"{check.get('tok_s', 0):.0f} tokens a second on {check.get('model')}. "
                                      f"Ultrafast requests {outcome} until a check passes."})
        codex = [account for account in accounts if account["provider"] == "codex"]
        genuine = [account["label"] for account in codex if account.get("available") and not account.get("stand_in")]
        for account in codex:
            if not account.get("stand_in"):
                continue
            who = account["label"]
            outcome = (f"The hub sends them to {' and '.join(genuine)} and tries {who} again every few hours." if genuine
                       else "No other account can take them right now, so the weaker answers are being used.")
            issues.append({"kind": "stand_in", "severity": "warning", "provider": "codex", "account": who,
                           "account_id": account["id"], "since": account["stand_in"].get("since"),
                           "message": f"OpenAI is answering {who}'s Astra and Sol requests with a weaker model. {outcome}"})
        rank = {"error": 0, "warning": 1}
        return sorted(issues, key=lambda issue: rank[issue["severity"]])

    def events(self, since=0.0, limit=100):
        """Errors, speed fallbacks and sign-in changes recorded after `since` (seconds), newest first.

        Poll with the returned cursor. Trace events use ingestion time, so long requests that finish late are
        still delivered. Ids are stable; drop any id already seen."""
        now = time.time()
        if not math.isfinite(since):
            raise ValueError("Invalid event cursor")
        since = min(now, max(float(since), now - EVENT_WINDOW))
        limit = max(1, min(int(limit), 500))
        with self.lock:
            snapshot = {"proxy_ok": self.snapshot.get("proxy_ok"),
                        "accounts": [dict(account) for account in self.snapshot.get("accounts", ())]}
        seat_labels = [account["label"] for account in snapshot["accounts"]
                       if account["provider"] == "codex" and account.get("ultrafast")]
        seats = ", ".join(seat_labels) or "the Ultrafast account"
        public = self.config.get("public_url", "").rstrip("/")
        items, cursor, traces_ok = [], since, True
        try:
            rows = list(_iter_rows(self.db, """
                SELECT trace_id, toUnixTimestamp64Milli(started_at) AS started_ms,
                       toUnixTimestamp64Milli(max(ingested_at)) AS ingested_ms, status, method, path, model, provider,
                       account, requested_tier, effective_tier, client_ip, user_agent
                FROM trace_metadata
                WHERE ingested_at > fromUnixTimestamp64Milli({since:Int64})
                  AND ((status >= 400 AND NOT (""" + NOISE_SQL + """)) OR (""" + FALLBACK_SQL + """))
                GROUP BY ALL
                ORDER BY ingested_ms DESC, trace_id DESC LIMIT {limit:UInt32}
                SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096, optimize_read_in_order = 0, read_in_order_use_buffering = 0, optimize_distinct_in_order = 0, optimize_aggregation_in_order = 0""", {"since": int(since * 1000), "limit": limit}))
        except (OSError, ValueError, KeyError):
            rows, traces_ok = [], False
        reads = [STORED_REASON_READS]
        for row in rows:
            recorded = int(row["ingested_ms"]) / 1000
            cursor = max(cursor, recorded)
            status = int(row["status"])
            label = self.labels.get(row["account"], {}).get("label", "") if row["account"] else ""
            device = self.device(row.get("client_ip", ""), row.get("user_agent", ""))
            client = " on ".join(part for part in (client_app(row.get("user_agent", "")), device["name"]) if part)
            subject = row["model"] or row["path"] or "A request"
            fallback = is_fallback(row)
            served = tier_name(row["effective_tier"])
            started_ms = int(row["started_ms"])
            base = {"id": f"trace:{row['trace_id']}", "at": started_ms / 1000, "recorded_at": recorded,
                    "provider": row["provider"], "account": label, "model": row["model"], "status": status,
                    "client": client, "fallback": fallback, "trace_id": row["trace_id"],
                    "url": f"{public}/#traces/{row['trace_id']}" if public else ""}
            where = f" on {label}" if label else ""
            source = f" ({client})" if client else ""
            if status >= 400:
                started_str = (datetime.fromtimestamp(started_ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.")
                               + f"{started_ms % 1000:03d}") if started_ms > 0 else None
                reason = self.error_reason(row["trace_id"], reads, started_at=started_str,
                                           persisted_reason=row.get("error_reason"))
            else:
                reason = ""
            floor = VERSION_FLOOR.search(reason)
            if floor:
                items.append({**base, "kind": "client_version_rejected", "severity": "error", "reason": reason,
                              "presented_version": floor.group(1), "required_version": floor.group(2),
                              "message": version_floor_message(subject, client, row.get("user_agent", ""),
                                                               floor.group(1), floor.group(2))})
            elif status >= 400:
                after = f" after falling back from Ultrafast to {served}" if fallback else ""
                said = f' The provider said: "{reason}"' if reason else ""
                items.append({**base, "kind": "request_error", "severity": "error", "reason": reason,
                              "message": f"{subject} failed with HTTP {status}{after}{where}{source}.{said}"})
            else:
                if label in seat_labels:  # where the session ended, which needn't be where this turn ran
                    where = ""
                items.append({**base, "kind": "speed_fallback", "severity": "warning",
                              "requested_speed": "Ultrafast", "served_speed": served,
                              "message": f"Ultrafast request for {subject} ran as {served}{where} because {seats} "
                                         f"couldn't take it. It still succeeded{source}."})
        try:
            for event in self.auth_history.alerts(since):
                cursor = max(cursor, event["observed_at"])
                who = f"{event['label']} ({(event['provider'] or '').title()})"
                said = (event.get("detail") or {}).get("message")
                message = {"sign_in_required": f"{who} needs to sign in again." + (f" The provider said: \"{said}\"" if said else ""),
                           "sign_in_restored": f"{who} is signed in again.",
                           "failed": f"A sign-in attempt for {who} failed."}[event["event"]]
                items.append({"id": f"auth:{event['id']}", "at": event["occurred_at"], "recorded_at": event["observed_at"],
                              "kind": event["event"], "severity": "info" if event["event"] == "sign_in_restored" else "warning",
                              "provider": event["provider"], "account": event["label"], "message": message})
        except OSError:
            pass
        items.sort(key=lambda item: item["recorded_at"], reverse=True)
        try:
            fidelity = self.request_fidelity() if traces_ok else None
        except (OSError, ValueError, KeyError):
            fidelity = None
        try:
            speed_report = self.speed_report() if traces_ok and self.speeds_ready else None
        except (OSError, ValueError, KeyError):
            speed_report = None
        return {"generated_at": now, "cursor": cursor, "traces_ok": traces_ok,
                "open_issues": self.open_issues(snapshot), "events": items[:limit], "request_fidelity": fidelity,
                "speeds": speed_report, "token_burn": self.optional_token_burn() if traces_ok else None}

    def _events_cache_key(self, since, limit, now, speed_policy):
        if not math.isfinite(since):
            raise ValueError("Invalid event cursor")
        since_val = float(since)
        since_norm = ("window",) if since_val <= now - EVENT_WINDOW else round(min(now, since_val), 3)
        limit_norm = max(1, min(int(limit), 500))
        auth_sig = self._auth_history_sig()
        health = self.trace_health(now)
        with self.lock:
            state_key = (
                getattr(self, "_snapshot_version", 0), id(self.snapshot),
                getattr(self, "last_import", None), self.ingest_ok,
                getattr(self, "deferred_oversize_traces", 0),
                getattr(self, "last_catalog_refresh", None),
                auth_sig, speed_policy["ultrafast_fallback"],
                self.storage_space, health,
            )
        return (since_norm, limit_norm, state_key)

    def peek_events_cached(self, since=0.0, limit=100):
        """Non-blocking cache lookup for `/api/events` safe to call directly on the asyncio event loop."""
        if "events" in self.__dict__:
            return None
        speed_policy = self._peek_speed_policy()
        if speed_policy is None:
            return None
        now = time.time()
        cache_key = self._events_cache_key(since, limit, now, speed_policy)
        lock = getattr(self, "_events_cache_lock", None)
        cache = getattr(self, "_events_cache", None)
        if lock is None or cache is None:
            return None
        mono = time.monotonic()
        with lock:
            cached = cache.get(cache_key)
            if cached is not None and mono < cached[0]:
                return cached[1]
        return None

    def events_cached(self, since=0.0, limit=100):
        """Short-lived pre-serialized `/api/events` cache (2s TTL, bounded LRU) for concurrent pollers."""
        now = time.time()
        cache_key = self._events_cache_key(since, limit, now, self.speed_policy())
        lock = self.__dict__.setdefault("_events_cache_lock", Lock())
        cache = self.__dict__.setdefault("_events_cache", {})
        mono = time.monotonic()
        with lock:
            cached = cache.get(cache_key)
            if cached is not None and mono < cached[0]:
                return cached[1]
        entry = CachedResponse(self.events(since, limit))
        with lock:
            cache.pop(cache_key, None)
            while len(cache) >= 16:
                cache.pop(next(iter(cache)))
            cache[cache_key] = (time.monotonic() + EVENTS_CACHE_SECONDS, entry)
        return entry


_STATIC_ASSET_LOCK = Lock()
_STATIC_ASSET_CACHE = {}  # filename -> ((ino, mtime_ns, size), CachedResponse)
_STATIC_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_HEALTH_OK_RESPONSE = CachedResponse({"ok": True})
_T3_UNAUTH_RESPONSE = CachedResponse({"error": "Present the usage-source key at the hub's public URL."})
_INVALID_CLIENT_KEY_RESPONSE = CachedResponse({"error": "Invalid client key."})
_INVALID_VERSION_RESPONSE = CachedResponse({"error": "Invalid client version."})
_INVALID_EVENTS_RESPONSE = CachedResponse({"error": "Expected a numeric event cursor and an integer limit."})
_FORBIDDEN_RESPONSE = CachedResponse({"error": "Open PoolPilot from an authorized Tailscale device."})
_STREAM_SENTINEL = object()
_STREAM_FLUSH_BYTES = 32768


def _accepts_gzip_header(header):
    if not header or "gzip" not in header.lower():
        return False
    for part in header.lower().split(","):
        token, *params = [item.strip() for item in part.split(";")]
        if token in ("gzip", "x-gzip"):
            for param in params:
                if param.startswith("q="):
                    try:
                        if float(param[2:]) <= 0:
                            return False
                    except ValueError:
                        pass
            return True
    return False


def _peek_static_asset(name):
    path = WEB / name
    try:
        st = os.stat(path)
    except OSError:
        return None
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _STATIC_ASSET_LOCK:
        cached = _STATIC_ASSET_CACHE.get(name)
        if cached is not None and cached[0] == sig:
            return cached[1]
    return None


def _cached_static_asset(name):
    path = WEB / name
    st = os.stat(path)
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _STATIC_ASSET_LOCK:
        cached = _STATIC_ASSET_CACHE.get(name)
        if cached is not None and cached[0] == sig:
            return cached[1]
    entry = CachedResponse(path.read_bytes())
    with _STATIC_ASSET_LOCK:
        _STATIC_ASSET_CACHE[name] = (sig, entry)
    return entry


def _default_max_connections():
    """Derive connection headroom dynamically from RLIMIT_NOFILE instead of a fixed 4,096 ceiling."""
    try:
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft > 0 and soft != resource.RLIM_INFINITY:
            if soft > 128:
                return max(64, min(soft - 128, int(soft * 0.75)))
            return max(16, soft // 2)
    except (OSError, ValueError, AttributeError):
        pass
    return HTTP_MAX_CONNECTIONS


def _status_line(status):
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = ""
    return f"HTTP/1.1 {status} {phrase}\r\n".encode("ascii")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PoolPilot"
    app: Dashboard

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        if hasattr(self.connection, "settimeout"):
            self.connection.settimeout(HTTP_REQUEST_TIMEOUT)

    def accepts_gzip(self):
        headers = getattr(self, "headers", None)
        return _accepts_gzip_header(headers.get("Accept-Encoding", "") if headers else "")

    def handle_one_request(self):
        """Alert calls are logged with caller, status, duration and what was handed off, so a bot reporting
        "fetch failed" can be checked against whether its request ever reached the hub."""
        started = time.monotonic()
        self.path, self.command = "", None
        self.sent_status, self.handed_off, self.failure = None, None, None
        super().handle_one_request()
        path = urlsplit(getattr(self, "path", "") or "").path
        if self.command and path.startswith("/api/alerts"):
            headers = getattr(self, "headers", None) or {}
            record = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": "alerts_api", "method": self.command,
                      "path": path, "status": self.sent_status, "ms": round((time.monotonic() - started) * 1000),
                      "caller": headers.get("Tailscale-User-Login") or ("events key" if headers.get("Authorization") else None),
                      "handed_off": self.handed_off, "error": self.failure}
            print(json.dumps({key: value for key, value in record.items() if value is not None}), file=sys.stderr, flush=True)

    def _send_security_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")

    def respond(self, status, payload, content_type="application/json; charset=utf-8"):
        self.sent_status = status
        is_json = content_type.startswith("application/json")
        want_gzip = is_json and self.accepts_gzip()
        gzipped = False
        if hasattr(payload, "bytes_for"):
            data, gzipped = payload.bytes_for(want_gzip)
        else:
            data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if want_gzip:
                data = gzip.compress(data, compresslevel=5)
                gzipped = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if is_json:
                self.send_header("Vary", "Accept-Encoding")
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self._send_security_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError) as error:
            self.failure = f"client hung up before the reply: {type(error).__name__}"
            self.close_connection = True

    def respond_trace_stream(self, meta, chunks_iter):
        """Stream `/api/traces/<id>` JSON directly to `wfile` in <=64 KiB escaped UTF-8 chunks without full-body decode."""
        it = iter(chunks_iter)
        first = next(it, None)
        self.sent_status = 200
        use_gzip = self.accepts_gzip()
        use_chunked = getattr(self, "request_version", "HTTP/1.1") >= "HTTP/1.1"
        compressor = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if use_gzip else None
        headers_sent = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            if use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self._send_security_headers()
            self.end_headers()
            headers_sent = True
            if self.command == "HEAD":
                return

            def write_frame(data):
                if not data:
                    return
                if use_chunked:
                    self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                else:
                    self.wfile.write(data)

            def emit(raw_bytes):
                if not raw_bytes:
                    return
                if compressor is not None:
                    write_frame(compressor.compress(raw_bytes))
                else:
                    write_frame(raw_bytes)

            clean_meta = {k: v for k, v in meta.items() if k != "trace"}
            prefix = json.dumps(clean_meta, ensure_ascii=False).encode("utf-8")
            emit(prefix[:-1] + b',"trace":"' if len(prefix) > 2 else b'{"trace":"')

            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

            def stream_chunk(raw_chunk):
                if not raw_chunk:
                    return
                view = memoryview(raw_chunk)
                for offset in range(0, len(view), TRACE_STREAM_SLICE_BYTES):
                    text = decoder.decode(view[offset:offset + TRACE_STREAM_SLICE_BYTES], final=False)
                    if text:
                        emit(json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8"))

            if first is not None:
                stream_chunk(first)
                for chunk in it:
                    stream_chunk(chunk)
            tail = decoder.decode(b"", final=True)
            if tail:
                emit(json.dumps(tail, ensure_ascii=False)[1:-1].encode("utf-8"))
            emit(b'"}')
            if compressor is not None:
                write_frame(compressor.flush())
            if use_chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError) as error:
            self.failure = f"client hung up before the reply: {type(error).__name__}"
            self.close_connection = True
        except Exception:
            if headers_sent:
                self.close_connection = True
                return
            raise

    def respond_json_envelope_stream(self, prefix_bytes, items_iter, suffix_bytes_or_fn):
        """Stream a JSON array (or object wrapping an array) row-by-row over chunked HTTP in O(1) RAM."""
        it = iter(items_iter)
        first = next(it, _STREAM_SENTINEL)
        self.sent_status = 200
        use_gzip = self.accepts_gzip()
        use_chunked = getattr(self, "request_version", "HTTP/1.1") >= "HTTP/1.1"
        compressor = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if use_gzip else None
        headers_sent = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", _JSON_CONTENT_TYPE)
            self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            if use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self._send_security_headers()
            self.end_headers()
            headers_sent = True
            if self.command == "HEAD":
                return

            buf = bytearray()

            def write_frame(data):
                if not data:
                    return
                if use_chunked:
                    self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                else:
                    self.wfile.write(data)

            def flush_buf():
                if not buf:
                    return
                raw = bytes(buf)
                buf.clear()
                if compressor is not None:
                    write_frame(compressor.compress(raw))
                else:
                    write_frame(raw)

            def emit(raw_bytes):
                if not raw_bytes:
                    return
                buf.extend(raw_bytes)
                if len(buf) >= _STREAM_FLUSH_BYTES:
                    flush_buf()

            emit(prefix_bytes)
            if first is not _STREAM_SENTINEL:
                emit(json.dumps(first, ensure_ascii=False).encode("utf-8"))
                for item in it:
                    emit(b",")
                    emit(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            suffix = suffix_bytes_or_fn() if callable(suffix_bytes_or_fn) else suffix_bytes_or_fn
            emit(suffix)
            flush_buf()
            if compressor is not None:
                write_frame(compressor.flush())
            if use_chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError) as error:
            self.failure = f"client hung up before the reply: {type(error).__name__}"
            self.close_connection = True
        except Exception:
            if headers_sent:
                self.close_connection = True
                return
            raise

    def send_error(self, code, message=None, explain=None):
        messages = {400: "Malformed HTTP request.", 404: "Not found.", 501: "This HTTP method is not supported."}
        self.respond(code, {"error": messages.get(code, "The request could not be processed.")})

    def read_body(self, require_content_type=True):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ReauthError(400, "Expected a valid Content-Length header.")
        if not 0 <= length <= 16384:
            raise ReauthError(413, "The request body must be no larger than 16 KB.")
        if require_content_type and self.headers.get_content_type() != "application/json":
            raise ReauthError(415, "Expected a JSON request with Content-Type application/json.")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, UnicodeDecodeError):
            raise ReauthError(400, "Expected valid JSON in the request body.")
        if not isinstance(body, dict):
            raise ReauthError(400, "Expected a JSON object in the request body.")
        return body

    def allowed(self):
        login = self.headers.get("Tailscale-User-Login", "").casefold()
        identities = self.app.config["allowed_tailscale_users"]
        host = self.headers.get("Host", "").casefold()
        return (self.client_address[0] == "127.0.0.1"
                and host == urlsplit(self.app.config["public_url"]).netloc.casefold()
                and login in {identity.casefold() for identity in identities})

    def events_key_ok(self):
        """Read-only event feed for bots and MCP servers that can't present a Tailscale user identity."""
        key_file = self.app.config.get("events_key_file")
        if not key_file or self.client_address[0] != "127.0.0.1":
            return False
        expected = usage_source._cached_bearer(key_file)
        supplied = self.headers.get("Authorization", "")
        return bool(expected) and hmac.compare_digest(supplied.encode(), expected)

    def usage_source(self, url):
        """T3 Code's usage page reads the pool here; see usage_source.py."""
        if not usage_source.key_ok(self.app.config, self.client_address[0], self.headers.get("Authorization", "")):
            self.respond(401, {"error": "Present the usage-source key at the hub's public URL."})
            return
        try:
            self.respond(*usage_source.handle_cached(self.app, self.command, url.path,
                                                     lambda: self.read_body(require_content_type=False), url.query))
        except ReauthError as error:
            self.respond(error.status, {"error": str(error)})
        except (OSError, KeyError, ValueError):
            self.respond(503, {"error": "Account usage is temporarily unavailable."})

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path.startswith("/t3/"):
            self.usage_source(path)
            return
        if path.path == "/health" and self.client_address[0] == "127.0.0.1":
            self.respond(200, _HEALTH_OK_RESPONSE)
            return
        if path.path == "/codex/models":
            auth = self.headers.get("Authorization", "")
            expected = f"Bearer {self.app.proxy.client_key}"
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                self.respond(401, {"error": "Invalid client key."})
                return
            try:
                version = parse_qs(path.query).get("client_version", [CODEX_CLIENT_VERSION])[0]
                getter = getattr(self.app, "codex_catalog_cached", None) or self.app.codex_catalog
                self.respond(200, getter(version))
            except ValueError:
                self.respond(400, {"error": "Invalid client version."})
            except (OSError, KeyError):
                self.respond(503, {"error": "Model catalog is temporarily unavailable."})
            return
        if path.path == "/api/alerts" and (self.allowed() or self.events_key_ok()):
            try:
                alerts = self.app.alerts
                if hasattr(alerts, "iter_pending"):
                    unacked = alerts.unacknowledged_count()
                    suffix = f'],"unacknowledged":{int(unacked)}}}'.encode("utf-8")
                    pending_it = alerts.iter_pending()
                    if hasattr(pending_it, "__enter__"):
                        with pending_it as it:
                            self.respond_json_envelope_stream(b'{"alerts":[', it, suffix)
                    else:
                        self.respond_json_envelope_stream(b'{"alerts":[', pending_it, suffix)
                else:
                    try:
                        rows = alerts.pending(limit=None)
                    except TypeError:
                        rows = alerts.pending()
                    unacked = alerts.unacknowledged_count()
                    self.respond_json_envelope_stream(
                        b'{"alerts":[', iter(rows),
                        f'],"unacknowledged":{int(unacked)}}}'.encode("utf-8"),
                    )
            except OSError:
                self.respond(503, {"error": "Alerts are temporarily unavailable."})
            return
        if path.path == "/api/events" and (self.allowed() or self.events_key_ok()):
            try:
                query = parse_qs(path.query)
                since = float(query.get("since", ["0"])[0])
                limit = int(query.get("limit", ["100"])[0])
                getter = getattr(self.app, "events_cached", None) or self.app.events
                self.respond(200, getter(since, limit))
            except ValueError:
                self.respond(400, {"error": "Expected a numeric event cursor and an integer limit."})
            except (OSError, KeyError, IndexError):
                self.respond(503, {"error": "The event feed is temporarily unavailable."})
            return
        if not self.allowed():
            self.respond(403, {"error": "Open PoolPilot from an authorized Tailscale device."})
            return
        try:
            if path.path in _STATIC_ASSETS:
                name, content_type = _STATIC_ASSETS[path.path]
                self.respond(200, _cached_static_asset(name), content_type + "; charset=utf-8")
            elif path.path == "/api/status":
                getter = getattr(self.app, "status_cached", None) or self.app.status
                self.respond(200, getter())
            elif path.path == '/api/auth/history':
                query = parse_qs(path.query)
                account = query.get('account', [''])[0]
                before = query.get('before', ['0'])[0]
                if (account and not re.fullmatch(r'[0-9a-f]{24}', account)) or not re.fullmatch(r'\d{1,18}', before):
                    raise ValueError('Invalid history filter')
                self.respond(200, self.app.auth_history.events(account, int(before)))
            elif path.path == "/api/stats":
                self.respond(200, {**self.app.stats(), "request_fidelity": self.app.request_fidelity(),
                                   "speeds": self.app.optional_speed_report(),
                                   "token_burn": self.app.optional_token_burn(),
                                   "live_burn": self.app.optional_live_burn()})
            elif path.path == "/api/routing":
                getter = getattr(self.app, "routing_cached", None) or self.app.routing
                self.respond(200, getter(parse_qs(path.query).get("window", ["1h"])[0]))
            elif re.fullmatch(r'/api/reauth/[A-Za-z0-9_-]{43}', path.path):
                self.respond(200, self.app.reauth.status(path.path.rsplit('/', 1)[1], self.headers.get('Tailscale-User-Login', '').casefold()))
            elif path.path == "/api/traces":
                query = parse_qs(path.query, keep_blank_values=True)
                if hasattr(self.app, "iter_trace_list") and "trace_list" not in self.app.__dict__:
                    self.respond_json_envelope_stream(b"[", self.app.iter_trace_list(query), b"]")
                else:
                    self.respond(200, self.app.trace_list(query))
            elif path.path.startswith("/api/traces/"):
                identifier = path.path.removeprefix("/api/traces/")
                if hasattr(self.app, "trace_meta") and "trace" not in self.app.__dict__:
                    meta, started_at = self.app.trace_meta(identifier)
                    if meta is None:
                        self.respond(404, {"error": "Trace not found."})
                    else:
                        self.respond_trace_stream(meta, self.app._iter_trace_body_chunks(identifier, started_at))
                else:
                    trace = self.app.trace(identifier)
                    self.respond(200 if trace else 404, trace or {"error": "Trace not found."})
            else:
                self.respond(404, {"error": "Not found."})
        except ReauthError as error:
            self.respond(error.status, {'error': str(error)})
        except ValueError as error:
            messages = {"Invalid history filter": "Invalid sign-in history account or cursor.",
                        "invalid cursor": "Invalid trace cursor. Refresh the trace list.",
                        "invalid limit": "Invalid trace limit.",
                        "invalid trace": "Invalid trace identifier."}
            self.respond(400, {"error": messages.get(str(error), "Invalid request parameters.")})
        except (OSError, KeyError, IndexError):
            resource = {"/api/status": "Hub status", "/api/stats": "Hub statistics", "/api/routing": "Traffic data",
                        "/api/auth/history": "Sign-in history"}.get(path.path, "Dashboard data")
            self.respond(503, {"error": f"{resource} is temporarily unavailable. Try again shortly."})

    def respond_alerts_claim(self):
        alerts = self.app.alerts
        if hasattr(alerts, "claim_stream"):
            with alerts.claim_stream() as stream:
                handed = []
                overflow = 0

                def tracked():
                    nonlocal overflow
                    for alert in stream:
                        if len(handed) < 4096:
                            handed.append(f"{alert['id']}:{alert['reason']}")
                        else:
                            overflow += 1
                        yield alert

                prefix = f'{{"generated_at":{json.dumps(stream.generated_at)},"alerts":['.encode("utf-8")
                self.respond_json_envelope_stream(
                    prefix,
                    tracked(),
                    lambda: f'],"unacknowledged":{int(stream.unacknowledged)}}}'.encode("utf-8"),
                )
                if overflow:
                    handed.append(f"...+{overflow} more")
                self.handed_off = handed
            return
        try:
            result = alerts.claim(limit=None)
        except TypeError:
            result = alerts.claim()
        self.handed_off = [f"{alert['id']}:{alert['reason']}" for alert in result["alerts"]]
        self.respond(200, result)

    def alert_action(self, body):
        if self.path == "/api/alerts/claim":
            try:
                result = self.app.alerts.claim(limit=None)
            except TypeError:
                result = self.app.alerts.claim()
            self.handed_off = [f"{alert['id']}:{alert['reason']}" for alert in result["alerts"]]
            return result
        if self.path == "/api/alerts/ack":
            ids = body.get("ids")
            if body.get("all") is not True and not (isinstance(ids, list) and ids):
                raise ValueError("ids or all required")
            return self.app.alerts.acknowledge(ids, body.get("all") is True)
        return None

    def do_POST(self):
        if urlsplit(self.path).path.startswith("/t3/"):
            self.usage_source(urlsplit(self.path))
            return
        if self.path in ("/api/alerts/claim", "/api/alerts/ack") and self.events_key_ok():
            try:
                body = self.read_body(require_content_type=False)
                if self.path == "/api/alerts/claim":
                    self.respond_alerts_claim()
                else:
                    self.respond(200, self.alert_action(body))
            except ReauthError as error:
                self.respond(error.status, {"error": str(error)})
            except ValueError:
                self.respond(400, {"error": "Provide alert ids or set all to true."})
            except OSError:
                self.respond(503, {"error": "Alerts are temporarily unavailable."})
            return
        if not self.allowed():
            self.respond(403, {"error": "Open PoolPilot from an authorized Tailscale device."})
            return
        if self.headers.get("Origin") != self.app.config["public_url"]:
            self.respond(403, {"error": "Open the dashboard at its configured public URL before making changes."})
            return
        try:
            body = self.read_body()
            if self.path == "/api/refresh":
                self.respond(202, {"queued": True, "settle": self.app.signed_in()})
                return
            if self.path == '/api/models':
                provider = body.get('provider')
                if not isinstance(provider, str):
                    raise ValueError('Invalid provider')
                with self.app.lock:
                    inventory = list(self.app.snapshot['models'].get(provider, []))
                result = self.app.policy.update(provider, body.get('id'), body.get('enabled'), body.get('revision'), inventory)
                self.app.refresh.set()
                self.respond(200, result)
                return
            if self.path == "/api/alerts/claim":
                self.respond_alerts_claim()
                return
            if self.path == "/api/alerts/ack":
                self.respond(200, self.alert_action(body))
                return
            if self.path == "/api/speed-policy":
                if not self.app.speed_policy()["editable"]:
                    self.respond(409, {"error": "Set tier_policy_path in the hub config to change this."})
                    return
                self.respond(200, self.app.set_ultrafast_fallback(body.get("ultrafast_fallback")))
                return
            if self.path == "/api/ultrafast-check":
                self.app.ultrafast_check_now.set()
                self.respond(202, {"queued": True})
                return
            if self.path == "/api/display":
                self.respond(200, self.app.set_display(body.get("show_fable")))
                return
            match = re.fullmatch(r"/api/accounts/([0-9a-f]{24})/reserve", self.path)
            if match:
                self.respond(200, self.app.reserve(match[1], body.get("reserve")))
                return
            match = re.fullmatch(r"/api/accounts/([0-9a-f]{24})/pause", self.path)
            if match:
                self.respond(200, self.app.pause(match[1], body.get("paused")))
                return
            match = re.fullmatch(r"/api/accounts/([0-9a-f]{24})/reset", self.path)
            if match:
                self.respond(200, self.app.use_reset(match[1], body.get("kind")))
                return
            owner = self.headers.get('Tailscale-User-Login', '').casefold()
            if self.path == '/api/accounts/add':
                self.respond(200, self.app.reauth.create(body.get('provider'), body.get('label'), owner, body.get('source', 'web')))
                return
            match = re.fullmatch(r'/api/accounts/([0-9a-f]{24})/reauth', self.path)
            if match:
                self.respond(200, self.app.reauth.start(match[1], owner, source=body.get('source', 'web')))
                return
            match = re.fullmatch(r'/api/reauth/([A-Za-z0-9_-]{43})/(callback|cancel|attach|detach)', self.path)
            if match:
                if match[2] == 'callback':
                    result = self.app.reauth.callback(match[1], owner, body.get('redirect_url'))
                elif match[2] == 'attach':
                    result = self.app.reauth.attach(match[1], owner)
                elif match[2] == 'detach':
                    result = self.app.reauth.detach(match[1], owner, body.get('reason'))
                else:
                    result = self.app.reauth.cancel(match[1], owner)
                self.respond(200, result)
                return
            self.respond(404, {"error": "Not found."})
        except ReauthError as error:
            self.respond(error.status, {'error': str(error)})
        except ValueError as error:
            messages = {"reserve must be boolean": "The reserve setting must be true or false.",
                        "paused must be boolean": "The paused setting must be true or false.",
                        "invalid fallback setting": "The Ultrafast fallback setting must be true or false.",
                        "show_fable must be boolean": "The Fable limit setting must be true or false.",
                        "kind must be standard or fable": "The reset kind must be standard or fable.",
                        "no policy file configured": "Configure a tier policy file before changing fallback settings.",
                        "no Ultrafast credential in the policy": "Configure an Ultrafast account in the tier policy first.",
                        "Invalid provider": "Provide a model provider.", "ids or all required": "Provide alert ids or set all to true."}
            self.respond(400, {"error": messages.get(str(error), "Invalid action parameters.")})
        except AttributeError:  # a field of the wrong JSON type, e.g. a number where text is expected
            self.respond(400, {"error": "Invalid action parameters."})
        except KeyError:
            self.respond(404, {"error": "Account not found."})
        except OSError:
            self.respond(503, {"error": "The proxy could not apply this action."})


async def _async_write_and_drain(writer, data):
    writer.write(data)
    await writer.drain()


class _AsyncWFile:
    """Backpressured binary writer bridging a worker thread's Handler.wfile to an asyncio StreamWriter."""
    __slots__ = ("_loop", "_writer", "_timeout")

    def __init__(self, loop, writer, timeout):
        self._loop = loop
        self._writer = writer
        self._timeout = timeout

    def write(self, data):
        if not data:
            return 0
        if isinstance(data, memoryview):
            data = data.tobytes()
        fut = asyncio.run_coroutine_threadsafe(_async_write_and_drain(self._writer, data), self._loop)
        try:
            fut.result(timeout=self._timeout)
        except (ConnectionError, RuntimeError, OSError, FutureCancelledError) as error:
            raise BrokenPipeError("client disconnected") from error
        except (TimeoutError, FutureTimeoutError) as error:
            raise BrokenPipeError("client write timed out") from error
        return len(data)

    def flush(self):
        pass


class BoundedHTTPServer:
    """Asyncio-backed keep-alive HTTP server with an event-loop fast path and isolated worker pools.

    Auth checks and pre-serialized `CachedResponse`/`CachedPayload` hits (`/health`, `/api/status`,
    `/codex/models`, `/api/events`, `/api/routing`, `/t3/*`, static web assets) are served directly
    on the asyncio event loop with zero thread-pool hops. Cold cache misses, queries, and mutations
    run on `_pool`, while heavy `/api/traces*` streaming runs on an isolated `_stream_pool` so slow
    trace downloads can never starve interactive or control endpoints."""

    def __init__(self, server_address, RequestHandlerClass, *,
                 max_workers=HTTP_MAX_WORKERS, stream_workers=None, max_connections=None,
                 idle_timeout=HTTP_IDLE_TIMEOUT, request_timeout=HTTP_REQUEST_TIMEOUT):
        self.RequestHandlerClass = RequestHandlerClass
        self.max_workers = max(1, int(max_workers))
        self.stream_workers = (
            max(1, int(stream_workers)) if stream_workers is not None
            else max(1, min(self.max_workers, HTTP_MAX_STREAM_WORKERS))
        )
        self.max_connections = (
            max(1, int(max_connections)) if max_connections is not None
            else _default_max_connections()
        )
        self.idle_timeout = float(idle_timeout)
        self.request_timeout = float(request_timeout)

        host, port = server_address
        family = socket.AF_INET6 if ":" in str(host) else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            sock.listen(min(1024, self.max_connections))
            sock.setblocking(False)
        except Exception:
            sock.close()
            raise
        self._sock = sock
        self.server_address = sock.getsockname()[:2]
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])

        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="hub-http")
        self._stream_pool = ThreadPoolExecutor(max_workers=self.stream_workers, thread_name_prefix="hub-stream")
        self._state_lock = Lock()
        self._loop = None
        self._stop_event = None
        self._shutdown_requested = False
        self._stopped = Event()
        self._active_connections = 0
        self._client_tasks = set()
        self._closed = False
        self._fast_hits = 0
        self._pool_dispatches = 0
        self._stream_dispatches = 0
        self._date_cache = (-1, b"")
        self._can_fast_path = (
            isinstance(RequestHandlerClass, type)
            and issubclass(RequestHandlerClass, Handler)
            and RequestHandlerClass.do_GET is Handler.do_GET
            and RequestHandlerClass.do_POST is Handler.do_POST
            and RequestHandlerClass.handle_one_request is Handler.handle_one_request
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.server_close()

    def _date_header_bytes(self):
        sec = int(time.time())
        cached_sec, cached_val = self._date_cache
        if sec != cached_sec:
            cached_val = f"Date: {formatdate(sec, usegmt=True)}\r\n".encode("ascii")
            self._date_cache = (sec, cached_val)
        return cached_val

    @staticmethod
    def _parse_fast_request(request_line, header_lines):
        parts = request_line.rstrip(b"\r\n").split()
        if len(parts) != 3:
            return None
        method_b, target_b, version_b = parts
        if version_b not in (b"HTTP/1.1", b"HTTP/1.0"):
            return None
        try:
            method = method_b.decode("ascii")
            target = target_b.decode("iso-8859-1")
        except UnicodeDecodeError:
            return None
        headers = {}
        for raw_line in header_lines:
            if not raw_line or raw_line[0] in (32, 9):  # obsolete folded header -> sync parser
                return None
            colon = raw_line.find(b":")
            if colon <= 0:
                return None
            name = raw_line[:colon].strip().decode("iso-8859-1").lower()
            value = raw_line[colon + 1:].strip().decode("iso-8859-1")
            if name in headers:
                headers[name] = headers[name] + ", " + value
            else:
                headers[name] = value
        if "transfer-encoding" in headers:
            return None
        conn_tokens = {tok.strip().lower() for tok in headers.get("connection", "").split(",") if tok.strip()}
        if version_b == b"HTTP/1.1":
            close_conn = "close" in conn_tokens
        else:
            close_conn = "keep-alive" not in conn_tokens
        return method, target, headers, close_conn

    @staticmethod
    def _fast_allowed(app, client_ip, headers):
        cfg = getattr(app, "config", None)
        if not isinstance(cfg, dict):
            return None
        public_url = cfg.get("public_url")
        identities = cfg.get("allowed_tailscale_users")
        if public_url is None or identities is None:
            return None
        login = headers.get("tailscale-user-login", "").casefold()
        host = headers.get("host", "").casefold()
        return (
            client_ip == "127.0.0.1"
            and host == urlsplit(public_url).netloc.casefold()
            and login in {identity.casefold() for identity in identities}
        )

    @staticmethod
    def _fast_events_key_ok(app, client_ip, headers):
        cfg = getattr(app, "config", None)
        if not isinstance(cfg, dict):
            return False
        key_file = cfg.get("events_key_file")
        if not key_file or client_ip != "127.0.0.1":
            return False
        expected = usage_source._cached_bearer(key_file)
        supplied = headers.get("authorization", "")
        return bool(expected) and hmac.compare_digest(supplied.encode(), expected)

    def _try_fast_path(self, method, target, headers, body_bytes, client_ip):
        app = getattr(self.RequestHandlerClass, "app", None)
        if app is None:
            return None
        url = urlsplit(target)
        path = url.path
        if path.startswith("/api/alerts"):
            return None
        if path.startswith("/t3/"):
            if method not in ("GET", "POST"):
                return None
            cfg = getattr(app, "config", None)
            if not isinstance(cfg, dict):
                return None
            if not usage_source.key_ok(cfg, client_ip, headers.get("authorization", "")):
                return 401, _T3_UNAUTH_RESPONSE, _JSON_CONTENT_TYPE
            if method == "GET":
                try:
                    status, payload = usage_source.handle_cached(app, "GET", path, lambda: {}, url.query)
                    return status, payload, _JSON_CONTENT_TYPE
                except Exception:
                    return None
            try:
                body = json.loads(body_bytes or b"{}")
            except (ValueError, UnicodeDecodeError):
                return None
            if not isinstance(body, dict):
                return None
            if path == usage_source.PREFIX + "reset-quota":
                return 200, usage_source._RESET_OK_PAYLOAD, _JSON_CONTENT_TYPE
            if path == usage_source.PREFIX + "api-call":
                if str(body.get("method") or "GET").upper() == "GET":
                    try:
                        status, payload = usage_source.handle_cached(app, "POST", path, lambda: body, url.query)
                        return status, payload, _JSON_CONTENT_TYPE
                    except Exception:
                        return None
            return None
        if method != "GET":
            return None
        if path == "/health" and client_ip == "127.0.0.1":
            return 200, _HEALTH_OK_RESPONSE, _JSON_CONTENT_TYPE
        if path == "/codex/models":
            proxy = getattr(app, "proxy", None)
            client_key = getattr(proxy, "client_key", None)
            if client_key is None:
                return None
            auth = headers.get("authorization", "")
            expected = f"Bearer {client_key}"
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                return 401, _INVALID_CLIENT_KEY_RESPONSE, _JSON_CONTENT_TYPE
            version = parse_qs(url.query).get("client_version", [CODEX_CLIENT_VERSION])[0]
            if not re.fullmatch(r"\d{1,3}\.\d{1,4}\.\d{1,4}", version):
                return 400, _INVALID_VERSION_RESPONSE, _JSON_CONTENT_TYPE
            peek = getattr(app, "peek_codex_catalog_cached", None)
            if peek is None:
                return None
            try:
                entry = peek(version)
            except Exception:
                return None
            if entry is not None:
                return 200, entry, _JSON_CONTENT_TYPE
            return None
        if path == "/api/events":
            allowed = self._fast_allowed(app, client_ip, headers)
            if allowed is None:
                return None
            if not (allowed or self._fast_events_key_ok(app, client_ip, headers)):
                return 403, _FORBIDDEN_RESPONSE, _JSON_CONTENT_TYPE
            try:
                query = parse_qs(url.query)
                since = float(query.get("since", ["0"])[0])
                limit = int(query.get("limit", ["100"])[0])
            except ValueError:
                return 400, _INVALID_EVENTS_RESPONSE, _JSON_CONTENT_TYPE
            peek = getattr(app, "peek_events_cached", None)
            if peek is None:
                return None
            try:
                entry = peek(since, limit)
            except ValueError:
                return 400, _INVALID_EVENTS_RESPONSE, _JSON_CONTENT_TYPE
            except Exception:
                return None
            if entry is not None:
                return 200, entry, _JSON_CONTENT_TYPE
            return None
        allowed = self._fast_allowed(app, client_ip, headers)
        if allowed is None:
            return None
        if not allowed:
            return 403, _FORBIDDEN_RESPONSE, _JSON_CONTENT_TYPE
        if path in _STATIC_ASSETS:
            name, content_type = _STATIC_ASSETS[path]
            entry = _peek_static_asset(name)
            if entry is not None:
                return 200, entry, content_type + "; charset=utf-8"
            return None
        if path == "/api/status":
            peek = getattr(app, "peek_status_cached", None)
            if peek is not None:
                try:
                    entry = peek()
                except Exception:
                    return None
                if entry is not None:
                    return 200, entry, _JSON_CONTENT_TYPE
            return None
        if path == "/api/routing":
            peek = getattr(app, "peek_routing_cached", None)
            if peek is not None:
                try:
                    entry = peek(parse_qs(url.query).get("window", ["1h"])[0])
                except Exception:
                    return None
                if entry is not None:
                    return 200, entry, _JSON_CONTENT_TYPE
            return None
        return None

    async def _write_fast_response(self, writer, status, payload, content_type, accept_encoding, close_conn):
        is_json = content_type.startswith("application/json")
        want_gzip = is_json and _accepts_gzip_header(accept_encoding)
        gzipped = False
        if hasattr(payload, "bytes_for"):
            data, gzipped = payload.bytes_for(want_gzip)
        else:
            data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if want_gzip:
                data = gzip.compress(data, compresslevel=5)
                gzipped = True
        head = [
            _status_line(status),
            b"Server: PoolPilot\r\n",
            self._date_header_bytes(),
            f"Content-Type: {content_type}\r\n".encode("ascii"),
        ]
        if is_json:
            head.append(b"Vary: Accept-Encoding\r\n")
        if gzipped:
            head.append(b"Content-Encoding: gzip\r\n")
        head.append(f"Content-Length: {len(data)}\r\n".encode("ascii"))
        head.append(_SECURITY_HEADERS_BYTES)
        if close_conn:
            head.append(b"Connection: close\r\n")
        head.append(b"\r\n")
        writer.write(b"".join(head))
        if data:
            writer.write(data)
        await asyncio.wait_for(writer.drain(), timeout=self.request_timeout)

    @staticmethod
    def _is_stream_route(request_line):
        parts = request_line.split(None, 2)
        if len(parts) < 2 or parts[0] not in (b"GET", b"HEAD"):
            return False
        raw_path = parts[1].split(b"?", 1)[0]
        return raw_path == b"/api/traces" or raw_path.startswith(b"/api/traces/")

    def _dispatch_sync(self, raw_request, client_address, loop, writer):
        handler = object.__new__(self.RequestHandlerClass)
        handler.request = None
        handler.connection = None
        handler.client_address = client_address
        handler.server = self
        handler.rfile = io.BytesIO(raw_request)
        handler.wfile = _AsyncWFile(loop, writer, self.request_timeout)
        handler.close_connection = True
        handler.handle_one_request()
        return bool(handler.close_connection)

    async def _handle_client(self, reader, writer):
        if self._active_connections >= self.max_connections:
            try:
                # Drain any already-sent request bytes so close() emits a clean FIN instead of TCP RST.
                try:
                    await asyncio.wait_for(reader.read(8192), timeout=0.05)
                except (asyncio.TimeoutError, ConnectionError, OSError):
                    pass
                writer.write(_OVERLOADED_RESPONSE)
                await asyncio.wait_for(writer.drain(), timeout=1.0)
                if writer.can_write_eof():
                    writer.write_eof()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return
        self._active_connections += 1
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        peer = writer.get_extra_info("peername") or ("127.0.0.1", 0)
        client_address = (peer[0], peer[1]) if isinstance(peer, tuple) and len(peer) >= 2 else ("127.0.0.1", 0)
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    request_line = await asyncio.wait_for(reader.readline(), timeout=self.idle_timeout)
                except ValueError:
                    writer.write(b"HTTP/1.1 414 Request-URI Too Long\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    break
                except (asyncio.TimeoutError, ConnectionError, OSError):
                    break
                if not request_line:
                    break
                if len(request_line) > 8192:
                    writer.write(b"HTTP/1.1 414 Request-URI Too Long\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    break
                header_buf = bytearray(request_line)
                header_lines = []
                header_count = 0
                content_length = 0
                bad_length = False
                expect_continue = False
                headers_ok = True
                while True:
                    try:
                        line = await asyncio.wait_for(reader.readline(), timeout=self.request_timeout)
                    except ValueError:
                        writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        await writer.drain()
                        headers_ok = False
                        break
                    except (asyncio.TimeoutError, ConnectionError, OSError):
                        headers_ok = False
                        break
                    if not line:
                        headers_ok = False
                        break
                    header_buf.extend(line)
                    if line in (b"\r\n", b"\n"):
                        break
                    header_lines.append(line.rstrip(b"\r\n"))
                    header_count += 1
                    if header_count > HTTP_MAX_HEADERS or len(header_buf) > HTTP_MAX_HEADER_BYTES:
                        writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        await writer.drain()
                        headers_ok = False
                        break
                    low = line.lower()
                    if low.startswith(b"content-length:"):
                        try:
                            content_length = int(line.split(b":", 1)[1].strip())
                        except ValueError:
                            bad_length = True
                    elif low.startswith(b"expect:") and b"100-continue" in low:
                        expect_continue = True
                if not headers_ok:
                    break
                force_close = False
                body = b""
                if not bad_length and 0 < content_length <= 16384:
                    if expect_continue:
                        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                        await writer.drain()
                    try:
                        body = await asyncio.wait_for(reader.readexactly(content_length), timeout=self.request_timeout)
                    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                        break
                    header_buf.extend(body)
                elif bad_length or content_length < 0 or content_length > 16384:
                    force_close = True

                # True asyncio event-loop fast path: serve auth checks + warm cached payloads with 0 thread hops.
                if self._can_fast_path and not force_close:
                    parsed = self._parse_fast_request(request_line, header_lines)
                    if parsed is not None:
                        method, target, hdrs, close_conn = parsed
                        fast = self._try_fast_path(method, target, hdrs, body, client_address[0])
                        if fast is not None:
                            status, payload, content_type = fast
                            self._fast_hits += 1
                            try:
                                await self._write_fast_response(
                                    writer, status, payload, content_type,
                                    hdrs.get("accept-encoding", ""), close_conn,
                                )
                            except (asyncio.TimeoutError, ConnectionError, OSError):
                                break
                            if close_conn:
                                break
                            continue

                if self._is_stream_route(request_line):
                    executor = self._stream_pool
                    self._stream_dispatches += 1
                else:
                    executor = self._pool
                    self._pool_dispatches += 1
                try:
                    close_conn = await loop.run_in_executor(
                        executor, self._dispatch_sync, bytes(header_buf), client_address, loop, writer)
                except (asyncio.CancelledError, ConnectionError, OSError):
                    break
                if close_conn or force_close:
                    break
        except asyncio.CancelledError:
            pass
        finally:
            self._active_connections -= 1
            if task is not None:
                self._client_tasks.discard(task)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def serve_forever(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _run():
            stop_event = asyncio.Event()
            with self._state_lock:
                self._loop = loop
                self._stop_event = stop_event
                if self._shutdown_requested:
                    return
            server = await asyncio.start_server(self._handle_client, sock=self._sock, limit=65536)
            try:
                await stop_event.wait()
            finally:
                server.close()
                tasks = list(self._client_tasks)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await server.wait_closed()

        try:
            loop.run_until_complete(_run())
        finally:
            with self._state_lock:
                self._loop = None
                self._stop_event = None
            try:
                loop.close()
            finally:
                self._stopped.set()

    def shutdown(self):
        with self._state_lock:
            self._shutdown_requested = True
            loop = self._loop
            stop_event = self._stop_event
        if loop is not None and stop_event is not None:
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass
            self._stopped.wait(timeout=5)

    def server_close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._pool.shutdown(wait=True)
        self._stream_pool.shutdown(wait=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--speed-backfill", action="store_true",
                        help="save per-turn speeds for WebSocket traces ingested before they were measured, then exit")
    parser.add_argument("--fidelity-backfill", action="store_true",
                        help="print trace_metadata rows with turn counts for older traces, then exit")
    parser.add_argument("--compact-traces", action="store_true",
                        help="rewrite traces stored in an older format in the current one, then exit")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    if args.speed_backfill:
        print(f"Saved {speeds.backfill(ClickHouse(config['clickhouse']), traces.trace_row):,} turns.")
        return
    if args.compact_traces:
        db = ClickHouse(config["clickhouse"])
        trace_chunks.convert(db, trace_chunks.ChunkIndex(config["state_dir"]), traces.COLUMNS,
                             log=lambda line: print(line, flush=True))
        return
    if args.fidelity_backfill:
        for row in traces.fidelity_backfill_rows(ClickHouse(config["clickhouse"])):
            print(json.dumps(row))
        return
    app = Dashboard(config)
    Handler.app = app
    with BoundedHTTPServer(("127.0.0.1", int(config.get("port", 8319))), Handler) as server:
        app.start()
        server.serve_forever()


if __name__ == "__main__":
    main()
