import unittest
from threading import Lock

from dashboard import Dashboard, account_id, client_app


class FakeDB:
    def __init__(self, grouped, buckets, current):
        self.results = [grouped, buckets, current]
        self.sql = []

    def rows(self, sql, params=None):
        self.sql.append(sql)
        return self.results[len(self.sql) - 1]


def dashboard(db, names=None, config=None):
    app = object.__new__(Dashboard)
    app.config = config or {}
    app.db = db
    app.labels = {}
    app.tailnet_lock = Lock()
    app.tailnet_names = names or {}
    app.tailnet_checked = float("inf")  # never shell out in tests
    return app


class RoutingTest(unittest.TestCase):
    def test_client_app_names_known_clients(self):
        self.assertEqual(client_app("claude-cli/2.1.318 (external, sdk-ts)"), "Claude Code")
        self.assertEqual(client_app("Codex Desktop/0.166.0-alpha.6 (Mac OS 27.2.0; arm64) dumb (codex_exec; 0.166.0)"), "Codex desktop")
        self.assertEqual(client_app("codex-tui/0.154.0 (Mac OS 26.5.2; arm64) iTerm.app/3.6.11"), "Codex CLI")
        self.assertEqual(client_app("python-requests/2.32"), "python-requests")
        self.assertEqual(client_app(""), "")

    def test_routing_aggregates_accounts_devices_and_edges_without_leaking_names(self):
        seat = "codex-be4436cc-person@example.com-promax.json"
        grouped = [
            {"account": seat, "provider": "codex", "client_ip": "100.77.42.88", "user_agent": "codex-tui/0.154.0",
             "requests": "12", "errors": "1", "last_at": 200, "last_model": "gpt-6-luna"},
            {"account": seat, "provider": "codex", "client_ip": "100.77.42.88", "user_agent": "codex-tui/0.154.0 (other)",
             "requests": 3, "errors": 0, "last_at": 300, "last_model": "gpt-6.1-sol"},
            {"account": "", "provider": "", "client_ip": "", "user_agent": "", "requests": 5, "errors": 0,
             "last_at": 100, "last_model": ""},
            {"account": seat, "provider": "codex", "client_ip": "", "user_agent": "claude-cli/2.1", "requests": 2,
             "errors": 2, "last_at": 50, "last_model": "gpt-6-luna"},
        ]
        names = {"100.77.42.88": {"name": "Mem's Mac Studio", "os": "macOS", "self": False},
                 "100.80.31.98": {"name": "OpenClaw's Mac mini", "os": "macOS", "self": True}}
        db = FakeDB(grouped, [{"t": "60", "requests": "4", "errors": "0"}], [{"provider": "codex", "current_account": seat}])
        result = dashboard(db, names, {"device_names": {"local": "The Mini"}}).routing("24h")

        handle = account_id({"name": seat})
        self.assertEqual(result["window"], "24h")
        self.assertIn("INTERVAL 86400 SECOND", db.sql[0])
        self.assertIn("1800", db.sql[1])
        self.assertEqual(result["total"], 22)
        self.assertEqual(result["hub_device"], "OpenClaw's Mac mini")
        self.assertEqual(result["current"], {"codex": handle})
        self.assertEqual(result["buckets"], [{"t": 60, "requests": 4, "errors": 0}])
        self.assertEqual(result["accounts"], [{"id": handle, "requests": 17, "errors": 3, "last_at": 300,
                                               "last_model": "gpt-6.1-sol"}])
        studio = next(client for client in result["clients"] if client["app"] == "Codex CLI")
        self.assertEqual((studio["device"]["name"], studio["requests"], studio["providers"]), ("Mem's Mac Studio", 15, ["codex"]))
        local = next(client for client in result["clients"] if client["app"] == "Claude Code")
        self.assertEqual((local["device"]["name"], local["device"]["self"]), ("The Mini", True))
        untracked = next(client for client in result["clients"] if client["device"]["key"] == "untracked")
        self.assertEqual(untracked["app"], "Earlier requests")
        self.assertEqual(sorted(edge["requests"] for edge in result["edges"]), [2, 15])
        self.assertNotIn("example.com", repr(result))

    def test_unknown_window_falls_back_to_one_hour(self):
        db = FakeDB([], [], [])
        result = dashboard(db).routing("7d")
        self.assertEqual((result["window"], result["seconds"], result["total"]), ("1h", 3600, 0))
        self.assertIn("INTERVAL 3600 SECOND", db.sql[0])


if __name__ == "__main__":
    unittest.main()
