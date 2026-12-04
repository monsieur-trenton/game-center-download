"""Copy every local game's saves to the backup drive after play.

This is a safety net for games without a verified restore profile: SNES
battery saves, other RetroArch states, PCSX2 memory cards, Dolphin cards and
Dreamcast VMUs. It only copies; restoring is a manual file copy back
(see docs/RECOVERY.md). Each run creates a dated version when anything
changed. Unchanged files are hard links to the previous version, so many
versions cost little space.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time

from . import settings
from .storage import load_backup_status, save_json

OFF = "Save backups are off · choose a backup drive in Menu → Game Room settings."
KEEP = 30
MAX_FILE = 256 * 1024**2
SKIP_DIRS = {"screenshots", "runtime-logs", "Cache", "cache", "Shaders", "logs", "Logs"}
SKIP_SUFFIXES = {".lock", ".log"}
# Relative to the player's home. Saves stay where the games expect them.
SOURCES = (
    ".local/share/game-room/local-data",
    ".local/share/game-room/ps2/PCSX2/memcards",
    ".local/share/game-room/ps2/PCSX2/sstates",
    ".local/share/game-room/gamecube/User/GC",
    ".local/share/game-room/gamecube/User/StateSaves",
    ".local/share/game-room/pc/scummvm/saves",
    ".local/share/game-room/pc/dosbox/saves",
)
VERSION_FORMAT = "%Y%m%dT%H%M%S%fZ"


def status_path(home=None):
    return (Path(home) if home else Path.home()) / ".config/game-room/save-mirror-status.json"


def backup_drive_mounted(mount=None):
    """True only for a real separate filesystem, never the empty mount point.
    False when no backup drive is chosen."""
    mount = mount or settings.backup_drive()
    if mount is None:
        return False
    try:
        return (mount.is_mount() and not mount.is_symlink()
                and mount.stat().st_dev != mount.parent.stat().st_dev)
    except OSError:
        return False


def last_status(home=None):
    try:
        record = load_backup_status(status_path(home))
    except (OSError, ValueError):
        return "last save copy unknown"
    if not record:
        return "no save copy yet"
    when = datetime.fromtimestamp(record["time"]).strftime("%b %d · %H:%M")
    return f"last save copy {when} · {record.get('message', '')}".rstrip(" ·")


def collect(home):
    """Map 'source-index/relative/path' to its absolute file, skipping links."""
    def scan_failed(error):
        raise error

    files = {}
    for index, relative in enumerate(SOURCES):
        root = home / relative
        try:
            mode = root.lstat().st_mode
        except FileNotFoundError:
            continue  # This emulator may never have been used.
        if not stat.S_ISDIR(mode):
            continue
        for folder, dirs, names in os.walk(root, onerror=scan_failed):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (Path(folder) / d).is_symlink()]
            for name in names:
                path = Path(folder) / name
                if path.suffix in SKIP_SUFFIXES or name.startswith(".pending-"):
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
                    continue
                files[f"{index}/{path.relative_to(root).as_posix()}"] = path
    return files


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def destination(home, mount=None):
    mount = mount or settings.backup_drive()
    if mount is None:
        raise ValueError(OFF)
    if not backup_drive_mounted(mount):
        raise ValueError("Backup drive not mounted. Saves were not copied.")
    target = mount / Path(home).name / "GameRoom/save-mirror" / str(os.getuid())
    for folder in reversed([target, *target.parents]):
        if folder == mount or not folder.is_relative_to(mount):
            continue
        if folder.is_symlink():
            raise ValueError(f"Unexpected link in the backup path: {folder}")
        if not folder.exists():
            folder.mkdir(mode=0o700)
        if folder.stat().st_uid != os.getuid():
            raise ValueError(f"Backup folder belongs to another user: {folder}")
    return target


def versions(target):
    return sorted((p for p in target.iterdir()
                   if not p.is_symlink() and p.is_dir() and not p.name.startswith(".")
                   and (p / "manifest.json").is_file()),
                  key=lambda p: p.name)


def reusable_files(version, hashes):
    """Check the stored bytes before reporting success or linking them into another copy."""
    try:
        previous = json.loads((version / "manifest.json").read_text())
    except (OSError, ValueError):
        previous = None
    old = previous.get("sha256") if isinstance(previous, dict) else None
    if not isinstance(old, dict):
        return set(), False
    verified = set()
    for key, value in hashes.items():
        if old.get(key) == value:
            path = version / "data" / key
            try:
                if path.resolve() == path.absolute() and path.is_file() and digest(path) == value:
                    verified.add(key)
            except (OSError, RuntimeError):
                continue  # An unreadable prior copy can be rebuilt from the live save.
    return verified, old == hashes and len(verified) == len(hashes)


def run(home=None, mount=None, keep=KEEP, now=None):
    """Copy changed saves into a new version. Returns a short status message
    ("" when backups are off or another copy is already running)."""
    home = Path(home) if home else Path.home()
    mount = mount or settings.backup_drive()
    if mount is None:
        return ""
    try:
        target = destination(home, mount)
    except (OSError, ValueError) as error:
        message = str(error)
        _record(home, message, ok=False)
        return message
    lock = os.open(target / ".mirror.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ""  # Another copy is running and will include these saves.
        files = collect(home)
        hashes = {key: digest(path) for key, path in files.items()}
        existing = versions(target)
        reusable, unchanged = reusable_files(existing[-1], hashes) if existing else (set(), False)
        if unchanged:
            message = f"Saves unchanged · {len(hashes)} files already on the backup drive."
            _record(home, message)
            return message
        stamp = datetime.fromtimestamp(now if now is not None else time.time(), timezone.utc)
        stage = Path(tempfile.mkdtemp(prefix=".pending-", dir=target))
        try:
            for key, value in hashes.items():
                dest = stage / "data" / key
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                linked = False
                if key in reusable:
                    try:
                        os.link(existing[-1] / "data" / key, dest)
                        linked = True
                    except OSError:
                        pass
                if not linked:
                    shutil.copy2(files[key], dest)
                    if digest(dest) != value:
                        raise ValueError("A save changed while it was copied. It will be copied next time.")
            manifest = {"owner": os.getuid(), "created": stamp.isoformat(),
                        "sources": list(SOURCES), "sha256": hashes}
            with (stage / "manifest.json").open("x") as f:
                json.dump(manifest, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            stage.rename(target / stamp.strftime(VERSION_FORMAT))
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        for leftover in target.glob(".pending-*"):
            if leftover.is_dir() and time.time() - leftover.stat().st_mtime > 3600:
                shutil.rmtree(leftover, ignore_errors=True)
        for old_version in versions(target)[:-keep]:
            shutil.rmtree(old_version)
        changed = len(hashes) - len(reusable)
        message = f"Saves copied to the backup drive · {changed} changed of {len(hashes)} files."
        _record(home, message)
        return message
    except (OSError, ValueError) as error:
        message = "Save copy pending · " + str(error)
        _record(home, message, ok=False)
        return message
    finally:
        os.close(lock)


def _record(home, message, ok=True):
    try:
        save_json(status_path(home), {"time": time.time(), "message": message, "ok": ok})
    except OSError:
        pass


def succeeded(message):
    return message.startswith(("Saves copied", "Saves unchanged"))


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="List saved versions instead of copying")
    args = parser.parse_args(argv)
    if args.list:
        try:
            target = destination(Path.home())
        except (OSError, ValueError) as error:
            print(error)
            return 1
        for version in versions(target):
            print(version)
        return 0
    message = run()
    print(message)
    return 0 if succeeded(message) else 1


if __name__ == "__main__":
    sys.exit(main())
