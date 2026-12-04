"""Second copy of the save backups in the cloud (Google Drive or any rclone remote).

The storage drive holds the save copies (save_mirror) and the verified
restore versions (save_history). This uploads both to one dedicated cloud
folder, so a failed or replaced drive loses nothing. Only that folder is ever
written; the rest of the cloud drive is untouched.

Each published version goes up as one compressed archive,
archives/<tree>/<owner>/[<game>/]<version>.tar.gz, after its files are checked
against the version's manifest. Uploads only add archives. A cloud archive is
deleted only when the backup drive holds at least MIN_NEWER newer versions of
the same saves, so an empty, new or damaged backup drive can never empty the
cloud copy. The older per-file copy (save-mirror/, backups/) is left as it was.
"""
from datetime import datetime
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time

from . import settings
from .storage import load_backup_status, load_json, save_json

FOLDER = settings.CLOUD_FOLDER
MIN_INTERVAL = 600          # Seconds between automatic uploads after games.
TIMEOUT = 900               # Seconds of rclone time per run; the rest waits for the next run.
LIST_TIMEOUT = 300
ARCHIVES = "archives"
MIN_NEWER = 10              # Matches save_history's 10 automatic versions.
MAX_DELETES = 20            # Per run, so a mistake can only ever cost a few versions.
LOG_LIMIT = 2 * 1024 * 1024
RCLONE_CANDIDATES = (Path.home() / ".local/bin/rclone", Path("/usr/bin/rclone"))
# Both version formats start with a timestamp. Their payloads may contain
# dotfiles. Locks and .pending-* directories live outside published versions.
VERSION_PATHS = {"save-mirror": "/save-mirror/*/[0-9]*",
                 "backups": "/backups/*/*/[0-9]*"}


def rclone():
    for candidate in RCLONE_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("rclone")


def remotes(runner=subprocess.run):
    """rclone remotes already set up for this account ("gdrive:", …); [] without rclone."""
    binary = rclone()
    if not binary:
        return []
    try:
        result = runner([binary, "listremotes"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in result.stdout.splitlines()
            if not result.returncode and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,40}:", line.strip())]


def source(home=None, mount=None):
    return (mount or settings.backup_drive()) / Path(home or Path.home()).name / "GameRoom"


def status_path(home=None):
    return Path(home or Path.home()) / ".config/game-room/cloud-backup-status.json"


def lock_path(home=None):
    return Path(home or Path.home()) / ".config/game-room/cloud-backup.lock"


def last_status(home=None):
    try:
        record = load_backup_status(status_path(home))
    except (OSError, ValueError):
        return "Cloud copy status unknown"
    if not record:
        return "no cloud copy yet"
    when = datetime.fromtimestamp(record["time"]).strftime("%b %d · %H:%M")
    return f"Cloud copy {when} · {record.get('message', '')}".rstrip(" ·")


def busy(home=None):
    """True while an upload holds the lock (the sleep service waits for it)."""
    try:
        fd = os.open(lock_path(home), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def sha256_of(f):
    """hashlib.file_digest arrived in Python 3.11; Ubuntu 22.04 and Mint 21 have 3.10."""
    value = hashlib.sha256()
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        value.update(chunk)
    return value.hexdigest()


def _verified_files(version):
    """The version's payload files when they all match its manifest, else None."""
    manifest, data = version / "manifest.json", version / "data"
    if version.is_symlink() or manifest.is_symlink() or data.is_symlink():
        return None
    try:
        record = load_json(manifest, {})
        hashes = record.get("sha256") if isinstance(record, dict) else None
        if not isinstance(hashes, dict):
            return None
        files = {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file() and not p.is_symlink()}
        if files != hashes.keys():
            return None
        for name in sorted(files):
            with open(data / name, "rb") as f:
                if sha256_of(f) != hashes[name]:
                    return None
        return sorted(files)
    except (OSError, ValueError):
        return None


def local_versions(src, trees):
    """Every published version, by path relative to the storage folder (complete or not)."""
    return sorted(v.relative_to(src).as_posix() for tree in trees
                  for v in src.glob(VERSION_PATHS[tree].lstrip("/")) if v.is_dir())


def pack(src, rel, target):
    """Write one verified version as a .tar.gz. Returns False if it fails verification."""
    version = src / rel
    files = _verified_files(version)
    if files is None:
        return False
    with tarfile.open(target, "w:gz", compresslevel=6) as archive:
        archive.add(version / "manifest.json", "manifest.json", recursive=False)
        for name in files:
            archive.add(version / "data" / name, "data/" + name, recursive=False)
    with open(target, "rb") as f:
        os.fsync(f.fileno())
    return True


def expired(remote, local, min_newer=MIN_NEWER, limit=MAX_DELETES):
    """Cloud archives that may go: absent locally, with min_newer newer local versions of the same saves."""
    present = set(local)
    by_group = {}
    for rel in local:
        group, _, name = rel.rpartition("/")
        by_group.setdefault(group, []).append(name)
    doomed = []
    for archive in sorted(remote):
        if not archive.endswith(".tar.gz"):
            continue
        rel = archive[:-len(".tar.gz")]
        if rel in present:
            continue
        group, _, name = rel.rpartition("/")
        if sum(1 for other in by_group.get(group, ()) if other > name) >= min_newer:
            doomed.append(archive)
    return doomed[:limit]


def _flags():
    # Few, larger uploads; still capped because this remote uses a shared Google quota.
    return ["--tpslimit", "4", "--tpslimit-burst", "4", "--retries", "3",
            "--low-level-retries", "10", "--stats", "0", "--log-level", "INFO"]


def _log(home, argv, result):
    path = Path(home) / ".local/state/game-room/cloud-backup-rclone.log"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            path.replace(path.with_suffix(".log.1"))
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a") as f:
            f.write(f"--- {stamp} {argv[1]} {argv[-1] if argv[1] == 'deletefile' else ''} exit {result.returncode}\n")
            f.write((result.stderr or "")[-20000:])
    except OSError:
        pass


def _failure(result, remote):
    text = result.stderr or ""
    detail = text.strip().splitlines()
    reason = detail[-1][-160:] if detail else f"rclone exit {result.returncode}"
    if "ratelimitexceeded" in text.lower().replace(" ", ""):
        return "Cloud copy busy · saves are safe on the backup drive · upload retries later"
    if "token" in reason.lower() or "auth" in reason.lower():
        return f"Cloud sign-in expired. Run: rclone config reconnect {remote}"
    return "Upload failed · " + reason


def run(home=None, mount=None, force=False, runner=subprocess.run, now=time.time, clock=time.monotonic, remote=None):
    """Upload the backups. Returns a short message ("" when skipped or off)."""
    home = Path(home or Path.home())
    mount, remote = mount or settings.backup_drive(), remote or settings.cloud_remote()
    if mount is None or remote is None:
        return ""
    record = {}
    try:
        record = load_backup_status(status_path(home))
    except (OSError, ValueError):
        pass
    if (not force and record.get("ok") is True
            and 0 <= now() - record["time"] < MIN_INTERVAL):
        return ""
    binary = rclone()
    if not binary:
        return _record(home, "rclone is not installed. Saves were not uploaded.", False, now)
    src = source(home, mount)
    try:
        mounted = mount.is_mount() and mount.stat().st_dev != mount.parent.stat().st_dev
    except OSError:
        mounted = False
    if not mounted or not src.is_dir():
        return _record(home, "Storage drive not mounted. Nothing to upload.", False, now)
    lock_path(home).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path(home), os.O_CREAT | os.O_RDWR, 0o600)
    staging = home / ".cache/game-room/cloud-upload"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ""
        trees = [name for name in VERSION_PATHS
                 if (src / name).is_dir() and not (src / name).is_symlink()]
        if not trees:
            return _record(home, "No backup folders found. Nothing uploaded.", False, now)
        deadline = clock() + TIMEOUT
        remote_root = f"{remote}{FOLDER}/{ARCHIVES}"

        def call(*args, timeout):
            argv = [binary, *args, *_flags()]
            result = runner(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                            timeout=max(1, min(timeout, deadline - clock())))
            _log(home, argv, result)
            return result

        try:
            listing = call("lsf", "-R", "--files-only", "--fast-list", remote_root, timeout=LIST_TIMEOUT)
            if listing.returncode and "directory not found" not in (listing.stderr or "").lower():
                return _record(home, _failure(listing, remote), False, now)
            remote = set() if listing.returncode else {line.strip() for line in listing.stdout.splitlines() if line.strip()}
            local = local_versions(src, trees)
            pending = [rel for rel in reversed(local) if rel + ".tar.gz" not in remote]  # Newest first.
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(mode=0o700, parents=True)
            sent, damaged = 0, []
            for rel in pending:
                if clock() >= deadline:
                    break
                target = staging / "version.tar.gz"
                if not pack(src, rel, target):
                    damaged.append(rel)
                    continue
                result = call("copyto", str(target), f"{remote_root}/{rel}.tar.gz", timeout=TIMEOUT)
                target.unlink()
                if result.returncode:
                    return _record(home, _failure(result, remote), False, now)
                sent += 1
            left = len(pending) - sent - len(damaged)
            if not left:
                for archive in expired(remote, local):
                    if clock() >= deadline:
                        break
                    if call("deletefile", f"{remote_root}/{archive}", timeout=LIST_TIMEOUT).returncode:
                        break  # Keeping an extra old copy is harmless; retry next run.
        except subprocess.TimeoutExpired:
            return _record(home, "Upload took too long; it will retry later.", False, now)
        except OSError as error:
            return _record(home, f"Upload unavailable · {error}", False, now)
        if left:
            return _record(home, f"Upload partly done · {left} backup version(s) left; it will retry later.", False, now)
        if damaged:
            return _record(home, f"Upload incomplete · {len(damaged)} local backup version(s) need repair.", False, now)
        return _record(home, "Save backups uploaded.", True, now)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        os.close(fd)

def _record(home, message, ok, now=time.time):
    try:
        save_json(status_path(home), {"time": now(), "message": message, "ok": ok})
    except OSError:
        pass
    return message


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--with-local-copy", action="store_true",
                        help="Copy saves to the storage drive first (used by the nightly timer)")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    if args.status:
        print(last_status())
        return 0
    if not settings.cloud_remote():
        print("The cloud copy is off (Menu → Game Room settings).")
        return 0
    if args.with_local_copy:
        from . import save_mirror
        local = save_mirror.run()
        if not save_mirror.succeeded(local):
            print(_record(Path.home(), "Upload deferred · " + (local or "Local copy in progress."), False))
            return 1
        print(local)
    message = run(force=True)
    print(message or "Upload already in progress.")
    return 0 if not message or message.startswith("Save backups uploaded") else 1


if __name__ == "__main__":
    sys.exit(main())
