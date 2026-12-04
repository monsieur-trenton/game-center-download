import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from game_room.retro_display import ensure_tv_mode, poll_mode_guard, tv_mode_change, wait_with_mode_guard


TV = '''Screen 0: current 3840 x 2160
DP-1 disconnected
HDMI-2 connected 3840x2160+0+0
   3840x2160 30.00*+ 24.00
   1920x1080 60.00 59.94 30.00
'''


class RetroDisplayTests(unittest.TestCase):
    def test_30hz_tv_needs_change_and_1080p30_does_too(self):
        self.assertEqual(tv_mode_change(TV), "HDMI-2")
        self.assertEqual(tv_mode_change(TV.replace("60.00 59.94 30.00", "60.00 59.94 30.00*")), "HDMI-2")

    def test_correct_mode_is_unchanged(self):
        self.assertIsNone(tv_mode_change(TV.replace("30.00*+", "30.00+").replace("60.00 59.94", "60.00* 59.94")))

    def test_unknown_multi_monitor_or_unsupported_display_is_unchanged(self):
        for data in [TV.replace("HDMI-2", "Virtual-0"), TV + "DP-2 connected 1920x1080+0+0\n",
                     TV.replace("60.00 59.94 30.00", "30.00")]:
            self.assertIsNone(tv_mode_change(data))

    @patch("game_room.startup.local_session", return_value=None)
    def test_rdp_or_ssh_never_queries_or_changes_displays(self, local):
        run = Mock()
        self.assertFalse(ensure_tv_mode({"DISPLAY": ":10"}, run))
        run.assert_not_called()

    @patch("game_room.startup.local_session", return_value={"Seat": "seat0"})
    def test_local_tv_change_uses_explicit_mode_and_refresh(self, local):
        run = Mock(return_value=SimpleNamespace(stdout=TV))
        self.assertTrue(ensure_tv_mode({"DISPLAY": ":0"}, run))
        self.assertEqual(run.call_args.args[0],
                         ["xrandr", "--output", "HDMI-2", "--mode", "1920x1080", "--rate", "60"])

    def test_remote_child_exit_status_is_preserved_without_monitor(self):
        child = Mock()
        child.wait.return_value = 7
        self.assertEqual(wait_with_mode_guard(child, {"DISPLAY": ":10"}, None), 7)

    @patch("game_room.retro_display.time.sleep")
    @patch("game_room.retro_display.ensure_tv_mode", return_value=True)
    def test_display_change_is_repaired_and_monitor_stops_with_child(self, repair, sleep):
        child = Mock()
        child.poll.side_effect = [None, 0]
        child.wait.return_value = 0
        connection = Mock()
        connection.pending_events.side_effect = [1, 1, 0]
        note = Mock()
        self.assertEqual(wait_with_mode_guard(child, {"DISPLAY": ":0"}, connection, note), 0)
        repair.assert_called_once_with({"DISPLAY": ":0"})
        connection.close.assert_called_once()
        note.assert_any_call("restored TV to 1920x1080 at 60Hz")

    def test_monitor_failure_still_waits_for_game_instead_of_ending_ownership(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.return_value = 0
        connection = Mock()
        connection.pending_events.side_effect = OSError("display disconnected")
        self.assertEqual(wait_with_mode_guard(child, {}, connection), 0)
        child.wait.assert_called_once()
        child.terminate.assert_not_called()
        child.kill.assert_not_called()
        connection.close.assert_called_once()

    def test_full_log_and_lost_display_do_not_release_child_or_hide_its_exit_status(self):
        child, connection = Mock(), Mock()
        child.poll.return_value = None
        child.wait.return_value = 7
        connection.pending_events.side_effect = OSError("display disconnected")
        connection.close.side_effect = OSError("display disconnected")
        self.assertEqual(wait_with_mode_guard(child, {}, connection, Mock(side_effect=OSError("disk full"))), 7)
        child.wait.assert_called_once()
        connection.close.assert_called_once()


class PollModeGuardTests(unittest.TestCase):
    def test_idle_poll_does_not_query_or_change_the_display(self):
        connection, repair = Mock(), Mock()
        connection.pending_events.return_value = 0
        with patch("game_room.retro_display.select.select", return_value=([], [], [])):
            self.assertIs(poll_mode_guard(connection, {"DISPLAY": ":0"}, repair=repair), connection)
        repair.assert_not_called()

    def test_mode_event_is_repaired_and_repair_failure_keeps_guarding(self):
        connection, note = Mock(), Mock()
        connection.pending_events.side_effect = [1, 1, 1, 0]  # Readiness, then two queued events.
        repair = Mock(side_effect=OSError("xrandr busy"))
        self.assertIs(poll_mode_guard(connection, {"DISPLAY": ":0"}, note, repair), connection)
        repair.assert_called_once_with({"DISPLAY": ":0"})
        self.assertEqual(connection.next_event.call_count, 2)
        connection.close.assert_not_called()

    def test_monitor_failure_disarms_without_closing_or_raising(self):
        connection = Mock()
        connection.pending_events.side_effect = OSError("display lost")
        self.assertIsNone(poll_mode_guard(connection, {}))
        connection.close.assert_not_called()  # The owner closes the original connection.
        self.assertIsNone(poll_mode_guard(None, {}))

    @patch("game_room.retro_display.ensure_tv_mode")
    @patch("game_room.startup.local_session", return_value=None)
    def test_monitor_can_open_without_an_immediate_modeset(self, local, repair):
        from game_room.retro_display import open_mode_monitor
        self.assertIsNone(open_mode_monitor({"DISPLAY": ":10"}, repair=False))
        repair.assert_not_called()
