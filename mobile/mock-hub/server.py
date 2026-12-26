#!/usr/bin/env python3
"""A stand-in PoolPilot hub for developing and reviewing the iPhone app without touching real accounts.

It serves the dashboard API the app uses, with invented accounts whose times are relative to now, and applies every
action (pause, reserve, resets, model switches, sign-in) to its own in-memory state. It enforces the real hub's write
checks (Origin must equal the public URL, JSON content type), so a request that works here works on the hub.

    python3 mock-hub/server.py --port 8719

Control endpoints, for reviewers and tests:
    POST /mock/scenario {"mode": "normal" | "forbidden" | "unavailable" | "proxy_down" | "slow" | "empty" | "offline"}
    POST /mock/reset    restores the starting accounts
"""

import argparse
import copy
import html
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

CALLBACKS = {"codex": "http://localhost:1455/auth/callback", "claude": "http://localhost:54545/callback"}
HOUR = 3600
DAY = 86400


def iso(seconds_from_now):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + seconds_from_now))


def account(identifier, provider, label, plan, weight, **fields):
    row = {
        "id": identifier, "label": label, "plan": plan, "weight": weight, "capacity_known": weight is not None,
        "provider": provider, "enabled": True, "paused": False, "available": True, "reserve": False, "priority": 50,
        "status": "active", "cooldown_until": None, "ultrafast": False, "ultrafast_models": [], "ultrafast_source": None,
        "ultrafast_check": None, "ultrafast_tiers": {}, "models": [], "quota": {},
        "resets": {"available": 0, "next_expiry": None},
        "requires_sign_in": False, "access_token_expires_at": iso(6 * HOUR), "last_refresh": iso(-2 * HOUR),
        "sign_in_required_at": None, "refresh_error": None, "last_good_request_at": iso(-120),
        "auth": {"account_id": identifier, "reauth_count_30d": 1, "last_sign_in_at": time.time() - 9 * DAY,
                 "last_reauthenticated_at": time.time() - 9 * DAY, "sign_in_required_count_30d": 0,
                 "access_token_expires_at": time.time() + 6 * HOUR, "last_refresh": time.time() - 2 * HOUR,
                 "requires_sign_in": False, "sign_in_required_since": None},
    }
    if provider == "claude":
        row["fable_resets"] = {"available": 0, "next_expiry": None, "clears_session": False}
        row["drain"] = None
        row["paid"] = {"enabled": False, "used": 0.0, "limit": None, "cap": 0.0, "billing": False}
    row.update(fields)
    return row


CODEX_MODELS = ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna", "gpt-6-sol", "gpt-6-astra", "gpt-5.5-codex", "codex-mini"]
CLAUDE_MODELS = ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]


def starting_state():
    now = time.time()
    weekly = lambda used, days: {"used": used, "reset": iso(days * DAY)}
    session = lambda used, hours: {"used": used, "reset": iso(hours * HOUR) if used else None}
    codex_all = CODEX_MODELS[:6]
    claude_all = CLAUDE_MODELS[:5]
    accounts = [
        account("a1c0de00000000000000c001", "codex", "Studio Pro", "pro", 20.0, models=codex_all,
                quota={"Weekly": weekly(38, 3.2)}, resets={"available": 2, "next_expiry": iso(9 * DAY)},
                ultrafast=True, ultrafast_models=["gpt-6.2-astra", "gpt-6.2-sol"], ultrafast_source="plan",
                ultrafast_check={"verdict": "delivering", "tok_s": 212.4, "checked_at": now - 5 * HOUR, "model": "gpt-6.2-sol"}),
        account("a1c0de00000000000000c002", "codex", "Team Seat", "team", 5.0, models=codex_all,
                quota={"Weekly": weekly(71, 1.6)}),
        account("a1c0de00000000000000c003", "codex", "Night Shift", "self_serve_business_prolite", 5.0, models=codex_all,
                quota={}, available=False, status="Sign-in required", requires_sign_in=True,
                sign_in_required_at=iso(-3 * HOUR - 840), access_token_expires_at=iso(-3 * HOUR),
                auth={"account_id": "a1c0de00000000000000c003", "reauth_count_30d": 3, "last_sign_in_at": now - 12 * DAY,
                      "last_reauthenticated_at": now - 12 * DAY, "sign_in_required_count_30d": 2,
                      "access_token_expires_at": now - 3 * HOUR, "last_refresh": now - 4 * HOUR,
                      "requires_sign_in": True, "sign_in_required_since": now - 3 * HOUR - 840}),
        account("a1c0de00000000000000c004", "codex", "Side Project", "plus", 1.0, models=codex_all[:4],
                quota={"Weekly": weekly(100, 2.3)}, available=False, status="Cooling down",
                resets={"available": 1, "next_expiry": iso(4 * DAY)}),
        account("a1c0de00000000000000c005", "codex", "Backup", "pro", 20.0, models=codex_all, reserve=True,
                quota={"Weekly": weekly(4, 6.1)}),
        account("a1c1a0de0000000000000c11", "claude", "Design Max", "max_20x", 20.0, models=claude_all,
                quota={"Session": session(42, 2.4), "Weekly": weekly(57, 2.1), "Fable": weekly(71, 2.1)},
                fable_resets={"available": 1, "next_expiry": iso(40 * DAY), "clears_session": False},
                resets={"available": 1, "next_expiry": iso(12 * DAY)},
                drain={"position": 1, "note": "1st in line · weekly resets in 2d 2h", "out_until": None}),
        account("a1c1a0de0000000000000c12", "claude", "Research", "team_premium", 6.25, models=claude_all,
                quota={"Session": session(12, 4.1), "Weekly": weekly(23, 5.4), "Fable": weekly(0, 5.4)},
                fable_resets={"available": 2, "next_expiry": iso(60 * DAY), "clears_session": True},
                drain={"position": 2, "note": "2nd in line · weekly resets in 5d 9h", "out_until": None}),
        account("a1c1a0de0000000000000c13", "claude", "Ops Seat", "team_premium", 6.25, models=claude_all,
                enabled=False, paused=True, available=False, status="Paused",
                quota={"Session": session(0, 0), "Weekly": weekly(9, 6.5), "Fable": weekly(5, 6.5)},
                drain={"position": 3, "note": "Paused", "out_until": None}),
        account("a1c1a0de0000000000000c14", "claude", "Overflow", "max_5x", 5.0, models=claude_all, reserve=True,
                available=False, status="Held out",
                quota={"Session": session(0, 0), "Weekly": weekly(64, 0.8), "Fable": weekly(30, 0.8)},
                drain={"position": None, "note": "Held out · reserve keeps 75% of its week, 36% left · back in 19h",
                       "out_until": iso(0.8 * DAY)}),
        account("a1c1a0de0000000000000c15", "claude", "Archive", "max", 5.0, models=claude_all, reserve=True,
                quota={"Session": session(0, 0), "Weekly": weekly(12, 4.4), "Fable": weekly(0, 4.4)},
                drain={"position": 5, "note": "Reserve · weekly resets in 4d 10h", "out_until": None}),
        account("a1c2a10000000000000000x1", "xai", "Grok Key", "", None, models=["grok-4.7", "grok-4.7-build-fast"],
                quota={}, resets=None, access_token_expires_at=None,
                auth=None),
    ]
    models = {
        "codex": [{"id": m, "slug": m, "display_name": m.replace("gpt-", "GPT ").replace("-", " ").title().replace("Gpt", "GPT"),
                   "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}] if m.startswith("gpt-6.2") else None,
                   "enabled": m not in ("gpt-5.5-codex", "codex-mini")} for m in CODEX_MODELS],
        "claude": [{"id": m, "display_name": m.replace("claude-", "Claude ").replace("-", " ").title().replace(" 5 5", " 5.5").replace(" 5 2", " 5.2").replace(" 4 5", " 4.5"),
                    "enabled": m not in ("claude-opus-5", "claude-haiku-4-5")} for m in CLAUDE_MODELS],
    }
    snapshot = {
        "accounts": accounts, "models": models, "proxy_ok": True, "updated_at": int(now), "passes_started": 100,
        "passes_done": 100, "auth_tracking_started_at": now - 30 * DAY, "model_revision": '"r1"',
        "trace_storage_ok": True, "last_trace_import": int(now), "hub_name": "PoolPilot", "deferred_oversize_traces": 0,
        "last_catalog_refresh": int(now), "ultrafast_models": ["gpt-6.2-astra"],
        "speed_policy": {"configured": True, "editable": True, "ultrafast_fallback": True},
        "display": {"show_fable": True}, "inference_url": "http://127.0.0.1:8317",
    }
    history = []
    event_id = [1000]

    def add(offset, acct, event, action="reauth", source="web", detail=None):
        event_id[0] += 1
        history.append({"id": event_id[0], "occurred_at": now + offset, "observed_at": now + offset,
                        "account_id": acct["id"], "provider": acct["provider"], "label": acct["label"], "event": event,
                        "action": action, "source": source, "expires_at": None, "detail": detail})

    night, studio, design, research, team = accounts[2], accounts[0], accounts[5], accounts[6], accounts[1]
    add(-3 * HOUR - 840, night, "sign_in_required", "observation", "proxy",
        {"message": "Your refresh token has already been used to generate a new access token.", "code": "refresh_token_reused",
         "last_good_request_at": now - 3 * HOUR - 900, "last_refresh_at": now - 4 * HOUR, "signed_in_at": now - 12 * DAY})
    add(-3 * HOUR, night, "access_token_expired", "observation", "proxy")
    add(-26 * HOUR, studio, "started"); add(-26 * HOUR + 50, studio, "callback_received")
    add(-26 * HOUR + 55, studio, "completed"); add(-26 * HOUR + 56, studio, "sign_in_restored", "observation", "proxy")
    add(-2 * DAY, design, "started", source="menu"); add(-2 * DAY + 80, design, "cancelled", source="menu")
    add(-2 * DAY + 300, design, "started", source="native"); add(-2 * DAY + 330, design, "native_opened", source="native")
    add(-2 * DAY + 380, design, "callback_received", source="native"); add(-2 * DAY + 385, design, "completed", source="native")
    add(-4 * DAY, research, "started", "add"); add(-4 * DAY + 70, research, "completed", "add")
    add(-5 * DAY, team, "started"); add(-5 * DAY + 300, team, "expired")
    for index, acct in enumerate(accounts[:7]):
        add(-(index + 1) * 1700, acct, "token_refreshed", "observation", "proxy")
        add(-(index + 1) * 1700 + 1, acct, "token_expiry_updated", "observation", "proxy")
    # The hub numbers events as it records them, so ids rise with time; newest first, as /api/auth/history returns them.
    history.sort(key=lambda event: event["occurred_at"])
    for number, event in enumerate(history, start=1001):
        event["id"] = number
    event_id[0] = 1000 + len(history)
    history.reverse()
    stats = {"requests": 6467, "errors": 41, "ultrafast": 27, "fallbacks": 0, "bytes": 5629001610}
    return {"snapshot": snapshot, "history": history, "stats": stats, "sessions": {}, "event_id": event_id}


class Hub:
    def __init__(self, public_url):
        self.public_url = public_url
        self.lock = threading.Lock()
        self.mode = "normal"
        self.state = starting_state()

    def find(self, identifier):
        for row in self.state["snapshot"]["accounts"]:
            if row["id"] == identifier:
                return row
        raise KeyError(identifier)

    def bump(self):
        snap = self.state["snapshot"]
        snap["passes_started"] += 1
        snap["passes_done"] += 1
        snap["updated_at"] = int(time.time())
        return snap["passes_done"]

    def record(self, row, event, action, source="web"):
        self.state["event_id"][0] += 1
        self.state["history"].insert(0, {"id": self.state["event_id"][0], "occurred_at": time.time(), "observed_at": time.time(),
                                         "account_id": row["id"] if row else None, "provider": row["provider"] if row else "",
                                         "label": row["label"] if row else "", "event": event, "action": action,
                                         "source": source, "expires_at": None, "detail": None})


def session_view(identifier, session):
    return {"id": identifier, "status": session["status"], "provider": session["provider"], "expires_at": session["expires_at"],
            "account_id": session["account"], "expires_in": max(0, round(session["expires_at"] - time.time(), 1)),
            "action": session["action"], "label": session["label"], "callback_received": session["callback_received"],
            "native_attached": False, "native_error": "", "reason": session["reason"], "duplicate": False}


AUTHORIZE_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Mock {company} sign-in</title>
<style>body{{font:17px -apple-system,system-ui;margin:0;padding:48px 24px;background:#f5f5f7;color:#1d1d1f}}
.card{{background:#fff;border-radius:18px;padding:28px;box-shadow:0 2px 12px #0001;max-width:420px;margin:auto}}
h1{{font-size:24px;margin:0 0 6px}}p{{color:#6e6e73}}a{{display:block;text-align:center;margin-top:14px;padding:14px;border-radius:12px;
text-decoration:none;font-weight:600}}.go{{background:#0071e3;color:#fff}}.no{{background:#e8e8ed;color:#1d1d1f}}</style>
<div class=card><h1>Mock {company}</h1><p>This page stands in for {company}'s sign-in. Continue to sign in as <b>{label}</b>.</p>
<a class=go id=continue href="{ok}">Continue</a><a class=no id=decline href="{no}">Decline</a></div>"""


class Handler(BaseHTTPRequestHandler):
    hub: Hub

    def log_message(self, *_):
        pass

    def respond(self, status, payload, content_type="application/json; charset=utf-8"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self, require_json=True):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if require_json and self.headers.get_content_type() != "application/json":
            raise PermissionError(415)
        return json.loads(self.rfile.read(length) or b"{}")

    def gate(self):
        """Returns False after answering when the scenario says the hub should fail."""
        mode = self.hub.mode
        if mode == "slow":
            time.sleep(6)
        if mode == "forbidden":
            self.respond(403, {"error": "Open PoolPilot from an authorized Tailscale device."})
            return False
        if mode == "unavailable":
            self.respond(503, {"error": "Hub status is temporarily unavailable. Try again shortly."})
            return False
        if mode == "offline":
            self.close_connection = True
            self.connection.close()
            return False
        return True

    def do_GET(self):
        path = urlsplit(self.path)
        query = parse_qs(path.query)
        if path.path == "/mock/authorize":
            identifier = query.get("session", [""])[0]
            session = self.hub.state["sessions"].get(identifier)
            if not session:
                self.respond(404, b"Unknown session", "text/plain")
                return
            base = CALLBACKS[session["provider"]]
            ok = base + "?" + urlencode({"code": "mock-" + secrets.token_hex(6), "state": session["state"]})
            no = base + "?" + urlencode({"error": "access_denied", "state": session["state"]})
            company = "OpenAI" if session["provider"] == "codex" else "Anthropic"
            page = AUTHORIZE_PAGE.format(company=company, label=html.escape(session["label"]), ok=html.escape(ok), no=html.escape(no))
            self.respond(200, page.encode(), "text/html; charset=utf-8")
            return
        if path.path == "/mock/state":
            self.respond(200, {"mode": self.hub.mode})
            return
        if not self.gate():
            return
        with self.hub.lock:
            state = self.hub.state
            if path.path == "/api/status":
                snap = copy.deepcopy(state["snapshot"])
                if self.hub.mode == "proxy_down":
                    snap["proxy_ok"] = False
                if self.hub.mode == "empty":
                    snap["accounts"] = []
                self.respond(200, snap)
            elif path.path == "/api/stats":
                self.respond(200, state["stats"])
            elif path.path == "/api/auth/history":
                account_id = query.get("account", [""])[0]
                before = int(query.get("before", ["0"])[0] or 0)
                rows = [e for e in state["history"] if (not account_id or e["account_id"] == account_id) and (not before or e["id"] < before)]
                self.respond(200, rows[:50])
            elif path.path.startswith("/api/reauth/"):
                identifier = path.path.rsplit("/", 1)[1]
                session = state["sessions"].get(identifier)
                if not session:
                    self.respond(404, {"error": "Sign-in session not found."})
                    return
                self.advance(session)
                self.respond(200, session_view(identifier, session))
            else:
                self.respond(404, {"error": "Not found."})

    def advance(self, session):
        """A received callback turns into a finished sign-in a couple of seconds later, as the proxy would."""
        now = time.time()
        if session["status"] == "wait" and now > session["expires_at"]:
            session["status"] = "expired"
        if session["status"] == "wait" and session["callback_received"] and now - session["callback_at"] > 2.5:
            if session["reason"] == "provider_declined":
                session["status"] = "error"
                return
            session["status"] = "ok"
            if session["account"]:
                row = self.hub.find(session["account"])
                row.update(requires_sign_in=False, available=True, status="active", sign_in_required_at=None,
                           access_token_expires_at=iso(10 * DAY))
                if row.get("auth"):
                    row["auth"].update(requires_sign_in=False, sign_in_required_since=None, last_sign_in_at=now,
                                       last_reauthenticated_at=now, access_token_expires_at=now + 10 * DAY,
                                       reauth_count_30d=(row["auth"].get("reauth_count_30d") or 0) + 1)
                if session["provider"] == "codex" and not row["quota"]:
                    row["quota"] = {"Weekly": {"used": 0, "reset": iso(7 * DAY)}}
            else:
                identifier = secrets.token_hex(12)
                row = account(identifier, session["provider"], session["label"], "pro" if session["provider"] == "codex" else "max", 20.0,
                              models=CODEX_MODELS[:6] if session["provider"] == "codex" else CLAUDE_MODELS[:5],
                              quota={"Weekly": {"used": 0, "reset": iso(7 * DAY)}})
                self.hub.state["snapshot"]["accounts"].append(row)
                session["account"] = identifier
            self.hub.record(row, "completed", session["action"])
            self.hub.bump()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/mock/scenario":
            self.hub.mode = self.body(require_json=False).get("mode", "normal")
            self.respond(200, {"mode": self.hub.mode})
            return
        if path == "/mock/reset":
            with self.hub.lock:
                self.hub.state = starting_state()
                self.hub.mode = "normal"
            self.respond(200, {"reset": True})
            return
        if not self.gate():
            return
        if self.headers.get("Origin") != self.hub.public_url:
            self.respond(403, {"error": "Open the dashboard at its configured public URL before making changes."})
            return
        try:
            body = self.body()
        except PermissionError:
            self.respond(415, {"error": "Expected a JSON request with Content-Type application/json."})
            return
        with self.hub.lock:
            try:
                self.respond(*self.action(path, body))
            except KeyError:
                self.respond(404, {"error": "Account not found."})

    def action(self, path, body):
        hub, state = self.hub, self.hub.state
        snap = state["snapshot"]
        parts = path.strip("/").split("/")
        if path == "/api/refresh":
            return 202, {"queued": True, "settle": hub.bump()}
        if path == "/api/display":
            if not isinstance(body.get("show_fable"), bool):
                return 400, {"error": "The Fable limit setting must be true or false."}
            snap["display"]["show_fable"] = body["show_fable"]
            return 200, {"show_fable": body["show_fable"]}
        if path == "/api/speed-policy":
            if not isinstance(body.get("ultrafast_fallback"), bool):
                return 400, {"error": "The Ultrafast fallback setting must be true or false."}
            snap["speed_policy"]["ultrafast_fallback"] = body["ultrafast_fallback"]
            return 200, {"ultrafast_fallback": body["ultrafast_fallback"], "enabled": body["ultrafast_fallback"]}
        if path == "/api/models":
            if body.get("revision") != snap["model_revision"]:
                return 409, {"error": "The model list changed on another device."}
            for model in snap["models"].get(body.get("provider"), []):
                if (model.get("slug") or model["id"]) == body.get("id"):
                    model["enabled"] = bool(body.get("enabled"))
                    snap["model_revision"] = '"r%d"' % (int(snap["model_revision"].strip('"r')) + 1)
                    return 200, {"revision": snap["model_revision"], "enabled": model["enabled"]}
            return 404, {"error": "Model not found."}
        if path == "/api/accounts/add":
            if body.get("provider") not in CALLBACKS:
                return 400, {"error": "Choose Codex or Claude."}
            label = str(body.get("label") or "").strip()
            if not label:
                return 400, {"error": "Give the account a name."}
            return 200, self.start_session(None, body["provider"], label, "add")
        if len(parts) == 4 and parts[:2] == ["api", "accounts"]:
            row = hub.find(parts[2])
            if parts[3] == "pause":
                if not isinstance(body.get("paused"), bool):
                    return 400, {"error": "The paused setting must be true or false."}
                row["enabled"] = not body["paused"]
                row["paused"] = body["paused"]
                row["status"] = "Paused" if body["paused"] else "active"
                row["available"] = not body["paused"] and not row["requires_sign_in"]
                return 200, {"id": row["id"], "paused": body["paused"], "settle": hub.bump()}
            if parts[3] == "reserve":
                if not isinstance(body.get("reserve"), bool):
                    return 400, {"error": "The reserve setting must be true or false."}
                row["reserve"] = body["reserve"]
                return 200, {"id": row["id"], "reserve": body["reserve"], "settle": hub.bump()}
            if parts[3] == "reset":
                kind = body.get("kind") or "standard"
                if row["requires_sign_in"]:
                    return 409, {"error": f"Sign in to {row['label']} again before using a reset."}
                bank = row.get("fable_resets" if kind == "fable" else "resets") or {}
                if not bank.get("available"):
                    return 409, {"error": f"{row['label']} has no {'Fable' if kind == 'fable' else 'banked'} resets."}
                time.sleep(1.2)
                bank["available"] -= 1
                if kind == "fable":
                    for name in list(row["quota"]):
                        if name.lower().startswith("fable"):
                            row["quota"][name]["used"] = 0
                    if bank.get("clears_session") and "Session" in row["quota"]:
                        row["quota"]["Session"] = {"used": 0, "reset": None}
                    message = f"Used a Fable reset on {row['label']}. Fable is back to full."
                else:
                    for window in row["quota"].values():
                        window["used"] = 0
                    row["available"], row["status"] = True, "active"
                    message = f"Used a banked reset on {row['label']}. Its limits are back to full."
                return 200, {"id": row["id"], "ok": True, "available": bank["available"], "next_expiry": bank.get("next_expiry"),
                             "message": message, "settle": hub.bump()}
            if parts[3] == "reauth":
                if row["provider"] not in CALLBACKS:
                    return 400, {"error": "Only Codex and Claude accounts sign in through PoolPilot."}
                return 200, self.start_session(row["id"], row["provider"], row["label"], "reauth")
        if len(parts) == 4 and parts[:2] == ["api", "reauth"]:
            session = state["sessions"].get(parts[2])
            if not session:
                return 404, {"error": "Sign-in session not found."}
            if parts[3] == "cancel":
                if session["status"] == "wait":
                    session["status"] = "cancelled"
                    hub.record(hub.find(session["account"]) if session["account"] else None, "cancelled", session["action"])
                return 200, session_view(parts[2], session)
            if parts[3] == "callback":
                redirect = str(body.get("redirect_url") or "")
                query = parse_qs(urlsplit(redirect).query)
                if not redirect.startswith(CALLBACKS[session["provider"]]) or query.get("state") != [session["state"]]:
                    return 400, {"error": "This callback does not match the sign-in session."}
                if session["status"] == "wait" and not session["callback_received"]:
                    session["callback_received"] = True
                    session["callback_at"] = time.time()
                    if query.get("error"):
                        session["reason"] = "provider_declined"
                return 200, session_view(parts[2], session)
        return 404, {"error": "Not found."}

    def start_session(self, account_id, provider, label, action):
        identifier = secrets.token_urlsafe(32)[:43]
        session = {"provider": provider, "label": label, "account": account_id, "action": action, "status": "wait",
                   "state": secrets.token_urlsafe(16), "expires_at": time.time() + 300, "callback_received": False,
                   "callback_at": 0, "reason": ""}
        self.hub.state["sessions"][identifier] = session
        row = self.hub.find(account_id) if account_id else {"id": None, "provider": provider, "label": label}
        self.hub.record(row, "started", action)
        url = f"{self.hub.public_url}/mock/authorize?" + urlencode({"session": identifier})
        return {**session_view(identifier, session), "url": url}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8719)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    Handler.hub = Hub(f"http://{args.host}:{args.port}")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Mock PoolPilot hub on http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
