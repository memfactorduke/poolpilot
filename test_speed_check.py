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

    def test_a_refused_or_unanswered_request_is_not_a_measurement(self):
        self.assertEqual(speed_check.measure(Proxy(reply(0, 429)), "i", None, "m", "v")["status"], 429)
        failed = speed_check.measure(Proxy(OSError("timed out")), "i", None, "m", "v")
        self.assertEqual((failed["status"], failed["tokens"]), (0, 0))
        self.assertFalse(speed_check.complete(failed))
        # A reply cut short can't be timed.
        self.assertFalse(speed_check.complete(sample(tokens=120, seconds=0.5)))


class JudgeTest(unittest.TestCase):
    def test_one_fast_reply_is_enough_and_costs_one_request(self):
        sent = []
        verdict, samples = speed_check.run(lambda: sent.append(1) or FAST, sleep=lambda _: self.fail("no retry"))
        self.assertEqual((verdict, len(samples), len(sent)), (DELIVERING, 1, 1))

    def test_fast_speed_is_below_the_floor(self):
        # Fast generates about 72 tokens a second; even with no wait for the first token it can't pass.
        self.assertEqual(speed_check.judge([sample(seconds=678 / 72), sample(seconds=678 / 72)]), NOT_DELIVERING)

    def test_two_slow_replies_are_needed_before_an_account_is_marked(self):
        queue = [SLOW, SLOW]
        pauses = []
        verdict, samples = speed_check.run(lambda: queue.pop(0), pauses.append)
        self.assertEqual((verdict, len(samples), pauses), (NOT_DELIVERING, 2, [speed_check.ATTEMPT_GAP]))
        # A slow first token on one reply doesn't condemn the account when the retry is fast.
        queue = [SLOW, FAST]
        self.assertEqual(speed_check.run(lambda: queue.pop(0), lambda _: None)[0], DELIVERING)

    def test_failed_requests_decide_nothing(self):
        for queue in ([FAILED, FAILED], [SLOW, FAILED], [FAILED, SLOW]):
            self.assertIsNone(speed_check.run(lambda: queue.pop(0), lambda _: None)[0])


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.checks = UltrafastChecks(self.directory.name, 7)

    @staticmethod
    def at(day, hour, minute=0):
        return datetime(2026, 11, day, hour, minute).timestamp()

    def test_a_passing_account_is_checked_once_each_morning(self):
        self.assertTrue(self.checks.due("fd.json", self.at(19, 6)))  # never checked
        self.assertTrue(self.checks.store("fd.json", DELIVERING, [FAST], "gpt-6.2-sol", self.at(19, 19, 30)))
        self.assertFalse(self.checks.due("fd.json", self.at(19, 23)))
        self.assertFalse(self.checks.due("fd.json", self.at(20, 6, 59)))
        self.assertTrue(self.checks.due("fd.json", self.at(20, 7)))
        self.assertFalse(self.checks.store("fd.json", DELIVERING, [FAST], "gpt-6.2-sol", self.at(20, 7)))
        self.assertFalse(self.checks.due("fd.json", self.at(20, 12)))
        self.assertEqual(self.checks.view("fd.json")["tok_s"], 282.5)

    def test_an_account_that_is_not_getting_ultrafast_is_rechecked_every_few_hours(self):
        self.assertTrue(self.checks.store("fd.json", NOT_DELIVERING, [SLOW, SLOW], "gpt-6.2-sol", self.at(19, 7)))
        self.assertTrue(self.checks.blocked("fd.json"))
        self.assertFalse(self.checks.due("fd.json", self.at(19, 9, 59)))
        self.assertTrue(self.checks.due("fd.json", self.at(19, 10)))
        self.assertTrue(self.checks.store("fd.json", DELIVERING, [SLOW, FAST], "gpt-6.2-sol", self.at(19, 10)))
        self.assertFalse(self.checks.blocked("fd.json"))

    def test_an_unreadable_check_keeps_the_verdict_and_retries_with_backoff(self):
        self.checks.store("fd.json", NOT_DELIVERING, [SLOW, SLOW], "gpt-6.2-sol", self.at(19, 7))
        self.assertFalse(self.checks.store("fd.json", None, [FAILED, FAILED], "gpt-6.2-sol", self.at(19, 10)))
        self.assertTrue(self.checks.blocked("fd.json"))
        self.assertEqual(self.checks.view("fd.json")["checked_at"], int(self.at(19, 7)))
        self.assertFalse(self.checks.due("fd.json", self.at(19, 10, 29)))
        self.assertTrue(self.checks.due("fd.json", self.at(19, 10, 30)))
        self.checks.store("fd.json", None, [FAILED, FAILED], "gpt-6.2-sol", self.at(19, 10, 30))
        self.assertFalse(self.checks.due("fd.json", self.at(19, 11, 29)))
        self.assertTrue(self.checks.due("fd.json", self.at(19, 11, 30)))

    def test_checks_survive_a_restart(self):
        self.checks.store("fd.json", NOT_DELIVERING, [SLOW, SLOW], "gpt-6.2-sol", self.at(19, 7))
        again = UltrafastChecks(self.directory.name, 7)
        self.assertTrue(again.blocked("fd.json"))
        self.assertFalse(again.due("fd.json", self.at(19, 8)))
        self.assertEqual(oct((Path(self.directory.name) / "ultrafast-checks.json").stat().st_mode & 0o777), "0o600")
        (Path(self.directory.name) / "ultrafast-checks.json").write_text("not json")
        self.assertFalse(UltrafastChecks(self.directory.name).blocked("fd.json"))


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

    def test_an_account_no_longer_ready_is_left_alone(self):
        proxy = Proxy()
        app = watcher(proxy, [target("fd.json", ["gpt-6.2-sol"])])

        class Paused(UltrafastChecks):
            def due(inner, name, now=None):
                app.ultrafast_targets = []  # the next inventory pass dropped it: paused, signed out or cooling
                return True

        app.speed_checks = Paused(tempfile.mkdtemp(), 7)
        self.assertEqual(app.check_ultrafast(sleep=lambda _: None), [])
        self.assertEqual(proxy.calls, [])


if __name__ == "__main__":
    unittest.main()
