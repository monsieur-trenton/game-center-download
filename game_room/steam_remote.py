"""Observe the existing native Steam LAN route without starting a stream."""
import ipaddress
import socket
import subprocess
import time

from .storage import load_json
from . import settings, stream_client

CONNECTED = "Steam Remote Play connected"
LISTENING = "Steam host online · waiting for the Steam client"
OFFLINE = "Steam Remote Play offline"

GREEN, YELLOW, RED, OFF = "green", "yellow", "red", "off"
HOST_STATES = {"running", "starting", "stopped", "signed-out", "start-failed"}

# Runs on the streaming PC as its owner. Starts only the existing Steam (Flatpak or not), hidden to
# the tray, inside the owner's signed-in desktop; never stops or restarts an existing Steam.
HOST_STEAM = """import os, subprocess, sys, time
from pathlib import Path
uid = os.getuid()
# Game Room's after-stream note for the Steam idle helper on the streaming PC: Steam
# closes 10 minutes after a couch stream ends unless someone plays or uses it.
mark = Path('/run/user') / str(uid) / 'game-room-steam-stream-ended'
if sys.argv[1:] == ['stream-ended']:
    tmp = mark.with_suffix('.tmp')
    tmp.write_text(str(time.time()))
    tmp.replace(mark)
    print('noted')
    raise SystemExit
if sys.argv[1:] == ['stream-started']:
    mark.unlink(missing_ok=True)
    print('noted')
    raise SystemExit
def run(*argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=10)
def steam_running():
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            if proc.stat().st_uid == uid and (proc / 'comm').read_text().strip() == 'steam':
                return True
        except OSError:
            continue
    return False
def desktop_signed_in():
    for line in run('loginctl', 'list-sessions', '--no-legend', '--no-pager').stdout.splitlines():
        f = line.split()
        if len(f) < 4 or f[1] != str(uid) or f[3] != 'seat0':
            continue
        info = dict(x.split('=', 1) for x in run('loginctl', 'show-session', f[0], '--no-pager',
                    '-p', 'Active', '-p', 'Display').stdout.splitlines() if '=' in x)
        if info.get('Active') == 'yes' and info.get('Display'):
            return True
    return False
def steam_command():
    # The Flatpak Steam when it is installed, otherwise the distribution's steam.
    try:
        if run('flatpak', 'info', 'com.valvesoftware.Steam').returncode == 0:
            return ['flatpak', 'run', 'com.valvesoftware.Steam']
    except (OSError, subprocess.SubprocessError):
        pass
    return ['steam']
if steam_running():
    print('running')
elif run('systemctl', '--user', 'is-active', 'game-room-steam-start.service').stdout.strip() == 'active':
    print('starting')
elif not desktop_signed_in():
    print('signed-out')
elif sys.argv[1:] == ['start']:
    started = run('systemd-run', '--user', '--collect', '--quiet', '--unit=game-room-steam-start',
                  '--description=Steam started by Game Room', '-p', 'KillMode=process',
                  '--', *steam_command(), '-silent')
    print('starting' if started.returncode == 0 else 'start-failed')
else:
    print('stopped')
"""


def status():
    address = load_json(stream_client.CONFIG, {}).get("address", "").split(":")[0]
    if not address:
        return "Steam host address unavailable"
    host = str(ipaddress.IPv4Address(address))
    result = subprocess.run(["ss", "-Hntp", "state", "established"], capture_output=True,
                            text=True, check=True, timeout=2)
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 5 and '"steam",' in line and fields[3] == f"{host}:27036":
            return CONNECTED
    try:
        with socket.create_connection((host, 27036), timeout=2):
            return LISTENING
    except OSError:
        return OFFLINE


def host_steam(start=False):
    """Report Steam on the streaming PC; with start=True, open it hidden if it is closed."""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3", "-c",
                                 HOST_STEAM, *(["start"] if start else []), timeout=15).strip()
    if reply not in HOST_STATES:
        raise ValueError("Unknown host Steam status.")
    return reply


def note_stream(ended):
    """Tell the streaming PC a couch Steam stream started or ended (arms or clears the idle close)."""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3", "-c", HOST_STEAM,
                                 "stream-ended" if ended else "stream-started", timeout=15).strip()
    if reply != "noted":
        raise ValueError(f"{settings.server_name()} did not record the stream change.")


class Light:
    """Turn the Remote Play probe into a green/yellow/red light, starting host Steam once in a while."""
    RETRY_SECONDS = 180   # between start attempts on the streaming PC
    PATIENCE_SECONDS = 180  # Steam open but not answering Remote Play before going red

    def __init__(self, clock=time.monotonic, probe=None, host=None):
        self.clock = clock
        self.probe = probe or status
        self.host = host or host_steam
        self.last_start = None
        self.waiting_since = None

    def check(self, allow_start, wanted=True):
        """wanted: someone is choosing a Steam game. Closed Steam starts only then, so
        Game Room never reopens Steam that the streaming PC closed after a stream."""
        try:
            message = self.probe()
        except Exception:
            message = OFFLINE
        if message == CONNECTED:
            self.waiting_since = None
            return GREEN, "Steam ready"
        if message == LISTENING:
            self.waiting_since = None
            return YELLOW, f"Steam online · linking this {settings.computer_name()}…"
        if message != OFFLINE:
            return RED, message
        try:
            state = self.host()
        except Exception:
            self.waiting_since = None
            return RED, "Unreachable · check that it is on"
        now = self.clock()
        if state in ("running", "starting"):
            self.waiting_since = self.waiting_since if self.waiting_since is not None else now
            if now - self.waiting_since >= self.PATIENCE_SECONDS:
                return RED, "Steam is open but not answering · check its sign-in"
            return YELLOW, "Steam starting…"
        self.waiting_since = None
        if state == "signed-out":
            return RED, "Desktop signed out · Steam can’t start"
        if not wanted:
            return OFF, "Steam asleep · starts when you choose a Steam game"
        if not allow_start:
            return RED, "Steam is closed"
        if self.last_start is not None and now - self.last_start < self.RETRY_SECONDS:
            return RED, "Steam didn’t stay open · retrying soon"
        self.last_start = now
        try:
            state = self.host(start=True)
        except Exception:
            return RED, "Unreachable · check that it is on"
        if state in ("running", "starting"):
            self.waiting_since = now
            return YELLOW, "Starting Steam…"
        if state == "signed-out":
            return RED, "Desktop signed out · Steam can’t start"
        return RED, "Steam couldn’t start"


def installed(appid):
    """Read only the host client's registered libraries for the selected title."""
    code = """from pathlib import Path
import re, sys
home = Path.home()
root = home / '.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps'
folders = (root / 'libraryfolders.vdf').read_text()
paths = re.findall(r'"path"\\s+"([^"]+)"', folders)
print(int(any((Path(p) / 'steamapps' / ('appmanifest_' + sys.argv[1] + '.acf')).is_file() for p in paths)))
"""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3",
                                 "-c", code, appid, timeout=4).strip()
    if reply not in ("1", "0"):
        raise ValueError("Unknown host library status.")
    return reply == "1"


def game_running(appid):
    """Only an exact host game marker can credit a Steam title to recents."""
    code = """import os,sys
from pathlib import Path
marker = b'SteamAppId=' + sys.argv[1].encode()
for proc in Path('/proc').glob('[0-9]*'):
    try:
        if proc.stat().st_uid == os.getuid() and marker in (proc/'environ').read_bytes().split(b'\\0'):
            print(1)
            break
    except (PermissionError, FileNotFoundError, ProcessLookupError):
        continue
else:
    print(0)
"""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3",
                                 "-c", code, appid, timeout=4).strip()
    if reply not in ("1", "0"):
        raise ValueError("Unknown host game status.")
    return reply == "1"


# Runs on the streaming PC. Did host Steam drop the streamed pads as "zombie controllers"
# while this game was starting? On December 3 it did, about five seconds after
# launch; Moomins then never saw a controller and sat on its splash screen.
PADS_DROPPED = """import os, re, sys, time
from pathlib import Path
appid, window = sys.argv[1], float(sys.argv[2])
logs = [Path(p) for p in sys.argv[3:]] or [Path.home() / p for p in (
    '.var/app/com.valvesoftware.Steam/.local/share/Steam/logs/controller.txt',
    '.local/share/Steam/logs/controller.txt', '.steam/steam/logs/controller.txt')]
marker = b'SteamAppId=' + appid.encode()
tick = os.sysconf('SC_CLK_TCK')
boot = next(float(line.split()[1]) for line in open('/proc/stat') if line.startswith('btime '))
start = None
for proc in Path('/proc').glob('[0-9]*'):
    try:
        if proc.stat().st_uid != os.getuid() or marker not in (proc / 'environ').read_bytes().split(b'\\0'):
            continue
        began = boot + int((proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]) / tick
        start = began if start is None else min(start, began)
    except (OSError, ValueError, IndexError):
        continue
if start is None:
    print('none')
    raise SystemExit
log = next((p for p in logs if p.is_file()), None)
if log is None:
    print('unknown')
    raise SystemExit
with log.open('rb') as f:
    f.seek(max(0, log.stat().st_size - 262144))
    text = f.read().decode('utf-8', 'replace')
pattern = re.compile(r'^\\[(\\d{4}-\\d\\d-\\d\\d \\d\\d:\\d\\d:\\d\\d)\\] Disconnecting zombie controller', re.M)
dropped = any(start - 2 <= time.mktime(time.strptime(m[1], '%Y-%m-%d %H:%M:%S')) <= start + window
              for m in pattern.finditer(text))
print('dropped' if dropped else 'ok')
"""

# Runs on the streaming PC. Ask the game's own window to close (as its close button
# would) and wait for every process of that launch to end. Never kills anything.
CLOSE_GAME = """import os, subprocess, sys, time
from pathlib import Path
appid, wait = sys.argv[1], float(sys.argv[2])
uid = os.getuid()
marker = b'SteamAppId=' + appid.encode()
def run(*argv, env=None):
    return subprocess.run(argv, capture_output=True, text=True, timeout=10, env=env)
def game_pids():
    pids = set()
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            if proc.stat().st_uid == uid and marker in (proc / 'environ').read_bytes().split(b'\\0'):
                pids.add(proc.name)
        except OSError:
            continue
    return pids
def desktop_display():
    for line in run('loginctl', 'list-sessions', '--no-legend', '--no-pager').stdout.splitlines():
        f = line.split()
        if len(f) < 4 or f[1] != str(uid) or f[3] != 'seat0':
            continue
        info = dict(x.split('=', 1) for x in run('loginctl', 'show-session', f[0], '--no-pager',
                    '-p', 'Active', '-p', 'Display').stdout.splitlines() if '=' in x)
        if info.get('Active') == 'yes' and info.get('Display'):
            return info['Display']
    return ':0'
if not game_pids():
    print('gone')
    raise SystemExit
env = dict(os.environ, DISPLAY=desktop_display())
# Proton names every game window's class steam_app_<appid>; the window's own pid
# is from inside the game's container, so it cannot be matched to host pids.
windows = [f[0] for f in (line.split() for line in run('wmctrl', '-lx', env=env).stdout.splitlines())
           if len(f) >= 3 and f[2].split('.')[0] == 'steam_app_' + appid]
if not windows:
    print('no-window')
    raise SystemExit
for window in windows:
    run('wmctrl', '-i', '-c', window, env=env)
deadline = time.monotonic() + wait
while time.monotonic() < deadline:
    if not game_pids():
        print('closed')
        raise SystemExit
    time.sleep(1)
print('still-running')
"""

PAD_REPLIES = {"dropped", "ok", "none", "unknown"}
CLOSE_REPLIES = {"closed", "gone", "no-window", "still-running"}


def pads_dropped(appid, window=60):
    """'dropped' when host Steam disconnected the streamed pads within `window`
    seconds of this game's launch on the streaming PC."""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3", "-c",
                                 PADS_DROPPED, appid, str(window), timeout=8).strip()
    if reply not in PAD_REPLIES:
        raise ValueError("Unknown host controller status.")
    return reply


def close_game(appid, wait=25):
    """Close the game's window on the streaming PC and wait for it to exit; 'closed' on success."""
    reply = stream_client.remote(load_json(stream_client.CONFIG, {}), "/usr/bin/python3", "-c",
                                 CLOSE_GAME, appid, str(wait), timeout=wait + 15).strip()
    if reply not in CLOSE_REPLIES:
        raise ValueError("Unknown host close status.")
    return reply


def connect_button(appid, verify_session):
    """Activate only Steam's existing Connect action on the exact game's visible page."""
    import pyatspi
    from pathlib import Path
    title = next((g["title"] for g in settings.load_personal("steam-games.json", {"games": []})["games"]
                  if g["appid"] == appid), None)
    if not title:
        return False
    for app in pyatspi.Registry.getDesktop(0):
        if not app or app.name not in ("Chromium", "Steam", "steamwebhelper"):
            continue
        exe = Path(f"/proc/{app.get_process_id()}/exe")
        if exe.resolve().name not in ("steamwebhelper", "steam"):
            continue
        for frame in app:
            if frame is None or not frame.getState().contains(pyatspi.STATE_ACTIVE):
                continue
            pending, matches, found, count = [frame], [], False, 0
            while pending and count < 2500:
                node = pending.pop()
                count += 1
                if node is None:
                    continue
                name = (node.name or "").strip()
                if node.getState().contains(pyatspi.STATE_SHOWING):
                    found |= name.casefold() == title.casefold()
                    if name.casefold() in ("connect", "reconnect") and node.getRoleName() == "push button":
                        matches.append(node)
                pending.extend(child for child in node)
            if found and len(matches) == 1 and verify_session():
                action = matches[0].queryAction()
                return any(action.doAction(i) for i in range(action.nActions)
                           if action.getName(i).lower() in ("click", "press", "activate"))
    return False
