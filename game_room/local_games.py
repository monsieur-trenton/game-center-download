"""Fixed local game adapters with private, separate Game Room save locations."""
import hashlib
import re
import fcntl
import os
from pathlib import Path
import sys
import subprocess
import json
import time

from . import DATA, pads, settings
from .storage import load_json, private_dir, wait_lock

NATIVE = {"apotris", "supertux", "supertuxkart"}  # Installed apps, not ROMs.
GAME_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ROM_PATH = re.compile(r"[A-Za-z0-9 _.,'()!&+\[\]-]+(/[A-Za-z0-9 _.,'()!&+\[\]-]+)+")
CORE = re.compile(r"[a-z0-9_]{1,40}")


def own_entry(game, known):
    """A game from the household's own list: a unique id and, for a ROM, a plain relative path and a core."""
    if not isinstance(game, dict) or not isinstance(game.get("id"), str) or not isinstance(game.get("title"), str):
        return False
    if not GAME_ID.fullmatch(game["id"]) or game["id"] in known:
        return False
    rom, core = game.get("rom"), game.get("core")
    return (isinstance(rom, str) and isinstance(core, str) and ROM_PATH.fullmatch(rom) is not None
            and ".." not in rom.split("/") and CORE.fullmatch(core) is not None)


def catalog(own=None):
    """Game Room's bundled free games, then this household's own games from
    ~/.config/game-room/local-games.json (ROMs they own, with the file and emulator core)."""
    games = list(load_json(DATA / "local-games.json", {"games": []})["games"])
    known = {g["id"] for g in games}
    path = Path(own) if own else settings.CONFIG / "local-games.json"
    try:
        extra = load_json(path, {"games": []}).get("games", [])
    except (OSError, ValueError, AttributeError):
        extra = []
    for game in extra if isinstance(extra, list) else []:
        if own_entry(game, known):
            games.append({"collection": "retro", "kind": "Retro game", "source": "Your own copy", **game})
            known.add(game["id"])
    return games


CATALOG = catalog()
ROM_GAMES = {g["id"]: (g["rom"], g["core"]) for g in CATALOG if g.get("rom") and g.get("core")}
IDS = NATIVE | ROM_GAMES.keys()
CHAMPION_PREFIX = "tg16-champion/"
CHAMPION_DIRECTORY = Path("tg16/champion-collection")
DREAMCAST_PREFIX = "dreamcast/"
def _from_home(folder):
    """Relative to home when inside it, so callers can join it to another home (tests, other accounts)."""
    try:
        return folder.relative_to(Path.home())
    except ValueError:
        return folder


DREAMCAST_DIRECTORY = _from_home(settings.library("Dreamcast"))
DREAMCAST_EXTENSIONS = {".cdi", ".chd", ".cue", ".gdi", ".m3u"}
PERFORMANCE_CONFIG = DATA / "retro-performance.cfg"
# Preserve bottom B for SNES/GBA/Mega Drive and N64 (RetroPad B is N64 A).
# NES, Game Boy and TG16 use the previously accepted bottom primary button.
BOTTOM_B_CORES = {"snes9x", "mgba", "genesis_plus_gx", "mupen64plus_next"}


def pad_defaults(core_name):
    """The private launch profile and its read-only guide use the same initial bindings."""
    values = {
        "input_joypad_driver": "udev", "input_player1_joypad_index": "0",
        "input_player1_a_btn": "2" if core_name in BOTTOM_B_CORES else "1",
        "input_player1_b_btn": "1" if core_name in BOTTOM_B_CORES else "2",
        "input_player1_x_btn": "3", "input_player1_y_btn": "0", "input_player1_start_btn": "9",
        "input_player1_select_btn": "8", "input_player1_l_btn": "4", "input_player1_r_btn": "5",
        "input_player1_up_btn": "h0up", "input_player1_down_btn": "h0down",
        "input_player1_left_btn": "h0left", "input_player1_right_btn": "h0right",
        "input_menu_toggle_gamepad_combo": "7", "input_quit_gamepad_combo": "0",
    }
    if core_name == "flycast":
        values.update(input_player1_x_btn="0", input_player1_y_btn="3")
    return values


def champion_games(home=None):
    home = Path(home) if home else Path.home()
    directory = home / ".local/share/game-room/content" / CHAMPION_DIRECTORY
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(
        (path.name for path in directory.iterdir()
         if path.suffix.casefold() == ".pce" and not path.is_symlink() and path.is_file()),
        key=str.casefold,
    )


def dreamcast_games(home=None):
    library = (Path(home) if home else Path.home()) / DREAMCAST_DIRECTORY
    if not library.is_dir():
        return []
    root = library.resolve()
    images = [path for path in library.rglob("*")
              if path.suffix.casefold() in DREAMCAST_EXTENSIONS and path.is_file()
              and not path.is_symlink() and path.resolve().is_relative_to(root)]
    # A playlist lists its discs; show the playlist once instead of every disc.
    members = set()
    for playlist in (path for path in images if path.suffix.casefold() == ".m3u"):
        try:
            lines = playlist.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#"):
                members.add((playlist.parent / line).resolve())
    return sorted((path.relative_to(library) for path in images if path.resolve() not in members),
                  key=lambda path: str(path).casefold())


DISC_TAG = re.compile(r"\s*\((?:disc|disk|cd)\s*\d+\)", re.IGNORECASE)


def dreamcast_storage_key(filename):
    """Saves are shared by every disc of one game: keyed by the game's folder,
    or for a loose image by its name without a "(Disc N)" tag."""
    filename = Path(filename)
    group = filename.parent if filename.parent != Path(".") else Path(DISC_TAG.sub("", filename.stem))
    return DREAMCAST_PREFIX + hashlib.sha256(os.fsencode(group)).hexdigest()


def migrate_dreamcast_storage(data, filename):
    """Move a save folder made by the earlier per-disc layout to the shared key."""
    legacy = data / (DREAMCAST_PREFIX + hashlib.sha256(os.fsencode(filename)).hexdigest())
    shared = data / dreamcast_storage_key(filename)
    if legacy == shared or shared.exists() or legacy.is_symlink() or not legacy.is_dir():
        return
    shared.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.rename(legacy, shared)
    config = shared / "retroarch.cfg"
    if config.is_file():
        # Saved paths point inside the old folder.
        config.write_text(config.read_text().replace(str(legacy), str(shared)))
        config.chmod(0o600)


def prepare(game, home=None):
    home = Path(home) if home else Path.home()
    base = home / ".local/share/game-room"
    content = base / "content"
    storage_key = game
    rom_spec = ROM_GAMES.get(game)
    if game.startswith(CHAMPION_PREFIX):
        filename = game.removeprefix(CHAMPION_PREFIX)
        if filename not in champion_games(home):
            raise ValueError("Choose a game from the TurboGrafx-16 Champion Collection.")
        rom_spec = (CHAMPION_DIRECTORY / filename, "mednafen_pce_fast")
    elif game.startswith(DREAMCAST_PREFIX):
        filename = Path(game.removeprefix(DREAMCAST_PREFIX))
        if filename not in dreamcast_games(home):
            raise ValueError("Choose a disc image from the Dreamcast library.")
        content = home / DREAMCAST_DIRECTORY
        rom_spec = (filename, "flycast")
        # Keep filenames intact on disk and out of quoted RetroArch config values.
        # Every disc of one game shares a memory card (VMU) and settings.
        storage_key = dreamcast_storage_key(filename)
        migrate_dreamcast_storage(private_dir(private_dir(home / ".local/share/game-room") / "local-data"), filename)
    elif game not in IDS:
        raise ValueError("Unknown local game.")
    private_dir(base)
    data = private_dir(base / "local-data")
    env = dict(os.environ)
    if game == "apotris":
        env["XDG_DATA_HOME"] = str(data)
        folder = base / "apps/apotris-4.2.0"
        executable = folder / "Apotris"
        if not executable.is_file():
            raise FileNotFoundError("Apotris has not been installed for this account.")
        return [str(executable)], env, folder
    if game == "supertux":
        saves = private_dir(data / "supertux")
        return ["flatpak", "run", f"--filesystem={data}", "org.supertuxproject.SuperTux",
                "--fullscreen", "--userdir", str(saves)], env, None
    if game == "supertuxkart":
        config = private_dir(data / "supertuxkart")
        return ["flatpak", "run", f"--filesystem={data}", f"--env=SUPERTUXKART_SAVEDIR={config}",
                "net.supertuxkart.SuperTuxKart", "--fullscreen", "--screensize=1920x1080",
                "--disable-dynamic-lights", "--shadows=0", "--disable-mlaa"], env, None
    relative, core_name = rom_spec
    rom = content / relative
    core = home / f".var/app/org.libretro.RetroArch/config/retroarch/cores/{core_name}_libretro.so"
    if not rom.is_file() or not core.is_file():
        raise FileNotFoundError("The game file or emulator core is missing for this account.")
    folder = private_dir(data / storage_key)
    saves, states = private_dir(folder / "saves"), private_dir(folder / "states")
    config = folder / "retroarch.cfg"
    if not config.exists():
        values = {"config_save_on_exit": "true", "video_fullscreen": "true", "menu_driver": "ozone",
                  "assets_directory": "/app/share/libretro/assets", "menu_scale_factor": "1.25",
                  **pad_defaults(core_name),
                  "rgui_show_start_screen": "false", "menu_pause_libretro": "true",
                  "savefile_directory": str(saves), "savestate_directory": str(states),
                  "core_options_path": str(folder / "core-options.cfg"),
                  "content_history_path": str(folder / "history.lpl"),
                  "screenshot_directory": str(private_dir(folder / "screenshots"))}
        if core_name in {"mupen64plus_next", "flycast"}:
            values.update({"input_player1_l_x_plus_axis": "+0", "input_player1_l_x_minus_axis": "-0",
                           "input_player1_l_y_plus_axis": "+1", "input_player1_l_y_minus_axis": "-1",
                           "input_player1_l2_btn": "6",
                           "system_directory": str(private_dir(folder / "system"))})
        if core_name == "mupen64plus_next":
            values.update({"input_player1_r_x_plus_axis": "+2", "input_player1_r_x_minus_axis": "-2",
                           "input_player1_r_y_plus_axis": "+3", "input_player1_r_y_minus_axis": "-3"})
        if core_name == "flycast":
            values.update({"input_player1_r2_btn": "7",
                           "runtime_log_directory": str(private_dir(folder / "runtime-logs"))})
        with config.open("x") as output:
            for key, value in values.items():
                output.write(f'{key} = "{value}"\n')
        config.chmod(0o600)
    menu = folder / "game-room-menu.cfg"
    menu_values = {"menu_swap_ok_cancel_buttons": "true" if core_name in BOTTOM_B_CORES else "false",
                   # Resume: save automatically on quit, continue automatically next time.
                   # This uses its own ".state.auto" file, never a numbered slot.
                   "savestate_auto_save": "true", "savestate_auto_load": "true",
                   "savestate_thumbnail_enable": "true",
                   "quick_menu_show_resume_content": "true", "quick_menu_show_save_load_state": "true",
                   "menu_show_quit_retroarch": "true", "libretro_info_path": "/app/share/libretro/info"}
    if game == "tetris" and env.get("DISPLAY", "").split(".")[0] == ":0" and env.get("XRDP_SESSION") != "1":
        # The 64 ms request yields only 48 ms of PulseAudio buffering on this TV.
        # A 192 ms request yields 116 ms, enough for a full 64 ms HDMI block plus headroom.
        menu_values["audio_latency"] = "192"
    for key in ("quick_menu_show_controls", "quick_menu_show_options", "quick_menu_show_cheats",
                "quick_menu_show_shaders", "quick_menu_show_information", "quick_menu_show_restart_content",
                "quick_menu_show_close_content", "quick_menu_show_take_screenshot", "quick_menu_show_replay",
                "quick_menu_show_start_recording", "quick_menu_show_start_streaming",
                "quick_menu_show_add_to_favorites", "quick_menu_show_add_to_playlist",
                "quick_menu_show_reset_core_association", "quick_menu_show_set_core_association",
                "quick_menu_show_save_content_dir_overrides", "quick_menu_show_save_core_overrides",
                "quick_menu_show_save_game_overrides", "menu_show_load_core", "menu_show_load_content",
                "menu_show_overlays", "menu_show_latency", "menu_show_rewind",
                "menu_show_load_disc", "menu_show_dump_disc", "menu_show_online_updater",
                "menu_show_core_updater", "menu_show_information", "menu_show_help",
                "menu_show_configurations", "menu_show_restart_retroarch", "menu_show_reboot",
                "menu_show_shutdown", "content_show_settings", "content_show_history",
                "desktop_menu_enable", "ui_companion_enable", "ui_companion_start_on_boot",
                "content_show_favorites", "content_show_explore", "content_show_images",
                "content_show_music", "content_show_video", "content_show_netplay",
                "content_show_playlists", "content_show_playlist_tabs"):
        menu_values[key] = "false"
    menu.write_text("".join(f'{key} = "{value}"\n' for key, value in menu_values.items()))
    menu.chmod(0o600)
    # Apply the launcher's player order using RetroArch's device indices.
    players = folder / "game-room-players.cfg"
    player_values = pads.retroarch_players(core_name, BOTTOM_B_CORES)
    players.write_text("".join(f'{key} = "{value}"\n' for key, value in player_values.items()))
    players.chmod(0o600)
    filesystem = [f"--filesystem={data}", f"--filesystem={rom.parent}:ro"]
    if core_name == "flycast":
        filesystem = ["--nofilesystem=host", "--nofilesystem=home",
                      f"--filesystem={folder}", f"--filesystem={content}:ro"]
    return ["flatpak", "run", *filesystem,
            f"--filesystem={PERFORMANCE_CONFIG}:ro", "org.libretro.RetroArch", "--config", str(config),
            "--appendconfig", str(PERFORMANCE_CONFIG) + "|" + str(menu) + "|" + str(players), "--fullscreen",
            # FCEUmm's Auto device is 1; its explicit Gamepad subclass is 513.
            # Auto failed with this controller/ROM; the live Gamepad test passed.
            "--device=1:" + ("513" if core_name == "fceumm" else "1"),
            # Player 2 (a second controller) uses the same pad type.
            "--device=2:" + ("513" if core_name == "fceumm" else "1"),
            "-L", str(core), str(rom)], env, None


def retro_paths(game, home=None):
    """(save folder, ROM path) for a RetroArch game, without creating anything."""
    home = Path(home) if home else Path.home()
    data = home / ".local/share/game-room/local-data"
    if game.startswith(CHAMPION_PREFIX):
        rom = home / ".local/share/game-room/content" / CHAMPION_DIRECTORY / game.removeprefix(CHAMPION_PREFIX)
        return data / game, rom
    if game.startswith(DREAMCAST_PREFIX):
        filename = Path(game.removeprefix(DREAMCAST_PREFIX))
        return data / dreamcast_storage_key(filename), home / DREAMCAST_DIRECTORY / filename
    if game in ROM_GAMES:
        return data / game, home / ".local/share/game-room/content" / ROM_GAMES[game][0]
    return None, None


def resume_state(game, home=None):
    """The automatic resume point for a RetroArch game, or None."""
    folder, rom = retro_paths(game, home)
    if folder is None or not (folder / "states").is_dir():
        return None
    filename = rom.stem + ".state.auto"
    matches = [path for path in (folder / "states").rglob("*.state.auto")
               if path.name == filename and path.is_file() and not path.is_symlink()]
    return max(matches, key=lambda path: path.stat().st_mtime) if matches else None


def resume_picture(state):
    picture = state.with_name(state.name + ".png") if state else None
    return picture if picture and picture.is_file() else None


def start_over(game, home=None, now=None):
    """Set the resume point aside (kept, never deleted) so the game starts fresh."""
    state = resume_state(game, home)
    if state is None:
        return None
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    kept = state.with_name(f"{state.name}.before-start-over-{stamp}")
    os.rename(state, kept)
    picture = state.with_name(state.name + ".png")
    if picture.is_file():
        os.rename(picture, kept.with_name(kept.name + ".png"))
    return kept


def main():
    if len(sys.argv) != 2:
        sys.exit("Choose one Game Room local game.")
    try:
        command, env, cwd = prepare(sys.argv[1])
        if sys.argv[1] in ROM_GAMES or sys.argv[1].startswith((CHAMPION_PREFIX, DREAMCAST_PREFIX)):
            if sys.argv[1] == "super-mario-bros-3":
                # Serialize this slot's recovery operations with the emulator session.
                lock = (Path(command[command.index("--config") + 1]).parent / "session.lock").open("a")
                # An automatic backup may still hold this briefly after the last session.
                wait_lock(lock, 20, "The last session's save backup is still finishing. Try again in a moment.")
            from .retro_display import open_mode_monitor, wait_with_mode_guard
            connection = open_mode_monitor(env)
            log = Path(command[command.index("--config") + 1]).with_name("display-guard.jsonl")
            def note(message):
                with log.open("a") as output:
                    output.write(json.dumps({"time": time.time(), "event": message}) + "\n")
                log.chmod(0o600)
            try:
                child = subprocess.Popen(command, env=env)
            except OSError:
                if connection is not None:
                    connection.close()
                raise
            sys.exit(wait_with_mode_guard(child, env, connection, note))
        if cwd:
            os.chdir(cwd)
        os.execvpe(command[0], command, env)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
