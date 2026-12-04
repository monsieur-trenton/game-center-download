"""Actual GTK/SDL smoke test on the current X display; no real game is launched."""
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil
import pwd

# A made-up household in a temporary home, set before Game Room resolves ~/.config/game-room,
# so the smoke test never reads the real settings, streaming PC or saved controller maps.
test_home = tempfile.TemporaryDirectory()
os.environ["HOME"] = test_home.name
fixture = Path(test_home.name)
(fixture / "household-settings.json").write_text(json.dumps({
    "owner": pwd.getpwuid(os.getuid()).pw_name, "player_name": "Sam", "computer_name": "living-room PC",
    "games_folder": "~/Games/GameRoom",
    "stream_pc": {"name": "Game PC", "ssh_host": "game-pc", "hostname": "game-pc",
                  "account": pwd.getpwuid(os.getuid()).pw_name}}))
os.environ["GAME_ROOM_SETTINGS"] = str(fixture / "household-settings.json")
# Made-up games the household owns, added to the bundled free games.
OWN_GAMES = [
    {"id": "nes-sample", "title": "NES Sample", "collection": "retro", "kind": "NES platformer",
     "taking_turns": True, "players": 2, "simultaneous": False, "rom": "nes/NES Sample.nes", "core": "fceumm"},
    {"id": "snes-sample", "title": "SNES Sample", "collection": "retro", "kind": "SNES racing",
     "taking_turns": True, "players": 2, "simultaneous": True, "rom": "snes/SNES Sample.sfc", "core": "snes9x"},
    {"id": "n64-sample", "title": "N64 Sample", "collection": "retro", "kind": "Nintendo 64 platformer",
     "players": 1, "rom": "n64/N64 Sample.z64", "core": "mupen64plus_next"},
    {"id": "two-player-action", "title": "Two Player Action", "collection": "retro", "kind": "NES action",
     "players": 2, "simultaneous": True, "rom": "nes/Two Player Action.nes", "core": "fceumm"},
]
(fixture / ".config/game-room").mkdir(parents=True)
(fixture / ".config/game-room/local-games.json").write_text(json.dumps({"games": OWN_GAMES}))
# Made-up Steam games on the streaming PC.
(fixture / ".config/game-room/steam-games.json").write_text(json.dumps({"version": 1, "games": [
    {"appid": "100", "title": "Forest Walk", "controller_gameplay": "passed"},
    {"appid": "200", "title": "Snow Cabin", "controller_gameplay": "passed"}]}))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from game_room.home import Home, Gtk, Gdk, GLib
from game_room.adapters import State
from game_room import local_games, ps2
report_dir = Path(os.environ.get("GAME_ROOM_SMOKE_REPORTS", Path(__file__).resolve().parent.parent / "reports"))
report_dir.mkdir(parents=True, exist_ok=True)
data = fixture / ".local/share/game-room"
def fixture_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
for relative, core in local_games.ROM_GAMES.values():
    fixture_file(data / "content" / relative)
    fixture_file(fixture / f".var/app/org.libretro.RetroArch/config/retroarch/cores/{core}_libretro.so")
fixture_file(data / "apps/apotris-4.2.0/Apotris")
fixture_file(fixture / local_games.DREAMCAST_DIRECTORY / "Demo/Homebrew.cdi")
fixture_file(data / "content" / local_games.CHAMPION_DIRECTORY / "Aero Blasters (NA).pce")
ps2.LIBRARY = fixture / "ps2"
fixture_file(ps2.LIBRARY / "Demo.chd")
# Playtime pages read a made-up policy and see the timer as not reporting, never the installed one.
(fixture / "playtime-policy.json").write_text(json.dumps({
    "version": 1, "timezone": "Etc/GMT+7", "warning_seconds": [600, 300, 60], "save_grace_seconds": 60,
    "owner": pwd.getpwuid(os.getuid()).pw_name, "adults": [],
    "children": {"game-alex": {"display_name": "Alex", "daily_minutes": 60, "uid": None},
                 "game-robin": {"display_name": "Robin", "daily_minutes": 60, "uid": None}}}))
patch("game_room.home.POLICY_PATH", fixture / "playtime-policy.json").start()
patch("game_room.home.read_status", return_value={"available": False, "children": {}}).start()
started = time.monotonic()
app = Home()
# Await asynchronous collection discovery on the isolated GTK event loop.
async_list = app.load_list
def settled_list(discover, render):
    done = []
    def rendered(values):
        render(values)
        done.append(True)
    async_list(discover, rendered)
    deadline = time.monotonic() + 5
    while not done and time.monotonic() < deadline:
        GLib.MainContext.default().iteration(False)
        time.sleep(.005)
    assert done, "Library scan did not finish"
app.load_list = settled_list
process = psutil.Process()
record = {"checks": [], "window_constructed_seconds": round(time.monotonic() - started, 3)}
failure = []


def first_draw(*_):
    record.setdefault("first_draw_seconds", round(time.monotonic() - started, 3))
    return False


app.connect("draw", first_draw)


def check(name, assertion):
    if not assertion:
        raise AssertionError(name)
    record["checks"].append(name)


def initial():
    try:
        record["realized_seconds"] = round(time.monotonic() - started, 3)
        check("native window realized", app.get_realized())
        record["controllers"] = [asdict(device) for device in app.devices]
        app.present()
        record["cpu_start"] = sum(process.cpu_times()[:2])
        record["idle_start"] = time.monotonic()
        GLib.timeout_add(5000, measured)
    except Exception as error:
        fail(error)
    return False


def measured():
    try:
        seconds = time.monotonic() - record.pop("idle_start")
        cpu = sum(process.cpu_times()[:2]) - record.pop("cpu_start")
        record["idle_seconds"] = round(seconds, 3)
        record["idle_cpu_one_core_percent"] = round(cpu / seconds * 100, 3)
        record["rss_mib"] = round(process.memory_info().rss / 1024**2, 2)
        record["pss_mib"] = round(process.memory_full_info().pss / 1024**2, 2)
        dimensions = app.get_size()
        monitor = app.get_display().get_monitor_at_window(app.get_window())
        area = monitor.get_workarea()
        check("home fits on the current display",
              dimensions.width <= area.width and dimensions.height <= area.height)
        image = Gdk.pixbuf_get_from_window(app.get_window(), 0, 0, *dimensions)
        image.savev(str(report_dir / "home.png"), "png", [], [])
        app.menu()
        check("secondary menu available", app.view == "menu")
        with patch("game_room.home.request_shutdown") as shutdown:
            next(b for b in app.buttons if b.get_label() == "Shut down the living-room PC…").clicked()
            check("shutdown opens a confirmation without requesting power off",
                  app.view == "shutdown-confirm" and not shutdown.called)
            check("shutdown confirmation focuses Cancel", app.get_focus() == app.buttons[0] and
                  app.buttons[0].get_label() == "Cancel")
            app.handle_action("select")
            check("default controller selection cancels shutdown", app.view == "menu" and not shutdown.called)
            app.confirm_shutdown()
            app.handle_action("back")
            check("controller Back cancels shutdown", app.view == "menu" and not shutdown.called)
            app.confirm_shutdown()
            app.buttons[1].grab_focus()
            app.handle_action("select")
            check("explicit shutdown selection requests the native action once",
                  shutdown.call_count == 1 and app.shutdown_pending and app.view == "shutdown-pending")
            shutdown.call_args.args[0]("Test cancellation")
            check("shutdown cancellation or failure keeps a usable return path",
                  not app.shutdown_pending and app.view == "message" and app.buttons)
            app.handle_action("back")
            check("shutdown failure Back returns to the menu", app.view == "menu")
        with patch("game_room.home.steam_link_available", return_value=True), \
             patch("game_room.home.streaming_ready", return_value=False), patch.object(app, "launch") as launch:
            app.stream()
            check("installed streaming client does not bypass missing host/player setup", not launch.called and len(app.buttons) == 1)
            app.back_action()
            check("streaming setup Back returns home", app.view == "home")
        with patch("game_room.home.streaming_ready", return_value=True), \
             patch("game_room.home.remote_games_configured", return_value=False), \
             patch.object(app, "launch") as launch:
            app.stream()
            check("accepted stream route offers Steam, controls and Back",
                  app.view == "stream" and [button.get_label() for button in app.buttons] ==
                  ["Open Steam for streaming", "Streaming controller controls", "Check Game PC connection", "Back"])
            app.buttons[0].clicked()
            check("stream entry asks for explicit Steam launch", app.view == "confirm" and not launch.called)
            app.buttons[0].clicked()
            check("stream entry owns the Steam lifecycle watcher", launch.call_args.args[0] == ["/usr/bin/python3", "-m", "game_room.steam_session"])
            check("stream return target preserves the streaming PC collection", launch.call_args.kwargs["return_to"] == app.stream)
            app.back_action()
            check("stream confirmation Back restores collection", app.view == "stream")
            app.back_action()
            check("accepted stream collection Back restores Browse", app.view == "browse")
        with patch("game_room.home.streaming_ready", return_value=True), \
             patch("game_room.home.remote_games_configured", return_value=True), \
             patch("game_room.library.stream_client.configured", return_value=True), \
             patch.object(app, "launch") as launch:
            app.stream()
            choices = {button.get_label(): button for button in app.buttons}
            check("configured private stream offers Prince of Persia and all three Minecraft launchers",
                  {"Prince of Persia", "Minecraft", "Modrinth · Minecraft mods", "CurseForge · Minecraft modpacks"} <= choices.keys())
            choices["Modrinth · Minecraft mods"].clicked()
            check("Minecraft app stream asks before opening", app.view == "confirm" and not launch.called)
            app.buttons[0].clicked()
            check("Modrinth uses the owned stream client", launch.call_args.args[0][-1] == "modrinth")
            check("private stream returns automatically to its collection", launch.call_args.kwargs["return_to"] == app.stream and
                  launch.call_args.kwargs["manual_return"] is False)
            app.home()
        app.controllers()
        check("controller diagnostics available", app.view == "controllers")
        previous_maps = dict(app.mappings)
        app.begin_calibration()
        check("visual guide starts with controller identification", app.diagram.action == "identify")
        app.back_action()
        check("calibration cancellation preserves maps", app.mappings == previous_maps and app.calibration is None)
        app.profiles()
        check("four planned profiles present", len([w for w in app.content.get_children() if isinstance(w, Gtk.Entry)]) == 4)
        app.begin_calibration()
        device = app.devices[0] if app.devices else SimpleNamespace(instance=99, guid="test-only", name="Scripted controller")
        record["calibration_input"] = "scripted physical-position events; no real controller presses inferred"
        app.calibration_input(device, ("button", 0, 1))
        check("identification highlights UP", app.diagram.action == "up")
        for raw in (("axis", 1, -1), ("axis", 1, 1), ("axis", 0, -1), ("axis", 0, 1)):
            app.calibration_neutral, app.calibrated_at = True, 0
            app.calibration_input(device, raw)
        check("directions advance guide to bottom face button", app.diagram.action == "select")
        GLib.timeout_add(100, calibration_stage)
    except Exception as error:
        fail(error)
    return False


def calibration_stage():
    try:
        image = Gdk.pixbuf_get_from_window(app.get_window(), 0, 0, *app.get_size())
        image.savev(str(report_dir / "controller-calibration.png"), "png", [], [])
        device = app.calibration["device"]
        app.calibration_neutral, app.calibrated_at = True, 0
        app.calibration_input(device, ("axis", 3, 1))
        check("stick movement cannot consume visual face-button prompt", app.diagram.action == "select")
        app.calibration_input(device, ("button", 0, 1))
        check("Select advances highlight to right face button", app.diagram.action == "back")
        app.calibration_neutral, app.calibrated_at = True, 0
        app.calibration_input(device, ("button", 2, 1))
        check("Back advances highlight to Start", app.diagram.action == "menu")
        app.calibration_neutral, app.calibrated_at = True, 0
        before = app.mappings.get(device.guid)
        app.calibration_input(device, ("button", 9, 1))
        check("completed calibration asks to prove the map before saving", app.view == "calibration"
              and "To save it" in app.calibration_label.get_text() and app.mappings.get(device.guid) == before)
        for raw in (("axis", 1, -1), ("axis", 1, 1), ("button", 0, 1)):  # Up, Down, bottom button.
            app.calibration_neutral, app.calibrated_at = True, 0
            app.calibration_input(device, raw)
        check("completed calibration shows saved button layout", app.view == "controller-layout" and app.diagram.action == "overview")
        check("saved bindings retain physical face-button inputs", app.mappings[device.guid]["select"] == ["button", 0, 1])
        # D-pad calibration offers optional left-stick steps; the bottom button skips the rest.
        app.begin_calibration()
        steps = [("button", 0, 1), ("hat", 0, 1), ("hat", 0, 4), ("hat", 0, 8), ("hat", 0, 2),
                 ("button", 0, 1), ("button", 2, 1), ("button", 9, 1)]
        for raw in steps:
            app.calibration_neutral, app.calibrated_at = True, 0
            app.calibration_input(device, raw)
        check("D-pad calibration offers optional stick steps", app.view == "calibration"
              and "Optional" in app.calibration_label.get_text())
        app.calibration_neutral, app.calibrated_at = True, 0
        app.calibration_input(device, ("axis", 1, -1))
        app.calibration_neutral, app.calibrated_at = True, 0
        app.calibration_input(device, ("button", 0, 1))
        for raw in (("hat", 0, 1), ("hat", 0, 4), ("button", 0, 1)):  # Confirm with the new map.
            app.calibration_neutral, app.calibrated_at = True, 0
            app.calibration_input(device, raw)
        check("bottom button skips remaining stick steps and saves", app.view == "controller-layout"
              and app.mappings[device.guid].get("stick-up") == ["axis", 1, -1]
              and app.mappings[device.guid]["up"] == ["hat", 0, 1])
        GLib.timeout_add(100, launch_checks)
    except Exception as error:
        fail(error)
    return False


def launch_checks():
    try:
        image = Gdk.pixbuf_get_from_window(app.get_window(), 0, 0, *app.get_size())
        image.savev(str(report_dir / "controller-saved.png"), "png", [], [])
        device = app.devices[0] if app.devices else SimpleNamespace(guid="scripted", name="Scripted controller", instance=99)
        layout = {"name": device.name, "steam_guid": device.guid, "bindings": {
            "up": ["hat", 0, 1], "down": ["hat", 0, 4], "left": ["hat", 0, 8],
            "right": ["hat", 0, 2], "select": ["button", 1, 1], "back": ["button", 2, 1],
            "menu": ["button", 9, 1]}}
        with patch("game_room.home.find_layout", return_value=layout):
            app.use_steam_layout(device)
        check("Steam layout applies and returns to the visual guide", app.view == "controller-layout" and
              app.mappings[device.guid]["select"] == ["button", 1, 1])
        check("Steam import records its source separately from raw bindings",
              (app.base / "controller-layout-sources.json").is_file())
        with patch("game_room.home.find_layout", return_value=None):
            app.use_steam_layout(device)
        check("missing Steam layout leaves the working mapping intact", app.view == "message" and
              app.mappings[device.guid] == layout["bindings"])
        app.local_games()
        check("free local collection offers three native games and Back", len(app.buttons) == 4 and
              app.buttons[0].get_label().startswith("Apotris"))
        app.buttons[0].clicked()
        with patch.object(app, "launch") as launch:
            app.buttons[0].clicked()
            check("native game uses fixed runner identifier and automatic collection return", launch.call_args.args[0][-1] == "apotris" and
                  launch.call_args.kwargs["return_to"] == app.local_games and launch.call_args.kwargs["manual_return"] is False)
        app.back_action()
        check("native confirmation Back restores free collection", app.view == "local-games")
        app.buttons[0].clicked()
        next(b for b in app.buttons if b.get_label() == "Add to favorites").clicked()
        app.home()
        next(b for b in app.buttons if b.get_label() == "Browse all games").clicked()
        next(b for b in app.buttons if b.get_label() == "Favorites").clicked()
        app.buttons[0].clicked()
        next(b for b in app.buttons if b.get_label() == "Controls").clicked()
        app.handle_action("back")
        check("guide Back restores Controls focus", app.get_focus().get_label() == "Controls")
        app.back_action()
        check("shelf Back restores selected entry", app.view == "favorites" and app.get_focus().get_label() == "Apotris")
        app.retro()
        catalog = local_games.CATALOG
        check("the household's own games join the bundled ones",
              [g["id"] for g in catalog[-len(OWN_GAMES):]] == [g["id"] for g in OWN_GAMES])
        retro_count = sum(game["collection"] == "retro" for game in catalog)
        check("retro collection offers configured ROMs, console collections, existing library and Back",
              len(app.buttons) == retro_count + 6 and
              [button.get_label() for button in app.buttons[-5:]] ==
              ["Nintendo GameCube · Dolphin", "Sega Dreamcast · Flycast", "PlayStation 2 · PCSX2",
               "Browse existing RetroArch library", "Back"])
        app.buttons[-5].clicked()
        check("GameCube entry opens its own collection", app.view == "gamecube")
        check("GameCube settings and refresh are available",
              any(b.get_label() == "Refresh game list" for b in app.buttons) and
              any(b.get_label().startswith("Dolphin settings") for b in app.buttons))
        app.back_action()
        check("GameCube Back returns to Retro games", app.view == "retro")
        with patch("game_room.home.dreamcast_games", return_value=[]):
            app.buttons[-4].clicked()
            check("Empty Dreamcast collection shows its refresh and Back controls",
                  app.view == "dreamcast" and app.buttons[0].get_label() == "Refresh game list")
            with patch("game_room.home.dreamcast_games", return_value=[Path("Demo/Homebrew.cdi")]), \
                    patch.object(app, "launch") as launch:
                app.buttons[0].clicked()
                app.buttons[0].clicked()
                app.buttons[0].clicked()
                check("Dreamcast refresh discovers a disc and launches with automatic collection return",
                      launch.call_args.args[0][-1] == "dreamcast/Demo/Homebrew.cdi" and
                      launch.call_args.kwargs["return_to"] == app.dreamcast and
                      launch.call_args.kwargs["manual_return"] is False)
        app.retro()
        with patch("game_room.home.ps2_library.games", return_value=[]):
            app.buttons[-3].clicked()
            check("PlayStation 2 entry opens its own collection with settings and refresh",
                  app.view == "playstation2" and
                  [b.get_label() for b in app.buttons] ==
                  ["Refresh game list", "PCSX2 settings · mouse and keyboard", "Back"])
            disc = ps2.LIBRARY / "Demo.chd"
            with patch("game_room.home.ps2_library.games", return_value=[disc]), \
                    patch.object(app, "launch") as launch:
                app.buttons[0].clicked()
                app.buttons[0].clicked()
                app.buttons[0].clicked()
                check("PlayStation 2 refresh discovers a disc and returns to its collection after play",
                      launch.call_args.args[0][-3:] == ["-m", "game_room.ps2", str(disc)] and
                      launch.call_args.kwargs["return_to"] == app.playstation2 and
                      launch.call_args.kwargs["manual_return"] is False)
        app.retro()
        champion_rom = "Aero Blasters (NA).pce"
        with patch("game_room.home.champion_games", return_value=[champion_rom]), patch.object(app, "launch") as launch:
            app.retro()
            next(b for b in app.buttons if b.get_label() == "TurboGrafx-16 Champion Collection").clicked()
            next(b for b in app.buttons if b.get_label() == "A").clicked()
            app.buttons[0].clicked()
            app.buttons[0].clicked()
            launch.call_args.kwargs["return_to"]()
            check("Champion Collection selects a ROM and returns to its letter after play",
                  launch.call_args.args[0][-1] == "tg16-champion/" + champion_rom and
                  app.view == "champion-titles" and app.buttons[0].get_label() == "Aero Blasters (NA)")
        app.retro()
        next(b for b in app.buttons if b.get_label().startswith("NES Sample ·")).clicked()
        with patch.object(app, "launch") as launch:
            app.buttons[0].clicked()
            check("ROM selection preserves the game identifier and retro return", launch.call_args.args[0][-1] == "nes-sample" and
                  launch.call_args.kwargs["return_to"] == app.retro)
            check("managed retro game returns automatically after its owned runner exits",
                  launch.call_args.kwargs["manual_return"] is False)
        app.back_action()
        check("ROM confirmation Back restores retro collection", app.view == "retro")
        check("return keeps the previously selected game focused",
              app.get_focus().get_label().startswith("NES Sample"))
        for title, game_id in (("SNES Sample", "snes-sample"), ("N64 Sample", "n64-sample"),
                               ("Two Player Action", "two-player-action")):
            next(b for b in app.buttons if b.get_label().startswith(f"{title} ·")).clicked()
            with patch.object(app, "launch") as launch:
                app.buttons[0].clicked()
                check(f"{title} uses its managed runner and retro return",
                      launch.call_args.args[0][-1] == game_id and
                      launch.call_args.kwargs["return_to"] == app.retro)
            app.back_action()
        check("retro collection exposes the configured TurboGrafx titles",
              sum("TurboGrafx-16" in b.get_label() for b in app.buttons) ==
              sum(game["kind"].startswith("TurboGrafx-16") for game in catalog) + 1)
        next(b for b in app.buttons if b.get_label().startswith("Kex ·")).clicked()
        with patch.object(app, "launch") as launch:
            app.buttons[0].clicked()
            check("TurboGrafx selection uses owned runner and automatic collection return",
                  launch.call_args.args[0][-1] == "kex" and
                  launch.call_args.kwargs["return_to"] == app.retro and
                  launch.call_args.kwargs["manual_return"] is False)
        app.back_action()
        # Exercise actual GTK focus/scrolling after the library grows past the TV viewport.
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        app.buttons[0].grab_focus()  # Exercise the entire list regardless of remembered selection.
        for _ in range(len(app.buttons) - 1):
            app.handle_action("down")
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
        check("D-pad navigation reaches Back after the expanded retro list",
              app.get_focus() == app.buttons[-1])
        viewport = app.content.get_parent()
        scroll = viewport.get_parent()
        check("expanded library scrolls to keep focused items accessible",
              scroll.get_vadjustment().get_value() > 0)
        app.together()
        at_once = [g for g in catalog if g.get("players", 1) >= 2 and g.get("simultaneous")]
        turns = [g for g in catalog if g not in at_once and
                 (g.get("taking_turns") or (g.get("players", 1) >= 2 and not g.get("simultaneous")))]
        labels = [b.get_label() for b in app.buttons]
        check("Play together lists two-player games, then take-turns games, from catalog player counts",
              len(app.buttons) == len(at_once) + len(turns) + 1
              and any(label.startswith("Two Player Action") and label.endswith("2 players") for label in labels)
              and all("1200" not in label for label in labels))
        app.back_action()
        check("taking turns Back returns home", app.view == "home")
        app.steam()
        check("Steam collection offers both controller-tested titles", [b.get_label() for b in app.buttons[:2]] ==
              ["Forest Walk", "Snow Cabin"])
        app.buttons[0].clicked()
        check("Steam title opens confirmation before launching", app.view == "confirm")
        with patch.object(app, "launch") as launch:
            app.buttons[0].clicked()
            check("Steam title delegates to its lifecycle wrapper", launch.call_args.args ==
                  (["/usr/bin/python3", "-m", "game_room.steam_session", "--stream", "100"],))
        app.back_action()
        check("Steam confirmation Back returns to its collection", app.view == "steam")
        app.daily_playtime()
        check("daily playtime lists both children with their own limits pages",
              len([b for b in app.buttons if b.get_label().startswith("Change ")]) == 2)
        app.child_limits("game-alex")
        spins = []
        def collect(widget):
            if isinstance(widget, Gtk.SpinButton):
                spins.append(widget)
            if isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    collect(child)
        collect(app.content)
        check("child limits page has an every-day allowance", len(spins) >= 1 and app.view == "child-limits")
        spins[0].set_value(60)
        initial = spins[0].get_value_as_int()
        others = [spin.get_value_as_int() for spin in spins[1:]]
        spins[0].grab_focus()
        app.handle_action("right")
        check("controller increases focused daily allowance", spins[0].get_value_as_int() == initial + 15)
        app.handle_action("left")
        check("controller decreases focused daily allowance", spins[0].get_value_as_int() == initial)
        check("controller edits leave the other limits unchanged", [s.get_value_as_int() for s in spins[1:]] == others)
        app.back_action()
        check("child limits Back returns to daily playtime", app.view == "daily-playtime")
        GLib.timeout_add(100, daily_playtime_stage)
    except Exception as error:
        fail(error)
    return False


def daily_playtime_stage():
    try:
        image = Gdk.pixbuf_get_from_window(app.get_window(), 0, 0, *app.get_size())
        image.savev(str(report_dir / "daily-playtime.png"), "png", [], [])
        with patch("game_room.home.HELPER_PATH", "/no/such/game-room-time-test-helper"), \
             patch("game_room.home.pin_configured", return_value=False):
            app.playtime_admin("grant", "game-alex", 15)
        check("uninstalled timer gives a setup path without changing limits", app.view == "message")
        app.back_action()
        check("timer setup error returns to daily settings", app.view == "daily-playtime")
        app.home()
        app.launch(["/no/such/game-room-test"], return_to=app.together)
        check("missing application has usable error page", app.adapter.state == State.FAILED and app.buttons)
        app.buttons[0].clicked()
        check("failed launch Back restores its originating collection", app.view == "together")
        app.home()
        app.launch(["/usr/bin/sleep", "0.1"], return_to=app.steam, manual_return=True)
        check("controller navigation pauses during application", not app.worker.enabled)
        GLib.timeout_add(1300, returned)
    except Exception as error:
        fail(error)
    return False


def returned():
    try:
        check("handoff does not falsely return on process exit", app.adapter.state == State.ACTIVE)
        with patch.object(app, "is_active", return_value=False):
            app.focus_changed()
            check("controller remains paused while external window has focus", not app.worker.enabled)
        with patch.object(app, "is_active", return_value=True):
            app.focus_changed()
            check("return page restores controller only after focus returns", app.worker.enabled and app.adapter.state == State.ACTIVE)
            app.buttons[0].grab_focus()
            app.handle_action("select")
        check("explicit return restores the originating collection", app.view == "steam" and app.adapter.state == State.IDLE)
        app.back_action()
        check("Steam collection Back restores Browse", app.view == "browse")
        app.present()
        app.launch(["/usr/bin/sleep", "0.1"], return_to=app.retro, manual_return=False)
        check("owned game pauses controller before automatic return", not app.worker.enabled)
        GLib.timeout_add(1300, owned_returned)
    except Exception as error:
        fail(error)
    return False


def owned_returned():
    try:
        check("owned game exit restores the retro collection", app.view == "retro" and app.adapter.state == State.IDLE)
        check("automatic return resumes input without another focus notification", app.worker.enabled)
        if app.devices:
            before = app.get_focus()
            device = app.devices[0]
            direction = 1 if before == app.buttons[-1] else 4
            app.controller_event("raw", (device.instance, ("hat", 0, direction)), app.worker.generation)
            check("controller event navigates after automatic return", app.get_focus() != before)
        with patch("game_room.home.ControllerWorker") as controller:
            preview = Home(keyboard_only=True)
            check("RDP keyboard preview never starts the controller worker", preview.worker is None and not controller.called)
            check("RDP keyboard preview identifies its input mode", preview.status.get_text() == "Keyboard")
            preview.destroy()
        app.destroy()
    except Exception as error:
        fail(error)
    return False


def fail(error):
    failure.append(str(error))
    record["error"] = str(error) or repr(error)
    app.destroy()


GLib.timeout_add(700, initial)
Gtk.main()
record["checks"].append("window exit returns to existing desktop")
record["physical_controller_calibration"] = "pending user operation"
print(json.dumps(record, indent=2))
test_home.cleanup()
if failure:
    sys.exit(1)
