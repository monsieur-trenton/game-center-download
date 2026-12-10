"""Wait for Steam games, preserving the Steam client and background save sync."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

from . import settings
from .lifecycle import ExitWatch, marked_processes, windows
from .retro_display import ensure_tv_mode, open_mode_monitor, poll_mode_guard

STEAM_START_SECONDS = 60
STEAM_NOT_READY = 24  # Steam did not come up in time; distinct from 20-23.


def steam_windows(env, visible_only=False):
    found = [w for w in windows(env) if w["title"] in ("Steam Big Picture Mode", "Steam Big Picture")]
    if not visible_only or not found:
        return found
    from .steam_idle_tray import SteamWindows
    from Xlib.error import BadWindow
    desktop = SteamWindows(env["DISPLAY"])
    try:
        visible = []
        for item in found:
            try:
                if desktop.visible(desktop.connection.create_resource_object('window', item['id'])):
                    visible.append(item)
            except BadWindow:
                continue
        return visible
    finally:
        desktop.connection.close()


def release_big_picture(env):
    """Hide the completed Steam interface, retaining the client and save sync.

    Windows are matched by their Steam process and class, not title: the Big
    Picture overlay that the controller's Home button opens has no title.
    """
    from .steam_idle_tray import SteamWindows
    desktop = None
    try:
        desktop = SteamWindows(env["DISPLAY"])
        for window in desktop.client_windows():
            try:
                if desktop.steam_owned(window) and desktop.visible(window):
                    desktop.iconify(window)
            except Exception:
                continue  # A window can close while the list is being read.
    except Exception:
        pass  # A UI cleanup failure cannot kill Steam or prevent returning.
    finally:
        if desktop:
            desktop.connection.close()


FOCUS_GRACE = 20  # Seconds the Mac's Big Picture may hold the screen over a live stream.


class StreamFocus:
    """Give the screen back to a live stream when the Mac's own Big Picture keeps it.

    The controller's Home button also opens the Mac's Big Picture menu over the
    stream. On December 2 it never handed focus back: the TV stayed black with the
    game's sound playing. After FOCUS_GRACE seconds, minimise Big Picture and
    activate the stream viewer again. Any failure leaves the screen as it is.
    """
    def __init__(self, env, grace=FOCUS_GRACE, clock=time.monotonic, desktop=None):
        self.env, self.grace, self.clock = env, grace, clock
        self.desktop, self.since = desktop, None

    def poll(self, viewer_pids):
        """Returns True when it handed the screen back to the viewer."""
        if not viewer_pids:
            self.since = None
            return False
        try:
            if self.desktop is None:
                from .steam_idle_tray import SteamWindows
                self.desktop = SteamWindows(self.env["DISPLAY"])
            desktop = self.desktop
            active = desktop.active()
            if active is None or not desktop.steam_owned(active):
                self.since = None
                return False
            now = self.clock()
            if self.since is None:
                self.since = now
            if now - self.since < self.grace:
                return False
            from .lifecycle import process_family
            family = set()
            for pid in viewer_pids:
                family |= process_family(pid)
            windows = desktop.client_windows()
            viewer = next((w for w in windows if desktop.pid(w) in family), None)
            if viewer is None:
                return False
            for window in windows:
                if window != viewer and desktop.steam_owned(window) and desktop.visible(window):
                    desktop.iconify(window)
            desktop.activate(viewer)
            self.since = None
            return True
        except Exception:
            self.close()  # Reconnect on the next poll; never end the stream over this.
            return False

    def close(self):
        if self.desktop is not None:
            try:
                self.desktop.connection.close()
            except Exception:
                pass
        self.desktop = None


PAD_WINDOW = 75     # Seconds after the game is confirmed to look for dropped pads.
PAD_INTERVAL = 5    # Between those checks on the streaming PC.
RESTART_WAIT = 30   # For the viewer to end after the game was closed for a restart.


class PadRestart:
    """Restart a streamed game once when host Steam drops the pads as it starts.

    On December 3, Steam on the streaming PC disconnected both forwarded pads as
    "zombie controllers" about five seconds after Moomins launched, then reattached
    them. The game never saw a controller and sat on its splash screen; a relaunch
    fixed it. Only drops near launch count, only one restart per session, and the
    game is only asked to close, never killed.
    """
    def __init__(self, appid, clock=time.monotonic):
        self.appid, self.clock = appid, clock
        self.since = self.next = None
        self.done = False

    def check(self):
        """Call while the game and its viewer are live. True once the game was closed for a restart."""
        if self.done:
            return False
        now = self.clock()
        if self.since is None:
            self.since = now
        if now - self.since > PAD_WINDOW:
            self.done = True
            return False
        if self.next is not None and now < self.next:
            return False
        self.next = now + PAD_INTERVAL
        from .steam_remote import close_game, pads_dropped
        try:
            if pads_dropped(self.appid) != "dropped":
                return False
        except Exception:
            return False  # An unanswered check never closes a game.
        self.done = True
        print("Steam dropped the controllers while the game started; restarting it.", file=sys.stderr)
        try:
            return close_game(self.appid) == "closed"
        except Exception:
            return False


def steam_running(home=None, proc=Path("/proc")):
    """True when this user's Steam client process is alive (pid file or process name)."""
    home = Path.home() if home is None else home
    try:
        pid = int((home / ".steam/steam.pid").read_text().strip())
        # A stale pid file can name a reused pid; require a Steam process there.
        if (pid > 0 and (proc / str(pid)).stat().st_uid == os.getuid()
                and (proc / str(pid) / "comm").read_text().strip().startswith("steam")):
            return True
    except (OSError, ValueError):
        pass
    return bool(marked_processes(None, comm="steam", proc=proc))


def prestart_silently(env=None, spawn=subprocess.Popen):
    """Start Steam minimized at Game Room startup so a later stream starts fast.

    No-op when Steam is already running, absent, or this is an RDP session.
    Returns True only when a new Steam client was requested.
    """
    env = dict(os.environ) if env is None else env
    if env.get("XRDP_SESSION") == "1" or steam_running():
        return False
    try:
        spawn(["steam", "-silent"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def open_big_picture(env, timeout=STEAM_START_SECONDS):
    """Ask Steam for Big Picture without blocking on Debian's foreground launcher.

    /usr/games/steam hands the URI to a running client and exits; after a cold
    boot it instead stays in the foreground as Steam itself. Return True once
    the client is up, or False when it did not start within the timeout.
    """
    argv = ["steam", "steam://open/bigpicture"]
    launcher = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        code = launcher.poll()
        if code == 0:
            return True  # Handed to an already-running client.
        if code is not None:
            raise subprocess.CalledProcessError(code, argv)
        if steam_running():
            try:
                if steam_windows(env):
                    return True
            except Exception:
                pass  # wmctrl can fail while the desktop session settles.
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


class ModeGuard:
    """Hold the TV at 1080p60 for the whole Remote Play stream, not only its start."""
    def __init__(self, env):
        self.env, self.connection, self.active, self.armed = env, None, None, False

    def arm(self):
        if self.armed:
            return
        self.armed = True
        try:
            ensure_tv_mode(self.env)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # A modeset failure cannot end a working stream.
        try:
            self.connection = open_mode_monitor(self.env, repair=False)
        except Exception:
            self.connection = None  # Keep streaming with the current mode.
        self.active = self.connection

    def poll(self):
        self.active = poll_mode_guard(self.active, self.env, repair=ensure_tv_mode)

    def close(self):
        if self.connection is not None:
            try:
                self.connection.close()
            except Exception:
                pass
        self.connection = self.active = None


def observe_viewer(env, watch, attach=None, guard=None, focus=None):
    viewers = marked_processes(None, display=env.get("DISPLAY"), comm=("streaming_client", "streaming_clien"))
    viewer = bool(viewers)
    if focus is not None:
        focus.poll(viewers)
    if viewer and attach:
        attach(min(viewers))
    if viewer and guard is not None:
        guard.arm()
    elif viewer and not watch.seen:
        try:
            ensure_tv_mode(env)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # A modeset failure cannot end a working stream.
    if guard is not None:
        guard.poll()
    return viewer, watch.observe(viewer)


def run(appid=None, streaming=False, reconnect=False, attach=None):
    if appid is not None and (not appid.isascii() or not appid.isdecimal() or int(appid) <= 0):
        raise ValueError("Invalid Steam game ID.")
    env = dict(os.environ)
    guard, focus = ModeGuard(env), StreamFocus(env)
    try:
        return session(env, guard, appid, streaming, reconnect, attach, focus)
    finally:
        guard.close()
        focus.close()


def session(env, guard, appid, streaming, reconnect, attach, focus=None):
    game_watch, ui_watch = ExitWatch(), ExitWatch()
    viewer_watch = ExitWatch()
    started = time.monotonic()
    next_host_check = started
    next_identity_check = started
    remembered = False
    sent_connect = False
    pads = PadRestart(appid) if streaming else None
    restarting = None  # When the game was closed so it can start again with its pads.
    # The URI also enters Big Picture when an existing client owns Steam.
    if streaming:
        from .steam_remote import OFFLINE, installed, status
        if not appid or status() == OFFLINE:
            return 21
        try:
            if not installed(appid):
                return 22
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass  # Steam can still show its live library while host inventory is unavailable.
        if reconnect:
            from . import resume
            if not resume.verified("steam:" + appid):
                return 23
        if not open_big_picture(env):
            print("Steam is still starting. Wait a moment, then open the game again.", file=sys.stderr)
            return STEAM_NOT_READY
        # A cold start may have used part of the startup budget; time the page from here.
        started = next_host_check = next_identity_check = time.monotonic()
        argv = ["steam", "steam://nav/games/details/" + appid]
    else:
        argv = ["steam", "-applaunch", appid] if appid else ["steam", "steam://open/bigpicture"]
    # A cold-started Steam must outlive this session and keep syncing saves.
    launcher = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    while True:
        code = launcher.poll()
        if code not in (None, 0):
            return code
        if streaming:
            from .steam_remote import game_running
            viewer, viewer_exited = observe_viewer(env, viewer_watch, attach, guard, focus)
            if reconnect and not viewer_watch.seen and not sent_connect and time.monotonic() - started < 18:
                from .steam_remote import connect_button
                try:
                    sent_connect = connect_button(appid, lambda: resume.verified("steam:" + appid))
                except Exception:
                    pass  # The native game page remains available during its UI handoff.
            if restarting is not None:
                if viewer and time.monotonic() - restarting < RESTART_WAIT:
                    time.sleep(1)
                    continue
                # The stream ended with the game: show its page again, ready for Play,
                # and watch the new launch like the first one.
                restarting = None
                game_watch, ui_watch, viewer_watch = ExitWatch(), ExitWatch(), ExitWatch()
                launcher = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
                started = next_host_check = time.monotonic()
                time.sleep(1)
                continue
            if viewer_exited:
                release_big_picture(env)
                return 0 if game_watch.seen else 20
            if (viewer or game_watch.seen) and time.monotonic() >= next_host_check:
                try:
                    running = game_running(appid)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    running = None
                if viewer and running and attach and not remembered and time.monotonic() >= next_identity_check:
                    from . import resume
                    remembered = resume.remember(["steam:" + appid])
                    next_identity_check = time.monotonic() + 10
                if game_watch.observe(running if game_watch.seen else bool(viewer and running)):
                    release_big_picture(env)
                    return 0
                if viewer and running and game_watch.seen and pads.check():
                    restarting = time.monotonic()
                    time.sleep(1)
                    continue
                # Continue observing the local viewer every second. Only suspected
                # exits and initial title verification need fast remote probes.
                if running is None or (running and game_watch.seen):
                    next_host_check = time.monotonic() + 5
                else:
                    next_host_check = time.monotonic() + 1
            if not viewer and not game_watch.seen:
                try:
                    visible = bool(steam_windows(env, visible_only=True))
                except Exception:
                    visible = None  # Xlib and wmctrl can both lose a window during handoff.
                if ui_watch.observe(visible):
                    return 20
            else:
                ui_watch.observe(None)
            if not viewer_watch.seen and not ui_watch.seen and time.monotonic() - started > 180:
                raise RuntimeError("Steam did not open the game page.")
            time.sleep(1)
            continue
        games = bool(marked_processes("SteamAppId", appid, env.get("DISPLAY")))
        if not appid:
            viewer, _ = observe_viewer(env, viewer_watch, attach, guard, focus)
            if viewer and attach and not remembered and time.monotonic() >= next_identity_check:
                from . import resume
                keys = ["steam:" + g["appid"] for g in settings.load_personal("steam-games.json", {"games": []})["games"]]
                remembered = resume.remember(keys)
                next_identity_check = time.monotonic() + 10
            games = games or viewer
        if game_watch.observe(games):
            release_big_picture(env)
            return 0
        if not appid and not game_watch.seen:
            try:
                if ui_watch.observe(bool(steam_windows(env, visible_only=True))):
                    return 0
            except Exception:
                ui_watch.observe(None)
        if not game_watch.seen and not ui_watch.seen and time.monotonic() - started > 180:
            raise RuntimeError("Steam startup could not be verified. Steam was left open; return and retry.")
        time.sleep(.5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("appid", nargs="?")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    try:
        from .stream_health import monitor
        with monitor("steam", "steam:" + args.appid if args.appid else None) as attach:
            raise SystemExit(run(args.appid, args.stream, args.resume, attach))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise SystemExit("Steam could not be opened. Return to Game Room and retry.")
