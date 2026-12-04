import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from game_room import exit_guard
from game_room.adapters import LaunchAdapter, State


def state(pid):
    text = Path(f"/proc/{pid}/stat").read_text()
    return text[text.rindex(")") + 2]


class HoldTimerTests(unittest.TestCase):
    def test_fires_once_after_three_seconds_and_rearms_on_release(self):
        hold = exit_guard.HoldTimer()
        self.assertFalse(hold.update(True, 10.0))
        self.assertFalse(hold.update(True, 12.9))
        self.assertTrue(hold.update(True, 13.0))
        self.assertFalse(hold.update(True, 20.0))  # Still held: no second prompt.
        self.assertFalse(hold.update(False, 20.1))
        self.assertFalse(hold.update(True, 21.0))
        self.assertTrue(hold.update(True, 24.0))

    def test_a_brief_press_never_fires(self):
        hold = exit_guard.HoldTimer()
        for t in (0, 1, 2):
            self.assertFalse(hold.update(True, t))
        self.assertFalse(hold.update(False, 2.5))
        self.assertFalse(hold.update(True, 4.0))


class ProcessTreeTests(unittest.TestCase):
    def fake_proc(self, rows):
        root = Path(tempfile.mkdtemp())
        for pid, ppid, comm in rows:
            (root / str(pid)).mkdir()
            (root / str(pid) / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0 -1")
        (root / "self").mkdir()
        return root

    def test_game_is_the_leaf_behind_flatpak_wrappers(self):
        proc = self.fake_proc([(10, 1, "python3"), (11, 10, "flatpak"), (12, 11, "bwrap"), (13, 12, "bwrap"),
                               (14, 13, "pcsx2-qt"), (15, 11, "xdg-dbus-proxy"), (99, 1, "pcsx2-qt")])
        tree = exit_guard.processes(10, proc)
        self.assertEqual(set(tree), {10, 11, 12, 13, 14, 15})  # Never an unrelated process.
        self.assertEqual(exit_guard.game_processes(tree), [14])

    def test_names_with_spaces_and_parentheses_parse(self):
        proc = self.fake_proc([(20, 1, "run-local-game"), (21, 20, "Game (x) 2")])
        self.assertEqual(exit_guard.game_processes(exit_guard.processes(20, proc)), [21])


class RealProcessTests(unittest.TestCase):
    """A shell wrapper around a game stand-in that saves on SIGTERM, like PCSX2."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        game = ("import signal, sys, time, pathlib\n"
                f"p = pathlib.Path({str(self.tmp / 'saved')!r})\n"
                "signal.signal(signal.SIGTERM, lambda *_: (p.write_text('ok'), sys.exit(0)))\n"
                "while True: time.sleep(0.05)\n")
        binary = self.tmp / "fakegame"  # Its own process name, as a real emulator has.
        binary.symlink_to(os.path.realpath(sys.executable))
        self.launcher = subprocess.Popen(["sh", "-c", f'"{binary}" -c "$0"; exit $?', game],
                                         start_new_session=True)
        for _ in range(100):
            if exit_guard.game_processes(exit_guard.processes(self.launcher.pid)):
                break
            time.sleep(0.02)

    def tearDown(self):
        if self.launcher.poll() is None:
            exit_guard.force_quit(self.launcher.pid)
            self.launcher.kill()
        self.launcher.wait(5)

    def test_pause_resume_and_graceful_quit(self):
        game = exit_guard.game_processes(exit_guard.processes(self.launcher.pid))[0]
        exit_guard.pause(self.launcher.pid)
        time.sleep(0.1)
        self.assertEqual(state(game), "T")
        exit_guard.resume(self.launcher.pid)
        time.sleep(0.1)
        self.assertNotEqual(state(game), "T")
        exit_guard.pause(self.launcher.pid)
        self.assertEqual(exit_guard.request_quit(self.launcher.pid), [game])  # Frozen games still close.
        self.assertEqual(self.launcher.wait(5), 0)
        self.assertEqual((self.tmp / "saved").read_text(), "ok")


class AdapterTests(unittest.TestCase):
    def test_requested_quit_is_a_normal_return_even_after_a_signal_exit(self):
        adapter = LaunchAdapter()
        self.assertTrue(adapter.start(["sh", "-c", "exit 143"]))
        adapter.quit_requested = True
        adapter.process.wait(5)
        adapter.check()
        self.assertEqual(adapter.state, State.IDLE)
        self.assertTrue(adapter.confirmed_exit)

    def test_unrequested_failure_still_reports(self):
        adapter = LaunchAdapter()
        adapter.start(["sh", "-c", "exit 3"])
        adapter.process.wait(5)
        adapter.check()
        self.assertEqual(adapter.state, State.FAILED)
        self.assertFalse(adapter.quit_requested)


if __name__ == "__main__":
    unittest.main()
