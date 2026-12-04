"""Read Heroic's GOG records and launch only installed titles on the private display."""
import base64
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

if __package__:
    from . import stream_host as host
else:
    import stream_host as host

APP = "com.heroicgameslauncher.hgl"
CONFIG = Path.home() / ".var/app" / APP / "config/heroic"
SANDS = "1207658747"
TWO_THRONES = "1207659091"
BUSY = "Another Heroic session is open. Save and quit it on the streaming PC, then retry."
MISSING = "This title is unavailable. Check the installation in Heroic on the streaming PC."
FAILED = "The game closed before its window opened. Check its Heroic configuration on the streaming PC."
ERRORS = (BUSY, MISSING, FAILED)


def game_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None


def installed():
    try:
        rows = json.loads((CONFIG / "gog_store/installed.json").read_text())["installed"]
    except FileNotFoundError:
        return {}
    games = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        appid = item.get("appName")
        if not game_id(appid) or not item.get("install_path"):
            continue
        root = Path(item["install_path"])
        manifest = root / f"goggame-{appid}.info"
        if not root.is_absolute() or not manifest.is_file():
            continue
        try:
            info = json.loads(manifest.read_text("utf-8-sig"))
        except (FileNotFoundError, json.JSONDecodeError):
            continue  # An install or update may still be publishing its manifest.
        if isinstance(info, dict) and str(info.get("gameId")) == appid and isinstance(info.get("name"), str) and info["name"]:
            games[appid] = (root, info)
    return games


def catalog():
    return {appid: info["name"] for appid, (_, info) in installed().items()}


ART_URL = re.compile(r"https://images\.gog(-statics)?\.com/[0-9a-f]{64}\.(jpg|png|webp)(\?namespace=gamesdb)?")


def art():
    """Official GOG cover links Heroic already keeps for installed games."""
    try:
        rows = json.loads((CONFIG / "store_cache/gog_library.json").read_text())["games"]
    except (FileNotFoundError, KeyError, TypeError, json.JSONDecodeError):
        return {}
    games = installed()
    links = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        appid, url = str(row.get("app_name")), row.get("art_cover")
        if appid in games and isinstance(url, str) and ART_URL.fullmatch(url):
            links[appid] = url
    return links


def status(appid):
    record = host.RUNTIME / "heroic-session.json"
    if not record.exists():
        return {}
    data = json.loads(record.read_text())
    if data["appid"] != appid or not data["start"] or host.process_start(data["pid"]) != data["start"]:
        return {}
    state = json.loads((host.RUNTIME / "ready.json").read_text())
    if data["workspace"] != state["started"]:
        return {}
    env = host.app_environment(state)
    result = subprocess.run(["wmctrl", "-lpx"], text=True, env=env, timeout=4, capture_output=True)
    if result.returncode and (result.returncode != 1 or result.stderr.strip()):
        result.check_returncode()
    rows = result.stdout
    ids, gameplay = [], []
    for row in rows.splitlines():
        cols = row.split(None, 5)
        if len(cols) != 6:
            continue
        title = cols[5].casefold()
        setup = appid == TWO_THRONES and title == "prince of persia configuration utility"
        prince = appid in (SANDS, TWO_THRONES) and title == "prince of persia"
        if setup or prince or cols[3].casefold() in data["classes"] or title == data["title"]:
            window = int(cols[0], 16)
            ids.append(window)
            if not setup:
                gameplay.append(window)
    return dict(pid=data["pid"], start=data["start"], boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                windows=ids, gameplay_windows=gameplay)


def focused_game(output, windows):
    active = re.search(r"#\s*(0x[0-9a-fA-F]+)", output)
    return bool(active and int(active[1], 16) in windows)


def play(appid, token):
    # Keep an exit receipt for this particular game launch, even after SSH disconnects.
    receipt = host.RUNTIME / ("heroic-exit-" + token)
    code = 1
    try:
        state = json.loads((host.RUNTIME / "ready.json").read_text())
        env = host.app_environment(state)
        root, _ = installed()[appid]
        args = ["flatpak", "run", "--nosocket=wayland", "--env=PULSE_SERVER=" + state["pulse_server"],
                "--filesystem=xdg-run/game-room-stream/pulse:ro", "--env=PULSE_SINK=game_room"]
        if appid in (SANDS, TWO_THRONES):
            # Heroic's external Proton launcher can inherit the server desktop instead
            # of the private display. Start the installed GOG executable in this workspace.
            executable = root / ("PrinceOfPersia.EXE" if appid == SANDS else "PrinceOfPersia.exe")
            settings = json.loads((CONFIG / f"GamesConfig/{appid}.json").read_text())[appid]
            runner = Path(settings["wineVersion"]["bin"])
            wine = runner.parent / "files/bin/wine" if runner.name == "proton" else runner
            prefix = Path(settings["winePrefix"])
            if runner.name == "proton":
                prefix = prefix / "pfx"
            if not (wine.is_file() and prefix.is_absolute() and executable.is_file()):
                raise ValueError(MISSING)
            prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
            args += ["--command=" + str(wine), "--env=WINEPREFIX=" + str(prefix), "--cwd=" + str(root),
                     APP, str(executable)]
        else:
            args += [APP, "--no-gui", f"heroic://launch?appName={appid}&runner=gog"]
        code = subprocess.run(args, env=env, stdin=subprocess.DEVNULL).returncode
    finally:
        tmp = receipt.with_suffix(".tmp")
        tmp.write_text(str(code))
        tmp.replace(receipt)
    return code


def launch(appid):
    game = installed().get(appid)
    if not game:
        raise ValueError(MISSING)
    root, info = game
    deadline = time.monotonic() + 20
    while not (host.RUNTIME / "ready.json").is_file():
        if time.monotonic() > deadline:
            raise ValueError(host.USER_ERRORS[1])
        time.sleep(.2)
    state = json.loads((host.RUNTIME / "ready.json").read_text())
    env = host.app_environment(state)
    with ExitStack() as locks:
        lock = locks.enter_context((host.RUNTIME / "heroic-launch.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        if appid == SANDS:
            # Serialize startup with save recovery, including the interval before Wine appears.
            save_lock = locks.enter_context((root / ".game-room-recovery.lock").open("a"))
            fcntl.flock(save_lock, fcntl.LOCK_EX)
        if status(appid):
            return
        if APP in host.run(["flatpak", "ps", "--columns=application"]).stdout.splitlines():
            raise ValueError(BUSY)
        classes = []
        for task in info.get("playTasks", []):
            if task.get("category") == "game" or task.get("isPrimary"):
                exe = Path(task.get("path", "")).name.casefold()
                if exe:
                    classes.append(exe + "." + exe)
        token = uuid.uuid4().hex
        with (host.BASE / f"gog-{appid}.log").open("w") as log:
            p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "play", appid, token],
                                 env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        record = dict(appid=appid, token=token, pid=p.pid, start=host.process_start(p.pid), workspace=state["started"],
                      classes=classes, title=info["name"].casefold())
        pending = host.RUNTIME / "heroic-session.tmp"
        pending.write_text(json.dumps(record))
        pending.replace(host.RUNTIME / "heroic-session.json")
        for old in host.RUNTIME.glob("heroic-exit-*"):
            if old.name != "heroic-exit-" + token:
                old.unlink(missing_ok=True)


def manual(appid):
    game = installed().get(appid)
    if appid != SANDS or not game:
        raise ValueError(MISSING)
    file = game[0] / "manual.pdf"
    if file.is_symlink() or file.stat().st_size > 20 * 1024**2:
        raise ValueError(MISSING)
    return base64.b64encode(file.read_bytes()).decode("ascii")


if __name__ == "__main__":
    try:
        action, *args = sys.argv[1:]
        if action == "catalog" and not args:
            print(json.dumps(catalog()))
        elif action == "art" and not args:
            print(json.dumps(art()))
        elif action == "play" and len(args) == 2 and game_id(args[0]) and re.fullmatch(r"[a-f0-9]{32}", args[1]):
            sys.exit(play(*args))
        elif len(args) == 1 and game_id(args[0]):
            if action == "launch":
                launch(args[0])
            elif action == "status":
                print(json.dumps(status(args[0])))
            elif action == "exit-code":
                data = json.loads((host.RUNTIME / "heroic-session.json").read_text())
                token = data.get("token", "")
                code = None
                if data["appid"] == args[0] and re.fullmatch(r"[a-f0-9]{32}", token):
                    receipt = host.RUNTIME / ("heroic-exit-" + token)
                    if receipt.exists():
                        code = int(receipt.read_text())
                print(json.dumps(code))
            elif action == "controls":
                # The focused window must belong to the selected private session.
                while True:
                    live = status(args[0])
                    focused = False
                    if live.get("windows"):
                        state = json.loads((host.RUNTIME / "ready.json").read_text())
                        result = host.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], env=host.app_environment(state))
                        focused = focused_game(result.stdout, live["gameplay_windows"])
                    print(json.dumps(dict(gameplay=False, sands=focused and args[0] == SANDS,
                                          two_thrones=focused and args[0] == TWO_THRONES)), flush=True)
                    time.sleep(.35)
            elif action == "manual":
                print(manual(args[0]))
            else:
                sys.exit(2)
        else:
            sys.exit(2)
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc) if str(exc) in ERRORS + host.USER_ERRORS else MISSING)
