"""Read only session, exit and Cloud outcome fields from the host's Steam logs."""
import json
import math
import os
from pathlib import Path
import re
import sys
import time

ROOTS = (".var/app/com.valvesoftware.Steam/.local/share/Steam", ".steam/steam", ".local/share/Steam")
FIELDS = ("appid", "AvgNetworkMS", "SlowNetworkPercent", "AvgDecodeMS", "AvgDisplayMS", "AvgFPS",
          "TimeSubmitted", "ResolutionX", "ResolutionY", "FramerateLimit", "BandwidthLimit")


def logs_dir():
    return next((Path.home() / root / "logs" for root in ROOTS if (Path.home() / root / "logs").is_dir()), None)


def lines(directory, log):
    for suffix in (".previous.txt", ".txt"):
        try:
            with (directory / (log + suffix)).open(errors="replace") as f:
                yield from f
        except FileNotFoundError:
            continue


def local_stamp(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def cloud_states(directory, since, until=None):
    """Overall batch results only. Individual file completions do not finish a batch."""
    states = {}
    for line in lines(directory, "cloud_log"):
        stamp = line[1:20]
        if stamp < since or (until and stamp >= until):
            continue
        m = re.search(r"\[AppID (\d+)\] (.*)", line)
        if not m:
            continue
        app, msg = m[1], m[2].strip()
        if msg.startswith(("Starting sync (up,", "Upload batch initiated", "HTTP upload for file")):
            states[app] = "uploading"
        elif msg.startswith("Upload complete, result "):
            states[app] = "uploaded" if msg == "Upload complete, result OK" else "failed"
        elif msg == "Upload complete in build list":
            states[app] = "synced"
        elif msg.startswith("Failed sync for 'up,"):
            states[app] = "failed"
    return states


def session_stats(directory, peer, app, begin, end, station=""):
    start = block = found = None
    for line in lines(directory, "streaming_log"):
        if "Streaming started to " in line:
            start = block = None
            named_station = station and f"Streaming started to {station} at 0.0.0.0:0," in line
            if named_station or f" at {peer}:" in line or f" at [{peer}]:" in line:
                try:
                    start = time.mktime(time.strptime(line[1:20], "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    pass
        if start is None or not begin - 15 <= start <= end:
            continue
        if line.rstrip().endswith('"SessionStats"'):
            block = {}
        elif block is not None:
            if line.strip() == "}":
                if (not app or block.get("appid") == int(app)) and start <= block.get("TimeSubmitted", 0) <= end + 20:
                    found = dict(block, start=start)
                block = None
            else:
                m = re.fullmatch(r'\s*"([^"]+)"\s+"([^"]+)"\s*', line)
                if m and m[1] in FIELDS:
                    try:
                        value = float(m[2])
                        if math.isfinite(value):
                            block[m[1]] = value
                    except ValueError:
                        pass
    return found


def game_title(directory, app):
    if not app.isdecimal():
        return None
    main = directory.parent / "steamapps"
    folders = [main]
    try:
        paths = re.findall(r'"path"\s+"([^"]+)"', (main / "libraryfolders.vdf").read_text())
        folders += [Path(p) / "steamapps" for p in paths]
    except OSError:
        pass
    for folder in folders:
        try:
            match = re.search(r'^\s*"name"\s+"([^"]+)"', (folder / f"appmanifest_{app}.acf").read_text(), re.M)
            if match:
                return match[1]
        except OSError:
            continue
    return None


def observe(directory, peer, app, begin, end, station=""):
    stats = session_stats(directory, peer, app, begin, end, station)
    if not app and stats and stats.get("appid", 0) > 0:
        app = str(int(stats["appid"]))
    result = {"appid": app, "stats": stats, "exit": "unconfirmed", "cloud": "unconfirmed"}
    if not app:
        return result
    result["title"] = game_title(directory, app)
    exit_at = next_launch = None
    for line in lines(directory, "gameprocess_log"):
        stamp = line[1:20]
        if stamp < local_stamp(begin - 2):
            continue
        if f"AppID {app} adding PID " in line and (exit_at or stamp > local_stamp(end + 2)):
            next_launch = stamp
            break
        if f"] Remove {app} from running list" in line:
            exit_at = stamp
    if exit_at:
        result.update(exit="exited", cloud=cloud_states(directory, exit_at, next_launch).get(app, "unconfirmed"))
    elif next_launch is None:
        marker = b"SteamAppId=" + app.encode()
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if proc.stat().st_uid == os.getuid() and marker in (proc / "environ").read_bytes().split(b"\0"):
                    result["exit"] = "running"
                    break
            except OSError:
                continue
    return result


if __name__ == "__main__":
    root = logs_dir()
    if root is None:
        raise SystemExit(1)
    print(json.dumps(observe(root, os.environ["SSH_CONNECTION"].split()[0], sys.argv[1],
                             float(sys.argv[2]), float(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else "")))
