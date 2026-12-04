import configparser
from pathlib import Path
import tempfile
import unittest

from game_room import gamecube


class GameCubeTests(unittest.TestCase):
    def test_only_library_images_are_listed_and_launchable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);library=root/'games';library.mkdir()
            image=library/'Family game.RVZ';image.write_bytes(b'test fixture')
            (library/'download.zip').touch()
            outside=root/'other.iso';outside.touch();(library/'link.iso').symlink_to(outside)
            self.assertEqual(gamecube.games(library),[image])
            args=gamecube.command(image,base=root/'data',library=library)
            self.assertIn('--batch',args)
            self.assertIn(str(image.resolve()),args)
            self.assertIn('--nofilesystem=host',args)
            self.assertIn(f'--filesystem={library}:ro',args)
            self.assertNotIn('Dolphin.Interface.SkipNKitWarning=True', args)
            with self.assertRaises(ValueError):gamecube.command(outside,base=root/'data',library=library)

    def test_nkit_image_uses_game_room_confirmation_instead_of_dolphin_dialog(self):
        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary)
            image = library / 'Twilight Princess.NKit.iso'
            image.touch()
            command = gamecube.command(image, base=library / 'data', library=library)
            self.assertIn('Dolphin.Interface.SkipNKitWarning=True', command)

    def test_setup_preserves_existing_settings_and_memory_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)/'data';library=Path(tmp)/'games'
            user=gamecube.prepare(base,library)
            settings=user/'Config/GFX.ini';settings.write_text('[Settings]\nInternalResolution = 2\n')
            card=user/'GC/private-save.raw';card.parent.mkdir();card.write_bytes(b'existing save')
            gamecube.prepare(base,library)
            self.assertIn('InternalResolution = 2',settings.read_text())
            self.assertEqual(card.read_bytes(),b'existing save')

    def test_new_profile_uses_native_resolution_and_reserves_back_for_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            user=gamecube.prepare(Path(tmp)/'data',Path(tmp)/'games')
            cfg=configparser.ConfigParser(interpolation=None);cfg.read(user/'Config/GFX.ini')
            self.assertEqual(cfg['Settings']['InternalResolution'],'1')
            cfg.read(user/'Config/GCPadNew.ini')
            self.assertEqual(cfg['GCPad1']['Buttons/Start'],'`Start`')
            self.assertNotIn('Back',cfg['GCPad1'])
            cfg.read(user/'Config/Hotkeys.ini')
            self.assertEqual(cfg['Hotkeys']['General/Exit'],'hold(`Back`, 2)')
