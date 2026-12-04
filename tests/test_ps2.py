import configparser
from pathlib import Path
import tempfile
import unittest

from game_room import ps2


class PlayStation2Tests(unittest.TestCase):
    def test_disc_selection_is_confined_to_library_and_uses_batch_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            library = root / "PS2"
            image = library / "Discs/Game Name.CHD"
            image.parent.mkdir(parents=True)
            image.touch()
            outside = root / "Outside.iso"
            outside.touch()
            (library / "Alias.iso").symlink_to(outside)
            (library / "Archive.zip").touch()
            self.assertEqual(ps2.games(library), [image])
            args = ps2.command(image, base=root / "data", library=library)
            self.assertEqual(args[-2:], ["--", str(image)])
            self.assertIn("-batch", args)
            self.assertIn("-bigpicture", args)
            self.assertIn(f"--filesystem={library}:ro", args)
            preview = ps2.command(image, base=root / "data", library=library, fullscreen=False)
            self.assertIn("-nofullscreen", preview)
            self.assertNotIn("-bigpicture", preview)
            with self.assertRaises(ValueError):
                ps2.command(outside, base=root / "data", library=library)

    def test_private_profile_starts_at_native_resolution_and_keeps_user_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = ps2.prepare(root / "data", root / "library")
            path = base / "PCSX2/inis/PCSX2.ini"
            settings = configparser.ConfigParser(interpolation=None)
            settings.read(path)
            self.assertEqual(settings["Folders"]["Bios"], str(base / "bios"))
            self.assertEqual(settings["EmuCore/GS"]["Renderer"], "12")
            self.assertEqual(settings["EmuCore/GS"]["upscale_multiplier"], "1")
            self.assertEqual(settings["Pad1"]["Cross"], "SDL-0/FaceSouth")
            self.assertEqual(settings["Hotkeys"]["OpenPauseMenu"], "SDL-0/Back & SDL-0/Start")
            path.write_text("[EmuCore/GS]\nRenderer = 14\n")
            ps2.prepare(base, root / "library")
            # User settings are kept; only the resume setting is added when absent.
            self.assertEqual(path.read_text(), "[EmuCore/GS]\nRenderer = 14\n\n[EmuCore]\nSaveStateOnShutdown = true\n")
