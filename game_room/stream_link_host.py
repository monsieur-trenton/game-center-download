"""Standalone sender for the paired host. Also describes the local UDP route."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import ipaddress
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time


def output(*args):
    try:
        return subprocess.run(args, capture_output=True, text=True, check=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def route(peer, source):
    details = {"address": source}
    try:
        device = json.loads(output("ip", "-j", "route", "get", peer, "from", source) or "[]")[0]["dev"]
    except (ValueError, IndexError, KeyError):
        return details
    details["device"] = device
    metadata = output("nmcli", "-e", "no", "-g", "GENERAL.TYPE,GENERAL.CONNECTION,GENERAL.CON-UUID",
                      "device", "show", device)
    fields = (metadata or "").splitlines()
    if len(fields) == 3:
        details.update(kind=fields[0], profile=fields[1], uuid=fields[2])
    if details.get("kind") == "wifi" or os.path.isdir("/sys/class/net/" + device + "/wireless"):
        details["kind"] = "wifi"
        link = output("iw", "dev", device, "link") or ""
        radio = re.search(r"Connected to ([0-9A-Fa-f:]{17})", link)
        freq = re.search(r"freq:\s*(\d+)", link)
        if radio and freq:
            details.update(radio=radio[1].lower(), mhz=int(freq[1]))
            if details.get("uuid"):
                lock = output("nmcli", "-e", "no", "-g", "802-11-wireless.bssid",
                              "connection", "show", "uuid", details["uuid"])
                if lock is not None:
                    details["pinned"] = (lock.lower() == details["radio"])
    return details


class RadioSamples:
    """Read interface counters off the packet pacing thread and passively listen for scans."""
    def __init__(self, info, start, stack):
        self.device = info.get("device")
        self.radio = info.get("radio")
        self.start = start
        self.samples = []
        self.events = None
        self.listener = None
        self.stop = threading.Event()
        if self.device:
            if self.radio:
                self.events = stack.enter_context(tempfile.TemporaryFile())
                try:
                    self.listener = subprocess.Popen(["stdbuf", "-oL", "iw", "event", "-t"],
                                                     stdout=self.events, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
            self.worker = threading.Thread(target=self.sample, daemon=True)
            self.worker.start()
            stack.callback(self.close)

    def sample(self):
        directory = Path("/sys/class/net") / self.device / "statistics"
        while not self.stop.is_set():
            row = {"ms": round((time.monotonic() - self.start) * 1000)}
            for field in ("rx_bytes", "tx_bytes"):
                try:
                    row[field] = int((directory / field).read_text())
                except (OSError, ValueError):
                    pass
            if self.radio:
                status = output("iw", "dev", self.device, "station", "get", self.radio) or ""
                retry = re.search(r"tx retries:\s*(\d+)", status)
                if retry:
                    row["tx_retries"] = int(retry[1])
            self.samples.append(row)
            self.stop.wait(1)

    def close(self):
        self.stop.set()
        self.worker.join()
        if self.listener:
            self.listener.terminate()
            self.listener.wait()

    def report(self, epoch):
        scans = []
        if self.listener and self.listener.poll() is None:
            self.events.flush()
            for line in os.pread(self.events.fileno(), 1048576, 0).decode(errors="replace").splitlines():
                match = re.match(r"(\d+\.\d+):\s+" + re.escape(self.device) + r"\b.*?scan (started|finished|aborted)", line)
                if match:
                    scans.append([round((float(match[1]) - epoch) * 1000), match[2]])
        return {"samples": self.samples.copy(), "scans": scans, "scan_monitor": bool(self.listener and self.listener.poll() is None)}


def send(seconds, parts, cookie, mode):
    report = mode in ("report", "live")
    client, _, host, _ = os.environ["SSH_CONNECTION"].split()
    family = socket.AF_INET6 if ipaddress.ip_address(host).version == 6 else socket.AF_INET
    with ExitStack() as stack, socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.bind((host, 0))
        before = route(client, host) if report else None
        print(json.dumps([host, sock.getsockname()[1], before]), flush=True)
        sock.settimeout(20)
        hello, peer = sock.recvfrom(128)
        if peer[0] != client or hello != cookie:
            raise SystemExit("UDP peer differs from the SSH client.")
        sock.connect(peer)
        pad = bytes((64 if mode == "live" else 1200) - len(cookie) - 13)
        start = time.monotonic() + .1
        epoch = time.time() + start - time.monotonic()
        radio = RadioSamples(before, start, stack) if report else None
        for frame in range(seconds * 60):
            # The receiver keeps stdin open until the player leaves or the test ends.
            if frame % 15 == 0 and select.select([sys.stdin], [], [], 0)[0]:
                if mode == "live" and sys.stdin.buffer.read(1) == b"S":
                    break
                return
            wait = start + frame / 60 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            sent = round((time.monotonic() - start) * 1_000_000)
            for part in range(parts):
                sock.send(cookie + struct.pack("!IBq", frame, part, sent) + pad)
        if report:
            print(json.dumps({"route": route(client, host), **radio.report(epoch)}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["route"]:
        client, _, host, _ = os.environ["SSH_CONNECTION"].split()
        print(json.dumps({"server": route(client, host), "peer": client}))
        sys.exit(0)
    send(int(sys.argv[1]), int(sys.argv[2]), bytes.fromhex(sys.argv[3]), sys.argv[4])
