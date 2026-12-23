import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "bot"))
import poolpilot_notice  # noqa: E402

at = lambda day, hour, minute: datetime(2026, 11, day, hour, minute, tzinfo=timezone(timedelta(hours=-5)))


class NoticeTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        os.environ["POOLPILOT_NOTICE_DIR"] = d.name
        self.addCleanup(os.environ.pop, "POOLPILOT_NOTICE_DIR", None)

    def run_(self, moment, *argv):
        return poolpilot_notice.main(list(argv), now=moment)

    def failed(self, moment, http=None):
        return self.run_(moment, "check-failed", "--error", "err", *(["--http", str(http)] if http else []))

    def test_replay_of_the_november_outage_tells_mem_once_a_day_and_never_twice(self):
        self.assertEqual(self.run_(at(6, 14, 46), "check-ok"), "OK")
        self.assertTrue(self.failed(at(6, 15, 4), 502).startswith("SILENT: unreachable for 0 min"))
        self.assertTrue(self.failed(at(6, 15, 21)).startswith("SILENT: unreachable for 17 min"))
        self.assertEqual(self.failed(at(6, 16, 4)), "NOTIFY")
        self.assertTrue(self.run_(at(6, 16, 5), "delivered", "--message-id", "t193s657").startswith("CONFIRMED"))
        self.assertEqual(self.failed(at(6, 23, 50)), "SILENT: today's notice was delivered at 4:05 PM (message t193s657).")
        self.assertEqual(self.failed(at(7, 8, 3)), "NOTIFY")
        self.run_(at(7, 8, 3), "delivered", "--message-id", "t198s676")
        self.assertEqual(self.failed(at(7, 8, 22)), "SILENT: today's notice was delivered at 8:03 AM (message t198s676).")
        self.assertEqual(self.run_(at(7, 16, 4), "check-ok"), "OK")
        state = json.loads(self.run_(at(7, 16, 5), "status"))
        self.assertEqual((state["unreachable_since"], state["notice"]["day"], state["notice"]["status"],
                          state["notice"]["attempts"]), (None, "2026-11-07", "confirmed", 1))

    def test_a_send_cut_off_before_its_result_is_looked_up_never_resent_blind(self):
        self.failed(at(7, 6, 0))
        self.assertEqual(self.failed(at(7, 8, 3)), "NOTIFY")
        self.assertEqual(self.failed(at(7, 8, 22)), "SILENT: a send started at 8:03 AM is still awaiting its result.")
        self.assertTrue(self.failed(at(7, 8, 36)).startswith("VERIFY: the send started at 8:03 AM was never confirmed."))
        self.run_(at(7, 8, 52), "delivered", "--message-id", "t198s676")
        self.assertTrue(self.failed(at(7, 9, 3)).startswith("SILENT: today's notice was delivered"))

    def test_checks_jsonl_is_bounded_by_entry_count_and_size(self):
        directory = Path(os.environ["POOLPILOT_NOTICE_DIR"])
        book = poolpilot_notice.Book(directory)
        self.addCleanup(book.lock.close)
        for i in range(poolpilot_notice.MAX_LOG_ENTRIES + 250):
            book.log({"at": f"2026-11-06T00:00:{i % 60:02d}Z", "ok": True, "seq": i})
        lines = (directory / "checks.jsonl").read_text().splitlines()
        self.assertLessEqual(len(lines), poolpilot_notice.MAX_LOG_ENTRIES)
        self.assertEqual(json.loads(lines[-1])["seq"], poolpilot_notice.MAX_LOG_ENTRIES + 249)
        # Also verify hard byte-size cap produces valid JSONL containing the newest entry.
        big_error = "E" * 8000
        for i in range(90):
            book.log({"at": "2026-11-07T00:00:00Z", "ok": False, "seq": i, "error": big_error})
        raw = (directory / "checks.jsonl").read_bytes()
        self.assertLessEqual(len(raw), poolpilot_notice.MAX_LOG_BYTES)
        parsed = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
        self.assertEqual(parsed[-1]["seq"], 89)
