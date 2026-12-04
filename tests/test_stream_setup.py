import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from game_room import library, settings, stream_setup
import household


def manifest(folder, appid, name, flags=4):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"appmanifest_{appid}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"name"\t\t"{name}"\n\t"StateFlags"\t\t"{flags}"\n'
        f'\t"installdir"\t\t"{name}"\n}}\n')


class FakePC:
    """A streaming PC reached over ssh: refuses the key until it is authorized, then answers."""
    def __init__(self, games=(("620", "Portal 2"),), steam=True):
        self.authorized, self.calls = False, []
        self.games, self.steam = games, steam

    def __call__(self, config_path, *args, batch=True, stdin=None, timeout=30):
        self.calls.append((args, batch, stdin))
        command = args[0]
        if command.startswith("sh -c"):
            self.authorized = True
            return subprocess.CompletedProcess(args, 0, None, None)
        if not self.authorized:
            return subprocess.CompletedProcess(args, 255, "", "Permission denied")
        if command == "true":
            return subprocess.CompletedProcess(args, 0, "", "")
        games = [{"appid": a, "title": t, "install_directory": t} for a, t in self.games]
        return subprocess.CompletedProcess(args, 0, json.dumps({
            "hostname": "game-pc", "address": "192.0.2.10", "steam": self.steam, "flatpak_steam": False,
            "games": games}), "")


class StreamSetupTests(unittest.TestCase):
    def setUp(self):
        self.config = Path(tempfile.mkdtemp())
        for patch in (household.configured(stream=False), mock.patch.object(settings, "CONFIG", self.config),
                      mock.patch.object(stream_setup, "make_key", return_value="ssh-ed25519 AAAAtest game-room@tv")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_first_setup_adds_the_key_once_and_fills_the_steam_shelf(self):
        pc = FakePC(games=(("620", "Portal 2"), ("1493710", "Proton Experimental")))
        with mock.patch.object(stream_setup, "ssh", pc), mock.patch("builtins.print"):
            data, games = stream_setup.setup("game-pc.local", "sam", "Den PC")
        authorize = [c for c in pc.calls if c[0][0].startswith("sh -c")]
        self.assertEqual(len(authorize), 1)
        self.assertFalse(authorize[0][1])  # Interactive: the password is typed in the terminal.
        self.assertEqual(authorize[0][2], "restrict ssh-ed25519 AAAAtest game-room@tv\n")
        self.assertEqual([g["title"] for g in games], ["Portal 2"])  # Proton is a tool, not a game.
        self.assertEqual(settings.stream_pc(), {"name": "Den PC", "ssh_host": "game-room-pc",
                                                "hostname": "game-pc", "account": "sam"})
        stream = json.loads((self.config / "stream.json").read_text())
        self.assertEqual(stream, {"ssh_config": str(self.config / "ssh/config"), "address": "192.0.2.10"})
        text = (self.config / "ssh/config").read_text()
        self.assertIn("HostName game-pc.local\n    User sam\n", text)
        self.assertIn(f"UserKnownHostsFile {self.config / 'ssh/known_hosts'}", text)
        self.assertEqual((self.config / "ssh/config").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.config / "ssh").stat().st_mode & 0o777, 0o700)
        self.assertTrue(library.stream_allowed(json.loads((self.config / "streaming.json").read_text()),
                                               settings.account()))

    def test_a_pc_without_steam_is_refused_before_anything_is_saved(self):
        with mock.patch.object(stream_setup, "ssh", FakePC(steam=False)), mock.patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "Steam isn't installed"):
                stream_setup.setup("game-pc", "sam", None)
        self.assertIsNone(settings.stream_pc())
        self.assertFalse((self.config / "stream.json").exists())

    def test_an_existing_hand_made_setup_is_left_alone(self):
        (self.config / "stream.json").write_text(json.dumps({"ssh_config": "/somewhere/else.conf", "enabled": True}))
        with mock.patch.object(stream_setup, "ssh", FakePC()):
            with self.assertRaisesRegex(RuntimeError, "already set up"):
                stream_setup.setup("game-pc", "sam", None)
        self.assertFalse((self.config / "ssh").exists())

    def test_names_that_could_change_the_ssh_config_are_refused(self):
        for host, account in (("pc\n    ProxyCommand x", "sam"), ("-oProxyCommand=x", "sam"), ("pc", "Sam Smith"),
                              ("pc", "sam\nHost *")):
            with self.assertRaises(ValueError):
                stream_setup.check_names(host, account)
        self.assertEqual(stream_setup.check_names(" 192.168.1.20 ", "sam"), ("192.168.1.20", "sam"))
        self.assertEqual(stream_setup.check_names("fe80::1", "sam")[0], "fe80::1")

    def test_refresh_keeps_recorded_notes_and_hides_uninstalled_games(self):
        existing = [{"appid": "10", "title": "Curated", "controller_gameplay": "passed"},
                    {"appid": "20", "title": "Gone", "source": "streaming PC", "installed": True}]
        merged = stream_setup.merge_games(existing, [{"appid": "10", "title": "Curated", "install_directory": "C"},
                                                     {"appid": "30", "title": "New", "install_directory": "N"}])
        by_id = {g["appid"]: g for g in merged}
        self.assertEqual(by_id["10"]["controller_gameplay"], "passed")
        self.assertTrue(by_id["10"]["installed"])
        self.assertFalse(by_id["20"]["installed"])
        self.assertEqual(by_id["30"]["source"], "streaming PC")
        (self.config / "steam-games.json").write_text(json.dumps({"version": 1, "games": merged}))
        self.assertEqual([g["appid"] for g in settings.steam_games()], ["10", "30"])

    def test_removing_turns_streaming_off_here_only(self):
        with mock.patch.object(stream_setup, "ssh", FakePC()), mock.patch("builtins.print"):
            stream_setup.setup("game-pc", "sam", None)
        stream_setup.remove()
        self.assertIsNone(settings.stream_pc())
        self.assertNotIn("steam_setup", json.loads((self.config / "streaming.json").read_text()))
        self.assertTrue((self.config / "ssh/config").exists())


class InventoryScriptTests(unittest.TestCase):
    def test_lists_installed_games_across_steam_libraries(self):
        home = Path(tempfile.mkdtemp())
        steam = home / ".local/share/Steam/steamapps"
        manifest(steam, "620", "Portal 2")
        manifest(steam, "570", "Half Downloaded", flags=1026)
        other = home / "games-drive/SteamLibrary"
        manifest(other / "steamapps", "400", "Portal")
        (steam / "libraryfolders.vdf").write_text(f'"libraryfolders"\n{{\n\t"1"\n\t{{\n\t\t"path"\t\t"{other}"\n\t}}\n}}\n')
        result = subprocess.run([sys.executable, "-I", "-"], input=stream_setup.INVENTORY, capture_output=True,
                                text=True, env={**os.environ, "HOME": str(home), "SSH_CONNECTION": "192.0.2.5 5 192.0.2.10 22"},
                                timeout=30, check=True)
        data = json.loads(result.stdout)
        self.assertTrue(data["steam"])
        self.assertEqual(data["address"], "192.0.2.10")
        self.assertEqual([(g["appid"], g["title"]) for g in data["games"]], [("400", "Portal"), ("620", "Portal 2")])


if __name__ == "__main__":
    unittest.main()
