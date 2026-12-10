import tempfile
import time
import unittest
from pathlib import Path

from game_room import steam_observation as host, stream_report


class StreamReportTests(unittest.TestCase):
    def test_interleaved_batches_finish_only_on_overall_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            prefix = "[2024-02-06 18:49:01] "
            (d / "cloud_log.previous.txt").write_text(prefix + "[AppID 1] Starting sync (up,AC Exit,)\n")
            log = d / "cloud_log.txt"
            log.write_text(prefix + "[AppID 1] Upload OK for file save\n" +
                           prefix + "[AppID 2] Upload complete, result Failure\n")
            self.assertEqual(host.cloud_states(d, ""), {"1": "uploading", "2": "failed"})
            with log.open("a") as f:
                f.write(prefix + "[AppID 1] Upload complete, result OK\n")
            self.assertEqual(host.cloud_states(d, "")["1"], "uploaded")

    def test_exit_status_excludes_prelaunch_and_later_title_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "gameprocess_log.txt").write_text(
                "[2024-02-06 18:49:05] Remove 12 from running list\n"
                "[2024-02-06 19:00:01] AppID 12 adding PID 89 as a tracked process\n")
            (d / "cloud_log.txt").write_text(
                "[2024-02-06 18:01:01] [AppID 12] Upload complete, result OK\n"
                "[2024-02-06 18:49:08] [AppID 12] Upload complete, result Timeout\n"
                "[2024-02-06 19:10:00] [AppID 12] Upload complete, result OK\n")
            end = time.mktime((2024, 2, 6, 18, 49, 9, 0, 0, -1))
            status = host.observe(d, "192.0.2.1", "12", end-500, end)
            self.assertEqual((status["exit"], status["cloud"]), ("exited", "failed"))

    def test_moonlight_global_stats_and_audio_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "moon.log"
            p.write_text("Global video stats\nFrames dropped due to network jitter: 0.18%\n"
                         "Average decoding time: 1.26 ms\n")
            self.assertEqual(stream_report.moon_stats(p, 0), {"jitter": .18, "decode": 1.26})
            self.assertEqual(stream_report.moon_stats(p, time.time() + 120), {})
        row = dict(route="moonlight", game="moonlight", begin=1, end=30, audio={"HDMI": 3, "Other output": 1})
        text = stream_report.describe(row)
        self.assertIn("HDMI 3", text)
        self.assertIn("Other output 1", text)
        self.assertIn("timing unavailable", text)
