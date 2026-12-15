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
