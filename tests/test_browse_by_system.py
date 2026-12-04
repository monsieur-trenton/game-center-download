import unittest

from game_room.game_search import Title, on_system, systems


class BrowseBySystemTests(unittest.TestCase):
    titles = [Title("ps2:a.iso", "A", "PlayStation 2"), Title("local:apotris", "Apotris", "PC"),
              Title("local:x", "X", "SNES"), Title("local:y", "Y", "SNES"), Title("odd:z", "Z", "Zeta")]

    def test_pc_first_consoles_in_order_and_unknown_systems_last(self):
        self.assertEqual(systems(self.titles), [("PC", 1), ("SNES", 2), ("PlayStation 2", 1), ("Zeta", 1)])

    def test_system_filter_keeps_title_order(self):
        self.assertEqual([t.name for t in on_system(self.titles, "SNES")], ["X", "Y"])

    def test_native_games_are_listed_as_pc(self):
        from game_room import game_search
        titles, _ = game_search.catalog(stream_allowed=False)
        self.assertNotIn("Mac mini", {t.system for t in titles})


if __name__ == "__main__":
    unittest.main()
