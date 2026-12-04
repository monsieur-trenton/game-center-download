"""Household settings: defaults, validation, ownership and the folder chooser."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from game_room import settings
import household


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "settings.json"
        patcher = patch.dict(os.environ, {"GAME_ROOM_SETTINGS": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        settings._cache.clear()
        self.addCleanup(settings._cache.clear)

    def test_defaults_before_setup(self):
        self.assertFalse(settings.exists())
        self.assertEqual(settings.owner(), settings.account())  # Whoever runs first-run setup.
        self.assertTrue(settings.is_owner())
        self.assertIsNone(settings.stream_pc())
        self.assertEqual(settings.computer_name(), "computer")
        self.assertEqual(settings.library("PS2"), Path.home() / "Games/GameRoom/PS2")
        with self.assertRaises(RuntimeError):
            settings.ssh_host()

    def test_save_and_reload(self):
        settings.save({"owner": "sam", "player_name": "Sam", "games_folder": "~/ROMs"})
        self.assertEqual(json.loads(self.path.read_text())["owner"], "sam")
        self.assertFalse(settings.is_owner("child"))
        self.assertTrue(settings.is_owner("sam"))
        self.assertEqual(settings.player_name(), "Sam")
        self.assertEqual(settings.games_folder(), Path.home() / "ROMs")

    def test_rejects_bad_values(self):
        for values in ({"owner": "../etc"}, {"player_name": "x\ny"}, {"games_folder": " "},
                       {"stream_pc": {"name": "PC", "ssh_host": "pc; rm -rf ~"}}, {"stream_pc": {"ssh_host": "pc"}},
                       {"unknown": 1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                settings.save(values)
        self.assertFalse(settings.exists())

    def test_unknown_or_broken_file_falls_back_to_defaults(self):
        self.path.write_text(json.dumps({"owner": "sam", "surprise": True}))
        self.assertEqual(settings.load()["owner"], "sam")
        self.assertNotIn("surprise", settings.load())
        settings._cache.clear()
        self.path.write_text("[not json")
        self.assertIsNone(settings.load()["owner"])

    def test_streaming_pc(self):
        with household.configured(owner="sam"):
            self.assertEqual((settings.server_name(), settings.ssh_host()), ("Game PC", "game-pc"))
        with household.configured(owner="sam", stream=False):
            self.assertEqual(settings.server_name(), "your streaming PC")

    def test_player_name_falls_back_to_the_accounts_full_name(self):
        account = SimpleNamespace(pw_name="sam", pw_gecos="Sam Example,,,")
        with patch.object(settings.pwd, "getpwuid", return_value=account):
            self.assertEqual(settings.player_name(), "Sam")
        account.pw_gecos = ""
        with patch.object(settings.pwd, "getpwuid", return_value=account):
            self.assertEqual(settings.player_name(), "sam")

    def test_household_files_live_outside_the_code(self):
        config = Path(tempfile.mkdtemp())
        with patch.object(settings, "CONFIG", config):
            self.assertEqual(settings.personal_file("profiles.json"), config / "profiles.json")
            self.assertIsNone(settings.load_personal("profiles.json", None))
            (config / "profiles.json").write_text('{"profiles": []}')
            self.assertEqual(settings.personal_file("profiles.json"), config / "profiles.json")
            self.assertEqual(settings.load_personal("profiles.json", None), {"profiles": []})
        with self.assertRaises(ValueError):
            settings.personal_file("../secrets.json")

    def test_extras_are_off_until_chosen(self):
        self.assertEqual((settings.backup_drive(), settings.cloud_remote(), settings.auto_sleep_minutes()), (None, None, 0))
        settings.save({"backup_drive": "/mnt/backup", "cloud_copy": "gdrive:", "auto_sleep_minutes": 30})
        self.assertEqual((settings.backup_drive(), settings.cloud_remote(), settings.auto_sleep_minutes()),
                         (Path("/mnt/backup"), "gdrive:", 30))
        for values in ({"backup_drive": "storage"}, {"backup_drive": "/"}, {"cloud_copy": "gdrive"},
                       {"cloud_copy": "x:; rm"}, {"auto_sleep_minutes": 7}, {"auto_sleep_minutes": "30"},
                       {"backup_drive": None}):  # The cloud copy uploads the drive's copies: it can't stay on alone.
            with self.subTest(values=values), self.assertRaises(ValueError):
                settings.save(values)
        settings.save({"backup_drive": None, "cloud_copy": None})
        self.assertIsNone(settings.cloud_remote())

    def test_backup_drive_choices_are_real_mounted_drives(self):
        mounts = Path(tempfile.mkdtemp()) / "mounts"
        mounts.write_text("/dev/sda2 / ext4 rw 0 0\n"
                          "/dev/sdb1 /mnt/backup ext4 rw 0 0\n"
                          "/dev/sdc1 /media/sam/My\\040Disk vfat rw 0 0\n"
                          "/dev/sdd1 /run/media/sam/USB exfat rw 0 0\n"
                          "tmpfs /mnt/scratch tmpfs rw 0 0\n"
                          "/dev/sde1 /home ext4 rw 0 0\n"
                          "/dev/sdf1 /mnt ext4 rw 0 0\n")
        self.assertEqual(settings.mounted_drives(mounts), [Path("/mnt/backup"), Path("/media/sam/My Disk"),
                                                           Path("/run/media/sam/USB")])
        self.assertEqual(settings.mounted_drives(mounts.with_name("missing")), [])


class FolderTests(unittest.TestCase):
    def test_existing_libraries_first_then_the_default(self):
        home = Path(tempfile.mkdtemp())
        (home / "ROMs/GameCube").mkdir(parents=True)
        (home / "ROMs/GameCube/Game.iso").write_bytes(b"")
        (home / "Emulation/roms").mkdir(parents=True)  # No system folders inside: not offered.
        found = settings.suggested_folders(home)
        self.assertEqual(found, [home / "ROMs", home / "Games/GameRoom"])
        self.assertEqual(settings.describe(home / "ROMs"), "GameCube 1")
        self.assertIn("empty", settings.describe(home / "Games/GameRoom"))
        self.assertEqual(settings.tidy(home / "ROMs", home), "~/ROMs")
        self.assertEqual(settings.tidy(Path("/media/games"), home), "/media/games")
        settings.prepare_folders(home / "Games/GameRoom")
        self.assertTrue((home / "Games/GameRoom/PC/DOS").is_dir())


if __name__ == "__main__":
    unittest.main()
