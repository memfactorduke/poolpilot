"""The pool's accounts on T3 Code's usage page.

T3 Code can list a pool's accounts from a CLIProxyAPI management API: it reads `auth-files`, then asks
`api-call` to fetch each account's ChatGPT or Anthropic usage with that account's token, and
`auth-files/models` for the models routed to each account. The hub already reads every account's usage
and models every few minutes, so this answers those calls from the hub's copy. It never calls OpenAI or
Anthropic for T3, and never hands out a token or a credit ID.

In T3 Code, add a CLI Proxy usage source with the URL `<public_url>/t3` and the key in the hub's
`usage_source_key_file`. Anyone holding that key can also use a banked Codex reset from T3's usage page,
so keep it apart from the inference key that every client carries.
"""
import datetime as dt
import hashlib
import hmac
import json
from pathlib import Path
from urllib.parse import parse_qs

from reauth import ReauthError

PREFIX = "/t3/v0/management/"
CODEX_USAGE = "https://chatgpt.com/backend-api/wham/usage"
CODEX_CREDITS = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CODEX_CONSUME = CODEX_CREDITS + "/consume"
CLAUDE_USAGE = "https://api.anthropic.com/api/oauth/usage"
WINDOW_SECONDS = {"Session": 18000, "Weekly": 604800}


def key_ok(config, client_ip, authorization):
    """Only requests that came through Tailscale Serve with the usage-source key."""
    key_file = config.get("usage_source_key_file")
    if not key_file or client_ip != "127.0.0.1":
        return False
    try:
        key = Path(key_file).read_text().strip()
    except OSError:
        return False
    return bool(key) and hmac.compare_digest(authorization.encode(), f"Bearer {key}".encode())


def pool_accounts(rows):
    """Codex and Claude accounts under unique names, keyed by name. The name is what T3 shows."""
    accounts, seen = {}, {}
    for row in rows:
        if row.get("provider") not in ("codex", "claude"):
            continue
        base = (row.get("label") or row["id"]).strip() or row["id"]
        seen[base] = seen.get(base, 0) + 1
        accounts[base if seen[base] == 1 else f"{base} ({seen[base]})"] = row
    return accounts


def auth_files(rows):
    files = []
    for name, row in pool_accounts(rows).items():
        entry = {"id": name, "auth_index": row["id"], "provider": row["provider"],
                 "disabled": not row.get("enabled", True)}
        if row["provider"] == "codex" and row.get("plan"):
            entry["id_token"] = {"plan_type": row["plan"]}
        files.append(entry)
    return {"files": files}


def routed_models(rows, name):
    """The models the proxy routes to one account. T3 uses them to show a thread only the accounts behind
    its model; an account the proxy routes nothing to (held out, say) answers with an empty list."""
    row = pool_accounts(rows).get(name)
    if row is None:
        return 404, {"error": "PoolPilot has no such account."}
    return 200, {"models": [{"id": model} for model in row.get("models") or []]}


def epoch_seconds(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value:
        try:
            return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def iso(value):
    seconds = epoch_seconds(value)
    if seconds is None:
        return None
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def percent(value):
    return max(0.0, min(100.0, float(value)))


def usable_windows(quota):
    return {name: window for name, window in (quota or {}).items()
            if isinstance(window, dict) and isinstance(window.get("used"), (int, float))
            and not isinstance(window.get("used"), bool)}


def codex_usage(row):
    windows = usable_windows(row.get("quota"))

    def shape(name):
        window = windows[name]
        result = {"used_percent": percent(window["used"]), "reset_at": epoch_seconds(window.get("reset"))}
        if name in WINDOW_SECONDS:
            result["limit_window_seconds"] = WINDOW_SECONDS[name]
        return result

    # ChatGPT puts the shorter window first, and a lone weekly window in the first slot.
    order = [name for name in ("Session", "Primary", "Weekly", "Secondary") if name in windows]
    return {"plan_type": row.get("plan") or None,
            "rate_limit": {"primary_window": shape(order[0]) if order else None,
                           "secondary_window": shape(order[1]) if len(order) > 1 else None}}


def claude_usage(row):
    """Session and Weekly, then every per-model weekly cap (Fable, Opus, Sonnet) as Anthropic lists them, so T3
    shows each one under the weekly bar as "Weekly · <model>"."""
    windows = usable_windows(row.get("quota"))

    def shape(name):
        return {"utilization": percent(windows[name]["used"]), "resets_at": iso(windows[name].get("reset"))}

    return {"five_hour": shape("Session") if "Session" in windows else None,
            "seven_day": shape("Weekly") if "Weekly" in windows else None,
            "limits": [{"kind": "weekly_scoped", "percent": percent(windows[name]["used"]),
                        "resets_at": iso(windows[name].get("reset")),
                        "scope": {"model": {"display_name": name}}}
                       for name in windows if name not in ("Session", "Weekly")]}


def credit_id(row):
    """Stands in for the soonest credit. It changes once a reset is used, so a retried click can't spend two."""
    resets = row.get("resets") or {}
    digest = hashlib.sha256(f"{row['id']}|{resets.get('available')}|{resets.get('next_expiry')}".encode())
    return "poolpilot-" + digest.hexdigest()[:24]


def codex_credits(row):
    resets = row.get("resets") or {}
    expiry = iso(resets.get("next_expiry"))
    count = resets.get("available") if isinstance(resets.get("available"), int) else 0
    if not expiry or count <= 0:
        return {"credits": []}
    first = credit_id(row)
    # The hub keeps one expiry per account, and T3 shows only the count and the soonest expiry.
    return {"credits": [{"id": first if index == 0 else f"{first}-{index}", "status": "available",
                         "reset_type": "codex_rate_limits", "expires_at": expiry} for index in range(count)]}


def consume(row, body, use_reset):
    try:
        requested = json.loads(body.get("data") or "{}").get("credit_id")
    except (ValueError, AttributeError):
        requested = None
    if requested != credit_id(row):
        # T3 showed a credit the hub no longer has first: most likely this click already used it.
        return 200, {"code": "already_redeemed"}
    try:
        use_reset(row["id"])
    except ReauthError as error:
        message = str(error)
        for phrase, code in (("doesn't need a reset", "nothing_to_reset"), ("no banked resets", "no_credit"),
                             ("already used", "already_redeemed")):
            if phrase in message:
                return 200, {"code": code}
        return error.status, {"error": message}
    return 200, {"code": "reset"}


def api_call(rows, body, use_reset):
    """Answer one T3 `api-call` from the hub's copy, shaped like the provider's own reply."""
    row = next((row for row in rows if row.get("id") == body.get("auth_index")), None)
    method, url = str(body.get("method") or "GET").upper(), body.get("url")
    if row is None or row.get("provider") not in ("codex", "claude"):
        status, payload = 404, {"error": "PoolPilot has no such account."}
    elif row.get("requires_sign_in"):
        status, payload = 401, {"error": "This account needs a new sign-in on the hub."}
    elif method == "GET" and url == CODEX_USAGE and row["provider"] == "codex":
        status, payload = (200, codex_usage(row)) if usable_windows(row.get("quota")) else (503, {})
    elif method == "GET" and url == CLAUDE_USAGE and row["provider"] == "claude":
        status, payload = (200, claude_usage(row)) if usable_windows(row.get("quota")) else (503, {})
    elif method == "GET" and url == CODEX_CREDITS and row["provider"] == "codex":
        status, payload = 200, codex_credits(row)
    elif method == "POST" and url == CODEX_CONSUME and row["provider"] == "codex":
        status, payload = consume(row, body, use_reset)
    else:
        status, payload = 403, {"error": "PoolPilot answers only usage reads and banked resets."}
    return {"status_code": status, "body": json.dumps(payload)}


def handle(app, method, path, read_body, query=""):
    """Route one request under PREFIX. Returns (HTTP status, JSON payload)."""
    name = path[len(PREFIX):] if path.startswith(PREFIX) else None
    with app.lock:
        rows = [dict(row) for row in app.snapshot["accounts"]]
    if method == "GET" and name == "auth-files":
        return 200, auth_files(rows)
    if method == "GET" and name == "auth-files/models":
        return routed_models(rows, (parse_qs(query).get("name") or [""])[0])
    if method == "POST" and name == "api-call":
        return 200, api_call(rows, read_body(), app.use_reset)
    if method == "POST" and name == "reset-quota":
        read_body()
        return 200, {"status": "ok"}  # use_reset already cleared the proxy's cooldown for the account
    return 404, {"error": "Not found."}
