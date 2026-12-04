import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from game_room import resume, settings, steam_remote, stream_health


class StreamRecoveryTests(unittest.TestCase):
    def setUp(self):
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        (Path(config.name) / "steam-games.json").write_text(json.dumps({"version": 1, "games": [
            {"appid": "100", "title": "Forest Walk", "install_directory": "Forest Walk",
             "windows_executable": "Forest Walk.exe"}]}))
        patcher = patch.object(settings, "CONFIG", Path(config.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reconnect_checks_actual_process_start_and_boot(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(resume, 'path', return_value=Path(directory) / 'ticket.json'):
            viewer_game = subprocess.Popen(['Forest Walk.exe', '20'], executable='/usr/bin/sleep',
                                           env=dict(os.environ, SteamAppId='100'))
            def probe(config, *command, timeout):
                return subprocess.check_output(command, text=True, timeout=timeout)
            key = 'steam:100'
            try:
                with patch.object(resume.stream_client, 'remote', side_effect=probe):
                    self.assertTrue(resume.remember([key]))
                    self.assertEqual(resume.verified(key), key)
                    ticket = json.loads(resume.path().read_text())
                    self.assertEqual(ticket[1], viewer_game.pid)
                    for field in (2, 3):
                        changed = list(ticket)
                        changed[field] = 'different'
                        resume.path().write_text(json.dumps(changed))
                        self.assertIsNone(resume.verified())
                    resume.path().write_text(json.dumps(ticket))
                    viewer_game.terminate()
                    viewer_game.wait(5)
                    self.assertIsNone(resume.verified())
            finally:
                if viewer_game.poll() is None:
                    viewer_game.terminate()
                    viewer_game.wait()

    def test_steam_connect_requires_active_matching_title_and_current_game(self):
        def node(name, children=()):
            item = MagicMock()
            item.name = name
            item.getState.return_value.contains.return_value = True
            item.__iter__.return_value = iter(children)
            return item

        button = node("Connect")
        button.getRoleName.return_value = "push button"
        action = button.queryAction.return_value
        action.nActions = 1
        action.getName.return_value = "click"
        action.doAction.return_value = True

        def try_page(title, live, active=True):
            frame = node("Game details", [node(title), button])
            frame.getState.return_value.contains.return_value = active
            app = node("Steam", [frame])
            app.get_process_id.return_value = 12345
            api = SimpleNamespace(Registry=SimpleNamespace(getDesktop=lambda _: [app]), STATE_SHOWING=1, STATE_ACTIVE=2)
            with patch.dict(sys.modules, pyatspi=api), patch.object(Path, 'resolve', return_value=Path('/usr/bin/steam')):
                return steam_remote.connect_button('100', lambda: live)

        self.assertFalse(try_page("Different game", True))
        self.assertFalse(try_page("Forest Walk", False))
        self.assertFalse(try_page("Forest Walk", True, active=False))
        action.doAction.assert_not_called()
        self.assertTrue(try_page("Forest Walk", True))
        action.doAction.assert_called_once_with(0)

    def test_link_probe_distinguishes_silence_and_repeated_jitter(self):
        with patch.object(stream_health.subprocess, 'Popen', side_effect=OSError):
            probe = stream_health.LinkProbe()
        self.assertFalse(probe.sample(None))
        self.assertFalse(probe.sample(1.12))
        self.assertTrue(probe.sample(45))
        self.assertFalse(probe.sample(1.4))
        self.assertTrue(probe.sample(None))
        self.assertTrue(probe.sample(70))

    def test_new_warnings_rotate_and_expire(self):
        q = stream_health.Quality()
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'client.log'
            drop = 'Network dropped audio data'
            p.write_text((drop + '\n') * 5)
            log = stream_health.Tail(p)
            self.assertFalse(q.record(log.read(), 0))
            with p.open('a') as f:
                f.write(drop)
            self.assertFalse(q.record(log.read(), 1))
            with p.open('a') as f:
                f.write('\n')
            self.assertFalse(q.record(log.read(), 2))
            p.rename(p.with_suffix('.old'))
            p.write_text(drop + '\n')
            self.assertTrue(q.record(log.read(), 3))
            self.assertFalse(q.record(log.read(), 20))
            self.assertEqual(q.total, 2)


class HealthTickTests(unittest.TestCase):
    def test_tick_failure_hides_overlay_and_keeps_the_timeout(self):
        hide, stop = Mock(), Mock()
        update = Mock(side_effect=RuntimeError('X connection hiccup'))
        self.assertTrue(stream_health.guarded_tick(lambda: True, update, hide, stop))
        hide.assert_called_once()
        stop.assert_not_called()
        hide.side_effect = RuntimeError('window gone')
        self.assertTrue(stream_health.guarded_tick(lambda: True, update, hide, stop))

    def test_parent_death_still_ends_the_overlay(self):
        update, stop = Mock(), Mock()
        self.assertFalse(stream_health.guarded_tick(lambda: False, update, Mock(), stop))
        stop.assert_called_once()
        update.assert_not_called()

    def test_unreadable_liveness_is_retried_rather_than_dropping_the_timeout(self):
        update = Mock()
        alive = Mock(side_effect=PermissionError)
        self.assertTrue(stream_health.guarded_tick(alive, update, Mock(), Mock()))
        update.assert_called_once()
