import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from game_room import desktop_pointer as pointer, display_awake, steam_session, stream_client


class PointerTests(unittest.TestCase):
    def pad(self,x=0,y=0):
        return SimpleNamespace(state={},buttons={'select':1,'back':2,'menu':9},axis=lambda code: x if code==0 else y)

    def test_deadzone_click_drag_release_scroll_and_start(self):
        pad=self.pad(.1,-.2);mouse=Mock();motion=pointer.Motion()
        self.assertTrue(motion.step(pad,mouse,.016,0));mouse.move.assert_called_with(0,0)
        pad=self.pad(1,-1);pad.state={(1,1):1,(1,2):1,(3,17):-1}
        self.assertTrue(motion.step(pad,mouse,.016,1));self.assertGreater(mouse.move.call_args.args[0],0)
        self.assertLess(mouse.move.call_args.args[1],0);mouse.wheel.assert_called_once_with(-1)
        pad.state.clear();motion.step(pad,mouse,.016,2)
        mouse.button.assert_any_call(1,False);mouse.button.assert_any_call(3,False)
        pad.state[1,9]=1
        self.assertFalse(motion.step(pad,mouse,.016,3))

    def test_keyboard_or_rdp_context_cannot_open_a_physical_controller(self):
        with patch('game_room.startup.local_session',return_value=None),patch.object(pointer,'Pad') as pad:
            with self.assertRaises(SystemExit):pointer.main()
            pad.assert_not_called()

    def test_held_buttons_are_not_stolen_from_steam_at_mode_entry(self):
        pad=pointer.Pad.__new__(pointer.Pad);pad.grabbed=False;pad.keys=[300];pad.state={(1,300):1};pad.refresh=Mock()
        with patch.object(pointer.fcntl,'ioctl') as ioctl:
            self.assertFalse(pad.lease());ioctl.assert_not_called()

    def test_closing_home_stops_only_its_owned_pointer_helper(self):
        from game_room.home import Home
        helper=Mock();helper.poll.return_value=None
        home=SimpleNamespace(event=Mock(),exit_reason='test',pointer_process=helper,text_keyboard=None,connection_timer=None,
                             cancel_repeat=Mock(),poll_source=None,worker=None)
        with patch('game_room.home.Gtk.main_quit'):
            Home.close(home)
        helper.terminate.assert_called_once()

    def test_mouse_close_releases_a_held_drag_before_closing_x(self):
        mouse=pointer.Mouse.__new__(pointer.Mouse);mouse.held={1,3};mouse.d=10;mouse.t=Mock();mouse.x=Mock()
        mouse.close()
        mouse.t.XTestFakeButtonEvent.assert_any_call(10,1,False,0)
        mouse.t.XTestFakeButtonEvent.assert_any_call(10,3,False,0)
        mouse.x.XCloseDisplay.assert_called_once_with(10)


class DisplayTests(unittest.TestCase):
    def test_rdp_and_unknown_sessions_never_change_display_blanking(self):
        with patch.object(display_awake,'local_session',return_value=None),patch.object(display_awake.subprocess,'run') as run:
            self.assertFalse(display_awake.apply({'DISPLAY':':10','XRDP_SESSION':'1'}));run.assert_not_called()

    def test_local_display_disables_both_blanking_and_dpms(self):
        with patch.object(display_awake,'local_session',return_value={'Seat':'seat0'}),patch.object(display_awake.subprocess,'run') as run:
            self.assertTrue(display_awake.apply({'DISPLAY':':0'}))
        commands=[call.args[0] for call in run.call_args_list]
        self.assertIn(['xset','s','off'],commands);self.assertIn(['xset','-dpms'],commands)


class SteamTests(unittest.TestCase):
    def test_return_only_minimizes_verified_steam_ui_and_keeps_client(self):
        desktop=Mock();steam,other=object(),object();desktop.client_windows.return_value=[steam,other]
        desktop.steam_owned.side_effect=lambda w:w is steam;desktop.visible.return_value=True
        with patch('game_room.steam_idle_tray.SteamWindows',return_value=desktop), \
             patch.object(steam_session.subprocess,'Popen') as spawn:
            steam_session.release_big_picture({'DISPLAY':':95'})
        desktop.iconify.assert_called_once_with(steam);spawn.assert_not_called()
        desktop.connection.close.assert_called_once()

    def test_hidden_big_picture_is_not_an_active_ui_session(self):
        desktop=Mock();desktop.visible.return_value=False
        with patch.object(steam_session,'windows',return_value=[{'id':11,'title':'Steam Big Picture Mode'}]), \
             patch('game_room.steam_idle_tray.SteamWindows',return_value=desktop):
            self.assertEqual(steam_session.steam_windows({'DISPLAY':':95'},visible_only=True),[])


class StreamTests(unittest.TestCase):
    def test_connection_check_is_read_only_and_accepts_sleeping_workspace(self):
        with patch.object(stream_client.settings,'stream_pc',return_value={'ssh_host':'paired'}), \
             patch.object(stream_client,'load_json',return_value={'ssh_config':'/example/config'}), \
             patch.object(stream_client,'remote',return_value='{"workspace_ready":false}') as remote:
            self.assertFalse(stream_client.check_connection()['workspace_ready'])
        self.assertNotIn('start',remote.call_args.args)
        self.assertEqual(remote.call_args.kwargs['timeout'],6)

    def test_broken_display_guard_keeps_stream_alive(self):
        process=Mock();process.poll.side_effect=[None,0];monitor=Mock();monitor.pending_events.side_effect=OSError('display lost')
        with patch.object(stream_client,'remote',return_value=json.dumps({'game_visible':False,'game_running':False})), \
             patch.object(stream_client.time,'sleep'),patch.object(stream_client,'close_owned_window') as close:
            stream_client.watch_stream(process,{'host_script':'fixture'},{'DISPLAY':':95'},monitor_connection=monitor)
        close.assert_not_called()

    def test_mode_event_repairs_refresh_without_restarting_the_stream(self):
        process=Mock();process.poll.side_effect=[None,0];monitor=Mock();monitor.pending_events.side_effect=[1,1,0]
        with patch.object(stream_client,'remote',return_value=json.dumps({'game_visible':False,'game_running':False})), \
             patch.object(stream_client.time,'sleep'),patch.object(stream_client,'ensure_tv_mode') as repair:
            stream_client.watch_stream(process,{'host_script':'fixture'},{'DISPLAY':':95'},monitor_connection=monitor)
        repair.assert_called_once_with({'DISPLAY':':95'})
