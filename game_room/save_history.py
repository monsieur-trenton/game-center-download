"""Verified, owner-scoped save versions on the mounted storage disk."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time


def wait_lock(fd, seconds, message):
    # Kept local: this module is also sent to the streaming PC as a standalone script.
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise BlockingIOError(message) from None
            time.sleep(0.2)

NES = "super-mario-bros-3-state-0"
GCI = "twilight-princess-gci"
WORLD = "minecraft-verification-world"
SANDS = "sands-of-time-profiles"
VERSION = re.compile(r"[0-9]{20}-[0-9a-f]{32}")
STATE_NAME = "Super Mario Bros. 3 (USA) (Rev 1).state"
# Each GCI has its own six-byte game/maker ID. Raw shared cards have no adapter.
GCI_ID = b"GZ2E01"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else hash_stream(f)


def hash_stream(f):
    value = hashlib.sha256()
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        value.update(chunk)
    return value.hexdigest()


def unlinked_path(path):
    """Permit our pinned directory fd, reject symlinks in every child component."""
    if path.parts[:4] == ("/", "proc", "self", "fd") and len(path.parts) >= 5 and path.parts[4].isdecimal():
        anchor = Path(*path.parts[:5])
        relative = path.relative_to(anchor)
        return ".." not in relative.parts and all(not child.is_symlink()
                for child in (anchor.joinpath(*relative.parts[:i]) for i in range(1, len(relative.parts) + 1)))
    return path.resolve(strict=True) == path


def checked_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or not unlinked_path(path)):
        raise ValueError("Unexpected file type, owner or link in save data.")
    return info


def closed(names):
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid == os.getuid() and (proc / "comm").read_text().strip() in names:
                raise ValueError("Close the affected game before accessing its saves.")
        except (FileNotFoundError, ProcessLookupError):
            continue


@dataclass(frozen=True)
class Profile:
    game: str
    source: Path
    build: str
    processes: tuple
    lock: Path
    owner: int
    origin: str = "local"
    recorded_source: str = ""
    missing_gci: bool = False

    @property
    def location(self):
        return self.recorded_source or str(self.source)

    def check_destination(self):
        parent = self.source.parent
        if (self.owner != os.getuid() or not parent.is_dir() or not unlinked_path(parent)
                or parent.stat().st_uid != self.owner or self.source.is_symlink()):
            raise ValueError("Unexpected save destination.")
        closed(self.processes)

    def check(self):
        if self.owner != os.getuid() or not unlinked_path(self.source):
            raise ValueError("Unexpected save owner or path.")
        closed(self.processes)
        if self.game == GCI:
            with self.source.open("rb") as stream:
                header = stream.read(64)
            if header[:6] != GCI_ID or len(header) != 64 or self.source.stat().st_size != 64 + int.from_bytes(header[56:58], "big") * 8192:
                raise ValueError("This GCI does not match the Twilight Princess save profile.")

    def files(self):
        if self.game not in (WORLD, SANDS):
            return {"save": self.source}
        if not self.source.is_dir() or (self.game == WORLD and not (self.source / "level.dat").is_file()):
            raise ValueError("Verification world unavailable.")
        result = {}
        for folder, dirs, files in os.walk(self.source, onerror=raise_error):
            for name in dirs + files:
                path = Path(folder) / name
                if path.is_symlink() or path.lstat().st_uid != self.owner:
                    raise ValueError("Unexpected link or owner in verification world.")
            for name in files:
                path = Path(folder) / name
                relative = path.relative_to(self.source).as_posix()
                if self.game == WORLD and relative == "session.lock":
                    continue
                if not directory_save_file(self.game, relative):
                    raise ValueError("Unrecognized file in the save directory.")
                result[relative] = path
        if self.game == SANDS and not any("/" in name for name in result):
            raise ValueError("Create a player profile in The Sands of Time before making a backup.")
        return result


def directory_save_file(game, name):
    if game == WORLD:
        return world_file(name)
    if game != SANDS or not isinstance(name, str):
        return False
    parts = name.split("/")
    return (1 <= len(parts) <= 3 and all(p not in ("", ".", "..") and not p.startswith(".")
            and not any(ord(c) < 32 or c == chr(92) for c in p) for p in parts)
            and Path(name).suffix.lower() in (".dat", ".sav"))


def raise_error(error):
    raise error


def world_file(name):
    return bool(re.fullmatch(
        r"level\.dat(?:_old)?|icon\.png|players/(?:stats|advancements)/[a-f0-9-]{36}\.json|"
        r"players/data/[a-f0-9-]{36}\.dat(?:_old)?|data/minecraft/[a-z0-9_]+\.dat|"
        r"dimensions/minecraft/(?:overworld|the_nether|the_end)/(?:"
        r"(?:region|entities|poi)/r\.-?\d+\.-?\d+\.mca|data/minecraft/[a-z0-9_]+\.dat)", name))


def profile(game):
    account = pwd.getpwuid(os.getuid())
    from .settings import is_owner  # Local import: the streaming PC runs this file without the package.
    if not is_owner(account.pw_name):
        raise ValueError("Save recovery is only for the account that owns Game Room.")
    home = Path(account.pw_dir)
    root = home / ".local/share/game-room"
    if game == NES:
        source = root / "local-data/super-mario-bros-3/states/FCEUmm" / STATE_NAME
        from .game_guides import retro_profile
        _, initial, settings, _ = retro_profile("super-mario-bros-3", home)
        state_dir = Path(settings.get("savestate_directory", "")).expanduser()
        if (initial or state_dir != source.parents[1] or settings.get("sort_savestates_enable", "true") != "true"
                or settings.get("sort_savestates_by_content_enable", "false") != "false"):
            raise ValueError("The active RetroArch profile does not use the registered state directory.")
        core = home / ".var/app/org.libretro.RetroArch/config/retroarch/cores/fceumm_libretro.so"
        commit = flatpak_commit("org.libretro.RetroArch")
        return Profile(game, source, f"RetroArch {commit} / FCEUmm {digest(core)}", ("retroarch",),
                       source.parents[2] / "session.lock", account.pw_uid)
    if game == GCI:
        base = root / "gamecube"
        from .game_guides import ini
        user = base / "User"
        config = ini([user / "Config/Dolphin.ini", *(user / "GameSettings" / (name + ".ini")
                      for name in ("G", "GZ2", "GZ2E01", "GZ2E01r0"))])
        if (config.get("Core", "SlotA", fallback="8") != "8" or
                any(config.get("Core", key, fallback="") for key in ("GCIPathA", "GCIPathAOverride"))):
            raise ValueError("The active memory-card settings require review. Only the individual USA GCI is supported.")
        card = user / "GC/USA/Card A"
        matches = []
        for item in card.glob("*.gci"):
            checked_file(item)
            with item.open("rb") as f:
                if f.read(6) == GCI_ID:
                    matches.append(item)
        if len(matches) > 1:
            raise ValueError("A single Twilight Princess USA GCI is required. Shared cards are unavailable.")
        return Profile(game, matches[0] if matches else card / "GZ2E01.gci", "Dolphin " + flatpak_commit("org.DolphinEmu.dolphin-emu"),
                       ("dolphin-emu",), base / "session.lock", account.pw_uid, missing_gci=not matches)
    raise ValueError("Unsupported local save adapter.")


def flatpak_commit(app):
    return subprocess.check_output(["flatpak", "info", "--user", "--show-commit", app],
                                   text=True, timeout=5).strip()


def inventory(profile):
    profile.check()
    result = {}
    for name, path in profile.files().items():
        before = checked_file(path)
        value = digest(path)
        after = checked_file(path)
        def identity(info):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        if identity(before) != identity(after):
            raise ValueError("Save changed while reading.")
        result[name] = (value, identity(after))
    return result


@contextmanager
def history(p, mount=None):
    """Pin the mounted filesystem with an open fd before creating any folders."""
    from .settings import backup_drive
    mount = mount or backup_drive()
    if mount is None:
        raise ValueError("Save history needs a backup drive. Choose one in Menu → Game Room settings.")
    if not mount.is_mount() or mount.is_symlink():
        raise ValueError("Backup HDD unavailable.")
    fd = os.open(mount, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        device = os.fstat(fd).st_dev
        if device == mount.parent.stat().st_dev or device != mount.stat().st_dev:
            raise ValueError("Backup HDD unavailable.")
        if p.owner != os.getuid() or p.game not in (NES, GCI, WORLD, SANDS):
            raise ValueError("Unknown profile or owner.")
        home_folder = pwd.getpwuid(p.owner).pw_name  # The drive's folder for this account, made by its owner.
        for name in (home_folder, "GameRoom", "backups", str(p.owner), p.game):
            if name != home_folder:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != p.owner or info.st_dev != device or (name != home_folder and info.st_mode & 0o077):
                raise ValueError("Unexpected backup directory permissions or mount.")
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


@contextmanager
def locked(p, allow_missing=False):
    fd = os.open(p.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        wait_lock(fd, 15, "The game is still closing or another backup is running. Try again in a moment.")
        if allow_missing and not p.source.exists():
            p.check_destination()
        else:
            p.check()
        yield
    finally:
        os.close(fd)


def verify(base, version, p):
    if not VERSION.fullmatch(version):
        raise ValueError("Unknown save version.")
    folder = base / version
    manifest = folder / "manifest.json"
    checked_file(manifest)
    if digest(manifest)[:32] != version.split("-")[1]:
        raise ValueError("Save manifest checksum mismatch.")
    data = json.loads(manifest.read_text())
    source_matches = data["source"] == p.location
    if p.game == GCI and p.missing_gci:
        recorded = Path(data["source"])
        source_matches = (recorded.parent == p.source.parent and recorded.suffix.lower() == ".gci"
                          and recorded.as_posix() == data["source"])
    if (data["owner"] != p.owner or data["game"] != p.game or not source_matches
            or data["origin"] != p.origin or data["type"] not in ("auto", "manual", "pre-restore")):
        raise ValueError("Save manifest does not match the recorded owner and game.")
    hashes = data["sha256"]
    if not isinstance(hashes, dict) or not hashes or (p.game not in (WORLD, SANDS) and set(hashes) != {"save"}):
        raise ValueError("Unexpected save manifest files.")
    for name, value in hashes.items():
        if p.game in (WORLD, SANDS) and not directory_save_file(p.game, name):
            raise ValueError("Path outside the verification world.")
        file = folder / "data" / name
        checked_file(file)
        if digest(file) != value:
            raise ValueError("Save payload checksum mismatch.")
    if {f.relative_to(folder / "data").as_posix() for f in (folder / "data").rglob("*") if not f.is_dir()} != set(hashes):
        raise ValueError("Unexpected backup payload.")
    datetime.fromisoformat(data["created"])
    if not isinstance(data["build"], str):
        raise ValueError("Unknown save build.")
    return data


def compatible(p, data):
    """Whether a recorded backup can be restored into the current emulator build.

    GameCube GCI files are a fixed memory-card format, independent of the Dolphin
    release. RetroArch save states depend on the emulator core, not on the
    RetroArch frontend commit, so only the recorded FCEUmm core must match.
    """
    recorded = data.get("build") if isinstance(data, dict) else None
    if not isinstance(recorded, str):
        return False
    if p.game == GCI and recorded.startswith("Dolphin ") and p.build.startswith("Dolphin "):
        return True
    if p.game == NES:
        def core(build):
            _, _, value = build.partition(" / FCEUmm ")
            return value
        if core(recorded) and core(p.build):
            return core(recorded) == core(p.build)
    return recorded == p.build


def entries(base, p):
    for version in versions(base):
        try:
            yield version, verify(base, version, p)
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            yield version, None


def read_history(base, profile, action):
    records = entries(base, profile)
    if action == "latest":
        return next((metadata for _, metadata in records if metadata is not None), None)
    # Mark each verified version so the menu offers Restore only where it can succeed.
    return [(version, None if metadata is None else dict(metadata, restorable=compatible(profile, metadata)))
            for version, metadata in records]


def versions(base):
    return sorted((v.name for v in base.iterdir() if VERSION.fullmatch(v.name)), reverse=True)


def sync_copy(source, dest):
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with source.open("rb") as src, dest.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        shutil.copyfileobj(src, out)
        out.flush()
        os.fsync(out.fileno())


def snapshot(base, p, kind="auto"):
    before = inventory(p)
    hashes = {k: v[0] for k, v in before.items()}
    existing = versions(base)
    if existing and kind == "auto":
        prev = next(entries(base, p))[1]
        if prev and prev["sha256"] == hashes and prev["build"] == p.build:
            time.sleep(.15)
            if inventory(p) != before:
                raise ValueError("Save changed during comparison.")
            return existing[0]
    stage = Path(tempfile.mkdtemp(prefix=".pending-", dir=base))
    try:
        for name, src in p.files().items():
            dest = stage / "data" / name
            sync_copy(src, dest)
            if digest(dest) != hashes[name]:
                raise ValueError("Save changed during copy.")
        time.sleep(.15)
        if inventory(p) != before:
            raise ValueError("Save changed. Retry after the game has closed.")
        manifest = stage / "manifest.json"
        with manifest.open("x") as f:
            json.dump(dict(owner=p.owner, game=p.game, source=p.location, origin=p.origin,
                           build=p.build, type=kind, sha256=hashes, created=datetime.now(timezone.utc).isoformat()), f)
            f.flush()
            os.fsync(f.fileno())
        version = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f") + "-" + digest(manifest)[:32]
        stage.rename(base / version)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    auto = []
    for v, record in entries(base, p):
        if record and record["type"] == "auto":
            auto.append(v)
    for old in auto[10:]:
        shutil.rmtree(base / old)
    return version


def restore(base, version, p):
    """Called with the profile lock held, after single-action parent approval."""
    data = verify(base, version, p)
    if not compatible(p, data):
        raise ValueError("This backup was made with a different emulator build. Restore is unavailable.")
    if p.missing_gci:
        from dataclasses import replace
        p = replace(p, source=Path(data["source"]))
    p.check_destination()
    current = inventory(p) if p.source.exists() else None
    checkpoint = snapshot(base, p, "pre-restore") if current is not None else None
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=p.source.parent) as temp:
        dest = Path(temp) / "replacement"
        for name, value in data["sha256"].items():
            f = dest / name if p.game in (WORLD, SANDS) else dest
            sync_copy(base / version / "data" / name, f)
            if digest(f) != value:
                raise ValueError("Restore verification failed. Current save preserved.")
        if p.game == GCI:
            from dataclasses import replace
            replace(p, source=dest).check()
        p.check_destination()
        if (inventory(p) if p.source.exists() else None) != current:
            raise ValueError("Current save changed. Recovery checkpoint retained.")
        if p.game in (WORLD, SANDS) or current is None:
            # For an absent slot RENAME_NOREPLACE refuses a concurrent new save.
            # Exchange whole trees in one operation. A failed exchange leaves both intact.
            rc = ctypes.CDLL(None, use_errno=True).renameat2(-100, os.fsencode(dest), -100, os.fsencode(p.source), 1 if current is None else 2)
            if rc:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
        else:
            os.replace(dest, p.source)
    return checkpoint
