import contextlib
import importlib.util
import io
import json
import os
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import household
from unittest.mock import Mock, patch

from game_room import stream_client as client, stream_host as host


class StreamLaunchTests(unittest.TestCase):
    def setUp(self):
        patch_settings = household.configured()
        patch_settings.start()
        self.addCleanup(patch_settings.stop)

    def test_tv_moonlight_reopens_default_sdl_device_on_hdmi(self):
        sink = {"name": "alsa_output.pci-0000_00_03.0.hdmi-stereo", "description": "TV"}
        with patch.dict(os.environ, {"DISPLAY": ":0.0", "XRDP_SESSION": "", "SDL_AUDIO_DEVICE_NAME": "old TV"}), \
                patch("game_room.audio_output.hdmi_fallback_active", return_value=False), \
                patch("game_room.audio_output.subprocess.check_output", return_value=json.dumps([sink])), \
                client.audio_output(Path("/unused")) as env:
            self.assertEqual(env["PULSE_SINK"], sink["name"])
            self.assertEqual(env["SDL_AUDIODRIVER"], "pulseaudio")
            self.assertNotIn("SDL_AUDIO_DEVICE_NAME", env)

    def test_failed_audio_readiness_reaps_loader_and_closes_log(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"XRDP_SESSION": "1", "DISPLAY": ":10.0"}), \
                patch.object(client.subprocess, "Popen") as spawn, \
                patch.object(client.subprocess, "run", return_value=SimpleNamespace(stdout="")):
            spawn.return_value.poll.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "audio output"):
                with client.audio_output(Path(folder)):
                    self.fail("An unavailable audio channel must not launch a silent client")
            self.assertTrue(spawn.call_args.kwargs["stdout"].closed)

    def test_rdp_audio_is_targeted_and_removed_after_client_exception(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"XRDP_SESSION": "1", "DISPLAY": ":10.0"}), \
                patch.object(client.subprocess, "Popen") as spawn, \
                patch.object(client.subprocess, "run", return_value=SimpleNamespace(stdout="20 game-room-rdp-stream-10 xrdp\n")) as run:
            spawn.return_value.poll.return_value = None
            with self.assertRaisesRegex(RuntimeError, "client failed"):
                with client.audio_output(Path(folder)) as env:
                    self.assertEqual(env["PULSE_SINK"], "game-room-rdp-stream-10")
                    self.assertEqual(env["SDL_AUDIO_DEVICE_NAME"], "Game Room remote audio (RDP 10)")
                    self.assertEqual(env["XRDP_PULSE_SINK_SOCKET"], "xrdp_chansrv_audio_out_socket_10")
                    self.assertNotIn("set-default-sink", str(run.call_args_list))
                    raise RuntimeError("client failed")
            spawn.return_value.terminate.assert_called_once()
            spawn.return_value.wait.assert_called_once()
            self.assertTrue(spawn.call_args.kwargs["stdout"].closed)

    def test_only_known_launchers_can_be_requested(self):
        for value in ("shell", "../minecraft", "minecraft;anything", "", None):
            with self.assertRaises(ValueError):
                client.command(value)
            with self.assertRaises(ValueError):
                host.launch(value)
        self.assertEqual(client.command("minecraft")[-1], "minecraft")

    def test_ssh_remote_arguments_are_shell_quoted(self):
        with patch.object(client.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="ok")) as run:
            client.remote({"ssh_config": "/private/config"}, "python3", "/a path/with $characters", "launch", "minecraft")
        self.assertEqual(run.call_args.args[0][-1], "python3 '/a path/with $characters' launch minecraft")

    def test_failures_do_not_echo_raw_remote_output(self):
        value = SimpleNamespace(returncode=1, stderr="sensitive unexpected diagnostic")
        with patch.object(client.subprocess, "run", return_value=value):
            with self.assertRaises(RuntimeError) as error:
                client.remote({"ssh_config": "/private/config"}, "true")
        self.assertNotIn("sensitive", str(error.exception))

    def test_work_desktop_instances_are_not_reused(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text(json.dumps({"display": ":90", "xauthority": "/private/auth", "pulse_server": "unix:/private/audio"}))
            with patch.object(host, "RUNTIME", runtime), patch.object(host, "run", return_value=SimpleNamespace(stdout="123 com.mojang.Minecraft\n")), \
                    patch.object(host.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(ValueError, "outside"):
                    host.launch("minecraft")
                spawn.assert_not_called()

    def test_known_workspace_instance_is_resumed(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text(json.dumps({"display": ":90", "xauthority": "/private/auth", "pulse_server": "unix:/private/audio"}))
            (runtime / "minecraft.json").write_text('{"pid": 123, "process_start": "known-start"}')
            with patch.object(host, "RUNTIME", runtime), patch.object(host, "run", return_value=SimpleNamespace(stdout="123 com.mojang.Minecraft\n")) as run, \
                    patch.object(host, "process_start", return_value="known-start"):
                self.assertTrue(host.launch("minecraft")["already_running"])
            self.assertEqual(run.call_args.args[0], ["wmctrl", "-x", "-a", "minecraft-launcher"])
            self.assertEqual(run.call_args.kwargs["env"]["DISPLAY"], ":90")

    def test_ambiguous_instances_cannot_receive_a_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text(json.dumps({"display": ":90", "xauthority": "/private/auth", "pulse_server": "unix:/private/audio"}))
            (runtime / "minecraft.json").write_text('{"pid":123,"process_start":"known-start"}')
            with patch.object(host, "RUNTIME", runtime), \
                    patch.object(host, "run", side_effect=[SimpleNamespace(stdout="123 com.mojang.Minecraft\n456 com.mojang.Minecraft\n"), subprocess.CalledProcessError(1, ["wmctrl"])]), \
                    patch.object(host, "process_start", return_value="known-start"), \
                    patch.object(host, "spawn_app") as spawn:
                with self.assertRaisesRegex(ValueError, "Additional"):
                    host.launch("minecraft")
                spawn.assert_not_called()

    def test_helper_instances_do_not_block_focusing_private_window(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text(json.dumps({"display": ":90", "xauthority": "/private/auth", "pulse_server": "unix:/private/audio"}))
            (runtime / "curseforge.json").write_text('{"pid":123,"process_start":"known-start"}')
            with patch.object(host, "RUNTIME", runtime), \
                    patch.object(host, "run", side_effect=[SimpleNamespace(stdout="123 com.overwolf.curseforge\n456 com.overwolf.curseforge\n"), SimpleNamespace(stdout="")]) as run, \
                    patch.object(host, "process_start", return_value="known-start"), \
                    patch.object(host, "spawn_app") as spawn:
                self.assertTrue(host.launch("curseforge")["already_running"])
                self.assertEqual(run.call_args.kwargs["env"]["DISPLAY"], ":90")
                spawn.assert_not_called()

    def test_launcher_rejects_work_display_before_spawning(self):
        with patch.object(host.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "private"):
                host.app_environment({"display": ":0", "xauthority": "fixture", "pulse_server": "fixture"})
            spawn.assert_not_called()

    def test_reused_pid_does_not_claim_a_work_desktop_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text('{}')
            (runtime / "minecraft.json").write_text('{"pid": 123, "process_start": "old-start"}')
            with patch.object(host, "RUNTIME", runtime), patch.object(host, "run", return_value=SimpleNamespace(stdout="123 com.mojang.Minecraft\n")), \
                    patch.object(host, "process_start", return_value="different-start"):
                with self.assertRaisesRegex(ValueError, "outside"):
                    host.launch("minecraft")

    def test_launched_app_gets_private_display_and_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "ready.json").write_text(json.dumps({"display": ":90", "xauthority": "/private/auth", "pulse_server": "unix:/private/audio"}))
            with patch.object(host, "RUNTIME", runtime), patch.object(host, "BASE", runtime), \
                    patch.object(host, "run", return_value=SimpleNamespace(stdout="")), \
                    patch.object(host.subprocess, "Popen", return_value=SimpleNamespace(pid=123)) as spawn:
                host.launch("modrinth")
            env = spawn.call_args.kwargs["env"]
            self.assertEqual(env["DISPLAY"], ":90")
            self.assertEqual(env["PULSE_SERVER"], "unix:/private/audio")
            self.assertEqual(env["XAUTHORITY"], "/private/auth")
            self.assertIn("--filesystem=xdg-run/game-room-stream/pulse:ro", spawn.call_args.args[0])



class StreamEndTests(unittest.TestCase):
    def setUp(self):
        patch_settings = household.configured()
        patch_settings.start()
        self.addCleanup(patch_settings.stop)

    def failing_remote(self, code, stderr):
        value = SimpleNamespace(returncode=code, stderr=stderr, stdout="")
        with patch.object(client.subprocess, "run", return_value=value):
            with self.assertRaises(RuntimeError) as error:
                client.remote({"ssh_config": "/private/config"}, "true")
        return str(error.exception)

    def test_host_error_is_shown_and_network_message_kept_for_ssh_failures(self):
        message = "The private workspace is not ready. Check its service status and retry."
        self.assertEqual(self.failing_remote(1, "Warning: banner\n" + message + "\n"), message)
        self.assertIn("Check the network", self.failing_remote(255, "ssh: connect to host: No route to host"))
        unknown = self.failing_remote(1, "Traceback: secret token=abc")
        self.assertNotIn("network", unknown)
        self.assertNotIn("token", unknown)

    def test_every_controlled_host_message_can_reach_the_tv(self):
        import re
        source = Path(host.__file__).read_text()
        messages = set(re.findall(r'(?:raise ValueError|sys\.exit)\("([^"]+)"\)', source))
        messages -= {"Use serve or launch minecraft|modrinth|curseforge.",
                     "Workspace runtime directory must be private.", "An existing workspace must be inspected before starting another.",
                     "The gaming display must have hardware acceleration.", "Configure Sunshine before starting the workspace.",
                     "The protected input-isolation rule needs repair before remote input can start.",
                     "Launchers must target the private gaming display."}
        self.assertLessEqual(messages, set(host.USER_ERRORS))
        self.assertIn("Streaming PC status is unavailable.", messages)

    def test_window_close_failure_still_reaps_the_viewer(self):
        viewer = Mock()
        viewer.wait.side_effect = [subprocess.TimeoutExpired("moonlight", 5), subprocess.TimeoutExpired("moonlight", 5), -9]
        with patch.object(client, "close_owned_window", side_effect=subprocess.CalledProcessError(1, ["wmctrl"])):
            client.release_viewer(viewer, {"DISPLAY": ":0"})
        viewer.terminate.assert_called_once()
        viewer.kill.assert_called_once()
        self.assertEqual(viewer.wait.call_args_list[1].kwargs, {"timeout": 5})

    def test_viewer_that_exits_after_terminate_is_not_killed(self):
        viewer = Mock()
        viewer.wait.side_effect = [subprocess.TimeoutExpired("moonlight", 5), 0]
        client.reap(viewer)
        viewer.terminate.assert_called_once()
        viewer.kill.assert_not_called()

    def test_mapper_error_is_reported_even_if_window_close_fails(self):
        viewer = Mock()
        viewer.poll.return_value = None
        mapper = SimpleNamespace(error="Stream controller mapping needs attention.")
        with patch.object(client, "close_owned_window", side_effect=subprocess.CalledProcessError(1, ["wmctrl"])):
            with self.assertRaisesRegex(RuntimeError, "controller mapping"):
                client.watch_stream(viewer, {"host_script": "fixture"}, {}, mapper=mapper)

    def test_world_backup_is_detached_and_reports_progress_first(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            seen = []
            def spawn(argv, **kwargs):
                seen.append(json.loads((base / "backup-status.json").read_text())["message"])
                return SimpleNamespace(pid=99)
            spawn = Mock(side_effect=spawn)
            client.start_world_backup(base, spawn)
            self.assertIn("in progress", seen[0])
            self.assertEqual(spawn.call_args.args[0][-2:], ["game_room.stream_client", "--backup-world"])
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertTrue((Path(spawn.call_args.kwargs["cwd"]) / "game_room/stream_client.py").is_file())
            spawn.assert_called_once()

    def test_failed_backup_spawn_is_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            client.start_world_backup(Path(folder), Mock(side_effect=OSError("no python")))
            record = json.loads((Path(folder) / "backup-status.json").read_text())
        self.assertIn("World backup pending", record["message"])
        self.assertIn("time", record)

    def test_backup_worker_records_runtime_and_type_errors_as_pending(self):
        from game_room import recovery
        for failure in (RuntimeError("HDD asleep"), TypeError("bad record"), KeyError("world")):
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as folder, \
                    patch.object(recovery, "perform", side_effect=failure):
                client.backup_world(Path(folder))
                record = json.loads((Path(folder) / "backup-status.json").read_text())
                self.assertTrue(record["message"].startswith("World backup pending"))
        with tempfile.TemporaryDirectory() as folder, patch.object(recovery, "perform", return_value="Verified world on the backup HDD."):
            client.backup_world(Path(folder))
            self.assertEqual(json.loads((Path(folder) / "backup-status.json").read_text())["message"],
                             "Verified world on the backup HDD.")


if __name__ == "__main__":
    unittest.main()


class MoonlightFocusTests(unittest.TestCase):
    def test_moonlight_viewer_gets_the_screen_back_from_big_picture(self):
        clock = [0.0]
        process = Mock(pid=4321)
        process.poll.side_effect = lambda: None if clock[0] < 30 else 0
        focus = Mock()
        query = Mock(return_value=json.dumps({"game_running": True, "game_visible": True}))
        with patch.object(client, "remote", query), \
                patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(client.time, "sleep", side_effect=lambda d: clock.__setitem__(0, clock[0] + d)), \
                patch.object(client, "poll_mode_guard", return_value=None):
            client.watch_stream(process, {"host_script": "fixture"}, {"DISPLAY": ":0"}, focus=focus)
        self.assertGreaterEqual(focus.poll.call_count, 25)  # About once a second, not every 0.2 s.
        self.assertLessEqual(focus.poll.call_count, 31)
        focus.poll.assert_called_with({4321})
        focus.close.assert_not_called()  # The caller's guard is the caller's to close.
