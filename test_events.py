import json
import os
import stat
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

from dashboard import FALLBACK_SQL, NOISE_SQL, Dashboard, burn_window, claude_windows, is_fallback, live_window


class FakeDB:
    def __init__(self, rows):
        self.result = rows
        self.calls = []

    def rows(self, sql, params=None):
        self.calls.append((sql, params))
        return self.result


class FakeHistory:
    def __init__(self, alerts=()):
        self.items = list(alerts)

    def alerts(self, since):
        return [item for item in self.items if item["observed_at"] > since]


def account(label, **fields):
    return {"id": label.lower() * 3, "label": label, "provider": "codex", "enabled": True, "available": True,
            "reserve": False, "requires_sign_in": False, "ultrafast": False, "status": "active", **fields}


def dashboard(rows=(), accounts=(), alerts=(), config=None):
    app = object.__new__(Dashboard)
    app.config = {"public_url": "https://hub.example:8319", **(config or {})}
    app.db = FakeDB(list(rows))
    app.labels = {"fd.json": {"label": "FD_MF", "ultrafast": True}, "ib.json": {"label": "IB-AI"}}
    app.lock = Lock()
    app.speed_lock = Lock()
    app.tailnet_lock = Lock()
    app.tailnet_names = {"100.77.42.88": {"name": "Studio", "os": "macOS", "self": False}}
    app.tailnet_checked = float("inf")
    app.ingest_ok = True
    app.ingest_passes = deque(maxlen=100)
    app.last_ingest_success = time.time()
    app.storage_space = None
    app.disk_checked = 0.0
    app.auth_history = FakeHistory(alerts)
    app.snapshot = {"proxy_ok": True, "updated_at": 1, "accounts": list(accounts), "models": {}}
    app.request_fidelity = lambda force=False: None  # RequestFidelityTest covers the real query
    app.speeds_ready = False
    app.speed_report_cache = (0.0, None)
    app.token_burn_cache = (0.0, None)
    app.live_burn_cache = (0.0, None)
    app.live_burn_lock = Lock()
    app.open_turn_files = {}
    app.logs = Path("/nonexistent/poolpilot-logs")
    app.error_reasons = {}
    app.trace = lambda identifier: None
    return app


def trace(trace_id, status=200, requested="ultrafast", effective="priority", account_name="ib.json", ingested=None):
    now = ingested or time.time()
    return {"trace_id": trace_id, "started_ms": int((now - 30) * 1000), "ingested_ms": int(now * 1000), "status": status,
            "method": "POST", "path": "/v1/responses", "model": "gpt-6.1-sol", "provider": "codex",
            "account": account_name, "requested_tier": requested, "effective_tier": effective,
            "client_ip": "100.77.42.88", "user_agent": "codex-tui/0.154.0"}


FLOOR = ("Claude Code 2.1.280 does not support this model; version 2.1.290 or newer is required. "
         "Run 'claude update', or update the Claude desktop app, then try again.")


class FableLimitTest(unittest.TestCase):
    def test_weekly_scoped_rows_read_as_their_model_and_the_toggle_defaults_on(self):
        body = {"five_hour": {"utilization": 12.0, "resets_at": "2026-11-18T20:00:00Z"},
                "seven_day": {"utilization": 40.0, "resets_at": "2026-11-22T00:00:00Z"},
                "limits": [{"kind": "session", "percent": 12.0, "resets_at": None},
                           {"kind": "weekly_scoped", "group": "weekly", "percent": 63.0,
                            "resets_at": "2026-11-21T00:00:00Z", "scope": {"model": {"display_name": "Fable"}}},
                           {"kind": "weekly_scoped", "scope": {"surface": {"display_name": "Cowork"}}},
                           {"kind": "weekly_scoped", "scope": None}, "junk"]}
        windows = claude_windows(body)
        self.assertEqual(windows["Fable"], {"utilization": 63.0, "resets_at": "2026-11-21T00:00:00Z"})
        self.assertEqual(sorted(name for name, window in windows.items() if window), ["Fable", "Session", "Weekly"])
        self.assertEqual(claude_windows({"limits": "nope"})["Weekly"], None)
        with tempfile.TemporaryDirectory() as directory:
            app = dashboard()
            app.display_file = Path(directory) / "display.json"
            self.assertEqual(app.display(), {"show_fable": True})
            self.assertEqual(app.set_display(False), {"show_fable": False})
            app.passes_started = app.passes_done = 0
            app.policy = SimpleNamespace(read=lambda: ({}, "r1"))
            app.auth_history.summary = lambda: ({}, None)
            app.last_import = app.deferred_oversize_traces = app.last_catalog_refresh = None
            app.config["inference_url"] = "http://hub:8317"
            self.assertEqual(app.status()["display"], {"show_fable": False})
            self.assertEqual(app.set_display(True), {"show_fable": True})
            with self.assertRaises(ValueError):
                app.set_display("off")
            app.display_file.write_text("not json")
            self.assertEqual(app.display(), {"show_fable": True})


class EventsTest(unittest.TestCase):

    def test_feed_explains_fallbacks_errors_and_sign_ins_in_plain_sentences(self):
        now = time.time()
        rows = [trace("a" * 64, ingested=now - 5), trace("b" * 64, status=429, requested="", effective="", ingested=now - 10)]
        alerts = [{"id": 7, "occurred_at": now - 60, "observed_at": now - 20, "provider": "codex",
                   "label": "FD_MF", "event": "sign_in_required"}]
        accounts = [account("FD_MF", ultrafast=True, available=False, requires_sign_in=True), account("IB-AI")]
        feed = dashboard(rows, accounts, alerts).events(now - 3600)
        fallback, error, signin = feed["events"]
        self.assertEqual((fallback["kind"], fallback["severity"], fallback["served_speed"]), ("speed_fallback", "warning", "Fast"))
        self.assertEqual(fallback["message"], "Ultrafast request for gpt-6.1-sol ran as Fast on IB-AI because FD_MF "
                                              "couldn't take it. It still succeeded (Codex CLI on Studio).")
        self.assertEqual(fallback["url"], "https://hub.example:8319/#traces/" + "a" * 64)
        self.assertEqual((error["kind"], error["status"], error["fallback"]), ("request_error", 429, False))
        self.assertIn("failed with HTTP 429 on IB-AI", error["message"])
        self.assertEqual((signin["id"], signin["message"]), ("auth:7", "FD_MF (Codex) needs to sign in again."))
        self.assertAlmostEqual(feed["cursor"], now - 5, places=2)
        kinds = [issue["kind"] for issue in feed["open_issues"]]
        self.assertEqual(kinds, ["sign_in_required", "ultrafast_degraded"])
        self.assertIn("running as Fast", feed["open_issues"][1]["message"])
        self.assertNotIn(".json", json.dumps(feed))


    def test_after_a_restart_the_reason_is_read_back_from_storage_within_a_budget(self):
        import dashboard as module
        rows = [{**trace(f"{index:064d}", status=400), "provider": "claude", "model": "claude-fable-5-2",
                 "user_agent": "claude-cli/2.1.322 (external, mcp)"} for index in range(module.STORED_REASON_READS + 3)]
        app = dashboard(rows)
        reads = []
        stored = ("=== RESPONSE ===\nStatus: 400\n\n" + json.dumps({"type": "error", "error": {"message": FLOOR}}))
        app.trace = lambda identifier: reads.append(identifier) or {"trace": stored}
        kinds = [event["kind"] for event in app.events(0)["events"]]
        self.assertEqual(len(reads), module.STORED_REASON_READS)
        self.assertEqual(kinds.count("client_version_rejected"), module.STORED_REASON_READS)
        self.assertEqual(kinds.count("request_error"), 3)
        app.events(0)
        self.assertEqual(len(reads), module.STORED_REASON_READS + 3, "only the three still unknown are read")
        self.assertEqual(len(app.error_reasons), module.STORED_REASON_READS + 3)


class RequestFidelityTest(unittest.TestCase):
    def sums(self, **windows):
        row = {"since": "1793800000"}
        for key in ("7d", "30d"):
            values = windows.get(key, {})
            for column in ("turns", "changed_turns", "speed_changed", "model_changed", "effort_changed",
                           "ultrafast_turns", "ultrafast_fallbacks"):
                row[f"{column}_{key}"] = str(values.get(column, 0))
        return row

    def app(self, row):
        app = dashboard([row])
        del app.request_fidelity
        app.fidelity_cache = (0.0, None)
        return app

    def test_percentages_messages_and_cache(self):
        week = {"turns": 5906, "changed_turns": 41, "speed_changed": 41, "ultrafast_turns": 389, "ultrafast_fallbacks": 41}
        app = self.app(self.sums(**{"7d": week, "30d": week}))
        result = app.request_fidelity()
        window = result["windows"]["7d"]
        self.assertEqual((window["percent"], window["ultrafast_percent"], window["fell_back"]), (0.7, 10.5, 41))
        self.assertEqual(window["message"], "0.7% of requests in the last 7 days (41 of 5,906) didn't run as asked: "
                                            "41 at another speed. 10.5% of Ultrafast requests (41 of 389) ran as Fast.")
        self.assertEqual(result["since"], 1793800000)
        self.assertIn("FINAL", app.db.calls[0][0])
        app.request_fidelity()
        self.assertEqual(len(app.db.calls), 1)


class SpeedReportTest(unittest.TestCase):
    def row(self, requested, served, **windows):
        row = {"provider": "codex", "model": "gpt-6.1-sol", "requested_speed": requested}
        for key in ("24h", "7d"):
            values = windows.get(key, {})
            for column in ("turns", "gen_tokens", "gen_ms", "tokens", "total_ms"):
                row[f"{column}_{key}"] = str(values.get(column, 0))
            row[f"ttft_{key}"] = values.get("ttft", "nan")
        return row

    def test_rates_are_token_weighted_and_say_what_was_served(self):
        week = {"turns": 120, "gen_tokens": 30000, "gen_ms": 1000000, "tokens": 30000, "total_ms": 2000000, "ttft": 9034.0}
        app = dashboard([self.row("ultrafast", "standard", **{"7d": week}),
                         self.row("standard", "standard", **{"24h": {"turns": 3}}),
                         self.row("fast", "fast", **{"24h": {"turns": 2, "tokens": 900, "total_ms": 9000},
                                                     "7d": {"turns": 2, "tokens": 900, "total_ms": 9000}})])
        app.speeds_ready = True
        groups = app.optional_speed_report()["groups"]
        self.assertEqual(len(groups), 2, "groups with no turns in 7 days are left out")
        slow, fast = groups
        self.assertEqual(slow["windows"]["7d"], {"turns": 120, "tps": 30.0, "end_to_end_tps": 15.0, "ttft_ms": 9034})
        self.assertIsNone(slow["windows"]["24h"]["tps"])
        self.assertEqual(slow["message"], "gpt-6.1-sol (Ultrafast): 30.0 tokens/s over 120 turns in the last 7 days.")
        self.assertEqual(fast["message"], "gpt-6.1-sol (Fast): 100.0 tokens/s end to end over 2 turns in the last 7 days.")
        self.assertIsNone(fast["windows"]["7d"]["ttft_ms"])
        self.assertIn("FINAL", app.db.calls[0][0])
        app.optional_speed_report()
        self.assertEqual(len(app.db.calls), 1, "cached")


class TokenBurnTest(unittest.TestCase):
    NOW = 1793800000
    DAY = 86400

    def row(self, first_at, **windows):
        row = {"now": self.NOW, "first_at": first_at}
        for key in ("1h", "24h", "7d", "30d"):
            turns, tokens, reasoning, *inputs = windows.get(key, (0, 0, 0))
            used, cached = inputs or (0, 0)
            row.update({f"turns_{key}": str(turns), f"output_tokens_{key}": str(tokens),
                        f"reasoning_tokens_{key}": str(reasoning), f"input_tokens_{key}": str(used),
                        f"cached_input_tokens_{key}": str(cached)})
        return row

    def test_established_pool_divides_by_the_full_window_and_extrapolates_the_hour(self):
        app = dashboard([self.row(self.NOW - 90 * self.DAY, **{"1h": (4, 1000, 400), "24h": (50, 48000, 12000, 952000, 900000),
                                                               "7d": (300, 700000, 0), "30d": (900, 3000000, 0)})])
        app.speeds_ready = True
        result = app.optional_token_burn()
        windows = result["windows"]
        self.assertEqual([windows[key]["per_day"] for key in ("1h", "24h", "7d", "30d")],
                         [24000, 1000000, 100000, 100000])
        self.assertEqual((windows["24h"]["input_tokens_per_day"], windows["24h"]["cached_input_tokens_per_day"],
                          windows["24h"]["output_tokens_per_day"]), (952000, 900000, 48000))
        self.assertEqual(windows["1h"]["reasoning_tokens_per_day"], 9600)
        self.assertFalse(any(window["since_setup"] for window in windows.values()))
        self.assertEqual(windows["24h"]["message"],
                         "1,000,000 tokens a day over the last 24 hours: 952,000 input (900,000 cached) and 48,000 "
                         "output (12,000 reasoning) in 50 turns.")
        sql = app.db.calls[0][0]
        self.assertIn("FINAL", sql)
        self.assertIn("min(started_at)", sql)
        app.optional_token_burn()
        self.assertEqual(len(app.db.calls), 1, "cached")


if __name__ == "__main__":
    unittest.main()
