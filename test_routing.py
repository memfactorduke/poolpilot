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
        db = FakeDB(grouped, [{"t": "60", "requests": "4", "errors": "0"}], [{"provider": "codex", "current_account": seat}])
        app = Dashboard.__new__(Dashboard)
        app.__dict__.update(config={"device_names": {"local": "The Mini"}}, db=db, labels={}, tailnet_lock=Lock(), tailnet_checked=float("inf"),
                            tailnet_names={"100.77.42.88": {"name": "Mem's Mac Studio", "os": "macOS", "self": False},
                                           "100.80.31.98": {"name": "OpenClaw's Mac mini", "os": "macOS", "self": True}})
        result, handle = app.routing("24h"), account_id({"name": seat})
        err_sql = "countIf(status >= 400 AND NOT (status = 404 AND model = '' AND provider = '')) AS errors"
        self.assertTrue("INTERVAL 86400 SECOND" in db.sql[0] and "1800" in db.sql[1] and err_sql in db.sql[0] and err_sql in db.sql[1])
        self.assertEqual((result["window"], result["total"], result["hub_device"], result["current"], result["buckets"], result["accounts"]),
                         ("24h", 22, "OpenClaw's Mac mini", {"codex": handle}, [{"t": 60, "requests": 4, "errors": 0}],
                          [{"id": handle, "requests": 17, "errors": 3, "last_at": 300, "last_model": "gpt-6.1-sol"}]))
        c = {item["app"]: item for item in result["clients"]}
        self.assertEqual((c["Codex CLI"]["device"]["name"], c["Codex CLI"]["requests"], c["Codex CLI"]["providers"],
                          c["Claude Code"]["device"]["name"], c["Claude Code"]["device"]["self"],
                          c["Earlier requests"]["device"]["key"], sorted(e["requests"] for e in result["edges"])),
                         ("Mem's Mac Studio", 15, ["codex"], "The Mini", True, "untracked", [2, 15]))
        self.assertNotIn("example.com", repr(result))
