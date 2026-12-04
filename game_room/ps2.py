"""PlayStation 2 disc library and Game Room's user-local PCSX2 profile."""
import argparse
import fcntl
import os
from pathlib import Path
import subprocess
import time
import zipfile

from . import pads, settings
from .audio_output import tv_output
from .retro_display import open_mode_monitor, wait_with_mode_guard
from .storage import create_ini, ensure_ini_default, load_json, private_dir, retarget_ini, save_json

APP = "net.pcsx2.PCSX2"
BASE = Path.home() / ".local/share/game-room/ps2"
LIBRARY = settings.library("PS2")
EXTENSIONS = {".iso", ".chd", ".bin", ".img", ".mdf", ".gz", ".cso", ".zso"}


def games(library=None):
    library = LIBRARY if library is None else Path(library)
    if not library.is_dir():
        return []
    root = library.resolve()
    return sorted(
        (path for path in library.rglob("*")
         if path.suffix.casefold() in EXTENSIONS and path.is_file() and path.resolve().is_relative_to(root)),
        key=lambda path: str(path.relative_to(library)).casefold(),
    )


def prepare(base=None, library=None):
    base = private_dir(BASE if base is None else base)
    library = private_dir(LIBRARY if library is None else library)
    bios = private_dir(base / "bios")
    # PCSX2 appends its own subdirectory to the -datapath argument.
    inis = private_dir(private_dir(base / "PCSX2") / "inis")
    pad = {
        "Cross": "FaceSouth", "Circle": "FaceEast", "Square": "FaceWest", "Triangle": "FaceNorth",
        "Up": "DPadUp", "Down": "DPadDown", "Left": "DPadLeft", "Right": "DPadRight",
        "Start": "Start", "Select": "Back",
        "L1": "LeftShoulder", "R1": "RightShoulder", "L2": "+LeftTrigger", "R2": "+RightTrigger",
        "L3": "LeftStick", "R3": "RightStick",
        "LUp": "-LeftY", "LDown": "+LeftY", "LLeft": "-LeftX", "LRight": "+LeftX",
        "RUp": "-RightY", "RDown": "+RightY", "RLeft": "-RightX", "RRight": "+RightX",
    }
    create_ini(inis / "PCSX2.ini", {
        "UI": {"SettingsVersion": "1", "SetupWizardIncomplete": "false", "ConfirmShutdown": "false"},
        "Folders": {"Bios": str(bios)},
        "GameList": {"RecursivePaths": str(library)},
        # PCSX2's GSRendererType::OGL is 12.
        "EmuCore/GS": {"Renderer": "12", "upscale_multiplier": "1"},
        "InputSources": {"SDL": "true"},
        "Pad1": {"Type": "DualShock2", **{key: "SDL-0/" + value for key, value in pad.items()}},
        "Hotkeys": {"OpenPauseMenu": "SDL-0/Back & SDL-0/Start"},
        # Resume: closing the game (pause menu or Game Room's exit prompt) saves
        # "<serial> (<crc>).resume.p2s"; the next launch continues from it.
        "EmuCore": {"SaveStateOnShutdown": "true"},
    })
    ensure_ini_default(inis / "PCSX2.ini", "EmuCore", "SaveStateOnShutdown", "true")
    return base


def use_player_one(base=None, record=None):
    """Point player 1's PS2 pad (and the pause-menu shortcut) at the controller used to choose the game."""
    players = pads.players(record or pads.RECORD)
    index = pads.sdl_index(players[0]["path"]) if players else None
    if index is None:
        return False
    ini = (BASE if base is None else Path(base)) / "PCSX2/inis/PCSX2.ini"
    changed = retarget_ini(ini, "Pad1", r"\bSDL-\d+/", f"SDL-{index}/")
    return retarget_ini(ini, "Hotkeys", r"\bSDL-\d+/", f"SDL-{index}/") or changed


def _index(base):
    return base / "resume-index.json"


def _relative(image, library):
    return Path(image).resolve().relative_to(Path(library).resolve()).as_posix()


def resume_state(image, base=None, library=None):
    """The resume point PCSX2 saved when this disc last closed, or None."""
    base = BASE if base is None else Path(base)
    library = LIBRARY if library is None else Path(library)
    try:
        name = load_json(_index(base), {}).get(_relative(image, library))
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(name, str) or "/" in name or not name.endswith(".resume.p2s"):
        return None
    state = base / "PCSX2/sstates" / name
    return state if state.is_file() and not state.is_symlink() else None


def remember_resume(image, started, base=None, library=None):
    """After a session: link this disc to the resume point PCSX2 just wrote."""
    base = BASE if base is None else Path(base)
    library = LIBRARY if library is None else Path(library)
    folder = base / "PCSX2/sstates"
    fresh = [path for path in folder.glob("*.resume.p2s")
             if path.is_file() and not path.is_symlink() and path.stat().st_mtime >= started - 1]
    if not fresh:
        return None
    state = max(fresh, key=lambda path: path.stat().st_mtime)
    index = load_json(_index(base), {})
    index = index if isinstance(index, dict) else {}
    index[_relative(image, library)] = state.name
    save_json(_index(base), index)
    return state


def resume_picture(state, base=None):
    """PCSX2 stores a screenshot inside each state (a zip); extract it once for the game page."""
    if state is None:
        return None
    base = BASE if base is None else Path(base)
    picture = private_dir(base / "resume-pictures") / (state.name + ".png")
    try:
        if not picture.is_file() or picture.stat().st_mtime < state.stat().st_mtime:
            with zipfile.ZipFile(state) as archive:
                data = archive.read("Screenshot.png")
            picture.write_bytes(data)
        return picture
    except (OSError, KeyError, zipfile.BadZipFile):
        return None


def start_over(image, base=None, library=None, now=None):
    """Set the resume point aside (kept, never deleted) so the disc boots fresh."""
    state = resume_state(image, base, library)
    if state is None:
        return None
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    kept = state.with_name(f"{state.name}.before-start-over-{stamp}")
    os.rename(state, kept)
    return kept


def command(image=None, base=None, library=None, fullscreen=True, state=None):
    base = BASE if base is None else Path(base)
    library = LIBRARY if library is None else Path(library)
    args = ["flatpak", "run", "--user", "--nofilesystem=host", "--nofilesystem=home",
            f"--filesystem={base}", f"--filesystem={library}:ro", APP,
            "-datapath", str(base)]
    if image is not None:
        path = Path(image).resolve()
        if path not in {game.resolve() for game in games(library)}:
            raise ValueError("Choose a supported disc image from the PlayStation 2 library.")
        args += ["-batch", "-fastboot"]
        if state is not None:
            args += ["-statefile", str(state)]
        args += ["-bigpicture", "-fullscreen"] if fullscreen else ["-nofullscreen"]
        args += ["--", str(path)]
    return args


def launch(image=None):
    base = private_dir(BASE)
    with (base / "session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("PCSX2 is already open from Game Room. Close it before reopening.")
        prepare()
        use_player_one()
        env = tv_output(os.environ, require_hdmi=False)
        remote = env.get("XRDP_SESSION") == "1"
        args = command(image, fullscreen=not remote,
                       state=resume_state(image) if image is not None else None)
        if remote:
            args[3:3] = ["--nodevice=all", "--device=dri"]
        connection = open_mode_monitor(env) if image is not None else None
        try:
            with (base / "launcher.log").open("w") as log:
                child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=log)
        except OSError:
            if connection is not None:
                connection.close()
            raise
        started = time.time()
        code = wait_with_mode_guard(child, env, connection)
        if image is not None:
            try:
                remember_resume(image, started)
            except (OSError, ValueError):
                pass  # The disc still plays; it just starts fresh next time.
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", nargs="?")
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    try:
        if args.prepare:
            print(prepare())
            return 0
        return launch(args.image)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
