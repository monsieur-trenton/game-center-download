#!/bin/sh
# Install or update Game Room for the current account.
#
#   curl -fsSL https://raw.githubusercontent.com/monsieur-trenton/game-center-download/main/install.sh | sh
#   ./install.sh              (from a downloaded copy)
#   ./install.sh --no-packages  (skip the system packages step)
#   ./install.sh --uninstall
#
# Game Room goes in ~/.local/share/game-room/app and the command in
# ~/.local/bin/game-room. The only step that needs sudo is installing the system
# packages GTK and controllers need, and it shows the command before running it.
# Settings, saves and the household files in ~/.config/game-room are never touched.
set -eu

SOURCE_URL=${GAME_ROOM_SOURCE:-https://github.com/monsieur-trenton/game-center-download/archive/refs/heads/main.tar.gz}
SHARE=${XDG_DATA_HOME:-$HOME/.local/share}/game-room
APP=$SHARE/app
BIN=$HOME/.local/bin
packages=yes

say() { printf '%s\n' "$*"; }
fail() { printf 'Game Room install: %s\n' "$*" >&2; exit 1; }

for argument in "$@"; do
    case $argument in
        --no-packages) packages=no ;;
        --uninstall)
            if [ -x "$BIN/game-room" ]; then
                "$BIN/game-room" install-startup --remove >/dev/null 2>&1 || true
            fi
            rm -f "$BIN/game-room"
            rm -rf "$APP" "$APP.previous"
            say "Game Room is removed. Your settings and saves in ~/.config/game-room were kept."
            exit 0 ;;
        *) fail "unknown option $argument" ;;
    esac
done

[ "$(id -u)" -ne 0 ] || fail "run this as the account that will play, not as root."
[ "$(uname -s)" = Linux ] || fail "Game Room needs Linux."

# Distribution packages: Python's GTK, cairo, D-Bus and X11 bindings, SDL for
# controllers and the small X11 tools Game Room calls.
refresh_packages=""
if command -v apt-get >/dev/null 2>&1; then
    # Stale package lists make apt fail to find current versions.
    refresh_packages="sudo apt-get update"
    install_packages="sudo apt-get install -y python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 python3-dbus python3-xlib python3-pyatspi libsdl2-2.0-0 wmctrl x11-xserver-utils x11-utils pulseaudio-utils libnotify-bin desktop-file-utils xdg-user-dirs rsync tzdata"
elif command -v dnf >/dev/null 2>&1; then
    install_packages="sudo dnf install -y python3 python3-gobject gtk3 python3-dbus python3-xlib python3-pyatspi SDL2 wmctrl xrandr xset xprop pulseaudio-utils libnotify desktop-file-utils xdg-user-dirs rsync tzdata"
elif command -v pacman >/dev/null 2>&1; then
    install_packages="sudo pacman -S --needed --noconfirm python python-gobject python-cairo gtk3 python-dbus python-xlib python-atspi sdl2 wmctrl xorg-xrandr xorg-xset xorg-xprop libpulse libnotify desktop-file-utils xdg-user-dirs rsync tzdata"
elif command -v zypper >/dev/null 2>&1; then
    install_packages="sudo zypper --non-interactive install python3 python3-gobject python3-gobject-cairo typelib-1_0-Gtk-3_0 python3-dbus-python python3-python-xlib python3-atspi libSDL2-2_0-0 wmctrl xrandr xset xprop pulseaudio-utils libnotify-tools desktop-file-utils xdg-user-dirs rsync timezone"
else
    install_packages=""
fi
if [ "$packages" = yes ]; then
    if [ -n "$install_packages" ]; then
        say "Installing the system packages Game Room needs:"
        say "  $install_packages"
        if [ -n "$refresh_packages" ]; then
            $refresh_packages || fail "the package lists did not update. Fix that, or rerun with --no-packages."
        fi
        $install_packages || fail "the system packages did not install. Fix that, or rerun with --no-packages."
    else
        say "Unknown package manager: install Python 3 with GTK 3 (PyGObject), python-xlib, dbus-python, SDL2 and wmctrl, then rerun with --no-packages."
    fi
fi

python=/usr/bin/python3
[ -x "$python" ] || fail "$python is missing."
"$python" - <<'EOF' || fail "Python 3.10 or newer with GTK 3 is needed; game-room doctor will say what is missing once installed."
import sys
assert sys.version_info >= (3, 10)
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: F401
EOF

# Fetch: a downloaded copy installs itself; a piped install downloads the latest.
staging=$(mktemp -d "${TMPDIR:-/tmp}/game-room-install.XXXXXX")
trap 'rm -rf "$staging"' EXIT
here=$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)
if [ -n "$here" ] && [ -f "$here/game_room/cli.py" ] && [ -f "$here/tools/game-room" ]; then
    source_dir=$here
else
    command -v curl >/dev/null 2>&1 || fail "curl is needed to download Game Room."
    say "Downloading Game Room…"
    curl -fsSL "$SOURCE_URL" | tar -xz -C "$staging" || fail "the download failed."
    source_dir=$(find "$staging" -mindepth 2 -maxdepth 2 -name game_room -type d -exec dirname {} \; | head -n 1)
    [ -n "$source_dir" ] || fail "the download did not contain Game Room."
fi

# Only what runs is installed: the package, its launcher and the licence.
mkdir -p "$SHARE" "$BIN"
new=$staging/app
mkdir -p "$new/tools"
cp -R "$source_dir/game_room" "$new/"
cp "$source_dir/tools/game-room" "$new/tools/game-room"
for extra in LICENSE README.md pyproject.toml; do
    [ ! -f "$source_dir/$extra" ] || cp "$source_dir/$extra" "$new/"
done
find "$new" -name __pycache__ -type d -prune -exec rm -rf {} +
chmod 755 "$new/tools/game-room"

# Swap in the new copy; the previous one stays until the next update.
rm -rf "$APP.previous"
[ ! -d "$APP" ] || mv "$APP" "$APP.previous"
mv "$new" "$APP"
ln -sfn "$APP/tools/game-room" "$BIN/game-room"

say ""
say "Game Room is installed: $BIN/game-room"
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) say "Add $BIN to your PATH, or log out and in again (most desktops add it then)." ;;
esac
if [ -f "$HOME/.config/game-room/startup-install.json" ]; then
    "$BIN/game-room" install-startup --apply >/dev/null && say "Startup and shortcuts now point at this copy."
else
    say "Next:"
    say "  game-room doctor                   check this computer"
    say "  game-room install-startup --apply  open Game Room at login and add the shortcuts"
    say "  game-room                          open it now; the first-run screen asks a few questions"
fi
