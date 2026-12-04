"""Use the inventoried TV's 60 Hz mode for local retro games only."""
from contextlib import suppress
import os
import re
import subprocess
import select
import sys
import time


def tv_mode_change(output):
    """Return the single known TV output if it needs 1080p60, otherwise None."""
    connected = re.findall(r"^(\S+) connected.*$", output, re.M)
    if connected != ["HDMI-2"]:
        return None
    section = re.search(r"^HDMI-2 connected[^\n]*\n((?:[ \t]+[^\n]*\n?)*)", output, re.M)
    mode = re.search(r"^\s+1920x1080\s+(.+)$", section[1], re.M) if section else None
    rates = mode[1].split() if mode else []
    if not any(rate.rstrip("*+") == "60.00" for rate in rates):
        return None
    return None if any(rate.startswith("60.00") and "*" in rate for rate in rates) else "HDMI-2"


def ensure_tv_mode(env=None, run=None):
    # Reuse the proven local-seat gate: RDP/SSH and another user's session must
    # never change the physical TV or their own display configuration.
    from .startup import local_session
    env = dict(os.environ) if env is None else env
    run = run or subprocess.run
    if not local_session(env, os.getuid()):
        return False
    result = run(["xrandr", "--current"], env=env, text=True,
                 capture_output=True, check=True, timeout=5)
    output = tv_mode_change(result.stdout)
    if output is None:
        return False
    run(["xrandr", "--output", output, "--mode", "1920x1080", "--rate", "60"],
        env=env, text=True, capture_output=True, check=True, timeout=5)
    return True


def open_mode_monitor(env, repair=True):
    """Listen to display changes on the physical seat; no RDP or input grab."""
    from .startup import local_session
    if not local_session(env, os.getuid()):
        return None
    if repair:
        ensure_tv_mode(env)
    from Xlib import display
    from Xlib.ext import randr
    connection = display.Display(env["DISPLAY"])
    connection.screen().root.xrandr_select_input(
        randr.RRScreenChangeNotifyMask | randr.RRCrtcChangeNotifyMask | randr.RROutputChangeNotifyMask)
    connection.sync()
    return connection


def wait_with_mode_guard(child, env, connection, note=lambda message: None):
    """Own the child until exit and repair later TV mode resets without polling xrandr."""
    if connection is None:
        return child.wait()

    def log(message):
        with suppress(OSError):
            note(message)

    try:
        log("display guard armed")
        while child.poll() is None:
            if connection.pending_events() or select.select([connection.fileno()], [], [], 0.5)[0]:
                while connection.pending_events():
                    connection.next_event()
                # Allow the hotplug/modeset event burst to settle before querying.
                time.sleep(0.15)
                try:
                    if ensure_tv_mode(env):
                        log("restored TV to 1920x1080 at 60Hz")
                except (OSError, subprocess.SubprocessError) as error:
                    log("display repair failed: " + str(error))
    except Exception as error:
        # A display-monitor failure must not release launcher ownership while
        # the game is still running, or kill the user's game/progress.
        with suppress(OSError):
            print("Game room display monitor: " + str(error), file=sys.stderr)
        log("display monitor unavailable; still waiting for game")
    finally:
        with suppress(Exception):  # A lost X connection can also raise during close.
            connection.close()
        log("display guard stopped")
    return child.wait()


def poll_mode_guard(connection, env, note=lambda message: None, repair=None):
    """Non-blocking guard step for poll loops (Moonlight, Steam Remote Play).

    Repairs the TV mode after RandR events. Returns the connection, or None once
    the monitor itself fails; the caller still owns closing the original.
    """
    if connection is None:
        return None
    try:
        if not (connection.pending_events() or select.select([connection.fileno()], [], [], 0)[0]):
            return connection
        while connection.pending_events():
            connection.next_event()
    except Exception as error:
        # A display-monitor failure must never end a game or stream.
        note("display monitor unavailable: " + str(error))
        return None
    try:
        if (repair or ensure_tv_mode)(env):
            note("restored TV to 1920x1080 at 60Hz")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        note("display repair failed: " + str(error))
    return connection
