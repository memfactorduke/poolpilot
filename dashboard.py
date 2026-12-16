#!/usr/bin/env python3
"""Private account, model, and trace dashboard for a local CLIProxyAPI instance."""
import argparse
from collections import deque
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError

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
ERROR_REASONS_KEPT = 5000
# Failed traces whose message isn't in memory (a restart came between ingestion and the feed) are read back from
# storage, at most this many per feed pass.
STORED_REASON_READS = 10
# Anthropic refuses a model to Claude Code builds older than the model's minimum version.
VERSION_FLOOR = re.compile(r"Claude Code (\d+\.\d+\.\d+) does not support this model; "
                           r"version (\d+\.\d+\.\d+) or newer is required")
HEADLINE_NOISE_SQL = "status = 404 AND model = '' AND provider = ''"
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

    `stored` are turns already in `turn_speeds`; `unpublished` are finished turns of WebSocket sessions still open
    (see `speeds.open_turns`). A session's turns move from the second list to the first when it closes, so a turn
    in both is counted once, by its `key`."""
    known = {turn["key"] for turn in stored}
    extra = [turn for turn in unpublished if turn["key"] not in known]
    turns = [*stored, *extra]
    sums = {kind: sum(int(turn[kind]) for turn in turns) for kind in BURN_KINDS}
    tokens = sums["input_tokens"] + sums["output_tokens"]
    window = {"seconds": seconds, "turns": len(turns), "open_session_turns": len(extra), "tokens": tokens,
              "per_second": round(tokens / seconds, 1), **sums,
              **{f"{kind}_per_second": round(sums[kind] / seconds, 1) for kind in BURN_KINDS}}
    window["message"] = (
        f"{window['per_second']:,.1f} tokens a second over the last {seconds // 60} minutes: "
        f"{window['input_tokens_per_second']:,.1f} input ({window['cached_input_tokens_per_second']:,.1f} cached) and "
        f"{window['output_tokens_per_second']:,.1f} output, from {len(turns):,} turns"
        + (f", {len(extra):,} of them in sessions still open." if extra else "."))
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


def http(url, headers=None, method="GET", data=None, timeout=12):
    request = Request(url, headers=headers or {}, method=method, data=data)
    with urlopen(request, timeout=timeout) as response:
        return response.read()


class ClickHouse:
    def __init__(self, config):
        self.url = config["url"].rstrip("/") + "/"
        self.database = config.get("database", "poolpilot")
        self.lock = Lock()

        self.headers = {
            "X-ClickHouse-User": config["user"],
            "X-ClickHouse-Key": Path(config["password_file"]).read_text().strip(),
            "Content-Type": "application/octet-stream",
        }

    def query(self, sql, params=None, data=None):
        query = {"database": self.database, "query": sql}
        query.update({f"param_{key}": value for key, value in (params or {}).items()})
        with self.lock:
            return http(self.url + "?" + urlencode(query), self.headers, "POST", data or b"", timeout=35)


    def rows(self, sql, params=None):
        # ClickHouse can briefly cancel a read at its server-wide cap while another
        # task releases memory. Retry only that error, without holding the query lock.
        for delay in (0.2, 0.5, 1, 2, None):
            try:
                raw = self.query(sql + " FORMAT JSONEachRow", params)
                return [json.loads(line) for line in raw.splitlines() if line]
            except HTTPError as error:
                if delay is None or error.code != 500:
                    raise
                with error:
                    if b"MEMORY_LIMIT_EXCEEDED" not in error.read(8192):
                        raise
                time.sleep(delay)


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


def load_devices(path):
    """Saved tailnet devices (address -> name and OS); none if the file is missing or unreadable."""
    try:
        saved = json.loads(path.read_text())
        return {address: {"name": entry["name"], "os": entry.get("os", ""), "self": False}
                for address, entry in saved.items() if isinstance(entry, dict) and entry.get("name")}
    except (OSError, ValueError, AttributeError):
        return {}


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
        self.open_turn_files = {}
        self.speed_failures = 0
        self.error_reasons = {}
        self.tailnet_lock = Lock()
        self.devices_file = self.state / 'devices.json'
        self.tailnet_names = load_devices(self.devices_file)
        self.tailnet_checked = float("-inf")
        self.policy = ModelPolicy(self.proxy, self.state)
        self.catalog_lock = Lock()
        self.catalog_file = self.state / 'codex-catalog.json'
        self.catalogs = {}
        if self.catalog_file.exists():
            try:
                self.catalogs = json.loads(self.catalog_file.read_text())
            except ValueError:
                self.catalogs = {}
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
        self.weekly_seen = {}  # credential name -> (weekly percent used its latest reply reported, when that week resets)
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
            except (OSError, ValueError, KeyError) as error:
                print(f"Alert update failed: {type(error).__name__}", file=sys.stderr, flush=True)
            time.sleep(60)

    def probe_native_catalogs(self, files, cache, now):
        """Refresh each signed-in Codex account's own upstream catalog at a slow cadence."""
        jobs = []
        for file in files:
            if not file.get("name") or (file.get("provider") or file.get("type")) != "codex":
                continue
            identifier = account_id(file)
            if (not file.get("auth_index") or file.get("disabled") or needs_sign_in(file)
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
            with ThreadPoolExecutor(max_workers=3) as pool:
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
            with ThreadPoolExecutor(max_workers=3) as pool:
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
                                 "ultrafast_check": self.speed_checks.view(file["name"]) if ultra_models else None,
                                 "ultrafast_tiers": {slug: tier for slug, tiers in native_cache.get(identifier, (0, {}))[1].items()
                                                     for tier in tiers if tier.get('id') == 'ultrafast'},
                                 "models": model_ids,
                                 "quota": old[1],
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
                    with ThreadPoolExecutor(max_workers=3) as pool:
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
                        for row in rows:
                            row["quota"] = quota_cache.get(row["id"], (0, {}))[1]
                            if row["provider"] == "codex":
                                row["plan"], row["weight"] = account_plan(
                                    "codex", *plan_sources[row["id"]], plan_cache.get(row["id"], (0, ""))[1])
                                row["capacity_known"] = row["weight"] is not None
                            if row["provider"] == "claude":
                                row["resets"] = self.resets.summary_for(row["id"])
                                row["fable_resets"] = self.resets.fable_for(row["id"])
                if reset_jobs:
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        list(pool.map(lambda job: self.resets.poll(*job[:3], now, job[3]), reset_jobs))
                    with self.lock:
                        for row in rows:
                            if row["provider"] in ("codex", "claude"):
                                row["resets"] = self.resets.summary_for(row["id"])
                self.apply_drain_order(rows, names)
            except Exception as error:  # The thread must survive any bad pass and retry.
                with self.lock:
                    self.snapshot = {**self.snapshot, "proxy_ok": False}
                print(f"Inventory unavailable: {type(error).__name__}", file=sys.stderr, flush=True)
            with self.lock:
                self.passes_done = current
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

    def apply_drain_order(self, rows, names):
        """Publish the Claude drain order as credential priorities and switch out accounts that would bill extra
        usage when they shouldn't; see drain.py."""
        with self.lock:
            for row in rows:
                if row["provider"] == "claude":
                    row["paid"] = self.paid_state(row["id"], names[row["id"]], row["label"])
                    percent, reset = self.weekly_seen.get(names[row["id"]], (None, None))
                    row["weekly_seen"] = percent if reset and reset > datetime.now(timezone.utc) else None
            accounts = [dict(row) for row in rows]
        order = drain.plan(accounts)
        for row in accounts:
            if row["provider"] != "claude":
                continue
            name, step = names[row["id"]], order.get(row["id"])
            hold = bool(step and step["pause"])
            with self.status_lock:
                # This plan was read before any Pause still on its way to the next pass; that Pause wins.
                with self.lock:
                    paused = "paused" in self.pending_fields.get(row["id"], (0, {}))[1]
                if paused or hold == (name in self.held_out):
                    continue
                try:
                    self.proxy.manage("/credentials/status", "PATCH", {"name": name, "disabled": hold})
                except (OSError, ValueError) as error:
                    print(f"Hold-out update failed for {row['label']}: {type(error).__name__}", file=sys.stderr, flush=True)
                    continue
                self.held_out.set(name, hold)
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
            for row in rows:
                step = order.get(row["id"])
                if step is not None:
                    row.update(priority=step["priority"], drain={"position": step["position"], "note": step["note"],
                                                                  "out_until": step["out_until"]})
                    if step["pause"]:
                        row.update(available=False, status="Held out")
            self.drain_head = {identifier for identifier, step in order.items() if step["watch"]}
            self.paid_serving = {names[identifier] for identifier, step in order.items()
                                 if step["priority"] == drain.PAID_PRIORITY and not step["pause"]}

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

    def remember_reason(self, trace_id, reason):
        if len(self.error_reasons) >= ERROR_REASONS_KEPT:
            self.error_reasons.pop(next(iter(self.error_reasons)))
        self.error_reasons[trace_id] = reason

    def error_reason(self, trace_id, budget):
        """A failed trace's provider message. Kept from ingestion, or read back from storage after a restart.

        `budget` is a one-item list of stored reads still allowed in this feed pass, so a burst stays cheap."""
        known = self.error_reasons.get(trace_id)
        if known is not None or budget[0] <= 0:
            return known or ""
        budget[0] -= 1
        try:
            stored = self.trace(trace_id)
            reason = traces.error_reason(stored["trace"].encode()) if stored else ""
        except Exception:
            reason = ""
        self.remember_reason(trace_id, reason)
        return reason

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
            self.weekly_seen[name] = seen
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

    def status(self):
        with self.lock:
            snapshot = json.loads(json.dumps(self.snapshot))
            passes = {"passes_started": self.passes_started, "passes_done": self.passes_done}
        rules, revision = self.policy.read()
        summaries, started = self.auth_history.summary()
        for account in snapshot['accounts']:
            account['auth'] = summaries.get(account['id'], {})
        for provider, catalog in snapshot['models'].items():
            for model in catalog:
                model['enabled'] = not excluded(model.get('slug') or model.get('id'), rules.get(provider, []))
        return {**snapshot, **passes, 'auth_tracking_started_at': started, 'model_revision': revision, "trace_storage_ok": self.ingest_ok, "last_trace_import": self.last_import,
                'hub_name': self.config.get('name', 'PoolPilot'),
                "deferred_oversize_traces": self.deferred_oversize_traces,
                "last_catalog_refresh": self.last_catalog_refresh,
                "ultrafast_models": self.config.get("ultrafast_models", []),
                "speed_policy": self.speed_policy(),
                "display": self.display(),
                "inference_url": self.config["inference_url"]}

    def display(self):
        """Shared display settings. show_fable: whether the web UI and the menu show each Claude account's Fable
        weekly limit; on unless it was turned off."""
        try:
            data = json.loads(self.display_file.read_text())
        except (OSError, ValueError):
            data = {}
        return {"show_fable": not (isinstance(data, dict) and data.get("show_fable") is False)}

    def set_display(self, show_fable):
        if not isinstance(show_fable, bool):
            raise ValueError("show_fable must be boolean")
        with self.speed_lock:
            settings = {**self.display(), "show_fable": show_fable}
            temporary = self.display_file.with_name(f".{self.display_file.name}.{os.getpid()}.tmp")
            temporary.write_text(json.dumps(settings))
            temporary.replace(self.display_file)
        return self.display()

    def speed_policy(self):
        """The scheduler plugin's live policy file. Fallback is on unless the file says false."""
        path = self.policy_path()
        if not path:
            return {"configured": False, "editable": False, "ultrafast_fallback": True}
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return {"configured": False, "editable": False, "ultrafast_fallback": True}
        configured = isinstance(data, dict) and policy_has_ultrafast(data)
        return {"configured": configured, "editable": configured,
                "ultrafast_fallback": configured and data.get("ultrafast_fallback") is not False}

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
                cached = self.catalogs.get(version) or next(iter(self.catalogs.values()), None)
            if cached is None:
                raise OSError("Codex catalog is not available yet")
            catalog = cached
        else:
            self.remember_catalog(version, catalog)
        # Apply after cache lookup, since startup can reuse another client's catalog.
        return {**catalog, "models": [codex_picker_model(m, version) for m in catalog["models"]]}

    def remember_catalog(self, version, catalog):
        with self.catalog_lock:
            if self.catalogs.get(version) == catalog:
                return
            # Keep the newest client version first; older clients rarely coexist for long.
            self.catalogs = {version: catalog, **{key: value for key, value in self.catalogs.items()
                                                   if key != version}}
            self.catalogs = dict(list(self.catalogs.items())[:4])
            temporary = self.catalog_file.with_suffix('.tmp')
            try:
                with open(temporary, 'w', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                    json.dump(self.catalogs, output)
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
                self.reserve_flags.set(file["name"], reserve)
                fields = {"reserve": reserve}
                if (file.get("provider") or file.get("type")) != "claude":
                    # Claude priorities follow the drain order, which the pass this wakes recomputes.
                    priority = RESERVE_PRIORITY if reserve else 0
                    self.proxy.manage("/credentials/fields", "PATCH", {"name": file["name"], "priority": priority})
                    fields["priority"] = priority
                # Show the move in /api/status now rather than after the next inventory pass.
                with self.lock:
                    target = self.passes_started + 1
                    self.pending_fields[identifier] = (target, {**self.pending_fields.get(identifier, (0, {}))[1], **fields})
                    for row in self.snapshot["accounts"]:
                        if row["id"] == identifier:
                            row.update(fields)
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
                        for row in self.snapshot["accounts"]:
                            if row["id"] == identifier:
                                row.update(fields)
                self.inventory_changed.set()
                return {"id": identifier, "paused": paused, "settle": target}
        raise KeyError(identifier)

    def use_reset(self, identifier, kind=None):
        """Redeem one of a Codex or Claude account's banked usage resets, then read its quota again.

        kind "fable" spends one of a Claude account's Fable resets; anything else must be absent or "standard"."""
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
        result = self.resets.redeem(identifier, label, record["auth_index"], upstream_id, provider, kind == "fable")
        with self.lock:
            self.quota_stale.add(identifier)
            for row in self.snapshot["accounts"]:
                if row["id"] == identifier:
                    row["resets"] = self.resets.summary_for(identifier)
                    if provider == "claude":
                        row["fable_resets"] = self.resets.fable_for(identifier)
        return {"id": identifier, **result, "settle": self.recollect()}

    def trace_list(self, query):
        model = query.get("model", [""])[0][:120]
        provider = query.get("provider", [""])[0][:25]
        tier = query.get("tier", [""])[0][:25]
        before = query.get("before", [""])[0]
        if before and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,110}", before):
            raise ValueError("invalid cursor")
        cursor = """
              AND (started_at, trace_id) < (
                  SELECT tuple(started_at, trace_id) FROM trace_metadata
                  WHERE trace_id = {before:String} LIMIT 1)
        """ if before else ""
        rows = self.db.rows("""
            SELECT DISTINCT trace_id, started_at, method, path, status, model, provider,
                   requested_tier, effective_tier, response_tier, account,
                   downstream_transport, upstream_transport, size_bytes, client_ip, user_agent
            FROM trace_metadata
            WHERE ({model:String} = '' OR model = {model:String})
              AND ({provider:String} = '' OR provider = {provider:String})
              AND ({tier:String} = '' OR requested_tier = {tier:String})
            """ + cursor + """
            ORDER BY started_at DESC, trace_id DESC LIMIT 50
            SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096,
                     optimize_read_in_order = 0, optimize_distinct_in_order = 0""",
            {"model": model, "provider": provider, "tier": tier, "before": before})
        for row in rows:
            self.describe_trace(row)
        return rows

    def describe_trace(self, row):
        row['fallback'] = tier_name(row.get('effective_tier', '')) if is_fallback(row) else ''
        row['account_label'] = self.labels.get(row['account'], {}).get('label', row['account'])
        row['account_id'] = account_id({'name': row['account']}) if row['account'] else ''
        device = self.device(row.pop('client_ip', ''), row.get('user_agent', ''))
        row['client'] = {'device': device['name'], 'app': client_app(row.pop('user_agent', '')), 'self': device['self']}
        return row

    def trace(self, identifier):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,110}", identifier):
            raise ValueError("invalid trace")
        metadata = self.db.rows("SELECT started_at FROM trace_metadata WHERE trace_id = {id:String} LIMIT 1",
                                {"id": identifier})
        if not metadata:
            return None
        # The time and ID together match the raw table's primary key.
        rows = self.db.rows("""
            SELECT * EXCEPT (trace, chunks, chunk_ids) FROM traces
            WHERE started_at = parseDateTime64BestEffort({started:String}, 3, 'UTC') AND trace_id = {id:String}
            ORDER BY ingested_at DESC LIMIT 1 SETTINGS max_threads = 1
            """, {"id": identifier, "started": metadata[0]["started_at"]})
        if not rows:
            return None
        body = trace_chunks.bodies(self.db, [identifier], metadata[0]["started_at"]).get(identifier, b"")
        return self.describe_trace({**rows[0], "trace": body.decode("utf-8", "replace")})

    def tailnet(self):
        """Tailnet address -> device, refreshed at most every five minutes and never on the request path twice.

        Every device ever seen stays in devices.json, so traces keep their machine names after a device leaves the
        tailnet or while Tailscale is unavailable. A live name replaces a saved one for the same address."""
        with self.tailnet_lock:
            if time.monotonic() - self.tailnet_checked < 300:
                return self.tailnet_names
            self.tailnet_checked = time.monotonic()
            binary = self.config.get("tailscale_cli") or shutil.which("tailscale") or TAILSCALE_APP
            try:
                status = json.loads(subprocess.run([binary, "status", "--json"], capture_output=True,
                                                   timeout=4, check=True,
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
            known = {address: {**entry, "self": False} for address, entry in self.tailnet_names.items()}
            known.update(live)
            if known != self.tailnet_names:
                self.tailnet_names = known
                self.save_devices()
            return self.tailnet_names

    def save_devices(self):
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

    def device(self, address, agent):
        if not address and not agent:
            return {"key": "untracked", "name": "Before client tracking", "os": "", "self": False}
        named = self.config.get("device_names", {})
        if not address:
            return {"key": "local", "name": named.get("local", "This hub"), "os": "macOS", "self": True}
        found = self.tailnet().get(address, {})
        return {"key": address, "name": named.get(address) or found.get("name") or address,
                "os": found.get("os", ""), "self": bool(found.get("self"))}

    def routing(self, window):
        seconds, bucket = ROUTING_WINDOWS.get(window, ROUTING_WINDOWS["1h"])
        # Both values come from the fixed window table, so they are safe to place in the SQL text.
        since = f"started_at >= now() - INTERVAL {int(seconds)} SECOND"
        # Trace metadata is immutable for a given trace ID; deduplicate the narrow projection
        # without opening all trace parts together under FINAL.
        metadata = f"""(SELECT DISTINCT trace_id, started_at, account, provider, client_ip, user_agent, status, model
                         FROM trace_metadata WHERE {since})"""
        settings = "SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096, optimize_read_in_order = 0, read_in_order_use_buffering = 0, optimize_distinct_in_order = 0, optimize_aggregation_in_order = 0"
        headline_errors = f"countIf(status >= 400 AND NOT ({HEADLINE_NOISE_SQL})) AS errors"
        grouped = self.db.rows(f"""
            SELECT account, provider, client_ip, user_agent,
                   count() AS requests, {headline_errors},
                   toUInt32(toUnixTimestamp(max(started_at))) AS last_at,
                   argMax(model, started_at) AS last_model
            FROM {metadata}
            GROUP BY account, provider, client_ip, user_agent {settings}""")
        buckets = self.db.rows(f"""
            SELECT intDiv(toUInt32(toUnixTimestamp(started_at)), {int(bucket)}) * {int(bucket)} AS t,
                   count() AS requests, {headline_errors}
            FROM {metadata}
            GROUP BY t ORDER BY t {settings}""")
        current = self.db.rows(f"""
            SELECT provider, argMax(account, started_at) AS current_account
            FROM {metadata} WHERE status < 400 AND account != ''
            GROUP BY provider {settings}""")
        accounts, clients, edges = {}, {}, {}
        for row in grouped:
            requests, errors, last = int(row["requests"]), int(row["errors"]), int(row["last_at"])
            device = self.device(row["client_ip"], row["user_agent"])
            app = client_app(row["user_agent"]) or ("Unknown client" if device["key"] != "untracked" else "Earlier requests")
            client_key = f'{device["key"]}|{app}'
            client = clients.setdefault(client_key, {"key": client_key, "device": device, "app": app,
                                                     "requests": 0, "errors": 0, "last_at": 0, "providers": []})
            client["requests"] += requests
            client["errors"] += errors
            client["last_at"] = max(client["last_at"], last)
            if row["provider"] and row["provider"] not in client["providers"]:
                client["providers"].append(row["provider"])
            if not row["account"]:
                continue
            handle = account_id({"name": row["account"]})
            account = accounts.setdefault(handle, {"id": handle, "requests": 0, "errors": 0, "last_at": 0, "last_model": ""})
            account["requests"] += requests
            account["errors"] += errors
            if last >= account["last_at"]:
                account["last_at"], account["last_model"] = last, row["last_model"]
            edge = edges.setdefault((handle, client_key), {"account": handle, "client": client_key, "requests": 0})
            edge["requests"] += requests
        hub = next((entry for entry in self.tailnet().values() if entry["self"]), {})
        return {"window": window if window in ROUTING_WINDOWS else "1h", "seconds": seconds, "bucket_seconds": bucket,
                "generated_at": int(time.time()), "hub_device": hub.get("name", ""),
                "total": sum(int(row["requests"]) for row in grouped),
                "accounts": list(accounts.values()), "clients": sorted(clients.values(), key=lambda c: -c["requests"]),
                "edges": list(edges.values()), "buckets": [{key: int(value) for key, value in row.items()} for row in buckets],
                "current": {row["provider"]: account_id({"name": row["current_account"]}) for row in current if row["provider"]}}

    def stats(self):
        return self.db.rows("""
            SELECT count() AS requests, countIf(status >= 400) AS errors,
                   countIf(requested_tier = 'ultrafast') AS ultrafast,
                   countIf(""" + FALLBACK_SQL + """) AS fallbacks,
                   sum(size_bytes) AS bytes
            FROM (
                SELECT DISTINCT trace_id, started_at, status, requested_tier, effective_tier, account, size_bytes
                FROM trace_metadata WHERE started_at >= now() - INTERVAL 24 HOUR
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

    def live_burn(self):
        """Tokens a second over the last five minutes, from every turn that finished in them (see `live_window`).

        A WebSocket session's trace is published only when the socket closes, so its finished turns are also read
        from the proxy's spool files while it is still open; otherwise Codex would show up minutes late."""
        with self.live_burn_lock:
            cached_at, cached = self.live_burn_cache
            if cached is not None and time.time() - cached_at < LIVE_BURN_CACHE_SECONDS:
                return cached
            seconds = LIVE_BURN_SECONDS
            stored = [{"key": speeds.turn_key(row["asked_ms"], row["input_tokens"], row["output_tokens"]), **row}
                      for row in self.db.rows(f"""
                SELECT toUnixTimestamp64Milli(started_at) AS asked_ms, {', '.join(BURN_KINDS)}
                FROM {speeds.SPEED_TABLE} FINAL
                WHERE started_at >= now() - INTERVAL {seconds + LIVE_BURN_LONGEST_TURN} SECOND
                  AND started_at + toIntervalMillisecond(total_ms) >= now64(3) - INTERVAL {seconds} SECOND
                SETTINGS max_threads = 1""")]
            unpublished = speeds.open_turns(self.logs, time.time() - seconds, self.open_turn_files)
            result = live_window(stored, unpublished, seconds)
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
            snapshot = json.loads(json.dumps(self.snapshot))
        seats = ", ".join(account["label"] for account in snapshot["accounts"]
                          if account["provider"] == "codex" and account.get("ultrafast")) or "the Ultrafast account"
        public = self.config.get("public_url", "").rstrip("/")
        items, cursor, traces_ok = [], since, True
        try:
            rows = self.db.rows("""
                SELECT trace_id, toUnixTimestamp64Milli(started_at) AS started_ms,
                       toUnixTimestamp64Milli(max(ingested_at)) AS ingested_ms, status, method, path, model, provider,
                       account, requested_tier, effective_tier, client_ip, user_agent
                FROM trace_metadata
                WHERE ingested_at > fromUnixTimestamp64Milli({since:Int64})
                  AND ((status >= 400 AND NOT (""" + NOISE_SQL + """)) OR (""" + FALLBACK_SQL + """))
                GROUP BY ALL
                ORDER BY ingested_ms DESC, trace_id DESC LIMIT {limit:UInt32}
                SETTINGS max_threads = 1, max_block_size = 512, max_read_buffer_size = 4096, optimize_read_in_order = 0, read_in_order_use_buffering = 0, optimize_distinct_in_order = 0, optimize_aggregation_in_order = 0""", {"since": int(since * 1000), "limit": limit})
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
            base = {"id": f"trace:{row['trace_id']}", "at": int(row["started_ms"]) / 1000, "recorded_at": recorded,
                    "provider": row["provider"], "account": label, "model": row["model"], "status": status,
                    "client": client, "fallback": fallback, "trace_id": row["trace_id"],
                    "url": f"{public}/#traces/{row['trace_id']}" if public else ""}
            where = f" on {label}" if label else ""
            source = f" ({client})" if client else ""
            reason = self.error_reason(row["trace_id"], reads) if status >= 400 else ""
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


class Handler(BaseHTTPRequestHandler):
    server_version = "PoolPilot"
    app: Dashboard

    def log_message(self, *_):
        pass

    def handle_one_request(self):
        """Alert calls are logged with caller, status, duration and what was handed off, so a bot reporting
        "fetch failed" can be checked against whether its request ever reached the hub."""
        started = time.monotonic()
        self.sent_status, self.handed_off, self.failure = None, None, None
        super().handle_one_request()
        path = urlsplit(getattr(self, "path", "") or "").path
        if path.startswith("/api/alerts"):
            headers = getattr(self, "headers", None) or {}
            record = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": "alerts_api", "method": self.command,
                      "path": path, "status": self.sent_status, "ms": round((time.monotonic() - started) * 1000),
                      "caller": headers.get("Tailscale-User-Login") or ("events key" if headers.get("Authorization") else None),
                      "handed_off": self.handed_off, "error": self.failure}
            print(json.dumps({key: value for key, value in record.items() if value is not None}), file=sys.stderr, flush=True)

    def respond(self, status, payload, content_type="application/json; charset=utf-8"):
        self.sent_status = status
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError) as error:
            self.failure = f"client hung up before the reply: {type(error).__name__}"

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
        try:
            key = Path(key_file).read_text().strip()
        except OSError:
            return False
        supplied = self.headers.get("Authorization", "")
        return bool(key) and hmac.compare_digest(supplied.encode(), f"Bearer {key}".encode())

    def usage_source(self, url):
        """T3 Code's usage page reads the pool here; see usage_source.py."""
        if not usage_source.key_ok(self.app.config, self.client_address[0], self.headers.get("Authorization", "")):
            self.respond(401, {"error": "Present the usage-source key at the hub's public URL."})
            return
        try:
            self.respond(*usage_source.handle(self.app, self.command, url.path,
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
            self.respond(200, {"ok": True})
            return
        if path.path == "/codex/models":
            auth = self.headers.get("Authorization", "")
            expected = f"Bearer {self.app.proxy.client_key}"
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                self.respond(401, {"error": "Invalid client key."})
                return
            try:
                version = parse_qs(path.query).get("client_version", [CODEX_CLIENT_VERSION])[0]
                self.respond(200, self.app.codex_catalog(version))
            except ValueError:
                self.respond(400, {"error": "Invalid client version."})
            except (OSError, KeyError):
                self.respond(503, {"error": "Model catalog is temporarily unavailable."})
            return
        if path.path == "/api/alerts" and (self.allowed() or self.events_key_ok()):
            try:
                self.respond(200, {"alerts": self.app.alerts.pending(), "unacknowledged": self.app.alerts.unacknowledged_count()})
            except OSError:
                self.respond(503, {"error": "Alerts are temporarily unavailable."})
            return
        if path.path == "/api/events" and (self.allowed() or self.events_key_ok()):
            try:
                query = parse_qs(path.query)
                self.respond(200, self.app.events(float(query.get("since", ["0"])[0]), int(query.get("limit", ["100"])[0])))
            except ValueError:
                self.respond(400, {"error": "Expected a numeric event cursor and an integer limit."})
            except (OSError, KeyError, IndexError):
                self.respond(503, {"error": "The event feed is temporarily unavailable."})
            return
        if not self.allowed():
            self.respond(403, {"error": "Open PoolPilot from an authorized Tailscale device."})
            return
        try:
            assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                      "/style.css": ("style.css", "text/css"), "/icon.svg": ("icon.svg", "image/svg+xml")}
            if path.path in assets:
                name, content_type = assets[path.path]
                self.respond(200, (WEB / name).read_bytes(), content_type + "; charset=utf-8")
            elif path.path == "/api/status":
                self.respond(200, self.app.status())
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
                self.respond(200, self.app.routing(parse_qs(path.query).get("window", ["1h"])[0]))
            elif re.fullmatch(r'/api/reauth/[A-Za-z0-9_-]{43}', path.path):
                self.respond(200, self.app.reauth.status(path.path.rsplit('/', 1)[1], self.headers.get('Tailscale-User-Login', '').casefold()))
            elif path.path == "/api/traces":
                self.respond(200, self.app.trace_list(parse_qs(path.query)))
            elif path.path.startswith("/api/traces/"):
                trace = self.app.trace(path.path.removeprefix("/api/traces/"))
                self.respond(200 if trace else 404, trace or {"error": "Trace not found."})
            else:
                self.respond(404, {"error": "Not found."})
        except ReauthError as error:
            self.respond(error.status, {'error': str(error)})
        except ValueError as error:
            messages = {"Invalid history filter": "Invalid sign-in history account or cursor.",
                        "invalid cursor": "Invalid trace cursor. Refresh the trace list.",
                        "invalid trace": "Invalid trace identifier."}
            self.respond(400, {"error": messages.get(str(error), "Invalid request parameters.")})
        except (OSError, KeyError, IndexError):
            resource = {"/api/status": "Hub status", "/api/stats": "Hub statistics", "/api/routing": "Traffic data",
                        "/api/auth/history": "Sign-in history"}.get(path.path, "Dashboard data")
            self.respond(503, {"error": f"{resource} is temporarily unavailable. Try again shortly."})

    def alert_action(self, body):
        if self.path == "/api/alerts/claim":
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
            if self.path in ("/api/alerts/claim", "/api/alerts/ack"):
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
    with ThreadingHTTPServer(("127.0.0.1", int(config.get("port", 8319))), Handler) as server:
        app.start()
        server.serve_forever()


if __name__ == "__main__":
    main()
