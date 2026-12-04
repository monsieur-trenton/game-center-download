import sys
import unittest

import household
from types import SimpleNamespace
from unittest.mock import Mock, patch

from game_room.home import Home, main
from game_room.adapters import State


class CalibrationTests(unittest.TestCase):
    def returned_app(self, active):
        app = SimpleNamespace(adapter=SimpleNamespace(state=State.ACTIVE, manual_return=False),
                              view="external", played_entry=None, external_seen=True, worker=Mock(),
                              navigation=Mock(), cancel_repeat=Mock(), is_active=lambda: active,
                              present=Mock())
        app.sync_input = lambda: Home.sync_input(app)
        app.launch_return = lambda: setattr(app, "view", "retro")
        Home.sync_input(app)
        app.worker.enable.assert_called_with(False)
        app.adapter.state = State.IDLE
        return app

    def test_owned_exit_resumes_input_when_focus_already_returned(self):
        # GTK may regain focus before the one-second child-exit poll. Presenting
        # an already active window produces no further focus-change notification.
        app = self.returned_app(active=True)
        Home.launch_state(app, State.IDLE, "")
        self.assertEqual(app.view, "retro")
        app.worker.enable.assert_called_with(True)

    def test_owned_exit_stays_paused_until_focus_returns(self):
        app = self.returned_app(active=False)
        Home.launch_state(app, State.IDLE, "")
        app.worker.enable.assert_called_with(False)
        app.is_active = lambda: True
        Home.focus_changed(app)
        app.worker.enable.assert_called_with(True)

    def test_return_screen_only_resumes_input_after_external_focus_and_return(self):
        app = SimpleNamespace(adapter=SimpleNamespace(state=State.ACTIVE, manual_return=True), view="external",
                              external_seen=False, worker=Mock(), navigation=Mock(), cancel_repeat=Mock(),
                              is_active=lambda: True)
        app.sync_input = lambda: Home.sync_input(app)
        Home.focus_changed(app)
        app.worker.enable.assert_called_with(False)
        self.assertFalse(app.external_seen)
        app.is_active = lambda: False
        Home.focus_changed(app)
        self.assertTrue(app.external_seen)
        app.worker.enable.assert_called_with(False)
        app.is_active = lambda: True
        Home.focus_changed(app)
        app.worker.enable.assert_called_with(True)
        self.assertEqual(app.adapter.state, State.ACTIVE)
        app.view = "home"
        Home.sync_input(app)
        app.worker.enable.assert_called_with(False)

    def test_owned_retro_game_keeps_home_input_paused_until_child_exit(self):
        app = SimpleNamespace(adapter=SimpleNamespace(state=State.ACTIVE, manual_return=False),
                              view="external", played_entry=None, external_seen=True, worker=Mock(),
                              navigation=Mock(), cancel_repeat=Mock(), is_active=lambda: True)
        Home.sync_input(app)
        app.worker.enable.assert_called_with(False)

    def pending_select(self):
        device = SimpleNamespace(instance=7)
        app = SimpleNamespace(calibration_neutral=True, calibrated_at=0,
                              calibration={"device": device, "step": 4, "bindings": {}},
                              calibration_label=SimpleNamespace(set_text=lambda text: None))
        return app, device

    def test_residual_stick_motion_does_not_consume_face_prompt(self):
        app, device = self.pending_select()
        Home.calibration_input(app, device, ("axis", 3, 1))
        self.assertEqual(app.calibration["step"], 4)
        self.assertEqual(app.calibration["bindings"], {})
        Home.calibration_input(app, device, ("button", 1, 1))
        self.assertEqual(app.calibration["bindings"]["select"], ["button", 1, 1])
        self.assertEqual(app.calibration["step"], 5)

    def test_release_is_required_between_face_prompts(self):
        app, device = self.pending_select()
        Home.calibration_input(app, device, ("button", 1, 1))
        Home.calibration_input(app, device, ("button", 2, 1))
        self.assertEqual(app.calibration["step"], 5)
        Home.calibration_input(app, device, ("button", 1, 0))
        app.calibrated_at = 0
        Home.calibration_input(app, device, ("button", 2, 1))
        self.assertEqual(app.calibration["bindings"]["back"], ["button", 2, 1])

    def calibrating_app(self, step=0, bindings=None, confirm=None):
        """A Home stand-in at a calibration step, recording pages it would show."""
        token, device = object(), SimpleNamespace(instance=7, guid="pad-guid")
        app = SimpleNamespace(
            calibration={"device": device, "step": step, "bindings": dict(bindings or {}), "token": token,
                         "presses": 0, "held": None, "confirm": confirm},
            calibration_neutral=True, calibrated_at=0, calibration_seen=0, page_token=token,
            calibration_label=SimpleNamespace(set_text=Mock()), mappings={"old": {"up": ["hat", 0, 1]}},
            mapping_path="unused", navigation=Mock(), event=Mock(), controller_layout=Mock(), controllers=Mock(), shown=[])
        app.message = lambda title, detail, back=None: (app.shown.append(title), setattr(app, "calibration", None))
        for name in ("cancel_calibration", "calibration_hold_check", "calibration_idle_check", "finish_calibration",
                     "show_confirm_prompt", "confirm_calibration"):
            setattr(app, name, getattr(Home, name).__get__(app))
        return app, device

    FULL = {"up": ["hat", 0, 1], "down": ["hat", 0, 4], "left": ["hat", 0, 8], "right": ["hat", 0, 2],
            "select": ["button", 0, 1], "back": ["button", 1, 1], "menu": ["button", 7, 1]}

    def press(self, app, device, raw, timers=None):
        app.calibration_neutral, app.calibrated_at = True, 0
        with patch("game_room.home.GLib.timeout_add", side_effect=lambda ms, fn, *args: (timers if timers is not None else []).append((fn, args))):
            Home.calibration_input(app, device, raw)

    def test_holding_any_button_cancels_and_keeps_the_previous_mapping(self):
        app, device = self.calibrating_app(step=2)
        timers = []
        self.press(app, device, ("button", 3, 1), timers)
        fn, args = timers[-1]
        fn(*args)  # Two seconds later, still held.
        self.assertEqual(app.shown, ["Calibration cancelled"])
        self.assertEqual(app.mappings, {"old": {"up": ["hat", 0, 1]}})

    def test_a_released_or_repeated_press_does_not_cancel(self):
        app, device = self.calibrating_app(step=4)
        timers = []
        self.press(app, device, ("button", 3, 1), timers)
        self.press(app, device, ("button", 3, 0))
        timers[-1][0](*timers[-1][1])
        self.press(app, device, ("button", 3, 1), timers)  # A new press of the same button.
        timers[0][0](*timers[0][1])  # The first press's timer must not count the second press.
        self.assertEqual(app.shown, [])

    def test_another_controller_can_cancel_before_identification(self):
        app, device = self.calibrating_app()
        app.calibration["device"] = None
        other = SimpleNamespace(instance=9)
        timers = []
        self.press(app, other, ("axis", 1, 1))  # Not a button: never identifies or arms a cancel.
        self.assertEqual(timers, [])
        self.press(app, other, ("button", 2, 1), timers)
        timers[-1][0](*timers[-1][1])
        self.assertEqual(app.shown, ["Calibration cancelled"])

    def test_a_minute_without_input_cancels(self):
        app, device = self.calibrating_app(step=1)
        with patch("game_room.home.time.monotonic", return_value=30):
            self.assertTrue(app.calibration_idle_check(app.page_token))
        with patch("game_room.home.time.monotonic", return_value=61):
            self.assertFalse(app.calibration_idle_check(app.page_token))
        self.assertEqual(app.shown, ["Calibration cancelled"])

    def test_new_map_is_saved_only_after_it_is_proven(self):
        app, device = self.calibrating_app(step=7, bindings=self.FULL, confirm=0)
        with patch("game_room.home.save_json") as save:
            for raw in (("hat", 0, 1), ("button", 5, 1)):  # Up, then a stray button: start over.
                self.press(app, device, raw)
            self.assertEqual(app.calibration["confirm"], 0)
            save.assert_not_called()
            for raw in (("hat", 0, 1), ("hat", 0, 4), ("button", 0, 1)):
                self.press(app, device, raw)
        save.assert_called_once()
        self.assertEqual(app.mappings["pad-guid"], self.FULL)
        self.assertEqual(app.mappings["old"], {"up": ["hat", 0, 1]})
        app.controller_layout.assert_called_once_with(saved_device=device)

    def test_finishing_the_steps_asks_for_confirmation_instead_of_saving(self):
        app, device = self.calibrating_app(step=6, bindings={k: v for k, v in self.FULL.items() if k != "menu"})
        with patch("game_room.home.save_json") as save:
            self.press(app, device, ("button", 7, 1))  # Start: last required step; D-pad is not a stick.
            for raw in (("axis", 1, -1),):
                self.press(app, device, raw)  # Optional stick step still runs before confirmation.
        save.assert_not_called()
        self.assertEqual(app.calibration["bindings"]["menu"], ["button", 7, 1])

    def test_a_full_disk_keeps_the_previous_mapping_and_leaves_calibration(self):
        app, device = self.calibrating_app(step=7, bindings=self.FULL, confirm=2)
        with patch("game_room.home.save_json", side_effect=OSError(28, "No space left on device")):
            self.press(app, device, ("button", 0, 1))
        self.assertEqual(app.shown, ["Mapping not saved"])
        self.assertNotIn("pad-guid", app.mappings)
        self.assertIsNone(app.calibration)

    def test_launcher_denies_an_account_that_does_not_own_game_room(self):
        with household.configured(owner="sam"), patch.object(sys, "argv", ["game-room"]), \
             patch("game_room.settings.pwd.getpwuid", return_value=SimpleNamespace(pw_name="child", pw_gecos="")):
            with self.assertRaisesRegex(SystemExit, "belongs to the sam account"):
                main()
