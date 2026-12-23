import json
import tempfile
from threading import Lock
import time
from types import SimpleNamespace
import unittest

from dashboard import Dashboard
import speed_check

reply = lambda n: {"status_code": 200, "body": 'data: {"type":"response.created"}\n\ndata: {"type":"response.completed","response":{"usage":{"output_tokens":%d}}}' % n}


class Proxy:
    def __init__(self, *replies): self.replies, self.calls = list(replies), []
    def manage(self, path, method="GET", body=None, timeout=None):
        self.calls.append(body)
        time.sleep(0.02)
        return self.replies.pop(0)


class SpeedCheckTest(unittest.TestCase):
    def test_request_asks_for_ultrafast_and_never_carries_a_token(self):
        proxy = Proxy(reply(678))
        res = speed_check.measure(proxy, "index-1", "upstream-1", "gpt-6.2-sol", "0.177.4")
        call, body = proxy.calls[0], json.loads(proxy.calls[0]["data"])
        self.assertEqual((res["status"], res["tokens"], call["auth_index"], call["method"], call["header"]["Authorization"],
                          call["header"]["ChatGPT-Account-ID"], call["header"]["X-Codex-Routing-Hint"],
                          call["header"]["version"], body["model"], body["service_tier"], body["store"]),
                         (200, 678, "index-1", "POST", "Bearer $TOKEN$", "upstream-1",
                          "model=gpt-6.2-sol;tier=ultrafast", "0.177.4", "gpt-6.2-sol", "ultrafast", False))

    def test_every_due_account_is_checked_once_on_the_model_they_share(self):
        proxy, pauses = Proxy(reply(678), reply(673)), []
        app = Dashboard.__new__(Dashboard)
        app.__dict__.update(proxy=proxy, lock=Lock(), speed_checks=speed_check.UltrafastChecks(tempfile.mkdtemp(), 7),
                            inventory_changed=SimpleNamespace(set=lambda: None),
                            ultrafast_targets=[{"name": n, "label": n[:-5].upper(), "auth_index": n, "account_id": None, "models": ms}
                                               for n, ms in (("fd.json", ["gpt-6-astra", "gpt-6.2-astra", "gpt-6.2-sol"]), ("main.json", ["gpt-6.2-sol"]))])
        self.assertEqual(app.check_ultrafast(sleep=pauses.append), ["fd.json", "main.json"])
        self.assertEqual(([json.loads(c["data"])["model"] for c in proxy.calls], [c["auth_index"] for c in proxy.calls], pauses, app.speed_checks.view("main.json")["verdict"]),
                         (["gpt-6.2-sol", "gpt-6.2-sol"], ["fd.json", "main.json"], [speed_check.ATTEMPT_GAP], speed_check.DELIVERING))
        self.assertEqual(app.check_ultrafast(sleep=pauses.append), [])
        proxy.replies += [reply(678), reply(678)]
        self.assertEqual(len(app.check_ultrafast(forced=True, sleep=pauses.append)), 2)

    def test_reverse_scan_tail_lossless_sqlite_store_and_safe_prune(self):
        decoy = 'data: {"type":"response.output_text.delta","delta":"data: {\\"type\\":\\"response.completed\\"}"}\r\n'
        valid_tail = 'data: {"type":"response.completed","response":{"usage":{"output_tokens":512}}}\r\n'
        broken_tail = 'data: {"type":"response.completed","response":BROKEN_JSON\r\n'
        # Scanning backwards past a malformed trailing response.completed recovers the earlier valid count.
        res = speed_check.measure(Proxy({"status_code": 200, "body": decoy * 50 + valid_tail + broken_tail}),
                                  "idx", "acct", "gpt-6.2-sol", "0.177.4")
        self.assertEqual((res["status"], res["tokens"]), (200, 512))
        with tempfile.TemporaryDirectory() as d:
            # Legacy ultrafast-checks.json migrates automatically into SQLite.
            (speed_check.Path(d) / "ultrafast-checks.json").write_text(json.dumps({
                "legacy.json": {"verdict": speed_check.NOT_DELIVERING, "attempted_at": 50}
            }))
            checks = speed_check.UltrafastChecks(d, 7, hot_limit=4)
            self.addCleanup(checks.close)
            self.assertTrue(checks.blocked("legacy.json"))
            self.assertEqual(checks._open_db().execute("PRAGMA cache_size").fetchone()[0], -128)
            sample = [{"status": 200, "tokens": 600, "seconds": 3.0}]
            for i in range(10):
                checks.store(f"acct-{i}.json", speed_check.DELIVERING, sample, "gpt-6.2-sol", now=100 + i)
            # Hot RAM LRU stays bounded while ALL active accounts persist losslessly in SQLite.
            self.assertEqual(len(checks.records), 4)
            for i in range(10):
                self.assertEqual(checks.view(f"acct-{i}.json")["verdict"], speed_check.DELIVERING)
            # Empty active_names NEVER wipes persisted verdicts.
            self.assertEqual(checks.prune([]), 0)
            self.assertTrue(checks.blocked("legacy.json"))
            # Explicit non-empty prune removes only stale entries and persists cleanly across reload.
            self.assertEqual(checks.prune(["acct-0.json", "legacy.json"]), 9)
            self.assertIsNotNone(checks.view("acct-0.json"))
            self.assertIsNone(checks.view("acct-9.json"))
            reloaded = speed_check.UltrafastChecks(d, 7)
            self.addCleanup(reloaded.close)
            self.assertEqual(sorted(reloaded.records), ["acct-0.json", "legacy.json"])
