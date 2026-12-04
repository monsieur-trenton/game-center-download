"""Resolve private shelf IDs through the same catalog used by the game browser."""
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import pwd
import re
import sys
import time

from . import cli, gamecube, local_games, pc_classics, ps2, settings, stream_client
from .storage import load_json, quarantine, save_json

STREAM = {"steam": "Steam for streaming", "minecraft": "Minecraft",
          "modrinth": "Modrinth · Minecraft mods", "curseforge": "CurseForge · Minecraft modpacks"}


def stream_allowed(config, username):
    """Streaming is on only for the owner, after the streaming PC passed its checks."""
    pc = settings.stream_pc()
    if not pc or not settings.is_owner(username) or not isinstance(config, dict):
        return False
    profile, host = config.get("diagnostic_profile"), config.get("host")
    return (isinstance(profile, dict) and isinstance(host, dict)
            and host.get("inventory_verified") is True
            and profile.get("client_os_user") == username
            and profile.get("host_os_user") == pc.get("account", username)
            and profile.get("user_reported_playback_verified") is True) or steam_setup_verified(config, username, pc)


def steam_setup_verified(config, username, pc):
    """Set up with game-room setup-streaming, which checks the PC and its Steam before recording this."""
    setup = config.get("steam_setup")
    return (isinstance(setup, dict) and setup.get("verified") is True
            and setup.get("client_os_user") == username and setup.get("host_os_user") == pc.get("account"))


def streaming_ready():
    try:
        return stream_allowed(settings.load_personal("streaming.json", {}), settings.account())
    except (OSError, ValueError):
        return False


class Shelf:
    def __init__(self, base):
        self.path = base / f"library-{os.getuid()}.json"

    def read(self):
        empty = {"owner": os.getuid(), "favorites": {}, "recent": {}}
        try:
            data = load_json(self.path, empty)
        except ValueError:
            data = None
        if (not isinstance(data, dict) or data.get("owner") != os.getuid()
                or any(not isinstance(data.get(k), dict) or
                       not all(isinstance(v, str) for v in data[k].values()) for k in ("favorites", "recent"))):
            # Keep the damaged index for inspection and start a fresh one, so
            # Favorites and Recently played keep working.
            quarantine(self.path)
            return empty
        played = data.get("played")
        if not isinstance(played, dict) or not all(type(v) in (int, float) for v in played.values()):
            data["played"] = {}
        return data

    def update(self, collection, key, title, remove=False):
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read()
            entries = data[collection]
            entries.pop(key, None)
            if not remove:
                entries = {key: title, **entries}
            data[collection] = dict(list(entries.items())[:24]) if collection == "recent" else entries
            if collection == "recent" and not remove:
                data["played"][key] = time.time()
            # Keep play times only for games still on a shelf.
            keep = set(data["recent"]) | set(data["favorites"])
            data["played"] = {k: v for k, v in data["played"].items() if k in keep}
            save_json(self.path, data)


def contained(root, relative, extensions):
    path = Path(relative)
    candidate = root / path
    if (not relative or path.is_absolute() or path.as_posix() != relative or ".." in path.parts
            or path.suffix.lower() not in extensions or candidate.resolve() != root.resolve() / path
            or candidate.is_symlink() or not candidate.is_file()):
        raise ValueError("Game media unavailable. Check its library or mount.")
    return candidate


# Exit controls, named both ways: Select/Start as games call them, and the
# numbers printed on the Logitech Dual Action (SDL buttons 8 and 9).
PS2_EXIT = ("To exit: press Select + Start together (9 + 10 on the Logitech), then choose Close Game. "
            "Save in the game first; closing doesn't save.")
GAMECUBE_EXIT = ("To exit: hold Select (9 on the Logitech) for two seconds. "
                 "Save in the game first; exiting doesn't save.")
SCUMMVM_EXIT = ("To exit: press Start (10 on the Logitech) for the game menu, then Save and Quit. "
                "A clicks, B right-clicks, and the left stick moves the pointer.")
DOS_EXIT = ("To exit: hold Select + Start together (9 + 10 on the Logitech) for three seconds, then choose Quit game. "
            "Save in the game first. Most DOS games also need a keyboard.")
RETROARCH_EXIT = ("To exit: hold Start (10 on the Logitech) for two seconds, go Back to the main menu "
                  "and choose Quit. Save in the game first.")


@dataclass(frozen=True)
class Entry:
    title: str
    detail: str
    argv: list
    game: bool = True


def resolve(key):
    """Never execute a command or open an absolute path from the preferences."""
    if not isinstance(key, str) or "\x00" in key:
        raise ValueError("Unknown game ID.")
    if not settings.is_owner():
        raise ValueError("Game Room on this computer belongs to another account.")
    kind, _, name = key.partition(":")
    home = Path.home()
    data = home / ".local/share/game-room"
    python = [sys.executable, "-m"]
    from . import heroic
    if kind == "stream" and heroic.valid(name):
        if not streaming_ready() or not stream_client.configured():
            raise ValueError(f"Streaming from {settings.server_name()} isn't set up yet.")
        title = heroic.cached().get(name[4:])
        if not title:
            raise ValueError(f"Install this title in Heroic on {settings.server_name()}.")
        played = load_json(heroic.BASE / (name + ".json"), {}).get("streamed")
        detail = (f"Streamed on this {settings.computer_name()}." if played
                  else f"Installed on {settings.server_name()}. First stream pending.")
        return Entry(title, detail + " Save and quit in the game. Hold Select to disconnect.", stream_client.command(name))
    if kind == "stream" and name in STREAM:
        if not streaming_ready():
            raise ValueError(f"Streaming from {settings.server_name()} isn't set up yet.")
        if name == "steam":
            cmd = python + ["game_room.steam_session"]
            detail = "Choose the streaming host in Steam’s run-location menu. Save and quit in the game."
        else:
            if not stream_client.configured():
                raise ValueError(f"Streaming from {settings.server_name()} is unavailable.")
            cmd = stream_client.command(name)
            detail = (f"Save and quit on {settings.server_name()}. "
                      "Holding Back / Select disconnects and leaves the host application open.")
        return Entry(STREAM[name], detail, cmd, False)
    if kind == "steam":
        for game in settings.steam_games():
            if game["appid"] == name and re.fullmatch(r"[1-9][0-9]*", name):
                if not streaming_ready():
                    raise ValueError(f"Streaming from {settings.server_name()} isn't set up yet.")
                return Entry(game["title"], f"Choose Stream from {settings.server_name()} on the Steam game page. "
                             "Save and quit on the host.",
                             python + ["game_room.steam_session", "--stream", name])
    if kind == "pc":
        sub, _, folder_name = name.partition("/")
        folder = pc_classics.contained(sub, folder_name)
        if sub == "dos":
            pc_classics.dos_start(folder)  # Refuse before launch when the start program is unclear.
        return Entry(folder.name, SCUMMVM_EXIT if sub == "scummvm" else DOS_EXIT,
                     python + ["game_room.pc_classics", sub, folder.name])
    if kind in ("gamecube", "ps2"):
        adapter = gamecube if kind == "gamecube" else ps2
        image = contained(adapter.LIBRARY, name, adapter.EXTENSIONS)
        detail = (GAMECUBE_EXIT if kind == "gamecube" else PS2_EXIT)
        title = image.stem
        if kind == "gamecube" and gamecube.has_nkit_suffix(image):
            title = Path(title).stem
            detail += " NKit loading can be slow and save-state compatibility is limited."
        return Entry(title, detail, python + ["game_room." + kind, str(image)])
    if kind == "local":
        detail = "Save and quit through the game menu to return here."
        if name in local_games.ROM_GAMES or name.startswith((local_games.CHAMPION_PREFIX, local_games.DREAMCAST_PREFIX)):
            detail = RETROARCH_EXIT
        if name.startswith(local_games.CHAMPION_PREFIX):
            rel = name.removeprefix(local_games.CHAMPION_PREFIX)
            if "/" in rel:
                raise ValueError("Unknown Champion Collection title.")
            title = contained(data / "content" / local_games.CHAMPION_DIRECTORY, rel, {".pce"}).stem
        elif name.startswith(local_games.DREAMCAST_PREFIX):
            title = contained(home / local_games.DREAMCAST_DIRECTORY, name.removeprefix(local_games.DREAMCAST_PREFIX),
                              local_games.DREAMCAST_EXTENSIONS).stem
        else:
            catalog = local_games.CATALOG
            title = next((g["title"] for g in catalog if g["id"] == name), None)
            if title is None or name not in local_games.IDS:
                raise ValueError("This game is no longer registered.")
            if name in local_games.ROM_GAMES:
                relative, core = local_games.ROM_GAMES[name]
                contained(data / "content", relative, {Path(relative).suffix.lower()})
                if not (home / f".var/app/org.libretro.RetroArch/config/retroarch/cores/{core}_libretro.so").is_file():
                    raise ValueError("Emulator core unavailable.")
            elif name == "apotris" and not (data / "apps/apotris-4.2.0/Apotris").is_file():
                raise ValueError("Apotris is unavailable.")
            elif name in ("supertux", "supertuxkart"):
                app = {"supertux": "org.supertuxproject.SuperTux", "supertuxkart": "net.supertuxkart.SuperTuxKart"}[name]
                if not any((p / "app" / app / "current/active").exists() for p in
                           (home / ".local/share/flatpak", Path("/var/lib/flatpak"))):
                    raise ValueError("Game unavailable in the installed Flatpak libraries.")
        return Entry(title, detail, cli.command("local-game", name))
    raise ValueError("This entry is no longer available.")
