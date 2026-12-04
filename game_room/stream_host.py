"""The owner's private graphics/audio workspace on the streaming PC. No credentials or saves are copied."""
import json
import os
from pathlib import Path
import secrets
import signal
import re
import subprocess
import time

BASE = Path.home() / ".local/share/game-room-host/minecraft-stream"
RUNTIME = Path(f"/run/user/{os.getuid()}/game-room-stream")
WESTON = Path.home() / ".local/share/game-room-host/staging-20261114-221306-1e5949/package-probes/weston-20261115-131619/root"
APPS = {"minecraft": "com.mojang.Minecraft", "modrinth": "com.modrinth.ModrinthApp",
        "curseforge": "com.overwolf.curseforge"}
APP_CLASSES = {"minecraft": "minecraft-launcher", "modrinth": "com.modrinth.ModrinthApp", "curseforge": "curseforge"}
# Controlled, user-facing host errors. The client may show exactly these lines;
# any other host output (logs, diagnostics) is never echoed to the TV.
USER_ERRORS = (
    "Choose an installed Minecraft launcher.",
    "The private workspace is not ready. Check its service status and retry.",
    "Additional launcher instances are running; cannot safely reopen a hidden window.",
    "This launcher is already open outside the gaming workspace. Save and close it normally before retrying.",
    "Streaming PC status is unavailable.",
    "Run the streaming workspace as your own account, not root.",
)


def game_status():
    if __package__:
        from .lifecycle import marked_processes, windows
    else:
        from lifecycle import marked_processes, windows
    state = json.loads((RUNTIME / "ready.json").read_text())
    env = app_environment(state)
    visible = any(w["title"].lower().startswith("minecraft") and "launcher" not in w["title"].lower()
                  for w in windows(env))
    java = marked_processes("PULSE_SERVER", state["pulse_server"], state["display"], comm="java")
    return {"game_visible": visible, "game_running": visible or bool(java)}


def run(argv, env=None, **kwargs):
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=True, timeout=12, **kwargs)


def wait_for(test, child, description):
    deadline = time.monotonic() + 20
    while not test():
        if child.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError(f"{description} did not become ready. See the private session logs.")
        time.sleep(.1)


class Supervised:
    """Restart one streaming component in place within a bounded crash budget."""
    def __init__(self, start, process=None, limit=3, stable=60, clock=time.monotonic):
        self.start, self.limit, self.stable, self.clock = start, limit, stable, clock
        self.process = process if process is not None else start()
        self.started, self.attempts = clock(), 0

    def alive(self):
        """Return False once the component has exhausted its restart budget."""
        if self.process.poll() is None:
            if self.attempts and self.clock() - self.started >= self.stable:
                self.attempts = 0  # A stable run earns a fresh restart budget.
            return True
        if self.attempts >= self.limit:
            return False
        self.attempts += 1
        self.process = self.start()
        self.started = self.clock()
        return True


WORKSPACE_IDLE_SECONDS = 10 * 60   # No Moonlight client this long: close games and stop.
CLOSE_GRACE_SECONDS = 60           # Time for games to save and exit after a close request.


class ClientWatch:
    """Follow Sunshine's log to tell whether a Moonlight client is connected, and
    how long the workspace has had none. The log is recreated when the workspace starts."""
    def __init__(self, log, clock=time.monotonic):
        self.log, self.clock = log, clock
        self.offset = 0
        self.connected = False
        self.since = clock()

    def poll(self):
        try:
            if self.log.stat().st_size < self.offset:
                self.offset = 0
            with self.log.open("rb") as stream:
                stream.seek(self.offset)
                data = stream.read()
        except OSError:
            return
        complete = data.rfind(b"\n") + 1  # A partly written line is read next time.
        self.offset += complete
        for line in data[:complete].splitlines():
            if b"CLIENT DISCONNECTED" in line:
                self.connected, self.since = False, self.clock()
            elif b"CLIENT CONNECTED" in line:
                self.connected = True

    def idle(self, seconds=WORKSPACE_IDLE_SECONDS):
        self.poll()
        return not self.connected and self.clock() - self.since >= seconds


def _table(proc=Path("/proc")):
    rows = {}
    for entry in proc.glob("[0-9]*"):
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            text = (entry / "stat").read_text()
            rows[int(entry.name)] = int(text[text.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    return rows


def workspace_apps(xauthority, own, proc=Path("/proc")):
    """Games and launchers started on the private display: every process launched with
    the workspace's own X authority file, plus descendants. The workspace's own
    components (own) and anything on the work desktop are excluded."""
    parents = _table(proc)
    def tree(roots):
        found, grew = set(roots), True
        while grew:
            grew = False
            for pid, ppid in parents.items():
                if ppid in found and pid not in found:
                    found.add(pid); grew = True
        return found
    mine = tree(own)
    roots = set()
    marker = b"XAUTHORITY=" + str(xauthority).encode()
    for pid in parents:
        if pid in mine:
            continue
        try:
            if marker in (proc / str(pid) / "environ").read_bytes().split(b"\0"):
                roots.add(pid)
        except OSError:
            continue
    return tree(roots) - mine


def environ_values(pids, key, proc=Path("/proc")):
    found = set()
    prefix = key.encode() + b"="
    for pid in pids:
        try:
            for item in (proc / str(pid) / "environ").read_bytes().split(b"\0"):
                if item.startswith(prefix) and len(item) > len(prefix):
                    found.add(item[len(prefix):].decode(errors="replace"))
        except OSError:
            continue
    return found


def wine_leftovers(prefixes, proc=Path("/proc")):
    """Wine helpers (wineserver, winedevice, services) still running in the given Wine
    prefixes. They outlive the game, detached from it, and keep using the processor."""
    if not prefixes:
        return set()
    wanted = {b"WINEPREFIX=" + p.encode() for p in prefixes}
    found = set()
    for entry in proc.glob("[0-9]*"):
        try:
            if entry.stat().st_uid == os.getuid() and wanted & set((entry / "environ").read_bytes().split(b"\0")):
                found.add(int(entry.name))
        except (OSError, ValueError):
            continue
    return found


def close_apps(state, own, wait=time.sleep, clock=time.monotonic, run_cmd=subprocess.run, log=print):
    """Ask every window on the private display to close (Minecraft saves its world),
    wait for the apps to exit, then end whatever ignored the request."""
    env = app_environment(state)
    # Note the games' Wine prefixes while they still run; their helpers detach later.
    prefixes = environ_values(workspace_apps(state["xauthority"], own), "WINEPREFIX")
    try:
        windows = run_cmd(["wmctrl", "-l"], env=env, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        windows = ""
    for row in windows.splitlines():
        if row.split():
            run_cmd(["wmctrl", "-i", "-c", row.split()[0]], env=env, capture_output=True, timeout=10)
    deadline = clock() + CLOSE_GRACE_SECONDS
    while workspace_apps(state["xauthority"], own) and clock() < deadline:
        wait(1)
    left = workspace_apps(state["xauthority"], own)
    for sig, pause in ((signal.SIGTERM, 15), (signal.SIGKILL, 0)):
        if not left:
            break
        for pid in left:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = clock() + pause
        while pause and workspace_apps(state["xauthority"], own) and clock() < end:
            wait(1)
        left = workspace_apps(state["xauthority"], own)
    wine = wine_leftovers(prefixes)
    for sig, pause in ((signal.SIGTERM, 10), (signal.SIGKILL, 0)):
        if not wine:
            break
        for pid in wine:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = clock() + pause
        while pause and wine_leftovers(prefixes) and clock() < end:
            wait(1)
        wine = wine_leftovers(prefixes)
    log(json.dumps({"event": "workspace_idle_close", "windows": len(windows.splitlines()),
                    "ended_after_grace": bool(left), "wine_prefixes": len(prefixes),
                    "wine_left": len(wine)}), flush=True)


def supervise(critical, sunshine, bridge=None, sleep=time.sleep, idle=lambda: False):
    """Own the workspace until a graphics/audio component exits.

    Sunshine and the input bridge restart in place, so a streaming-host crash
    never tears down Xwayland under a running game. Only an exhausted Sunshine
    budget, or a compositor/Xwayland/audio/window-manager exit, ends the workspace.
    """
    while all(p.poll() is None for p in critical):
        exited = sunshine.process.poll() is not None
        if not sunshine.alive():
            raise RuntimeError("The streaming host keeps exiting; see private logs.")
        if exited:
            print(f"Streaming host exited; restarted it in place ({sunshine.attempts}/{sunshine.limit}).", flush=True)
        if bridge and bridge.process.poll() is not None:
            (RUNTIME / "input-ready").unlink(missing_ok=True)
            if not bridge.alive():
                # Keep games alive if input needs repair; losing the bridge
                # must not tear down graphics and discard unsaved progress.
                print("Remote input needs repair; workspace and games remain running.", flush=True)
                bridge = None
        if idle():
            return  # Nobody is streaming: the caller closes the games and stops the workspace.
        sleep(.5)
    raise RuntimeError("A workspace component exited; see private logs.")


def serve():
    if os.getuid() == 0:
        raise ValueError("Run the streaming workspace as your own account, not root.")
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    if RUNTIME.stat().st_uid != os.getuid() or RUNTIME.stat().st_mode & 0o077:
        raise ValueError("Workspace runtime directory must be private.")
    if (RUNTIME / "ready.json").exists():
        raise ValueError("An existing workspace must be inspected before starting another.")
    number = next(n for n in range(90, 100) if not Path(f"/tmp/.X11-unix/X{n}").exists()
                  and not Path(f"/tmp/.X{n}-lock").exists())
    children, logs = [], []
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    def spawn(name, argv, env, mode="w"):
        # Restarts append, keeping the crashed run's diagnostics.
        log = (BASE / (name + ".log")).open(mode)
        logs.append(log)
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=log, start_new_session=True)
        children.append(process)
        return process
    try:
        packages = BASE / "packages/root"
        lib = WESTON / "usr/lib/x86_64-linux-gnu"
        graphics = {"HOME": str(RUNTIME), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                    "XDG_RUNTIME_DIR": str(RUNTIME), "WAYLAND_DISPLAY": "game-room",
                    "LD_LIBRARY_PATH": f"{lib}:{lib / 'weston'}",
                    "WESTON_MODULE_MAP": ";".join(f"{p.name}={p}" for p in lib.rglob("*.so"))}
        compositor = spawn("weston", [str(WESTON / "usr/bin/weston"), "--backend=headless", "--renderer=gl",
                            "--shell=kiosk-shell.so", "--width=1920", "--height=1080", "--no-config",
                            "--idle-time=0", "--socket=game-room"], graphics)
        wait_for(lambda: (RUNTIME / "game-room").exists(), compositor, "Private compositor")
        auth = RUNTIME / "Xauthority"
        auth.touch(mode=0o600)
        run(["xauth", "-f", str(auth)], input=f"add :{number} . {secrets.token_hex(16)}\n")
        server = spawn("xwayland", ["Xwayland", f":{number}", "-geometry", "1920x1080", "-nolisten", "tcp",
                                    "-noreset", "-auth", str(auth)], graphics)
        graphics.update(DISPLAY=f":{number}", XAUTHORITY=str(auth))
        def display_ready():
            return subprocess.run(["xrandr", "--current"], env=graphics,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        wait_for(display_ready, server, "Private X display")
        info = run(["glxinfo", "-B"], env=graphics).stdout
        if "Accelerated: yes" not in info or "llvmpipe" in info.lower():
            raise ValueError("The gaming display must have hardware acceleration.")
        app_env = dict(os.environ, DISPLAY=f":{number}", XAUTHORITY=str(auth), XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}")
        app_env.pop("WAYLAND_DISPLAY", None)
        pulse = RUNTIME / "pulse"
        pulse.mkdir(mode=0o700, exist_ok=True)
        pa = RUNTIME / "pulse.pa"
        pa.write_text(f".fail\nload-module module-native-protocol-unix socket={pulse}/native auth-anonymous=yes\n"
                      "load-module module-null-sink sink_name=game_room rate=48000 channels=2\nset-default-sink game_room\n")
        audio_bus = spawn("audio-bus", ["dbus-daemon", "--session", "--nofork",
                           "--address=unix:path=" + str(RUNTIME / "audio-bus")], app_env)
        wait_for(lambda: (RUNTIME / "audio-bus").exists(), audio_bus, "Private audio bus")
        pulse_env = dict(app_env, PULSE_RUNTIME_PATH=str(pulse), PULSE_STATE_PATH=str(pulse),
                         DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(RUNTIME / "audio-bus"),
                         LD_LIBRARY_PATH=str(packages / "usr/lib/x86_64-linux-gnu") + ":" +
                         str(packages / "usr/lib/x86_64-linux-gnu/pulseaudio") + ":" +
                         str(packages / "usr/lib/pulse-16.1+dfsg1/modules"))
        daemon = spawn("pulse", [str(packages / "usr/bin/pulseaudio"), "--daemonize=no", "--use-pid-file=no",
                       "--exit-idle-time=-1", "--disable-shm=yes", "-n", "--file=" + str(pa),
                       "--dl-search-path=" + str(packages / "usr/lib/pulse-16.1+dfsg1/modules")], pulse_env)
        wait_for(lambda: (pulse / "native").exists(), daemon, "Private audio server")
        app_env.update(PULSE_SERVER="unix:" + str(pulse / "native"), PULSE_SINK="game_room")
        wm_env = dict(app_env, LD_LIBRARY_PATH=str(packages / "usr/lib/x86_64-linux-gnu"),
                      XDG_DATA_DIRS=str(packages / "usr/share") + ":/usr/local/share:/usr/share")
        wm = RUNTIME / "openbox.xml"
        wm.write_text('<openbox_config xmlns="http://openbox.org/3.4/rc"><theme><name>Clearlooks</name></theme>'
                      '<focus><followMouse>no</followMouse><focusNew>yes</focusNew></focus>'
                      '<keyboard><keybind key="A-Tab"><action name="NextWindow"/></keybind>'
                      '<keybind key="A-F4"><action name="Close"/></keybind></keyboard></openbox_config>')
        spawn("openbox", [str(packages / "usr/bin/openbox"), "--config-file", str(wm), "--sm-disable"], wm_env)
        cfg = BASE / "sunshine/sunshine.conf"
        if not cfg.is_file():
            raise ValueError("Configure Sunshine before starting the workspace.")
        from stream_input import rule_installed
        if any(f"{name} = enabled" in cfg.read_text() for name in ("keyboard", "mouse")) and not rule_installed():
            raise ValueError("The protected input-isolation rule needs repair before remote input can start.")
        sunshine_argv = [str(BASE / "squashfs-root/AppRun"), str(cfg)]
        sunshine = spawn("sunshine", sunshine_argv, app_env)
        wait_for(lambda: (BASE / "sunshine/credentials.json").exists(), sunshine, "Streaming host")
        state = {"display": f":{number}", "xauthority": str(auth), "pulse_server": app_env["PULSE_SERVER"],
                 "started": time.time(), "renderer": next(l for l in info.splitlines() if "OpenGL renderer" in l)}
        (RUNTIME / "ready.json").write_text(json.dumps(state))
        # Kernel virtual inputs must be kept off the work seat before the
        # forwarding bridge is started. Pairing/video diagnostics may run with
        # input disabled until the protected rule has been installed.
        # Sunshine is restarted in place; every other component is critical.
        critical = [p for p in children if p is not sunshine]
        streaming = Supervised(lambda: spawn("sunshine", sunshine_argv, app_env, "a"), sunshine)
        bridge = None
        if rule_installed():
            bridge_argv = ["/usr/bin/python3", str(BASE / "stream_input.py")]
            bridge = Supervised(lambda: spawn("input", bridge_argv, app_env, "a"),
                                spawn("input", bridge_argv, app_env))
        watch = ClientWatch(BASE / "sunshine.log")
        checked = [time.monotonic()]
        def idle():
            if time.monotonic() - checked[0] < 15:  # Read the log a few times a minute, not every half second.
                return False
            checked[0] = time.monotonic()
            return watch.idle()
        supervise(critical, streaming, bridge, idle=idle)
        # Graceful idle stop: close games first so they save, then end the workspace.
        close_apps(state, {os.getpid()} | {p.pid for p in children})
        (RUNTIME / "ready.json").unlink(missing_ok=True)
    finally:
        (RUNTIME / "ready.json").unlink(missing_ok=True)
        for p in reversed(children):
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait(timeout=10)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait(timeout=3)
        for log in logs:
            log.close()


def process_start(pid):
    try:
        return Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def app_environment(state):
    if not re.fullmatch(r":9[0-9]", state["display"]):
        raise ValueError("Launchers must target the private gaming display.")
    env = dict(os.environ, DISPLAY=state["display"], XAUTHORITY=state["xauthority"],
               PULSE_SERVER=state["pulse_server"], PULSE_SINK="game_room")
    env.pop("WAYLAND_DISPLAY", None)
    return env


def spawn_app(name, state):
    with (BASE / (name + ".log")).open("a") as log:
        return subprocess.Popen(["flatpak", "run", "--env=PULSE_SERVER=" + state["pulse_server"],
                                 "--env=PULSE_SINK=game_room", "--filesystem=xdg-run/game-room-stream/pulse:ro",
                                 APPS[name]], env=app_environment(state), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True)


def launch(name):
    if name not in APPS:
        raise ValueError("Choose an installed Minecraft launcher.")
    deadline = time.monotonic() + 20
    while not (RUNTIME / "ready.json").exists():
        if time.monotonic() >= deadline:
            raise ValueError("The private workspace is not ready. Check its service status and retry.")
        time.sleep(.1)
    state = json.loads((RUNTIME / "ready.json").read_text())
    # Flatpak applications can hand off to an existing instance on the work
    # desktop. Refuse that ambiguity rather than moving or capturing work apps.
    rows = run(["flatpak", "ps", "--columns=pid,application"]).stdout.splitlines()
    matching = [r.split()[0] for r in rows if len(r.split()) == 2 and r.split()[1] == APPS[name]]
    record = RUNTIME / (name + ".json")
    if matching:
        if record.exists():
            previous = json.loads(record.read_text())
            if (str(previous["pid"]) in matching and previous.get("process_start")
                    and previous["process_start"] == process_start(previous["pid"])):
                try:
                    run(["wmctrl", "-x", "-a", APP_CLASSES[name]], env=app_environment(state))
                except subprocess.CalledProcessError:
                    if len(matching) != 1:
                        raise ValueError("Additional launcher instances are running; cannot safely reopen a hidden window.")
                    # Only a verified workspace instance can receive this
                    # reopen request; never hand off to a work-desktop app.
                    spawn_app(name, state)
                return {"already_running": True, "application": name}
        raise ValueError("This launcher is already open outside the gaming workspace. Save and close it normally before retrying.")
    p = spawn_app(name, state)
    record.write_text(json.dumps({"pid": p.pid, "process_start": process_start(p.pid)}))
    return {"started": True, "application": name, "pid": p.pid}


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["serve"]:
        serve()
    elif sys.argv[1:] == ["status"]:
        try:
            print(json.dumps(game_status()))
        except (OSError, ValueError, subprocess.SubprocessError):
            sys.exit("Streaming PC status is unavailable.")
    elif sys.argv[1:] == ["control-context"]:
        if __package__:
            from .stream_context import monitor
        else:
            from stream_context import monitor
        monitor()
    elif len(sys.argv) == 3 and sys.argv[1] == "launch":
        try:
            print(json.dumps(launch(sys.argv[2])))
        except ValueError as error:
            sys.exit(str(error))
        except (OSError, KeyError):
            sys.exit("The private workspace is not ready. Check its service status and retry.")
    else:
        sys.exit("Use serve or launch minecraft|modrinth|curseforge.")
