"""Forward only seat-isolated Sunshine keyboard/mouse events to private X11."""
import ctypes
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import signal
import stat
import struct
import subprocess
import time

PREFIX = "libvirtualhid "
RULE_PATH = Path("/etc/udev/rules.d/99-game-room-stream-input.rules")
ACCOUNT_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
EVENT = struct.Struct("llHHi")


def rule(owner):
    """The udev rule that gives Sunshine's virtual input to `owner` (the streaming account) alone."""
    if not ACCOUNT_NAME.fullmatch(owner):
        raise ValueError("The streaming account must be a Linux account name.")
    return ('# Keep Sunshine virtual input off the work seat; only the streaming account may read it.\n'
            'SUBSYSTEM=="input", KERNEL=="event*", DEVPATH=="/devices/virtual/input/*", '
            'ATTRS{name}=="libvirtualhid *", ATTRS{id/vendor}=="1209", '
            f'ENV{{ID_SEAT}}="game-room", ENV{{ID_INPUT}}="", OWNER="{owner}", MODE="0600", TAG-="seat", TAG-="uaccess"\n')


def same_rule(text, expected):
    """Compare udev rules without their comments (older installs named the owner there)."""
    lines = lambda value: [line.strip() for line in value.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    return lines(text) == lines(expected)


def rule_installed(path=RULE_PATH, owner=None):
    """True when the installed rule gives virtual input to this account (or `owner`)."""
    try:
        owner = owner or pwd.getpwuid(os.getuid()).pw_name
        st = path.lstat()
        return (stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022
                and same_rule(path.read_text(), rule(owner)))
    except (OSError, KeyError, ValueError):
        return False


def device_ready(path, properties, name):
    st = Path(path).stat()
    return (stat.S_ISCHR(st.st_mode) and name.startswith(PREFIX) and properties.get("ID_SEAT") == "game-room"
            and properties.get("DEVPATH", "").startswith("/devices/virtual/input/")
            and st.st_uid == os.getuid() and not st.st_mode & 0o077)


class XInput:
    def __init__(self, display, auth):
        if not re.fullmatch(r":9[0-9]", display):
            raise ValueError("Input must target a private gaming display, never work or RDP.")
        os.environ["XAUTHORITY"] = str(auth)
        self.x = ctypes.CDLL("libX11.so.6")
        self.t = ctypes.CDLL("libXtst.so.6")
        self.x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XFlush.argtypes = [ctypes.c_void_p]
        self.d = self.x.XOpenDisplay(display.encode())
        if not self.d:
            raise ValueError("Private X display authorization failed.")
        for name, args in (("XTestFakeKeyEvent", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]),
                           ("XTestFakeButtonEvent", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]),
                           ("XTestFakeRelativeMotionEvent", [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]),
                           ("XTestFakeMotionEvent", [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong])):
            getattr(self.t, name).argtypes = args
        self.held = set()
        self.mouse_held = set()

    def release_all(self):
        """Release captured input when a stream/device disappears."""
        for code in self.held:
            self.t.XTestFakeKeyEvent(self.d, code + 8, 0, 0)
        for button in self.mouse_held:
            self.t.XTestFakeButtonEvent(self.d, button, 0, 0)
        self.held.clear()
        self.mouse_held.clear()
        self.x.XFlush(self.d)

    def event(self, kind, code, value, device):
        if kind == 1:
            if value == 2:
                return
            buttons = {272: 1, 273: 3, 274: 2, 275: 8, 276: 9}
            if code in buttons:
                self.t.XTestFakeButtonEvent(self.d, buttons[code], bool(value), 0)
                self.mouse_held.add(buttons[code]) if value else self.mouse_held.discard(buttons[code])
            elif device["keyboard"] and 1 <= code <= 247:
                self.t.XTestFakeKeyEvent(self.d, code + 8, bool(value), 0)
                self.held.add(code) if value else self.held.discard(code)
        elif kind == 2 and not device["keyboard"]:
            if code in (0, 1):
                self.t.XTestFakeRelativeMotionEvent(self.d, value if code == 0 else 0, value if code == 1 else 0, 0)
            elif code in (6, 8):
                button = (6 if value > 0 else 7) if code == 6 else (4 if value > 0 else 5)
                for _ in range(min(20, abs(value))):
                    self.t.XTestFakeButtonEvent(self.d, button, 1, 0)
                    self.t.XTestFakeButtonEvent(self.d, button, 0, 0)
        elif kind == 3 and not device["keyboard"] and code in device["ranges"]:
            low, high = device["ranges"][code]
            device["position"][code] = max(0, min(1, (value - low) / max(1, high - low)))
            self.t.XTestFakeMotionEvent(self.d, -1, int(device["position"].get(0, .5) * 1919),
                                       int(device["position"].get(1, .5) * 1079), 0)
        self.x.XFlush(self.d)


def open_device(name_path, path, run=subprocess.run):
    """Open and grab one isolated virtual device; a vanished or busy device is skipped."""
    fd = None
    try:
        name = name_path.read_text().strip()
        if not name.startswith(PREFIX):
            return None
        props = run(["udevadm", "info", "--query=property", "--name=" + str(path)],
                    capture_output=True, text=True, timeout=3)
        properties = dict(line.split("=", 1) for line in props.stdout.splitlines() if "=" in line)
        if not device_ready(path, properties, name):
            return None
        keyboard = properties.get("ID_INPUT_KEYBOARD") == "1"
        mouse = properties.get("ID_INPUT_MOUSE") == "1"
        if not keyboard and not mouse:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, 0x40044590, 1)  # EVIOCGRAB, only our isolated virtual device.
        device = {"keyboard": keyboard, "ranges": {}, "position": {}}
        for axis in (0, 1):
            try:
                data = fcntl.ioctl(fd, 0x80184540 + axis, bytes(24))
                _, low, high, *_ = struct.unpack("iiiiii", data)
                device["ranges"][axis] = (low, high)
            except OSError:
                pass
        return fd, device
    except (OSError, subprocess.SubprocessError):
        # Sunshine can remove a virtual device mid-scan; retry on the next pass.
        if fd is not None:
            os.close(fd)
        return None


def serve():
    runtime = Path(f"/run/user/{os.getuid()}/game-room-stream")
    state = json.loads((runtime / "ready.json").read_text())
    if not rule_installed():
        raise ValueError("Install the narrow input-isolation rule before enabling remote input.")
    output = XInput(state["display"], state["xauthority"])
    selector = selectors.DefaultSelector()
    opened = {}
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while True:
            for name_path in Path("/sys/class/input").glob("event*/device/name"):
                path = Path("/dev/input") / name_path.parents[1].name
                if path in opened:
                    continue
                found = open_device(name_path, path)
                if found:
                    fd, device = found
                    selector.register(fd, selectors.EVENT_READ, device)
                    opened[path] = fd
            roles = {key.data["keyboard"] for key in selector.get_map().values()}
            if roles == {True, False}:
                (runtime / "input-ready").touch(mode=0o600)
            for key, _ in selector.select(.2):
                try:
                    chunk = os.read(key.fd, EVENT.size * 64)
                    if not chunk:
                        raise OSError("Virtual input disconnected")
                    for offset in range(0, len(chunk) - EVENT.size + 1, EVENT.size):
                        _, _, kind, code, value = EVENT.unpack_from(chunk, offset)
                        output.event(kind, code, value, key.data)
                except OSError:
                    output.release_all()
                    selector.unregister(key.fd)
                    os.close(key.fd)
                    opened = {p: fd for p, fd in opened.items() if fd != key.fd}
                    (runtime / "input-ready").unlink(missing_ok=True)
    finally:
        output.release_all()
        for fd in opened.values():
            os.close(fd)
        (runtime / "input-ready").unlink(missing_ok=True)


if __name__ == "__main__":
    serve()
