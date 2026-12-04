from pathlib import Path
import tempfile
import unittest

from game_room import pc_classics, save_mirror


class PcClassicsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.lib = self.root / "PC"
        self.base = pc_classics.prepare(self.root / "base")
        (self.lib / "ScummVM/Beneath a Steel Sky").mkdir(parents=True)
        self.dos = self.lib / "DOS/Commander"
        self.dos.mkdir(parents=True)

    def test_games_lists_both_kinds_and_skips_symlinks(self):
        (self.lib / "DOS/link").symlink_to(self.dos)
        found = [(kind, path.name) for kind, path in pc_classics.games(self.lib)]
        self.assertEqual(found, [("scummvm", "Beneath a Steel Sky"), ("dos", "Commander")])

    def test_keys_cannot_escape_the_library(self):
        for name in ("..", "../DOS", "a/b", "", "missing"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                pc_classics.contained("dos", name, self.lib)
        with self.assertRaises(ValueError):
            pc_classics.contained("wine", "Commander", self.lib)

    def test_dos_start_program(self):
        for name in ("KEEN.EXE", "SETUP.EXE", "INSTALL.BAT", "readme.txt"):
            (self.dos / name).write_text("")
        self.assertEqual(pc_classics.dos_start(self.dos), "KEEN.EXE")
        (self.dos / "KEEN2.EXE").write_text("")
        with self.assertRaises(ValueError):
            pc_classics.dos_start(self.dos)  # Two candidates: ask instead of guessing.
        (self.dos / pc_classics.START_FILE).write_text("KEEN2.EXE\n")
        self.assertEqual(pc_classics.dos_start(self.dos), "KEEN2.EXE")
        (self.dos / pc_classics.START_FILE).write_text("../../bin/sh")
        with self.assertRaises(ValueError):
            pc_classics.dos_start(self.dos)

    def test_dos_command_keeps_game_read_only_and_saves_private(self):
        (self.dos / "GO.BAT").write_text("")
        argv = pc_classics.command("dos", self.dos, self.base)
        self.assertIn(f"--filesystem={self.dos.resolve()}:ro", argv)
        self.assertIn("--nofilesystem=home", argv)
        self.assertIn(f'mount -t overlay c "{self.base / "dosbox/saves/Commander"}"', argv)
        self.assertEqual(argv[argv.index("--exit") - 1], "call GO.BAT")

    def test_scummvm_command_and_couch_controls(self):
        folder = self.lib / "ScummVM/Beneath a Steel Sky"
        argv = pc_classics.command("scummvm", folder, self.base)
        self.assertEqual(argv[-1], "--auto-detect")
        self.assertIn(f"--filesystem={folder.resolve()}:ro", argv)
        ini = (self.base / "scummvm/scummvm.ini").read_text()
        self.assertIn("keymap_global_MENU = C+F5 JOY_START", ini)

    def test_pc_saves_are_backed_up(self):
        self.assertIn(".local/share/game-room/pc/scummvm/saves", save_mirror.SOURCES)
        self.assertIn(".local/share/game-room/pc/dosbox/saves", save_mirror.SOURCES)
        # docs/RECOVERY.md tells people which numbered backup folder goes where.
        self.assertEqual([s.removeprefix(".local/share/game-room/") for s in save_mirror.SOURCES],
                         ["local-data", "ps2/PCSX2/memcards", "ps2/PCSX2/sstates", "gamecube/User/GC",
                          "gamecube/User/StateSaves", "pc/scummvm/saves", "pc/dosbox/saves"])


if __name__ == "__main__":
    unittest.main()
