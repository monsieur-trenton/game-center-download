import json
import os
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from game_room.lifecycle import ExitWatch, marked_processes, process_environment, close_owned_window
from game_room import steam_session, stream_client, stream_host


class ExitDetectionTests(unittest.TestCase):
    def test_remote_play_survives_probe_gaps_and_reduces_host_queries(self):
        clock = [0]
        checks = []
        def game_running(appid):
            checks.append(clock[0])
            if clock[0] < 185:
                raise RuntimeError("host inventory unavailable")
            return True
        with patch("game_room.steam_remote.status", return_value="available"), \
                patch("game_room.steam_remote.installed", return_value=True), \
                patch("game_room.steam_remote.game_running", side_effect=game_running), \
                patch("game_room.steam_remote.pads_dropped", return_value="ok"), \
                patch.object(steam_session.subprocess, "run"), \
                patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 0)), \
                patch.object(steam_session, "steam_windows", side_effect=subprocess.TimeoutExpired("wmctrl", 4)), \
                patch.object(steam_session, "marked_processes", side_effect=lambda *a, **kw: 1 <= clock[0] < 216), \
                patch.object(steam_session, "ensure_tv_mode") as display, patch.object(steam_session, "release_big_picture"), \
                patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(steam_session.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0]+seconds)):
            self.assertEqual(steam_session.run("7", streaming=True), 0)
        display.assert_called_once()
        self.assertEqual([t for t in checks if 185 <= t < 216], list(range(186, 216, 5)))

    def test_moonlight_unresponsive_close_reaps_only_the_verified_viewer(self):
        clock = [0]
        viewer = Mock()
        viewer.poll.return_value = None
        viewer.wait.side_effect = [subprocess.TimeoutExpired("moonlight", 3), -9]
        def status(*args, **kwargs):
            if 4 <= clock[0] < 7:
                raise RuntimeError("brief network loss")
            return json.dumps(dict(game_visible=clock[0] < 4, game_running=clock[0] < 4))
        with patch.object(stream_client, "remote", side_effect=status), \
                patch("game_room.world_recovery.in_use", return_value=True), \
                patch.object(stream_client, "close_owned_window", return_value=True) as close, \
                patch.object(stream_client.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(stream_client.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0]+seconds)):
            self.assertEqual(stream_client.watch_stream(viewer, {"host_script": "fixture"}, {}, verify_world=True), (True, True))
        close.assert_called_once_with(viewer, {})
        viewer.terminate.assert_called_once()
        viewer.kill.assert_called_once()
        self.assertGreaterEqual(clock[0], 15)

    def test_steam_desktop_window_does_not_keep_closed_big_picture_active(self):
        with patch.object(steam_session, "windows", return_value=[
                {"id": 1, "title": "Steam"}, {"id": 2, "title": "Steam Big Picture Mode"}]):
            self.assertEqual(steam_session.steam_windows({"DISPLAY": ":95"}),
                             [{"id": 2, "title": "Steam Big Picture Mode"}])

    def test_no_exit_before_game_seen_and_transient_gaps_are_ignored(self):
        watch = ExitWatch()
        self.assertFalse(watch.observe(False, 0))
        self.assertFalse(watch.observe(False, 100))
        self.assertFalse(watch.observe(True, 101))
        self.assertFalse(watch.observe(False, 102))
        self.assertFalse(watch.observe(True, 103))
        self.assertFalse(watch.observe(False, 104))
        self.assertFalse(watch.observe(None, 107))
        self.assertFalse(watch.observe(False, 108))
        self.assertTrue(watch.observe(False, 111))

    def test_only_requested_environment_markers_are_exposed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "environ").write_bytes(b"SteamAppId=7\0DISPLAY=:95.0\0UNRELATED=private-fixture\0")
            self.assertEqual(process_environment(path, ("SteamAppId", "DISPLAY")), {"SteamAppId": "7", "DISPLAY": ":95.0"})

    def test_process_filter_uses_game_id_display_and_current_uid(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for pid, appid, display in ((1, "7", ":95.0"), (2, "8", ":95"), (3, "7", ":0")):
                path = root / str(pid); path.mkdir()
                (path / "environ").write_bytes(f"SteamAppId={appid}\0DISPLAY={display}\0".encode())
            self.assertEqual(marked_processes("SteamAppId", "7", ":95", proc=root), {1})

    def test_untitled_windows_are_listed_with_an_empty_title(self):
        listing = ("0x04e00035  0 57667  tv-pc Steam Big Picture Mode\n"
                   "0x04e00041  0 57667  tv-pc\n")
        result = SimpleNamespace(returncode=0, stdout=listing, stderr="")
        with patch("game_room.lifecycle.subprocess.run", return_value=result):
            from game_room.lifecycle import windows
            self.assertEqual(windows({}), [
                {"id": 0x04e00035, "pid": 57667, "title": "Steam Big Picture Mode"},
                {"id": 0x04e00041, "pid": 57667, "title": ""}])

    def test_window_close_does_not_target_another_app_or_display(self):
        process = SimpleNamespace(pid=123, poll=lambda: None)
        with patch("game_room.lifecycle.process_family", return_value={123, 124}), \
                patch("game_room.lifecycle.windows", return_value=[{"pid": 999, "id": 12}]) as windows, \
                patch("game_room.lifecycle.ctypes.CDLL") as library:
            self.assertFalse(close_owned_window(process, {"DISPLAY": ":95"}))
        windows.assert_called_once_with({"DISPLAY": ":95"})
        library.assert_not_called()

    def run_stream(self, statuses, ticks=100):
        clock = [0.0]
        process = Mock()
        process.poll.side_effect = lambda: None if clock[0] < ticks else 0
        def sleep(value):
            clock[0] += value
        query = Mock(side_effect=[json.dumps(s) if isinstance(s, dict) else s for s in statuses])
        with patch.object(stream_client, "remote", query), \
                patch.object(stream_client.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(stream_client.time, "sleep", side_effect=sleep), \
                patch.object(stream_client, "close_owned_window", side_effect=lambda *_: clock.__setitem__(0, ticks) or True) as close:
            stream_client.watch_stream(process, {"host_script": "fixture"}, {"DISPLAY": ":95"})
        return close

    def test_stream_closes_after_visible_game_exits(self):
        statuses = [{"game_visible": False, "game_running": True},  # install helper
                    {"game_visible": True, "game_running": True},
                    {"game_visible": False, "game_running": True},  # JVM still saving
                    {"game_visible": False, "game_running": False}]*1
        statuses += [{"game_visible": False, "game_running": False}]*4
        self.run_stream(statuses).assert_called_once()

    def test_no_game_or_failed_queries_do_not_close_stream(self):
        self.run_stream([{"game_visible": False, "game_running": False}]*20, ticks=10).assert_not_called()
        self.run_stream([RuntimeError("network unavailable")]*20, ticks=10).assert_not_called()

    def test_steam_handoff_process_exit_does_not_finish_game(self):
        clock = [0.0]
        game_states = [set(), {123}, {123}, set(), set(), set(), set(), set(), set(), set()]
        launcher = SimpleNamespace(poll=lambda: 0)
        with patch.object(steam_session.subprocess, "Popen", return_value=launcher), \
                patch.object(steam_session, "marked_processes", side_effect=game_states) as marked, \
                patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(steam_session.time, "sleep", side_effect=lambda value: clock.__setitem__(0, clock[0]+value)):
            self.assertEqual(steam_session.run("7"), 0)
        self.assertGreaterEqual(marked.call_count, 9)

    def test_steam_library_returns_when_its_window_closes(self):
        clock = [0.0]
        with patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 0)) as launch, \
                patch.object(steam_session, "marked_processes", return_value=set()), \
                patch.object(steam_session, "steam_windows", side_effect=[[{}]]+[[]]*8), \
                patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(steam_session.time, "sleep", side_effect=lambda value: clock.__setitem__(0, clock[0]+value)):
            self.assertEqual(steam_session.run(), 0)
        self.assertEqual(launch.call_args.args[0], ["steam", "steam://open/bigpicture"])

    def test_hiding_steam_ui_does_not_finish_an_active_game(self):
        clock = [0.0]
        states = [set()] + [{123}]*12 + [set()]*9
        def markers(key, *args, **kwargs):
            return states.pop(0) if key else set()
        with patch.object(steam_session.subprocess, "Popen", return_value=SimpleNamespace(poll=lambda: 0)), \
                patch.object(steam_session, "marked_processes", side_effect=markers), \
                patch.object(steam_session, "ensure_tv_mode"), \
                patch.object(steam_session, "steam_windows", side_effect=[[{}], [], [], [], [], [], [], [], []]), \
                patch.object(steam_session.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(steam_session.time, "sleep", side_effect=lambda value: clock.__setitem__(0, clock[0]+value)):
            self.assertEqual(steam_session.run(), 0)
        self.assertGreaterEqual(clock[0], 9.5)


if __name__ == "__main__":
    unittest.main()
