import gzip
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

    def test_checks_jsonl_append_only_and_lossless_gzip_rotation(self):
        directory = Path(os.environ["POOLPILOT_NOTICE_DIR"])
        self.assertEqual(poolpilot_notice.ROTATE_LOG_BYTES, 4 * 1024 * 1024)
        self.assertEqual(poolpilot_notice.ROTATE_CHUNK_BYTES, 65536)
        book = poolpilot_notice.Book(directory)
        self.addCleanup(book.lock.close)
        # Never destructively trims entries past 1,000 lines: all 1,300 lines remain verbatim.
        for i in range(1300):
            book.log({"at": f"2026-11-06T00:00:{i % 60:02d}Z", "ok": True, "seq": i})
        lines = (directory / "checks.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1300)
        self.assertEqual((json.loads(lines[0])["seq"], json.loads(lines[-1])["seq"]), (0, 1299))

        # When active log exceeds rotation threshold, stream-rotates losslessly into checks.YYYY-MM.jsonl.gz.
        rot_dir = directory / "rot"
        rot_book = poolpilot_notice.Book(rot_dir, rotate_bytes=128 * 1024)
        self.addCleanup(rot_book.lock.close)
        big_error = "E" * 8000
        for i in range(40):  # ~320 KiB -> triggers 2 rotations in the same month + active remainder
            rot_book.log({"at": "2026-11-07T00:00:00Z", "ok": False, "seq": i, "error": big_error})
        archive = rot_dir / "checks.2026-11.jsonl.gz"
        self.assertTrue(archive.exists())
        self.assertLessEqual((rot_dir / "checks.jsonl").stat().st_size, 128 * 1024)
        recovered = []
        with gzip.open(archive, "rt", encoding="utf-8") as stream:
            recovered.extend(json.loads(line)["seq"] for line in stream if line.strip())
        active_raw = (rot_dir / "checks.jsonl").read_text(encoding="utf-8")
        recovered.extend(json.loads(line)["seq"] for line in active_raw.splitlines() if line.strip())
        self.assertEqual(recovered, list(range(40)))
