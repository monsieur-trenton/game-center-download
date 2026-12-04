"""Hide an idle Steam interface on one X11 desktop, and close Steam after a couch stream.

Idle Steam windows are minimized to the tray. Steam itself is closed only after
Game Room reports that a couch stream ended (a mark file), and only once nobody
has played, streamed, downloaded or used a Steam window for STREAM_IDLE_SECONDS.
Steam is asked to exit normally (steam -shutdown), which finishes cloud saves.
Running games are never stopped.
"""
import argparse
import ctypes as C
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time

IDLE_SECONDS = 20 * 60
STREAM_IDLE_SECONDS = 10 * 60
STREAM_MARK = 'game-room-steam-stream-ended'
STEAM_ROOTS = ('.var/app/com.valvesoftware.Steam/.local/share/Steam', '.steam/steam', '.local/share/Steam')
POLL_SECONDS = 10
STEAM_TITLES = {'Steam', 'Steam Big Picture Mode', 'Steam Big Picture'}
STEAM_EXECUTABLES = {'steam', 'steamwebhelper'}
APP_KEYS = (b'SteamAppId=', b'SteamGameId=', b'STEAM_COMPAT_APP_ID=')


@dataclass
class IdleTimer:
    last_activity: float
    seconds: int = IDLE_SECONDS
    visible: tuple = ()
    focused: bool = False

    def update(self, now, visible, focused=False, steam_input=False, busy=False):
        """Unknown activity is treated as busy. Reopening Steam starts a new wait."""
        changed = tuple(visible) != self.visible
        focus_returned = focused and not self.focused
        self.visible, self.focused = tuple(visible), focused
        if busy is not False or not visible or changed or focus_returned or steam_input:
            self.last_activity = now
            return False
        if now - self.last_activity >= self.seconds:
            self.last_activity = now
            return True
        return False


def running_games(proc=Path('/proc'), uid=None):
    """Inspect only Steam app-ID fields; never log arguments or environment data."""
    uid = os.getuid() if uid is None else uid
    uncertain = False
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            for item in (entry / 'environ').read_bytes().split(b'\0'):
                if item.startswith(APP_KEYS):
                    value = item.partition(b'=')[2]
                    if value.isdigit() and int(value) > 0:
                        return True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            try:
                uncertain |= 'com.valvesoftware.Steam' in (entry / 'cgroup').read_text()
            except OSError:
                uncertain = True
        except OSError:
            uncertain = True
    return None if uncertain else False


STREAM_CLIENTS = {'streaming_client', 'streaming_clien'}  # /proc comm is 15 bytes.


def streaming_viewer(proc=Path('/proc'), uid=None):
    """A Remote Play viewer (Steam's streaming_client) runs for this user."""
    uid = os.getuid() if uid is None else uid
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid == uid and (entry / 'comm').read_text().strip() in STREAM_CLIENTS:
                return True
        except OSError:
            continue  # Processes exit while /proc is being read.
    return False


def remote_play_active(home=None, proc=Path('/proc'), wall_time=time.time, uid=None):
    """Detect an active Remote Play stream (unverified against a live stream).

    An established TCP 27036/27037 connection is Steam's always-on control
    channel between paired computers, not a stream, so it is not used. A stream
    is a running streaming_client viewer here, or recent writes to Steam's
    streaming log (the host logs session activity there). No log contents are read.
    """
    home = Path.home() if home is None else home
    try:
        if streaming_viewer(proc, uid):
            return True
        # Recent streaming activity also protects setup/disconnection.
        for relative in ('.var/app/com.valvesoftware.Steam/.local/share/Steam',
                         '.steam/steam', '.local/share/Steam'):
            log = home / relative / 'logs/streaming_log.txt'
            if log.exists() and wall_time() - log.stat().st_mtime < 120:
                return True
        return False
    except OSError:
        return None


def downloading(home=None, wall_time=time.time):
    """A Steam download or update wrote data in the last two minutes (any library folder)."""
    home = Path.home() if home is None else home
    libraries = set()
    for relative in STEAM_ROOTS:
        root = home / relative
        libraries.add(root)
        try:
            text = (root / 'steamapps/libraryfolders.vdf').read_text(errors='replace')
        except OSError:
            continue
        for line in text.splitlines():
            parts = line.strip().split('"')
            if len(parts) >= 4 and parts[1] == 'path':
                libraries.add(Path(parts[3].replace('\\\\', '\\')))
    for library in libraries:
        folder = library / 'steamapps/downloading'
        try:
            for item in folder.iterdir():
                if wall_time() - item.stat().st_mtime < 120:
                    return True
        except OSError:
            continue
    return False


def after_stream(now, ended_at, steam_running, busy, steam_used):
    """Decide what to do with Game Room's after-stream mark.

    'clear'    Steam is gone or someone is using Steam: drop the mark, never close.
    'wait'     Not yet, or a game/stream/download/unknown state: (re)start the wait.
    'shutdown' Quiet for STREAM_IDLE_SECONDS since the stream ended.
    """
    if not steam_running or steam_used:
        return 'clear'
    if busy is not False:
        return 'wait'
    return 'shutdown' if now - ended_at >= STREAM_IDLE_SECONDS else 'idle'


def steam_running(proc=Path('/proc'), uid=None):
    uid = os.getuid() if uid is None else uid
    for entry in proc.glob('[0-9]*'):
        try:
            if entry.stat().st_uid == uid and (entry / 'comm').read_text().strip() == 'steam':
                return True
        except OSError:
            continue
    return False


def shutdown_steam(run=subprocess.run):
    """Ask the running Steam to exit normally; it syncs cloud saves first."""
    return run(['flatpak', 'run', 'com.valvesoftware.Steam', '-shutdown'], stdin=subprocess.DEVNULL,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0


def steam_tray_available(run=subprocess.run):
    try:
        result = run(['gdbus', 'call', '--session', '--dest', 'org.kde.StatusNotifierWatcher',
                      '--object-path', '/StatusNotifierWatcher', '--method',
                      'org.freedesktop.DBus.Properties.Get', 'org.kde.StatusNotifierWatcher',
                      'RegisteredStatusNotifierItems'], capture_output=True, text=True, timeout=3)
        return result.returncode == 0 and 'steam' in result.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def steam_process(pid, proc=Path('/proc'), uid=None):
    uid = os.getuid() if uid is None else uid
    try:
        root = proc / str(pid)
        return (root.stat().st_uid == uid and
                Path(os.readlink(root / 'exe')).name in STEAM_EXECUTABLES)
    except OSError:
        return False


class SteamWindows:
    def __init__(self, display_name):
        from Xlib import display, X
        self.X = X
        self.connection = display.Display(display_name)
        self.root = self.connection.screen().root
        self.atom = self.connection.intern_atom
        self.marker = self.atom('_GAME_ROOM_STEAM_IDLE_TRAY')
        self.skip = self.atom('_NET_WM_STATE_SKIP_TASKBAR')
        self.hidden = self.atom('_NET_WM_STATE_HIDDEN')

    def states(self, window):
        value = window.get_full_property(self.atom('_NET_WM_STATE'), self.X.AnyPropertyType)
        return set(value.value) if value is not None else set()

    def visible(self, window):
        return window.get_attributes().map_state == self.X.IsViewable and self.hidden not in self.states(window)

    def steam_owned(self, window):
        pid = window.get_full_property(self.atom('_NET_WM_PID'), self.X.AnyPropertyType)
        if pid is None or not len(pid.value) or not steam_process(int(pid.value[0])):
            return False
        classes = {part.lower() for part in window.get_wm_class() or ()}
        return bool(classes.intersection({'steam', 'steamwebhelper'}))

    def owned(self, window):
        if not self.steam_owned(window):
            return False
        name = window.get_full_property(self.atom('_NET_WM_NAME'), self.X.AnyPropertyType)
        title = bytes(name.value).decode(errors='replace') if name is not None else window.get_wm_name()
        return title in STEAM_TITLES

    def windows(self):
        value = self.root.get_full_property(self.atom('_NET_CLIENT_LIST'), self.X.AnyPropertyType)
        result = []
        for xid in value.value if value is not None else []:
            window = self.connection.create_resource_object('window', int(xid))
            try:
                if self.owned(window):
                    result.append(window)
            except Exception:
                continue  # A window can close while the desktop list is being read.
        return result

    def set_skip_taskbar(self, window, enabled):
        from Xlib.protocol import event
        message = event.ClientMessage(window=window, client_type=self.atom('_NET_WM_STATE'),
                                      data=(32, [int(enabled), self.skip, 0, 2, 0]))
        self.root.send_event(message, event_mask=self.X.SubstructureRedirectMask | self.X.SubstructureNotifyMask)

    def minimize(self, window, tray):
        from Xlib import Xatom
        if not self.owned(window) or not self.visible(window):
            return False
        added_skip = tray and self.skip not in self.states(window)
        window.change_property(self.marker, Xatom.CARDINAL, 32, [int(added_skip)])
        if added_skip:
            self.set_skip_taskbar(window, True)
        self.iconify(window)
        return True

    def iconify(self, window):
        """ICCCM minimization, never WM_DELETE_WINDOW, Steam exit, or a process signal."""
        from Xlib import Xutil
        from Xlib.protocol import event
        message = event.ClientMessage(window=window, client_type=self.atom('WM_CHANGE_STATE'),
                                      data=(32, [Xutil.IconicState, 0, 0, 0, 0]))
        self.root.send_event(message, event_mask=self.X.SubstructureRedirectMask | self.X.SubstructureNotifyMask)
        self.connection.flush()

    def activate(self, window):
        """Ask the window manager to raise and focus a window (as a pager would)."""
        from Xlib.protocol import event
        message = event.ClientMessage(window=window, client_type=self.atom('_NET_ACTIVE_WINDOW'),
                                      data=(32, [2, self.X.CurrentTime, 0, 0, 0]))
        self.root.send_event(message, event_mask=self.X.SubstructureRedirectMask | self.X.SubstructureNotifyMask)
        self.connection.flush()

    def active(self):
        value = self.root.get_full_property(self.atom('_NET_ACTIVE_WINDOW'), self.X.AnyPropertyType)
        xid = int(value.value[0]) if value is not None and len(value.value) else 0
        return self.connection.create_resource_object('window', xid) if xid else None

    def client_windows(self):
        value = self.root.get_full_property(self.atom('_NET_CLIENT_LIST'), self.X.AnyPropertyType)
        return [self.connection.create_resource_object('window', int(xid))
                for xid in (value.value if value is not None else [])]

    def pid(self, window):
        value = window.get_full_property(self.atom('_NET_WM_PID'), self.X.AnyPropertyType)
        return int(value.value[0]) if value is not None and len(value.value) else None

    def restore_taskbar(self, windows, stopping=False):
        for window in windows:
            try:
                value = window.get_full_property(self.marker, self.X.AnyPropertyType)
                if value is not None and (stopping or self.visible(window)):
                    if len(value.value) and value.value[0]:
                        self.set_skip_taskbar(window, False)
                    window.delete_property(self.marker)
            except Exception:
                continue
        self.connection.flush()

    def activity(self, windows):
        from Xlib.ext import screensaver  # Registers the extension with Python Xlib.
        active = self.root.get_full_property(self.atom('_NET_ACTIVE_WINDOW'), self.X.AnyPropertyType)
        focused = (active is not None and int(active.value[0]) != 0 and self.steam_owned(
            self.connection.create_resource_object('window', int(active.value[0]))))
        idle = self.root.screensaver_query_info().idle / 1000
        return focused, idle

    def close(self):
        try:
            self.restore_taskbar(self.windows(), stopping=True)
        finally:
            self.connection.close()


class GamepadActivity:
    def __init__(self):
        from .controller import SDL
        self.sdl = SDL()
        self.sdl.scan()
        self.values = {}

    def poll(self):
        from .controller import Event, decode
        event, active = Event(), False
        for _ in range(4096):
            if not self.sdl.lib.SDL_PollEvent(C.byref(event)):
                break
            if event.type in (0x605, 0x606):
                self.sdl.scan()
                self.values.clear()
            raw = decode(event)
            if raw:
                instance, (kind, index, value) = raw
                key = (instance, kind, index)
                if value and self.values.get(key) != value:
                    active = True
                self.values[key] = value
        return active

    def close(self):
        self.sdl.close()


def inspect_desktop(desktop, restore=True):
    windows = desktop.windows()
    if restore:
        desktop.restore_taskbar(windows)
    visible = [window for window in windows if desktop.visible(window)]
    focused, input_idle = desktop.activity(visible)
    games, stream = running_games(), remote_play_active()
    busy = None if games is None or stream is None else games or stream
    return visible, focused, input_idle, busy, games, stream


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--inspect', action='store_true', help='Read-only status; never minimize')
    mode.add_argument('--daemon', action='store_true')
    parser.add_argument('--display', default=os.environ.get('DISPLAY', ':0'))
    args = parser.parse_args()
    desktop = SteamWindows(args.display)
    if args.inspect:
        visible, focused, idle, busy, games, stream = inspect_desktop(desktop, restore=False)
        print(json.dumps({'idle_minutes': IDLE_SECONDS // 60, 'visible_steam_windows': len(visible),
                          'steam_focused': focused, 'desktop_input_idle_seconds': round(idle, 1),
                          'game_active': games, 'remote_play_active': stream,
                          'activity_unknown': busy is None, 'steam_tray_available': steam_tray_available()}))
        desktop.connection.close()
        return
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
    token = hashlib.sha256(args.display.encode()).hexdigest()[:12]
    lock = (runtime / ('game-room-steam-idle-' + token + '.lock')).open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.error('The Steam idle helper is already running on this display.')
    pad = GamepadActivity()
    timer = IdleTimer(time.monotonic())
    stopped = False
    previous_status = None

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(json.dumps({'event': 'started', 'idle_seconds': IDLE_SECONDS}), flush=True)
    try:
        while not stopped:
            started = time.monotonic()
            try:
                visible, focused, idle, busy, games, stream = inspect_desktop(desktop)
                pad_active = pad.poll()
                activity = focused and (idle <= POLL_SECONDS + 1 or pad_active)
                due = timer.update(started, tuple(window.id for window in visible), focused, activity, busy)
                status = (len(visible), focused, games, stream, busy is None)
                if status != previous_status:
                    print(json.dumps({'event': 'status', 'visible_windows': len(visible),
                                      'steam_focused': focused, 'game_active': games,
                                      'stream_active': stream, 'activity_unknown': busy is None}), flush=True)
                    previous_status = status
                mark = runtime / STREAM_MARK
                if mark.exists():
                    try:
                        ended_at = float(mark.read_text())
                    except (OSError, ValueError):
                        ended_at = time.time()
                    load = None if busy is None else busy or downloading()
                    decision = after_stream(time.time(), ended_at, steam_running(), load, bool(activity))
                    if decision == 'clear':
                        mark.unlink(missing_ok=True)
                        print(json.dumps({'event': 'after_stream_cleared', 'steam_used': bool(activity)}), flush=True)
                    elif decision == 'wait':
                        mark.write_text(str(time.time()))  # Busy again: the 10 minutes start over.
                    elif decision == 'shutdown':
                        mark.unlink(missing_ok=True)
                        print(json.dumps({'event': 'steam_shutdown_requested', 'ok': shutdown_steam()}), flush=True)
                if due:
                    tray = steam_tray_available()
                    count = sum(desktop.minimize(window, tray) for window in visible)
                    print(json.dumps({'event': 'minimize_requested', 'windows': count, 'tray': tray}), flush=True)
            except Exception as error:
                timer.last_activity = time.monotonic()
                print(json.dumps({'event': 'probe_failed', 'type': type(error).__name__}), flush=True)
                from Xlib.error import ConnectionClosedError, DisplayConnectionError
                if isinstance(error, (ConnectionClosedError, DisplayConnectionError)):
                    # Let the user service reconnect with the next desktop's
                    # Xauthority after logout/display restart.
                    raise
            while not stopped and time.monotonic() - started < POLL_SECONDS:
                time.sleep(0.2)
    finally:
        pad.close()
        desktop.close()


if __name__ == '__main__':
    main()
