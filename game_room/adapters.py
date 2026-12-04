"""Launch without shells, global key grabs, or killing existing applications."""
import enum
import shutil
import subprocess


def steam_game_command(appid):
    if not isinstance(appid, str) or not appid.isascii() or not appid.isdigit() or int(appid) <= 0:
        raise ValueError("Steam game IDs must be positive decimal numbers.")
    return ["steam", "-applaunch", appid]


class State(str, enum.Enum):
    IDLE = "idle"
    STARTING = "starting"
    ACTIVE = "active"
    RETURNING = "returning"
    FAILED = "failed"


class LaunchAdapter:
    def __init__(self, notify=lambda state, detail: None):
        self.notify = notify
        self.state = State.IDLE
        self.process = None
        self.manual_return = False
        self.confirmed_exit = False
        self.steam_card = False
        self.quit_requested = False  # Set by Game Room's hold-to-exit prompt.

    def transition(self, state, detail=""):
        self.state = state
        self.notify(state, detail)

    def start(self, argv, manual_return=False):
        if self.state not in (State.IDLE, State.FAILED):
            raise RuntimeError("Finish the active application before starting another.")
        self.confirmed_exit = False
        self.quit_requested = False
        self.steam_card = bool(argv and argv[1:4] == ["-m", "game_room.steam_session", "--stream"])
        self.transition(State.STARTING)
        if not argv or not shutil.which(argv[0]):
            self.transition(State.FAILED, "Application is missing. Set it up before launching.")
            return False
        try:
            self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True)
        except OSError as error:
            self.transition(State.FAILED, str(error))
            return False
        self.manual_return = manual_return
        self.transition(State.ACTIVE)
        return True

    def check(self):
        if self.state != State.ACTIVE or self.process is None:
            return False
        code = self.process.poll()
        if code is None:
            return True
        if self.steam_card and code == 20:
            self.finish()
        elif self.steam_card and code == 24:
            self.transition(State.FAILED, "Steam is still starting. Wait a moment, then open the game again.")
        elif self.steam_card and code == 23:
            self.transition(State.FAILED, f"That {settings.server_name()} session has ended.")
        elif self.steam_card and code in (21, 22):
            self.transition(State.FAILED, f"Steam on {settings.server_name()} isn't ready yet. It starts when you choose a Steam game and takes about a minute; try again shortly." if code == 21
                            else f"This game is unavailable in {settings.server_name()}’s Steam libraries.")
        elif code != 0 and self.quit_requested:
            # Closed through Game Room's exit prompt, even if the emulator
            # reports a signal exit: a normal return, not a failure.
            self.confirmed_exit = True
            self.finish()
        elif code != 0:
            self.transition(State.FAILED, f"Application exited with status {code}. Retry or go Back.")
        elif not self.manual_return:
            self.confirmed_exit = True
            self.finish()
        # Steam and Flatpak can hand off to an existing process. An exited launcher
        # is not proof that Big Picture, a game, or save synchronization has ended.
        return False

    def finish(self):
        self.transition(State.RETURNING)
        self.process = None
        self.transition(State.IDLE)


def retro_command():
    # Resolve only the current user's Flatpak installation; never borrow another account's
    # install or home when later running under another Linux account.
    if shutil.which("retroarch"):
        return ["retroarch"]
    if shutil.which("flatpak"):
        result = subprocess.run(["flatpak", "info", "org.libretro.RetroArch"],
                                capture_output=True, timeout=5)
        if result.returncode == 0:
            return ["flatpak", "run", "org.libretro.RetroArch"]
    return ["retroarch"]


def steam_link_available():
    if not shutil.which("flatpak"):
        return False
    try:
        return subprocess.run(["flatpak", "info", "com.valvesoftware.SteamLink"],
                              capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
