"""Transfer registered remote save directories and verify them at both ends."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import uuid

from . import save_history as store, settings, stream_client

RELATIVE = ".var/app/com.mojang.Minecraft/.minecraft/game-room-rdp-test/saves/Game room RDP verification"
SANDS_RELATIVE = "Games/Heroic/Prince of Persia - The Sands of Time/Profiles"
# The worker has no caller-selectable home, world, game build or restore destination.
WORKER = """
import sys, uuid
from dataclasses import replace
if os.uname().nodename != HOST or pwd.getpwuid(os.getuid()).pw_name != ACCOUNT:
    raise ValueError('Unexpected host or owner')
account = pwd.getpwuid(os.getuid())
path = Path(account.pw_dir) / RELATIVE
jar = Path(account.pw_dir) / '.var/app/com.mojang.Minecraft/.minecraft/versions/26.3/26.3.jar'
game = args.get('game', WORLD)
if game == SANDS:
    installations = Path(account.pw_dir) / '.var/app/com.heroicgameslauncher.hgl/config/heroic/gog_store/installed.json'
    if not any(str(row.get('appName')) == '1207658747' and Path(row['install_path']) == path.parent
               for row in json.loads(installations.read_text())['installed']):
        raise ValueError('The installed game has moved outside the registered save profile.')
    build = 'GOG 1207658747 / ' + digest(path.parent / 'POP.EXE')
    processes = ('PrinceOfPersia.', 'PrinceOfPersia', 'gpp.exe', 'POP.EXE', '-007')
    session = Path('/run/user') / str(account.pw_uid) / 'game-room-stream/heroic-session.json'
    def sands_closed():
        if session.is_file():
            record = json.loads(session.read_text())
            if record.get('appid') == '1207658747' and record.get('start'):
                try:
                    start = (Path('/proc') / str(int(record['pid'])) / 'stat').read_text().rsplit(')',1)[1].split()[19]
                except FileNotFoundError:
                    return
                if start == record['start']:
                    raise ValueError('Close The Sands of Time before accessing its saves.')

else:
    build = 'Minecraft Java 26.3 / ' + digest(jar)
    processes = ('java',)
p = Profile(game, path, build, processes, path.parent / '.game-room-recovery.lock', account.pw_uid, HOST)
def info(p):
    return {name: value[0] for name, value in inventory(p).items()}
def current():
    if game == SANDS:
        sands_closed()
    p.check_destination()
    return info(p) if path.exists() else None
op = args['op']
if op == 'build':
    print(json.dumps(build))
elif op == 'inspect':
    print(json.dumps(dict(files=current(), path=str(path), build=build, owner=p.owner)))
else:
    name = uuid.UUID(args['token']).hex
    stage = path.parent / ('.game-room-restore-' + name)
    with locked(p, allow_missing=True):
        if op == 'stage':
            stage.mkdir(mode=0o700)
        elif op == 'commit':
            if current() != args['before'] or p.build != args['build'] or info(replace(p, source=stage)) != args['after']:
                raise ValueError('World changed during restore')
            p.check_destination()
            rc = ctypes.CDLL(None, use_errno=True).renameat2(-100, os.fsencode(stage), -100, os.fsencode(path), 1 if args['before'] is None else 2)
            if rc:
                raise OSError(ctypes.get_errno(), 'Could not exchange verification worlds')
        elif op != 'discard':
            raise ValueError('Unknown world operation')
        if op in ('commit', 'discard') and stage.exists():
            if stage.is_symlink() or stage.stat().st_uid != p.owner:
                raise ValueError('Unexpected staging owner')
            shutil.rmtree(stage)
    print(json.dumps(str(stage)))
"""


def in_use(config):
    # Java locks session.lock for the lifetime of this specific open world.
    code = """import fcntl,sys
from pathlib import Path
path = Path.home() / sys.argv[1] / 'session.lock'
try:
    with path.open('r+b') as f:
        fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print('open')
except FileNotFoundError:
    pass
"""
    try:
        return stream_client.remote(config, "/usr/bin/python3", "-c", code, RELATIVE, timeout=4).strip() == "open"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def host_name():
    """The streaming PC's own host name, as it reports it: the worker refuses to run anywhere else."""
    pc = settings.stream_pc() or {}
    if not pc.get("hostname"):
        raise ValueError("Set the streaming PC's host name in Game Room settings first.")
    return pc["hostname"]


def host_account():
    return (settings.stream_pc() or {}).get("account") or settings.owner()


def request(config, op, game=store.WORLD, **fields):
    relative = SANDS_RELATIVE if game == store.SANDS else RELATIVE
    program = (Path(store.__file__).read_text() + "\nRELATIVE = " + repr(relative) + "\nHOST = " + repr(host_name())
               + "\nACCOUNT = " + repr(host_account()) + "\nargs = " + repr(dict(op=op, game=game, **fields)) + "\n" + WORKER)
    cmd = ["ssh", "-o", "BatchMode=yes", "-T", "-F", config, settings.ssh_host(), "/usr/bin/python3 -I -"]
    result = subprocess.run(cmd, input=program, text=True, capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError("Save directory unavailable, in use, changed or outside the supported profile.")
    return json.loads(result.stdout)


def transfer(config, files, local, remote, upload=False, game=store.WORLD):
    names = b"\0".join(name.encode() for name in files) + b"\0"
    if not files or not all(store.directory_save_file(game, n) for n in files):
        raise ValueError("Unsupported file in the remote save directory.")
    # rsync runs in a child, so retain the pinned HDD directory via our PID.
    local_arg = str(local).replace("/proc/self/fd/", f"/proc/{os.getpid()}/fd/", 1)
    ends = [local_arg + "/", settings.ssh_host() + ":" + remote + "/"]
    cmd = ["rsync", "-rpt", "--protect-args", "--from0", "--files-from=-",
           "-e", shlex.join(["ssh", "-o", "BatchMode=yes", "-F", config]), "--"]
    subprocess.run(cmd + (ends if upload else ends[::-1]), input=names, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)


def operate(action, version=None, game=store.WORLD):
    if game not in (store.WORLD, store.SANDS):
        raise ValueError("Unknown remote save profile.")
    account = store.pwd.getpwuid(os.getuid())
    if not settings.is_owner(account.pw_name):
        raise ValueError("Only the account that owns Game Room can access this world.")
    expected = str(Path(account.pw_dir) / (SANDS_RELATIVE if game == store.SANDS else RELATIVE))
    config = stream_client.load_json(stream_client.CONFIG, {}).get("ssh_config")
    if action in ("list", "latest"):
        build = ""
        if action == "list" and config:
            try:
                build = request(config, "build", game=game)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # History stays readable when the host build cannot be checked.
        p = store.Profile(game, Path(expected), build, (), Path(), account.pw_uid, host_name())
        with store.history(p) as base:
            return store.read_history(base, p, action)
    if not config:
        raise ValueError(f"Streaming from {settings.server_name()} is unavailable.")
    info = request(config, "inspect", game=game)
    if info["owner"] != account.pw_uid or info["path"] != expected:
        raise ValueError("Unexpected remote save owner or path.")
    p = store.Profile(game, Path(expected), info["build"], (), Path(), account.pw_uid, host_name(), expected)
    with store.history(p) as base, tempfile.TemporaryDirectory(prefix=".world-", dir=base) as folder:
        local = Path(folder)
        p = replace(p, source=local, lock=base / ".world.lock")
        with store.locked(p):
            if info["files"] is not None:
                transfer(config, info["files"], local, expected, game=game)
                if {k: v[0] for k, v in store.inventory(p).items()} != info["files"] or request(config, "inspect", game=game) != info:
                    raise ValueError("Save files changed during transfer.")
            elif action != "restore":
                raise ValueError("Save directory is missing. Choose a verified version to restore.")
            if action in ("auto", "manual"):
                store.snapshot(base, p, action)
                return "Save files verified on the backup HDD."
            if action != "restore":
                raise ValueError("Unknown remote save operation.")
            data = store.verify(base, version, p)
            if data["build"] != p.build:
                raise ValueError("The recorded game build differs.")
            if info["files"] is not None:
                store.snapshot(base, p, "pre-restore")
            token = uuid.uuid4().hex
            stage = request(config, "stage", token=token, game=game)
            try:
                transfer(config, data["sha256"], base / version / "data", stage, upload=True, game=game)
                request(config, "commit", token=token, game=game, before=info["files"], after=data["sha256"], build=p.build)
            except Exception:
                request(config, "discard", token=token, game=game)
                raise
            subject = "world" if game == store.WORLD else "save"
            return (f"{subject.capitalize()} restored on {settings.server_name()}. Previous progress was checkpointed."
                    if info["files"] is not None else f"Missing {subject} restored on {settings.server_name()}.")
