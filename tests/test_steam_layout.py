import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from game_room.steam_layout import find_layout, guid_matches, navigation_layout, read_layouts, save_layout

GUID = "0300060c6d04000016c2000010010000"
STEAM_GUID = "030000006d04000016c2000010010000"
RECORD = (STEAM_GUID + ",Logitech Dual Action,a:b1,b:b2,start:b9,"
          "dpup:h0.1,dpdown:h0.4,dpleft:h0.8,dpright:h0.2,platform:Linux,")
DEVICE = SimpleNamespace(guid=GUID, buttons=12, hats=1, axes=4, name="Logitech Dual Action")


class SteamLayoutTests(unittest.TestCase):
    def test_steam_guid_crc_compatibility_keeps_controller_identity(self):
        self.assertTrue(guid_matches(STEAM_GUID, GUID))
        self.assertTrue(guid_matches(GUID, GUID))
        self.assertFalse(guid_matches(STEAM_GUID.replace("0300", "0500", 1), GUID))
        self.assertFalse(guid_matches(STEAM_GUID.replace("6d04", "6e04"), GUID))
        self.assertFalse(guid_matches(STEAM_GUID.replace("0000", "ffff", 1), GUID))
        self.assertFalse(guid_matches("not-a-guid", GUID))

    def test_layout_matches_physical_positions_without_importing_game_actions(self):
        layout = navigation_layout(RECORD, DEVICE)
        self.assertEqual(layout["bindings"], {
            "up": ["hat", 0, 1], "down": ["hat", 0, 4], "left": ["hat", 0, 8],
            "right": ["hat", 0, 2], "select": ["button", 1, 1],
            "back": ["button", 2, 1], "menu": ["button", 9, 1]})

    def test_directional_axes_work_in_menus_and_the_virtual_keyboard(self):
        record = RECORD.replace("h0.1", "-a1").replace("h0.4", "+a1").replace("h0.8", "-a0").replace("h0.2", "+a0")
        directions = navigation_layout(record, DEVICE)["bindings"]
        self.assertEqual([directions[key] for key in ("up", "down", "left", "right")],
                         [["axis", 1, -1], ["axis", 1, 1], ["axis", 0, -1], ["axis", 0, 1]])
        self.assertIsNone(navigation_layout(record.replace("-a1", "-a4"), DEVICE))

    def test_invalid_platform_controls_duplicates_or_virtual_device_are_rejected(self):
        for record in [RECORD.replace("Linux", "Windows"), RECORD.replace("a:b1", "a:b99"),
                       RECORD.replace("h0.1", "h1.1"), RECORD.replace("a:b1", "a:a0"),
                       RECORD + "a:b2,", RECORD.replace("a:b1", "a:b2"),
                       RECORD.replace(STEAM_GUID, "03000000de280000ff11000001000000")]:
            self.assertIsNone(navigation_layout(record, DEVICE))

    def test_only_multiline_sdl_mapping_value_is_extracted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.vdf"
            text = '"UnrelatedSetting" "ignored"\n"SDL_GamepadBind" "' + RECORD + '\n"\n"Other" "ignored too"\n'
            path.write_text(text)
            self.assertEqual(read_layouts(path), [RECORD])
            path.write_text('"SDL_GamepadBind" "' + RECORD + '\\n"\n')
            self.assertEqual(read_layouts(path), [RECORD])

    def test_current_user_steam_layout_discovery_does_not_modify_steam(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / ".steam/steam/config/config.vdf"
            path.parent.mkdir(parents=True)
            text = '"SDL_GamepadBind" "' + RECORD + '"\n'
            path.write_text(text)
            self.assertEqual(find_layout(DEVICE, home)["name"], "Logitech Dual Action")
            self.assertEqual(path.read_text(), text)

    def test_changed_map_is_backed_up_and_other_controllers_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            before = {GUID: {"select": ["button", 0, 1]}, "other-controller": {"menu": ["button", 7, 1]}}
            (base / "controllers.json").write_text(json.dumps(before))
            result = save_layout(base, DEVICE, navigation_layout(RECORD, DEVICE))
            backups = list(base.glob("controllers-before-steam-*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(json.loads(backups[0].read_text()), before)
            self.assertEqual(result["other-controller"], before["other-controller"])
            self.assertEqual((base / "controllers.json").stat().st_mode & 0o777, 0o600)
            save_layout(base, DEVICE, navigation_layout(RECORD, DEVICE))
            self.assertEqual(len(list(base.glob("controllers-before-steam-*.json"))), 1)

    def test_missing_or_truncated_mapping_keeps_calibration_available(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertIsNone(find_layout(DEVICE, home))
            path = home / ".steam/steam/config/config.vdf"
            path.parent.mkdir(parents=True)
            path.write_text('"SDL_GamepadBind" "' + RECORD)
            self.assertIsNone(find_layout(DEVICE, home))
