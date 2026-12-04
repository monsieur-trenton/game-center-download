"""Launch the private Minecraft workspace and own one Moonlight client."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

from .storage import private_dir, load_json, save_json
from .lifecycle import ExitWatch, close_owned_window
from .audio_output import tv_output
from .retro_display import open_mode_monitor, ensure_tv_mode, poll_mode_guard
from .stream_host import USER_ERRORS
from . import heroic, heroic_host, settings

CONFIG = Path.home() / ".config/game-room/stream.json"
APPS = {"minecraft", "modrinth", "curseforge"}


def configured():
    value = load_json(CONFIG, {})
    return value.get("enabled") is True and Path(value.get("moonlight", "/missing")).is_file()


def command(application):
    if application not in APPS and not heroic.valid(application):
        raise ValueError(f"Choose a title installed on {settings.server_name()}.")
    return [sys.executable, "-m", "game_room.stream_client", application]


def remote(config, *args, timeout=45):
    argv = ["ssh", "-T", "-F", config["ssh_config"], settings.ssh_host(), shlex.join(args)]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        text = p.stderr.strip()
        if "already open outside" in text:
            raise RuntimeError(f"This launcher is already open on another {settings.server_name()} desktop. Save and close it normally, then retry.")
        # Show only the host's controlled messages, never app logs/tokens.
        host = next((line.strip() for line in reversed(text.splitlines()) if line.strip() in USER_ERRORS + heroic_host.ERRORS), None)
        if host:
            raise RuntimeError(host)
        if p.returncode == 255:  # ssh itself could not reach or authenticate to the host.
            raise RuntimeError(f"Could not connect to {settings.server_name()}. Check the network and try again.")
        raise RuntimeError(f"{settings.server_name()} could not complete the request. Retry, or check its gaming workspace service.")
    return p.stdout


def check_connection():
    """Read-only LAN probe; no workspace start or desktop focus change."""
    config = load_json(CONFIG, {})
    if not configured():
        raise RuntimeError(f"Streaming from {settings.server_name()} has not been set up.")
    code = ("import json,os;from pathlib import Path;"
            "r=Path('/run/user')/str(os.getuid())/'game-room-stream';"
            "print(json.dumps({'workspace_ready':(r/'ready.json').exists()}))")
    result = json.loads(remote(config, "/usr/bin/python3", "-c", code, timeout=6))
    if type(result.get("workspace_ready")) is not bool:
        raise ValueError("Invalid streaming PC status")
    return result


@contextmanager
def audio_output(base):
    """Route Moonlight playback for the current TV or remote desktop session."""
    env = dict(os.environ)
    loader = None
    log = None
    try:
        if os.environ.get("XRDP_SESSION") == "1":
            env, loader, log = start_rdp_audio(base, env)
        else:
            env = tv_output(env)
            if env.get("DISPLAY", "").split(".")[0] == ":0":
                # Moonlight probes audio and then reopens it for playback. Let SDL
                # reopen the default device routed by Pulse, using the TV sink above.
                env.pop("SDL_AUDIO_DEVICE_NAME", None)
        yield env
    finally:
        if loader and loader.poll() is None:
            loader.terminate()
            try:
                loader.wait(timeout=4)
            except subprocess.TimeoutExpired:
                loader.kill()
                loader.wait()
        if log:
            log.close()


def start_rdp_audio(base, env):
    """Create one output, cleaning up even if readiness fails."""
    loader = None
    log = None
    try:
        display = os.environ.get("DISPLAY", "").split(":")[-1].split(".")[0]
        if not display.isdigit() or not 10 <= int(display) <= 79:
            raise RuntimeError("Could not identify this remote desktop's audio channel.")
        name = "game-room-rdp-stream-" + display
        description = f"Game Room remote audio (RDP {display})"
        env.update(XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}", XRDP_SOCKET_PATH="/run/xrdp/sockdir",
                   XRDP_PULSE_SINK_SOCKET="xrdp_chansrv_audio_out_socket_" + display)
        args = f'sink.node.latency=2048 audio.rate=44100 sink.stream.props={{ node.name={name} node.description="{description}" priority.session=1 }}'
        log = (base / "audio.log").open("w")
        loader = subprocess.Popen(["pw-cli", "-m", "-d", "load-module", "libpipewire-module-xrdp", args],
                                  env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        env["PULSE_SINK"] = name
        env["SDL_AUDIODRIVER"] = "pulseaudio"
        # SDL enumerates PulseAudio outputs and can ignore PULSE_SINK when it
        # opens its default device. Select the exact SDL-visible description.
        env["SDL_AUDIO_DEVICE_NAME"] = description
        deadline = time.monotonic() + 5
        while True:
            p = subprocess.run(["pactl", "list", "short", "sinks"], env=env, capture_output=True, text=True, timeout=3)
            if any(name == line.split()[1] for line in p.stdout.splitlines() if len(line.split()) > 1):
                break
            if loader.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Remote audio output did not initialize. Reconnect RDP with audio set to Local.")
            time.sleep(.1)
        return env, loader, log
    except BaseException:
        if loader and loader.poll() is None:
            loader.terminate()
            try:
                loader.wait(timeout=4)
            except subprocess.TimeoutExpired:
                loader.kill()
                loader.wait()
        if log:
            log.close()
        raise


def launch(application, reconnect=False):
    if application not in APPS and not heroic.valid(application):
        raise ValueError("Unknown remote launcher.")
    os.umask(0o077)
    base = private_dir(Path.home() / ".config/game-room/stream-client")
    error_path = base / "error.json"
    error_path.unlink(missing_ok=True)
    config = load_json(CONFIG, {})
    if not configured():
        raise RuntimeError("The private game stream has not finished setup.")
    runtime = Path(f"/run/user/{os.getuid()}")
    lock = (runtime / "game-room-stream-client.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(f"A game stream is already open on another desktop on this {settings.computer_name()}. Close that stream before reopening it.")
    if heroic.valid(application):
        save_json(base / "launch.json", {"pid": os.getpid(), "message": f"Connecting to {settings.server_name()}…"})
    if reconnect:
        from .resume import verified
        if not verified("stream:" + application):
            raise RuntimeError(f"That {settings.server_name()} session has ended.")
    else:
        remote(config, "systemctl", "--user", "start", "game-room-stream-host.service")
        if heroic.valid(application):
            save_json(base / "launch.json", {"pid": os.getpid(), "message": "Starting the game on the private display…"})
            heroic.call(config, "launch", application[4:], timeout=45)
            save_json(base / "launch.json", {"pid": os.getpid(), "message": "Opening Moonlight and waiting for the game window…"})
        else:
            remote(config, "/usr/bin/python3", config["host_script"], "launch", application)
    with audio_output(base) as env:
        from .stream_controls import MAPPER, Mapper, configured_controller
        controller = (configured_controller() if os.environ.get("XRDP_SESSION") != "1" and MAPPER.is_file() else None)
        mapper = None
        if controller or os.environ.get("XRDP_SESSION") == "1":
            # This route forwards keyboard/mouse only. A separate mapper reads
            # the controller, so Moonlight must not emulate a second mouse.
            env["SDL_GAMECONTROLLER_IGNORE_DEVICES_EXCEPT"] = "0xffff/0xfffe"
        if controller:
            env["SDL_MOUSE_RELATIVE_MODE_WARP"] = "1"
        env["XDG_CONFIG_HOME"] = str(Path.home() / ".config/game-room/moonlight")
        args = [config["moonlight"], "stream", config["address"], "Game Room", "--1080", "--fps", "30",
                "--bitrate", "12000", "--video-codec", "H.264", "--audio-config", "stereo", "--audio-on-host",
                "--no-quit-after", "--no-background-gamepad", "--capture-system-keys", "never",
                "--absolute-mouse" if os.environ.get("XRDP_SESSION") == "1" else "--no-absolute-mouse",
                "--display-mode", "windowed" if os.environ.get("XRDP_SESSION") == "1" else "fullscreen"]
        with (base / "moonlight.log").open("w") as log:
            monitor_connection = None
            try:
                monitor_connection = open_mode_monitor(env)
            except Exception:
                log.write("TV mode monitor is unavailable; continuing with the current display mode.\n")
                log.flush()
            try:
                process = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            except Exception:
                if monitor_connection:
                    monitor_connection.close()
                raise
            try:
                if controller:
                    mapper_env = dict(env)
                    mapper_env.pop("SDL_GAMECONTROLLER_IGNORE_DEVICES_EXCEPT", None)
                    mapper = Mapper(process, config, mapper_env, controller.guid)
                    monitor = ["ssh", "-T", "-F", config["ssh_config"], settings.ssh_host(),
                               shlex.join(["/usr/bin/python3", config["host_script"], "control-context"])]
                    if heroic.valid(application):
                        monitor[-1] = shlex.join(["/usr/bin/python3", str(Path(config["host_script"]).with_name("heroic_host.py")),
                                                  "controls", application[4:]])
                    mapper.start(monitor)
                from .stream_health import monitor
                with monitor("moonlight") as attach:
                    attach(process.pid)
                    host_exited, world_seen = watch_stream(process, config, env, mapper, monitor_connection,
                                                           verify_world=application == "minecraft", application=application)
            except Exception:
                release_viewer(process, env)
                raise
            finally:
                if mapper:
                    mapper.close()
                if monitor_connection:
                    try:
                        monitor_connection.close()
                    except Exception:
                        pass
        if process.returncode and not host_exited:
            raise RuntimeError("The stream ended with an error. Your host application was left running; reopen to resume.")

        if host_exited and application == heroic.SANDS:
            from . import recovery
            try:
                message = recovery.perform(recovery.store.SANDS, "auto")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                message = "The Sands of Time backup pending · " + str(error)
            save_json(base / "backup-status.json", {"message": message, "time": time.time()})
        if host_exited and world_seen:
            # The backup can take minutes; never hold the TV on a finished session.
            start_world_backup(base)


def release_viewer(process, env):
    """Close our viewer window if possible; always reap the viewer process."""
    try:
        close_owned_window(process, env)
    except Exception:
        pass  # wmctrl/X11 may be gone; the viewer must still be reaped.
    reap(process)


def reap(process, timeout=5):
    """Wait for the local viewer, then terminate and finally kill it."""
    try:
        process.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def start_world_backup(base, spawn=subprocess.Popen):
    """Run the end-of-session world backup in a detached child process."""
    status = base / "backup-status.json"
    save_json(status, {"message": "World backup in progress…", "time": time.time()})
    try:
        with (base / "backup.log").open("a") as log:
            spawn([sys.executable, "-m", "game_room.stream_client", "--backup-world"],
                  cwd=str(Path(__file__).resolve().parents[1]), stdin=subprocess.DEVNULL,
                  stdout=log, stderr=log, start_new_session=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        save_json(status, {"message": "World backup pending · " + str(error), "time": time.time()})


def backup_world(base):
    from . import recovery
    try:
        message = recovery.perform(recovery.store.WORLD, "auto")
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
        message = "World backup pending · " + str(error)
    except Exception as error:
        # Never leave the status saying "in progress" after this child ends.
        message = "World backup pending · " + type(error).__name__
    save_json(base / "backup-status.json", {"message": message, "time": time.time()})


def watch_stream(process, config, env, mapper=None, monitor_connection=None, verify_world=False,
                 application=None, focus=None):
    """Follow the stream until the viewer or the host game ends; see _watch_stream."""
    from .steam_session import StreamFocus
    owned = focus is None
    focus = StreamFocus(env) if owned else focus
    try:
        return _watch_stream(process, config, env, mapper, monitor_connection, verify_world, application, focus)
    finally:
        if owned:
            focus.close()


def _watch_stream(process, config, env, mapper, monitor_connection, verify_world, application, focus):
    watch = ExitWatch()
    next_focus = 0
    world_seen = False
    next_world_check = 0
    next_identity_check = 0
    remembered = False
    next_query = 0
    started = time.monotonic()
    gog = heroic.valid(application)
    streamed = False
    close_deadline = None
    while process.poll() is None:
        # Display recovery must never terminate a game/stream.
        monitor_connection = poll_mode_guard(monitor_connection, env, repair=ensure_tv_mode)
        if mapper and mapper.error:
            try:
                close_owned_window(process, env)
            except Exception:
                pass  # Report the mapping problem; the caller still reaps the viewer.
            raise RuntimeError(mapper.error + " Your host game remains available to resume.")
        now = time.monotonic()
        if close_deadline is not None and now >= close_deadline:
            # The host game has exited and WM_DELETE_WINDOW did not close our
            # local viewer. Never send a quit request to the remote workspace.
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            break
        if now >= next_query and close_deadline is None:
            next_query = now + 1.5
            try:
                if gog:
                    live = json.loads(heroic.call(config, "status", application[4:]))
                    if not watch.seen and not live:
                        raise ChildProcessError(heroic_host.FAILED)
                    if not watch.seen and not live.get("windows") and now - started > 150:
                        raise ChildProcessError(f"The game window has not appeared. Check Heroic on {settings.server_name()}.")
                    status = dict(game_visible=bool(live.get("windows")), game_running=bool(live))
                    if live.get("gameplay_windows", live.get("windows")) and not streamed:
                        logfile = CONFIG.parent / "stream-client/moonlight.log"
                        if "Received first video packet" in logfile.read_text(errors="replace"):
                            save_json(heroic.BASE / (application + ".json"), {"streamed": True})
                            save_json(CONFIG.parent / "stream-client/launch.json",
                                      {"pid": os.getpid(), "message": f"Streaming from {settings.server_name()}.", "streamed": True})
                            streamed = True
                else:
                    status = json.loads(remote(config, "/usr/bin/python3", config["host_script"], "status", timeout=5))
                # A launcher/install helper JVM is not a game. Observe an
                # actual game window before considering a stream completed.
                running = status["game_running"] if watch.seen else status["game_visible"]
                if application and status["game_visible"] and not remembered and now >= next_identity_check:
                    from .resume import remember
                    remembered = remember(["stream:" + application])
                    next_identity_check = now + 10
                if verify_world and status["game_visible"] and not world_seen and now >= next_world_check:
                    next_world_check = now + 6
                    from .world_recovery import in_use
                    world_seen = in_use(config)
                if watch.observe(running):
                    close_deadline = time.monotonic() + 5
                    close_owned_window(process, env)
                elif running:
                    next_query = time.monotonic() + 5
            except ChildProcessError as error:
                raise RuntimeError(str(error)) from error
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
                watch.observe(None)
        if close_deadline is None and now >= next_focus:
            # The controller's Home button can raise the Mac's Big Picture over Moonlight too.
            next_focus = now + 1
            focus.poll({process.pid})
        time.sleep(.2)
    host_exited = close_deadline is not None
    if host_exited and gog:
        code = json.loads(heroic.call(config, "exit-code", application[4:]))
        # This GOG launcher returns 4 after the game's own Quit → Yes. Accept it
        # only for Two Thrones after the actual game window streamed to this viewer.
        if code != 0 and not (application == heroic.TWO_THRONES and code == 4 and streamed):
            raise RuntimeError("The game closed unexpectedly or its exit could not be confirmed.")
    return host_exited, world_seen



if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--backup-world"]:
        os.umask(0o077)
        backup_world(private_dir(Path.home() / ".config/game-room/stream-client"))
        raise SystemExit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("application")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    try:
        launch(args.application, args.resume)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        base = private_dir(Path.home() / ".config/game-room/stream-client")
        message = str(error) if isinstance(error, RuntimeError) else "The game stream could not be opened. Check setup and try again."
        save_json(base / "error.json", {"message": message, "time": time.time()})
        raise SystemExit(1)
