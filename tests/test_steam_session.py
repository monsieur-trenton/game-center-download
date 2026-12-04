import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from game_room import steam_session


def fake_clock():
    clock = [0.0]
    return clock, (patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]),
                   patch.object(steam_session.time, "sleep", side_effect=lambda d: clock.__setitem__(0, clock[0] + d)))


class BigPictureStartTests(unittest.TestCase):
    def test_running_client_handoff_returns_without_waiting(self):
        with patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 0)) as spawn, \
                patch.object(steam_session, "steam_running") as running:
            self.assertTrue(steam_session.open_big_picture({}))
        running.assert_not_called()
        self.assertEqual(spawn.call_args.args[0], ["steam", "steam://open/bigpicture"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        self.assertIs(spawn.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_cold_start_launcher_stays_in_foreground_until_client_is_up(self):
        clock, (monotonic, sleep) = fake_clock()
        launcher = SimpleNamespace(poll=lambda: None)  # Debian's launcher became Steam itself.
        with patch.object(steam_session.subprocess, "Popen", return_value=launcher), \
                patch.object(steam_session, "steam_running", side_effect=lambda: clock[0] >= 5), \
                patch.object(steam_session, "steam_windows", side_effect=lambda env: [{}] if clock[0] >= 12 else []), \
                monotonic, sleep:
            self.assertTrue(steam_session.open_big_picture({}))
        self.assertEqual(clock[0], 12)

    def test_cold_start_timeout_is_reported_not_raised(self):
        clock, (monotonic, sleep) = fake_clock()
        with patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: None)), \
                patch.object(steam_session, "steam_running", return_value=False), monotonic, sleep:
            self.assertFalse(steam_session.open_big_picture({}))
        self.assertGreaterEqual(clock[0], steam_session.STEAM_START_SECONDS)
        self.assertLess(clock[0], steam_session.STEAM_START_SECONDS + 2)

    def test_launcher_failure_still_raises_for_the_caller_message(self):
        with patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 3)):
            with self.assertRaises(subprocess.CalledProcessError):
                steam_session.open_big_picture({})

    def test_stream_returns_distinct_code_when_steam_never_starts(self):
        with patch("game_room.steam_remote.status", return_value="available"), \
                patch("game_room.steam_remote.installed", return_value=True), \
                patch.object(steam_session, "open_big_picture", return_value=False), \
                patch.object(steam_session.subprocess, "Popen") as spawn, \
                patch("sys.stderr"):
            code = steam_session.run("7", streaming=True)
        self.assertEqual(code, steam_session.STEAM_NOT_READY)
        self.assertNotIn(code, (0, 20, 21, 22, 23))
        spawn.assert_not_called()  # No game-page navigation before Steam is up.


class PrestartTests(unittest.TestCase):
    def test_prestart_is_silent_detached_and_skipped_when_running(self):
        spawn = Mock()
        with patch.object(steam_session, "steam_running", return_value=True):
            self.assertFalse(steam_session.prestart_silently({}, spawn))
        spawn.assert_not_called()
        with patch.object(steam_session, "steam_running", return_value=False):
            self.assertTrue(steam_session.prestart_silently({"DISPLAY": ":0"}, spawn))
        self.assertEqual(spawn.call_args.args[0], ["steam", "-silent"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])

    def test_prestart_never_starts_steam_inside_rdp_or_when_missing(self):
        spawn = Mock(side_effect=FileNotFoundError("steam"))
        with patch.object(steam_session, "steam_running", return_value=False):
            self.assertFalse(steam_session.prestart_silently({"XRDP_SESSION": "1"}, spawn))
            spawn.assert_not_called()
            self.assertFalse(steam_session.prestart_silently({}, spawn))

    def test_steam_running_uses_live_pid_file_and_ignores_reused_pids(self):
        with tempfile.TemporaryDirectory() as folder:
            home, proc = Path(folder) / "home", Path(folder) / "proc"
            (home / ".steam").mkdir(parents=True)
            (proc / "77").mkdir(parents=True)
            (home / ".steam/steam.pid").write_text("77\n")
            (proc / "77/comm").write_text("bash\n")
            self.assertFalse(steam_session.steam_running(home, proc))
            (proc / "77/comm").write_text("steam\n")
            self.assertTrue(steam_session.steam_running(home, proc))
            (home / ".steam/steam.pid").write_text("garbage")
            self.assertFalse(steam_session.steam_running(home, proc))


class StreamModeGuardTests(unittest.TestCase):
    def test_guard_arms_once_and_repairs_mode_resets_for_the_whole_stream(self):
        connection = Mock()
        events = iter([0, 1, 0, 0])
        connection.pending_events.side_effect = lambda: next(events)
        connection.fileno.return_value = 99
        with patch.object(steam_session, "ensure_tv_mode") as repair, \
                patch.object(steam_session, "open_mode_monitor", return_value=connection) as opener, \
                patch("game_room.retro_display.select.select", return_value=([], [], [])), \
                patch.object(steam_session, "marked_processes", return_value={321}):
            guard = steam_session.ModeGuard({"DISPLAY": ":0"})
            watch = steam_session.ExitWatch()
            for _ in range(3):
                steam_session.observe_viewer({"DISPLAY": ":0"}, watch, guard=guard)
            guard.close()
        opener.assert_called_once_with({"DISPLAY": ":0"}, repair=False)
        # One modeset when the viewer appears, then one per later RandR reset.
        self.assertEqual(repair.call_count, 2)
        connection.close.assert_called_once()

    def test_monitor_failure_never_ends_the_stream(self):
        connection = Mock()
        connection.pending_events.side_effect = OSError("display lost")
        with patch.object(steam_session, "ensure_tv_mode"), \
                patch.object(steam_session, "open_mode_monitor", return_value=connection), \
                patch.object(steam_session, "marked_processes", return_value={321}):
            guard = steam_session.ModeGuard({})
            watch = steam_session.ExitWatch()
            self.assertEqual(steam_session.observe_viewer({}, watch, guard=guard), (True, False))
            self.assertEqual(steam_session.observe_viewer({}, watch, guard=guard), (True, False))
            guard.close()
        connection.close.assert_called_once()

    def test_run_closes_the_guard_on_every_return(self):
        with patch.object(steam_session, "session", return_value=20), \
                patch.object(steam_session.ModeGuard, "close") as close:
            self.assertEqual(steam_session.run("7", streaming=True), 20)
        close.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class FakeDesktop:
    """Stands in for SteamWindows: window ids, which are Steam's, and focus."""
    def __init__(self, windows, steam, active, pids):
        self.windows, self.steam, self.focus, self.pids = windows, steam, active, pids
        self.iconified, self.activated = [], []
        self.connection = Mock()

    def active(self):
        return self.focus

    def steam_owned(self, window):
        return window in self.steam

    def visible(self, window):
        return window not in self.iconified

    def client_windows(self):
        return list(self.windows)

    def pid(self, window):
        return self.pids.get(window)

    def iconify(self, window):
        self.iconified.append(window)

    def activate(self, window):
        self.activated.append(window)
        self.focus = window


class StreamFocusTests(unittest.TestCase):
    """The Mac's Big Picture opened by the Home button must not keep a live stream hidden."""
    def make(self, active="overlay"):
        clock = [0.0]
        desktop = FakeDesktop(windows=["bigpicture", "overlay", "viewer", "home"],
                              steam={"bigpicture", "overlay"}, active=active,
                              pids={"bigpicture": 10, "overlay": 10, "viewer": 500, "home": 20})
        focus = steam_session.StreamFocus({"DISPLAY": ":0"}, grace=20, clock=lambda: clock[0], desktop=desktop)
        return clock, desktop, focus

    def test_big_picture_holding_the_stream_is_minimised_after_the_grace(self):
        clock, desktop, focus = self.make()
        with patch("game_room.lifecycle.process_family", return_value={500}):
            self.assertFalse(focus.poll({500}))
            clock[0] = 19
            self.assertFalse(focus.poll({500}))  # A short visit to the Steam menu is left alone.
            clock[0] = 21
            self.assertTrue(focus.poll({500}))
        self.assertEqual(sorted(desktop.iconified), ["bigpicture", "overlay"])  # Untitled overlay too.
        self.assertEqual(desktop.activated, ["viewer"])

    def test_viewer_or_game_room_focus_resets_the_timer(self):
        clock, desktop, focus = self.make()
        focus.poll({500})
        clock[0] = 15
        desktop.focus = "viewer"
        focus.poll({500})
        desktop.focus = "overlay"
        clock[0] = 30
        self.assertFalse(focus.poll({500}))  # Only 0 s on Big Picture since it came back.
        self.assertEqual(desktop.activated, [])

    def test_nothing_happens_without_a_live_viewer_or_its_window(self):
        clock, desktop, focus = self.make()
        focus.poll(set())
        clock[0] = 100
        self.assertFalse(focus.poll(set()))
        with patch("game_room.lifecycle.process_family", return_value={999}):
            focus.poll({999})
            clock[0] = 200
            self.assertFalse(focus.poll({999}))
        self.assertEqual((desktop.iconified, desktop.activated), ([], []))

    def test_x_errors_never_reach_the_stream_loop(self):
        desktop = Mock()
        desktop.active.side_effect = RuntimeError("display closed")
        focus = steam_session.StreamFocus({"DISPLAY": ":0"}, desktop=desktop)
        self.assertFalse(focus.poll({500}))
        self.assertIsNone(focus.desktop)

    def test_release_matches_untitled_steam_windows_not_only_titles(self):
        desktop = FakeDesktop(windows=["bigpicture", "overlay", "home"], steam={"bigpicture", "overlay"},
                              active="overlay", pids={})
        with patch("game_room.steam_idle_tray.SteamWindows", return_value=desktop):
            steam_session.release_big_picture({"DISPLAY": ":0"})
        self.assertEqual(sorted(desktop.iconified), ["bigpicture", "overlay"])

    def test_observe_viewer_polls_focus_with_the_viewer_pids(self):
        focus = Mock()
        with patch.object(steam_session, "marked_processes", return_value={500}), \
                patch.object(steam_session, "ensure_tv_mode"):
            steam_session.observe_viewer({"DISPLAY": ":0"}, steam_session.ExitWatch(), focus=focus)
        focus.poll.assert_called_once_with({500})


class PadRestartTests(unittest.TestCase):
    def test_a_drop_at_launch_closes_the_game_once(self):
        clock = [0.0]
        pads = steam_session.PadRestart("7", clock=lambda: clock[0])
        with patch("game_room.steam_remote.pads_dropped", side_effect=["ok", "dropped"]) as dropped, \
                patch("game_room.steam_remote.close_game", return_value="closed") as close, patch("sys.stderr"):
            self.assertFalse(pads.check())
            clock[0] = 2
            self.assertFalse(pads.check())  # Checks are spaced, not run every tick.
            clock[0] = 5
            self.assertTrue(pads.check())
            clock[0] = 20
            self.assertFalse(pads.check())  # One restart per session.
        self.assertEqual(dropped.call_count, 2)
        close.assert_called_once_with("7")

    def test_checks_stop_after_the_launch_window(self):
        clock = [0.0]
        pads = steam_session.PadRestart("7", clock=lambda: clock[0])
        with patch("game_room.steam_remote.pads_dropped", return_value="ok") as dropped:
            while clock[0] <= steam_session.PAD_WINDOW + 30:
                pads.check()
                clock[0] += 1
        self.assertEqual(dropped.call_count, steam_session.PAD_WINDOW // steam_session.PAD_INTERVAL + 1)
        self.assertTrue(pads.done)

    def test_failures_never_close_or_claim_a_restart(self):
        pads = steam_session.PadRestart("7", clock=lambda: 0)
        with patch("game_room.steam_remote.pads_dropped", side_effect=RuntimeError("ssh")), \
                patch("game_room.steam_remote.close_game") as close:
            self.assertFalse(pads.check())
        close.assert_not_called()
        for reply in ("still-running", "no-window", RuntimeError("ssh")):
            pads = steam_session.PadRestart("7", clock=lambda: 0)
            with patch("game_room.steam_remote.pads_dropped", return_value="dropped"), \
                    patch("game_room.steam_remote.close_game", side_effect=[reply]), patch("sys.stderr"):
                self.assertFalse(pads.check())
            self.assertTrue(pads.done)

    def test_stream_reopens_the_game_page_after_a_pad_drop_restart(self):
        clock, (monotonic, sleep) = fake_clock()
        closed = []
        # The stream viewer runs until the closed game's stream ends, then again
        # after Play is pressed on the reopened page; the second game exits at 90.
        def viewer_alive():
            if closed:
                return closed[0] + 2 > clock[0] >= 2 or 50 <= clock[0] < 92
            return clock[0] >= 2
        def running(appid):
            if closed:
                return closed[0] > clock[0] >= 3 or 52 <= clock[0] < 90
            return clock[0] >= 3
        def close(appid):
            closed.append(clock[0])
            return "closed"
        launches = []
        def popen(argv, **kwargs):
            launches.append((clock[0], argv))
            return SimpleNamespace(poll=lambda: 0)
        guard = Mock()
        with patch("game_room.steam_remote.status", return_value="available"), \
                patch("game_room.steam_remote.installed", return_value=True), \
                patch("game_room.steam_remote.game_running", side_effect=running), \
                patch("game_room.steam_remote.pads_dropped", return_value="dropped") as dropped, \
                patch("game_room.steam_remote.close_game", side_effect=close), \
                patch.object(steam_session, "open_big_picture", return_value=True), \
                patch.object(steam_session.subprocess, "Popen", side_effect=popen), \
                patch.object(steam_session, "marked_processes", side_effect=lambda *a, **kw: {9} if viewer_alive() else set()), \
                patch.object(steam_session, "steam_windows", return_value=[{"id": 1}]), \
                patch.object(steam_session, "ensure_tv_mode"), \
                patch.object(steam_session, "release_big_picture") as release, \
                patch("sys.stderr"), monotonic, sleep:
            code = steam_session.session({"DISPLAY": ":0"}, guard, "7", True, False, None)
        self.assertEqual(code, 0)
        self.assertEqual(len(closed), 1)
        dropped.assert_called_once_with("7")
        page = ["steam", "steam://nav/games/details/7"]
        self.assertEqual([argv for _, argv in launches], [page, page])
        self.assertGreater(launches[1][0], closed[0])
        release.assert_called_once()  # Only when the second game exits, not during the restart.
