"""Stopping Steam and the private workspace after couch streams end."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "game_room"))  # stream_host runs as a plain script on the streaming PC.
import stream_host  # noqa: E402
from game_room import steam_idle_tray as tray, steam_remote  # noqa: E402
from game_room.home import Home  # noqa: E402


class LightTests(unittest.TestCase):
    def light(self, host_state):
        starts = []
        def host(start=False):
            starts.append(start)
            return "starting" if start else host_state
        return steam_remote.Light(clock=lambda: 1000.0, probe=lambda: steam_remote.OFFLINE, host=host), starts

    def test_closed_steam_sleeps_until_someone_wants_it(self):
        light, starts = self.light("stopped")
        self.assertEqual(light.check(True, wanted=False),
                         (steam_remote.OFF, "Steam asleep · starts when you choose a Steam game"))
        self.assertEqual(starts, [False])  # Looked, never started.
        self.assertEqual(light.check(True, wanted=True), (steam_remote.YELLOW, "Starting Steam…"))
        self.assertEqual(starts[-1], True)


class HostNoteTests(unittest.TestCase):
    def run_note(self, runtime, *argv):
        script = steam_remote.HOST_STEAM.replace("Path('/run/user') / str(uid)", f"Path({str(runtime)!r})")
        self.assertNotEqual(script, steam_remote.HOST_STEAM)
        return subprocess.run([sys.executable, "-c", script, *argv], capture_output=True, text=True, timeout=10)

    def test_stream_end_arms_and_start_clears_the_mark(self):
        runtime = Path(tempfile.mkdtemp())
        mark = runtime / tray.STREAM_MARK
        self.assertEqual(self.run_note(runtime, "stream-ended").stdout.strip(), "noted")
        self.assertAlmostEqual(float(mark.read_text()), time.time(), delta=5)
        self.assertEqual(self.run_note(runtime, "stream-started").stdout.strip(), "noted")
        self.assertFalse(mark.exists())


class AfterStreamTests(unittest.TestCase):
    def test_decisions(self):
        decide = tray.after_stream
        ended = 1000.0
        self.assertEqual(decide(ended + 60, ended, True, False, False), "idle")
        self.assertEqual(decide(ended + tray.STREAM_IDLE_SECONDS, ended, True, False, False), "shutdown")
        for busy in (True, None):  # A game, stream, download or unknown state restarts the wait.
            self.assertEqual(decide(ended + 9999, ended, True, busy, False), "wait")
        self.assertEqual(decide(ended + 9999, ended, True, False, True), "clear")  # Sam is using Steam.
        self.assertEqual(decide(ended + 9999, ended, False, False, False), "clear")  # Steam already closed.

    def test_recent_download_counts_as_busy(self):
        home = Path(tempfile.mkdtemp())
        main = home / tray.STEAM_ROOTS[0] / "steamapps"
        other = home / "Games/SteamLibrary"
        (main).mkdir(parents=True)
        main.joinpath("libraryfolders.vdf").write_text(f'"libraryfolders"\n{{\n "1"\n {{\n  "path"  "{other}"\n }}\n}}\n')
        self.assertFalse(tray.downloading(home))
        (other / "steamapps/downloading/570").mkdir(parents=True)
        self.assertTrue(tray.downloading(home))
        self.assertFalse(tray.downloading(home, wall_time=lambda: time.time() + 600))


class ClientWatchTests(unittest.TestCase):
    def test_connections_from_sunshine_log(self):
        log = Path(tempfile.mkdtemp()) / "sunshine.log"
        now = [0.0]
        watch = stream_host.ClientWatch(log, clock=lambda: now[0])
        now[0] = 700
        self.assertTrue(watch.idle())  # Nobody ever connected after the workspace started.
        log.write_text("[x]: Info: New streaming session started [active sessions: 1]\n[x]: Info: CLIENT CONNECTED\n")
        self.assertFalse(watch.idle())
        now[0] = 5000
        self.assertFalse(watch.idle())  # A long session is never idle.
        with log.open("a") as f:
            f.write("[x]: Info: CLIENT DISCONNECTED\n[x]: Info: CLIENT CONN")  # Second line still being written.
        self.assertFalse(watch.idle())
        now[0] = 5000 + stream_host.WORKSPACE_IDLE_SECONDS
        self.assertTrue(watch.idle())
        with log.open("a") as f:
            f.write("ECTED\n")  # The reconnect completes: not idle.
        self.assertFalse(watch.idle())
        log.write_text("")  # Recreated log: read from the start again.
        self.assertFalse(watch.idle())


class WorkspaceAppsTests(unittest.TestCase):
    def fake_proc(self, rows):
        root = Path(tempfile.mkdtemp())
        for pid, ppid, env in rows:
            (root / str(pid)).mkdir()
            (root / str(pid) / "stat").write_text(f"{pid} (x) S {ppid} 1 1")
            (root / str(pid) / "environ").write_bytes(b"\0".join(e.encode() for e in env) + b"\0")
        return root

    def test_only_games_on_the_private_display(self):
        auth = "XAUTHORITY=/run/user/1000/game-room-stream/Xauthority"
        proc = self.fake_proc([
            (10, 1, [auth]),            # serve (own)
            (11, 10, [auth]),           # sunshine (own)
            (20, 1, [auth]),            # heroic play launcher
            (21, 20, []),               # flatpak/bwrap/wine below it
            (22, 21, ["XAUTHORITY=/run/flatpak/Xauthority"]),
            (30, 1, ["XAUTHORITY=/home/sam/.Xauthority"]),  # Work desktop Steam: untouched.
        ])
        found = stream_host.workspace_apps("/run/user/1000/game-room-stream/Xauthority", {10}, proc)
        self.assertEqual(found, {20, 21, 22})

    def test_wine_helpers_in_the_games_prefix_are_found_later(self):
        game_prefix = "WINEPREFIX=/home/sam/Games/Heroic/Prefixes/Sands/pfx"
        proc = self.fake_proc([
            (20, 1, ["XAUTHORITY=/run/user/1000/game-room-stream/Xauthority", game_prefix]),
            (50, 1, [game_prefix]),  # winedevice, reparented and without the workspace marker
            (60, 1, ["WINEPREFIX=/home/sam/Games/Heroic/Prefixes/Other/pfx"]),  # another game's Wine
        ])
        prefixes = stream_host.environ_values({20}, "WINEPREFIX", proc)
        self.assertEqual(prefixes, {"/home/sam/Games/Heroic/Prefixes/Sands/pfx"})
        self.assertEqual(stream_host.wine_leftovers(prefixes, proc), {20, 50})
        self.assertEqual(stream_host.wine_leftovers(set(), proc), set())

    def test_close_asks_windows_first_then_ends_stragglers(self):
        calls, killed = [], []
        def apps(*_):  # The game ignores the close request and exits only on SIGTERM.
            return set() if killed else {40}
        def run_cmd(argv, **_):
            calls.append(argv)
            return SimpleNamespace(stdout="0x01e00001  0 game-pc Prince of Persia\n")
        clock = [0.0]
        with patch.object(stream_host, "workspace_apps", side_effect=apps), \
             patch.object(stream_host, "wine_leftovers", return_value=set()), \
             patch.object(stream_host, "app_environment", return_value={}), \
             patch.object(stream_host.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))):
            stream_host.close_apps({"xauthority": "a"}, set(), wait=lambda s: clock.__setitem__(0, clock[0] + s),
                                   clock=lambda: clock[0], run_cmd=run_cmd, log=lambda *a, **k: None)
        self.assertIn(["wmctrl", "-i", "-c", "0x01e00001"], calls)
        self.assertGreaterEqual(clock[0], stream_host.CLOSE_GRACE_SECONDS)  # It had the full grace period first.
        self.assertEqual(killed, [(40, signal.SIGTERM)])  # Exited after SIGTERM; no SIGKILL needed.

    def test_supervise_returns_when_idle(self):
        live = SimpleNamespace(poll=lambda: None)
        sunshine = SimpleNamespace(process=live, alive=lambda: True)
        self.assertIsNone(stream_host.supervise([live], sunshine, sleep=lambda _: None, idle=lambda: True))


class GameRoomNoteTests(unittest.TestCase):
    def test_a_steam_stream_end_is_reported_once(self):
        notes = []
        app = SimpleNamespace(steam_stream=True, note_steam_stream=lambda ended: notes.append(ended))
        with patch.object(Home, "note_steam_stream", lambda self, ended: notes.append(ended)):
            Home.end_steam_stream(app)
            Home.end_steam_stream(app)
        self.assertEqual(notes, [True])


if __name__ == "__main__":
    unittest.main()
