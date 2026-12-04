"""Any SDL-known controller works; the one that chose the game is player 1."""
import json
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from game_room import gamecube, local_games, pads, pc_classics, ps2, storage
from game_room.controller import Device
from game_room.home import Home
from game_room.steam_layout import navigation_layout

LOGITECH = ("0300060c6d04000016c2000010010000,Logitech Dual Action,a:b1,b:b2,back:b8,dpdown:h0.4,dpleft:h0.8,"
            "dpright:h0.2,dpup:h0.1,leftshoulder:b4,leftstick:b10,lefttrigger:b6,leftx:a0,lefty:a1,"
            "rightshoulder:b5,rightstick:b11,righttrigger:b7,rightx:a2,righty:a3,start:b9,x:b0,y:b3,platform:Linux")
EIGHTBITDO = ("0300604ec82d00000a31000014010000,8BitDo Ultimate 2C Wireless Controller,a:b0,b:b1,x:b2,y:b3,"
              "back:b6,guide:b8,start:b7,leftstick:b9,rightstick:b10,leftshoulder:b4,rightshoulder:b5,dpup:h0.1,"
              "dpdown:h0.4,dpleft:h0.8,dpright:h0.2,leftx:a0,lefty:a1,rightx:a3,righty:a4,lefttrigger:a2,"
              "righttrigger:a5,crc:4e60,platform:Linux")


def device(instance, mapping, path, vendor, product, buttons):
    guid, name = mapping.split(",")[:2]
    return Device(instance, guid, name, path, "", vendor, product, 6, buttons, 1, mapping)


LOGI = device(0, LOGITECH, "/dev/input/event6", 0x046d, 0xc216, 12)
BITDO = device(1, EIGHTBITDO, "/dev/input/event12", 0x2dc8, 0x310a, 11)


def fake_system(rows):
    """/sys/class/input and /run/udev/data with (event, sysfs location, vendor, product, joystick)."""
    root = Path(tempfile.mkdtemp())
    sys_input, udev = root / "class", root / "udev"
    sys_input.mkdir(), udev.mkdir()
    for minor, (event, location, vendor, product, joystick) in enumerate(rows, 64):
        real = root / "devices" / location / event
        (real / "device/id").mkdir(parents=True)
        (real / "dev").write_text(f"13:{minor}\n")
        (real / "device/id/vendor").write_text(f"{vendor:04x}\n")
        (real / "device/id/product").write_text(f"{product:04x}\n")
        (sys_input / event).symlink_to(real)
        (udev / f"c13:{minor}").write_text("E:ID_INPUT=1\n" + ("E:ID_INPUT_JOYSTICK=1\n" if joystick else ""))
    return sys_input, udev


# The 8BitDo receiver sits in an earlier USB port but woke up later (higher event number).
SYSTEM = [("event6", "usb1/1-3", 0x046d, 0xc216, True),
          ("event10", "usb1/1-2/kbd", 0x2dc8, 0x310a, False),  # Its keyboard interface is not a pad.
          ("event12", "usb1/1-2/pad", 0x2dc8, 0x310a, True)]


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.sys_input, self.udev = fake_system(SYSTEM)
        self.record = Path(tempfile.mkdtemp()) / "players.json"

    def test_player_one_is_the_controller_that_chose(self):
        pads.remember([LOGI, BITDO], BITDO, self.record)
        names = [p["name"] for p in pads.players(self.record, self.sys_input, self.udev)]
        self.assertEqual(names, ["8BitDo Ultimate 2C Wireless Controller", "Logitech Dual Action"])
        pads.remember([LOGI, BITDO], None, self.record)  # Keyboard: connection order.
        self.assertEqual(pads.players(self.record, self.sys_input, self.udev)[0]["name"], "Logitech Dual Action")

    def test_preferred_receiver_wins_over_menu_input_and_allows_session_assignment(self):
        pref = {"guid": BITDO.guid, "by_id": "test-receiver-event-joystick", "name": "Purple"}
        with patch.object(Path, "is_symlink", return_value=True), patch.object(Path, "resolve", return_value=Path(BITDO.path)):
            self.assertEqual(pads.player_order([LOGI, BITDO], LOGI, pref, {}), [BITDO, LOGI])
            self.assertEqual(pads.player_order([LOGI, BITDO], BITDO, pref, {2: BITDO.instance}), [LOGI, BITDO])
            self.assertEqual(pads.player_order([LOGI], None, pref, {}), [LOGI])

    def test_unplugged_or_replaced_controllers_are_dropped(self):
        pads.remember([LOGI, BITDO], BITDO, self.record)
        data = json.loads(self.record.read_text())
        data["players"][0]["path"] = "/dev/input/event10"  # Now another device (its keyboard part).
        # The keyboard interface has the exact same USB IDs as the gamepad.
        del data["players"][0]["joystick_link"]  # Existing records predate stable links.
        self.record.write_text(json.dumps(data))
        self.assertEqual([p["name"] for p in pads.players(self.record, self.sys_input, self.udev)], ["Logitech Dual Action"])

    def test_reconnected_receiver_keeps_slot_even_when_a_twin_reuses_its_event(self):
        sys_input, udev = fake_system(SYSTEM + [("event19", "usb1/1-4", BITDO.vendor, BITDO.product, True)])
        for minor, serial in ((66, "other"), (67, "purple")):
            with (udev / f"c13:{minor}").open("a") as output:
                output.write(f"E:ID_SERIAL_SHORT={serial}\nS:input/by-id/{serial}-event-joystick\n")
                output.write("S:input/by-path/shared-port-event-joystick\n")
        purple = replace(BITDO, joystick_link="by-id/purple-event-joystick")
        pads.remember([purple, LOGI], purple, self.record)
        self.assertEqual([p["path"] for p in pads.players(self.record, sys_input, udev)],
                         ["/dev/input/event19", LOGI.path])
        (sys_input / "event19").unlink()
        self.assertEqual([p["path"] for p in pads.players(self.record, sys_input, udev)], [LOGI.path])

    def test_serialless_pads_use_usb_port_and_keep_explicit_player_two_with_three_pads(self):
        with (self.udev / "c13:64").open("a") as output:
            output.write("S:input/by-id/logitech-event-joystick\nS:input/by-path/port1-event-joystick\n")
        link = pads.joystick_link(LOGI.path, self.sys_input, self.udev)
        self.assertEqual(link, "by-path/port1-event-joystick")
        first = replace(LOGI, joystick_link=link)
        again = replace(first, instance=9, path="/dev/input/event18")
        third = replace(first, instance=7, joystick_link="by-path/port3-event-joystick")
        order = pads.player_order([BITDO, third, again], third, {}, {2: pads.assignment_key(first)})
        self.assertEqual(order, [third, again, BITDO])

    def test_keyboard_only_launch_preserves_tv_record(self):
        with patch.object(pads, "remember") as remember:
            Home.remember_players(SimpleNamespace(keyboard_only=True))
            remember.assert_not_called()

    def test_each_emulator_numbering(self):
        # RetroArch (udev): sorted by sysfs path. SDL in a Flatpak: by event number.
        self.assertEqual(pads.udev_index("/dev/input/event12", self.sys_input, self.udev), 0)
        self.assertEqual(pads.udev_index("/dev/input/event6", self.sys_input, self.udev), 1)
        self.assertEqual(pads.sdl_index("/dev/input/event12", self.sys_input, self.udev), 1)
        self.assertEqual(pads.sdl_index("/dev/input/event10", self.sys_input, self.udev), None)


class RetroArchTests(unittest.TestCase):
    def binds(self, player, core, index=0):
        values = pads.retroarch_binds(pads.describe(player), 1, core, index, local_games.BOTTOM_B_CORES)
        return {k.removeprefix("input_player1_"): v for k, v in values.items() if v != "nul"}

    def test_logitech_keeps_the_layout_it_always_had(self):
        for core in ("snes9x", "fceumm", "flycast", "mupen64plus_next"):
            defaults = local_games.pad_defaults(core)
            got = self.binds(LOGI, core)
            for key, value in defaults.items():
                if key.startswith("input_player1_") and key.endswith("_btn"):
                    self.assertEqual(got[key.removeprefix("input_player1_")], value, (core, key))
        n64 = self.binds(LOGI, "mupen64plus_next")
        self.assertEqual((n64["l2_btn"], n64["r_x_plus_axis"], n64["r_y_minus_axis"]), ("6", "+2", "-3"))

    def test_8bitdo_same_positions_its_own_numbers(self):
        snes = self.binds(BITDO, "snes9x", index=1)
        self.assertEqual((snes["joypad_index"], snes["b_btn"], snes["a_btn"], snes["y_btn"], snes["x_btn"]),
                         ("1", "0", "1", "2", "3"))  # Bottom B, right A, left Y, top X.
        self.assertEqual((snes["select_btn"], snes["start_btn"]), ("6", "7"))
        flycast = self.binds(BITDO, "flycast")
        self.assertEqual((flycast["l2_axis"], flycast["r2_axis"]), ("+2", "+5"))  # Analogue triggers.
        self.assertNotIn("l2_btn", flycast)  # Button 6 is Select here, so it must not also be L2.
        values = pads.retroarch_binds(pads.describe(BITDO), 1, "flycast", 0, local_games.BOTTOM_B_CORES)
        self.assertEqual(values["input_player1_l2_btn"], "nul")

    def test_unknown_controller_writes_nothing(self):
        odd = Device(2, "0" * 32, "Odd pad", "/dev/input/event20", "", 1, 2, 2, 4, 0, "")
        self.assertEqual(pads.retroarch_binds(pads.describe(odd), 1, "snes9x", 0, set()), {})

    def test_two_players(self):
        sys_input, udev = fake_system(SYSTEM)
        record = Path(tempfile.mkdtemp()) / "players.json"
        pads.remember([LOGI, BITDO], LOGI, record)
        values = pads.retroarch_players("snes9x", local_games.BOTTOM_B_CORES, record, sys_input, udev)
        self.assertEqual((values["input_player1_joypad_index"], values["input_player1_start_btn"]), ("1", "9"))
        self.assertEqual((values["input_player2_joypad_index"], values["input_player2_start_btn"]), ("0", "7"))


class EmulatorFileTests(unittest.TestCase):
    def test_ps2_pad_follows_player_one_and_keeps_everything_else(self):
        base = Path(tempfile.mkdtemp())
        ps2.prepare(base, base / "library")
        ini = base / "PCSX2/inis/PCSX2.ini"
        with ini.open("a") as f:
            f.write("\n[Pad2]\nCross = SDL-0/FaceSouth\n")  # Not Game Room's: untouched.
        record = Path(tempfile.mkdtemp()) / "players.json"
        pads.remember([LOGI, BITDO], BITDO, record)
        with unittest.mock.patch.object(pads, "players", lambda path: [pads.describe(BITDO)]), \
             unittest.mock.patch.object(pads, "sdl_index", lambda path: 1):
            self.assertTrue(ps2.use_player_one(base, record))
        text = ini.read_text()
        self.assertIn("Cross = SDL-1/FaceSouth", text.split("[Pad1]")[1].split("[")[0])
        self.assertIn("OpenPauseMenu = SDL-1/Back & SDL-1/Start", text)
        self.assertIn("[Pad2]\nCross = SDL-0/FaceSouth", text)
        self.assertIn("SaveStateOnShutdown = true", text)

    def test_dolphin_device_follows_player_one(self):
        base = Path(tempfile.mkdtemp())
        user = gamecube.prepare(base, base / "library")
        with unittest.mock.patch.object(pads, "players", lambda path: [pads.describe(BITDO), pads.describe(LOGI)]):
            self.assertTrue(gamecube.use_player_one(user, Path("unused")))
        for name in ("GCPadNew.ini", "Hotkeys.ini"):
            text = (Path(user) / "Config" / name).read_text()
            self.assertIn("Device = SDL/0/8BitDo Ultimate 2C Wireless Controller\n", text)
        self.assertIn("Buttons/A = `Button S`", (Path(user) / "Config/GCPadNew.ini").read_text())

    def test_nothing_recorded_changes_nothing(self):
        base = Path(tempfile.mkdtemp())
        user = gamecube.prepare(base, base / "library")
        with unittest.mock.patch.object(pads, "players", lambda path: []):
            self.assertFalse(gamecube.use_player_one(user, Path("unused")))
            self.assertFalse(ps2.use_player_one(base, Path("unused")))

    def test_scummvm_listens_to_player_one(self):
        folder = Path(tempfile.mkdtemp()) / "Game"
        folder.mkdir()
        args = pc_classics.command("scummvm", folder, Path(tempfile.mkdtemp()), joystick=1)
        self.assertIn("--joystick=1", args)
        self.assertFalse(any(a.startswith("--joystick") for a in
                             pc_classics.command("scummvm", folder, Path(tempfile.mkdtemp()))))

    def test_retarget_only_named_section(self):
        ini = Path(tempfile.mkdtemp()) / "a.ini"
        ini.write_text("; note\n[A]\nk = SDL-0/x\n[B]\nk = SDL-0/x\n")
        self.assertTrue(storage.retarget_ini(ini, "A", r"SDL-\d+/", "SDL-3/"))
        self.assertEqual(ini.read_text(), "; note\n[A]\nk = SDL-3/x\n[B]\nk = SDL-0/x\n")
        self.assertFalse(storage.retarget_ini(ini, "A", r"SDL-\d+/", "SDL-3/"))


class MenuLayoutTests(unittest.TestCase):
    def test_new_controller_gets_sdl_menu_layout(self):
        layout = navigation_layout(EIGHTBITDO, BITDO)
        self.assertEqual(layout["bindings"], {"up": ["hat", 0, 1], "down": ["hat", 0, 4], "left": ["hat", 0, 8],
                                              "right": ["hat", 0, 2], "select": ["button", 0, 1],
                                              "back": ["button", 1, 1], "menu": ["button", 7, 1]})
        base = Path(tempfile.mkdtemp())
        calibrated = {"select": ["button", 1, 1]}
        app = SimpleNamespace(base=base, mappings={LOGI.guid: calibrated})
        Home.sdl_layouts(app, [LOGI, BITDO])
        self.assertEqual(app.mappings[LOGI.guid], calibrated)  # Existing calibration is never replaced.
        self.assertEqual(app.mappings[BITDO.guid], layout["bindings"])
        sources = json.loads((base / "controller-layout-sources.json").read_text())
        self.assertEqual(sources[BITDO.guid]["source"], "SDL controller database")


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
