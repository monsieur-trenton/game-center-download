import tempfile
import subprocess
import time
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from game_room.adapters import LaunchAdapter, State, steam_game_command, steam_link_available
from game_room.controller import Axis, Event, Navigation, axis_value, decode
from game_room.storage import load_json, save_json
from game_room.display import auto_ui_scale, display_lock_name


class LifecycleTests(unittest.TestCase):
    def test_stream_client_detection_uses_current_user_and_handles_missing_or_slow_flatpak(self):
        with patch("game_room.adapters.shutil.which", return_value=None), patch("game_room.adapters.subprocess.run") as run:
            self.assertFalse(steam_link_available())
            run.assert_not_called()
        with patch("game_room.adapters.shutil.which", return_value="/usr/bin/flatpak"), \
             patch("game_room.adapters.subprocess.run", side_effect=subprocess.TimeoutExpired(["flatpak"], 5)):
            self.assertFalse(steam_link_available())
        with patch("game_room.adapters.shutil.which", return_value="/usr/bin/flatpak"), \
             patch("game_room.adapters.subprocess.run", return_value=Mock(returncode=0)) as run:
            self.assertTrue(steam_link_available())
        self.assertEqual(run.call_args.args[0], ["flatpak", "info", "com.valvesoftware.SteamLink"])
        self.assertNotIn("env", run.call_args.kwargs)

    def test_steam_game_commands_keep_ids_as_arguments_and_reject_invalid_ids(self):
        self.assertEqual(steam_game_command("2455180"), ["steam", "-applaunch", "2455180"])
        for value in ("", "0", "-1", "2455180 --other-option", "$(touch /tmp/no)", 2455180):
            with self.subTest(value=value), self.assertRaises(ValueError):
                steam_game_command(value)

    def test_missing_application_recovers_and_allows_retry(self):
        adapter = LaunchAdapter()
        self.assertFalse(adapter.start(["/no/such/game-room-program"]))
        self.assertEqual(adapter.state, State.FAILED)
        self.assertTrue(adapter.start(["/usr/bin/true"]))
        adapter.process.wait(timeout=3)
        adapter.check()
        self.assertEqual(adapter.state, State.IDLE)

    def test_steam_style_handoff_needs_explicit_return(self):
        adapter = LaunchAdapter()
        self.assertTrue(adapter.start(["/usr/bin/true"], manual_return=True))
        adapter.process.wait(timeout=3)
        self.assertFalse(adapter.check())
        self.assertEqual(adapter.state, State.ACTIVE)
        with self.assertRaises(RuntimeError):
            adapter.start(["/usr/bin/true"])
        adapter.finish()
        self.assertEqual(adapter.state, State.IDLE)

    def test_nonzero_application_exit_is_failure(self):
        adapter = LaunchAdapter()
        adapter.start(["/usr/bin/false"], manual_return=True)
        adapter.process.wait(timeout=3)
        adapter.check()
        self.assertEqual(adapter.state, State.FAILED)

    def test_exit_from_home_does_not_kill_game(self):
        adapter = LaunchAdapter()
        adapter.start(["/usr/bin/sleep", "0.5"], manual_return=True)
        process = adapter.process
        adapter.finish()
        self.assertIsNone(process.poll())
        process.wait(timeout=3)


class InputTests(unittest.TestCase):
    def test_rdp_preview_is_independent_but_same_x_server_remains_single_instance(self):
        self.assertEqual(display_lock_name(":0"), display_lock_name(":0.0"))
        self.assertEqual(display_lock_name(":10"), display_lock_name(":10.0"))
        self.assertNotEqual(display_lock_name(":0"), display_lock_name(":10"))
        self.assertNotEqual(display_lock_name("host-a:0"), display_lock_name("host-b:0"))
    def test_quick_stick_reversal_and_selection_are_not_dropped(self):
        nav = Navigation()
        mapping = {"right": ["axis", 0, 1], "left": ["axis", 0, -1], "select": ["button", 0, 1]}
        self.assertEqual(nav.action(1, ("axis", 0, 1), mapping, now=1), "right")
        self.assertEqual(nav.action(1, ("axis", 0, -1), mapping, now=1.05), "left")
        self.assertEqual(nav.action(1, ("button", 0, 1), mapping, now=1.06), "select")

    def test_face_button_bounce_still_does_not_double_select(self):
        nav = Navigation()
        mapping = {"select": ["button", 0, 1]}
        self.assertEqual(nav.action(1, ("button", 0, 1), mapping, now=1), "select")
        nav.action(1, ("button", 0, 0), mapping, now=1.01)
        self.assertIsNone(nav.action(1, ("button", 0, 1), mapping, now=1.02))
        nav.action(1, ("button", 0, 0), mapping, now=1.03)
        self.assertEqual(nav.action(1, ("button", 0, 1), mapping, now=1.2), "select")

    def test_tv_scaling_and_smaller_remote_displays(self):
        self.assertEqual(auto_ui_scale(3840, 2160), 2)
        self.assertEqual(auto_ui_scale(1920, 1080), 1)
        self.assertEqual(auto_ui_scale(1366, 768), 1)
        self.assertEqual(auto_ui_scale(3840, 1080), 1)

    def test_unmapped_controller_cannot_select(self):
        nav = Navigation()
        self.assertIsNone(nav.action(1, ("button", 0, 1), {}, now=1))

    def test_duplicate_presses_are_not_duplicate_actions(self):
        nav = Navigation()
        mapping = {"select": ["button", 2, 1]}
        self.assertEqual(nav.action(1, ("button", 2, 1), mapping, now=1), "select")
        self.assertIsNone(nav.action(1, ("button", 2, 1), mapping, now=2))
        nav.action(1, ("button", 2, 0), mapping, now=3)
        self.assertEqual(nav.action(1, ("button", 2, 1), mapping, now=4), "select")

    def test_identical_controllers_keep_distinct_input_state(self):
        nav = Navigation()
        mapping = {"select": ["button", 0, 1]}
        self.assertEqual(nav.action(1, ("button", 0, 1), mapping, now=1), "select")
        self.assertEqual(nav.action(2, ("button", 0, 1), mapping, now=2), "select")
        nav.action(1, ("button", 0, 0), mapping, now=3)
        self.assertIsNone(nav.action(2, ("button", 0, 1), mapping, now=4))

    def test_axis_neutral_and_deadzone(self):
        self.assertEqual([axis_value(x) for x in (-32768, -19000, 0, 19000, 32767)], [-1, 0, 0, 0, 1])
        event = Event()
        event.axis = Axis(type=0x600, which=9, axis=2, value=-30000)
        self.assertEqual(decode(event), (9, ("axis", 2, -1)))


class StorageTests(unittest.TestCase):
    def test_independent_profile_settings_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sam, robin = root / "sam/settings.json", root / "robin/settings.json"
            save_json(sam, {"save": "Sam's progress"})
            save_json(robin, {"save": "Robin's progress"})
            save_json(sam, {"save": "Sam's next save"})
            self.assertEqual(load_json(robin, {}), {"save": "Robin's progress"})
            self.assertEqual(sam.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
