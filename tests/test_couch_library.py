import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import household

from game_room import game_guides, game_search, library, steam_remote, steam_session
from game_room.stream_controls import profile_text


class LibraryTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.shelf = library.Shelf(self.root)
        owner = patch.object(library.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="sam"))
        owner.start()
        self.addCleanup(owner.stop)
        household_settings = household.configured(owner="sam")
        household_settings.start()
        self.addCleanup(household_settings.stop)

    def test_restart_rename_and_explicit_unpin(self):
        self.shelf.update("favorites", "steam:2455180", "Moose")
        (self.root / "display-names.json").write_text('{"sam":"Dad"}')
        other = library.Shelf(self.root)
        self.assertEqual(other.read()["favorites"], {"steam:2455180": "Moose"})
        other.update("recent", "local:tetris", "Tetris")
        self.shelf.update("favorites", "steam:2455180", "Moose", remove=True)
        self.assertEqual(other.read()["favorites"], {})
        self.assertIn("local:tetris", other.read()["recent"])
        self.assertEqual(other.path.stat().st_mode & 0o777, 0o600)

    def test_concurrent_writers_merge_under_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        def pin(i):
            library.Shelf(self.root).update("favorites", str(i), str(i))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(pin, range(12)))
        self.assertEqual(len(self.shelf.read()["favorites"]), 12)

    def test_search_keeps_platform_variants_and_uses_resolvable_ids(self):
        disc = self.root / "subdir" / "Pokémon.nkit.iso"
        disc.parent.mkdir()
        disc.touch()
        with patch.object(library.gamecube, "LIBRARY", self.root), patch.object(library.ps2, "LIBRARY", self.root), \
             patch.object(library.local_games, "champion_games", side_effect=OSError("unmounted")), \
             patch.object(library.local_games, "dreamcast_games", return_value=[Path("group/3-D Demo.m3u")]):
            titles, missing = game_search.catalog(stream_allowed=False)
            self.assertEqual(missing, ["TurboGrafx-16"])
            self.assertFalse(any(t.key.startswith(("stream:", "steam:")) for t in titles))
            versions = game_search.matches(titles, "pokemon", initial="P")
            self.assertEqual([t.system for t in versions], ["GameCube", "PlayStation 2"])
            for title in versions:
                self.assertEqual(library.resolve(title.key).argv[-1], str(disc))
            demo, = game_search.matches(titles, "3d demo", initial="#")
            self.assertEqual(demo.key, "local:dreamcast/group/3-D Demo.m3u")

    def test_unmounted_removed_and_forged_paths(self):
        with patch.object(library.ps2, "LIBRARY", self.root / "discs"):
            key = "ps2:games/Disc.chd"
            with self.assertRaises(ValueError):
                library.resolve(key)
            self.assertFalse((self.root / "discs").exists())
            folder = self.root / "discs/games"
            folder.mkdir(parents=True)
            path = folder / "Disc.chd"
            path.touch()
            self.assertEqual(library.resolve(key).argv[-1], str(path))
            with patch.object(library.ps2, "LIBRARY", self.root / "relocated"):
                (self.root / "discs").rename(self.root / "relocated")
                self.assertTrue(library.resolve(key).argv[-1].endswith("relocated/games/Disc.chd"))
            for bad in ("ps2:../../Disc.chd", "ps2:/etc/passwd", "local:/bin/true", "stream:some-world"):
                with self.assertRaises(ValueError):
                    library.resolve(bad)

    def test_stream_access_is_rechecked_for_pins(self):
        with household.configured(owner="sam"), \
             patch.object(library.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="game-alex", pw_gecos="")):
            for key in ("steam:3256150", "local:supertux", "stream:minecraft"):
                with self.assertRaises(ValueError):
                    library.resolve(key)
        with household.configured(), patch.object(library, "streaming_ready", return_value=False):
            with self.assertRaises(ValueError):
                library.resolve("steam:3256150")

    def test_recents_are_ordered_unique_and_bounded(self):
        for i in range(30):
            self.shelf.update("recent", str(i), str(i))
        self.shelf.update("recent", "19", "19")
        entries = self.shelf.read()["recent"]
        self.assertEqual(list(entries)[0], "19")
        self.assertEqual(len(entries), 24)

    def test_connection_requires_live_steam_peer(self):
        def probe(line, online):
            with patch.object(steam_remote, "load_json", return_value={"address": "192.0.2.9:48189"}), \
                 patch.object(steam_remote.subprocess, "run", return_value=SimpleNamespace(stdout=line)), \
                 patch.object(steam_remote.socket, "create_connection", side_effect=online):
                return steam_remote.status()
        line = '0 0 192.0.2.1:4444 192.0.2.9:27036 users:(("steam",pid=123,fd=1))'
        self.assertEqual(probe(line, AssertionError), steam_remote.CONNECTED)
        self.assertEqual(probe(line.replace("steam", "ssh"), TimeoutError), steam_remote.OFFLINE)
        self.assertEqual(probe(line.replace(".9:", ".99:"), TimeoutError), steam_remote.OFFLINE)

    def test_steam_library_close_cannot_credit_a_handoff(self):
        clock = [0.]
        with patch.object(steam_remote, "installed", return_value=True), \
             patch.object(steam_remote, "status", return_value=steam_remote.CONNECTED), \
             patch.object(steam_session.subprocess, "run"), \
             patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 0)), \
             patch.object(steam_session, "steam_windows", side_effect=[[1]] + [[]]*8), \
             patch.object(steam_session, "marked_processes", return_value=set()), \
             patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(steam_session.time, "sleep", side_effect=lambda d: clock.__setitem__(0,clock[0]+d)):
            self.assertEqual(steam_session.run("3256150", streaming=True), 20)


class GuideTests(TestCase):
    def setUp(self):
        household.use_own_games(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.guid = "030000006d04000016c2000010010000"
        self.device = SimpleNamespace(name="Logitech Dual Action", guid=self.guid)
        path = self.home / ".steam/steam/config/config.vdf"
        path.parent.mkdir(parents=True)
        path.write_text('"SDL_GamepadBind" "' + self.guid + ',Fixture,a:b1,b:b2,x:b0,y:b3,start:b9,dpup:h0.1,platform:Linux,"')

    def test_nes_snes_and_per_game_override(self):
        for name, core, a, b in (("from-below", "FCEUmm", "1", "2"), ("snes-sample", "Snes9x", "2", "1")):
            folder = self.home / ".local/share/game-room/local-data" / name
            folder.mkdir(parents=True)
            (folder / "retroarch.cfg").write_text(f'input_player1_a_btn = "{a}"\ninput_player1_b_btn = "{b}"\ninput_menu_toggle_gamepad_combo = "7"\n')
            guide = game_guides.retro(name, self.home, self.device)
            self.assertIn("Bottom face → " + ("A" if a == "1" else "B"), guide)
            self.assertIn("Hold Start", guide[-1])
        root = self.home / ".var/app/org.libretro.RetroArch/config/retroarch/config"
        (root / "FCEUmm").mkdir(parents=True)
        (root / "FCEUmm/From Below.cfg").write_text('input_player1_a_btn = "3"\n')
        (root / "remaps/FCEUmm").mkdir(parents=True)
        (root / "remaps/FCEUmm/From Below.rmp").write_text('input_player1_btn_a = "0"\n')
        self.assertIn("Top face → B", game_guides.retro("from-below", self.home, self.device))
        self.device.guid = "0500" + self.guid[4:]
        heading, rows = game_guides.guide("local:from-below", None, self.device, self.home)
        self.assertIn("Bluetooth", heading)
        self.assertTrue(any("unverified" in r for r in rows))

    def test_gamecube_profile_and_exit_override(self):
        user = self.home / ".local/share/game-room/gamecube/User"
        (user / "Config/Profiles/GCPad").mkdir(parents=True)
        (user / "GameSettings").mkdir()
        (user / "Config/Profiles/GCPad/Test.ini").write_text("[Profile]\nButtons/A = `Button E`\n")
        (user / "GameSettings/GZ2E01.ini").write_text("[Controls]\nPadProfile1 = Test\n")
        (user / "Config/Hotkeys.ini").write_text("[Hotkeys]\nGeneral/Exit = hold(`Back`, 2)\n")
        disc = self.home / "fixture.iso"
        disc.write_bytes(b"GZ2E01\x00\x00")
        rows = game_guides.dolphin(disc, self.home, self.device)
        self.assertIn("Right face → A", rows)
        self.assertIn("two seconds", rows[-1])

    def test_steam_and_streamed_loconautics_use_active_layouts(self):
        self.assertIn("Steam Input", game_guides.guide("steam:7", None, None, self.home)[1][0])
        base = self.home / ".config/game-room/stream-controls"
        base.mkdir(parents=True)
        values = profile_text(2).replace("<code>0x20</code>", "<code>0x45</code>")
        (base / "minecraft.gamecontroller.xml").write_text(values)
        rows = game_guides.streamed(self.home, {"inventory": "key.keyboard.e"})
        self.assertIn("Bottom face → E / inventory", rows)
        self.assertIn("Right stick press → Z", rows)
        self.assertIn("Left stick → WASD", rows)
        self.assertIn("1.5 seconds", rows[-1])
