import re
import tempfile
import unittest
from pathlib import Path

from game_room import fonts

ROOT = Path(__file__).resolve().parent.parent


class CabinetThemeTest(unittest.TestCase):
    def test_bundled_fonts_have_licenses(self):
        for font in ("Bungee-Regular.ttf", "VT323-Regular.ttf", "Rubik-Variable.ttf"):
            self.assertTrue((fonts.FONT_DIR / font).is_file(), font)
            stem = font.split("-")[0]
            self.assertIn("Open Font License", (fonts.FONT_DIR / f"{stem}-OFL.txt").read_text())

    def test_missing_font_directory_is_harmless(self):
        saved = fonts._registered
        fonts._registered = False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertFalse(fonts.register(Path(tmp) / "absent"))
        finally:
            fonts._registered = saved

    def test_every_menu_page_uses_the_service_screen(self):
        source = (ROOT / "game_room/home.py").read_text()
        from game_room.home import SERVICE_VIEWS, NEUTRAL_VIEWS
        self.assertFalse(SERVICE_VIEWS & NEUTRAL_VIEWS)
        known = set(re.findall(r'self\.view = "([a-z-]+)"', source))
        self.assertLessEqual(SERVICE_VIEWS | NEUTRAL_VIEWS, known)
        for games_view in ("home", "browse", "together", "steam", "retro", "stream"):
            self.assertNotIn(games_view, SERVICE_VIEWS)

    def test_stylesheet_parses_without_errors(self):
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
        errors = []
        css = Gtk.CssProvider()
        css.connect("parsing-error", lambda _p, _s, error: errors.append(error.message))
        css.load_from_path(str(ROOT / "game_room/style.css"))
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
