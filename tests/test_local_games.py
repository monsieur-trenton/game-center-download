import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import household
from game_room import local_games

from game_room.local_games import CHAMPION_DIRECTORY, CHAMPION_PREFIX, IDS, ROM_GAMES, PERFORMANCE_CONFIG, prepare
from game_room.local_games import DREAMCAST_DIRECTORY, DREAMCAST_PREFIX, dreamcast_games


def fake_rom(home, game):
    relative, core = ROM_GAMES[game]
    path = home / ".local/share/game-room/content" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fixture")
    library = home / f".var/app/org.libretro.RetroArch/config/retroarch/cores/{core}_libretro.so"
    library.parent.mkdir(parents=True, exist_ok=True)
    library.write_bytes(b"fixture")


class LocalGamesTests(unittest.TestCase):
    def setUp(self):
        household.use_own_games(self)

    def test_tetris_tv_audio_overrides_existing_profile_only_for_tv_launch(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"DISPLAY": ":0.0", "XRDP_SESSION": ""}):
            home = Path(temporary)
            fake_rom(home, "tetris")
            folder = home / ".local/share/game-room/local-data/tetris"
            folder.mkdir(parents=True)
            config = folder / "retroarch.cfg"
            config.write_text('audio_latency = "64"\n')
            argv, _, _ = prepare("tetris", home)
            overrides = folder / "game-room-menu.cfg"
            self.assertIn(str(overrides), argv[argv.index("--appendconfig") + 1].split("|"))
            self.assertIn('audio_latency = "192"', overrides.read_text())
            with patch.dict(os.environ, {"DISPLAY": ":10.0", "XRDP_SESSION": "1"}):
                prepare("tetris", home)
                self.assertNotIn("audio_latency", overrides.read_text())
            self.assertEqual(config.read_text(), 'audio_latency = "64"\n')

    def test_unknown_identifier_is_rejected_before_creating_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with self.assertRaises(ValueError):
                prepare("../unreviewed-command", home)
            self.assertFalse((home / ".local").exists())

    def test_flatpak_user_install_lookup_keeps_callers_data_home(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"XDG_DATA_HOME": "/original/data"}):
            command, env, cwd = prepare("supertux", Path(temporary))
            self.assertEqual(env["XDG_DATA_HOME"], "/original/data")
            self.assertEqual(command[:2], ["flatpak", "run"])
            self.assertIn("--userdir", command)
            kart, _, _ = prepare("supertuxkart", Path(temporary))
            self.assertTrue(any(argument.startswith("--env=SUPERTUXKART_SAVEDIR=") for argument in kart))

    def test_champion_rom_uses_managed_content_and_its_own_saves(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            fake_rom(home, "reflectron")
            base = home / ".local/share/game-room"
            library = base / "content" / CHAMPION_DIRECTORY
            library.mkdir()
            rom = library / "Aero Blasters (NA).pce"
            rom.touch()
            command, _, _ = prepare(CHAMPION_PREFIX + rom.name, home)
            self.assertEqual(command[-1], str(rom))
            self.assertTrue(command[-2].endswith("mednafen_pce_fast_libretro.so"))
            self.assertIn(f"--filesystem={library}:ro", command)
            self.assertTrue((base / "local-data" / (CHAMPION_PREFIX + rom.name) / "saves").is_dir())
            (library / "link.pce").symlink_to(rom)
            for filename in ("link.pce", "../Reflectron.pce"):
                with self.assertRaises(ValueError):
                    prepare(CHAMPION_PREFIX + filename, home)

    def test_dreamcast_disc_launch_uses_read_only_library_and_private_vmu(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            library = home / DREAMCAST_DIRECTORY
            image = library / 'Disc tracks' / 'Dreamcast game.GDI'
            image.parent.mkdir(parents=True)
            image.touch()
            (image.parent / 'track01.bin').touch()
            other = library / 'Dreamcast game.CHD'
            other.touch()
            outside = home / 'outside.cdi'
            outside.touch()
            (library / 'link.cdi').symlink_to(outside)
            self.assertEqual(dreamcast_games(home), [image.relative_to(library), other.relative_to(library)])
            core = home / '.var/app/org.libretro.RetroArch/config/retroarch/cores/flycast_libretro.so'
            core.parent.mkdir(parents=True)
            core.touch()
            command, _, _ = prepare(DREAMCAST_PREFIX + str(image.relative_to(library)), home)
            config = Path(command[command.index('--config') + 1])
            self.assertEqual(command[-2:], [str(core), str(image)])
            self.assertIn(f'--filesystem={library}:ro', command)
            self.assertIn('--nofilesystem=host', command)
            self.assertIn(f'system_directory = "{config.parent / "system"}"', config.read_text())
            self.assertIn('input_player1_r2_btn = "7"', config.read_text())
            other_command, _, _ = prepare(DREAMCAST_PREFIX + other.name, home)
            self.assertNotEqual(config, Path(other_command[other_command.index('--config') + 1]))
            with self.assertRaises(ValueError):
                prepare(DREAMCAST_PREFIX + 'link.cdi', home)

    def test_apotris_has_separate_save_data_and_correct_asset_working_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            binary = home / ".local/share/game-room/apps/apotris-4.2.0/Apotris"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"fixture")
            command, env, cwd = prepare("apotris", home)
            self.assertEqual(command, [str(binary)])
            self.assertEqual(cwd, binary.parent)
            self.assertEqual(env["XDG_DATA_HOME"], str(home / ".local/share/game-room/local-data"))

    def test_rom_configs_and_saves_are_separate_and_original_config_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            for game in ["from-below", "snes-sample"]:
                fake_rom(home, game)
            original = home / ".var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg"
            original.write_text("existing personal settings")
            nes, env, _ = prepare("from-below", home)
            snes, _, _ = prepare("snes-sample", home)
            self.assertIn("--device=1:513", nes)
            self.assertIn("--device=1:1", snes)
            a = Path(nes[nes.index("--config") + 1])
            b = Path(snes[snes.index("--config") + 1])
            self.assertNotEqual(a, b)
            self.assertIn('input_menu_toggle_gamepad_combo = "7"', a.read_text())
            self.assertIn('input_player1_a_btn = "2"', b.read_text())
            self.assertIn('input_player1_b_btn = "1"', b.read_text())
            snes_menu = Path(snes[snes.index("--appendconfig") + 1].split("|")[1]).read_text()
            self.assertIn('menu_swap_ok_cancel_buttons = "true"', snes_menu)
            self.assertIn(str(a.parent / "saves"), a.read_text())
            self.assertIn(str(b.parent / "saves"), b.read_text())
            self.assertEqual(original.read_text(), "existing personal settings")
            self.assertIn(str(home / ".local/share/game-room/content/nes") + ":ro", " ".join(nes))

    def test_existing_game_settings_are_not_overwritten_on_next_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            fake_rom(home, "from-below")
            command, _, _ = prepare("from-below", home)
            config = Path(command[command.index("--config") + 1])
            config.write_text("user remapped these controls")
            prepare("from-below", home)
            self.assertEqual(config.read_text(), "user remapped these controls")

    def test_missing_core_or_game_does_not_borrow_another_users_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(FileNotFoundError):
                prepare("from-below", Path(temporary))

    def test_tv_timing_override_keeps_saved_controller_and_save_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            fake_rom(home, "from-below")
            command, _, _ = prepare("from-below", home)
            config = Path(command[command.index("--config") + 1])
            config.write_text('input_player1_a_btn = "5"\nsavefile_directory = "/custom/saves"\n')
            again, _, _ = prepare("from-below", home)
            profiles = again[again.index("--appendconfig") + 1].split("|")
            self.assertEqual(profiles[0], str(PERFORMANCE_CONFIG))
            menu = Path(profiles[1]).read_text()
            self.assertIn('menu_swap_ok_cancel_buttons = "false"', menu)
            self.assertIn('quick_menu_show_controls = "false"', menu)
            self.assertIn('menu_show_quit_retroarch = "true"', menu)
            self.assertIn('input_player1_a_btn = "5"', config.read_text())
            self.assertIn('savefile_directory = "/custom/saves"', config.read_text())
            settings = {line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
                        for line in PERFORMANCE_CONFIG.read_text().splitlines()
                        if line and not line.startswith("#")}
            self.assertEqual(settings["video_fullscreen_x"], '"1920"')
            self.assertEqual(settings["video_refresh_rate"], '"60.000000"')
            self.assertTrue(all(key.startswith("video_") for key in settings))

    def test_catalog_has_only_supported_unique_identifiers(self):
        path = Path(__file__).resolve().parent.parent / "game_room/data/local-games.json"
        games = json.loads(path.read_text())["games"]
        self.assertEqual(len(games), len({g["id"] for g in games}))
        bundled = {g["id"] for g in games}
        self.assertTrue(bundled <= IDS | {g["id"] for g in games if not g.get("rom")})

    def test_household_games_are_added_only_when_safe(self):
        good = {"id": "my-game", "title": "My Game", "rom": "snes/My Game (USA).sfc", "core": "snes9x"}
        bad = [{"id": "apotris", "title": "Taken", "rom": "gb/A.gb", "core": "gambatte"},
               {"id": "climb", "title": "Climb", "rom": "../../.ssh/id_ed25519", "core": "fceumm"},
               {"id": "flat", "title": "Flat", "rom": "Flat.nes", "core": "fceumm"},
               {"id": "core", "title": "Core", "rom": "nes/C.nes", "core": "../evil"},
               {"id": "Bad Id", "title": "Bad", "rom": "nes/B.nes", "core": "fceumm"},
               {"id": "no-title", "rom": "nes/N.nes", "core": "fceumm"}, "not a game"]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "local-games.json"
            path.write_text(json.dumps({"games": [good, *bad, dict(good, title="Again")]}))
            ids = [g["id"] for g in local_games.catalog(own=path)]
            path.write_text("not json")
            bundled = [g["id"] for g in local_games.catalog(own=path)]
        self.assertEqual(ids, bundled + ["my-game"])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "local-games.json"
            path.write_text(json.dumps({"games": [good]}))
            mine = local_games.catalog(own=path)[-1]
        self.assertEqual((mine["collection"], mine["kind"]), ("retro", "Retro game"))  # Shelves need both.

    def test_new_systems_keep_bottom_confirm_and_private_saves(self):
        expected = {"reflectron": ("1", "2", "false"),
                    "kex": ("1", "2", "false"),
                    "mai-nurse": ("1", "2", "false"),
                    "tobu-tobu-girl-deluxe": ("1", "2", "false"),
                    "anguna": ("2", "1", "true"),
                    "miniplanets": ("2", "1", "true")}
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            configurations = []
            for game, (a, b, swap) in expected.items():
                with self.subTest(game=game):
                    fake_rom(home, game)
                    command, _, _ = prepare(game, home)
                    config = Path(command[command.index("--config") + 1])
                    configurations.append(config)
                    text = config.read_text()
                    menu = Path(command[command.index("--appendconfig") + 1].split("|")[1]).read_text()
                    self.assertIn(f'input_player1_a_btn = "{a}"', text)
                    self.assertIn(f'input_player1_b_btn = "{b}"', text)
                    self.assertIn('input_menu_toggle_gamepad_combo = "7"', text)
                    self.assertIn(f'menu_swap_ok_cancel_buttons = "{swap}"', menu)
                    self.assertIn('quick_menu_show_controls = "false"', menu)
                    self.assertIn(str(config.parent / "saves"), text)
                    self.assertIn(str(config.parent / "states"), text)
                    self.assertIn("--device=1:1", command)
            self.assertEqual(len(configurations), len(set(configurations)))
