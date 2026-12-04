"""Official GOG covers for streamed games, read from Heroic's records on the streaming PC."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf

from game_room import couch, heroic, heroic_host

GOOD = "https://images.gog.com/" + "a" * 64 + ".jpg?namespace=gamesdb"


def png_bytes():
    picture = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 40, 20)
    picture.fill(0x8844AAFF)
    return picture.save_to_bufferv("png", [], [])[1]


class HostArtTests(unittest.TestCase):
    def test_only_installed_games_and_gog_image_links(self):
        config = Path(tempfile.mkdtemp())
        (config / "store_cache").mkdir()
        (config / "store_cache/gog_library.json").write_text(json.dumps({"games": [
            {"app_name": "1207658747", "art_cover": GOOD},
            {"app_name": "1207659091", "art_cover": "https://evil.example/" + "a" * 64 + ".jpg"},
            {"app_name": "1207659082", "art_cover": GOOD},  # Owned, not installed.
        ]}))
        with patch.object(heroic_host, "CONFIG", config), \
             patch.object(heroic_host, "installed", return_value={"1207658747": 1, "1207659091": 1}):
            self.assertEqual(heroic_host.art(), {"1207658747": GOOD})
        with patch.object(heroic_host, "CONFIG", Path(tempfile.mkdtemp())):
            self.assertEqual(heroic_host.art(), {})


class FetchArtTests(unittest.TestCase):
    def fetch(self, links, body):
        covers = Path(tempfile.mkdtemp())
        opened = []
        def opener(request, timeout):
            opened.append(request.full_url)
            return io.BytesIO(body)
        with patch.object(couch, "COVERS", covers), patch.object(heroic, "call", return_value=json.dumps(links)), \
             patch.object(heroic, "load_json", return_value={}):
            saved = heroic.fetch_art(["1207658747"], opener=opener)
            again = heroic.fetch_art(["1207658747"], opener=opener)
        return covers, saved, again, opened

    def test_cover_saved_once_as_png(self):
        covers, saved, again, opened = self.fetch({"1207658747": GOOD}, png_bytes())
        self.assertEqual((saved, again, opened), (["1207658747"], [], [GOOD]))
        path = couch.cover_path("stream:gog-1207658747", covers)
        self.assertEqual(GdkPixbuf.Pixbuf.new_from_file(str(path)).get_width(), 40)

    def test_rejects_other_hosts_and_non_images(self):
        _, saved, _, opened = self.fetch({"1207658747": "https://evil.example/x.jpg"}, png_bytes())
        self.assertEqual((saved, opened), ([], []))
        covers, saved, _, _ = self.fetch({"1207658747": GOOD}, b"<html>not a picture</html>")
        self.assertEqual(saved, [])
        self.assertEqual(list(covers.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
