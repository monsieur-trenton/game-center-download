"""Automatic sleep, Google Drive copies, retro resume, cards and play times."""
import json
import tarfile
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import household

from game_room import auto_sleep, cloud_backup, couch, library, local_games, save_mirror


class SleepDecisionTests(TestCase):
    def test_sleeps_only_after_thirty_idle_minutes_with_nothing_running(self):
        snap = auto_sleep.Snapshot
        self.assertEqual(auto_sleep.decide(snap(29 * 60 - 1)), "awake")
        self.assertEqual(auto_sleep.decide(snap(29 * 60 + 5)), "warn")
        self.assertEqual(auto_sleep.decide(snap(30 * 60)), "sleep")

    def test_every_blocker_keeps_it_awake(self):
        idle = 3 * 3600
        for snapshot in (auto_sleep.Snapshot(idle, game_active=True),
                         auto_sleep.Snapshot(idle, audio_playing=True),
                         auto_sleep.Snapshot(idle, remote=["VS Code"]),
                         auto_sleep.Snapshot(idle, backup_running=True)):
            self.assertEqual(auto_sleep.decide(snapshot), "awake")
            self.assertTrue(auto_sleep.blockers(snapshot))

    def test_long_game_exit_starts_fresh_idle_period_and_delayed_poll_still_warns(self):
        # Jump across the warning threshold as if a probe took unusually long.
        clock = [0]
        polls = iter((4000, 4015, 5900, 5915, 5960, 5975))
        actions = []
        def advance(_):
            clock[0] = next(polls)
        def notify(_):
            actions.append(("warn", clock[0]))
            return clock[0] != 5900
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(auto_sleep.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(auto_sleep.time, "sleep", side_effect=advance), \
                patch.object(auto_sleep, "XIdle") as x, \
                patch.object(auto_sleep.ControllerActivity, "scan"), \
                patch.object(auto_sleep, "game_active", side_effect=lambda _: clock[0] <= 4000), \
                patch.object(auto_sleep, "audio_playing", return_value=False), \
                patch.object(auto_sleep, "remote_connections", return_value=[]), \
                patch.object(auto_sleep, "backup_running", return_value=False), \
                patch.object(auto_sleep, "notify", side_effect=notify), \
                patch.object(auto_sleep, "suspend", side_effect=lambda: actions.append(("sleep", clock[0]))
                             or subprocess.CompletedProcess([], 0)):
            x.return_value.seconds.return_value = 10000
            with self.assertRaises(StopIteration):
                auto_sleep.serve(Path(tmp), "c1")
        self.assertEqual(actions, [("warn", 5900), ("warn", 5915), ("sleep", 5975)])

    def test_failed_remote_and_audio_checks_keep_station_awake(self):
        def unavailable(argv, **kwargs):
            self.assertTrue(kwargs["check"])
            raise subprocess.CalledProcessError(1, argv)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(auto_sleep.remote_connections(Path(tmp), unavailable),
                             ["connection check failed", "session check failed"])
        snapshot = auto_sleep.Snapshot(4000, audio_playing=auto_sleep.audio_playing(unavailable))
        self.assertIn("audio check failed", auto_sleep.blockers(snapshot))
        self.assertEqual(auto_sleep.decide(snapshot), "awake")

    def test_controller_buttons_count_but_initial_state_and_small_drift_do_not(self):
        def event(value, kind):
            return struct.pack("<IhBB", 0, value, kind, 0)
        self.assertTrue(auto_sleep.is_activity(event(1, 0x01)))
        self.assertFalse(auto_sleep.is_activity(event(1, 0x81)))
        self.assertFalse(auto_sleep.is_activity(event(3000, 0x02)))
        self.assertTrue(auto_sleep.is_activity(event(-20000, 0x02)))

    def test_vscode_and_other_sessions_count_as_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            entry = proc / "123"
            entry.mkdir()
            (entry / "comm").write_text("node\n")
            (entry / "cmdline").write_bytes(b"/home/u/.vscode/cli/servers/x/node\0--type=extensionHost\0")
            def run(argv, **_):
                out = "c1 1000 sam seat0 tty7 active no -\n4 1000 sam - - active no -\n" if argv[0] == "loginctl" else ""
                return SimpleNamespace(stdout=out, returncode=0)
            found = auto_sleep.remote_connections(proc, run=run, own_session="c1")
        self.assertEqual(found, ["VS Code", "another login session"])

    def test_launch_marker_keeps_awake_only_while_its_process_lives(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, proc = Path(tmp) / "rt", Path(tmp) / "proc"
            runtime.mkdir()
            (proc / "4242").mkdir(parents=True)
            (runtime / "activity.json").write_text(json.dumps({"pid": 4242}))
            self.assertTrue(auto_sleep.game_active(runtime, proc))
            (proc / "4242").rmdir()
            self.assertFalse(auto_sleep.game_active(runtime, proc))

    def test_audio_running_sink_counts(self):
        run = lambda *a, **k: SimpleNamespace(stdout="56\thdmi\tPipeWire\ts32le 2ch 48000Hz\tRUNNING\n")
        self.assertTrue(auto_sleep.audio_playing(run))
        run = lambda *a, **k: SimpleNamespace(stdout="56\thdmi\tPipeWire\ts32le 2ch 48000Hz\tSUSPENDED\n")
        self.assertFalse(auto_sleep.audio_playing(run))


class CloudBackupTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home" / "player"
        self.mount = Path(tmp.name) / "mnt"
        (self.mount / "player/GameRoom/save-mirror").mkdir(parents=True)
        patches = [patch.object(cloud_backup, "rclone", return_value="/usr/bin/rclone"),
                   patch.object(Path, "is_mount", lambda path: path == self.mount)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        stat = Path.stat
        # Path.stat, not os.stat: Python 3.10's pathlib doesn't call os.stat through the module.
        def fake_stat(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if path == self.mount:
                return os.stat_result((info.st_mode, info.st_ino, 999999, *info[3:]))
            return info
        item = patch.object(Path, "stat", fake_stat)
        item.start()
        self.addCleanup(item.stop)
        item = household.configured(backup_drive=str(self.mount), cloud_copy="gdrive:")
        item.start()
        self.addCleanup(item.stop)

    def test_cloud_copy_is_off_until_chosen(self):
        with household.configured(backup_drive=str(self.mount)):
            runner = Mock()
            self.assertEqual(cloud_backup.run(self.home, runner=runner), "")
            runner.assert_not_called()
        with household.configured():
            self.assertEqual(save_mirror.run(self.home), "")  # No backup drive: nothing copied, nothing recorded.
            self.assertFalse(save_mirror.status_path(self.home).exists())

    def publish(self, rel, files):
        """A published version with a correct manifest, as save_mirror/save_history write it."""
        version = cloud_backup.source(self.home, self.mount) / rel
        for name, text in files.items():
            path = version / "data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}
        (version / "manifest.json").write_text(json.dumps({"sha256": hashes}))
        return version

    def fake_rclone(self, remote=(), fail=None):
        """Records calls; keeps the Drive archive listing in self.remote."""
        self.remote, self.calls = set(remote), []
        def runner(argv, **kwargs):
            self.calls.append(argv)
            verb = argv[1]
            if fail and fail(argv):
                return SimpleNamespace(returncode=1, stdout="", stderr=fail(argv))
            if verb == "lsf":
                if not self.remote:
                    return SimpleNamespace(returncode=3, stdout="", stderr="ERROR : directory not found")
                return SimpleNamespace(returncode=0, stdout="\n".join(sorted(self.remote)) + "\n", stderr="")
            if verb == "copyto":
                self.assertTrue(argv[3].startswith("gdrive:Game Room save backups/archives/"))
                with tarfile.open(argv[2]) as archive:
                    self.packed = archive.getnames()
                self.remote.add(argv[3].split("/archives/", 1)[1])
            if verb == "deletefile":
                self.remote.discard(argv[2].split("/archives/", 1)[1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return runner

    def test_each_new_version_is_one_verified_archive_in_the_dedicated_folder(self):
        self.publish("save-mirror/1000/20261201T000000000000Z", {"0/.changed": "a", "1/slot.srm": "b"})
        runner = self.fake_rclone()
        self.assertEqual(cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 1000),
                         "Save backups uploaded.")
        self.assertEqual(self.remote, {"save-mirror/1000/20261201T000000000000Z.tar.gz"})
        self.assertEqual(sorted(self.packed), ["data/0/.changed", "data/1/slot.srm", "manifest.json"])
        self.assertEqual([c[1] for c in self.calls], ["lsf", "copyto"])
        self.assertFalse(any(c[1] in ("sync", "delete", "purge") for c in self.calls))
        # Already on Drive: only a listing next time.
        self.calls.clear()
        self.assertEqual(cloud_backup.run(self.home, self.mount, force=True, runner=runner, now=lambda: 2000),
                         "Save backups uploaded.")
        self.assertEqual([c[1] for c in self.calls], ["lsf"])

    def test_success_is_recorded_and_debounced(self):
        runner = self.fake_rclone()
        self.assertEqual(cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 1000),
                         "Save backups uploaded.")
        self.assertEqual(cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 1100), "")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("uploaded", cloud_backup.last_status(self.home))

    def test_new_or_emptied_storage_drive_never_deletes_drive_versions(self):
        old = {f"save-mirror/1000/2026110{i}T000000000000Z.tar.gz" for i in range(1, 10)}
        self.publish("save-mirror/1000/20261203T000000000000Z", {"0/x": "new drive"})
        runner = self.fake_rclone(remote=old)
        self.assertEqual(cloud_backup.run(self.home, self.mount, runner=runner), "Save backups uploaded.")
        self.assertTrue(old <= self.remote)
        self.assertFalse(any(c[1] == "deletefile" for c in self.calls))

    def test_drive_version_expires_only_after_enough_newer_local_versions(self):
        expired = "save-mirror/1000/20261101T000000000000Z.tar.gz"
        kept_locally = "save-mirror/1000/20261102T000000000000Z"
        self.publish(kept_locally, {"0/x": "kept"})
        for day in range(10, 18):
            self.publish(f"save-mirror/1000/202611{day}T000000000000Z", {"0/x": str(day)})
        runner = self.fake_rclone(remote={expired, kept_locally + ".tar.gz"})
        cloud_backup.run(self.home, self.mount, runner=runner)
        self.assertIn(expired, self.remote)  # Only 9 newer local versions.
        self.publish("save-mirror/1000/20261119T000000000000Z", {"0/x": "19"})
        cloud_backup.run(self.home, self.mount, force=True, runner=runner)
        self.assertNotIn(expired, self.remote)
        self.assertIn(kept_locally + ".tar.gz", self.remote)  # Present locally: never deleted.

    def test_expiry_is_capped_per_run(self):
        remote = {f"backups/1000/game/{i:020d}-x.tar.gz" for i in range(30)}
        local = [f"backups/1000/game/{i:020d}-y" for i in range(100, 112)]
        self.assertEqual(len(cloud_backup.expired(remote, local)), cloud_backup.MAX_DELETES)
        self.assertEqual(cloud_backup.expired(remote, local[:9]), [])

    def test_damaged_version_is_reported_skipped_and_never_uploaded(self):
        version = self.publish("save-mirror/1000/20261201T000000000000Z", {"0/x": "good"})
        (version / "data/0/x").write_text("")  # Zero-length after a power cut.
        self.publish("save-mirror/1000/20261202T000000000000Z", {"0/x": "fine"})
        runner = self.fake_rclone()
        result = cloud_backup.run(self.home, self.mount, runner=runner)
        self.assertIn("need repair", result)
        self.assertEqual(self.remote, {"save-mirror/1000/20261202T000000000000Z.tar.gz"})
        self.assertFalse(json.loads(cloud_backup.status_path(self.home).read_text())["ok"])

    def test_expired_sign_in_gives_a_plain_fix(self):
        runner = self.fake_rclone(fail=lambda argv: "couldn't fetch token: invalid_grant")
        message = cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 1)
        self.assertIn("rclone config reconnect gdrive:", message)

    def test_drive_rate_limit_reads_as_a_retry_not_a_failure(self):
        self.publish("save-mirror/1000/20261201T000000000000Z", {"0/x": "a"})
        runner = self.fake_rclone(fail=lambda argv: argv[1] == "copyto" and
                                  "ERROR : x: Failed to copy: googleapi: Error 403: Rate Limit Exceeded,\n, rateLimitExceeded")
        message = cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 1)
        self.assertEqual(message, "Cloud copy busy · saves are safe on the backup drive · upload retries later")
        # A failed upload is never debounced: the next game exit tries again.
        self.assertEqual(cloud_backup.run(self.home, self.mount, runner=runner, now=lambda: 2), message)

    def test_time_budget_leaves_the_rest_for_later(self):
        for day in range(1, 4):
            self.publish(f"save-mirror/1000/2026120{day}T000000000000Z", {"0/x": str(day)})
        ticks = iter([0, 1, 1, 2, 2000, 2000, 2000, 2000])
        runner = self.fake_rclone()
        message = cloud_backup.run(self.home, self.mount, runner=runner, clock=lambda: next(ticks))
        self.assertIn("partly done", message)
        self.assertEqual(self.remote, {"save-mirror/1000/20261203T000000000000Z.tar.gz"})  # Newest first.

    def test_uploads_are_throttled_and_logged(self):
        self.publish("save-mirror/1000/20261201T000000000000Z", {"0/x": "a"})
        runner = self.fake_rclone()
        cloud_backup.run(self.home, self.mount, runner=runner)
        copy = next(c for c in self.calls if c[1] == "copyto")
        self.assertEqual(copy[copy.index("--tpslimit") + 1], "4")
        log = self.home / ".local/state/game-room/cloud-backup-rclone.log"
        self.assertIn("copyto", log.read_text())
        self.assertFalse((self.home / ".cache/game-room/cloud-upload").exists())

    def test_invalid_status_timestamps_leave_diagnostics_and_uploads_available(self):
        runner = self.fake_rclone()
        for stamp in ("yesterday", True, 10**100, float("nan")):
            with self.subTest(stamp=stamp):
                for job in (cloud_backup, save_mirror):
                    path = job.status_path(self.home)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps({"time": stamp, "ok": True}))
                    self.assertIn("unknown", job.last_status(self.home))
                result = cloud_backup.run(self.home, self.mount, now=lambda: 60, runner=runner)
                self.assertEqual(result, "Save backups uploaded.")

    def test_unmounted_drive_uploads_nothing(self):
        runner = lambda *a, **k: self.fail("must not run rclone")
        self.assertIn("not mounted", cloud_backup.run(self.home, Path("/nonexistent-mount"), runner=runner))

    def test_nightly_job_reports_failed_local_copy_and_skips_upload(self):
        with patch("game_room.save_mirror.run", return_value="Save copy pending · read error"), \
                patch.object(Path, "home", return_value=self.home), \
                patch.object(cloud_backup, "run") as upload, patch("builtins.print"):
            self.assertEqual(cloud_backup.main(["--with-local-copy"]), 1)
        upload.assert_not_called()
        self.assertIn("read error", cloud_backup.last_status(self.home))

    def test_missing_both_source_trees_skips_upload(self):
        (self.mount / "player/GameRoom/save-mirror").rmdir()
        runner = lambda *a, **k: self.fail("must preserve remote backups")
        self.assertIn("Nothing uploaded", cloud_backup.run(self.home, self.mount, runner=runner))


class CloudBackupRcloneTests(TestCase):
    def test_real_rclone_uploads_archives_and_keeps_old_copies(self):
        binary = shutil.which("rclone") or str(Path.home() / ".local/bin/rclone")
        if not Path(binary).is_file():
            self.skipTest("rclone unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home, mount, drive = tmp / "home/player", tmp / "mnt", tmp / "drive"
            config = tmp / "rclone.conf"
            config.write_text(f"[gdrive]\ntype = alias\nremote = {drive}\n")
            src = mount / "player/GameRoom"
            for rel, text in (("save-mirror/1000/20261201T000000000000Z", "one"),
                              ("backups/1000/game/00000000000000000001-" + "a" * 32, "two")):
                data = src / rel / "data/.folder"
                data.mkdir(parents=True)
                (data / ".world").write_text(text)
                (src / rel / "manifest.json").write_text(json.dumps(
                    {"sha256": {".folder/.world": hashlib.sha256(text.encode()).hexdigest()}}))
            (src / "save-mirror/1000/.pending-x").mkdir()
            (drive / "Game Room save backups/save-mirror/legacy").mkdir(parents=True)
            (drive / "Game Room save backups/save-mirror/legacy/file").write_text("legacy")
            def runner(argv, **kwargs):
                return subprocess.run([argv[0], "--config", str(config), *argv[1:]], **kwargs)
            with patch.object(cloud_backup, "rclone", return_value=binary), \
                    patch.object(Path, "is_mount", lambda path: path == mount):
                stat = Path.stat
                def fake_stat(path, *args, **kwargs):
                    info = stat(path, *args, **kwargs)
                    return os.stat_result((info.st_mode, info.st_ino, 999999, *info[3:])) if path == mount else info
                with patch.object(Path, "stat", fake_stat):
                    self.assertEqual(cloud_backup.run(home, mount, runner=runner, remote="gdrive:"),
                                     "Save backups uploaded.")
            archives = drive / "Game Room save backups/archives"
            names = sorted(p.relative_to(archives).as_posix() for p in archives.rglob("*.tar.gz"))
            self.assertEqual(names, ["backups/1000/game/00000000000000000001-" + "a" * 32 + ".tar.gz",
                                     "save-mirror/1000/20261201T000000000000Z.tar.gz"])
            with tarfile.open(archives / names[1]) as archive:
                self.assertEqual(archive.extractfile("data/.folder/.world").read(), b"one")
            self.assertEqual((drive / "Game Room save backups/save-mirror/legacy/file").read_text(), "legacy")

class ResumeTests(TestCase):
    def setUp(self):
        household.use_own_games(self)

    def test_resume_matches_literal_brackets_in_the_rom_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, rom = local_games.retro_paths("nes-multicart", tmp)
            states = folder / "states/FCEUmm"
            states.mkdir(parents=True)
            exact = states / (rom.stem + ".state.auto")
            decoy = states / exact.name.replace("[p1]", "p")
            decoy.touch()
            self.assertIsNone(local_games.resume_state("nes-multicart", tmp))
            exact.touch()
            self.assertEqual(local_games.resume_state("nes-multicart", tmp), exact)

    def test_resume_point_is_found_and_start_over_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder, rom = local_games.retro_paths("snes-sample", home)
            states = folder / "states/Snes9x"
            states.mkdir(parents=True)
            self.assertIsNone(local_games.resume_state("snes-sample", home))
            auto = states / (rom.stem + ".state.auto")
            auto.write_bytes(b"state")
            (states / (auto.name + ".png")).write_bytes(b"png")
            (states / (rom.stem + ".state")).write_bytes(b"slot 0 is never touched")
            self.assertEqual(local_games.resume_state("snes-sample", home), auto)
            self.assertEqual(local_games.resume_picture(auto), states / (auto.name + ".png"))
            kept = local_games.start_over("snes-sample", home, now=0)
            self.assertFalse(auto.exists())
            self.assertEqual(kept.read_bytes(), b"state")
            self.assertTrue((states / (rom.stem + ".state")).exists())
            self.assertIsNone(local_games.resume_state("snes-sample", home))

    def test_launch_turns_on_automatic_resume_and_player_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            content = home / ".local/share/game-room/content" / local_games.ROM_GAMES["nes-two-player"][0]
            content.parent.mkdir(parents=True)
            content.touch()
            core = home / ".var/app/org.libretro.RetroArch/config/retroarch/cores/fceumm_libretro.so"
            core.parent.mkdir(parents=True)
            core.touch()
            command, _, _ = local_games.prepare("nes-two-player", home)
            menu = Path(command[command.index("--appendconfig") + 1].split("|")[1]).read_text()
            self.assertIn('savestate_auto_save = "true"', menu)
            self.assertIn('savestate_auto_load = "true"', menu)
            self.assertIn("--device=2:513", command)


class CardTests(TestCase):
    def test_played_labels(self):
        day = 86400
        now = 1796000000
        self.assertEqual(couch.played_label(now - 60, now), "Played today")
        self.assertIn("days ago", couch.played_label(now - 3 * day, now))
        self.assertEqual(couch.played_label(None, now), "")

    def test_shelf_records_play_times_and_drops_them_with_the_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            shelf = library.Shelf(Path(tmp))
            shelf.update("recent", "local:contra", "Contra")
            self.assertIn("local:contra", shelf.read()["played"])
            for i in range(25):
                shelf.update("recent", f"local:g{i}", f"G{i}")
            self.assertNotIn("local:contra", shelf.read()["played"])

    def test_title_card_is_generated_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(couch, "COVERS", Path(tmp)):
            picture = couch.title_card("local:kex", size=(225, 108))
            self.assertIsNotNone(picture)
            self.assertEqual(len(list(Path(tmp).glob("title-cards/*.png"))), 1)
            self.assertEqual(couch.card_title("local:mai-nurse"), "Mai Nurse")


class TvGuardTests(TestCase):
    def test_two_bad_minutes_fall_back_and_retry_after_thirty_minutes(self):
        from game_room import tv_guard
        now = [0.0]
        watch = tv_guard.AudioWatch(clock=lambda: now[0])
        self.assertIsNone(watch.sample(0, True))
        now[0] = 61
        self.assertIsNone(watch.sample(100, True))   # first bad minute
        now[0] = 122
        self.assertEqual(watch.sample(200, True), "fallback")
        watch.fallback_since = now[0]  # The route change succeeded.
        now[0] = 122 + tv_guard.RETRY_SECONDS
        self.assertEqual(watch.sample(None, False), "retry")
        now[0] += 15  # HDMI was absent during the first retry.
        self.assertEqual(watch.sample(None, False), "retry")

    def test_silence_breaks_sequence_of_bad_minutes(self):
        from game_room import tv_guard
        now = [0]
        watch = tv_guard.AudioWatch(clock=lambda: now[0])
        for now[0], errors in ((0, 0), (60, 90), (75, None), (90, 90), (150, 180)):
            self.assertIsNone(watch.sample(errors, errors is not None))

    def test_routing_leaves_streams_on_other_outputs_alone(self):
        from game_room import tv_guard
        changes = []
        def run(argv, **_):
            if argv[1:] == ["list", "short", "sinks"]:
                output = "50\thdmi\n51\tspeaker\n52\theadphones\n"
            elif argv[1:] == ["list", "short", "sink-inputs"]:
                output = "10\t50\tclient\n11\t52\tclient\n"
            else:
                changes.append(argv[1:])
                output = ""
            return subprocess.CompletedProcess(argv, 0, stdout=output)
        self.assertFalse(tv_guard.move_to("speaker", "unplugged", run))
        self.assertTrue(tv_guard.move_to("hdmi", "speaker", run))
        self.assertEqual(changes, [["set-default-sink", "speaker"],
                                   ["move-sink-input", "10", "speaker"]])

    def test_occasional_dropouts_or_silence_never_fall_back(self):
        from game_room import tv_guard
        now = [0.0]
        watch = tv_guard.AudioWatch(clock=lambda: now[0])
        errors = 0
        for minute in range(1, 10):
            now[0] = minute * 61
            errors += 5
            self.assertIsNone(watch.sample(errors, True))
        self.assertIsNone(watch.sample(None, False))

    def test_pw_top_error_column_is_read_for_the_named_sink(self):
        from game_room import tv_guard
        line = "R   81   3072  48000 112.0us  24.1us  0.00  0.00   17    S32LE 2 48000 " + tv_guard.HDMI
        run = lambda *a, **k: SimpleNamespace(stdout="S   ID  QUANT\n" + line + "\n")
        self.assertEqual(tv_guard.error_count(tv_guard.HDMI, run=run), 17)

    def test_launchers_follow_the_speaker_during_a_fallback(self):
        from game_room import audio_output
        sinks = json.dumps([{"name": audio_output.HDMI, "description": "HDMI"}])
        env = {"DISPLAY": ":0"}
        with patch.object(audio_output.subprocess, "check_output", return_value=sinks):
            with patch.object(audio_output, "hdmi_fallback_active", return_value=False):
                self.assertEqual(audio_output.tv_output(env)["PULSE_SINK"], audio_output.HDMI)
            with patch.object(audio_output, "hdmi_fallback_active", return_value=True):
                self.assertNotIn("PULSE_SINK", audio_output.tv_output(env))
