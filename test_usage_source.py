import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import usage_source
from dashboard import Handler
from reauth import ReauthError

CODEX = {"id": "a" * 24, "label": "FD_MF", "provider": "codex", "plan": "promax", "enabled": True,
         "quota": {"Weekly": {"used": 42, "reset": 1794700000}},
         "resets": {"available": 2, "next_expiry": "2026-11-30T00:00:00Z"}}
CLAUDE = {"id": "b" * 24, "label": "Main", "provider": "claude", "plan": "ultra", "enabled": True,
          "quota": {"Session": {"used": 12.5, "reset": "2026-11-12T20:00:00+00:00"},
                    "Weekly": {"used": 61, "reset": "2026-11-15T09:00:00+00:00"},
                    "Sonnet": {"used": 3, "reset": None}}}


class ShapeTest(unittest.TestCase):
    def call(self, row, url, method="GET", data=None, use_reset=None):
        body = {"auth_index": row["id"], "method": method, "url": url}
        if data is not None:
            body["data"] = json.dumps(data)
        reply = usage_source.api_call([row], body, use_reset or (lambda _: None))
        return reply["status_code"], json.loads(reply["body"])

    def test_auth_files_list_pool_accounts_under_their_labels(self):
        rows = [CODEX, CLAUDE, {**CODEX, "id": "c" * 24, "enabled": False},
                {"id": "d" * 24, "label": "Gemini", "provider": "gemini"}]
        files = usage_source.auth_files(rows)["files"]
        self.assertEqual([f["id"] for f in files], ["FD_MF", "Main", "FD_MF (2)"])
        self.assertEqual(files[0], {"id": "FD_MF", "auth_index": "a" * 24, "provider": "codex",
                                    "disabled": False, "id_token": {"plan_type": "promax"}})
        self.assertTrue(files[2]["disabled"])
        self.assertNotIn("email", files[0])

    def test_routed_models_come_from_the_account_under_its_listed_name(self):
        rows = [{**CODEX, "models": ["gpt-6.2-sol", "gpt-6-luna"]}, {**CLAUDE, "models": []},
                {**CODEX, "id": "c" * 24, "models": ["gpt-6-luna"]}]
        self.assertEqual(usage_source.routed_models(rows, "FD_MF"),
                         (200, {"models": [{"id": "gpt-6.2-sol"}, {"id": "gpt-6-luna"}]}))
        self.assertEqual(usage_source.routed_models(rows, "FD_MF (2)"), (200, {"models": [{"id": "gpt-6-luna"}]}))
        # Held out: the proxy routes nothing to it, and T3 leaves it out of every thread's limits.
        self.assertEqual(usage_source.routed_models(rows, "Main"), (200, {"models": []}))
        self.assertEqual(usage_source.routed_models(rows, "Nobody")[0], 404)
        self.assertEqual(usage_source.routed_models(rows, "")[0], 404)

    def test_codex_usage_has_the_wham_shape(self):
        status, body = self.call(CODEX, usage_source.CODEX_USAGE)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"plan_type": "promax", "rate_limit": {
            "primary_window": {"used_percent": 42.0, "reset_at": 1794700000, "limit_window_seconds": 604800},
            "secondary_window": None}})
        both = {**CODEX, "quota": {"Weekly": {"used": 5, "reset": 2}, "Session": {"used": 9, "reset": 1}}}
        limit = self.call(both, usage_source.CODEX_USAGE)[1]["rate_limit"]
        self.assertEqual(limit["primary_window"]["limit_window_seconds"], 18000)
        self.assertEqual(limit["secondary_window"]["limit_window_seconds"], 604800)

    def test_claude_usage_has_the_oauth_usage_shape(self):
        status, body = self.call(CLAUDE, usage_source.CLAUDE_USAGE)
        self.assertEqual(status, 200)
        self.assertEqual(body["five_hour"], {"utilization": 12.5, "resets_at": "2026-11-12T20:00:00Z"})
        self.assertEqual(body["seven_day"]["utilization"], 61.0)
        self.assertEqual(body["limits"], [{"kind": "weekly_scoped", "percent": 3.0, "resets_at": None,
                                           "scope": {"model": {"display_name": "Sonnet"}}}])

    def test_unknown_usage_and_sign_in_are_failures_not_empty_bars(self):
        self.assertEqual(self.call({**CODEX, "quota": {}}, usage_source.CODEX_USAGE)[0], 503)
        self.assertEqual(self.call({**CODEX, "requires_sign_in": True}, usage_source.CODEX_USAGE)[0], 401)
        self.assertEqual(self.call(CLAUDE, usage_source.CODEX_USAGE)[0], 403)
        self.assertEqual(self.call(CODEX, "https://chatgpt.com/backend-api/me")[0], 403)
        reply = usage_source.api_call([CODEX], {"auth_index": "z", "url": usage_source.CODEX_USAGE}, None)
        self.assertEqual(reply["status_code"], 404)

    def test_credits_show_count_and_expiry_without_upstream_ids(self):
        status, body = self.call(CODEX, usage_source.CODEX_CREDITS)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["credits"]), 2)
        self.assertEqual(body["credits"][0]["id"], usage_source.credit_id(CODEX))
        self.assertTrue(all(c["expires_at"] == "2026-11-30T00:00:00Z" for c in body["credits"]))
        self.assertEqual(self.call({**CODEX, "resets": None}, usage_source.CODEX_CREDITS)[1], {"credits": []})

    def test_consume_redeems_only_the_displayed_credit(self):
        spent = []
        status, body = self.call(CODEX, usage_source.CODEX_CONSUME, "POST",
                                 {"credit_id": usage_source.credit_id(CODEX), "redeem_request_id": "x"}, spent.append)
        self.assertEqual((status, body), (200, {"code": "reset"}))
        self.assertEqual(spent, ["a" * 24])
        # A retry after the count dropped carries the old ID and must not spend another.
        after = {**CODEX, "resets": {"available": 1, "next_expiry": "2026-11-30T00:00:00Z"}}
        status, body = self.call(after, usage_source.CODEX_CONSUME, "POST",
                                 {"credit_id": usage_source.credit_id(CODEX)}, spent.append)
        self.assertEqual(body, {"code": "already_redeemed"})
        self.assertEqual(len(spent), 1)

    def test_consume_maps_hub_outcomes(self):
        for message, code in (("FD_MF's usage doesn't need a reset right now, so the reset wasn't used.", "nothing_to_reset"),
                              ("FD_MF has no banked resets.", "no_credit")):
            def refuse(_, message=message):
                raise ReauthError(409, message)
            body = self.call(CODEX, usage_source.CODEX_CONSUME, "POST",
                             {"credit_id": usage_source.credit_id(CODEX)}, refuse)[1]
            self.assertEqual(body, {"code": code})


class HTTPTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        key_file = Path(folder.name) / "usage-key"
        key_file.write_text("sekret\n")
        self.spent = []
        self.app = SimpleNamespace(
            config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"],
                    "usage_source_key_file": str(key_file)},
            lock=Lock(), snapshot={"accounts": [CODEX, CLAUDE]}, use_reset=self.spent.append)
        handler = type("TestHandler", (Handler,), {"app": self.app})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), worker.join()))

    def request(self, method, path, body=None, key="sekret"):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(connection.close)
        headers = {"Host": "hub.test", "Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def test_t3_reads_the_pool_with_the_key_only(self):
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files", key=None)[0], 401)
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files", key="wrong")[0], 401)
        status, body = self.request("GET", "/t3/v0/management/auth-files")
        self.assertEqual(status, 200)
        self.assertEqual([f["id"] for f in body["files"]], ["FD_MF", "Main"])
        status, body = self.request("POST", "/t3/v0/management/api-call", {
            "auth_index": "b" * 24, "method": "GET", "url": usage_source.CLAUDE_USAGE,
            "header": {"Authorization": "Bearer $TOKEN$"}})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body["body"])["seven_day"]["utilization"], 61.0)
        self.app.snapshot["accounts"] = [{**CODEX, "label": "Main 20x", "models": ["gpt-6.2-sol"]}, CLAUDE]
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files/models?name=Main%2020x"),
                         (200, {"models": [{"id": "gpt-6.2-sol"}]}))
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files/models?name=Gone")[0], 404)
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files/models?name=Main%2020x", key=None)[0], 401)
        self.assertEqual(self.request("POST", "/t3/v0/management/reset-quota", {"auth_index": "a" * 24})[0], 200)
        self.assertEqual(self.request("GET", "/t3/v0/management/config")[0], 404)
        self.assertEqual(self.spent, [])

    def test_the_key_does_not_open_the_dashboard(self):
        self.assertEqual(self.request("GET", "/api/status")[0], 403)

    def test_without_a_configured_key_nothing_is_served(self):
        del self.app.config["usage_source_key_file"]
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files")[0], 401)


if __name__ == "__main__":
    unittest.main()
