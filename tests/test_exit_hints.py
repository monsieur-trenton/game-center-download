import unittest

from game_room import library


class ExitHintTests(unittest.TestCase):
    """Exit instructions name the Logitech's printed numbers as well as Select/Start."""

    def test_ps2_hint_names_the_logitech_buttons(self):
        self.assertIn("Select + Start", library.PS2_EXIT)
        self.assertIn("9 + 10 on the Logitech", library.PS2_EXIT)
        self.assertIn("Close Game", library.PS2_EXIT)

    def test_each_emulator_hint_says_how_to_exit_and_to_save(self):
        for hint in (library.PS2_EXIT, library.GAMECUBE_EXIT, library.RETROARCH_EXIT):
            with self.subTest(hint=hint):
                self.assertTrue(hint.startswith("To exit:"))
                self.assertIn("on the Logitech", hint)
                self.assertIn("Save in the game", hint)

    def test_hints_match_the_configured_shortcuts(self):
        from pathlib import Path
        import tempfile, configparser
        from game_room import local_games, ps2
        with tempfile.TemporaryDirectory() as root:
            base = ps2.prepare(Path(root) / "ps2", Path(root) / "lib")
            ini = configparser.RawConfigParser(); ini.optionxform = str
            ini.read(base / "PCSX2/inis/PCSX2.ini")
            # SDL Back and Start are the Logitech's buttons 9 and 10.
            self.assertEqual(ini["Hotkeys"]["OpenPauseMenu"], "SDL-0/Back & SDL-0/Start")
        for core in ("snes9x", "fceumm", "flycast"):
            values = local_games.pad_defaults(core)
            self.assertEqual(values["input_player1_start_btn"], "9")  # printed 10
            self.assertEqual(values["input_menu_toggle_gamepad_combo"], "7")  # hold Start


if __name__ == "__main__":
    unittest.main()
