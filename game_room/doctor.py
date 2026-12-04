"""game-room doctor: check this computer for what Game Room needs, and say how to fix what's missing.

Read-only: nothing is installed or changed. Exit 0 = ready, 2 = something worth
fixing, 3 = Game Room can't run yet.
"""
import argparse
import ctypes.util
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from . import settings
from .system_preflight import Check, as_json, exit_code

ICONS = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "off": "off "}
# Distribution package names for the fix lines, by package manager.
PACKAGES = {
    "apt": {"gi": "python3-gi gir1.2-gtk-3.0", "cairo": "python3-gi-cairo", "Xlib": "python3-xlib",
            "dbus": "python3-dbus", "SDL2": "libsdl2-2.0-0", "wmctrl": "wmctrl", "xrandr": "x11-xserver-utils",
            "xset": "x11-xserver-utils", "xprop": "x11-utils", "pactl": "pulseaudio-utils",
            "desktop-file-validate": "desktop-file-utils", "xdg-user-dir": "xdg-user-dirs",
            "notify-send": "libnotify-bin", "rsync": "rsync", "rclone": "rclone", "flatpak": "flatpak"},
    "dnf": {"gi": "python3-gobject gtk3", "cairo": "python3-gobject", "Xlib": "python3-xlib", "dbus": "python3-dbus",
            "SDL2": "SDL2", "wmctrl": "wmctrl", "xrandr": "xrandr", "xset": "xset", "xprop": "xprop",
            "pactl": "pulseaudio-utils", "desktop-file-validate": "desktop-file-utils",
            "xdg-user-dir": "xdg-user-dirs", "notify-send": "libnotify", "rsync": "rsync", "rclone": "rclone",
            "flatpak": "flatpak"},
    "pacman": {"gi": "python-gobject gtk3", "cairo": "python-cairo", "Xlib": "python-xlib", "dbus": "python-dbus",
               "SDL2": "sdl2", "wmctrl": "wmctrl", "xrandr": "xorg-xrandr", "xset": "xorg-xset",
               "xprop": "xorg-xprop", "pactl": "libpulse", "desktop-file-validate": "desktop-file-utils",
               "xdg-user-dir": "xdg-user-dirs", "notify-send": "libnotify", "rsync": "rsync", "rclone": "rclone",
               "flatpak": "flatpak"},
}
INSTALL = {"apt": "sudo apt install ", "dnf": "sudo dnf install ", "pacman": "sudo pacman -S "}
# Commands Game Room calls while it runs.
COMMANDS = ("wmctrl", "xrandr", "xset", "xprop", "pactl", "desktop-file-validate", "xdg-user-dir", "loginctl")
# Flatpak apps the shelves use when present; none is required.
FLATPAKS = {"org.libretro.RetroArch": "Retro consoles (NES, SNES, Genesis, Dreamcast…)",
            "net.pcsx2.PCSX2": "PlayStation 2", "org.DolphinEmu.dolphin": "GameCube",
            "org.scummvm.ScummVM": "Classic PC adventures", "io.github.dosbox": "DOS games"}


class Probe:
    """Everything doctor looks at, in one place so tests can stand in for the computer."""
    def __init__(self, env=None):
        self.env = dict(os.environ if env is None else env)

    def which(self, name):
        return shutil.which(name)

    def library(self, name):
        return ctypes.util.find_library(name)

    def imports(self, module, gtk=False):
        try:
            if gtk:
                gi = importlib.import_module("gi")
                gi.require_version("Gtk", "3.0")
                importlib.import_module("gi.repository.Gtk")
            else:
                importlib.import_module(module)
            return True
        except (ImportError, ValueError):
            return False

    def run(self, argv, timeout=10):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            return result.returncode, result.stdout
        except (OSError, subprocess.SubprocessError):
            return None, ""

    def flatpaks(self):
        if not self.which("flatpak"):
            return set()
        code, out = self.run(["flatpak", "list", "--app", "--columns=application"])
        return set(out.split()) if code == 0 else set()


def package_manager(probe):
    return next((name for name in ("apt", "dnf", "pacman") if probe.which(name if name != "apt" else "apt-get")), None)


def fix_for(probe, *needs):
    manager = package_manager(probe)
    if not manager:
        return "Install: " + ", ".join(needs) + " (from your distribution's packages)."
    names = dict.fromkeys(" ".join(PACKAGES[manager][n] for n in needs).split())
    return INSTALL[manager] + " ".join(names)


def check_python(probe):
    version = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info < (3, 10):
        return Check("python", "fail", f"Python {version}; Game Room needs 3.10 or newer.", "Use a newer distribution release.")
    return Check("python", "ok", f"Python {version}.")


def check_bindings(probe):
    missing = [name for name, ok in (("gi", probe.imports("gi", gtk=True)), ("cairo", probe.imports("cairo")),
                                     ("Xlib", probe.imports("Xlib")), ("dbus", probe.imports("dbus")))
               if not ok]
    if not missing:
        return Check("python-bindings", "ok", "GTK 3, cairo, X11 and D-Bus bindings for Python.")
    gtk = "gi" in missing
    return Check("python-bindings", "fail" if gtk or "cairo" in missing or "Xlib" in missing else "warn",
                 "Missing Python bindings: " + ", ".join({"gi": "GTK 3 (PyGObject)"}.get(m, m) for m in missing) + ".",
                 fix_for(probe, *missing))


def check_sdl(probe):
    if probe.library("SDL2-2.0") or probe.library("SDL2"):
        return Check("controllers", "ok", "SDL2 is installed for controllers.")
    return Check("controllers", "fail", "SDL2 is missing, so Game Room can't read controllers.", fix_for(probe, "SDL2"))


def check_commands(probe):
    missing = [name for name in COMMANDS if not probe.which(name)]
    if not missing:
        return Check("commands", "ok", "Window, screen and sound tools are installed.")
    packaged = [m for m in missing if m != "loginctl"]
    return Check("commands", "warn", "Missing tools: " + ", ".join(missing) + ".",
                 fix_for(probe, *packaged) if packaged else "loginctl comes with systemd; Game Room needs a systemd distribution.")


def check_session(probe):
    env = probe.env
    kind = env.get("XDG_SESSION_TYPE", "")
    if not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        return Check("session", "warn", "No desktop session here (connected over SSH?), so the display wasn't checked.",
                     "Run game-room doctor from a terminal on the TV's desktop for the full check.")
    if kind == "wayland" or (env.get("WAYLAND_DISPLAY") and kind != "x11"):
        return Check("session", "fail", "This is a Wayland session; Game Room needs X11 for now.",
                     "At the login screen, choose an X11 (Xorg) session for your desktop.")
    desktop = env.get("XDG_CURRENT_DESKTOP", "")
    if "XFCE" not in desktop.upper().split(":"):
        return Check("session", "warn", f"X11 session on {desktop or 'an unknown desktop'}. Opening Game Room at login "
                     "is only tested on XFCE; opening it by hand works anywhere.",
                     "Use an XFCE session for automatic start at login, or open Game Room from its shortcut.")
    return Check("session", "ok", "X11 session on XFCE.")


def check_settings(probe):
    if not settings.exists():
        return Check("settings", "warn", "Game Room isn't set up for this account yet.",
                     "Open Game Room; the first-run screen asks who plays and where games live.")
    if not settings.is_owner():
        return Check("settings", "fail", f"Game Room on this computer belongs to the {settings.owner()} account.",
                     "Run Game Room from that account.")
    folder = settings.games_folder()
    if not folder.is_dir():
        return Check("settings", "warn", f"The games folder {folder} doesn't exist.",
                     "Create it, or choose another in Menu → Game Room settings.")
    return Check("settings", "ok", f"Set up for {settings.player_name()}; games in {settings.tidy(folder)}.")


def check_startup(probe):
    manifest = Path.home() / ".config/game-room/startup-install.json"
    try:
        enabled = json.loads(manifest.read_text()).get("enabled")
    except (OSError, ValueError):
        return Check("startup", "warn", "Game Room doesn't open at login and has no desktop shortcut.",
                     "game-room install-startup --apply")
    if not enabled:
        return Check("startup", "ok", "Shortcuts installed; opening at login is turned off.")
    return Check("startup", "ok", "Opens at login; shortcuts installed.")


def check_games(probe):
    if not probe.which("flatpak"):
        return Check("game-apps", "warn", "Flatpak isn't installed, so emulators for console shelves can't be found.",
                     fix_for(probe, "flatpak"))
    installed = probe.flatpaks()
    have = [text for app, text in FLATPAKS.items() if app in installed]
    steam = bool(probe.which("steam")) or "com.valvesoftware.Steam" in installed
    if steam:
        have.append("Steam")
    if not have:
        return Check("game-apps", "warn", "No emulators or Steam found yet; only the bundled games will show.",
                     "flatpak install flathub org.libretro.RetroArch (and others as you need them).")
    return Check("game-apps", "ok", "Ready for: " + ", ".join(have) + ".")


def check_backups(probe):
    from .save_mirror import backup_drive_mounted
    drive = settings.backup_drive()
    if drive is None:
        return Check("backup-drive", "off", "Save backups to a second drive: off.")
    if not probe.which("rsync"):
        return Check("backup-drive", "warn", "Save backups need rsync.", fix_for(probe, "rsync"))
    if not backup_drive_mounted(drive):
        return Check("backup-drive", "warn", f"The backup drive {drive} isn't mounted, so saves aren't being copied.",
                     "Connect or mount it; Menu → Game Room settings → Save backups can choose another.")
    return Check("backup-drive", "ok", f"Saves are copied to {drive} after play.")


def check_cloud(probe):
    from .cloud_backup import remotes
    remote = settings.cloud_remote()
    if remote is None:
        return Check("cloud-copy", "off", "Cloud copy: off.")
    if not probe.which("rclone"):
        return Check("cloud-copy", "warn", "The cloud copy needs rclone.", fix_for(probe, "rclone"))
    if remote not in remotes():
        return Check("cloud-copy", "warn", f"rclone has no account called {remote}.",
                     "Run rclone config to sign in again, or choose another in Menu → Game Room settings.")
    return Check("cloud-copy", "ok", f"Backups are copied nightly to {remote}.")


def check_streaming(probe):
    pc = settings.stream_pc()
    if not pc:
        return Check("streaming-pc", "off", "Streaming PC: not set up (game-room setup-streaming HOST).")
    from .stream_client import CONFIG
    from .storage import load_json
    try:
        own = load_json(CONFIG, {}).get("ssh_config")  # Game Room's own SSH settings for the PC, if any.
    except ValueError:
        own = None
    config = ["-F", own] if own else []
    code, _ = probe.run(["ssh", *config, "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", pc["ssh_host"], "true"],
                        timeout=8)
    if code != 0:
        return Check("streaming-pc", "warn", f"Couldn't reach {pc['name']} ({pc['ssh_host']}).",
                     "Check that it's on and awake, and that ssh " + pc["ssh_host"] + " works without a password.")
    return Check("streaming-pc", "ok", f"{pc['name']} answers over SSH.")


def check_parental(probe):
    from .playtime import POLICY_PATH
    if not POLICY_PATH.is_file():
        return Check("parental-controls", "off", "Parental controls: not set up.")
    code, out = probe.run(["systemctl", "is-active", "game-room-playtime.service"])
    if out.strip() != "active":
        return Check("parental-controls", "warn", "The playtime service isn't running, so kids' time isn't counted.",
                     "sudo systemctl start game-room-playtime.service")
    return Check("parental-controls", "ok", "The playtime service is running.")


def check_auto_sleep(probe):
    minutes = settings.auto_sleep_minutes()
    if not minutes:
        return Check("auto-sleep", "off", "Auto-sleep: off.")
    return Check("auto-sleep", "ok", f"Sleeps after {minutes} idle minutes.")


NEEDED = (check_python, check_bindings, check_sdl, check_commands, check_session)
SETUP = (check_settings, check_startup, check_games)
EXTRAS = (check_backups, check_cloud, check_auto_sleep, check_parental, check_streaming)


def collect(probe=None, groups=(NEEDED, SETUP, EXTRAS)):
    probe = probe or Probe()
    results = []
    for group in groups:
        for check in group:
            try:
                result = check(probe)
            except Exception as error:  # One broken probe must not hide the rest.
                result = Check(check.__name__.removeprefix("check_"), "warn", f"Check failed: {error}")
            result.data["check"] = check.__name__
            results.append(result)
    return results


def group_of(result):
    for title, group in (("Needed", NEEDED), ("Setup", SETUP), ("Extras", EXTRAS)):
        if result.data.get("check") in {c.__name__ for c in group}:
            return title
    return "System"


def report(results):
    lines = []
    for title in ("Needed", "Setup", "Extras", "System"):
        rows = [r for r in results if group_of(r) == title]
        if rows:
            lines.append(title)
        for r in rows:
            lines.append(f"  [{ICONS[r.status]}] {r.detail}")
            if r.fix and r.status != "ok":
                lines.append(f"         fix: {r.fix}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="game-room doctor", description=__doc__.split("\n\n")[0])
    parser.add_argument("--system", action="store_true", help="Also check memory, disk space and the backup drive's mount")
    parser.add_argument("--json", action="store_true", help="Print the results as JSON")
    args = parser.parse_args(argv)
    results = collect()
    system = []
    if args.system:
        from .system_preflight import collect as system_collect
        system = system_collect(quick=True)
    everything = results + system
    code = exit_code(everything)
    if args.json:
        print(json.dumps(as_json(everything), indent=2))
    else:
        print(report(everything))
        print("\n" + {0: "Ready to play.", 2: "Game Room runs; the items marked WARN are worth fixing.",
                      3: "Game Room can't run until the items marked FAIL are fixed."}[code])
    return code
