import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from game_room import steam_remote

APPID = "990000017"  # Not a real game; only this test's stand-in process carries it.


def run_script(script, *args):
    return subprocess.run([sys.executable, "-I", "-c", script, *args], capture_output=True,
                          text=True, timeout=30, check=True).stdout.strip()


def stamp(epoch):
    return time.strftime("[%Y-%m-%d %H:%M:%S]", time.localtime(epoch))


class HostPadScriptTests(unittest.TestCase):
    """Run the streaming PC scripts here against a stand-in game process and log."""

    def setUp(self):
        self.game = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                     env=dict(os.environ, SteamAppId=APPID))
        self.addCleanup(self.game.wait)
        self.addCleanup(self.game.kill)
        self.launched = time.time()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name) / "controller.txt"

    def check(self, lines, window="60"):
        self.log.write_text("".join(line + "\n" for line in lines))
        return run_script(steam_remote.PADS_DROPPED, APPID, window, str(self.log))

    def test_zombie_drop_soon_after_launch_is_reported(self):
        self.assertEqual(self.check([
            f"{stamp(self.launched)} Remote Device Found",
            f"{stamp(self.launched + 1)} Disconnecting zombie controller 0",
            f"{stamp(self.launched + 1)} SetLocalControllerConnectionState for 0 to disconnected"]), "dropped")

    def test_old_drops_and_other_disconnects_are_ignored(self):
        self.assertEqual(self.check([
            f"{stamp(self.launched - 3600)} Disconnecting zombie controller 0",
            f"{stamp(self.launched + 1)} Scheduled disconnect of controller 1"]), "ok")

    def test_drops_after_the_window_are_ignored(self):
        self.assertEqual(self.check([f"{stamp(self.launched + 30)} Disconnecting zombie controller 1"],
                                    window="10"), "ok")

    def test_no_game_or_no_log_never_reports_a_drop(self):
        self.assertEqual(run_script(steam_remote.PADS_DROPPED, "990000018", "60", str(self.log)), "none")
        self.assertEqual(run_script(steam_remote.PADS_DROPPED, APPID, "60", str(self.log)), "unknown")

    def test_close_reports_gone_when_the_game_is_not_running(self):
        self.assertEqual(run_script(steam_remote.CLOSE_GAME, "990000018", "1"), "gone")


if __name__ == "__main__":
    unittest.main()
