"""Measure packet delivery from Game Room's paired streaming PC."""
import fcntl
import ipaddress
import json
import math
from pathlib import Path
import secrets
import select
import shlex
import socket
import struct
import subprocess
import threading
import time

from . import settings, stream_link_host
from .lifecycle import marked_processes
from .storage import load_json, load_json_or_default, private_dir, save_json

STATE = Path.home() / ".local/state/game-room/stream-tests"
VIEWERS = ("streaming_clien", "streaming_client", "moonlight", "Moonlight")


def statistics(seconds, parts, masks, gaps):
    expected = seconds * 60 * parts
    received = sum(bits.bit_count() for bits in masks.values())
    gaps.sort()
    return dict(seconds=seconds, payload_mbps=round(parts * .576, 3), expected_packets=expected,
                received_packets=received, missing_packets=expected - received,
                incomplete_or_missing_frames=seconds * 60 - sum(bits.bit_count() == parts for bits in masks.values()),
                p99_arrival_gap_ms=round(gaps[math.ceil(.99 * len(gaps)) - 1], 2),
                longest_arrival_gap_ms=round(gaps[-1], 2), gaps_over_50_ms=sum(gap > 50 for gap in gaps))


def configured_address(value):
    if not isinstance(value, str):
        raise ValueError("The streaming PC needs a valid network address.")
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        host, sep, port = value.rpartition(":")
        if not sep or not port.isdecimal():
            raise ValueError("The streaming PC needs a valid network address.")
        return ipaddress.ip_address(host.strip("[]"))


def counter_window(samples, begin, end):
    left = next((r for r in reversed(samples) if r["ms"] <= begin), None)
    right = next((r for r in samples if r["ms"] >= end), None)
    if not left or not right:
        return {}
    return {"from_ms": left["ms"], "to_ms": right["ms"], **{
        key: right[key] - left[key] for key in ("tx_retries", "tx_bytes", "rx_bytes")
        if key in right and key in left and right[key] >= left[key]}}


def stall_details(frames, telemetry):
    """Clock origins differ. Compare only intervals from each individual clock."""
    stalls = []
    for i in range(1, len(frames)):
        prev, cur = frames[i-1:i+1]
        read_gap = cur[3] - prev[3]
        if read_gap <= 50:
            continue
        sent = cur[1] - prev[1]
        kernel = None if prev[2] is None or cur[2] is None else cur[2] - prev[2]
        clue = "Timing inconclusive"
        if cur[0] == prev[0] + 1:
            if sent > 50:
                clue = "Sender paced late"
            elif kernel is not None and kernel > 50:
                clue = "Gap present at receiver network stack"
            elif kernel is not None and 0 <= kernel < 25:
                clue = "Receiver read packets late"
        scans = telemetry.get("scans", [])
        nearby = [item for item in scans if prev[1] - 1000 <= item[0] <= cur[1] + 1000]
        earlier = next((event for ms, event in reversed(scans) if ms <= prev[1]), None)
        stalls.append({"frame": cur[0], "counters": counter_window(telemetry.get("samples", []), prev[1], cur[1]),
                       "scans": nearby, "scanning": earlier == "started" if telemetry.get("scan_monitor") else None, "gap_ms": round(read_gap, 2), "clue": clue,
                       "frames": frames[max(0, i-2):i+2]})
    return {"stalls": stalls, **telemetry}


def receive(seconds, parts, config, alias, report, cancelled, viewer, live=False):
    host = configured_address(config["address"])
    cookie = secrets.token_bytes(12)
    mode = "live" if live else "report" if report else "metrics"
    command = shlex.join(["python3", "-u", "-c", Path(stream_link_host.__file__).read_text(),
                          str(seconds), str(parts), cookie.hex(), mode])
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
           "-o", "ServerAliveInterval=4", "-o", "ServerAliveCountMax=2",
           "-F", config["ssh_config"], alias, command]
    masks, gaps, frames = {}, [], []
    with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as sender:
        try:
            if not select.select([sender.stdout], [], [], 15)[0]:
                raise RuntimeError("The streaming PC did not answer. Check its connection and try again.")
            greeting = sender.stdout.readline()
            if not greeting:
                raise RuntimeError("The paired streaming PC did not start the test. Check that it is awake and reachable.")
            if cancelled():
                raise RuntimeError("Test canceled.")
            address, port, server = json.loads(greeting)
            if ipaddress.ip_address(address) != host:
                raise RuntimeError("The paired PC address differs from its streaming address. Check streaming setup.")
            family = socket.AF_INET6 if host.version == 6 else socket.AF_INET
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                sock.connect((address, port))
                source = sock.getsockname()[0]
                station = stream_link_host.route(address, source) if report else None
                # Linux kernel receive timestamps distinguish delayed delivery from a late userspace read.
                stamp_type = getattr(socket, "SO_TIMESTAMPNS", 35) if struct.calcsize("@ll") == 16 else None
                if report and stamp_type is not None:
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, stamp_type, 1)
                    except OSError:
                        stamp_type = None
                kernel_origin = None
                sock.settimeout(.25)
                sock.send(cookie)
                start = previous = time.monotonic()
                stop_deadline = None
                while time.monotonic() < start + seconds + 4:
                    if stop_deadline is not None and time.monotonic() >= stop_deadline:
                        raise RuntimeError("The paired host stopped responding.")
                    if cancelled() and stop_deadline is None:
                        if not live:
                            raise RuntimeError("Test canceled.")
                        sender.stdin.write("S")
                        sender.stdin.flush()
                        stop_deadline = time.monotonic() + 5
                    if viewer.is_set():
                        raise RuntimeError("A stream is open. Run the test after the stream ends.")
                    try:
                        if report and stamp_type is not None:
                            packet, ancillary, _, _ = sock.recvmsg(1500, socket.CMSG_SPACE(16))
                        else:
                            packet = sock.recv(1500)
                    except socket.timeout:
                        if sender.poll() is not None or select.select([sender.stdout], [], [], 0)[0]:
                            break
                        if not masks and time.monotonic() - start > 5:
                            raise RuntimeError("The PC answered over SSH, but no test packets arrived. Check that both devices can exchange UDP traffic on the local network.")
                        continue
                    if len(packet) != (64 if live else 1200) or not packet.startswith(cookie):
                        continue
                    frame, part, sent = struct.unpack_from("!IBq", packet, len(cookie))
                    if frame >= seconds * 60 or part >= parts:
                        continue
                    if frame not in masks:
                        now = time.monotonic()
                        if report:
                            kernel = None
                            for level, kind, data in ancillary if stamp_type is not None else ():
                                if level == socket.SOL_SOCKET and kind == stamp_type and len(data) == 16:
                                    sec, ns = struct.unpack("@ll", data)
                                    stamp = sec * 10**9 + ns
                                    if kernel_origin is None:
                                        kernel_origin = stamp
                                    kernel = round((stamp - kernel_origin) / 1e6, 3)
                            frames.append([frame, sent / 1000, kernel, round((now - start) * 1000, 3)])
                        if masks:
                            gaps.append(1000 * (now - previous))
                        previous = now
                    masks[frame] = masks.get(frame, 0) | (1 << part)
            trailer, _ = sender.communicate(timeout=15)
            if sender.returncode or not gaps:
                raise RuntimeError("The streaming PC did not complete the test.")
            metrics = statistics(seconds, parts, masks, gaps) if not live else {}
            if not report:
                return metrics
            telemetry = json.loads(trailer)
            same_host_route = telemetry.pop("route") == server
            stable = same_host_route and stream_link_host.route(address, source) == station
            return dict(metrics=metrics, server=server, station=station, stable=stable, host=alias, at=time.time(),
                        probe_seconds=round(previous - start, 2), **stall_details(frames, telemetry))
        finally:
            sender.stdin.close()
            if sender.poll() is None:
                sender.kill()


def measure(seconds, parts, *, report=False, cancelled=lambda: False, alias=None):
    config = load_json(settings.CONFIG / "stream.json", {})
    if not isinstance(config, dict) or not config.get("address") or not config.get("ssh_config"):
        raise RuntimeError("Set up a paired streaming PC before running the network test.")
    with (private_dir(STATE) / "test.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A network test is already running. Try again when it finishes.") from None
        viewer, done = threading.Event(), threading.Event()

        def watch_viewer():
            while not done.wait(2):
                if marked_processes(None, comm=VIEWERS):
                    viewer.set()
                    return

        if report:
            if marked_processes(None, comm=VIEWERS):
                raise RuntimeError("A stream is open. Run the test after the stream ends.")
            # A /proc scan on the receiving thread would distort the measured arrival gaps.
            threading.Thread(target=watch_viewer, daemon=True).start()
        try:
            record = receive(seconds, parts, config, alias or settings.ssh_host(), report, cancelled, viewer)
        finally:
            done.set()
        if cancelled():
            raise RuntimeError("Test canceled.")
        if report:
            path = STATE / "results.json"
            history = load_json_or_default(path, [])
            prior = history if isinstance(history, list) else []
            record = detail(record, prior)
            save_json(path, [*prior[-19:], record])
        return record


def label(route):
    parts = [route.get("profile") or route.get("device") or "Unknown interface"]
    if route.get("mhz"):
        parts.append(f"{route['mhz'] / 1000:.2f} GHz")
    if route.get("pinned"):
        parts.append("access point locked")
    return " · ".join(parts)


def passes(metrics):
    # The 325-second baseline allows six long gaps. Scale the count for shorter samples.
    return (metrics["missing_packets"] == 0 and metrics["longest_arrival_gap_ms"] < 100
            and metrics["gaps_over_50_ms"] <= 6 * metrics["seconds"] / 325)


def identity(route):
    return tuple(route.get(k) for k in ("address", "device", "uuid", "radio", "pinned"))


def comparison(record, history, sessions=()):
    groups = {}
    station = identity(record["station"])
    for row in [*history, record]:
        if not isinstance(row, dict) or row.get("host") != record["host"] or not row.get("stable"):
            continue
        server, receiver, m = row.get("server", {}), row.get("station", {}), row.get("metrics", {})
        if (not server.get("uuid") or not receiver.get("device") or identity(receiver) != station
                or server.get("address") != record["server"].get("address") or m.get("seconds") != 325
                or m.get("payload_mbps") != record["metrics"]["payload_mbps"]):
            continue
        key = identity(server)
        g = groups.setdefault(key, {"name": label(server), "runs": 0, "pass": 0, "worst": 0,
                                    "evening": 0, "latest": 0, "game": None})
        g["runs"] += 1
        g["pass"] += int(passes(m))
        g["worst"] = max(g["worst"], m["longest_arrival_gap_ms"])
        g["latest"] = max(g["latest"], row["at"])
        g["evening"] += int(18 <= time.localtime(row["at"]).tm_hour < 22)
    for session in sorted(sessions, key=lambda r: r["end"]):
        path = session.get("path", {})
        g = groups.get(identity(path.get("server", {})))
        m = session.get("steam", {}).get("stats") or {}
        if (g and session.get("stable") and session.get("host") == record["host"]
                and identity(path.get("station", {})) == station
                and m.get("TimeSubmitted", 0) - m.get("start", 0) >= 1200
                and (m.get("ResolutionX"), m.get("ResolutionY"), m.get("FramerateLimit"), m.get("BandwidthLimit"))
                    == (1920, 1080, 60, 15000) and "SlowNetworkPercent" in m):
            g["game"] = m["SlowNetworkPercent"]
    return groups


def suggest(record, history, sessions=()):
    if not record["stable"]:
        return "The route changed during the test. Repeat it once the connection settles."
    groups = comparison(record, history, sessions)
    current = identity(record["server"])
    own = groups.get(current, {})
    if passes(record["metrics"]) and own.get("pass") == own.get("runs"):
        return "Keep the current route. It met the targets in the available tests."
    candidates = [g for key, g in groups.items() if key != current and g["runs"] >= 3
                  and g["pass"] == g["runs"] and g["evening"] and g["game"] is not None and g["game"] <= 1.1]
    if candidates:
        best = min(candidates, key=lambda g: g["worst"])
        return (f"Try {best['name']} on the server. It passed {best['pass']}/{best['runs']} sustained tests, "
                f"including evening use. Slow-network time in gameplay was {best['game']:.2f}%.")
    return "Keep the profile for now. Compare three sustained tests including an evening run and a comparable 20-minute Steam session before switching."


def evidence(record, history, sessions):
    groups = comparison(record, history, sessions)
    rows = []
    for g in sorted(groups.values(), key=lambda g: -g["latest"]):
        when = time.strftime("%b %d %H:%M", time.localtime(g["latest"]))
        game = "gameplay pending" if g["game"] is None else f"gameplay slow-network {g['game']:.2f}%"
        rows.append(f"{g['name']} · {g['pass']}/{g['runs']} sustained passes · worst {g['worst']:.1f} ms · "
                    f"{g['evening']} evening · {game} · last {when}")
    return "\n".join(rows)


def detail(record, history):
    from . import stream_report
    sessions = [row for _, row in stream_report.records()]
    return dict(record, suggestion=suggest(record, history, sessions), evidence=evidence(record, history, sessions))


def worst_stall(record):
    stalls = record.get("stalls", [])
    if not stalls:
        return ""
    s = max(stalls, key=lambda item: item["gap_ms"])
    return "Worst stall · " + stall_text(s)


def stall_text(s):
    first, last = next((a, b) for a, b in zip(s["frames"], s["frames"][1:]) if b[0] == s["frame"])
    text = f"{s['clue']} · sent {last[1]-first[1]:.1f} ms apart"
    if first[2] is not None and last[2] is not None:
        text += f" · kernel arrivals {last[2]-first[2]:.1f} ms apart"
    text += f" · read {s['gap_ms']:.1f} ms apart"
    counters = s.get("counters", {})
    for k, unit in (("tx_retries", "Wi-Fi retries"), ("tx_bytes", "TX bytes"), ("rx_bytes", "RX bytes")):
        if k in counters:
            text += f" · {counters[k]:,} {unit}"
    if s.get("scanning") or s.get("scans"):
        text += " · Wi-Fi scan observed nearby"
    if s.get("scanning") is None:
        text += " · scan data unavailable"
    elif not s.get("scans") and not s["scanning"]:
        text += " · no nearby scan observed"
    if "from_ms" in counters:
        text += f" · counters over {(counters['to_ms']-counters['from_ms'])/1000:.1f} s"
    return text


def summary(record):
    m = record["metrics"]
    stamp = time.strftime("%b %d, %H:%M", time.localtime(record["at"]))
    return (f"{stamp} · {m['seconds']} seconds at {m['payload_mbps']:.1f} Mbps\n"
            f"{settings.server_name()} ({label(record['server'])})  →  {settings.computer_name()} ({label(record['station'])})\n"
            f"{m['missing_packets']:,} of {m['expected_packets']:,} packets lost · "
            f"{m['gaps_over_50_ms']} gaps over 50 ms · longest gap {m['longest_arrival_gap_ms']:.1f} ms\n\n"
            + "\n\n".join(filter(None, (record["suggestion"], worst_stall(record), record.get("evidence")))))


def latest_record():
    history = load_json_or_default(STATE / "results.json", [])
    config = load_json(settings.CONFIG / "stream.json", {})
    if isinstance(history, list) and isinstance(config, dict) and config.get("address"):
        address = str(configured_address(config["address"]))
        alias = settings.ssh_host()
        for i in range(len(history)-1, -1, -1):
            row = history[i]
            if isinstance(row, dict) and row.get("host") == alias and row.get("server", {}).get("address") == address:
                return detail(row, history[:i])
    return ""


def latest():
    record = latest_record()
    return summary(record) if record else ""
