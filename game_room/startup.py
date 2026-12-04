"""Open the desktop wrapper once on a local XFCE login; never supervise it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

from . import cli, settings
from .display import display_lock_name
from .storage import private_dir


def session_matches(session, env, uid):
    desktop = env.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    display = env.get("DISPLAY", "")
    return ("XFCE" in desktop and bool(display) and not env.get("SSH_CONNECTION")
            and not env.get("XRDP_SESSION") and session.get("User") == str(uid)
            and bool(session.get("Seat")) and session.get("Remote") == "no"
            and session.get("Type") == "x11" and session.get("Class") == "user"
            and bool(session.get("Display"))
            and display_lock_name(session["Display"]) == display_lock_name(display))


def local_session(env, uid):
    result = subprocess.run(["loginctl", "list-sessions", "--no-legend", "--no-pager"],
                            capture_output=True, text=True, check=True, timeout=4)
    for line in result.stdout.splitlines():
        fields = line.split()
        # xrdp can report Remote=no; only a real seat qualifies for TV startup.
        if len(fields) < 4 or fields[1] != str(uid) or fields[3] == "-":
            continue
        sid = fields[0]
        result = subprocess.run(["loginctl", "show-session", sid, "--no-pager",
                                 "-p", "Id", "-p", "User", "-p", "Seat", "-p", "Remote",
                                 "-p", "Type", "-p", "Display", "-p", "Class"],
                                capture_output=True, text=True, check=True, timeout=4)
        session = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if session_matches(session, env, uid):
            return session
    return None


def claim_login(runtime, session):
    runtime = private_dir(runtime)
    token = hashlib.sha256(session["Id"].encode()).hexdigest()[:16]
    marker = runtime / f"autostart-{token}.once"
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as output:
        json.dump({"session": session["Id"], "display": session["Display"], "pid": os.getpid()}, output)
    return True


def prepare_launch(mode, session, env, runtime):
    if not env.get("DISPLAY"):
        return {"launch": False, "reason": "no graphical display"}
    if mode == "autostart":
        if not session:
            return {"launch": False, "reason": "not the local XFCE seat"}
        if not claim_login(runtime, session):
            return {"launch": False, "reason": "already attempted in this login"}
    command = cli.command("--fullscreen")
    if not session:
        command.append("--keyboard-only")
    return {"launch": True, "command": command, "local_seat": bool(session)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--autostart", action="store_true")
    mode.add_argument("--open", action="store_true", help="Reopen manually, including after Exit to desktop")
    mode.add_argument("--check", action="store_true", help="Inspect local-seat eligibility without opening or marking a login")
    args = parser.parse_args()
    uid = os.getuid()
    if not settings.is_owner():
        sys.exit(f"Game Room on this computer belongs to the {settings.owner()} account.")
    env = dict(os.environ)
    try:
        session = local_session(env, uid)
    except (OSError, subprocess.SubprocessError):
        # Failure to identify a seat must leave the ordinary desktop usable.
        session = None
    if args.check:
        print(json.dumps({"local_seat": bool(session), "session": session,
                          "display": env.get("DISPLAY"), "autostart_eligible": bool(session)}, indent=2))
        return
    runtime_base = Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"))
    if args.autostart and not runtime_base.is_dir():
        return
    plan = prepare_launch("autostart" if args.autostart else "open", session, env,
                          runtime_base / f"game-room-{uid}")
    if plan["launch"]:
        # One exec, no background supervisor, retry timer or global process kill.
        os.execv(plan["command"][0], plan["command"])


if __name__ == "__main__":
    main()
