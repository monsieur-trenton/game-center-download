import copy
import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from game_room import stream_link as link
from game_room import stream_link_host as host


def trial(profile="General", missed=0):
    return {"host": "paired", "at": 100, "stable": True,
            "station": {"device": "eth0", "address": "192.0.2.1"},
            "server": {"profile": profile, "uuid": profile, "device": "wlan1",
                       "address": "192.0.2.2", "kind": "wifi"},
            "metrics": {"seconds": 325, "payload_mbps": 14.976, "missing_packets": missed,
                        "gaps_over_50_ms": 6, "longest_arrival_gap_ms": 90.0, "expected_packets": 507000}}


class StreamLinkTests(unittest.TestCase):
    def test_wifi_lock_must_match_measured_radio(self):
        def output(*args):
            if args[0] == "ip":
                return '[{"dev":"wifi7"}]'
            if args[0] == "iw":
                return "Connected to 11:22:33:44:55:66 (on wifi7)\n freq: 5240.0"
            if args[-1] == "wifi7":
                return "wifi\nLiving Room\nsaved-id"
            return "00:11:22:33:44:55"
        with patch.object(host, "output", side_effect=output):
            route = host.route("192.0.2.1", "192.0.2.2")
        self.assertEqual(route["mhz"], 5240)
        self.assertFalse(route["pinned"])
        self.assertEqual(route["profile"], "Living Room")

    def test_short_and_sustained_limits_and_change_mid_run(self):
        current = trial()
        self.assertTrue(link.passes(current["metrics"]))
        current["metrics"]["seconds"] = 30
        self.assertFalse(link.passes(current["metrics"]))
        current["metrics"]["gaps_over_50_ms"] = 0
        self.assertTrue(link.passes(current["metrics"]))
        current["metrics"]["longest_arrival_gap_ms"] = 100
        self.assertFalse(link.passes(current["metrics"]))
        current["stable"] = False
        self.assertIn("route changed", link.suggest(current, [trial("Locked")]))

    def test_switch_needs_repeats_evening_and_matching_gameplay(self):
        import time
        current, other = trial(missed=1), trial("Game Wi-Fi")
        evening = time.mktime((2024, 2, 7, 19, 0, 0, 0, 0, -1))
        history = [dict(other, at=evening + i * 400) for i in range(3)]
        game = dict(host="paired", end=evening, stable=True,
                    path={"station": current["station"], "server": other["server"]},
                    steam={"stats": {"TimeSubmitted": 1500, "start": 100, "ResolutionX": 1920,
                                     "ResolutionY": 1080, "BandwidthLimit": 15000, "FramerateLimit": 60,
                                     "SlowNetworkPercent": .8}})
        self.assertIn("Try Game Wi-Fi", link.suggest(current, history, [game]))
        for tests, games in ((history[:1], [game]), (history, []),
                             ([dict(r, at=evening-8*3600) for r in history], [game]),
                             (history + [trial("Game Wi-Fi", missed=4)], [game]),
                             (history, [dict(game, stable=False)])):
            self.assertNotIn("Try Game Wi-Fi", link.suggest(current, tests, games))
        self.assertIn("3/3", link.evidence(current, history, [game]))
        self.assertIn("worst", link.evidence(current, history, [game]))

    def test_stall_clues_use_intervals_and_surrounding_frames(self):
        frames = [[0, 0, 0, 100], [1, 17, 17, 117], [2, 33, 100, 201],
                  [3, 49, 116, 290], [4, 150, 217, 391]]
        stalls = link.stall_details(frames, {"samples": []})["stalls"]
        self.assertEqual([s["clue"] for s in stalls], ["Gap present at receiver network stack",
                         "Receiver read packets late", "Sender paced late"])
        self.assertEqual(stalls[0]["frames"], frames[:4])
        self.assertIn("101.0 ms", link.worst_stall({"stalls": stalls}))
        frames[2][0] = 12
        self.assertEqual(link.stall_details(frames, {})["stalls"][0]["clue"], "Timing inconclusive")

    def test_received_packet_masks_count_missing_and_incomplete_groups(self):
        stats = link.statistics(1, 2, {0: 3, 1: 1}, [16.5])
        self.assertEqual(stats["missing_packets"], 117)
        self.assertEqual(stats["incomplete_or_missing_frames"], 59)

    def test_legacy_port_and_ipv6_setup_addresses(self):
        for value, expected in (("192.0.2.1:48189", "192.0.2.1"), ("2001:db8::1", "2001:db8::1"),
                                ("[2001:db8::1]:48189", "2001:db8::1")):
            self.assertEqual(str(link.configured_address(value)), expected)

    def test_busy_viewer_lock_and_cancel_preserve_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "stream.json").write_text(json.dumps({"address": "192.0.2.2", "ssh_config": "/example"}))
            with patch.object(link, "STATE", base), patch.object(link.settings, "CONFIG", base), \
                    patch.object(link.settings, "ssh_host", return_value="paired"), \
                    patch.object(link, "receive", side_effect=lambda *a: trial()) as receive, \
                    patch.object(link, "marked_processes", return_value={42}) as viewers:
                with self.assertRaisesRegex(RuntimeError, "stream is open"):
                    link.measure(325, 26, report=True)
                viewers.return_value = set()
                with (base / "test.lock").open("a") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        link.measure(325, 26, report=True)
                receive.assert_not_called()
                result = link.measure(325, 26, report=True)
                saved = (base / "results.json").read_bytes()
                self.assertEqual(link.summary(link.latest_record()), link.summary(result))
                with self.assertRaisesRegex(RuntimeError, "canceled"):
                    link.measure(325, 26, report=True, cancelled=lambda: True)
                self.assertEqual((base / "results.json").read_bytes(), saved)
