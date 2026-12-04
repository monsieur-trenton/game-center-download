"""Keep the TV at 1080p60 and its HDMI sound working.

Runs in the owner's local TV session (autostart). Every 15 seconds it:
  - restores 1920x1080 at 60 Hz if the TV fell back to its preferred 4K 30 Hz
    mode (4K30 makes this Mac's HDMI audio drop out badly);
  - while the TV's HDMI output is playing, counts audio dropouts. Two bad
    minutes in a row move sound to the computer's own speaker, with a notice;
    after 30 minutes it tries the TV again.
The TV stays the saved default; the fallback is recorded in
~/.config/game-room/audio-fallback.json so Game Room's launchers follow it.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .audio_output import HDMI

SPEAKER = "alsa_output.pci-0000_00_1b.0.analog-stereo"
POLL_SECONDS = 15
BAD_ERRORS_PER_MINUTE = 60
BAD_MINUTES = 2
RETRY_SECONDS = 30 * 60
FALLBACK = Path.home() / ".config/game-room/audio-fallback.json"


def fallback_active(path=FALLBACK):
    try:
        return json.loads(Path(path).read_text()).get("active") is True
    except (OSError, ValueError, AttributeError):
        return False


def record_fallback(active, path=FALLBACK, now=time.time):
    from .storage import save_json
    try:
        save_json(path, {"active": active, "time": now()})
    except OSError:
        pass


def pactl(*args, run=subprocess.run):
    return run(["pactl", *args], capture_output=True, text=True, timeout=5)


def sink_state(name, run=subprocess.run):
    """'RUNNING', 'IDLE', 'SUSPENDED' or None when the sink is absent."""
    for line in pactl("list", "short", "sinks", run=run).stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 5 and fields[1] == name:
            return fields[-1].strip()
    return None


def error_count(name, run=subprocess.run):
    """PipeWire's running error (dropout) counter for a sink, or None."""
    try:
        text = run(["pw-top", "-b", "-n", "2"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    values = [int(f[8]) for f in (line.split() for line in text.splitlines())
              if len(f) > 9 and f[-1] == name and f[8].isdigit()]
    return values[-1] if values else None


def move_to(source, sink, run=subprocess.run):
    """Switch the default and move only streams routed to the previous TV output."""
    sinks = pactl("list", "short", "sinks", run=run)
    sinks.check_returncode()
    ids = {fields[1]: fields[0] for line in sinks.stdout.splitlines()
           if len(fields := line.split("\t")) >= 2}
    if sink not in ids:
        return False
    inputs = pactl("list", "short", "sink-inputs", run=run)
    inputs.check_returncode()
    pactl("set-default-sink", sink, run=run).check_returncode()
    for line in inputs.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2 and fields[0].isdigit() and fields[1] == ids.get(source):
            pactl("move-sink-input", fields[0], sink, run=run)
    return True


class AudioWatch:
    """Decide on fallback from samples of the HDMI error counter."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.window_start = None
        self.window_errors = None
        self.bad_minutes = 0
        self.fallback_since = None

    def sample(self, errors, playing):
        """Feed one sample; returns 'fallback', 'retry' or None."""
        now = self.clock()
        if self.fallback_since is not None:
            if now - self.fallback_since >= RETRY_SECONDS:
                return "retry"
            return None
        if not playing or errors is None:
            self.window_start = self.window_errors = None
            self.bad_minutes = 0
            return None
        if self.window_start is None:
            self.window_start, self.window_errors = now, errors
            return None
        if now - self.window_start < 60:
            return None
        rate = (errors - self.window_errors) * 60 / (now - self.window_start)
        self.bad_minutes = self.bad_minutes + 1 if rate >= BAD_ERRORS_PER_MINUTE else 0
        self.window_start, self.window_errors = now, errors
        if self.bad_minutes >= BAD_MINUTES:
            self.bad_minutes = 0
            return "fallback"
        return None


def notify(message):
    try:
        subprocess.run(["notify-send", "-a", "Game Room", "Game Room", message], timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


def serve():
    from .retro_display import ensure_tv_mode
    watch = AudioWatch()
    if fallback_active():
        watch.fallback_since = watch.clock() - RETRY_SECONDS
    while True:
        try:
            ensure_tv_mode(os.environ)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        try:
            playing = sink_state(HDMI) == "RUNNING"
            decision = watch.sample(error_count(HDMI) if playing else None, playing)
            if decision == "fallback" and move_to(HDMI, SPEAKER):
                watch.fallback_since = watch.clock()
                record_fallback(True)
                notify("TV sound kept dropping out, so sound moved to the computer's own speaker. "
                       "Game Room will try the TV again in 30 minutes.")
            elif decision == "retry" and move_to(SPEAKER, HDMI):
                record_fallback(False)
                watch = AudioWatch()
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(POLL_SECONDS)


def main():
    from .startup import local_session
    import fcntl
    if not local_session(os.environ, os.getuid()):
        return 0
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / f"game-room-{os.getuid()}"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = (runtime / "tv-guard.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
