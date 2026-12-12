from datetime import datetime
import json
from pathlib import Path
import tempfile
from threading import Lock
import time
import unittest

from dashboard import Dashboard
import speed_check
from speed_check import DELIVERING, NOT_DELIVERING, UltrafastChecks


def sample(tokens=678, seconds=2.4, status=200):
    return {"status": status, "tokens": tokens, "seconds": seconds}


FAST = sample(seconds=2.4)      # 283 tokens a second: Ultrafast
SLOW = sample(seconds=13.5)     # 50 tokens a second: served at Standard
FAILED = sample(tokens=0, seconds=0.4, status=429)


def reply(tokens, status=200):
    lines = ['data: {"type":"response.created","response":{}}',
             'data: {"type":"response.output_text.delta","delta":"1. 1 + 1 = 2"}',
             'data: {"type":"response.completed","response":{"usage":{"output_tokens":%d}}}' % tokens]
    return {"status_code": status, "body": "\n\n".join(lines)}


class Proxy:
    """Answers the account-call route with the queued replies, in order."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def manage(self, path, method="GET", body=None, timeout=None):
        self.calls.append(body)
        time.sleep(0.02)  # a real reply takes time; an instant one would have no rate
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class MeasureTest(unittest.TestCase):
    def test_request_asks_for_ultrafast_and_never_carries_a_token(self):
        proxy = Proxy(reply(678))
        result = speed_check.measure(proxy, "index-1", "upstream-1", "gpt-6.2-sol", "0.166.0")
        self.assertEqual((result["status"], result["tokens"]), (200, 678))
        call = proxy.calls[0]
        self.assertEqual((call["auth_index"], call["method"]), ("index-1", "POST"))
        self.assertEqual(call["header"]["Authorization"], "Bearer $TOKEN$")
        self.assertEqual(call["header"]["ChatGPT-Account-ID"], "upstream-1")
        body = json.loads(call["data"])
        self.assertEqual((body["model"], body["service_tier"], body["store"]), ("gpt-6.2-sol", "ultrafast", False))


class Woken:
    def __init__(self):
        self.count = 0

    def set(self):
        self.count += 1


def watcher(proxy, targets):
    app = Dashboard.__new__(Dashboard)
    app.proxy = proxy
    app.lock = Lock()
    app.speed_checks = UltrafastChecks(tempfile.mkdtemp(), 7)
    app.ultrafast_targets = targets
    app.inventory_changed = Woken()
    return app


def target(name, models, index=None):
    return {"name": name, "label": name[:-5].upper(), "auth_index": index or name, "account_id": None, "models": models}


class WatchTest(unittest.TestCase):
    def test_every_due_account_is_checked_once_on_the_model_they_share(self):
        proxy = Proxy(reply(678), reply(673))
        app = watcher(proxy, [target("fd.json", ["gpt-6-astra", "gpt-6.2-astra", "gpt-6.2-sol"]),
                              target("main.json", ["gpt-6.2-sol"])])
        pauses = []
        self.assertEqual(app.check_ultrafast(sleep=pauses.append), ["fd.json", "main.json"])
        self.assertEqual([json.loads(call["data"])["model"] for call in proxy.calls], ["gpt-6.2-sol", "gpt-6.2-sol"])
        self.assertEqual([call["auth_index"] for call in proxy.calls], ["fd.json", "main.json"])
        self.assertEqual(pauses, [speed_check.ATTEMPT_GAP])  # one at a time, never together
        self.assertEqual(app.speed_checks.view("main.json")["verdict"], DELIVERING)
        # Nothing is due again until the next morning, so a second pass sends nothing.
        self.assertEqual(app.check_ultrafast(sleep=pauses.append), [])
        self.assertEqual(len(proxy.calls), 2)
        # "Check now" sends them again.
        proxy.replies += [reply(678), reply(678)]
        self.assertEqual(len(app.check_ultrafast(forced=True, sleep=pauses.append)), 2)


if __name__ == "__main__":
    unittest.main()
