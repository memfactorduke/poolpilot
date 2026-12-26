import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import usage_source
from test_dashboard_http import serve

CODEX = {"id": "a" * 24, "label": "FD_MF", "provider": "codex", "resets": {"available": 2, "next_expiry": "2026-11-30T00:00:00Z"}}
CLAUDE = {"id": "b" * 24, "label": "Main", "provider": "claude", "quota": {"Weekly": {"used": 61, "reset": "2026-11-15T09:00:00+00:00"}}}


class ShapeTest(unittest.TestCase):
    def test_consume_redeems_only_the_displayed_credit(self):
        spent, cid = [], usage_source.credit_id(CODEX)
        call = lambda row: usage_source.api_call(
            [row], {"auth_index": row["id"], "method": "POST", "url": usage_source.CODEX_CONSUME, "data": json.dumps({"credit_id": cid})},
            lambda identifier, shown: spent.append((identifier, shown["available"])))
        reply = call(CODEX)
        self.assertEqual((reply["status_code"], json.loads(reply["body"]), spent), (200, {"code": "reset"}, [("a" * 24, CODEX["resets"]["available"])]))
        after = {**CODEX, "resets": {"available": 1, "next_expiry": "2026-11-30T00:00:00Z"}}
        self.assertEqual((json.loads(call(after)["body"]), len(spent)), ({"code": "already_redeemed"}, 1))

    def test_claude_fable_limit_follows_the_weekly_one(self):
        row = {**CLAUDE, "quota": {"Session": {"used": 4, "reset": None}, **CLAUDE["quota"],
                                   "Fable": {"used": 80, "reset": "2026-11-15T09:00:00.894252+00:00"}}}
        reply = usage_source.api_call([row], {"auth_index": row["id"], "method": "GET", "url": usage_source.CLAUDE_USAGE}, None)
        body = json.loads(reply["body"])
        self.assertEqual((body["seven_day"]["utilization"], body["limits"]),
                         (61.0, [{"kind": "weekly_scoped", "percent": 80.0, "resets_at": "2026-11-15T09:00:00Z",
                                  "scope": {"model": {"display_name": "Fable"}}}]))

    def test_unknown_usage_and_sign_in_are_failures_not_empty_bars(self):
        call = lambda row, url, index=None: usage_source.api_call(
            [row], {"auth_index": index or row["id"], "method": "GET", "url": url}, None)["status_code"]
        usable = {**CODEX, "quota": {"Weekly": {"used": 30, "reset": "2026-11-15T09:00:00+00:00"}}}
        self.assertEqual([call(usable, usage_source.CODEX_USAGE), call(CODEX, usage_source.CODEX_USAGE),
                          call({**usable, "requires_sign_in": True}, usage_source.CODEX_USAGE),
                          call(CLAUDE, usage_source.CODEX_USAGE), call(usable, "https://chatgpt.com/backend-api/me"),
                          call(usable, usage_source.CODEX_USAGE, "z")], [200, 503, 401, 403, 403, 404])


class HTTPTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        key_file = Path(folder.name) / "k"
        key_file.write_text("sekret\n")
        self.spent = []
        self.app = SimpleNamespace(
            config={"public_url": "https://hub.test", "allowed_tailscale_users": ["owner@test"], "usage_source_key_file": str(key_file)},
            lock=Lock(), snapshot={"accounts": [CODEX, CLAUDE]}, use_reset=self.spent.append)
        raw = serve(self, self.app, {"Host": "hub.test", "Content-Type": "application/json"}, as_json=True)
        self.request = lambda m, path, body=None, key="sekret": raw(m, path, body, {"Authorization": f"Bearer {key}"} if key else None)

    def test_t3_reads_the_pool_with_the_key_only(self):
        p = "/t3/v0/management/"
        self.assertEqual([self.request("GET", p + "auth-files", key=k)[0] for k in (None, "wrong")], [401, 401])
        status, body = self.request("GET", p + "auth-files")
        self.assertEqual((status, [f["id"] for f in body["files"]]), (200, ["FD_MF", "Main"]))
        status, body = self.request("POST", p + "api-call", {"auth_index": "b" * 24, "method": "GET", "url": usage_source.CLAUDE_USAGE})
        self.assertEqual((status, json.loads(body["body"])["seven_day"]["utilization"]), (200, 61.0))
        self.app.snapshot["accounts"] = [{**CODEX, "label": "Main 20x", "models": ["gpt-6.2-sol"]}, CLAUDE]
        self.assertEqual(self.request("GET", p + "auth-files/models?name=Main%2020x"), (200, {"models": [{"id": "gpt-6.2-sol"}]}))
        self.assertEqual([self.request("GET", p + "auth-files/models?name=Gone")[0],
                          self.request("GET", p + "auth-files/models?name=Main%2020x", key=None)[0],
                          self.request("POST", p + "reset-quota", {"auth_index": "a" * 24})[0],
                          self.request("GET", p + "config")[0], self.spent], [404, 401, 200, 404, []])

    def test_the_key_does_not_open_the_dashboard(self):
        self.assertEqual(self.request("GET", "/api/status")[0], 403)

    def test_without_a_configured_key_nothing_is_served(self):
        del self.app.config["usage_source_key_file"]
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files")[0], 401)

    def test_key_file_atomic_replace_same_size_same_mtime_invalidates_via_inode(self):
        key_path = Path(self.app.config["usage_source_key_file"])
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files", key="sekret")[0], 200)
        st = key_path.stat()
        tmp_key = key_path.with_name("k.new")
        tmp_key.write_text("newkey\n")  # exact same 7-byte length
        os.utime(tmp_key, ns=(st.st_atime_ns, st.st_mtime_ns))
        tmp_key.replace(key_path)
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files", key="sekret")[0], 401)
        self.assertEqual(self.request("GET", "/t3/v0/management/auth-files", key="newkey")[0], 200)
