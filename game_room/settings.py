"""This household's Game Room settings: whose it is, what the screens call
things, where games live and the optional PC that streams games.

Stored in ~/.config/game-room/settings.json and chosen in the first-run screen
(Menu → Game Room settings changes them later). Nothing personal lives in the code.
"""
import copy
import json
import os
from pathlib import Path
import pwd
import re

from .storage import load_json, save_json

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path.home() / ".config/game-room"
PATH = CONFIG / "settings.json"
VERSION = 1
DEFAULTS = {
    "version": VERSION,
    # The account that set Game Room up. Only it may play and read these saves;
    # other accounts on the computer are refused until player isolation exists.
    "owner": None,
    "player_name": "",            # Shown in the header; empty uses the account's name.
    "computer_name": "computer",  # "Shut down the computer…", "free on this computer".
    "games_folder": "~/Games/GameRoom",  # PS2/, GameCube/, Dreamcast/, PC/ScummVM/, PC/DOS/
    # Optional streaming PC: {"name": "Game PC", "ssh_host": "<ssh alias>", "hostname": "...", "account": "..."}
    "stream_pc": None,
    # Optional extras, all off until chosen:
    "backup_drive": None,       # A second drive that gets a copy of every save after play, e.g. "/mnt/backup".
    "cloud_copy": None,         # An rclone remote that gets a copy of those backups, e.g. "gdrive:".
    "auto_sleep_minutes": 0,    # Sleep after this many idle minutes on the TV; 0 never sleeps.
}
AUTO_SLEEP_CHOICES = (0, 15, 30, 60, 120)
CLOUD_FOLDER = "Game Room save backups"  # The only folder the cloud copy writes.
SYSTEM_FOLDERS = ("PS2", "GameCube", "Dreamcast", "PC/ScummVM", "PC/DOS")
# Household files kept outside the code: these hold names, approvals and addresses.
PERSONAL_FILES = ("streaming.json", "profiles.json", "steam-games.json", "playtime.json")

_cache = {}


def _path():
    return Path(os.environ.get("GAME_ROOM_SETTINGS", PATH))


def exists():
    return _path().is_file()


def load():
    """Settings merged over the defaults; cached for this process."""
    path = _path()
    key = str(path)
    if key not in _cache:
        values = copy.deepcopy(DEFAULTS)
        try:
            stored = load_json(path, {})
        except ValueError:
            stored = {}
        if isinstance(stored, dict):
            values.update({k: v for k, v in stored.items() if k in DEFAULTS})
        _cache[key] = values
    return _cache[key]


def save(values):
    unknown = set(values) - set(DEFAULTS)
    if unknown:
        raise ValueError("Unknown settings: " + ", ".join(sorted(unknown)))
    merged = {**load(), **values, "version": VERSION}
    validate(merged)
    save_json(_path(), merged)
    _cache.clear()
    return merged


def validate(values):
    if values["owner"] is not None and not re.fullmatch(r"[a-z_][a-z0-9_.-]*\$?", str(values["owner"])):
        raise ValueError("The owner must be an account name.")
    for key in ("player_name", "computer_name"):
        if not isinstance(values[key], str) or len(values[key]) > 40 or "\n" in values[key]:
            raise ValueError(f"{key} must be a short line of text.")
    if not isinstance(values["games_folder"], str) or not values["games_folder"].strip():
        raise ValueError("Choose a games folder.")
    pc = values["stream_pc"]
    if pc is not None:
        if not isinstance(pc, dict) or not isinstance(pc.get("name"), str) or not pc["name"].strip():
            raise ValueError("The streaming PC needs a name.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(pc.get("ssh_host", ""))):
            raise ValueError("The streaming PC needs an SSH host name (letters, digits, . _ -).")
    drive = values["backup_drive"]
    if drive is not None and (not isinstance(drive, str) or not drive.startswith("/") or "\n" in drive
                              or Path(drive) == Path("/")):
        raise ValueError("The backup drive must be the full path of a mounted drive, e.g. /mnt/backup.")
    remote = values["cloud_copy"]
    if remote is not None:
        if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,40}:", remote):
            raise ValueError("The cloud copy needs an rclone remote name ending in a colon, e.g. gdrive:")
        if drive is None:
            raise ValueError("The cloud copy uploads the backup drive's copies; choose a backup drive first.")
    if values["auto_sleep_minutes"] not in AUTO_SLEEP_CHOICES:
        raise ValueError("Auto-sleep must be one of: " + ", ".join(map(str, AUTO_SLEEP_CHOICES)) + " minutes.")


def account():
    return pwd.getpwuid(os.getuid()).pw_name


def owner():
    """The owning account; before setup, whoever is running Game Room."""
    return load()["owner"] or account()


def is_owner(name=None):
    return (name or account()) == owner()


def player_name():
    name = load()["player_name"].strip()
    if name:
        return name
    full = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].strip()
    return full.split()[0] if full else account()


def computer_name():
    return load()["computer_name"].strip() or "computer"


def games_folder():
    return Path(os.path.expanduser(load()["games_folder"]))


def library(system):
    """Folder for one system's games, e.g. library("PS2")."""
    return games_folder() / system


def stream_pc():
    pc = load()["stream_pc"]
    return pc if isinstance(pc, dict) else None


def server_name():
    pc = stream_pc()
    return pc["name"].strip() if pc else "your streaming PC"


def ssh_host():
    pc = stream_pc()
    if not pc:
        raise RuntimeError("No streaming PC is set up.")
    return pc["ssh_host"]


def backup_drive():
    """The drive that keeps save backups, or None when backups are off."""
    drive = load()["backup_drive"]
    return Path(drive) if drive else None


def cloud_remote():
    """The rclone remote for the off-site copy, or None when it is off."""
    return load()["cloud_copy"] if backup_drive() else None


def auto_sleep_minutes():
    return load()["auto_sleep_minutes"]


PSEUDO_FILESYSTEMS = {"autofs", "tmpfs", "devtmpfs", "proc", "sysfs", "cgroup2", "overlay", "squashfs", "fuse.portal",
                      "fuse.gvfsd-fuse", "nsfs", "efivarfs", "ramfs"}


def mounted_drives(mounts=Path("/proc/self/mounts")):
    """Mounted drives a backup could go to: /mnt/…, /media/…, /run/media/… and /srv/…,
    each a separate filesystem from the system disk."""
    found = []
    try:
        lines = Path(mounts).read_text().splitlines()
    except OSError:
        return found
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[2] in PSEUDO_FILESYSTEMS:
            continue
        point = Path(fields[1].replace("\\040", " "))
        if point.parts[1:2] in (("mnt",), ("media",), ("srv",)) or point.parts[1:3] == ("run", "media"):
            if len(point.parts) > 2 and point not in found:
                found.append(point)
    return found


def personal_file(name):
    """A household file in ~/.config/game-room."""
    if name not in PERSONAL_FILES:
        raise ValueError("Not a household file: " + name)
    return CONFIG / name


def load_personal(name, default):
    return load_json(personal_file(name), default)


def steam_games():
    """Steam games on the streaming PC's shelf; ones it no longer has installed are left out."""
    try:
        games = load_personal("steam-games.json", {"games": []}).get("games", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [g for g in games if isinstance(g, dict) and g.get("installed", True) is not False]


def suggested_folders(home=None):
    """Existing folders that already look like a game library, then the default."""
    home = Path(home) if home else Path.home()
    seen, found = set(), []
    for relative in ("RetroGaming/ROMs", "ROMs", "roms", "Games/ROMs", "Games/roms", "Emulation/roms",
                     "Games/GameRoom"):
        folder = home / relative
        if folder.is_dir() and folder.resolve() not in seen and any((folder / s).is_dir() for s in SYSTEM_FOLDERS):
            seen.add(folder.resolve())
            found.append(folder)
    default = Path(os.path.expanduser(DEFAULTS["games_folder"]).replace(str(Path.home()), str(home), 1))
    if default.resolve() not in seen:
        found.append(default)
    return found


def tidy(folder, home=None):
    """Store folders under home as ~/… so the settings move with the account."""
    home = Path(home) if home else Path.home()
    try:
        return "~/" + Path(folder).relative_to(home).as_posix()
    except ValueError:
        return str(folder)


def prepare_folders(folder):
    """Create the system subfolders so it's obvious where games go."""
    for system in SYSTEM_FOLDERS:
        (Path(folder) / system).mkdir(mode=0o755, parents=True, exist_ok=True)


def describe(folder):
    """'PS2 3 · GameCube 1 …' for the folder chooser."""
    counts = []
    for system in SYSTEM_FOLDERS:
        path = Path(folder) / system
        try:
            n = sum(1 for p in path.iterdir() if not p.name.startswith("."))
        except OSError:
            continue
        if n:
            counts.append(f"{system.replace('PC/', '')} {n}")
    return " · ".join(counts) or "empty — folders for each system will be created"


def dump():
    return json.dumps(load(), indent=1)
