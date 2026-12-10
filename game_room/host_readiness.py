"""Read-only desktop and network checks. This module also runs standalone on the paired host."""
import json
import os
from pathlib import Path
import re
import subprocess
from datetime import datetime


def output(*args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=0.7)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def active_display(display):
    # Cinnamon can keep a framebuffer and even an XRandR mode with zero logical
    # monitors. Steam then captures a frozen desktop. Ask the compositor first.
    service = "org.cinnamon.Muffin.DisplayConfig"
    reply = output("busctl", "--user", "--json=short", "call", service,
                   "/org/cinnamon/Muffin/DisplayConfig", service, "GetCurrentState")
    if reply:
        try:
            monitors = json.loads(reply)["data"][2]
            if isinstance(monitors, list):
                return bool(monitors)
        except (ValueError, KeyError, IndexError, TypeError):
            pass
    modes = output("xrandr", "--display", display, "--current")
    if modes is not None:
        return bool(re.search(r"^\S+ connected (?:primary )?\d+x\d+[+-]\d+[+-]\d+", modes, re.M))
    return None


def readiness():
    boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime "))
    routes = (output("ip", "-j", "-4", "route", "show", "default") or "[]")
    default = min(json.loads(routes), key=lambda row: row.get("metric", 0), default={})
    dev = default.get("dev", "")
    link = output("iw", "dev", dev, "link") if dev else None
    freq = re.search(r"freq:\s*(\d+)", link or "")
    seat = output("loginctl", "show-seat", "seat0", "-p", "ActiveSession", "--value")
    desktop = display_active = None
    if seat:
        properties = output("loginctl", "show-session", seat, "-p", "User", "-p", "Display", "-p", "Active")
        props = dict(row.split("=", 1) for row in (properties or "").splitlines() if "=" in row)
        desktop = bool(props.get("User") == str(os.getuid()) and props.get("Active") == "yes"
                       and props.get("Display") and output("xset", "-display", props["Display"], "q") is not None)
        if desktop:
            display_active = active_display(props["Display"])
    runtime = Path("/run/user") / str(os.getuid())
    return {"boot": boot, "mhz": int(freq[1]) if freq else None, "desktop": desktop, "display_active": display_active,
            "steam": bool(output("pgrep", "-u", str(os.getuid()), "-x", "steam")),
            "workspace_ready": (runtime / "game-room-stream/ready.json").is_file()}


def describe(state):
    stamp = datetime.fromtimestamp(state["boot"]).astimezone().strftime("%b %d at %H:%M %Z")
    mhz = state["mhz"]
    network = f"{mhz} MHz" if mhz else "wireless frequency unavailable"
    if mhz and 5000 <= mhz < 5925:
        network += " (5 GHz)"
    seat = {True: "signed in", False: "unavailable", None: "unknown"}[state["desktop"]]
    display = {True: "active display", False: "no active display", None: "display unverified"}[state["display_active"]]
    steam = "running" if state["steam"] else "closed"
    return f"Last boot {stamp} · {network}\nDesktop {seat} · {display} · Steam {steam}"


if __name__ == "__main__":
    print(json.dumps(readiness()))
