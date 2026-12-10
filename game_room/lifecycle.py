"""Observe game lifetimes and close only an owned client window normally."""
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import time


@dataclass
class ExitWatch:
    grace: float = 3.0
    seen: bool = False
    quiet_since: float | None = None

    def observe(self, running, now=None):
        now = time.monotonic() if now is None else now
        if running is None:
            self.quiet_since = None  # A failed query never proves a game exited.
        elif running:
            self.seen = True
            self.quiet_since = None
        elif self.seen:
            if self.quiet_since is None:
                self.quiet_since = now
            return now - self.quiet_since >= self.grace
        return False


def steam_viewers(proc=Path("/proc"), uid=None):
    """{pid: appid or None} for this user's Steam stream viewers."""
    uid = os.getuid() if uid is None else uid
    found = {}
    for entry in proc.glob("[0-9]*"):
        try:
            if entry.stat().st_uid != uid or (entry / "comm").read_text().strip() != "streaming_clien":
                continue
            args = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        appid = None
        for flag in (b"--appid", b"--gameid"):
            if flag in args[:-1]:
                value = args[args.index(flag) + 1].decode(errors="replace")
                if value.isdecimal() and value != "0":
                    appid = value
                    break
        found[int(entry.name)] = appid
    return found


def process_environment(path, keys):
    # Select only lifecycle markers; never log argv or other environment values.
    wanted = {key.encode() for key in keys if key}
    return {key.decode(): value.decode(errors="replace")
            for item in (path / "environ").read_bytes().split(b"\0") if b"=" in item
            for key, value in [item.split(b"=", 1)] if key in wanted}


def marked_processes(key, value=None, display=None, comm=None, proc=Path("/proc")):
    found = set()
    for path in proc.glob("[0-9]*"):
        try:
            if path.stat().st_uid != os.getuid():
                continue
            if comm and (path / "comm").read_text().strip() not in ((comm,) if isinstance(comm, str) else comm):
                continue
            env = process_environment(path, (key, "DISPLAY"))
            marker = env.get(key, "")
            if key and (not marker or (value is not None and marker != value)):
                continue
            if key and value is None and (not marker.isdecimal() or int(marker) <= 0):
                continue
            if display and env.get("DISPLAY", "").split(".")[0] != display.split(".")[0]:
                continue
            found.add(int(path.name))
        except (OSError, ValueError):
            continue
    return found


def windows(env=None):
    result = subprocess.run(["wmctrl", "-lp"], env=env, capture_output=True, text=True, timeout=4)
    if result.returncode == 1 and not result.stdout.strip():
        return []  # wmctrl exits 1 when no windows are listed.
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    # An untitled window (Steam's Big Picture overlay has none) has only four fields.
    return [{"id": int(parts[0], 16), "pid": int(parts[2]), "title": parts[4] if len(parts) == 5 else ""}
            for line in result.stdout.splitlines() if len(parts := line.split(None, 4)) >= 4]


def process_family(pid):
    family, pending = set(), [pid]
    while pending and len(family) < 128:
        parent = pending.pop()
        if parent in family:
            continue
        family.add(parent)
        try:
            pending.extend(map(int, Path(f"/proc/{parent}/task/{parent}/children").read_text().split()))
        except OSError:
            pass
    return family


class Data(ctypes.Union):
    _fields_ = [("l", ctypes.c_long * 5)]


class Message(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                ("format", ctypes.c_int), ("data", Data)]


class Event(ctypes.Union):
    _fields_ = [("message", Message), ("padding", ctypes.c_long * 24)]


def close_owned_window(process, env):
    if process.poll() is not None:
        return True
    family = process_family(process.pid)
    owned = [w for w in windows(env) if w["pid"] in family]
    if not owned:
        return False
    x = ctypes.CDLL("libX11.so.6")
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]; x.XOpenDisplay.restype = ctypes.c_void_p
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]; x.XInternAtom.restype = ctypes.c_ulong
    x.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
    x.XFlush.argtypes = x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x.XOpenDisplay(env["DISPLAY"].encode())
    if not display:
        return False
    try:
        for window in owned:
            event = Event()
            event.message.type = 33
            event.message.display = display
            event.message.window = window["id"]
            event.message.message_type = x.XInternAtom(display, b"WM_PROTOCOLS", 0)
            event.message.format = 32
            event.message.data.l[0] = x.XInternAtom(display, b"WM_DELETE_WINDOW", 0)
            x.XSendEvent(display, window["id"], 0, 0, ctypes.byref(event))
        x.XFlush(display)
        return True
    finally:
        x.XCloseDisplay(display)
