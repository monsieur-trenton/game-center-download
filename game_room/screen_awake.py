"""Tell the desktop someone is playing, so it doesn't blank or lock the TV.

Desktops judge idleness by the keyboard and mouse only, so a family using
controllers looks idle. While controllers are in use, Game Room holds each
"don't go idle" request the desktop offers and lets go five minutes after the
last press, so the desktop's own power settings still apply afterwards.
Everything here is best effort: a desktop without these services is left alone.
"""
import threading
import time

HOLD_SECONDS = 5 * 60
RESET_SECONDS = 30
APP = "game-room"
REASON = "Playing with a controller"
IDLE = 8  # org.gnome.SessionManager inhibit flag: the session may not go idle.

# (bus name, object path, interface, inhibit method, release method)
SERVICES = (
    # KDE, LXQt, xfce4-screensaver, and many screensavers.
    ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver",
     "Inhibit", "UnInhibit"),
    # GNOME, Cinnamon and MATE session managers.
    ("org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager",
     "Inhibit", "Uninhibit"),
    # xfce4-power-manager, which also stops it switching the screen off.
    ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
     "org.freedesktop.PowerManagement.Inhibit", "Inhibit", "UnInhibit"),
)


def session_bus():
    from gi.repository import Gio
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def reset_x_screensaver():
    """Restart the X server's own blanking timer, which no desktop service covers."""
    from Xlib import X, display
    screen = display.Display()
    try:
        screen.force_screen_saver(X.ScreenSaverReset)
        screen.sync()
    finally:
        screen.close()


class Presence:
    """Called from the controller thread: touch() on each press, expire() now and then."""
    def __init__(self, bus=session_bus, reset=reset_x_screensaver, clock=time.monotonic, hold=HOLD_SECONDS):
        self.bus_factory, self.reset, self.clock, self.hold = bus, reset, clock, hold
        self.bus = None
        self.cookies = []  # (service, cookie) for each request the desktop accepted
        self.until = None
        self.last_reset = None
        self.lock = threading.Lock()

    def remaining(self):
        """Seconds until the hold lapses, or None when nothing is held."""
        with self.lock:
            return None if self.until is None else max(0.0, self.until - self.clock())

    def touch(self):
        with self.lock:
            now = self.clock()
            if self.until is None:
                self.inhibit()
            self.until = now + self.hold
            if self.last_reset is None or now - self.last_reset >= RESET_SECONDS:
                self.last_reset = now
                try:
                    self.reset()
                except Exception:
                    pass  # No X display or Xlib: the desktop requests still apply.

    def expire(self):
        with self.lock:
            if self.until is not None and self.clock() >= self.until:
                self.release()

    def stop(self):
        with self.lock:
            if self.until is not None:
                self.release()

    def inhibit(self):
        from gi.repository import GLib
        try:
            self.bus = self.bus or self.bus_factory()
        except Exception:
            return
        for service in SERVICES:
            name, path, interface, method, _ = service
            arguments = (GLib.Variant("(susu)", (APP, 0, REASON, IDLE)) if name == "org.gnome.SessionManager"
                         else GLib.Variant("(ss)", (APP, REASON)))
            try:
                reply = self.bus.call_sync(name, path, interface, method, arguments,
                                           GLib.VariantType.new("(u)"), 0, 2000, None)
            except Exception:
                continue  # Not on this desktop.
            self.cookies.append((service, reply.unpack()[0]))

    def release(self):
        from gi.repository import GLib
        for (name, path, interface, _, method), cookie in self.cookies:
            try:
                self.bus.call_sync(name, path, interface, method, GLib.Variant("(u)", (cookie,)),
                                   None, 0, 2000, None)
            except Exception:
                pass  # The desktop forgets requests from a closed connection anyway.
        self.cookies = []
        self.until = None
