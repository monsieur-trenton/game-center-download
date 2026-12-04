import json
from pathlib import Path
import tempfile
import unittest
import unittest.mock

from game_room.startup import prepare_launch, session_matches

from game_room import cli, install_startup as installer

COMMAND = ["/opt/venv/bin/python3", "-m", "game_room"]

LOCAL = {"Id": "c1", "User": "1000", "Seat": "seat0", "Remote": "no",
         "Type": "x11", "Class": "user", "Display": ":0"}
ENV = {"XDG_CURRENT_DESKTOP": "XFCE", "DISPLAY": ":0"}


class StartupTests(unittest.TestCase):
    def test_actual_local_seat_and_display_alias_qualify(self):
        self.assertTrue(session_matches(LOCAL, ENV, 1000))
        self.assertTrue(session_matches(LOCAL, {**ENV, "DISPLAY": ":0.0"}, 1000))

    def test_rdp_reporting_remote_no_still_does_not_qualify(self):
        rdp = {**LOCAL, "Id": "c2", "Seat": "", "Display": ":10"}
        self.assertFalse(session_matches(rdp, {**ENV, "DISPLAY": ":10"}, 1000))
        self.assertFalse(session_matches(LOCAL, {**ENV, "DISPLAY": ":10"}, 1000))

    def test_supported_desktops_qualify(self):
        for name in ("XFCE", "X-Cinnamon", "MATE", "KDE", "ubuntu:GNOME", "GNOME"):
            self.assertTrue(session_matches(LOCAL, {**ENV, "XDG_CURRENT_DESKTOP": name}, 1000), name)

    def test_other_users_remote_sessions_and_other_desktops_do_not_autostart(self):
        for session, env, uid in [({**LOCAL, "Remote": "yes"}, ENV, 1000),
                                  (LOCAL, ENV, 1003), (LOCAL, {**ENV, "SSH_CONNECTION": "remote"}, 1000),
                                  (LOCAL, {**ENV, "XRDP_SESSION": "1"}, 1000),
                                  (LOCAL, {**ENV, "XDG_CURRENT_DESKTOP": "LXQt"}, 1000),
                                  (LOCAL, {**ENV, "XDG_CURRENT_DESKTOP": ""}, 1000)]:
            self.assertFalse(session_matches(session, env, uid))

    def test_autostart_is_once_per_login_even_after_exit_or_crash(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder) / "runtime"
            first = prepare_launch("autostart", LOCAL, ENV, runtime)
            self.assertTrue(first["launch"])
            self.assertIn("--fullscreen", first["command"])
            self.assertFalse(prepare_launch("autostart", LOCAL, ENV, runtime)["launch"])
            self.assertTrue(prepare_launch("autostart", {**LOCAL, "Id": "c3"}, ENV, runtime)["launch"])

    def test_shortcut_reopens_after_exit_and_rdp_uses_keyboard_only(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder) / "runtime"
            prepare_launch("autostart", LOCAL, ENV, runtime)
            self.assertTrue(prepare_launch("open", LOCAL, ENV, runtime)["launch"])
            rdp = prepare_launch("open", None, {**ENV, "DISPLAY": ":10"}, runtime)
            self.assertIn("--keyboard-only", rdp["command"])

    def test_skipped_sessions_do_not_create_markers(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder) / "runtime"
            self.assertFalse(prepare_launch("autostart", None, ENV, runtime)["launch"])
            self.assertFalse(prepare_launch("open", None, {}, runtime)["launch"])
            self.assertFalse(runtime.exists())


class StartupInstallerTests(unittest.TestCase):
    def test_desktop_icon_is_marked_trusted_for_each_desktop_and_failure_is_harmless(self):
        import subprocess
        real = subprocess.run
        for gio_works in (True, False):
            marks = []

            def run(argv, **options):
                if argv[0] == "gio":
                    marks.append(argv[5])
                    return subprocess.CompletedProcess(argv, 0 if gio_works else 1)
                return real(argv, **options)
            with tempfile.TemporaryDirectory() as folder, \
                    unittest.mock.patch("game_room.install_startup.subprocess.run", side_effect=run):
                home = Path(folder)
                result = installer.install(home, home / "Desktop", COMMAND, trust=True, units=False)
            self.assertEqual(marks, ["metadata::xfce-exe-checksum", "metadata::trusted"])
            self.assertEqual("desktop_trusted_checksum" in result, gio_works)

    def test_install_disable_remove_preserves_desktop_escape_and_shortcut(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            desktop = home / "Desktop"
            result = installer.install(home, desktop, COMMAND, trust=False, units=False)
            entries = installer.paths(home, desktop)
            self.assertIn("--autostart", entries["autostart"].read_text())
            self.assertIn("--open", entries["desktop"].read_text())
            self.assertTrue(entries["desktop"].stat().st_mode & 0o100)
            before = entries["desktop"].read_bytes()
            installer.disable_or_remove(home, units=False)
            self.assertIn("Hidden=true", entries["autostart"].read_text())
            self.assertEqual(entries["desktop"].read_bytes(), before)
            self.assertTrue(entries["applications"].is_file())
            # Reapplying deliberately enables next-login startup again.
            installer.install(home, desktop, COMMAND, trust=False, units=False)
            self.assertIn("Hidden=false", entries["autostart"].read_text())
            installer.disable_or_remove(home, remove=True, units=False)
            self.assertTrue(all(not p.exists() for p in entries.values()))

    def test_existing_user_entry_is_preserved_before_any_startup_write(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            desktop = home / "Desktop"
            desktop.mkdir()
            entry = desktop / "Game room.desktop"
            entry.write_text("user-owned existing shortcut")
            with self.assertRaisesRegex(RuntimeError, "differs"):
                installer.install(home, desktop, COMMAND, trust=False, units=False)
            self.assertEqual(entry.read_text(), "user-owned existing shortcut")
            self.assertFalse((home / ".config/autostart/game-room.desktop").exists())

    def test_modified_managed_file_is_preserved_on_removal(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            installer.install(home, home / "Desktop", COMMAND, trust=False, units=False)
            entries = installer.paths(home, home / "Desktop")
            entries["desktop"].write_text("user changed this")
            with self.assertRaisesRegex(RuntimeError, "differs"):
                installer.disable_or_remove(home, remove=True, units=False)
            self.assertTrue(entries["autostart"].exists())
            self.assertEqual(entries["desktop"].read_text(), "user changed this")

    def test_generated_command_rejects_desktop_field_injection(self):
        with self.assertRaises(ValueError):
            installer.desktop_text(["/tmp/project%f/game-room"])

    def test_entries_call_the_game_room_command_wherever_it_is_installed(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            installer.install(home, home / "Desktop", COMMAND, trust=False, units=False)
            entries = installer.paths(home, home / "Desktop")
            self.assertIn("Exec=/opt/venv/bin/python3 -m game_room startup --autostart",
                          entries["autostart"].read_text())
            self.assertIn("Exec=/opt/venv/bin/python3 -m game_room auto-sleep", entries["auto-sleep"].read_text())
            self.assertIn("ExecStart=/opt/venv/bin/python3 -m game_room cloud-backup --with-local-copy",
                          entries["backup-service"].read_text())
            self.assertNotIn(str(Path.home()), "".join(p.read_text() for p in entries.values()))

    def test_older_game_room_entries_are_kept_aside_and_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            entries = installer.paths(home, home / "Desktop")
            older = entries["auto-sleep"]
            older.parent.mkdir(parents=True)
            older.write_text("[Desktop Entry]\nExec=env PYTHONPATH=/srv/game-room /usr/bin/python3 -m game_room.auto_sleep\n")
            result = installer.install(home, home / "Desktop", COMMAND, trust=False, units=False)
            self.assertEqual(result["replaced"], [str(older)])
            self.assertIn("game_room.auto_sleep", older.with_name(older.name + ".before-package").read_text())
            self.assertIn("-m game_room auto-sleep", older.read_text())

    def test_disabling_an_install_from_before_the_package_still_works(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            installer.install(home, home / "Desktop", COMMAND, trust=False, units=False)
            manifest = json.loads((home / installer.MANIFEST).read_text())
            del manifest["command"]
            manifest["root"] = "/srv/game-room"
            (home / installer.MANIFEST).write_text(json.dumps(manifest))
            installer.disable_or_remove(home, units=False)
            self.assertIn("/srv/game-room/tools/game-room startup --autostart",
                          installer.paths(home, home / "Desktop")["autostart"].read_text())


class CommandTests(unittest.TestCase):
    def test_checkout_uses_its_launcher_and_an_install_uses_its_python(self):
        self.assertEqual(cli.command("local-game", "apotris")[1:], ["local-game", "apotris"])
        with unittest.mock.patch.object(cli, "CHECKOUT_LAUNCHER", Path("/nonexistent/game-room")):
            self.assertEqual(cli.command("doctor")[1:], ["-m", "game_room", "doctor"])

    def test_every_helper_module_has_a_main(self):
        import importlib
        for name, (module, _) in cli.HELPERS.items():
            if name in ("play", "steam-idle", "doctor"):
                continue  # GTK and Xlib modules; checked by their own tests.
            self.assertTrue(callable(getattr(importlib.import_module(module), "main", None)), name)
