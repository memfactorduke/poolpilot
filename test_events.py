import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import dashboard as mod


def dashboard(rows=(), accounts=(), alerts=(), **extra):
    app, calls, lock = object.__new__(mod.Dashboard), [], Lock()
    app.__dict__.update({
        "config": {"public_url": "https://hub.example:8319", "inference_url": "http://hub:8317"},
        "db": SimpleNamespace(calls=calls, rows=lambda sql, params=None: (calls.append(sql), list(rows))[1]),
        "labels": {"ib.json": {"label": "IB-AI"}}, "lock": lock, "speed_lock": lock, "tailnet_lock": lock,
        "tailnet_names": {"100.77.42.88": {"name": "Studio"}}, "tailnet_checked": float("inf"),
        "ingest_ok": True, "ingest_passes": [], "last_ingest_success": float("inf"), "storage_space": None,
        "auth_history": SimpleNamespace(alerts=lambda since: [a for a in alerts if a["observed_at"] > since], summary=lambda: ({}, None)),
        "snapshot": {"proxy_ok": True, "accounts": list(accounts), "models": {}},
        "request_fidelity": lambda force=False: None, "speeds_ready": False,
        "speed_report_cache": (0.0, None), "token_burn_cache": (0.0, None),
        "error_reasons": {}, "trace": lambda _: None, **extra,
    })
    return app


def trace(trace_id, status=200, requested="ultrafast", effective="priority", ingested=None):
    now = ingested or time.time()
    return {"trace_id": trace_id, "started_ms": int((now - 30) * 1000), "ingested_ms": int(now * 1000), "status": status,
            "model": "gpt-6.1-sol", "provider": "codex", "account": "ib.json", "requested_tier": requested,
            "effective_tier": effective, "client_ip": "100.77.42.88", "user_agent": "codex-tui/0.154.0"}


class EventsTest(unittest.TestCase):
    def test_weekly_scoped_rows_read_as_their_model_and_the_toggle_defaults_on(self):
        windows = mod.claude_windows({
            "five_hour": {"utilization": 12.0}, "seven_day": {"utilization": 40.0},
            "limits": [{"kind": "session"}, {"kind": "weekly_scoped", "percent": 63.0, "resets_at": "2026-11-21T00:00:00Z",
                       "scope": {"model": {"display_name": "Fable"}}},
                       {"kind": "weekly_scoped", "scope": {"surface": {}}}, {"kind": "weekly_scoped", "scope": None}, "junk"]})
        self.assertEqual((windows["Fable"], sorted(k for k, v in windows.items() if v), mod.claude_windows({"limits": "nope"})["Weekly"]),
                         ({"utilization": 63.0, "resets_at": "2026-11-21T00:00:00Z"}, ["Fable", "Session", "Weekly"], None))
        with tempfile.TemporaryDirectory() as d:
            app = dashboard(display_file=Path(d) / "display.json", passes_started=0, passes_done=0,
                            policy=SimpleNamespace(read=lambda: ({}, "r1")), last_import=None,
                            deferred_oversize_traces=None, last_catalog_refresh=None)
            self.assertEqual((app.display(), app.set_display(False), app.status()["display"], app.set_display(True)),
                             ({"show_fable": True}, {"show_fable": False}, {"show_fable": False}, {"show_fable": True}))
            self.assertRaises(ValueError, app.set_display, "off")
            app.display_file.write_text("not json")
            self.assertEqual(app.display(), {"show_fable": True})

    def test_feed_explains_fallbacks_errors_and_sign_ins_in_plain_sentences(self):
        now = time.time()
        rows = [trace("a" * 64, ingested=now - 5), trace("b" * 64, status=429, requested="", effective="", ingested=now - 10)]
        alerts = [{"id": 7, "occurred_at": now - 60, "observed_at": now - 20, "provider": "codex", "label": "FD_MF", "event": "sign_in_required"}]
        accounts = [{"id": "fd", "label": "FD_MF", "provider": "codex", "enabled": True, "available": False, "requires_sign_in": True, "ultrafast": True},
                    {"id": "ib", "label": "IB-AI", "provider": "codex", "enabled": True, "available": True}]
        feed = dashboard(rows, accounts, alerts).events(now - 3600)
        fb, err, sign = feed["events"]
        self.assertEqual((fb["kind"], fb["severity"], fb["served_speed"], fb["url"], fb["message"]),
                         ("speed_fallback", "warning", "Fast", "https://hub.example:8319/#traces/" + "a" * 64,
                          "Ultrafast request for gpt-6.1-sol ran as Fast on IB-AI because FD_MF couldn't take it. It still succeeded (Codex CLI on Studio)."))
        self.assertEqual((err["kind"], err["status"], err["fallback"], sign["id"], sign["message"]),
                         ("request_error", 429, False, "auth:7", "FD_MF (Codex) needs to sign in again."))
        self.assertAlmostEqual(feed["cursor"], now - 5, places=2)
        self.assertEqual([i["kind"] for i in feed["open_issues"]], ["sign_in_required", "ultrafast_degraded"])
        self.assertTrue("failed with HTTP 429 on IB-AI" in err["message"] and "running as Fast" in feed["open_issues"][1]["message"])

    def test_after_a_restart_the_reason_is_read_back_from_storage_within_a_budget(self):
        n, reads = mod.STORED_REASON_READS, []
        rows = [{**trace(f"{i:064d}", status=400), "provider": "claude", "model": "claude-fable-5-2",
                 "user_agent": "claude-cli/2.1.322 (external, mcp)"} for i in range(n + 3)]
        stored = "=== RESPONSE ===\nStatus: 400\n\n" + json.dumps({"type": "error", "error": {
            "message": "Claude Code 2.1.280 does not support this model; version 2.1.290 or newer is required."}})
        app = dashboard(rows, trace=lambda ident: reads.append(ident) or {"trace": stored})
        kinds = [e["kind"] for e in app.events(0)["events"]]
        self.assertEqual((len(reads), kinds.count("client_version_rejected"), kinds.count("request_error")), (n, n, 3))
        app.events(0)
        self.assertEqual((len(reads), len(app.error_reasons)), (n + 3, n + 3))

    def test_percentages_messages_and_cache(self):
        week = {"turns": 5906, "changed_turns": 41, "speed_changed": 41, "ultrafast_turns": 389, "ultrafast_fallbacks": 41}
        cols = ("turns", "changed_turns", "speed_changed", "model_changed", "effort_changed", "ultrafast_turns", "ultrafast_fallbacks")
        app = dashboard([{"since": "1793800000", **{f"{c}_{k}": str(week.get(c, 0)) for k in ("7d", "30d") for c in cols}}], fidelity_cache=(0.0, None))
        del app.request_fidelity
        res = app.request_fidelity()
        self.assertEqual((res["since"], res["windows"]["7d"]["message"]),
                         (1793800000, "0.7% of requests in the last 7 days (41 of 5,906) didn't run as asked: "
                                      "41 at another speed. 10.5% of Ultrafast requests (41 of 389) ran as Fast."))
        app.request_fidelity()
        self.assertEqual((len(app.db.calls), "FINAL" in app.db.calls[0]), (1, True))

    def test_rates_are_token_weighted_and_say_what_was_served(self):
        cols = ("turns", "gen_tokens", "gen_ms", "tokens", "total_ms")
        def row(req, d24=None, d7=None):
            d24, d7 = d24 or {}, d7 or {}
            return {"provider": "codex", "model": "gpt-6.1-sol", "requested_speed": req,
                    **{f"{c}_{k}": str(v.get(c, 0)) for k, v in (("24h", d24), ("7d", d7)) for c in cols},
                    "ttft_24h": d24.get("ttft", "nan"), "ttft_7d": d7.get("ttft", "nan")}
        app = dashboard([
            row("ultrafast", d7={"turns": 120, "gen_tokens": 30000, "gen_ms": 1000000, "tokens": 30000, "total_ms": 2000000, "ttft": 9034.0}),
            row("standard", d24={"turns": 3}),
            row("fast", d7={"turns": 2, "tokens": 900, "total_ms": 9000}),
        ], speeds_ready=True)
        slow, fast = app.optional_speed_report()["groups"]
        self.assertEqual((slow["windows"]["7d"], slow["windows"]["24h"]["tps"], fast["windows"]["7d"]["ttft_ms"], slow["message"], fast["message"]),
                         ({"turns": 120, "tps": 30.0, "end_to_end_tps": 15.0, "ttft_ms": 9034}, None, None,
                          "gpt-6.1-sol (Ultrafast): 30.0 tokens/s over 120 turns in the last 7 days.",
                          "gpt-6.1-sol (Fast): 100.0 tokens/s end to end over 2 turns in the last 7 days."))
        app.optional_speed_report()
        self.assertEqual((len(app.db.calls), "FINAL" in app.db.calls[0]), (1, True))

    def test_established_pool_divides_by_the_full_window_and_extrapolates_the_hour(self):
        cols = ("turns", "output_tokens", "reasoning_tokens", "input_tokens", "cached_input_tokens")
        data = {"1h": (4, 1000, 400, 0, 0), "24h": (50, 48000, 12000, 952000, 900000), "7d": (300, 700000, 0, 0, 0), "30d": (900, 3000000, 0, 0, 0)}
        app = dashboard([{"now": 1793800000, "first_at": 1793800000 - 90 * 86400,
                          **{f"{c}_{k}": str(v) for k, vals in data.items() for c, v in zip(cols, vals)}}], speeds_ready=True)
        w = app.optional_token_burn()["windows"]
        self.assertEqual(([w[k]["per_day"] for k in ("1h", "24h", "7d", "30d")], w["1h"]["reasoning_tokens_per_day"],
                          w["24h"]["input_tokens_per_day"], any(win["since_setup"] for win in w.values()), w["24h"]["message"]),
                         ([24000, 1000000, 100000, 100000], 9600, 952000, False,
                          "1,000,000 tokens a day over the last 24 hours: 952,000 input (900,000 cached) and 48,000 output (12,000 reasoning) in 50 turns."))
        app.optional_token_burn()
        self.assertEqual((len(app.db.calls), "FINAL" in app.db.calls[0], "min(started_at)" in app.db.calls[0]), (1, True, True))

    def test_live_burn_aggregates_in_sql_and_error_reasons_lru_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = dashboard(
                [{"turns": "100000", "input_tokens": "500000", "cached_input_tokens": "400000",
                  "output_tokens": "100000", "reasoning_tokens": "20000"}],
                logs=Path(tmp), live_burn_lock=Lock(), live_burn_cache=(0.0, None), open_turn_files={}, speeds_ready=True,
            )
            result = app.live_burn()
            self.assertEqual((result["turns"], result["tokens"], result["per_second"], len(app.db.calls)),
                             (100000, 600000, 2000.0, 1))
            self.assertIn("SELECT count() AS turns, sum(input_tokens)", app.db.calls[0])
            for i in range(mod.ERROR_REASONS_KEPT + 50):
                app.remember_reason(f"{i:064d}", f"err {i}")
            self.assertEqual(len(app.error_reasons), mod.ERROR_REASONS_KEPT)
            self.assertNotIn(f"{0:064d}", app.error_reasons)
            self.assertIn(f"{mod.ERROR_REASONS_KEPT + 49:064d}", app.error_reasons)

    def test_sqlite_device_store_and_error_reason_store_preserve_history_past_lru_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            # Legacy devices.json with > MAX_TAILNET_DEVICES entries migrates losslessly without dropping lowest IPs.
            legacy = {f"100.64.{i // 256}.{i % 256}": {"name": f"dev-{i}", "os": "linux"} for i in range(600)}
            legacy_path = state / "devices.json"
            legacy_path.write_text(json.dumps(legacy))

            app = dashboard(
                device_store=mod.DeviceStore(state, legacy_json_path=legacy_path),
                error_reason_store=mod.ErrorReasonStore(state),
                _error_reason_lock=Lock(),
            )
            app.tailnet_names = app.device_store.recent(mod.MAX_TAILNET_DEVICES)
            self.assertEqual(len(app.tailnet_names), mod.MAX_TAILNET_DEVICES)
            # Device 0 (alphabetically lowest IP) is recalled from SQLite even when evicted from hot RAM LRU.
            self.assertEqual(app.device("100.64.0.0", "codex")["name"], "dev-0")
            self.assertEqual(app.device("100.64.2.87", "codex")["name"], "dev-599")
            self.assertLessEqual(len(app.tailnet_names), mod.MAX_TAILNET_DEVICES)

            # Error reasons survive >256 burst eviction and restarts without consuming ClickHouse budget.
            for i in range(mod.ERROR_REASONS_KEPT + 40):
                app.remember_reason(f"{i:064d}", f"provider said {i}")
            self.assertEqual(len(app.error_reasons), mod.ERROR_REASONS_KEPT)
            budget = [0]
            self.assertEqual(app.error_reason(f"{0:064d}", budget), "provider said 0")
            # Fresh instance (simulated restart) still recalls from error-reasons.sqlite3.
            restarted = dashboard(error_reason_store=mod.ErrorReasonStore(state), _error_reason_lock=Lock())
            self.assertEqual(restarted.error_reason(f"{0:064d}", [0]), "provider said 0")

    def test_events_cached_handles_since_zero_and_invalidates_on_state_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(json.dumps({"ultrafast_auth_ids": ["a.json"], "ultrafast_fallback": True}))
            auth = SimpleNamespace(_version=1, alerts=lambda since: [], summary=lambda: ({}, None))
            builds = [0]
            app = dashboard(
                config={"public_url": "https://hub.example:8319", "inference_url": "http://hub:8317",
                        "tier_policy_path": str(policy_path)},
                auth_history=auth, last_import=1, deferred_oversize_traces=0, last_catalog_refresh=1,
            )
            orig_events = app.events
            def counted_events(since=0.0, limit=100):
                builds[0] += 1
                return orig_events(since, limit)
            app.events = counted_events
            # since=0 normalizes to sentinel bucket so repeat calls within 2s hit cache.
            e1 = app.events_cached(0.0, 100)
            e2 = app.events_cached(0.0, 100)
            self.assertIs(e1, e2)
            self.assertEqual(builds[0], 1)
            # AuthHistory._version change immediately invalidates events_cached.
            auth._version = 2
            self.assertIsNot(app.events_cached(0.0, 100), e1)
            self.assertEqual(builds[0], 2)
            # speed_policy toggle immediately invalidates events_cached.
            app.set_ultrafast_fallback(False)
            self.assertEqual(builds[0], 2)
            app.events_cached(0.0, 100)
            self.assertEqual(builds[0], 3)
            # storage_space and trace_health staleness immediately invalidate events_cached.
            app.storage_space = (1, 100)
            app.events_cached(0.0, 100)
            self.assertEqual(builds[0], 4)
            app.ingest_passes = [True]
            app.last_ingest_success = 0.0
            app.events_cached(0.0, 100)
            self.assertEqual(builds[0], 5)

    def test_ingest_skips_sleep_when_full_batch_imported(self):
        sleeps = []
        batches = [(500, 0), (12, 0)]
        app = dashboard(db_ready=True, speeds_ready=True, logs=Path("/tmp"), state=Path("/tmp"),
                        chunk_index=None, disk_checked=float("inf"))
        orig_ingest_logs = mod.traces.ingest_logs
        orig_sleep = mod.time.sleep
        class Done(BaseException): pass
        def fake_ingest(*_):
            if not batches:
                raise Done
            return batches.pop(0)
        def fake_sleep(sec):
            sleeps.append(sec)
            raise Done
        mod.traces.ingest_logs = fake_ingest
        mod.time.sleep = fake_sleep
        try:
            with self.assertRaises(Done):
                app.ingest()
        finally:
            mod.traces.ingest_logs = orig_ingest_logs
            mod.time.sleep = orig_sleep
        self.assertEqual(sleeps, [3])  # skipped sleep after 500-file batch, slept once after 12-file tail
