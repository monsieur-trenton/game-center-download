"""Read-only system and memory preflight for the Game Room computer.

Every check only reads /proc, /sys, /etc and systemd/journal status. Nothing
is changed and no root access is needed. Each result has a status
(ok / warn / fail), what was measured, and the fix when one is needed.
"""
from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import re
import shutil
import subprocess

GIB = 1024**3
SSD_RESERVE_GIB = 20          # Project policy before bulk game downloads.
SSD_MINIMUM_GIB = 5           # Below this, saves and updates are at risk.
JOURNAL_LIMIT_MIB = 300
HDD_HOT_C = 55
LOAD_CYCLE_LIMIT = 600_000
LOAD_CYCLES_PER_DAY = 300
CPU_HOT_C = 90
# Large background programs that don't help a gaming session on the TV.
BACKGROUND = {"dockerd": "Docker", "containerd": "containerd", "mintUpdate": "Update Manager",
              "codex": "Codex", "chrome": "Google Chrome", "teams-for-linux": "Teams"}


@dataclass
class Check:
    id: str
    status: str
    detail: str
    fix: str = ""
    data: dict = field(default_factory=dict)


def read(path, default=""):
    try:
        return Path(path).read_text()
    except OSError:
        return default


def run(argv, timeout=5):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def meminfo(root=Path("/")):
    values = {}
    for line in read(root / "proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        number = rest.split()
        if number and number[0].isdigit():
            values[name] = int(number[0]) * 1024
    return values


def sysctl(name, root=Path("/")):
    value = read(root / "proc/sys" / name.replace(".", "/")).strip()
    return int(value) if value.lstrip("-").isdigit() else None


def check_memory(root=Path("/")):
    info = meminfo(root)
    total, available = info.get("MemTotal", 0), info.get("MemAvailable", 0)
    if not total:
        return Check("memory", "warn", "Memory information unavailable.")
    share = available / total
    status = "ok" if share >= 0.25 else "warn" if share >= 0.10 else "fail"
    pressure = read(root / "proc/pressure/memory")
    match = re.search(r"some avg60=([0-9.]+)", pressure)
    stall = float(match.group(1)) if match else 0.0
    if stall >= 5 and status == "ok":
        status = "warn"
    return Check("memory", status,
                 f"{available / GIB:.1f} of {total / GIB:.1f} GiB available; memory stalls {stall:.1f}% (last minute).",
                 "" if status == "ok" else "Close large background programs before playing (see background programs).",
                 {"total": total, "available": available, "psi_some_avg60": stall})


def check_zram(root=Path("/")):
    total = meminfo(root).get("MemTotal", 0)
    size = 0
    for device in sorted((root / "sys/block").glob("zram*")):
        text = read(device / "disksize").strip()
        size += int(text) if text.isdigit() else 0
    swappiness, cluster = sysctl("vm.swappiness", root), sysctl("vm.page-cluster", root)
    problems, fixes = [], []
    if not size:
        return Check("zram", "warn", "No compressed RAM swap (zram) is active.",
                     "Install zram-tools or keep a swap file so a memory spike doesn't freeze the TV.")
    if total and size > total:
        problems.append(f"zram is {size / GIB:.0f} GiB, {size / total:.1f}× the {total / GIB:.0f} GiB of RAM")
        fixes.append("Set PERCENT=50 (about half of RAM) in /etc/default/zramswap: "
                     "an oversized zram lets the system thrash instead of freeing memory.")
    if cluster not in (None, 0):
        problems.append(f"vm.page-cluster is {cluster} (swap readahead)")
        fixes.append("Set vm.page-cluster = 0: zram has no seek cost, readahead only adds latency.")
    detail = (f"zram {size / GIB:.1f} GiB, swappiness {swappiness}, page-cluster {cluster}."
              + (" " + "; ".join(problems) + "." if problems else ""))
    return Check("zram", "warn" if problems else "ok", detail, " ".join(fixes),
                 {"zram_bytes": size, "swappiness": swappiness, "page_cluster": cluster})


def check_oom(run=run):
    active = [name for name in ("systemd-oomd", "earlyoom")
              if run(["systemctl", "is-active", name]).strip() == "active"]
    if active:
        return Check("oom-guard", "ok", "Low-memory guard active: " + ", ".join(active) + ".")
    return Check("oom-guard", "warn", "No low-memory guard is running. A runaway program can freeze the "
                 "whole desktop before the kernel steps in.",
                 "sudo apt install earlyoom (it ends the largest program early instead of freezing the TV).")


def check_background(proc=Path("/proc")):
    found = {}
    for entry in proc.glob("[0-9]*"):
        try:
            name = (entry / "comm").read_text().strip()
            rss = int((entry / "statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            continue
        for key, label in BACKGROUND.items():
            if name == key or name.startswith(key):
                found[label] = found.get(label, 0) + rss
    if not found:
        return Check("background", "ok", "No large background programs found.")
    total = sum(found.values())
    detail = ", ".join(f"{label} {size / 1024**2:.0f} MiB" for label, size in
                       sorted(found.items(), key=lambda item: -item[1]))
    status = "warn" if total > 1.5 * GIB else "ok"
    return Check("background", status, "Background programs: " + detail + ".",
                 "Close these before long play sessions; Docker can be stopped with "
                 "sudo systemctl disable --now docker containerd if it isn't used on this Mac."
                 if status == "warn" else "", {"bytes": found})


def check_ssd(path=Path.home()):
    usage = shutil.disk_usage(path)
    free = usage.free / GIB
    status = "ok" if free >= SSD_RESERVE_GIB else "warn" if free >= SSD_MINIMUM_GIB else "fail"
    return Check("ssd", status, f"{free:.1f} GiB free on the SSD (reserve {SSD_RESERVE_GIB} GiB).",
                 "" if status == "ok" else "Move large game images (PS2, Dreamcast) to another drive, or "
                 "remove games you no longer play.", {"free_bytes": usage.free})


def mount_unit(mount):
    """systemd's unit name for a mount point: /mnt/backup → mnt-backup."""
    return "-".join(part.replace("-", "\\x2d") for part in Path(mount).parts[1:])


def check_storage(mount=None, fstab=Path("/etc/fstab"), run=run):
    if mount is None:
        from .settings import backup_drive
        mount = backup_drive()
    if mount is None:
        return Check("storage-drive", "ok", "No backup drive chosen; save backups are off.", "",
                     {"mounted": False, "options": [], "chosen": False})
    unit = mount_unit(mount)
    line = next((l for l in read(fstab).splitlines()
                 if not l.lstrip().startswith("#") and len(l.split()) >= 4 and l.split()[1] == str(mount)), "")
    options = line.split()[3].split(",") if line else []
    mounted = False
    try:
        mounted = mount.is_mount() and mount.stat().st_dev != mount.parent.stat().st_dev
    except OSError:
        pass
    fixes = []
    if not mounted:
        fixes.append(f"sudo systemctl start {unit}.mount (saves are not backed up until it is mounted).")
    if line and "nofail" not in options:
        fixes.append(f"Add nofail to the {mount} line in /etc/fstab so a slow disk check can't stop startup.")
    if line and "x-systemd.automount" in options:
        automount = run(["systemctl", "is-active", f"{unit}.automount"]).strip()
        if automount != "active" and not mounted:
            fixes.append("Run sudo systemctl daemon-reload to activate the automount added to /etc/fstab.")
    status = "fail" if not mounted else "warn" if fixes else "ok"
    detail = ("Storage drive mounted." if mounted else "Storage drive NOT mounted.") + (
        f" fstab options: {','.join(options)}." if options else " No fstab entry found.")
    return Check("storage-drive", status, detail, " ".join(fixes), {"mounted": mounted, "options": options})


def smart_attributes(state):
    """Raw SMART attributes by ID from a world-readable smartd state file."""
    attributes = {}
    for match in re.finditer(r"ata-smart-attribute\.(\d+)\.(id|raw) = (\d+)", read(state)):
        attributes.setdefault(match.group(1), {})[match.group(2)] = int(match.group(3))
    return {a["id"]: a.get("raw", 0) for a in attributes.values() if "id" in a}


def load_cycle_rate(states, drive, days=30):
    """Head parks per day over smartd's recent attribute log, or None."""
    from datetime import datetime
    points = []
    for line in read(states / f"attrlog.{drive}.csv").splitlines():
        fields = [f.strip() for f in line.split(";")]
        for i in range(1, len(fields) - 2):
            if fields[i] == "225" and fields[i + 2].isdigit():
                try:
                    points.append((datetime.strptime(fields[0], "%Y-%m-%d %H:%M:%S"), int(fields[i + 2])))
                except ValueError:
                    pass
                break
    if len(points) < 2:
        return None
    end = points[-1]
    # The newest reading at least `days` old, or the oldest one available.
    older = [p for p in points if (end[0] - p[0]).days >= days]
    start = older[-1] if older else points[0]
    elapsed = (end[0] - start[0]).total_seconds() / 86400
    return (end[1] - start[1]) / elapsed if elapsed >= 1 else None


def check_drive_health(states=Path("/var/lib/smartmontools")):
    """Temperature, head parking and bad sectors from smartd's saved readings.

    The journal's "Temperature_Celsius changed" lines report SMART's normalized
    score, not degrees; the raw value's low byte is the temperature.
    """
    problems, fixes, notes, data = [], [], [], {}
    for state in sorted(states.glob("smartd.*.state")):
        name = state.name.removeprefix("smartd.").split(".ata")[0].split("-")[0].replace("_", " ")
        values = smart_attributes(state)
        if not values:
            continue
        celsius = values[194] & 0xFF if 194 in values else None
        cycles, bad = values.get(225, 0), values.get(5, 0) + values.get(197, 0)
        data[name] = {"celsius": celsius, "load_cycles": cycles, "bad_sectors": bad}
        if celsius is not None and celsius >= HDD_HOT_C:
            problems.append(f"{name} at {celsius} °C")
            fixes.append("Keep the computer's vents clear and check the fan.")
        rate = load_cycle_rate(states, state.name.removeprefix("smartd.").removesuffix(".state"))
        data[name]["load_cycles_per_day"] = rate
        if rate is not None and rate > LOAD_CYCLES_PER_DAY:
            problems.append(f"{name} is parking its heads about {rate:.0f} times a day")
            fixes.append("Turn off aggressive head parking (hdparm -B 254, kept in /etc/hdparm.conf).")
        elif cycles > LOAD_CYCLE_LIMIT:
            notes.append(f"{name}: {cycles:,} head parks in its lifetime, "
                         + (f"now about {rate:.1f} a day" if rate is not None else "recent rate unknown"))
        if bad:
            problems.append(f"{name} reports {bad} bad or pending sectors")
            fixes.append("Copy the backups off this drive soon and replace it.")
    if not data:
        return Check("drive-health", "ok", "No saved drive readings found.")
    summary = "; ".join(f"{n} {d['celsius']} °C" for n, d in data.items() if d["celsius"] is not None)
    return Check("drive-health", "warn" if problems else "ok",
                 (summary + "." if summary else "") + (" " + "; ".join(problems) + "." if problems else "")
                 + (" " + "; ".join(notes) + "." if notes else ""),
                 " ".join(dict.fromkeys(fixes)), data)


def check_cpu(root=Path("/")):
    temps = []
    for sensor in (root / "sys/class/hwmon").glob("hwmon*"):
        if read(sensor / "name").strip() != "coretemp":
            continue
        for item in sensor.glob("temp*_input"):
            text = read(item).strip()
            if text.isdigit():
                temps.append(int(text) / 1000)
    governor = read(root / "sys/devices/system/cpu/cpu0/cpufreq/scaling_governor").strip() or "unknown"
    hottest = max(temps) if temps else None
    status = "warn" if hottest is not None and hottest >= CPU_HOT_C else "ok"
    detail = f"CPU governor {governor}" + (f", hottest core {hottest:.0f} °C." if hottest is not None else ".")
    return Check("cpu", status, detail, "Check the fan and vents." if status == "warn" else "",
                 {"governor": governor, "celsius": hottest})


def check_journal(run=run):
    text = run(["journalctl", "--disk-usage"])
    match = re.search(r"take up ([0-9.]+)([KMGT])", text)
    if not match:
        return Check("journal", "ok", "System log size unavailable.")
    size = float(match.group(1)) * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024**2}[match.group(2)]
    status = "ok" if size <= JOURNAL_LIMIT_MIB else "warn"
    return Check("journal", status, f"System logs use {size:.0f} MiB.",
                 "" if status == "ok" else f"Cap logs at 200 MiB (SystemMaxUse=200M) to return SSD space; "
                 "set it in /etc/systemd/journald.conf.", {"mib": size})


def check_failed_units(run=run):
    units = [line.split()[0] for line in run(["systemctl", "--failed", "--no-legend", "--plain"]).splitlines()
             if line.strip()]
    if not units:
        return Check("failed-services", "ok", "No failed system services.")
    leftover = [u for u in units if u.startswith("casper-md5check")]
    fix = ("casper-md5check is a leftover from the installer USB and can be disabled: "
           "sudo systemctl disable casper-md5check.service. " if leftover else "")
    return Check("failed-services", "warn", "Failed services: " + ", ".join(units) + ".",
                 fix + "Check others with systemctl status <name>.", {"units": units})


CHECKS = (check_memory, check_zram, check_oom, check_background, check_ssd, check_storage,
          check_drive_health, check_cpu, check_journal, check_failed_units)
QUICK = (check_memory, check_ssd, check_storage)


def collect(quick=False):
    results = []
    for check in (QUICK if quick else CHECKS):
        try:
            results.append(check())
        except Exception as error:  # A broken probe must not hide the others.
            results.append(Check(check.__name__.removeprefix("check_"), "warn", f"Check failed: {error}"))
    return results


def exit_code(results):
    statuses = {r.status for r in results}
    return 3 if "fail" in statuses else 2 if "warn" in statuses else 0


def summarize(results):
    problems = [r for r in results if r.status != "ok"]
    if not problems:
        return "System check: all clear · " + " ".join(r.detail for r in results if r.id in ("memory", "ssd"))
    return "System check:\n" + "\n".join(f"• {r.detail}" + (f" Fix: {r.fix}" if r.fix else "") for r in problems)


def as_json(results):
    return [asdict(r) for r in results]
