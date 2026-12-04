import os
from pathlib import Path
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from game_room import stream_input as stream


class InputBoundaryTests(unittest.TestCase):
    def test_work_tv_and_rdp_displays_rejected_before_connect(self):
        for display in (":0", ":10", ":1", "localhost:90", ":90;anything"):
            with self.subTest(display=display), patch.object(stream.ctypes, "CDLL") as library:
                with self.assertRaises(ValueError):
                    stream.XInput(display, "fixture")
                library.assert_not_called()

    def test_only_private_correctly_owned_seat_isolated_character_devices(self):
        st = SimpleNamespace(st_uid=os.getuid(), st_mode=stat.S_IFCHR | 0o600)
        with patch.object(Path, "stat", return_value=st):
            self.assertTrue(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/virtual/input/input99/event99"}, stream.PREFIX + " Keyboard"))
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "seat0"}, stream.PREFIX + " Keyboard"))
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/pci0000:00/input1"}, stream.PREFIX + " Keyboard"))
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/virtual/input/input99/event99"}, "Physical keyboard"))
            st.st_mode = stat.S_IFCHR | 0o660
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/virtual/input/input99/event99"}, stream.PREFIX))
            st.st_mode = stat.S_IFREG | 0o600
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/virtual/input/input99/event99"}, stream.PREFIX))
            st.st_mode = stat.S_IFCHR | 0o600
            st.st_uid = os.getuid() + 10
            self.assertFalse(stream.device_ready("fixture", {"ID_SEAT": "game-room", "DEVPATH": "/devices/virtual/input/input99/event99"}, stream.PREFIX))

    def output(self):
        obj = stream.XInput.__new__(stream.XInput)
        obj.d, obj.x, obj.t, obj.held = 123, Mock(), Mock(), set()
        obj.mouse_held = set()
        return obj

    def test_disconnect_releases_movement_and_mouse_even_without_keyup(self):
        obj = self.output()
        obj.event(1, 17, 1, {"keyboard": True})
        obj.event(1, 272, 1, {"keyboard": False})
        obj.t.reset_mock()
        obj.release_all()
        obj.t.XTestFakeKeyEvent.assert_called_once_with(123, 25, 0, 0)
        obj.t.XTestFakeButtonEvent.assert_called_once_with(123, 1, 0, 0)
        self.assertFalse(obj.held or obj.mouse_held)
        obj.t.reset_mock()
        obj.release_all()
        obj.t.XTestFakeKeyEvent.assert_not_called()
        obj.t.XTestFakeButtonEvent.assert_not_called()

    def test_keyboard_press_release_targets_only_connected_private_display(self):
        obj = self.output()
        device = {"keyboard": True}
        obj.event(1, 30, 1, device)
        obj.t.XTestFakeKeyEvent.assert_called_with(123, 38, True, 0)
        self.assertIn(30, obj.held)
        obj.event(1, 30, 0, device)
        obj.t.XTestFakeKeyEvent.assert_called_with(123, 38, False, 0)
        self.assertNotIn(30, obj.held)

    def test_repeat_and_non_keyboard_key_codes_do_not_inject_text(self):
        obj = self.output()
        obj.event(1, 30, 2, {"keyboard": True})
        obj.event(1, 30, 1, {"keyboard": False})
        obj.t.XTestFakeKeyEvent.assert_not_called()

    def test_mouse_and_wheel_mapping_is_bounded(self):
        obj = self.output()
        device = {"keyboard": False, "ranges": {}, "position": {}}
        obj.event(1, 273, 1, device)
        obj.t.XTestFakeButtonEvent.assert_called_with(123, 3, True, 0)
        obj.t.reset_mock()
        obj.event(2, 8, 100000, device)
        self.assertEqual(obj.t.XTestFakeButtonEvent.call_count, 40)
        obj.event(2, 0, -12, device)
        obj.t.XTestFakeRelativeMotionEvent.assert_called_with(123, -12, 0, 0)

    def test_absolute_mouse_coordinates_stay_on_private_screen(self):
        obj = self.output()
        device = {"keyboard": False, "ranges": {0: (0, 32767), 1: (0, 32767)}, "position": {}}
        obj.event(3, 0, 999999, device)
        obj.event(3, 1, -999999, device)
        obj.t.XTestFakeMotionEvent.assert_called_with(123, -1, 1919, 0, 0)

    def test_rule_cannot_match_physical_devices_and_does_not_grant_uinput(self):
        self.assertIn('ATTRS{name}=="libvirtualhid *"', stream.rule("sam"))
        self.assertIn('DEVPATH=="/devices/virtual/input/*"', stream.rule("sam"))
        self.assertIn('ATTRS{id/vendor}=="1209"', stream.rule("sam"))
        self.assertIn('ENV{ID_SEAT}="game-room"', stream.rule("sam"))
        self.assertIn('MODE="0600"', stream.rule("sam"))
        self.assertNotIn('KERNEL=="uinput"', stream.rule("sam"))
        self.assertNotIn('0666', stream.rule("sam"))


class DeviceScanTests(unittest.TestCase):
    def name(self, text=stream.PREFIX + "Keyboard", error=None):
        path = Mock()
        path.read_text.side_effect = error
        path.read_text.return_value = text
        return path

    def udev(self, *args, **kwargs):
        return SimpleNamespace(stdout="ID_SEAT=game-room\nID_INPUT_KEYBOARD=1\n")

    def test_failed_grab_closes_the_device_and_skips_it(self):
        with patch.object(stream, "device_ready", return_value=True), \
                patch.object(stream.os, "open", return_value=41), \
                patch.object(stream.os, "close") as close, \
                patch.object(stream.fcntl, "ioctl", side_effect=OSError(16, "busy")):
            self.assertIsNone(stream.open_device(self.name(), Path("/dev/input/event9"), self.udev))
        close.assert_called_once_with(41)

    def test_vanished_or_slow_devices_do_not_end_the_bridge(self):
        import subprocess
        with patch.object(stream.os, "open") as opened:
            self.assertIsNone(stream.open_device(self.name(error=OSError(19, "gone")), Path("/dev/input/event9")))
            for failure in (subprocess.TimeoutExpired("udevadm", 3), subprocess.CalledProcessError(1, "udevadm"), OSError(2, "missing")):
                with self.subTest(failure=type(failure).__name__):
                    self.assertIsNone(stream.open_device(self.name(), Path("/dev/input/event9"), Mock(side_effect=failure)))
            with patch.object(stream, "device_ready", side_effect=FileNotFoundError):
                self.assertIsNone(stream.open_device(self.name(), Path("/dev/input/event9"), self.udev))
        opened.assert_not_called()

    def test_ready_device_is_grabbed_and_described(self):
        with patch.object(stream, "device_ready", return_value=True), \
                patch.object(stream.os, "open", return_value=41), \
                patch.object(stream.os, "close") as close, \
                patch.object(stream.fcntl, "ioctl", side_effect=[None, OSError(), OSError()]) as ioctl:
            fd, device = stream.open_device(self.name(), Path("/dev/input/event9"), self.udev)
        self.assertEqual((fd, device["keyboard"]), (41, True))
        self.assertEqual(ioctl.call_args_list[0].args, (41, 0x40044590, 1))
        close.assert_not_called()


class WorkspaceSupervisionTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from game_room import stream_host
        self.host = stream_host
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = patch.object(stream_host, "RUNTIME", Path(self.folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def process(self, states):
        states = list(states)
        return SimpleNamespace(poll=lambda: states.pop(0) if len(states) > 1 else states[0])

    def test_sunshine_exit_restarts_in_place_under_a_running_workspace(self):
        clock = [0]
        xwayland = self.process([None] * 6 + [1])
        spawned = [self.process([None])]
        sunshine = self.host.Supervised(Mock(side_effect=spawned), self.process([None, 1]), clock=lambda: clock[0])
        with patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "workspace component"):
                self.host.supervise([xwayland], sunshine, sleep=lambda _: clock.__setitem__(0, clock[0] + 1))
        sunshine.start.assert_called_once()
        self.assertIs(sunshine.process, spawned[0])

    def test_crash_looping_sunshine_has_a_bounded_budget(self):
        start = Mock(side_effect=lambda: self.process([1]))
        sunshine = self.host.Supervised(start, self.process([1]), limit=3, clock=lambda: 0)
        with patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "keeps exiting"):
                self.host.supervise([self.process([None])], sunshine, sleep=lambda _: None)
        self.assertEqual(start.call_count, 3)

    def test_stable_run_resets_the_restart_budget(self):
        clock = [0]
        start = Mock(side_effect=lambda: self.process([None]))
        component = self.host.Supervised(start, self.process([1]), limit=1, stable=60, clock=lambda: clock[0])
        self.assertTrue(component.alive())
        self.assertEqual(component.attempts, 1)
        clock[0] = 59
        self.assertTrue(component.alive())
        self.assertEqual(component.attempts, 1)
        clock[0] = 61
        self.assertTrue(component.alive())
        self.assertEqual(component.attempts, 0)
        component.process = self.process([1])
        self.assertTrue(component.alive())  # A fresh budget after the stable period.
        component.process = self.process([1])
        self.assertFalse(component.alive())

    def test_exhausted_input_bridge_keeps_games_running(self):
        (Path(self.folder.name) / "input-ready").touch()
        xwayland = self.process([None] * 8 + [1])
        sunshine = self.host.Supervised(Mock(), self.process([None]))
        bridge = self.host.Supervised(Mock(side_effect=lambda: self.process([1])), self.process([1]), limit=2)
        with patch("builtins.print") as said:
            with self.assertRaisesRegex(RuntimeError, "workspace component"):
                self.host.supervise([xwayland], sunshine, bridge, sleep=lambda _: None)
        self.assertEqual(bridge.start.call_count, 2)
        self.assertIn("workspace and games remain running", str(said.call_args_list))
        self.assertFalse((Path(self.folder.name) / "input-ready").exists())
