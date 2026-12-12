import contextlib
import http.client
import io
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from dashboard import Handler


def serve(case, app, default_headers, as_json=False):
    server = ThreadingHTTPServer(("127.0.0.1", 0), type("TestHandler", (Handler,), {"app": app}))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    case.addCleanup(lambda: (server.shutdown(), server.server_close(), worker.join()))

    def request(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        case.addCleanup(conn.close)
        conn.request(method, path, body=json.dumps(body) if isinstance(body, dict) else body, headers={**default_headers, **(headers or {})})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, json.loads(data) if as_json else data

    return request


class DashboardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"]})
        self.request = serve(self, self.app, {"Host": "hub.test", "Tailscale-User-Login": "owner@test",
                                              "Origin": "https://hub.test", "Content-Type": "application/json"})

    def test_safe_validation_errors_are_preserved_without_leaking_internal_details(self):
        path = "/api/accounts/" + "a" * 24 + "/reserve"
        self.app.reserve = lambda *_: (_ for _ in ()).throw(ValueError("reserve must be boolean"))
        status, data = self.request("POST", path, {"reserve": "yes"})
        self.assertTrue(status == 400 and "reserve" in json.loads(data)["error"].lower())
        self.app.reserve = lambda *_: (_ for _ in ()).throw(OSError("secret /private/config/key"))
        status, data = self.request("POST", path, {"reserve": True})
        self.assertTrue(status == 503 and "secret" not in data.decode())

    def test_alert_calls_are_logged_with_caller_status_timing_and_handoff(self):
        self.app.alerts = SimpleNamespace(claim=lambda: {"alerts": [{"id": "abc123", "reason": "new"}], "unacknowledged": 1},
                                          pending=lambda: (_ for _ in ()).throw(OSError("db locked")))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual([self.request("POST", "/api/alerts/claim", {})[0],
                              self.request("GET", "/api/alerts")[0], self.request("GET", "/app.js")[0]], [200, 503, 200])
        claim, listing = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertEqual((claim["event"], claim["path"], claim["status"], claim["caller"], claim["handed_off"],
                          type(claim["ms"]), listing["path"], listing["status"]),
                         ("alerts_api", "/api/alerts/claim", 200, "owner@test", ["abc123:new"], int, "/api/alerts", 503))
