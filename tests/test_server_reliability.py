import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from game_room import host_readiness, steam_observation


class ServerReliabilityTests(unittest.TestCase):
    def test_cinnamon_with_no_monitors_takes_precedence_over_xrandr(self):
        reply = json.dumps({"data": [7, [], [], {}]})
        with patch.object(host_readiness, "output", return_value=reply) as probe:
            self.assertIs(host_readiness.active_display(":0"), False)
            self.assertEqual(probe.call_count, 1)
        with patch.object(host_readiness, "output", side_effect=[None, "HDMI-0 connected primary 1920x1080+0+0"]):
            self.assertTrue(host_readiness.active_display(":0"))

    def test_indirect_control_session_requires_exact_station(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            start = int(time.time())
            stamp = steam_observation.local_stamp(start)
            (logs / "streaming_log.txt").write_text(
                f"[{stamp}] Streaming started to station at 0.0.0.0:0, audio channels = 2\n"
                f'\"SessionStats\"\n{{\n\"appid\" \"12\"\n\"TimeSubmitted\" \"{start+5}\"\n}}\n')
            args = logs, "192.0.2.1", "12", start, start + 8
            self.assertIsNone(steam_observation.session_stats(*args, "other-station"))
            self.assertEqual(steam_observation.session_stats(*args, "station")["appid"], 12)
