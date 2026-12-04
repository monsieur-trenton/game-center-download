import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Xlib import X, Xutil
from game_room.steam_idle_tray import (
    IDLE_SECONDS, IdleTimer, SteamWindows, remote_play_active, running_games, steam_process)


class IdlePolicyTests(unittest.TestCase):
    def test_twenty_minutes_of_steam_inactivity_including_other_desktop_work(self):
        timer = IdleTimer(0)
        self.assertEqual(IDLE_SECONDS, 1200)
        self.assertFalse(timer.update(0, (10,)))
        self.assertFalse(timer.update(1199, (10,)))
        self.assertTrue(timer.update(1200, (10,)))
        self.assertFalse(timer.update(1201, (10,)))

    def test_steam_keyboard_mouse_or_controller_activity_restarts_the_wait(self):
        timer = IdleTimer(0)
        timer.update(0, (10,), focused=True)
        self.assertFalse(timer.update(1190, (10,), focused=True, steam_input=True))
        self.assertFalse(timer.update(1200, (10,), focused=True))
        self.assertTrue(timer.update(2390, (10,), focused=True))

    def test_active_game_stream_and_unknown_activity_never_minimize(self):
        for busy in (True, None):
            with self.subTest(busy=busy):
                timer = IdleTimer(0)
                timer.update(0, (10,))
                self.assertFalse(timer.update(9000, (10,), busy=busy))
                self.assertFalse(timer.update(9001, (10,)))
                self.assertTrue(timer.update(10200, (10,)))

    def test_reopening_from_tray_and_returning_focus_get_a_full_wait(self):
        timer = IdleTimer(0)
        timer.update(0, ())
        self.assertFalse(timer.update(9000, (10,)))
        self.assertFalse(timer.update(10199, (10,)))
        self.assertFalse(timer.update(10200, (10,), focused=True))
        self.assertTrue(timer.update(11400, (10,), focused=True))

    def test_no_visible_steam_window_never_performs_an_action(self):
        self.assertFalse(IdleTimer(0).update(99999, ()))


class BusyDetectionTests(unittest.TestCase):
    def test_numeric_steam_app_ids_protect_games_but_zero_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / '123'
            proc.mkdir()
            (proc / 'environ').write_bytes(b'SteamAppId=0\0UNRELATED=value\0')
            self.assertFalse(running_games(root))
            (proc / 'environ').write_bytes(b'SteamGameId=123456\0')
            self.assertTrue(running_games(root))

    def test_unreadable_steam_process_treats_activity_as_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / '123'
            proc.mkdir()
            (proc / 'cgroup').write_text('app-flatpak-com.valvesoftware.Steam.scope')
            with patch.object(Path, 'read_bytes', side_effect=PermissionError):
                self.assertIsNone(running_games(root))

    def test_control_connection_alone_is_not_a_stream_but_viewer_and_recent_log_are(self):
        with tempfile.TemporaryDirectory() as folder:
            home, proc = Path(folder) / 'home', Path(folder) / 'proc'
            proc.mkdir()
            with patch.object(subprocess, 'run', side_effect=AssertionError('no ss probe')):
                self.assertFalse(remote_play_active(home, proc))
            (proc / '42').mkdir()
            (proc / '42' / 'comm').write_text('steam\n')
            (proc / 'self').mkdir()
            self.assertFalse(remote_play_active(home, proc))
            (proc / '43').mkdir()
            (proc / '43' / 'comm').write_text('streaming_clien\n')
            self.assertTrue(remote_play_active(home, proc))
            self.assertFalse(remote_play_active(home, proc, uid=os.getuid() + 1))
            (proc / '43' / 'comm').unlink()
            log = home / '.local/share/Steam/logs/streaming_log.txt'
            log.parent.mkdir(parents=True)
            log.touch()
            os.utime(log, (990, 990))
            self.assertTrue(remote_play_active(home, proc, wall_time=lambda: 1000))
            self.assertFalse(remote_play_active(home, proc, wall_time=lambda: 1111))
            with patch.object(Path, 'stat', side_effect=PermissionError):
                self.assertIsNone(remote_play_active(home, proc, wall_time=lambda: 1000))

    def test_matching_window_title_cannot_substitute_for_a_real_steam_process(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / '123'
            proc.mkdir()
            (proc / 'exe').symlink_to('/fake/python3')
            self.assertFalse(steam_process(123, root))
            (proc / 'exe').unlink()
            (proc / 'exe').symlink_to('/fake/steamwebhelper')
            self.assertTrue(steam_process(123, root))


class WindowActionTests(unittest.TestCase):
    def desktop(self):
        desktop = object.__new__(SteamWindows)
        desktop.X = X
        desktop.root = Mock()
        desktop.connection = Mock()
        desktop.marker, desktop.skip = 10, 11
        desktop.atom = lambda name: name
        desktop.owned = Mock(return_value=True)
        desktop.visible = Mock(return_value=True)
        desktop.states = Mock(return_value=set())
        return desktop

    def test_minimize_uses_window_state_requests_never_close_or_exit(self):
        desktop, window = self.desktop(), Mock()
        with patch('Xlib.protocol.event.ClientMessage', side_effect=lambda **kw: kw):
            self.assertTrue(desktop.minimize(window, tray=True))
        messages = [call.args[0] for call in desktop.root.send_event.call_args_list]
        self.assertEqual([message['client_type'] for message in messages],
                         ['_NET_WM_STATE', 'WM_CHANGE_STATE'])
        self.assertEqual(messages[1]['data'][1][0], Xutil.IconicState)
        self.assertNotIn('WM_DELETE_WINDOW', str(messages))
        window.change_property.assert_called_once()

    def test_ordinary_minimization_is_recoverable_when_no_tray_is_available(self):
        desktop, window = self.desktop(), Mock()
        with patch('Xlib.protocol.event.ClientMessage', side_effect=lambda **kw: kw):
            self.assertTrue(desktop.minimize(window, tray=False))
        messages = [call.args[0] for call in desktop.root.send_event.call_args_list]
        self.assertEqual([message['client_type'] for message in messages], ['WM_CHANGE_STATE'])

    def test_foreign_or_invisible_windows_are_untouched(self):
        for owned, visible in [(False, True), (True, False)]:
            desktop, window = self.desktop(), Mock()
            desktop.owned.return_value = owned
            desktop.visible.return_value = visible
            self.assertFalse(desktop.minimize(window, tray=True))
            desktop.root.send_event.assert_not_called()
            window.change_property.assert_not_called()

    def test_tray_reopen_or_service_stop_restores_the_normal_taskbar_state(self):
        for visible, stopping in [(True, False), (False, True)]:
            desktop, window = self.desktop(), Mock()
            desktop.visible.return_value = visible
            window.get_full_property.return_value = SimpleNamespace(value=[1])
            with patch('Xlib.protocol.event.ClientMessage', side_effect=lambda **kw: kw):
                desktop.restore_taskbar([window], stopping=stopping)
            message = desktop.root.send_event.call_args.args[0]
            self.assertEqual(message['data'][1][0], 0)
            window.delete_property.assert_called_once_with(desktop.marker)


if __name__ == '__main__':
    unittest.main()
