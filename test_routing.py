from threading import Lock
import unittest

from dashboard import Dashboard, account_id


class FakeDB:
    def __init__(self, *results): self.results, self.sql = list(results), []
    def rows(self, sql, params=None):
        self.sql.append(sql)
        return self.results[len(self.sql) - 1]


class RoutingTest(unittest.TestCase):
    def test_routing_aggregates_accounts_devices_and_edges_without_leaking_names(self):
        seat = "codex-be4436cc-person@example.com-promax.json"
        keys = ("account", "provider", "client_ip", "user_agent", "requests", "errors", "last_at", "last_model")
        grouped = [dict(zip(keys, r)) for r in (
            (seat, "codex", "100.77.42.88", "codex-tui/0.154.0", "12", "1", 200, "gpt-6-luna"),
            (seat, "codex", "100.77.42.88", "codex-tui/0.154.0 (other)", 3, 0, 300, "gpt-6.1-sol"),
            ("", "", "", "", 5, 0, 100, ""),
            (seat, "codex", "", "claude-cli/2.1", 2, 2, 50, "gpt-6-luna"),
        )]
        accounts_rows = [
            {"account": seat, "requests": "17", "errors": "3", "last_at": 300, "last_model": "gpt-6.1-sol"},
            {"account": "", "requests": "5", "errors": "0", "last_at": 100, "last_model": ""},
        ]
        db = FakeDB(grouped, accounts_rows, [{"t": "60", "requests": "4", "errors": "0"}], [{"provider": "codex", "current_account": seat}])
        app = Dashboard.__new__(Dashboard)
        app.__dict__.update(config={"device_names": {"local": "The Mini"}}, db=db, labels={}, tailnet_lock=Lock(), tailnet_checked=float("inf"),
                            tailnet_names={"100.77.42.88": {"name": "Mem's Mac Studio", "os": "macOS", "self": False},
                                           "100.80.31.98": {"name": "OpenClaw's Mac mini", "os": "macOS", "self": True}})
        result, handle = app.routing("24h"), account_id({"name": seat})
        err_sql = "countIf(status >= 400 AND NOT (status = 404 AND model = '' AND provider = '')) AS errors"
        self.assertTrue("INTERVAL 86400 SECOND" in db.sql[0] and "1800" in db.sql[2] and err_sql in db.sql[0] and err_sql in db.sql[1])
        self.assertNotIn("LIMIT 500", db.sql[0])
        self.assertIn("GROUP BY account ", db.sql[1])
        self.assertEqual((result["window"], result["total"], result["hub_device"], result["current"], result["buckets"], result["accounts"]),
                         ("24h", 22, "OpenClaw's Mac mini", {"codex": handle}, [{"t": 60, "requests": 4, "errors": 0}],
                          [{"id": handle, "requests": 17, "errors": 3, "last_at": 300, "last_model": "gpt-6.1-sol"}]))
        c = {item["app"]: item for item in result["clients"]}
        self.assertEqual((c["Codex CLI"]["device"]["name"], c["Codex CLI"]["requests"], c["Codex CLI"]["providers"],
                          c["Claude Code"]["device"]["name"], c["Claude Code"]["device"]["self"],
                          c["Earlier requests"]["device"]["key"], sorted(e["requests"] for e in result["edges"])),
                         ("Mem's Mac Studio", 15, ["codex"], "The Mini", True, "untracked", [2, 15]))
        self.assertNotIn("example.com", repr(result))
        # Repeat call within 10s with unchanged last_import hits singleflight cache without re-querying ClickHouse.
        self.assertEqual(app.routing("24h")["total"], 22)
        self.assertEqual(len(db.sql), 4)

    def test_routing_streams_past_500_clients_and_edges_without_dropping_or_zero_other(self):
        calls = {"n": 0}
        def iter_rows(sql, params=None):
            calls["n"] += 1
            if "GROUP BY account, provider" in sql:
                self.assertNotIn("LIMIT 500", sql)
                for i in range(700):
                    yield {"account": f"acct-{i % 40}.json", "provider": "codex",
                           "client_ip": f"100.64.{i // 256}.{i % 256}",
                           "app": "Codex CLI", "requests": str(1000 - i), "errors": "0",
                           "last_at": 100 + i, "last_model": "gpt-6.2-sol"}
            elif "GROUP BY account" in sql:
                totals = {}
                for i in range(700):
                    a = f"acct-{i % 40}.json"
                    totals[a] = totals.get(a, 0) + (1000 - i)
                for a, reqs in totals.items():
                    yield {"account": a, "requests": str(reqs), "errors": "0", "last_at": 800, "last_model": "gpt-6.2-sol"}
            elif "GROUP BY t" in sql:
                yield {"t": "60", "requests": "455350", "errors": "0"}
            else:
                yield {"provider": "codex", "current_account": "acct-0.json"}

        db = type("StreamDB", (), {"iter_rows": staticmethod(iter_rows), "rows": staticmethod(lambda sql, params=None: list(iter_rows(sql, params)))})()
        app = Dashboard.__new__(Dashboard)
        app.__dict__.update(config={}, db=db, labels={}, tailnet_lock=Lock(), tailnet_checked=float("inf"),
                            tailnet_names={}, last_import=1000)
        result = app.routing("1h")
        expected_total = sum(1000 - i for i in range(700))
        self.assertEqual((len(result["clients"]), len(result["edges"]), len(result["accounts"]), result["total"]),
                         (700, 700, 40, expected_total))
        self.assertFalse(any(c["app"] == "Other" for c in result["clients"]))
        self.assertEqual(sum(c["requests"] for c in result["clients"]), expected_total)
        self.assertEqual(sum(e["requests"] for e in result["edges"]), expected_total)
        self.assertEqual(sum(a["requests"] for a in result["accounts"]), expected_total)

        # New last_import immediately invalidates cache (no 10s stale lag), then rapid burst coalesces.
        calls_before = calls["n"]
        app.last_import = 1001
        app.routing("1h")
        self.assertEqual(calls["n"], calls_before + 4)
        app.last_import = 1002
        app.routing("1h")
        self.assertEqual(calls["n"], calls_before + 4)  # coalesced during continuous burst
