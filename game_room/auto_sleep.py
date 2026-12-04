"""Put the computer to sleep after the idle minutes chosen in Game Room settings (off by default).

Runs in the local TV session only. Sleep happens only when every one of these
is true for the whole idle period:
  - no keyboard, mouse or controller input
  - no game, stream or other Game Room launch is active
  - nothing is playing audio
  - nobody is connected remotely (RDP, SSH, VS Code), and no other login session exists
  - no save copy or cloud upload is running
A notification one minute before sleep says to press any button to stay awake.
Wake it with the power button, a USB keyboard/controller, or Wake-on-LAN.
"""
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

IDLE_SECONDS = 30 * 60
WARN_SECONDS = 60
POLL_SECONDS = 15
GAME_PROCESSES = {"retroarch", "dolphin-emu", "pcsx2-qt", "pcsx2", "moonlight", "streaming_clien",
                  "Apotris", "supertux2", "supertuxkart", "reaper", "flycast", "java"}


@dataclass
class Snapshot:
    input_idle: float
    game_active: bool = False
    audio_playing: bool | None = False
    remote: list = field(default_factory=list)
    backup_running: bool = False


def blockers(snapshot):
    """Reasons the computer must stay awake right now (empty list = may sleep when idle)."""
    reasons = []
    if snapshot.game_active:
        reasons.append("a game or stream is running")
    if snapshot.audio_playing:
        reasons.append("audio is playing")
    elif snapshot.audio_playing is None:
        reasons.append("audio check failed")
    if snapshot.remote:
        reasons.append("remote connection: " + ", ".join(snapshot.remote))
    if snapshot.backup_running:
        reasons.append("a save backup is running")
    return reasons


def decide(snapshot, idle_seconds=IDLE_SECONDS, warn_seconds=WARN_SECONDS):
    """'awake', 'warn' or 'sleep'."""
    if blockers(snapshot):
        return "awake"
    if snapshot.input_idle >= idle_seconds:
        return "sleep"
    if snapshot.input_idle >= idle_seconds - warn_seconds:
        return "warn"
    return "awake"


# --- probes -----------------------------------------------------------------

def processes(proc=Path("/proc"), uid=None):
    uid = os.getuid() if uid is None else uid
    for entry in proc.glob("[0-9]*"):
        try:
            if entry.stat().st_uid != uid:
                continue
            yield entry.name, (entry / "comm").read_text().strip(), (entry / "cmdline").read_bytes()
        except OSError:
            continue


def game_active(runtime, proc=Path("/proc")):
    marker = runtime / "activity.json"
    try:
        record = json.loads(marker.read_text())
        pid = record.get("pid") if isinstance(record, dict) else None
        if type(pid) is int and pid > 0 and (proc / str(pid)).exists():
            return True
    except (OSError, ValueError, TypeError):
        pass
    return any(comm in GAME_PROCESSES for _, comm, _ in processes(proc))


def remote_connections(proc=Path("/proc"), run=subprocess.run, own_session=None):
    found = []
    for _, comm, cmdline in processes(proc):
        if b"--type=extensionHost" in cmdline and b"vscode" in cmdline:
            found.append("VS Code")
            break
    try:
        listing = run(["loginctl", "list-sessions", "--no-legend", "--no-pager"],
                      capture_output=True, text=True, check=True, timeout=5).stdout
        others = [line.split()[0] for line in listing.splitlines()
                  if line.split() and line.split()[0] != own_session]
        if others:
            found.append("another login session")
    except (OSError, subprocess.SubprocessError, IndexError):
        found.append("session check failed")  # Unsure means stay awake.
    try:
        sockets = run(["ss", "-Htn", "state", "established", "( sport = :22 or sport = :3389 )"],
                      capture_output=True, text=True, check=True, timeout=5).stdout
        if sockets.strip():
            found.append("SSH/RDP")
    except (OSError, subprocess.SubprocessError):
        found.append("connection check failed")
    return sorted(set(found))


def audio_playing(run=subprocess.run):
    try:
        sinks = run(["pactl", "list", "short", "sinks"], capture_output=True, text=True,
                    check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return any(line.split("\t")[-1].strip() == "RUNNING" for line in sinks.splitlines() if line.strip())


def backup_running(home=None):
    home = Path(home or Path.home())
    from . import cloud_backup
    if cloud_backup.busy(home):
        return True
    from .settings import backup_drive
    if backup_drive() is None:
        return False
    mirror_lock = backup_drive() / home.name / "GameRoom/save-mirror" / str(os.getuid()) / ".mirror.lock"
    try:
        fd = os.open(mirror_lock, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def is_activity(event):
    """A joystick event that means someone is using the controller.

    Initial-state events are ignored, and stick movement counts only past a
    third of its range, so a slightly drifting stick can't keep the computer awake.
    """
    value = int.from_bytes(event[4:6], "little", signed=True)
    kind = event[6]
    if kind & 0x80:
        return False
    if kind == 0x01:
        return True
    return kind == 0x02 and abs(value) > 11000


class ControllerActivity:
    """Watch every /dev/input/js* device; any event counts as activity."""
    def __init__(self, folder=Path("/dev/input")):
        self.folder = folder
        self.last = time.monotonic()
        self.watched = set()
        self.lock = threading.Lock()

    def touch(self):
        with self.lock:
            self.last = time.monotonic()

    def idle(self):
        with self.lock:
            return time.monotonic() - self.last

    def scan(self):
        for path in self.folder.glob("js*"):
            if path in self.watched:
                continue
            self.watched.add(path)
            threading.Thread(target=self.watch, args=(path,), daemon=True).start()

    def watch(self, path):
        try:
            with path.open("rb", buffering=0) as device:
                while True:
                    event = device.read(8)
                    if len(event) < 8:
                        break
                    if is_activity(event):
                        self.touch()
        except OSError:
            pass
        finally:
            self.watched.discard(path)


class XIdle:
    def __init__(self):
        from Xlib import display
        self.display = display.Display()
        self.root = self.display.screen().root

    def seconds(self):
        return self.root.screensaver_query_info().idle / 1000


def notify(message):
    try:
        return subprocess.run(["notify-send", "-u", "critical", "-a", "Game Room", "Game Room", message],
                              timeout=5, capture_output=True).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def suspend():
    return subprocess.run(["systemctl", "suspend"], capture_output=True, text=True, timeout=30)


def log(runtime, event, **fields):
    try:
        with (runtime / "auto-sleep.jsonl").open("a") as output:
            output.write(json.dumps({"time": time.time(), "event": event, **fields}) + "\n")
    except OSError:
        pass


def serve(runtime, session, idle_seconds=IDLE_SECONDS):
    x = XIdle()
    pad = ControllerActivity()
    warned_at = None
    log(runtime, "started", idle_minutes=idle_seconds // 60)
    while True:
        pad.scan()
        snapshot = Snapshot(min(x.seconds(), pad.idle()), game_active(runtime), audio_playing(),
                            remote_connections(own_session=session), backup_running())
        action = decide(snapshot, idle_seconds)
        if blockers(snapshot):
            # Time spent playing or connected remotely isn't station idle time.
            pad.touch()
        if action == "awake":
            warned_at = None
        elif warned_at is None:
            if notify("Going to sleep in 1 minute. Press any button to stay awake."):
                warned_at = time.monotonic()
        elif action == "sleep" and time.monotonic() - warned_at >= WARN_SECONDS:
            log(runtime, "sleep", idle=round(snapshot.input_idle))
            try:
                suspend().check_returncode()
            except (OSError, subprocess.SubprocessError) as error:
                log(runtime, "sleep-refused", detail=str(error)[-200:])
                time.sleep(300)
            # After waking, start a fresh idle period.
            pad.touch()
            warned_at = None
        time.sleep(POLL_SECONDS)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--status", action="store_true", help="Show what is keeping the computer awake, then exit")
    parser.add_argument("--minutes", type=int, help="Idle minutes before sleep (default: Game Room settings)")
    args = parser.parse_args(argv)
    if args.minutes is None:
        from .settings import auto_sleep_minutes
        args.minutes = auto_sleep_minutes()
        if not args.minutes and not args.status:
            return 0  # Auto-sleep is off in Game Room settings.
        args.minutes = args.minutes or IDLE_SECONDS // 60
    if args.minutes < 1:
        parser.error("--minutes must be positive")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / f"game-room-{os.getuid()}"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.status:
        x = XIdle()
        snapshot = Snapshot(x.seconds(), game_active(runtime), audio_playing(),
                            remote_connections(own_session=os.environ.get("XDG_SESSION_ID")), backup_running())
        print(json.dumps({"idle_minutes": round(snapshot.input_idle / 60, 1),
                          "decision": decide(snapshot, args.minutes * 60),
                          "staying_awake_because": blockers(snapshot)}, indent=2))
        return 0
    from .startup import local_session
    session = local_session(os.environ, os.getuid())
    if not session:
        return 0  # Only the TV's own session; never RDP or a test display.
    lock = (runtime / "auto-sleep.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    serve(runtime, session["Id"], args.minutes * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
