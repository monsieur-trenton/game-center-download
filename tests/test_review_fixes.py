"""Fixes from the December 1 review of the Heroic/GOG change."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from game_room import heroic
from game_room.home import Home


class KnownGamesTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        patcher = patch.object(heroic, "BASE", self.base)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cached_list_returns_at_once_and_refreshes_in_background(self):
        (self.base / "installed.json").write_text('{"1207658747": "Prince of Persia: The Sands of Time"}')
        started = []
        class Thread:
            def __init__(self, target, **_): self.target = target
            def start(self): started.append(self.target)
        with patch.object(heroic, "discover", side_effect=AssertionError("must not block")):
            games = heroic.known_games(refresh=Thread)
        self.assertEqual(games, {"1207658747": "Prince of Persia: The Sands of Time"})
        self.assertEqual(len(started), 1)
        with patch.object(heroic, "discover", side_effect=ValueError("server asleep")):
            started[0]()  # A failed refresh keeps the last good list and frees the next refresh.
        self.assertEqual(heroic.cached(), games)
        self.assertTrue(heroic._refreshing.acquire(blocking=False))
        heroic._refreshing.release()

    def test_first_use_waits_for_the_server(self):
        with patch.object(heroic, "discover", return_value={"1": "Game"}) as discover, patch.object(heroic, "fetch_art_later"):
            self.assertEqual(heroic.known_games(), {"1": "Game"})
        discover.assert_called_once()


class HeaderStatusTests(unittest.TestCase):
    def test_launch_progress_gives_way_to_the_controller_count(self):
        label = SimpleNamespace(text="Opening Moonlight and waiting for the game window…")
        label.set_text = lambda text: setattr(label, "text", text)
        app = SimpleNamespace(status=label, devices=[object()], keyboard_only=False, launch_progress_shown=True)
        app.controller_summary = lambda: Home.controller_summary(app)
        Home.clear_launch_progress(app)
        self.assertEqual(label.text, "1 controller")
        label.text = "Save copied to the backup drive."
        Home.clear_launch_progress(app)  # Only launch progress is replaced, never other news.
        self.assertEqual(label.text, "Save copied to the backup drive.")


if __name__ == "__main__":
    unittest.main()
