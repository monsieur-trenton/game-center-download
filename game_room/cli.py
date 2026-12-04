"""The game-room command: opens Game Room, and runs its helpers.

    game-room                     Open Game Room (same options as before: --fullscreen, --calibrate, …)
    game-room doctor              Check this computer for what Game Room needs
    game-room <helper> [options]  Run one of the helpers below

Shortcuts, autostart entries and timers call this command, so nothing written
to the desktop depends on where Game Room happens to be installed.
"""
import importlib
import os
import shlex
from pathlib import Path
import subprocess
import sys

from . import PACKAGE

# name: (module, what it does). Each module's main() reads its own options from sys.argv.
HELPERS = {
    "play": ("game_room.home", "Open Game Room (the default)"),
    "doctor": ("game_room.doctor", "Check this computer for what Game Room needs"),
    "install-startup": ("game_room.install_startup", "Add or remove the login startup, shortcuts and backup timer"),
    "fetch-covers": ("game_room.fetch_covers", "Download box art for the games on your shelves"),
    "install-playtime": ("game_room.install_playtime", "Parental controls: daily playtime for children (with sudo)"),
    "install-parent-controls": ("game_room.install_parent_controls", "Parental controls: the parent PIN (with sudo)"),
    "setup-streaming": ("game_room.stream_setup", "Stream Steam games from a more powerful PC on your network"),
    "startup": ("game_room.startup", "Open Game Room once on a local login (--autostart, --open, --check)"),
    "local-game": ("game_room.local_games", "Start one bundled or local game by its id"),
    "tv-guard": ("game_room.tv_guard", "Keep the TV's mode and sound steady while logged in"),
    "auto-sleep": ("game_room.auto_sleep", "Sleep after the idle time chosen in settings"),
    "cloud-backup": ("game_room.cloud_backup", "Copy save backups to the drive and the cloud copy"),
    "steam-idle": ("game_room.steam_idle_tray", "Tuck Steam away when no game is running"),
    "display-awake": ("game_room.display_awake", "Keep the TV from blanking during a local login"),
}
# A git checkout carries this launcher; an installed package runs through its own Python.
CHECKOUT_LAUNCHER = PACKAGE.parent / "tools/game-room"


def command(*args):
    """The full command that runs `game-room <args>` from any process, desktop entry or timer."""
    if CHECKOUT_LAUNCHER.is_file():
        return [str(CHECKOUT_LAUNCHER), *args]
    # sys.executable is the venv's python; resolving it would leave the venv.
    return [sys.executable, "-m", "game_room", *args]


def sudo_hint(*args):
    """The exact command to run a helper as root, for messages: sudo's PATH may not include ~/.local/bin."""
    return "sudo " + shlex.join(command(*args))


def ui_scale(env=None):
    """GTK reads GDK_SCALE once at start, so the TV's scale is measured in a separate process."""
    env = os.environ if env is None else env
    if env.get("GDK_SCALE"):
        return env["GDK_SCALE"]
    try:
        result = subprocess.run([sys.executable, "-m", "game_room.display"], cwd=str(PACKAGE.parent),
                                capture_output=True, text=True, timeout=20)
        scale = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        scale = ""
    return scale if scale.isdigit() else "1"


def usage():
    width = max(map(len, HELPERS))
    return (__doc__.split("\n\n", 2)[1] + "\n\nHelpers:\n"
            + "\n".join(f"  {name.ljust(width)}  {text}" for name, (_, text) in HELPERS.items()))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    name = argv.pop(0) if argv and argv[0] in HELPERS else "play"
    if argv and not argv[0].startswith("-") and name == "play":
        print(f"game-room: no helper called {argv[0]!r}.\n\n{usage()}", file=sys.stderr)
        return 2
    if name == "play":
        os.environ["GDK_SCALE"] = ui_scale()
    module = importlib.import_module(HELPERS[name][0])
    sys.argv = [f"game-room {name}" if name != "play" else "game-room", *argv]
    result = module.main()
    return result if isinstance(result, int) else 0
