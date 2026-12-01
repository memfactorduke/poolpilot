import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "bot"))
import poolpilot_notice  # noqa: E402

EST = timezone(timedelta(hours=-5))


def at(day, hour, minute):
    return datetime(2026, 11, day, hour, minute, tzinfo=EST)


class NoticeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        os.environ["POOLPILOT_NOTICE_DIR"] = directory.name
        self.addCleanup(os.environ.pop, "POOLPILOT_NOTICE_DIR", None)

    def run_(self, moment, *argv):
        return poolpilot_notice.main(list(argv), now=moment)

    def failed(self, moment, error="fetch failed", http=None):
        argv = ["check-failed", "--error", error] + (["--http", str(http)] if http else [])
        return self.run_(moment, *argv)

    def test_replay_of_the_november_outage_tells_mem_once_a_day_and_never_twice(self):
        self.assertEqual(self.run_(at(6, 14, 46), "check-ok"), "OK")
        self.assertTrue(self.failed(at(6, 15, 4), "PoolPilot hub answered HTTP 502", 502).startswith("SILENT: unreachable for 0 min"))
        self.assertTrue(self.failed(at(6, 15, 21)).startswith("SILENT: unreachable for 17 min"))
        self.assertEqual(self.failed(at(6, 16, 4)), "NOTIFY")
        self.assertTrue(self.run_(at(6, 16, 5), "delivered", "--message-id", "t193s657").startswith("CONFIRMED"))
        for moment in (at(6, 16, 15), at(6, 23, 50)):
            self.assertEqual(self.failed(moment), "SILENT: today's notice was delivered at 4:05 PM (message t193s657).")

        # The real failure: the 8:03 send succeeded, then the 8:22 and 8:36 runs re-sent it.
        self.assertEqual(self.failed(at(7, 8, 3)), "NOTIFY")
        self.run_(at(7, 8, 3), "delivered", "--message-id", "t198s676")
        for moment in (at(7, 8, 22), at(7, 8, 36), at(7, 15, 48)):
            self.assertEqual(self.failed(moment, "Network error reaching the connector"),
                             "SILENT: today's notice was delivered at 8:03 AM (message t198s676).")

        self.assertEqual(self.run_(at(7, 16, 4), "check-ok"), "OK")
        state = json.loads(self.run_(at(7, 16, 5), "status"))
        self.assertIsNone(state["unreachable_since"])
        self.assertEqual((state["notice"]["day"], state["notice"]["status"], state["notice"]["attempts"]),
                         ("2026-11-07", "confirmed", 1))

    def test_a_send_cut_off_before_its_result_is_looked_up_never_resent_blind(self):
        self.failed(at(7, 6, 0))
        self.assertEqual(self.failed(at(7, 8, 3)), "NOTIFY")  # the run dies before `delivered`
        self.assertEqual(self.failed(at(7, 8, 22)), "SILENT: a send started at 8:03 AM is still awaiting its result.")
        self.assertTrue(self.failed(at(7, 8, 36)).startswith("VERIFY: the send started at 8:03 AM was never confirmed."))
        self.assertTrue(self.failed(at(7, 8, 51)).startswith("VERIFY"))
        # The lookup finds the 8:03 SendToUser success.
        self.run_(at(7, 8, 52), "delivered", "--message-id", "t198s676")
        self.assertTrue(self.failed(at(7, 9, 3)).startswith("SILENT: today's notice was delivered"))

    def test_a_failed_send_is_retried_up_to_three_times_a_day(self):
        self.failed(at(7, 6, 0))
        for minute in (0, 15, 30):
            self.assertEqual(self.failed(at(7, 8, minute)), "NOTIFY")
            self.assertTrue(self.run_(at(7, 8, minute + 1), "delivery-failed", "--error", "SendToUser 500").startswith("FAILED"))
        self.assertEqual(self.failed(at(7, 8, 45)), "SILENT: 3 sends failed today; no more tries until tomorrow.")
        self.assertEqual(self.failed(at(8, 0, 5)), "NOTIFY")  # a new day

    def test_a_recovery_restarts_the_hour_and_404_is_always_silent(self):
        self.failed(at(7, 9, 0))
        self.run_(at(7, 9, 50), "check-ok")
        self.assertTrue(self.failed(at(7, 10, 5)).startswith("SILENT: unreachable for 0 min"))
        self.assertEqual(self.failed(at(7, 12, 0), "alerts not deployed", 404), "SILENT: HTTP 404 always stays silent.")

    def test_every_check_is_logged_verbatim(self):
        self.failed(at(7, 15, 3), "Network error reaching the connector (cause: UND_ERR_CONNECT_TIMEOUT)")
        self.run_(at(7, 16, 4), "check-ok")
        lines = [json.loads(line) for line in (self.directory / "checks.jsonl").read_text().splitlines()]
        self.assertEqual(lines[0]["error"], "Network error reaching the connector (cause: UND_ERR_CONNECT_TIMEOUT)")
        self.assertEqual((lines[0]["at"], lines[1]["ok"]), ("2026-11-07T15:03:00-05:00", True))


if __name__ == "__main__":
    unittest.main()
