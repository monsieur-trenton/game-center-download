"""Install, disable or remove Game Room's login startup, shortcuts and nightly backup timer.

Every entry calls the game-room command, so it keeps working wherever Game Room
is installed. Auto-sleep and the cloud copy are installed always and do nothing
until they are turned on in Game Room settings.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from . import cli, settings
from .storage import load_json, save_json

MANIFEST = ".config/game-room/startup-install.json"
TIMER = "game-room-cloud-backup.timer"
# An older entry Game Room itself wrote names one of these; it is backed up and replaced.
OLDER_GAME_ROOM = ("X-GameRoom-Managed=true", "tools/login-home", "-m game_room.", "Description=Game Room:")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exec_line(command):
    # Desktop Entry Exec quoting is not shell quoting; refuse anything that would need escaping.
    for part in command:
        if any(c in part for c in '\\"`$%\n\r'):
            raise ValueError("Unsupported character in the Game Room command: " + part)
    return " ".join(f'"{part}"' if " " in part else part for part in command)


def desktop_text(command, automatic=False, disabled=False):
    return ("[Desktop Entry]\nType=Application\nVersion=1.0\nName=Game Room\n"
            "Comment=Open Game Room; use its menu to return to the desktop\n"
            f"Exec={exec_line([*command, 'startup', '--autostart' if automatic else '--open'])}\n"
            f"TryExec={command[0]}\nIcon=applications-games\nTerminal=false\nStartupNotify=false\n"
            + ("" if automatic else "Categories=Game;\n")
            + f"Hidden={'true' if disabled else 'false'}\nX-GameRoom-Managed=true\n")


def auto_sleep_text(command):
    return ("[Desktop Entry]\nType=Application\nVersion=1.0\nName=Game Room automatic sleep\n"
            "Comment=Sleep after the idle time chosen in Game Room settings; never while playing\n"
            f"Exec={exec_line([*command, 'auto-sleep'])}\nTryExec={command[0]}\n"
            "Terminal=false\nNoDisplay=true\nX-GameRoom-Managed=true\n")


def service_text(command):
    return ("[Unit]\nDescription=Game Room: copy saves to the backup drive and the cloud copy\n"
            "After=network-online.target\n"
            "# A failed upload retries every 30 minutes, at most 3 more times in 6 hours.\n"
            "StartLimitIntervalSec=6h\nStartLimitBurst=4\n\n"
            "[Service]\nType=oneshot\n"
            f"ExecStart={shlex.join([*command, 'cloud-backup', '--with-local-copy'])}\n"
            "Nice=10\nIOSchedulingClass=idle\nRestart=on-failure\nRestartSec=30min\n")


TIMER_TEXT = ("[Unit]\nDescription=Game Room: nightly save backup\n\n"
              "[Timer]\nOnCalendar=*-*-* 03:30\n"
              "# Runs after waking if the computer was asleep at 03:30.\n"
              "Persistent=true\nRandomizedDelaySec=10min\n\n"
              "[Install]\nWantedBy=timers.target\n")


def paths(home, desktop):
    units = home / ".config/systemd/user"
    return {"autostart": home / ".config/autostart/game-room.desktop",
            "applications": home / ".local/share/applications/game-room.desktop",
            "desktop": desktop / "Game room.desktop",
            "auto-sleep": home / ".config/autostart/game-room-auto-sleep.desktop",
            "backup-service": units / "game-room-cloud-backup.service",
            "backup-timer": units / TIMER}


def texts(command):
    return {"autostart": desktop_text(command, automatic=True),
            "applications": desktop_text(command), "desktop": desktop_text(command),
            "auto-sleep": auto_sleep_text(command),
            "backup-service": service_text(command), "backup-timer": TIMER_TEXT}


def older_entry(path):
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return False
    return any(mark in text for mark in OLDER_GAME_ROOM)


def inspect_existing(targets, manifest, adopt=False):
    """Paths of older Game Room entries to back up; refuses anything else it did not write."""
    older = []
    for path in targets.values():
        if path.is_symlink():
            raise RuntimeError(f"Refusing to replace a symlink: {path}")
        if path.exists() and manifest.get("files", {}).get(str(path)) != digest(path):
            if adopt and older_entry(path):
                older.append(path)
            else:
                raise RuntimeError(f"Existing entry differs from the managed copy; inspect it first: {path}")
    return older


def validate(planned):
    with tempfile.TemporaryDirectory() as folder:
        for name, text in planned.items():
            if name.startswith("backup-"):
                continue
            candidate = Path(folder) / (name + ".desktop")
            candidate.write_text(text)
            subprocess.run(["desktop-file-validate", str(candidate)], check=True, capture_output=True, timeout=5)


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True, capture_output=True, timeout=30)


def mark_trusted(path, key, value):
    try:
        return subprocess.run(["gio", "set", "-t", "string", str(path), key, value],
                              capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def install(home, desktop, command=None, trust=True, units=True):
    command = command or cli.command()
    manifest_path = home / MANIFEST
    manifest = load_json(manifest_path, {})
    targets = paths(home, desktop)
    older = inspect_existing(targets, manifest, adopt=True)
    planned = texts(command)
    # Validate the complete plan before changing any startup/desktop entries.
    validate(planned)
    for path in older:
        path.replace(path.with_name(path.name + ".before-package"))
    manifest = {"files": {}, "enabled": True, "command": command, "desktop": str(desktop)}
    for name, path in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(planned[name])
        path.chmod(0o755 if name == "desktop" else 0o644)
        manifest["files"][str(path)] = digest(path)
        save_json(manifest_path, manifest)
    if units:
        systemctl("daemon-reload")
        systemctl("enable", "--now", TIMER)
    if trust:
        # XFCE's mark, then the one GNOME's desktop icons and Cinnamon's Nemo use; KDE and
        # MATE go by the executable bit. Without gvfs metadata the icon asks once instead.
        marks = [("metadata::xfce-exe-checksum", digest(targets["desktop"])), ("metadata::trusted", "true")]
        if all([mark_trusted(targets["desktop"], key, value) for key, value in marks]):
            manifest["desktop_trusted_checksum"] = digest(targets["desktop"])
            save_json(manifest_path, manifest)
    if older:
        manifest["replaced"] = [str(p) for p in older]
    return manifest


def disable_or_remove(home, remove=False, units=True):
    manifest_path = home / MANIFEST
    manifest = load_json(manifest_path, {})
    if not manifest:
        raise RuntimeError("No managed startup installation found.")
    targets = {name: path for name, path in paths(home, Path(manifest["desktop"])).items()
               if str(path) in manifest["files"]}
    inspect_existing(targets, manifest)
    if remove:
        if units and "backup-timer" in targets:
            systemctl("disable", "--now", TIMER)
        for path in targets.values():
            path.unlink(missing_ok=True)
        if units and "backup-timer" in targets:
            systemctl("daemon-reload")
        manifest_path.unlink()
        return {"removed": [str(p) for p in targets.values()]}
    path = targets["autostart"]
    # Installs from before the package recorded the folder instead of the command.
    command = manifest.get("command") or [str(Path(manifest["root"]) / "tools/game-room")]
    path.write_text(desktop_text(command, automatic=True, disabled=True))
    path.chmod(0o644)
    manifest["files"][str(path)] = digest(path)
    manifest["enabled"] = False
    save_json(manifest_path, manifest)
    return manifest


def desktop_folder():
    result = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, check=True, timeout=5)
    desktop = Path(result.stdout.strip())
    if not desktop.is_absolute():
        raise RuntimeError("Unexpected desktop directory.")
    return desktop


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    for name in ["plan", "apply", "disable", "remove", "status"]:
        action.add_argument("--" + name, action="store_true")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        sys.exit("Run this without sudo, as the account that plays Game Room.")
    if settings.exists() and not settings.is_owner():
        sys.exit(f"Game Room on this computer belongs to the {settings.owner()} account.")
    home = Path.home()
    if args.apply or args.plan:
        desktop = desktop_folder()
        if args.plan:
            targets = paths(home, desktop)
            report = {"files": {k: str(v) for k, v in targets.items()}, "command": cli.command(),
                      "replaces_older_entries": [str(p) for p in targets.values()
                                                 if p.exists() and older_entry(p)],
                      "local_seat_only": True, "login_or_bootloader_changes": False, "requires_root": False}
        else:
            report = install(home, desktop)
    elif args.status:
        report = load_json(home / MANIFEST, {})
    else:
        report = disable_or_remove(home, remove=args.remove)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
