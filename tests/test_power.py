import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gi.repository import Gio, GLib
from game_room.power import request_shutdown
from game_room.home import Home
from game_room.adapters import State


class PowerRequestTests(unittest.TestCase):
    def test_native_shutdown_is_asynchronous_and_has_no_force_options(self):
        job = Mock()
        job.communicate_utf8_finish.return_value = (True, None, "")
        job.get_successful.return_value = True
        completed = Mock()
        with patch("game_room.power.Gio.Subprocess.new", return_value=job) as create:
            request_shutdown(completed)
        create.assert_called_once_with(
            ["/usr/bin/xfce4-session-logout", "--halt"],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_PIPE)
        completed.assert_not_called()
        callback = job.communicate_utf8_async.call_args.args[2]
        callback(job, Mock())
        completed.assert_called_once_with(None)

    def test_cancel_or_denial_is_reported_to_the_launcher(self):
        job = Mock()
        job.communicate_utf8_finish.return_value = (True, None, "  Shutdown denied  \n")
        job.get_successful.return_value = False
        completed = Mock()
        with patch("game_room.power.Gio.Subprocess.new", return_value=job):
            request_shutdown(completed)
        job.communicate_utf8_async.call_args.args[2](job, Mock())
        completed.assert_called_once_with("Shutdown denied")

    def test_missing_desktop_helper_reports_an_error(self):
        completed = Mock()
        with patch("game_room.power.Gio.Subprocess.new", side_effect=GLib.Error("Helper unavailable")):
            request_shutdown(completed)
        self.assertIn("Helper unavailable", completed.call_args.args[0])

    def test_communication_error_reports_an_error(self):
        job = Mock()
        job.communicate_utf8_finish.side_effect = GLib.Error("Request failed")
        completed = Mock()
        with patch("game_room.power.Gio.Subprocess.new", return_value=job):
            request_shutdown(completed)
        job.communicate_utf8_async.call_args.args[2](job, Mock())
        self.assertIn("Request failed", completed.call_args.args[0])


class PowerScreenTests(unittest.TestCase):
    def app(self, state=State.IDLE, view="shutdown-confirm"):
        return SimpleNamespace(adapter=SimpleNamespace(state=state), view=view,
                               shutdown_pending=False, page=Mock(), button=Mock(),
                               ready=Mock(), menu=Mock(), message=Mock(), shutdown_confirmed=Mock())

    def test_confirmation_and_default_cancel_do_not_request_shutdown(self):
        app = self.app()
        with patch("game_room.home.request_shutdown") as request:
            Home.confirm_shutdown(app)
        request.assert_not_called()
        self.assertEqual(app.view, "shutdown-confirm")
        self.assertEqual(app.button.call_args_list[0].args, ("Cancel", app.menu))

    def test_shutdown_requires_confirmation_and_an_inactive_game(self):
        for state, view in [(State.IDLE, "menu"), (State.ACTIVE, "shutdown-confirm"),
                            (State.STARTING, "shutdown-confirm")]:
            with self.subTest(state=state, view=view):
                app = self.app(state, view)
                with patch("game_room.home.request_shutdown") as request:
                    Home.shutdown_confirmed(app)
                request.assert_not_called()
                app.page.assert_not_called()

    def test_pending_request_cannot_be_repeated_and_failure_has_a_back_path(self):
        app = self.app()
        with patch("game_room.home.request_shutdown") as request:
            Home.shutdown_confirmed(app)
            Home.shutdown_confirmed(app)
            Home.confirm_shutdown(app)
        request.assert_called_once()
        self.assertTrue(app.shutdown_pending)
        self.assertEqual(app.view, "shutdown-pending")
        request.call_args.args[0]("Shutdown was canceled")
        self.assertFalse(app.shutdown_pending)
        app.message.assert_called_once_with("Couldn’t shut down", "Shutdown was canceled", app.menu)


if __name__ == "__main__":
    unittest.main()
