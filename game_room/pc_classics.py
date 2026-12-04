"""Classic PC games: ScummVM adventures and DOS games in DOSBox Staging.

Put each game in its own folder:
  <games folder>/PC/ScummVM/<Title>/   ScummVM detects the game itself.
  <games folder>/PC/DOS/<Title>/       The one .EXE/.COM/.BAT in the folder runs,
                                           or the file named in game-room-start.txt.
Game folders are mounted read-only. Settings and saves live in Game Room's
private profile (~/.local/share/game-room/pc), which the save backup copies.
"""
import argparse
import fcntl
import os
from pathlib import Path
import re
import subprocess

from . import pads, settings
from .audio_output import tv_output
from .storage import create_ini, private_dir

SCUMMVM_APP = "org.scummvm.ScummVM"
DOSBOX_APP = "io.github.dosbox-staging"
BASE = Path.home() / ".local/share/game-room/pc"
LIBRARY = settings.library("PC")
KINDS = {"scummvm": "ScummVM", "dos": "DOS"}
START_FILE = "game-room-start.txt"
DOS_PROGRAMS = {".exe", ".com", ".bat"}
NOT_THE_GAME = re.compile(r"^(setup|install|uninst|uninstal|config|setsound|sound|readme|dos4gw|go32)", re.I)


def folder_for(kind, library=None):
    return (LIBRARY if library is None else Path(library)) / KINDS[kind]


def games(library=None):
    """[(kind, folder)] sorted by title; only real folders directly inside the library."""
    found = []
    for kind in KINDS:
        root = folder_for(kind, library)
        if root.is_dir():
            found += [(kind, path) for path in root.iterdir()
                      if path.is_dir() and not path.is_symlink() and not path.name.startswith(".")]
    return sorted(found, key=lambda item: item[1].name.casefold())


def contained(kind, name, library=None):
    """The game folder for a library key, refusing anything outside the library."""
    if kind not in KINDS or not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise ValueError("Unknown PC game.")
    root = folder_for(kind, library)
    folder = root / name
    if folder.is_symlink() or not folder.is_dir() or folder.resolve().parent != root.resolve():
        raise ValueError("PC game folder unavailable. Check the PC library.")
    return folder


def dos_start(folder):
    """The program to run: game-room-start.txt if present, else the only candidate."""
    chosen = folder / START_FILE
    if chosen.is_file():
        name = chosen.read_text().strip()
        if not name or "/" in name or "\\" in name or Path(name).suffix.casefold() not in DOS_PROGRAMS:
            raise ValueError(f"{START_FILE} must name one .EXE, .COM or .BAT file in the game folder.")
        if not (folder / name).is_file():
            raise ValueError(f"{name} from {START_FILE} is not in the game folder.")
        return name
    candidates = sorted(path.name for path in folder.iterdir()
                        if path.is_file() and path.suffix.casefold() in DOS_PROGRAMS
                        and not NOT_THE_GAME.match(path.stem))
    if len(candidates) != 1:
        raise ValueError(f"Choose the start program: put its file name in {START_FILE} in the game folder.")
    return candidates[0]


def prepare(base=None):
    base = private_dir(BASE if base is None else base)
    scummvm = private_dir(base / "scummvm")
    private_dir(scummvm / "saves")
    create_ini(scummvm / "scummvm.ini", {"scummvm": {
        "fullscreen": "true", "aspect_ratio": "true", "filtering": "true",
        "subtitles": "true", "speech_mute": "false", "confirm_exit": "false",
        "gui_return_to_launcher_at_exit": "false",
        "savepath": str(scummvm / "saves"),
        # Couch controls: Start opens the game menu (Save, Load, Quit); A clicks,
        # B right-clicks; the left stick moves the pointer.
        "keymap_global_MENU": "C+F5 JOY_START",
        "keymap_engine-default_LCLK": "MOUSE_LEFT JOY_A",
        "keymap_engine-default_RCLK": "MOUSE_RIGHT JOY_B",
    }})
    dosbox = private_dir(base / "dosbox")
    private_dir(dosbox / "saves")
    create_ini(dosbox / "game-room.conf", {
        "sdl": {"fullscreen": "true", "output": "opengl"},
        "dosbox": {"startup_verbosity": "quiet"},
        "joystick": {"joysticktype": "auto", "timed": "true"},
        "render": {"aspect": "true"},
    })
    return base


def _sandbox(app, base, folder):
    return ["flatpak", "run", "--user", "--nofilesystem=host", "--nofilesystem=home",
            f"--filesystem={base}", f"--filesystem={folder.resolve()}:ro", app]


def command(kind, folder, base=None, fullscreen=True, joystick=None):
    base = BASE if base is None else Path(base)
    folder = Path(folder)
    if kind == "scummvm":
        scummvm = base / "scummvm"
        return _sandbox(SCUMMVM_APP, scummvm, folder) + [
            f"--config={scummvm / 'scummvm.ini'}", f"--savepath={scummvm / 'saves'}",
            f"--logfile={scummvm / 'scummvm.log'}",
            "--fullscreen" if fullscreen else "--no-fullscreen",
            # ScummVM listens to one controller: the one used to choose the game.
            *([f"--joystick={joystick}"] if joystick is not None else []),
            f"--path={folder.resolve()}", "--auto-detect"]
    if kind == "dos":
        dosbox = base / "dosbox"
        saves = dosbox / "saves" / folder.name
        start = dos_start(folder)
        quoted = lambda path: '"' + str(path) + '"'
        return _sandbox(DOSBOX_APP, dosbox, folder) + [
            "--noprimaryconf", "--nolocalconf", "--conf", str(dosbox / "game-room.conf"),
            *(["--fullscreen"] if fullscreen else []),
            # The game folder stays read-only; files the game writes (saves,
            # settings) land in its private overlay folder.
            "-c", f"mount c {quoted(folder.resolve())}",
            "-c", f"mount -t overlay c {quoted(saves)}",
            # A .BAT started without CALL never returns, so DOSBox would stay open.
            "-c", "c:", "-c", ("call " + start) if start.casefold().endswith(".bat") else start, "--exit"]
    raise ValueError("Unknown PC game kind.")


def launch(kind, name):
    base = prepare()
    folder = contained(kind, name)
    if kind == "dos":
        private_dir(base / "dosbox/saves" / folder.name)
    with (base / "session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A PC game is already open from Game Room. Close it before opening another.")
        env = tv_output(os.environ, require_hdmi=False)
        players = pads.players()
        args = command(kind, folder, base, fullscreen=env.get("XRDP_SESSION") != "1",
                       joystick=pads.sdl_index(players[0]["path"]) if players else None)
        with (base / "launcher.log").open("w") as log:
            return subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("kind", nargs="?", choices=sorted(KINDS))
    parser.add_argument("name", nargs="?")
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    try:
        if args.prepare or not args.kind:
            print(prepare())
            return 0
        return launch(args.kind, args.name)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
