from pathlib import Path
import tempfile
import unittest
from unittest import mock

from game_room import doctor, settings
import household


class FakeComputer(doctor.Probe):
    """A made-up computer: which commands, libraries, bindings and Flatpaks it has."""
    def __init__(self, env=None, commands=(), libraries=(), bindings=("gi", "cairo", "Xlib", "dbus"),
                 flatpaks=(), answers=None):
        super().__init__(env if env is not None else {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11",
                                                      "XDG_CURRENT_DESKTOP": "XFCE"})
        self.commands, self.libraries, self.bindings = set(commands), set(libraries), set(bindings)
        self.installed, self.answers, self.ran = set(flatpaks), answers or {}, []

    def which(self, name):
        return "/usr/bin/" + name if name in self.commands else None

    def library(self, name):
        return "lib" + name + ".so" if name in self.libraries else None

    def imports(self, module, gtk=False):
        return module in self.bindings

    def run(self, argv, timeout=10):
        self.ran.append(argv)
        return self.answers.get(argv[0], (1, ""))

    def flatpaks(self):
        return self.installed


READY = dict(commands=(*doctor.COMMANDS, "apt-get", "flatpak", "rsync"), libraries=("SDL2-2.0",),
             flatpaks=("org.libretro.RetroArch",))


def by_id(results):
    return {r.id: r for r in results}


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        patch = mock.patch.object(Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_ready_computer_with_no_extras_is_ready_and_extras_are_off(self):
        (self.home / "Games").mkdir()
        with household.configured(stream=False, games_folder=str(self.home / "Games")), \
                mock.patch("game_room.playtime.POLICY_PATH", Path("/nonexistent/playtime.json")):
            results = doctor.collect(FakeComputer(**READY))
        found = by_id(results)
        self.assertEqual(found["startup"].status, "warn")  # Not installed yet: the only thing to do.
        self.assertEqual(found["startup"].fix, "game-room install-startup --apply")
        for extra in ("backup-drive", "cloud-copy", "auto-sleep", "parental-controls", "streaming-pc"):
            self.assertEqual(found[extra].status, "off", extra)
        self.assertEqual({r.status for r in results} - {"ok", "off"}, {"warn"})
        self.assertIn("Retro consoles", found["game-apps"].detail)

    def test_missing_gtk_and_sdl_fail_with_this_distributions_package_names(self):
        computer = FakeComputer(commands=("apt-get",), bindings=("Xlib",))
        with household.configured(stream=False):
            found = by_id(doctor.collect(computer, groups=(doctor.NEEDED,)))
        self.assertEqual(found["python-bindings"].status, "fail")
        self.assertIn("sudo apt install python3-gi gir1.2-gtk-3.0 python3-gi-cairo python3-dbus",
                      found["python-bindings"].fix)
        self.assertEqual(found["controllers"].status, "fail")
        self.assertEqual(found["controllers"].fix, "sudo apt install libsdl2-2.0-0")
        self.assertEqual(doctor.exit_code(list(found.values())), 3)

    def test_wayland_fails_and_unsupported_x11_desktops_only_warn(self):
        wayland = FakeComputer(env={"WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"})
        self.assertEqual(doctor.check_session(wayland).status, "fail")
        x11 = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}
        for current, name in (("ubuntu:GNOME", "GNOME"), ("X-Cinnamon", "Cinnamon"), ("MATE", "MATE"),
                              ("KDE", "KDE Plasma"), ("XFCE", "XFCE")):
            check = doctor.check_session(FakeComputer(env={**x11, "XDG_CURRENT_DESKTOP": current}))
            self.assertEqual((check.status, check.detail), ("ok", f"X11 session on {name}."))
        lxqt = doctor.check_session(FakeComputer(env={**x11, "XDG_CURRENT_DESKTOP": "LXQt"}))
        self.assertEqual(lxqt.status, "warn")
        self.assertIn("Cinnamon", lxqt.detail)
        over_ssh = FakeComputer(env={})
        self.assertIn("SSH", doctor.check_session(over_ssh).detail)

    def test_chosen_extras_that_are_not_working_warn(self):
        drive = self.home / "not-mounted"
        drive.mkdir()
        with household.configured(backup_drive=str(drive), cloud_copy="gdrive:", auto_sleep_minutes=30):
            computer = FakeComputer(commands=("rsync", "rclone", "ssh"))
            with mock.patch("game_room.cloud_backup.remotes", return_value=["other:"]):
                found = by_id(doctor.collect(computer, groups=(doctor.EXTRAS,)))
        self.assertEqual(found["backup-drive"].status, "warn")
        self.assertIn("isn't mounted", found["backup-drive"].detail)
        self.assertEqual(found["cloud-copy"].status, "warn")
        self.assertEqual(found["auto-sleep"].status, "ok")
        self.assertEqual(found["streaming-pc"].status, "warn")
        ssh = next(argv for argv in computer.ran if argv[0] == "ssh")
        self.assertIn("BatchMode=yes", ssh)
        self.assertEqual(ssh[-2:], ["game-pc", "true"])

    def test_someone_elses_game_room_fails(self):
        with household.configured(owner="somebody-else"):
            self.assertEqual(doctor.check_settings(FakeComputer()).status, "fail")

    def test_a_broken_check_is_reported_without_hiding_the_rest(self):
        def broken(probe):
            raise RuntimeError("probe fell over")
        results = doctor.collect(FakeComputer(**READY), groups=((broken, doctor.check_python),))
        self.assertEqual([r.status for r in results], ["warn", "ok"])
        self.assertIn("probe fell over", results[0].detail)

    def test_report_groups_results_and_shows_fixes_only_for_problems(self):
        with household.configured(stream=False):
            text = doctor.report(doctor.collect(FakeComputer(commands=("apt-get",), libraries=("SDL2-2.0",)),
                                                groups=(doctor.NEEDED, doctor.EXTRAS)))
        self.assertTrue(text.startswith("Needed\n"))
        self.assertIn("\nExtras\n", text)
        self.assertIn("fix: sudo apt install wmctrl x11-xserver-utils x11-utils", text)
        self.assertNotIn("Setup", text)


if __name__ == "__main__":
    unittest.main()
