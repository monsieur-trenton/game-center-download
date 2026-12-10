"""Session-scoped, non-focusing stream quality display for X11 viewers."""
from collections import deque
from contextlib import contextmanager
import ctypes
import select
import threading
import os
from pathlib import Path
import re
from queue import Empty, SimpleQueue
import signal
import stat
import subprocess
import sys
import time

from . import settings

LOSS = re.compile(r"Network dropped audio data|Video decode unit queue overflow|sending lost data notification|"
                  r"Slow framerate:.*\(network\)|Dropped [1-9]\d* video frames|"
                  r"frame [1-9]\d* complete with status k_EStreamFrameResultDropped", re.I)


class Quality:
    def __init__(self):
        self.recent = deque(maxlen=128)
        self.total = 0
        self.warn_until = 0

    def record(self, lines, now, link_warnings=0):
        count = link_warnings + sum(bool(LOSS.search(line)) for line in lines)
        self.recent.extend([now] * min(count, self.recent.maxlen))
        self.total += count
        while self.recent and now - self.recent[0] > 8:
            self.recent.popleft()
        if len(self.recent) >= 2:
            self.warn_until = now + 4
        return now < self.warn_until


class LinkProbe:
    """Time small echoes over the existing pinned SSH route without raw-socket privileges."""
    def __init__(self):
        from . import stream_client
        self.process = None
        self.latency = None
        self.last_reply = 0
        self.samples = SimpleQueue()
        self.stop = threading.Event()
        try:
            config = stream_client.load_json(stream_client.CONFIG, {})["ssh_config"]
            self.process = subprocess.Popen(["ssh", "-T", "-o", "BatchMode=yes", "-F", config,
                                             settings.ssh_host(), "/usr/bin/cat"],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            bufsize=0, stderr=subprocess.DEVNULL)
        except (OSError, ValueError, KeyError, RuntimeError):  # RuntimeError: no streaming PC set up.
            return
        self.worker = threading.Thread(target=self.measure, daemon=True)
        self.worker.start()

    def measure(self):
        try:
            # Warm up the channel before timing. A late echo belongs to its original request.
            while not self.stop.is_set():
                token = str(time.monotonic_ns()).encode() + b"\n"
                self.process.stdin.write(token)
                deadline = time.monotonic() + 1
                while not self.stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                        self.samples.put(None)
                        break
                    reply = self.process.stdout.readline()
                    if not reply:
                        return
                    if reply == token:
                        self.samples.put((time.monotonic_ns() - int(token)) / 1_000_000)
                        break
                self.stop.wait(1)
        except (OSError, ValueError):
            pass

    def sample(self, milliseconds):
        previous = self.latency
        if milliseconds is None:
            return previous is not None
        self.latency = milliseconds
        self.last_reply = time.monotonic()
        return previous is not None and (milliseconds >= 60 or milliseconds - previous >= 35)

    def read(self):
        warnings = 0
        while True:
            try:
                warnings += self.sample(self.samples.get_nowait())
            except Empty:
                return warnings

    def close(self):
        if self.process:
            self.stop.set()
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.worker.join(timeout=2)
            self.process.stdin.close()
            self.process.stdout.close()


class Tail:
    def __init__(self, path):
        self.path, self.identity, self.offset, self.pending = path, None, 0, b""
        try:
            initial = path.stat()
            self.identity, self.offset = (initial.st_dev, initial.st_ino), initial.st_size
        except OSError:
            pass

    def read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return None
            identity = (st.st_dev, st.st_ino)
            if self.identity != identity or st.st_size < self.offset:
                self.offset, self.pending = 0, b""
            self.identity = identity
            f.seek(max(self.offset, st.st_size - 65536))
            data = self.pending + f.read(65536)
            self.offset = f.tell()
        *lines, self.pending = data.split(b"\n")
        self.pending = self.pending[-4096:]
        return [line.decode(errors="replace") for line in lines]


@contextmanager
def monitor(route, game=None):
    child = None
    owner = report = None
    def attach(pid):
        nonlocal child, owner, report
        if owner == pid or not os.environ.get("DISPLAY"):
            return
        if child is not None:
            child.terminate()
            child.wait()
        owner = pid
        from . import stream_report
        try:
            if report is None:
                report = stream_report.Session(route, game, pid)
            else:
                report.pid = pid
        except stream_report.ERRORS:
            pass
        try:
            child = subprocess.Popen([sys.executable, "-m", "game_room.stream_health", route, str(pid)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            child = None
    try:
        yield attach
    finally:
        if child is not None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if report is not None:
            from . import stream_report
            try:
                report.finish()
            except stream_report.ERRORS:
                pass  # Recording must not break the viewer return path.


def guarded_tick(alive, update, hide, stop):
    """One GLib timeout step that never raises.

    GLib silently drops a timeout whose callback raises, which would freeze the
    overlay and stop the parent-death check. Failures hide the overlay instead.
    """
    try:
        running = alive()
    except Exception:
        running = True  # An unreadable /proc entry is retried on the next tick.
    if not running:
        stop()
        return False
    try:
        update()
    except Exception:
        try:
            hide()
        except Exception:
            pass
    return True


def display(route, pid):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gtk, Gdk, GLib
    import cairo
    from Xlib import XK
    from .stream_controls import Focus
    from .controller import SDL
    from .steam_layout import read_layouts, guid_matches
    parent = os.getppid()
    focus = Focus(os.environ)
    window = Gtk.Window(type=Gtk.WindowType.POPUP)
    window.set_title("Game Room stream health")
    window.set_accept_focus(False)
    window.set_focus_on_map(False)
    window.set_keep_above(True)
    window.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
    label = Gtk.Label()
    label.set_margin_start(18)
    label.set_margin_end(18)
    label.set_margin_top(10)
    label.set_margin_bottom(10)
    window.add(label)
    css = Gtk.CssProvider()
    css.load_from_data(b"window { background: #182136; } label { color: #ffdc76; font: bold 22px Sans; }")
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    window.realize()
    window.get_window().input_shape_combine_region(cairo.Region(), 0, 0)
    path = (Path("/tmp/streaming_client.log") if route == "steam" else
            Path.home() / ".config/game-room/stream-client/moonlight.log")
    tail, quality, link = Tail(path), Quality(), LinkProbe()
    pad = None
    bindings = {}
    layouts = []
    if os.environ.get("XRDP_SESSION") != "1":
        try:
            pad = SDL()
            lib = pad.lib
            lib.SDL_JoystickGetButton.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.SDL_JoystickGetButton.restype = ctypes.c_uint8
            cfg = Path.home() / ".steam/steam/config/config.vdf"
            if cfg.exists():
                layouts = read_layouts(cfg)
        except (OSError, RuntimeError):
            pad = None
    next_scan = next_log = 0
    available = False
    details, down = False, False
    f10 = focus.connection.keysym_to_keycode(XK.string_to_keysym("F10"))

    def alive():
        return os.getppid() == parent and Path(f"/proc/{pid}").exists()

    def update():
        nonlocal next_scan, next_log, available, details, down, bindings
        now = time.monotonic()
        lines = None
        if now >= next_log:
            lines = tail.read()
            available = lines is not None
            next_log = now + 1
        warning = quality.record(lines or (), now, link.read())
        active = focus.owned_active(pid)
        keymap = focus.connection.query_keymap()
        pressed = bool(keymap[f10 // 8] & (1 << (f10 % 8)))
        if pad:
            if now >= next_scan:
                bindings = {}
                for device in pad.scan():
                    record = next((line for line in layouts if guid_matches(line.split(",")[0], device.guid)), "")
                    fields = dict(v.split(":", 1) for v in record.split(",") if ":" in v)
                    left, right = fields.get("leftstick", ""), fields.get("rightstick", "")
                    if re.fullmatch(r"b\d+", left) and re.fullmatch(r"b\d+", right):
                        bindings[device.instance] = int(left[1:]), int(right[1:])
                next_scan = now + 2
            lib.SDL_PumpEvents()
            lib.SDL_FlushEvents(0x600, 0x6ff)
            lib.SDL_JoystickUpdate()
            pressed |= any(all(lib.SDL_JoystickGetButton(pad.handles[i], b) for b in pair)
                           for i, pair in bindings.items() if i in pad.handles)
        if active and pressed and not down:
            details = not details
        down = pressed
        if active and (details or warning):
            message = "Connection unstable" if warning else "Stream health"
            if details:
                if now - link.last_reply < 3 and link.latency is not None:
                    message += f"   ·   {settings.server_name()} {link.latency:.0f} ms round trip"
                if available or link.latency is not None:
                    message += f"   ·   {len(quality.recent)} recent warnings   ·   {quality.total} this session"
                else:
                    message += "   ·   Waiting for receiver statistics"
            label.set_text(message)
            screen = Gdk.Display.get_default()
            monitor = screen.get_primary_monitor() or screen.get_monitor_at_window(window.get_window())
            rect = monitor.get_geometry()
            width = window.get_preferred_width()[1]
            window.move(rect.x + max(8, rect.width - width - 24), rect.y + 28)
            window.show_all()
        else:
            window.hide()

    def tick():
        return guarded_tick(alive, update, window.hide, Gtk.main_quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    GLib.timeout_add(150, tick)
    try:
        Gtk.main()
    finally:
        link.close()
        if pad:
            pad.close()
        focus.close()


if __name__ == "__main__":
    display(sys.argv[1], int(sys.argv[2]))
