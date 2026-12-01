import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from dashboard import Handler


class DashboardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]})
        handler = type("TestHandler", (Handler,), {"app": self.app})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(connection.close)
        connection.request(method, path, body=body, headers={
            "Host": "hub.test", "Tailscale-User-Login": "owner@test",
            "Origin": "https://hub.test", "Content-Type": "application/json",
        })
        response = connection.getresponse()
        return response, response.read()

    def test_non_object_and_malformed_json_have_actionable_errors(self):
        for body, expected in [("[]", "object"), ("null", "object"), ("{", "valid JSON")]:
            response, data = self.request("POST", "/api/models", body)
            self.assertEqual(response.status, 400)
            self.assertIn(expected, json.loads(data)["error"])

    def test_safe_validation_errors_are_preserved_without_leaking_internal_details(self):
        self.app.reserve = lambda *_: (_ for _ in ()).throw(ValueError("reserve must be boolean"))
        response, data = self.request("POST", "/api/accounts/" + "a" * 24 + "/reserve", '{"reserve":"yes"}')
        self.assertEqual(response.status, 400)
        self.assertIn("reserve", json.loads(data)["error"].lower())
        self.app.reserve = lambda *_: (_ for _ in ()).throw(OSError("secret /private/config/key"))
        response, data = self.request("POST", "/api/accounts/" + "a" * 24 + "/reserve", '{"reserve":true}')
        self.assertEqual(response.status, 503)
        self.assertNotIn("secret", data.decode())

    def test_pause_route_passes_the_flag_and_rejects_a_non_boolean(self):
        calls = []
        self.app.pause = lambda identifier, paused: calls.append((identifier, paused)) or {"id": identifier, "paused": paused, "settle": 3}
        response, data = self.request("POST", "/api/accounts/" + "b" * 24 + "/pause", '{"paused":true}')
        self.assertEqual((response.status, json.loads(data)["paused"]), (200, True))
        self.assertEqual(calls, [("b" * 24, True)])
        self.app.pause = lambda *_: (_ for _ in ()).throw(ValueError("paused must be boolean"))
        response, data = self.request("POST", "/api/accounts/" + "b" * 24 + "/pause", '{"paused":"yes"}')
        self.assertEqual(response.status, 400)
        self.assertIn("paused setting", json.loads(data)["error"])

    def test_display_route_sets_the_fable_toggle_and_rejects_a_non_boolean(self):
        calls = []
        self.app.set_display = lambda show: calls.append(show) or {"show_fable": show}
        response, data = self.request("POST", "/api/display", '{"show_fable":false}')
        self.assertEqual((response.status, json.loads(data)), (200, {"show_fable": False}))
        self.assertEqual(calls, [False])
        self.app.set_display = lambda *_: (_ for _ in ()).throw(ValueError("show_fable must be boolean"))
        response, data = self.request("POST", "/api/display", '{"show_fable":"no"}')
        self.assertEqual(response.status, 400)
        self.assertIn("Fable limit setting", json.loads(data)["error"])

    def test_assets_are_not_cached(self):
        for path in ("/", "/app.js", "/style.css"):
            response, data = self.request("GET", path)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(int(response.getheader("Content-Length")), len(data))

    def test_unsupported_methods_return_json_and_head_has_no_body(self):
        response, data = self.request("PUT", "/api/status")
        self.assertEqual(response.status, 501)
        self.assertIn("not supported", json.loads(data)["error"])
        self.assertIn("application/json", response.getheader("Content-Type"))
        response, data = self.request("HEAD", "/")
        self.assertEqual(response.status, 501)
        self.assertEqual(data, b"")

    def test_alert_calls_are_logged_with_caller_status_timing_and_handoff(self):
        import contextlib
        import io
        self.app.alerts = SimpleNamespace(claim=lambda: {"alerts": [{"id": "abc123", "reason": "new"}], "unacknowledged": 1},
                                          pending=lambda: (_ for _ in ()).throw(OSError("db locked")))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(self.request("POST", "/api/alerts/claim", "{}")[0].status, 200)
            self.assertEqual(self.request("GET", "/api/alerts")[0].status, 503)
            self.assertEqual(self.request("GET", "/app.js")[0].status, 200)  # not an alert call: not logged
        claim, listing = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertEqual((claim["event"], claim["path"], claim["status"], claim["caller"], claim["handed_off"]),
                         ("alerts_api", "/api/alerts/claim", 200, "owner@test", ["abc123:new"]))
        self.assertIsInstance(claim["ms"], int)
        self.assertEqual((listing["path"], listing["status"]), ("/api/alerts", 503))

    def test_request_limits_and_upstream_failures_are_clear(self):
        response, data = self.request("POST", "/api/models", " " * 16385)
        self.assertEqual(response.status, 413)
        self.assertIn("16 KB", json.loads(data)["error"])
        self.app.routing = lambda *_: (_ for _ in ()).throw(OSError("secret /private/config/key"))
        response, data = self.request("GET", "/api/routing")
        self.assertEqual(response.status, 503)
        self.assertIn("Traffic data", json.loads(data)["error"])
        self.assertNotIn("secret", data.decode())


if __name__ == "__main__":
    unittest.main()
