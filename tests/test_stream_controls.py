import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from game_room import audio_output, stream_controls

class AudioTests(unittest.TestCase):
    def test_tv_uses_hdmi_even_if_process_inherited_another_sink(self):
        sink={'name':audio_output.HDMI,'description':'TV HDMI'}
        with patch.object(audio_output.subprocess,'check_output',return_value=json.dumps([sink])):
            env=audio_output.tv_output({'DISPLAY':':0.0','PULSE_SINK':'analog'})
        self.assertEqual(env['PULSE_SINK'],audio_output.HDMI)
        self.assertEqual(env['SDL_AUDIO_DEVICE_NAME'],'TV HDMI')

    def test_rdp_audio_is_left_on_its_own_output(self):
        env={'DISPLAY':':10.0','XRDP_SESSION':'1','PULSE_SINK':'rdp'}
        with patch.object(audio_output.subprocess,'check_output') as query:
            self.assertEqual(audio_output.tv_output(env),env)
            query.assert_not_called()

    def test_missing_hdmi_does_not_silently_select_analog(self):
        with patch.object(audio_output.subprocess,'check_output',return_value='[]'):
            with self.assertRaisesRegex(RuntimeError,'HDMI'):audio_output.tv_output({'DISPLAY':':0'})

    def test_optional_hdmi_keeps_the_desktop_audio_route_when_tv_audio_is_unavailable(self):
        env = {'DISPLAY': ':0', 'PULSE_SINK': 'analog'}
        with patch.object(audio_output.subprocess, 'check_output', return_value='[]'):
            self.assertEqual(audio_output.tv_output(env, require_hdmi=False), env)

class MappingRecoveryTests(unittest.TestCase):
    def test_focus_requires_current_viewer_ownership(self):
        from Xlib.error import BadWindow
        focus = stream_controls.Focus.__new__(stream_controls.Focus)
        focus.root, focus.connection = Mock(), Mock()
        focus.active_atom, focus.pid_atom = 1, 2
        focus.root.get_full_property.return_value.value = [17]
        window = focus.connection.create_resource_object.return_value
        window.id = 17
        window.get_full_property.return_value.value = [123]
        with patch.object(stream_controls, "process_family", return_value={123, 124}) as family:
            self.assertEqual(focus.owned_active(123), 17)
            family.assert_not_called()
            window.get_full_property.return_value.value = [124]
            self.assertEqual(focus.owned_active(123), 17)
            window.get_full_property.return_value.value = [999]
            self.assertIsNone(focus.owned_active(123))
            window.get_full_property.side_effect = BadWindow.__new__(BadWindow)
            self.assertIsNone(focus.owned_active(123))

    def test_context_reader_reconnects_after_ssh_ends(self):
        import subprocess
        import sys
        import threading
        import time
        from tempfile import TemporaryFile
        mapper = stream_controls.Mapper.__new__(stream_controls.Mapper)
        mapper.stopping = threading.Event()
        mapper.context, mapper.last_context = None, 0
        spawn = subprocess.Popen
        programs = iter(["pass", 'import time; print(\'{"gameplay":true}\',flush=True); time.sleep(10)'])
        def monitor(*args, **kwargs):
            return spawn([sys.executable, "-c", next(programs)], **kwargs)
        with TemporaryFile() as mapper.log, patch.object(stream_controls.subprocess, "Popen", side_effect=monitor) as calls:
            reader = threading.Thread(target=mapper.read_context, args=(["ssh"],))
            reader.start()
            try:
                end = time.monotonic() + 5
                while mapper.context is None and time.monotonic() < end:
                    time.sleep(.02)
                self.assertEqual(mapper.context, {"gameplay": True})
                self.assertEqual(calls.call_count, 2)
            finally:
                mapper.stopping.set()
                reader.join(4)
            self.assertFalse(reader.is_alive())

    def test_focus_loss_loads_empty_profile_to_release_held_outputs(self):
        obj=stream_controls.Mapper.__new__(stream_controls.Mapper)
        obj.mapped=2;obj.child=Mock();obj.child.poll.return_value=None
        obj.profiles={0:Path('/fixture/inactive.gamecontroller.xml')}
        obj.executable='/fixture/mapper';obj.controller='2';obj.env={};obj.log=Mock()
        with patch.object(stream_controls.subprocess,'run') as command:
            obj.set_mode(0)
        args=command.call_args.args[0]
        self.assertIn('/fixture/inactive.gamecontroller.xml',args)
        self.assertEqual(args[-2:],['--profile-controller','2'])
        self.assertEqual(obj.mapped,0)

    def test_dead_mapper_does_not_spawn_a_new_interactive_instance(self):
        obj=stream_controls.Mapper.__new__(stream_controls.Mapper)
        obj.mapped=2;obj.child=Mock();obj.child.poll.return_value=1
        with patch.object(stream_controls.subprocess,'run') as command:obj.set_mode(0)
        command.assert_not_called()


class ProfileUpdateTests(unittest.TestCase):
    def test_changed_profile_is_rewritten_privately_and_unchanged_is_left_alone(self):
        import os, stat, tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "minecraft.gamecontroller.xml"
            self.assertTrue(stream_controls.write_profile(path, stream_controls.profile_text(2)))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_text("<old profile/>")
            path.chmod(0o644)
            self.assertTrue(stream_controls.write_profile(path, stream_controls.profile_text(2)))
            self.assertEqual(path.read_text(), stream_controls.profile_text(2))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            before = path.stat().st_ino
            self.assertFalse(stream_controls.write_profile(path, stream_controls.profile_text(2)))
            self.assertEqual(path.stat().st_ino, before)
            self.assertEqual([p.name for p in Path(folder).iterdir()], [path.name])

    def test_generated_profiles_keep_the_hand_added_z_binding_after_recovery(self):
        import xml.etree.ElementTree as E
        for mode in (1, 2):
            buttons = E.fromstring(stream_controls.profile_text(mode)).find("sets/set").findall("button")
            indexes = [b.get("index") for b in buttons]
            self.assertEqual(indexes[-2:], ["5", "9"])
            z = buttons[-1]
            self.assertEqual(z.findtext("actionname"), "Z")
            self.assertEqual(z.findtext("slots/slot/code"), "0x5a")
            self.assertEqual(z.findtext("slots/slot/mode"), "keyboard")

    def mapper(self, outcomes):
        obj = stream_controls.Mapper.__new__(stream_controls.Mapper)
        obj.mapped = 1
        obj.child = Mock()
        obj.child.poll.return_value = None
        obj.profiles = {n: Path(f"/fixture/{n}.xml") for n in range(4)}
        obj.executable, obj.controller, obj.env, obj.log = "/fixture/mapper", "2", {}, Mock()
        loaded = []
        def run(argv, **kwargs):
            loaded.append(argv[argv.index("--profile") + 1])
            outcome = outcomes.pop(0)
            if outcome:
                raise outcome
        return obj, loaded, run

    def test_slow_profile_load_is_retried_before_giving_up(self):
        import subprocess
        obj, loaded, run = self.mapper([subprocess.TimeoutExpired("mapper", 4), None])
        with patch.object(stream_controls.subprocess, "run", side_effect=run), \
                patch.object(stream_controls.time, "sleep") as sleep:
            obj.set_mode(2)
        self.assertEqual(obj.mapped, 2)
        self.assertEqual(loaded, ["/fixture/2.xml"] * 2)
        sleep.assert_called_once()

    def test_failed_mode_falls_back_to_recovery_before_reporting_an_error(self):
        import subprocess
        failure = subprocess.CalledProcessError(1, "mapper")
        obj, loaded, run = self.mapper([failure] * 3 + [None] + [failure] * 3 + [None] + [failure] * 3)
        with patch.object(stream_controls.subprocess, "run", side_effect=run), \
                patch.object(stream_controls.time, "sleep"):
            obj.set_mode(2)
            self.assertEqual(obj.mapped, 3)  # Hold Back / Select still returns to Game Room.
            self.assertEqual(loaded[-1], "/fixture/3.xml")
            obj.set_mode(2)
            self.assertEqual(obj.mapped, 3)
            with self.assertRaises(subprocess.CalledProcessError):
                obj.set_mode(2)
        self.assertEqual(loaded.count("/fixture/3.xml"), 2)

    def test_successful_load_resets_the_failure_budget(self):
        import subprocess
        failure = subprocess.CalledProcessError(1, "mapper")
        obj, loaded, run = self.mapper([failure] * 3 + [None, None])
        with patch.object(stream_controls.subprocess, "run", side_effect=run), \
                patch.object(stream_controls.time, "sleep"):
            obj.set_mode(2)
            obj.set_mode(1)
        self.assertEqual((obj.mapped, obj.failures), (1, 0))
