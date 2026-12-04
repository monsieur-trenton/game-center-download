import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from game_room import heroic, heroic_host, save_history, stream_client, stream_controls


class HeroicTests(unittest.TestCase):
    def test_only_games_with_matching_installed_manifests_are_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gog_store").mkdir()
            rows = []
            for appid, gameid in (("41", "41"), ("42", "123"), ("43", None), ("../44", None)):
                rows.append({"appName": appid, "install_path": tmp})
                if gameid:
                    (root / f"goggame-{appid}.info").write_text(json.dumps({"name": "Game", "gameId": gameid}), encoding="utf-8-sig")
            (root / "gog_store/installed.json").write_text(json.dumps({"installed": rows}))
            with patch.object(heroic_host, "CONFIG", root):
                self.assertEqual(heroic_host.catalog(), {"41": "Game"})

    def test_gog_launch_revalidates_install_before_spawning(self):
        self.assertEqual(stream_client.command(heroic.SANDS)[-1], heroic.SANDS)
        for name in ("gog-../123", "gog-１２", "gog-0"):
            with self.assertRaises(ValueError):
                stream_client.command(name)
        with patch.object(heroic_host, "installed", return_value={}), self.assertRaisesRegex(ValueError, "installation"):
            heroic_host.launch("41")

    def test_failed_refresh_preserves_last_successful_catalog(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(heroic, "BASE", Path(tmp)):
            with patch.object(heroic, "call", return_value='{"41":"First"}'):
                heroic.discover()
            with patch.object(heroic, "call", side_effect=RuntimeError), self.assertRaises(ValueError):
                heroic.discover()
            self.assertEqual(heroic.cached(), {"41": "First"})

    def test_sands_profile_uses_the_manuals_rewind_and_jump_bindings(self):
        root = ET.fromstring(stream_controls.profile_text(4))
        for button, key in ((10, "0x52"), (1, "0x20"), (3, "0x45")):
            self.assertEqual(root.findtext(f".//set/button[@index='{button}']/slots/slot/code"), key)

    def test_prince_profile_uses_the_active_window_and_two_thrones_bindings(self):
        windows = [0x321]
        self.assertTrue(heroic_host.focused_game("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x00000321, 0x0", windows))
        self.assertFalse(heroic_host.focused_game("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x400, 0x321", windows))
        self.assertFalse(heroic_host.focused_game("_NET_ACTIVE_WINDOW: not found.", windows))
        root = ET.fromstring(stream_controls.profile_text(5))
        for button, key in ((1, "0x20"), (2, "0x43"), (3, "0x45"), (8, "0x58"), (10, "0x52")):
            self.assertEqual(root.findtext(f".//set/button[@index='{button}']/slots/slot/code"), key)

    def test_two_thrones_quit_code_requires_video_of_the_game_itself(self):
        def run(gameplay):
            live = {"windows": [10], "gameplay_windows": [10] if gameplay else []}
            viewer = Mock(pid=123)
            viewer.poll.return_value = None
            ticks = iter(range(0, 100, 2))
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                (base / "stream-client").mkdir()
                (base / "stream-client/moonlight.log").write_text("Received first video packet")
                with patch.object(stream_client, "CONFIG", base / "stream.json"), patch.object(heroic, "BASE", base), \
                     patch.object(heroic, "call", side_effect=[json.dumps(live), "{}", "{}", "4"]), \
                     patch("game_room.resume.remember", return_value=True), patch.object(stream_client.time, "sleep"), \
                     patch.object(stream_client.time, "monotonic", side_effect=lambda: next(ticks)), \
                     patch.object(stream_client, "close_owned_window", side_effect=lambda *_: setattr(viewer.poll, "return_value", 0)):
                    return stream_client.watch_stream(viewer, {}, {}, application=heroic.TWO_THRONES)
        self.assertEqual(run(True), (True, False))
        with self.assertRaisesRegex(RuntimeError, "unexpectedly"):
            run(False)

    def test_sands_restores_a_disposable_checkpoint_and_rejects_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saves = root / "Profiles"
            slot = saves / "Player 1" / "Save0.SAV"
            slot.parent.mkdir(parents=True)
            slot.write_bytes(b"checkpoint")
            profile = save_history.Profile(save_history.SANDS, saves, "test build", (), root / "lock",
                                           save_history.os.getuid(), "game-pc")
            history = root / "history"
            history.mkdir()
            version = save_history.snapshot(history, profile)
            slot.write_bytes(b"later checkpoint")
            save_history.restore(history, version, profile)
            self.assertEqual(slot.read_bytes(), b"checkpoint")
            for name in ("../Save0.SAV", "Player/../../Profile.DAT", "/tmp/x.sav", "Profile/exe.sh"):
                self.assertFalse(save_history.directory_save_file(save_history.SANDS, name))
