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


class SpeedPolicyTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "tier-policy.json"

    def test_fallback_defaults_on_and_toggle_preserves_the_rest_of_the_policy(self):
        self.path.write_text(json.dumps({"ultrafast_auth_id": "fd", "fast_auth_ids": ["a"]}))
        app = dashboard(config={"tier_policy_file": str(self.path)})
        self.assertEqual(app.speed_policy(), {"configured": True, "editable": True, "ultrafast_fallback": True})
        self.assertFalse(app.set_ultrafast_fallback(False)["ultrafast_fallback"])
        self.assertEqual(json.loads(self.path.read_text()),
                         {"ultrafast_auth_id": "fd", "fast_auth_ids": ["a"], "ultrafast_fallback": False})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertTrue(app.set_ultrafast_fallback(True)["ultrafast_fallback"])
        with self.assertRaises(ValueError):
            app.set_ultrafast_fallback("yes")

    def test_missing_or_incomplete_policy_is_not_editable(self):
        self.assertFalse(dashboard().speed_policy()["editable"])
        self.path.write_text("{}")
        app = dashboard(config={"tier_policy_file": str(self.path)})
        self.assertEqual(app.speed_policy(), {"configured": False, "editable": False, "ultrafast_fallback": False})
        with self.assertRaises(ValueError):
            app.set_ultrafast_fallback(True)


class EventsTest(unittest.TestCase):
    def test_fallback_detection(self):
        self.assertTrue(is_fallback({"requested_tier": "ultrafast", "effective_tier": "priority", "account": "x"}))
        self.assertTrue(is_fallback({"requested_tier": "ultrafast", "effective_tier": "", "account": "x"}))
        self.assertFalse(is_fallback({"requested_tier": "ultrafast", "effective_tier": "ultrafast", "account": "x"}))
        self.assertFalse(is_fallback({"requested_tier": "ultrafast", "effective_tier": "", "account": ""}))
        self.assertFalse(is_fallback({"requested_tier": "priority", "effective_tier": "priority", "account": "x"}))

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

    def test_paused_accounts_raise_no_issues_until_a_whole_pool_is_paused(self):
        paused = dict(enabled=False, paused=True, available=False)
        app = dashboard(accounts=[account("FD_MF", ultrafast=True, requires_sign_in=True, **paused), account("IB-AI")])
        self.assertEqual(app.open_issues(app.snapshot), [])
        app = dashboard(accounts=[account("FD_MF", **paused), account("IB-AI", **paused),
                                  account("Grok", provider="xai", **paused)])
        issues = app.open_issues(app.snapshot)
        self.assertEqual([(issue["kind"], issue["provider"]) for issue in issues], [("provider_down", "codex")])
        self.assertEqual(issues[0]["message"], "Codex has every account paused, so Codex requests are failing.")

    def test_an_account_the_hub_holds_out_on_purpose_raises_no_issue(self):
        app = dashboard(accounts=[account("Main", provider="claude", available=False, status="Held out"),
                                  account("ai", provider="claude"), account("IB-AI")])
        self.assertEqual(app.open_issues(app.snapshot), [])

    def test_cursor_is_bounded_to_a_week_and_queries_ingestion_time(self):
        app = dashboard()
        feed = app.events(0, 100000)
        sql, params = app.db.calls[0]
        self.assertIn("ingested_at > fromUnixTimestamp64Milli({since:Int64})", sql)
        self.assertGreater(params["since"], (time.time() - 7 * 86400 - 5) * 1000)
        self.assertEqual(params["limit"], 500)
        self.assertEqual(feed["events"], [])

    def test_hang_ups_and_path_probes_are_not_alerts(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE t (name, status, model, provider, account, requested_tier, effective_tier)")
        db.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("probe", 404, "", "", "", "", ""), ("hang-up", 499, "claude-opus-5-5", "claude", "fb.json", "", ""),
            ("model 404", 404, "gpt-6.1-sol", "codex", "ib.json", "", ""), ("rate limit", 429, "gpt-6.1-sol", "codex", "ib.json", "", ""),
            ("fallback", 200, "gpt-6.1-sol", "codex", "ib.json", "ultrafast", "priority"), ("fine", 200, "x", "codex", "ib.json", "", "")])
        reported = [row[0] for row in db.execute(
            f"SELECT name FROM t WHERE ((status >= 400 AND NOT ({NOISE_SQL})) OR ({FALLBACK_SQL})) ORDER BY rowid")]
        self.assertEqual(reported, ["model 404", "rate limit", "fallback"])
        app = dashboard()
        app.events(0, 10)
        self.assertIn(f"(status >= 400 AND NOT ({NOISE_SQL}))", app.db.calls[0][0])

    def test_version_floor_refusal_blames_the_hub_when_the_client_is_new_enough(self):
        row = {**trace("d" * 64, status=400, requested="", effective=""), "provider": "claude",
               "model": "claude-fable-5-2", "user_agent": "claude-cli/2.1.322 (external, t3-code, agent-sdk/0.3.284)"}
        app = dashboard([row], [account("IB-AI")])
        app.error_reasons["d" * 64] = FLOOR
        event = app.events(0)["events"][0]
        self.assertEqual(event["kind"], "client_version_rejected")
        self.assertEqual((event["presented_version"], event["required_version"]), ("2.1.280", "2.1.290"))
        self.assertIn("Anthropic refused claude-fable-5-2 for Claude Code on Studio", event["message"])
        self.assertIn("The client runs 2.1.322", event["message"])
        self.assertIn('add "t3-code" to claude-header-defaults.native-entrypoints', event["message"])

    def test_version_floor_refusal_asks_an_old_client_to_update(self):
        row = {**trace("e" * 64, status=400), "provider": "claude", "model": "claude-fable-5-2",
               "user_agent": "claude-cli/2.1.250 (external, cli)"}
        app = dashboard([row])
        app.error_reasons["e" * 64] = FLOOR.replace("2.1.280", "2.1.250")
        message = app.events(0)["events"][0]["message"]
        self.assertIn("The client runs 2.1.250: update Claude Code there.", message)
        self.assertNotIn("hub", message)

    def test_version_floor_refusal_for_a_non_claude_code_client_points_at_the_proxy(self):
        row = {**trace("f" * 64, status=400), "provider": "claude", "model": "claude-fable-5-2",
               "user_agent": "curl/8.7.1"}
        app = dashboard([row])
        app.error_reasons["f" * 64] = FLOOR
        self.assertIn("upgrade CLIProxyAPI", app.events(0)["events"][0]["message"])

    def test_other_errors_carry_the_providers_message(self):
        app = dashboard([trace("a" * 64, status=429)], [account("IB-AI")])
        app.error_reasons["a" * 64] = "Rate limit reached."
        event = app.events(0)["events"][0]
        self.assertEqual((event["kind"], event["reason"]), ("request_error", "Rate limit reached."))
        self.assertTrue(event["message"].endswith('(Codex CLI on Studio). The provider said: "Rate limit reached."'))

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

    def test_saved_failures_keep_their_reason_and_the_store_stays_bounded(self):
        app = dashboard()
        raw = (b"=== RESPONSE ===\nStatus: 400\nContent-Type: application/json\n\n"
               b'{"type":"error","error":{"type":"invalid_request_error","message":"' + FLOOR.encode() + b'"}}\n')
        app.on_trace({"trace_id": "x", "status": 400}, raw, 0)
        app.on_trace({"trace_id": "ok", "status": 200}, raw, 0)
        self.assertEqual(app.error_reasons, {"x": FLOOR})
        import dashboard as module
        for index in range(module.ERROR_REASONS_KEPT + 5):
            app.on_trace({"trace_id": str(index), "status": 400}, raw, 0)
        self.assertEqual(len(app.error_reasons), module.ERROR_REASONS_KEPT)
        self.assertNotIn("x", app.error_reasons)

    def test_failed_fallback_is_reported_as_an_error_that_mentions_the_fallback(self):
        feed = dashboard([trace("c" * 64, status=500)], [account("IB-AI")]).events(0)
        self.assertEqual(feed["events"][0]["kind"], "request_error")
        self.assertIn("after falling back from Ultrafast to Fast", feed["events"][0]["message"])

    def test_storage_outage_is_reported_not_hidden(self):
        app = dashboard()
        app.last_ingest_success = time.time() - 300
        app.record_ingest(False)
        app.db.rows = lambda *args: (_ for _ in ()).throw(OSError("down"))
        feed = app.events(0)
        self.assertFalse(feed["traces_ok"])
        self.assertEqual(feed["open_issues"][0]["kind"], "traces_unavailable")

    def test_storage_that_fails_intermittently_is_still_reported(self):
        app = dashboard()
        start = time.time()
        for index in range(40):
            app.record_ingest(index % 3 != 0, now=start + index * 3)
        self.assertEqual(app.trace_health(start + 120), "flaky")
        issue = next(item for item in app.open_issues(app.snapshot) if item["kind"] == "traces_unavailable")
        self.assertEqual(issue["severity"], "warning")
        for index in range(100):
            app.record_ingest(True, now=start + 200 + index * 3)
        self.assertEqual(app.trace_health(start + 500), "ok")
        self.assertEqual(app.trace_health(start + 500 + 121), "failing", "no successful save for two minutes")

    def test_low_trace_disk_is_reported(self):
        app = dashboard()
        app.db.result = [{"free_space": "6000000000", "total_space": "63000000000"}]
        app.check_storage_space(now=1000)
        issue = next(item for item in app.open_issues(app.snapshot) if item["kind"] == "trace_storage_low")
        self.assertEqual(issue["severity"], "warning")
        self.assertIn("90% full", issue["message"])
        app.storage_space = (2 * 2**30, 63 * 2**30)
        self.assertEqual(next(item for item in app.open_issues(app.snapshot) if item["kind"] == "trace_storage_low")["severity"], "error")
        app.storage_space = (30 * 2**30, 63 * 2**30)
        self.assertNotIn("trace_storage_low", [item["kind"] for item in app.open_issues(app.snapshot)])

    def test_account_not_served_at_ultrafast_is_an_open_issue(self):
        slow = {"verdict": "not_delivering", "tok_s": 50.2, "model": "gpt-6.2-sol", "checked_at": 1}
        good = {"verdict": "delivering", "tok_s": 281.0, "model": "gpt-6.2-sol", "checked_at": 1}
        app = dashboard(accounts=[account("FD_MF", ultrafast=True, ultrafast_check=slow),
                                  account("Main", ultrafast=True, ultrafast_check=good), account("IB-AI")])
        issue, = app.open_issues(app.snapshot)
        self.assertEqual((issue["kind"], issue["account"], issue["severity"]), ("ultrafast_not_delivered", "FD_MF", "warning"))
        self.assertEqual(issue["message"], "FD_MF isn't getting Ultrafast from OpenAI: its last check ran at 50 tokens "
                                           "a second on gpt-6.2-sol. Ultrafast requests go to Main until a check passes.")
        app = dashboard(accounts=[account("FD_MF", ultrafast=True, ultrafast_check=slow),
                                  account("Main", ultrafast=True, ultrafast_check=slow)])
        self.assertEqual([issue["account"] for issue in app.open_issues(app.snapshot)], ["FD_MF", "Main"])
        self.assertIn("Ultrafast requests run as Fast until a check passes.", app.open_issues(app.snapshot)[0]["message"])
        # A paused account raises nothing.
        app = dashboard(accounts=[account("FD_MF", ultrafast=True, ultrafast_check=slow, enabled=False, paused=True,
                                          available=False), account("IB-AI")])
        self.assertEqual(app.open_issues(app.snapshot), [])

    def test_strict_mode_says_requests_are_rejected(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "policy.json"
        path.write_text(json.dumps({"ultrafast_auth_id": "fd", "ultrafast_fallback": False}))
        app = dashboard(accounts=[account("FD_MF", ultrafast=True, available=False), account("IB-AI")],
                        config={"tier_policy_file": str(path)})
        issue = app.open_issues(app.snapshot)[-1]
        self.assertEqual((issue["kind"], issue["fallback"]), ("ultrafast_degraded", False))
        self.assertIn("being rejected", issue["message"])

    def test_trace_rows_carry_the_served_speed_of_a_fallback(self):
        app = dashboard()
        row = app.describe_trace({**trace("d" * 64), "account": "ib.json"})
        self.assertEqual(row["fallback"], "Fast")
        self.assertEqual(app.describe_trace({**trace("e" * 64, effective="ultrafast")})["fallback"], "")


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

    def test_empty_and_clean_windows(self):
        result = self.app(self.sums(**{"7d": {"turns": 12}, "30d": {"turns": 12}})).request_fidelity()
        self.assertEqual(result["windows"]["7d"]["message"],
                         "All 12 requests in the last 7 days ran at the speed, model and effort they asked for.")
        empty = self.app(self.sums()).request_fidelity()
        self.assertIsNone(empty["since"])
        self.assertIsNone(empty["windows"]["30d"]["percent"])
        self.assertEqual(empty["windows"]["30d"]["message"], "No requests reached a provider in the last 30 days.")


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

    def test_no_table_yet_means_no_report(self):
        self.assertIsNone(dashboard().optional_speed_report())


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

    def test_young_pool_averages_over_the_time_since_its_first_turn(self):
        app = dashboard([self.row(self.NOW - 3 * self.DAY, **{"24h": (10, 50000, 0), "7d": (30, 150000, 0),
                                                              "30d": (30, 150000, 0)})])
        app.speeds_ready = True
        windows = app.token_burn()["windows"]
        self.assertEqual((windows["24h"]["per_day"], windows["24h"]["since_setup"]), (50000, False))
        for key in ("7d", "30d"):
            self.assertEqual((windows[key]["per_day"], windows[key]["covered_seconds"], windows[key]["since_setup"]),
                             (50000, 3 * self.DAY, True))
        self.assertEqual(windows["30d"]["message"], "50,000 tokens a day over the 3 days since recording started: "
                                                    "0 input (0 cached) and 150,000 output (0 reasoning) in 30 turns.")
        self.assertEqual(windows["1h"]["per_day"], 0, "an idle hour is a zero rate, not missing")

    def test_a_pool_minutes_old_is_averaged_over_at_least_an_hour(self):
        window = burn_window(30 * self.DAY, {"output_tokens": 2000}, 3, self.NOW - 600, self.NOW)
        self.assertEqual((window["covered_seconds"], window["per_day"], window["since_setup"]), (3600, 48000, True))
        hour = burn_window(3600, {"output_tokens": 2000}, 3, self.NOW - 600, self.NOW)
        self.assertEqual((hour["per_day"], hour["since_setup"]), (48000, False))
        skewed = burn_window(86400, {"output_tokens": 100}, 1, self.NOW + 60, self.NOW)
        self.assertEqual(skewed["covered_seconds"], 3600, "a first turn in the future can't divide by zero")

    def test_no_turns_recorded_means_no_rate(self):
        app = dashboard([self.row(0)])
        app.speeds_ready = True
        result = app.token_burn()
        self.assertIsNone(result["first_at"])
        for window in result["windows"].values():
            self.assertEqual((window["per_day"], window["covered_seconds"], window["tokens"]), (None, None, 0))
        self.assertEqual(result["windows"]["7d"]["message"],
                         "No tokens recorded yet. Daily averages start with the first completed request.")

    def test_unavailable_storage_means_no_report_rather_than_an_error(self):
        self.assertIsNone(dashboard().optional_token_burn(), "turn table not created yet")

        class Down(FakeDB):
            def rows(self, sql, params=None):
                raise OSError("connection refused")
        app = dashboard()
        app.db = Down([])
        app.speeds_ready = True
        self.assertIsNone(app.optional_token_burn())


class LiveBurnTest(unittest.TestCase):
    def turn(self, asked_ms, used, output, cached=0, reasoning=0):
        return {"key": (asked_ms, used, output), "input_tokens": used, "cached_input_tokens": cached,
                "output_tokens": output, "reasoning_tokens": reasoning}

    def test_tokens_a_second_count_a_turn_in_both_sources_once(self):
        stored = [self.turn(1000, 60000, 300, cached=50000, reasoning=100), self.turn(2000, 30000, 600)]
        unpublished = [self.turn(2000, 30000, 600), self.turn(3000, 1000, 100)]
        window = live_window(stored, unpublished, 300)
        self.assertEqual((window["turns"], window["open_session_turns"], window["tokens"]), (3, 1, 92000))
        self.assertEqual((window["per_second"], window["input_tokens_per_second"],
                          window["cached_input_tokens_per_second"], window["output_tokens_per_second"]),
                         (306.7, 303.3, 166.7, 3.3))
        self.assertEqual(window["message"], "306.7 tokens a second over the last 5 minutes: 303.3 input (166.7 cached) "
                                            "and 3.3 output, from 3 turns, 1 of them in sessions still open.")

    def test_an_idle_pool_is_a_zero_rate(self):
        window = live_window([], [], 300)
        self.assertEqual((window["per_second"], window["turns"]), (0.0, 0))
        self.assertEqual(window["message"], "0.0 tokens a second over the last 5 minutes: 0.0 input (0.0 cached) "
                                            "and 0.0 output, from 0 turns.")

    def test_reads_stored_turns_by_finish_time_and_caches_briefly(self):
        app = dashboard([{"asked_ms": 1000, "input_tokens": 3000, "cached_input_tokens": 0, "output_tokens": 0,
                          "reasoning_tokens": 0}])
        self.assertIsNone(app.optional_live_burn(), "turn table not created yet")
        app.speeds_ready = True
        self.assertEqual(app.live_burn()["per_second"], 10.0)
        sql = app.db.calls[0][0]
        self.assertIn("FINAL", sql)
        self.assertIn("started_at + toIntervalMillisecond(total_ms) >= now64(3) - INTERVAL 300 SECOND", sql)
        app.live_burn()
        self.assertEqual(len(app.db.calls), 1, "cached")

    def test_unavailable_storage_means_no_live_rate(self):
        class Down(FakeDB):
            def rows(self, sql, params=None):
                raise OSError("connection refused")
        app = dashboard()
        app.db = Down([])
        app.speeds_ready = True
        self.assertIsNone(app.optional_live_burn())


if __name__ == "__main__":
    unittest.main()
