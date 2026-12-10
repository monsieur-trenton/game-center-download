"""Per-viewer observations for the couch return page and network test comparisons."""
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

from . import settings, steam_observation, steam_remote, stream_client, stream_link, stream_link_host
from .storage import load_json, private_dir, save_json

DIRECTORY = Path.home() / ".local/state/game-room/stream-sessions"
MOON_FIELDS = {"Frames dropped by your network connection": "loss", "Frames dropped due to network jitter": "jitter",
               "Average network latency": "network", "Average decoding time": "decode",
               "Average rendering time (including monitor V-sync latency)": "display"}
ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, RuntimeError, subprocess.SubprocessError)


def host_query(module, *args):
    return json.loads(stream_client.remote(load_json(stream_client.CONFIG, {}), "python3", "-c",
                                           Path(module.__file__).read_text(), *args, timeout=9))


def route_pair():
    connection = host_query(stream_link_host, "route")
    server = connection["server"]
    return {"server": server, "station": stream_link_host.route(server["address"], connection["peer"])}


def audio_route(route, pid):
    def pulse(kind):
        return json.loads(subprocess.check_output(["pactl", "-f", "json", "list", kind], text=True, timeout=2))
    names = {s["index"]: s["name"] for s in pulse("sinks")}
    outputs = set()
    for src in pulse("sink-inputs"):
        props = src.get("properties", {})
        binary = props.get("application.process.binary", "").lower()
        name = (props.get("application.name", "") + " " + props.get("media.name", "")).lower()
        matches = (binary == "moonlight" or "moonlight" in name) if route == "moonlight" else (
            binary in ("streaming_client", "streaming_clien") or "steam streaming" in name or "steam remote play" in name)
        if not src.get("corked") and (props.get("application.process.id") == str(pid) or matches):
            sink = names.get(src["sink"], "")
            outputs.add("HDMI" if "hdmi" in sink.lower() else "Other output" if sink else "Unknown")
    return sorted(outputs)


def moon_stats(path, begin):
    if path.stat().st_mtime < begin - 1:
        return {}
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 65536))
        text = f.read().decode(errors="replace")
    if "Global video stats" not in text:
        return {}
    result = {}
    for line in text.rsplit("Global video stats", 1)[1].splitlines():
        key, _, value = line.partition(":")
        m = re.match(r"\s*(\d+(?:\.\d+)?)", value)
        if key in MOON_FIELDS and m:
            result[MOON_FIELDS[key]] = float(m[1])
    return result


def refresh_steam(row):
    """A refresh only reads the paired host. It must never wake or restart Steam."""
    if row["host"] != settings.ssh_host():
        return
    try:
        state = host_query(steam_observation, row.get("appid", ""), str(row["begin"]), str(row["end"]), socket.gethostname())
        previous = row.get("steam", {})
        if previous.get("exit") == "exited" and state["exit"] == "unconfirmed":
            state["exit"] = "exited"
        if state["cloud"] == "unconfirmed" and previous.get("cloud") in ("uploaded", "synced", "failed"):
            state["cloud"] = previous["cloud"]
        if state.get("stats") is None and row.get("steam", {}).get("stats"):
            state["stats"] = row["steam"]["stats"]
        row["steam"] = state
        if state["appid"]:
            row["appid"] = state["appid"]
            row["game"] = "steam:" + state["appid"]
    except ERRORS:
        row["host_unavailable"] = True
    else:
        row.pop("host_unavailable", None)
    try:
        row["ready"] = steam_remote.status()
    except ERRORS:
        row["ready"] = "Remote Play readiness unavailable"
    row["checked"] = time.time()


class Session:
    def __init__(self, route, game, pid):
        self.row = {"route": route, "game": game or route, "host": settings.ssh_host(),
                    "begin": time.time(), "launcher": os.getpid()}
        if route == "steam":
            from .lifecycle import steam_viewers
            self.row["appid"] = (game or "").removeprefix("steam:") or steam_viewers().get(pid) or ""
        self.pid = pid
        self.stop = threading.Event()
        self.audio = Counter()
        self.worker = threading.Thread(target=self.sample, name="game-room-session-samples", daemon=True)
        self.worker.start()
        self.probe = threading.Thread(target=self.sample_link, name="game-room-session-link", daemon=True)
        self.probe.start()

    def sample_link(self):
        row = self.row
        row.update(probe_seconds=0, stalls=[])
        while not self.stop.is_set():
            try:
                config = load_json(stream_client.CONFIG, {})
                start = time.time()
                sample = stream_link.receive(300, 1, config, row["host"], True, self.stop.is_set,
                                             threading.Event(), live=True)
                offset = start - row["begin"]
                row["probe_seconds"] += sample["probe_seconds"]
                for stall in sample["stalls"]:
                    row["stalls"].append(dict(stall, segment_offset_s=round(offset, 2)))
                path = {k: sample[k] for k in ("server", "station")}
                if not sample["stable"] or path != row.get("probe_path", path) or path != row.get("path", path):
                    row["route_changed"] = True
                row["probe_path"] = path
            except ERRORS:
                self.stop.wait(5)

    def sample(self):
        try:
            self.row["path"] = route_pair()
        except ERRORS:
            pass
        while not self.stop.is_set():
            try:
                outputs = audio_route(self.row["route"], self.pid)
            except ERRORS:
                outputs = []
            self.audio.update(outputs or ["Unknown"])
            self.stop.wait(3)

    def finish(self):
        row = self.row
        row["end"] = time.time()
        self.stop.set()
        self.worker.join()
        self.probe.join()
        row["audio"] = dict(self.audio)
        if "path" in row:
            try:
                row["stable"] = not row.get("route_changed") and route_pair() == row["path"]
            except ERRORS:
                row["stable"] = False
        if row["route"] == "steam":
            refresh_steam(row)
        else:
            try:
                row["moonlight"] = moon_stats(stream_client.CONFIG.parent / "stream-client/moonlight.log", row["begin"])
            except ERRORS:
                pass
        path = DIRECTORY / f"{int(row['begin'] * 1e6)}-{row['launcher']}.json"
        with (private_dir(DIRECTORY) / "refresh.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            save_json(path, row)
            for old in sorted(DIRECTORY.glob("*.json"), reverse=True)[40:]:
                old.unlink(missing_ok=True)


def records():
    for path in sorted(DIRECTORY.glob("*.json"), reverse=True)[:40]:
        try:
            row = load_json(path, {})
            if row.get("host") == settings.ssh_host() and row.get("end"):
                yield path, row
        except ERRORS:
            continue


def refresh_saved(path):
    row = load_json(path, {})
    if not row or row["route"] != "steam":
        return row
    started = time.time()
    refresh_steam(row)
    with (DIRECTORY / "refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = load_json(path, {})
        if not previous or previous.get("checked", 0) > started:
            return previous
        save_json(path, row)
    return row


def title(row):
    app = row.get("appid")
    if app:
        games = settings.load_personal("steam-games.json", {}).get("games", [])
        return next((g["title"] for g in games if g.get("appid") == app), row.get("steam", {}).get("title") or f"Steam game {app}")
    key = row["game"]
    if ":" in key:
        try:
            from .library import resolve
            return resolve(key).title
        except ERRORS:
            pass
    return key.removeprefix("stream:").capitalize()


def save_status(row):
    steam = row.get("steam", {})
    state = {"exited": "Game exited", "running": "Game still running"}.get(steam.get("exit"), "Game exit unconfirmed")
    cloud = {"uploaded": "Steam Cloud upload confirmed", "synced": "Steam Cloud sync complete",
             "failed": "Steam Cloud sync failed · check the save status before playing again",
             "uploading": "Steam Cloud uploading"}.get(steam.get("cloud"), "Steam Cloud unconfirmed")
    return state + " · " + cloud


def describe(row):
    steam = row.get("steam", {})
    m = steam.get("stats") or {}
    data = row.get("moonlight", {})
    audio = row.get("audio", {})
    stamp = time.strftime("%b %d %H:%M", time.localtime(row["begin"]))
    out = [f"{title(row)} · {stamp} · {(row['end'] - row['begin']) / 60:.1f} min"]
    if row.get("origin"):
        out.append(row["origin"])
    if row.get("test_observation"):
        out.append("Launch test · " + row["test_observation"])
    if row["route"] == "steam":
        out.extend([save_status(row), row.get("ready", "Remote Play readiness unavailable")])
        if row.get("host_unavailable"):
            out.append("Host unavailable · showing last known save status")
        data = {key: m[field] for key, field in (("slow", "SlowNetworkPercent"), ("network", "AvgNetworkMS"),
                ("decode", "AvgDecodeMS"), ("display", "AvgDisplayMS")) if field in m}
    measures = (("slow", "slow network", "%"), ("loss", "network drops", "%"), ("jitter", "jitter drops", "%"),
                ("network", "network", " ms"), ("decode", "decode", " ms"), ("display", "display", " ms"))
    out.append(" · ".join(f"{label} {data[k]:.2f}{unit}" for k, label, unit in measures if k in data)
               or "Stream timing unavailable")
    if row.get("probe_seconds"):
        stalls = row.get("stalls", [])
        out.append(f"Link probe · {len(stalls)} gaps over 50 ms in {row['probe_seconds']:.0f} sampled seconds")
        if stalls:
            out.append(stream_link.worst_stall(row))
    if set(audio) == {"HDMI"}:
        out.append(f"HDMI on all {audio['HDMI']} observed audio samples")
    else:
        out.append("Audio samples · " + (", ".join(f"{k} {v}" for k, v in audio.items()) or "unavailable"))
    return "\n".join(out)
